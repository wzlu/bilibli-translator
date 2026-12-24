# md2zh

## Overview

将英文 Markdown / HTML / TXT 文件翻译为中文的 Python 命令行工具(≥3.10),基于 Bilibili Index-Translate 免费翻译 API。亦支持本地 ollama 离线翻译(`--ollama`)。格式按扩展名自动推断(`.md/.markdown→md`、`.html/.htm→html`、`.txt→txt`,未知扩展名回落 md),可用 `--format` 显式覆盖;文件模式译文保存于原文件同目录,命名为 `*_zh.<原扩展名>`(如 `ABC.md → ABC_zh.md`);`md2zh -` 支持 stdin 读入、译文写 stdout(管道过滤器);`txt2zh` 为同一入口的命令别名。符合 unix-cli 规范,全流程自动化、无人值守。版本号见 `md2zh --version`(单一来源 `src/md2zh/__init__.py`,不在文档里复写)。

## Architecture

九模块分层(职责边界严格,不跨层):

- `cli.py` — 参数解析(用法错误退出 64)、`-` 路由到 stdin 模式、退出码映射、main 入口(SIGINT/SIGPIPE 捕获);`--format` 选项与 `txt2zh` 别名程序名显示
- `translator.py` — 编排层:单文件全流程、修复循环、批量处理、stdin 模式(run_stdin)、原子写;退出码常量全 CLI 唯一出处;调用点按格式注册表分派(`fmt=None` 回落 md);批量取消令牌(cancel 由 run_batch 创建/置位,贯穿翻译链路)与 O(1) 完成通知队列(done-callback + Queue 定时取件,WAIT_POLL_INTERVAL,Windows Ctrl+C 可达性)
- `api.py` — 术语表加载、按格式注入约束的提示词构建、流式翻译请求与带指数退避的重试(按状态码区分可重试/立即失败;流总时长上限 STREAM_DEADLINE 与协作取消 cancel;运行期依赖仅 `requests`)
- `formats.py` — 格式注册表:Format(frozen dataclass:split_frontmatter/protect/restore/chunk_text/validators/constraints)与 md/html/txt 三条目;`infer_format` 按扩展名推断、未知回落 md
- `html.py` — HTML 适配器:引号感知状态机单遍扫描,标签/属性/注释/doctype/实体/script·style·pre·code 原始块占位保护(令牌 `@@@HTMLBLOCK_n@@@`/`@@@HTMLTAG_n@@@`/`@@@HTMLENT_n@@@`),还原字节级保真
- `txt.py` — TXT 适配器:零保护直通、空行分段
- `markdown.py` — Markdown 适配实现与共享分段工具:frontmatter 拆分、代码块/行内代码占位符保护、逻辑分段、超长块按空白强制切分(`FORCE_SPLIT_LIMIT`);`pack_blocks`/`split_blank_lines`/朴素还原供 html/txt 单向复用
- `checks.py` — 纯函数块级校验:链接、表格、占位符、HTML 文本(模型自造标签/实体计数)
- `ignore.py` — 忽略列表解析与通配匹配(精确路径 + `**`/段内通配,UTF-8-sig→GBK 回退)

**核心设计决策:**

- **代码块物理隔离**:围栏/行内代码以 `@@@CODEBLOCK_n@@@` / `@@@INLINE_n@@@` 占位符替换后才发送 API,模型看不到代码内容
- **链接 URL 物理隔离**:[显示文本](url) 的 url 以 `@@@URL_n@@@` 占位符替换后才发送 API,模型不可见,还原时拼回
- **格式注册表与分派**:Format 适配面(md/html/txt 三条目)统一保护/还原/分段/校验/提示词约束;translator 调用点改派 `fmt.split_frontmatter/protect/restore/chunk_text/validators/constraints`;`api.build_prompt` 按格式注入约束(缺省回落 `markdown.CONSTRAINTS`,默认输出与既有逐字节一致);内部函数 `fmt=None` 回落 md,CLI `--format` 显式覆盖推断,批量模式缺省逐文件推断
- **HTML 状态机占位保护**:引号感知单遍扫描——标签内引号含 `>` 不误切,script/style/pre/code 原始块整体保护至首个 `</name`(不区分大小写),字面 `<` 与未知实体不误判,命名实体按 `html.entities.html5` 最长匹配;保护顺序 块→标签→实体 保证 mapping 值不含令牌,朴素顺序 replace 还原往返字节级安全;不引入解析器、不重序列化(spike 实证:正则与 html.parser 方案均被否决)
- **单次调用为主**:可译文本 ≤ 15000 字符整文一次流式调用(术语天然一致);超长按逻辑边界分段(≤3000 字符/段,附前段上下文参考保证术语延续;上下文发送前还原占位符,占位符令牌不进 API 请求),不可分割的超限块按块长缩放输出预算并封顶 16384(网关 max_tokens 上限,超限返回 invalid_request 空流;实证 38106 拒、16384 过)
- **超长块强制切分**:网关按「prompt + max_tokens」总量限制(实证 ≈24576 tokens),故超过 `markdown.FORCE_SPLIT_LIMIT = 6000` 字符的块在 `pack_blocks` 内按空白边界强制切分(优先换行→大表格按行断开,其次空格→爬取页面的超长单行),md/html/txt 三格式统一生效;占位符令牌不含空白,切点永不落在令牌内部;整块无空白时保持完整,超过 `translator.UNSENDABLE_LIMIT = 12000` 则原样保留不译(整块送译必被网关拒),未超则由预算封顶兜底。6000 字符块的 prompt+预算约 1.5 万 tokens(≥25% 余量),输出预算约 5 倍余量(实测输出 ≈0.383 tokens/源字符)
- **四重格式保障**:占位符隔离 + 提示词格式约束 + 块级校验 + 可选自动修复循环(--repair 默认关闭;校验失败一律采用译文并警告,不回退原文)
- **frontmatter 独立翻译**:仅译 value,key 与 `---` 标记由提示词约束保持,不校验、不重译、不回退;**超过 `SINGLE_CALL_LIMIT` 的巨型 frontmatter 原样保留不译并警告**——单次调用必被网关拒或静默截断,且该路径无校验网,分段翻译会撕碎 YAML 结构而损坏不可检测
- **术语表**:`--glossary` 指定 JSON 文件(`{"英文": "中文"}`);缺省自动加载 `~/.config/md2zh/glossary.json`(不存在视为无术语表);以【硬性要求】专名/术语对照附加到每段请求
- **忽略列表**:`--filelist` 批量模式自动读取当前目录 `.translateignore`(不存在视为无规则);命中文件略过不翻译,计入汇总「忽略」数(交叉情形:非 `--force` 且译文已存在时计「跳过」;忽略优先于扩展名/存在性检查与 `--force` 不变)
- **批量多线程**:`--filelist` 用 ThreadPoolExecutor(默认 10,可 `-c` 调整)并行翻译,列表重复条目入口保序去重(同一文件单次运行至多一个任务,消除重复行并行双译竞态),译文已存在(非 `--force`)与忽略命中均前置不提交,完成即输出(乱序),计数与汇总在主线程聚合(按文件计一次,不按列表行重复计);未知异常兜底计失败;任意基类异常(中断/下游管道关闭)取消未启动任务后重抛,不等待运行中请求;批量 stderr 串行化:批量模式线程内与主线程的 stderr 打印统一经模块级锁 `_warn` 串行化,消除行间交错;stdout 仅主线程写
- **本地 ollama 后端**:`--ollama` 经布尔标志贯穿(cli→translator→api),ollama 分支省略 `chat_template_kwargs` 与特殊 UA(仅 B 站网关 412 要求);强制单线程在 CLI 层完成(`max_threads=1`),translator 线程池逻辑不变
- **换行保真**:文件模式 CRLF 源输出 CRLF,LF 源输出 LF(读取期关闭行尾翻译、检测后管线内部统一 LF、写回源风格);stdin 模式统一 LF 输出(写前折叠混入的 CRLF)
- **stdin 字节保真**:`md2zh -` 译文经 `sys.stdout.buffer` 字节写出(绕开平台行尾翻译),结尾无换行时补一个 `\n`;空输入直接成功退出不调 API

## Setup & Installation

```bash
python -m pip install -e ".[dev]"
```

- Python ≥ 3.10;运行期依赖仅 `requests`;开发依赖 `pytest`
- 无需 API Key(免费公开接口);翻译 API 需联网

## Development Workflow

- **严格 TDD**:先写失败测试 → 确认 RED → 最小实现 → 确认 GREEN → 提交
- 测试:`python -m pytest -v`(API 全部 mock,不依赖真实网络;**测试数不在文档中硬编码**,以免每次增删测试都要额外同步一轮文档);报告输出 `python -m pytest -v --junitxml=reports/junit.xml`
- **真实 API 不进自动化测试**;手工验证清单见各版规格(md 基线 `docs/superpowers/specs/2026-10-12-md2zh-translator-design.md` §13;多格式 `2026-10-15-multiformat-html-txt-design.md` §6)
- **真实 API 探针的判读规则**:定位网关类问题走「静态重放分块管线(零 API 调用)→ 单变量真实探针」两步。探针**不能只看有没有 error 分片就判成功**——内容分片数 ≈ `max_tokens` 即为触顶截断(2026-11-12 实测踩过:60000 字符 frontmatter 返回 8193 分片 / 预算 8192,看似通过实为截断)。同类假阳性还有 `-k` 过滤后零用例执行(见 Recent Updates 2026-11-11 变异测试段)。**结论必须由计算得出,不能由「没报错」推出**
- 目录规则:源码 `src/`、测试 `tests/`、样例数据 `data/`、报告 `reports/`、临时文件 `temp/`
- 代码注释与用户可见输出一律中文
- **刻意取舍留痕**:有意为之的简化(经验常量、未覆盖的输入形态、暂不做的健壮性)须在代码处写 `shortcut: <局限>, <何时升级>` 形式的**注释**(前面带该语言的注释符),使 `/ponytail-debt` 能扫出台账。本文档刻意不写出带注释符的完整样例,否则会被扫描器当成一条真债(实测踩过)。只写进 CLAUDE.md/CHANGELOG 散文里的取舍**不可 grep、易静默变永久**(2026-11-11 曾有一条「退避无 jitter」只存在于对话历史,连文档都没进);散文可补充细节,但行内标记是台账的唯一入口
- 提交信息以 `Co-Authored-By: Claude Code <noreply@anthropic.com>` 结尾;遵循 Conventional Commits(`feat`/`fix(scope)`/`docs`/`test`/`release`),历史已高度符合
- **发版**:`pipx run --spec commitizen cz bump`(按提交类型自动定级,或 `--increment PATCH|MINOR|MAJOR` 显式指定)自动改版本号并打 tag(**实测为轻量 tag**:`git push --follow-tags` 只推附注 tag,会**静默漏推**——推送后必须 `git ls-remote origin refs/tags/<tag>` 核对,缺失则显式 `git push origin <tag>`;2026-12-14 发 0.7.6 时实踩,靠 ls-remote 复核才发现并补推);可先加 `--dry-run` 或 `--files-only` 预演。版本**单一来源**是 `src/md2zh/__init__.py`,`pyproject.toml` 经 `dynamic = ["version"]` 取值,`[tool.commitizen].version_files` 负责同步 README 徽章——发版时无需手工改任何数字(一次 bump 精确改动 3 个文件各 1 行:`__init__.py`、`[tool.commitizen].version`、README 徽章)。**`version_files` 的模式是对每行做非锚定搜索**,故 CLAUDE.md 被刻意排除在外:它的散文里多处出现「当前版本」字样,v0.7.3 那次 bump 因此把历史条目「v0.7.2 发版工具链…」误改成 v0.7.3(已修正)。CLAUDE.md 现在不复写版本号(改指 `md2zh --version`),从根上消除该风险;若将来要把某文件加进 `version_files`,先确认该文件里那个模式**只出现在一处**,并用 `--files-only` + `git diff` 实跑核对。`CHANGELOG.md` **刻意手写**(条目含实证数据、根因分析与验证结果,工具生成的一行式摘要是降级),发版时把 `[Unreleased]` 改名并补链接引用。commitizen **不列入 dev 依赖**:它要求 `argcomplete<3.7`,与 pipx 的 `>=3.7.2` 互斥,装进同一环境会破坏 pipx(2026-11-11 实测踩过并已修复),故一律用 `pipx run --spec commitizen cz ...` 隔离执行
- `tests/test_version.py` 不再硬编码版本号(否则每次 bump 都要改),只校验 semver 格式与 `bump_map` 键值方向(`test_commitizen_bump_map_is_pattern_to_increment`);**刻意不比对已安装的包元数据**——bump 之后未重装时元数据必然滞后,那不是代码缺陷却会让发版测试假失败(而失败的发版测试会被无视)。代价是「包元数据 == `__version__` == CLI」三者一致性**没有自动哨兵,发版时须手工核对**:`pip install -e .` 后比对 `importlib.metadata.version('md2zh')`、`md2zh.__version__` 与 `md2zh --version`(2026-11-17 发 0.7.5 时实测:元数据滞后两个版本停在 0.7.3,正是靠手工核对才发现)
- 子代理驱动开发(SDD)台账:`.superpowers/sdd/progress.md`(任务完成记录与提交哈希)

## API Documentation

**调用的外部翻译 API(OpenAI 兼容):**

```
POST {api_base}/chat/completions   # 默认 https://index-translate.bilibili.com/v1
```

关键请求参数:`model=Index-Translate-35B-A3B`、`stream=true`(规避非流式长文本 504)、`temperature=0.0`、`chat_template_kwargs={"enable_thinking": false}`;**必须携带 `User-Agent: Index-Translate-Client/1.0`,否则网关返回 412**。重试策略:最多 2 次重试,**指数退避**(1s、2s;**HTTP 504 网关超时用长退避 5s、10s**——网关已放弃等待后端说明后端仍在忙,秒级不足;瞬时 412/限流/网关抖动需要时间消退,无间隔连发会在同一故障窗口打光全部次数);408/412/429、5xx 与网络错误可重试,其余 4xx 源于请求本身立即失败;耗尽抛 `TranslateError`。参考实现:`references/call_api.py`(勿修改)。

`--ollama` 模式下改用本地 ollama 的 OpenAI 兼容端点(需本机运行 ollama 且已拉取 `index-translate-9b:latest`):`POST http://localhost:11434/v1/chat/completions`,请求省略 `chat_template_kwargs` 与特殊 User-Agent 要求,其余参数(stream/temperature/max_tokens)与 SSE 解析逻辑一致。

**CLI 接口:**

```
md2zh FILE | md2zh - | md2zh --filelist LIST [选项]   # txt2zh 为同一入口的别名
  FILE              .md/.markdown/.html/.htm/.txt(格式按扩展名推断,可被 --format 覆盖)
  --format FMT      输入格式 md/html/txt(默认按扩展名推断;stdin 模式缺省 md;批量模式显式值全局覆盖)
  --filelist LIST   文件列表(每行一个文件,# 注释行忽略;重复行保序去重)
  -c/--max-threads N   --filelist 模式最大线程数(默认 10;仅批量生效)
  --force           覆盖已存在的 *_zh.<原扩展名>(默认跳过)
  --repair N        校验失败后的重译次数 0-2(默认 0;失败一律采用译文)
  --glossary FILE   术语表 JSON 文件(缺省加载用户配置目录默认文件)
  --api-base URL    默认 https://index-translate.bilibili.com/v1
  --model M         默认 Index-Translate-35B-A3B
  --ollama          使用本地 ollama 翻译(端点 http://localhost:11434/v1,模型 index-translate-9b:latest,强制单线程;与显式 --api-base/--model/-c N≠1 冲突报错退出 64)
  -h/--help/--version
```

批量模式自动读取当前目录 `.translateignore`(命中文件略过,计入「忽略」统计)。

**退出码契约:** 0 成功(含全部跳过/忽略/校验失败采用译文) / 1 批量部分失败 / 64 用法错误 / 65 术语表格式错误或源文件非 UTF-8 / 66 输入不存在 / 74 写失败 / 75 API 临时不可用 / 130 SIGINT / 141 SIGPIPE(下游管道提前关闭)。

**流约定:** stdout 只输出数据(文件/批量模式输出译文路径,每行一个,可管道;stdin 模式输出译文正文);进度、跳过/忽略提示、警告、汇总全部走 stderr;错误消息 GNU 格式 `md2zh: 上下文: 信息`;用户可见错误不打 Python 堆栈。块级修复警告带文件路径前缀(stdin 模式为 `<stdin>`)。

## File Structure

```
├── CLAUDE.md / README.md / CHANGELOG.md / LICENSE / pyproject.toml / .gitignore
├── src/md2zh/           # 九模块实现(__init__.py 存版本号)
├── tests/               # pytest:test_markdown / test_checks / test_api / test_translator / test_cli / test_version / test_ignore / test_formats / test_html / test_txt
├── data/                # 手工验证样例(sample_en.md/html/txt;真实 API 产物 *_zh.* 不入库)
├── reports/             # 测试报告(生成物,gitignore)
├── temp/                # 临时脚本、静态重放与真实 API 探针产物(gitignore)
├── docs/superpowers/    # specs/(规格) 与 plans/(实施计划)
└── references/call_api.py   # Bilibili 官方参考实现,保持不动
```

## Recent Updates (Updated: 2026-12-24)

504 网关超时长退避(2026-12-24):用户报翻译退出 75「翻译 API 错误: 504 Server Error: Gateway Timeout」,希望「暂停一下再重试」。代码核查:**504 属 5xx 本就在重试范围内**(3 次尝试),缺口不是「没有重试」,而是退避统一为按瞬时 412 标定的秒级(1s、2s)——504 意味着网关已放弃等待后端,后端仍在忙/过载,1~2s 不足以让故障窗口消退,3 次尝试在网关仍繁忙时全部打光。修法:新增 `GATEWAY_TIMEOUT_BACKOFF = 5.0`(5s、10s),`_backoff_for(last_error)` 仅对 HTTP 504 用长退避,其余故障(瞬时 4xx/网络错误/其余 5xx)保持秒级;重试次数不变(用户只要求「暂停再重试」,未要求多加次数)。296/296 通过(新增 3 项:504 长退避序列、502 保持秒级退避以钉住比较符是 `== 504` 而非 `>= 500`、常量字面值钉死;并把 504 加入可重试状态码耗尽重试的参数化列表)。变异测试 2/2 报警:删掉 504 分支 → 504 用例 `assert [1.0, 2.0] == [5.0, 10.0]` 失败;`==` 改 `>=` → 502 用例 `assert [5.0, 10.0] == [1.0, 2.0]` 失败。**方法论提醒**:`pytest -k "backoff"` 匹配不到 `backs_off`(子串不匹配),首次 RED 验证漏跑新用例,靠单独过滤补验——过滤器没命中与测试通过长得一样(2026-11-11 同类教训再次实踩)。

批量模式无限 hang 与 Ctrl+C 失效三修复(2026-12-14):用户 `md2zh --filelist all_markdown_files.txt -c 500`(178 万行列表)hang 住且 Ctrl+C 完全无反应。py-spy 三次栈快照 + netstat 取证:主线程停在 `as_completed → Event.wait()`(**无超时**),唯一在飞 worker 卡在 `iter_lines → ssl recv`(两次快照间远端 IP 218.60.18.x → 221.204.56.92,处于超时重连慢循环或心跳续命),其余 499 worker 空闲、队列已空,1134 个 CLOSE_WAIT(500 并发猛打网关的连接被成片关闭),私有内存 1.1GB(178 万 futures 一次性 submit),CPU 累计 4h21m。三重根因:①`timeout=120` 只约束单次 socket 读,网关心跳字节(SSE 注释行/空行同样重置读超时)可无限续命流,**无总时长上限**;②Windows 上无超时锁等待是 INFINITE 内核等待,Ctrl+C 信号标志永远得不到检查——**带超时等待以 ~50ms 切片轮询信号,是信号可达性的分水岭**;③无取消令牌,中断后解释器退出的 non-daemon join 要等在飞文件译完剩余 chunk(原「最坏约 6 分钟」口径只覆盖单请求)。修复(用户裁决:三项全采,`-c` 不加上限不加告警):①`api.STREAM_DEADLINE = 600`(5×REQUEST_TIMEOUT,健康 chunk 实测 30~90s,为 ollama 慢流留余量),流循环逐行 monotonic 检查,超限抛「流式响应超时」走既有重试;②`run_batch` 主线程改 done-callback 入队 + `Queue.get(timeout=WAIT_POLL_INTERVAL=0.5)` 定时取件(终审修复波:初版 `wait()` 轮询每轮全量扫描 pending——实测 100 万 futures ≈0.61s/轮且扫描期间持有全部条件锁、阻塞 worker 的 set_result,海量待决下主线程 O(N²) 持续付费;定时 `Queue.get` 同为可中断定时等待,Windows Ctrl+C 可达性一致,每完成 O(1)),乱序输出语义不变;③取消令牌 `cancel=None` 关键字贯穿 translate_file→_translate_document→chunk/frontmatter→_repair→translate_text,`except BaseException` 先 cancel.set() 再 shutdown,检查点=尝试顶部/流式逐行/两 except 短路(包装 `TranslateError("已取消")` 防裸异常穿透 except 面打堆栈)/chunk 边界,被取消文件不落半成品译文、重跑增量续传,单文件/stdin 行为逐字节不变。292/292 通过(新增 10 项,含 `_thread.interrupt_main()` 模拟 Ctrl+C 的 KI 全链路行为测试:测中断→worker 感知 <2s、4 倍余量;既有 22 处 fake 机械补 `cancel=None` 签名、断言零改写,先例 v0.5.0 ollama 贯穿);变异测试 5/5 报警(变异 5 用 `timeout=None` 单点等效替代 as_completed 结构回退,台账有裁决记录)。**方法论教训**:Windows「Ctrl+C 完全无反应」先怀疑无超时锁等待(Event.wait/Queue.get/join);py-spy dump 必须多次快照对比(栈帧/线程名分布/远端 IP 是否推进)——499 个 queue.get 空闲 + 1 个 ssl recv 的栈顶分布一眼定位拖尾 worker;py-spy `--locals` 遇中文会在 Rust char 边界 panic,但 panic 消息本身泄露局部变量内容,可当取证用;变异测试用 Edit 工具不用 sed(行尾教训既有)。真实 API 冒烟 7.2s 退出 0 零警告;批量 Ctrl+C 实机验证终端相关,清单移交用户。

无空白超大块整文件失败修复(2026-11-17):用户跑 `md2zh` 翻译 a2ui-playground 的 `SKILL.md` 退出 75「网关返回错误: 请求参数或格式有误」。按既有方法论先做**静态重放**(零 API 调用):217835 字符 / 286 行,frontmatter 仅 297 字符(**排除** 0.7.4 那条巨型 frontmatter 路径),占位符仅 3 个——内嵌的 JSON schema **没有代码围栏**,故未被 `protect` 隔离,整块当可译文本进入分块器。元凶是第 10 行:**196937 字符的单行压缩 JSON**,最大逻辑块 196959 字符。逐步重放 `_split_oversized`:前 **15 步**都在空格处正常切出 5348~5997 字符的片,**第 16 步**剩余 109948 字符、其前 6000 字符内最后一个空格在索引 **1953 < `FORCE_SPLIT_LIMIT // 2` = 3000** → 命中 v0.7.3 为消除「微小首片」而加的「切点过早」守卫 → `break` → **整块保留 109948 字符**。该块 `prompt ≈ 110K 字符 ≈ 37K~55K tokens` + `预算 16384`(已封顶)= **网关 ≈24576 总量上限的 2.2~2.9 倍** → HTTP 200 + SSE `invalid_request` → 退出 75。**这正是 CLAUDE.md 早已写下的重开触发条件**(「『整块保留』的块实测遭网关拒绝」)——v0.7.3 的守卫与 v0.7.1 的强制切分单独看都对,相撞后把大块从「预算封顶兜底」直接推到「必被拒」,而封顶只能压预算、压不了 prompt。**修法(用户裁决「整块不译、原样保留」而非「令牌感知硬切」)**:硬切会让模型看到括号不配对的 JSON 碎片,改写结构的风险高于收益,且该文件 50.5% 篇幅是机器配置;故 `translator` 新增 `UNSENDABLE_LIMIT = 12000`,`_translate_long` 对 `len(chunk) > 12000` 的块**不送 API、`parts.append(chunk)` 原样保留**,经 `_warn` 输出带 `{source}: ` 前缀的警告。**`markdown.py` 零改动**——那里的 `break` 本就正确地把块保留完整,缺的只是「别送出去」,而 `_warn` 与 `source` 都属编排层(把警告塞进纯文本处理层会破坏分层)。**阈值推导**:24576 − 封顶预算 16384 = 8192 tokens 留给 prompt,按密集 JSON 的保守下界 2.0 字符/token 折算 ≈16384 字符,再留 25% 余量(与 `FORCE_SPLIT_LIMIT` 同一余量口径)→ 12288,取整 12000;该值**刻意高于既有 `test_oversized_chunk_budget_capped` 的 10001 字符夹具**,使预算封顶路径保持可达且该测试零改动通过。282/282 通过(新增 2 项:无空白巨块原样保留 + 警告、恰好等于阈值时仍送 API 以钉住比较符是 `>`);变异测试把 `>` 改成 `>=` 后边界用例立即报警(`assert [] == [16384]`,已核对确有 2 个用例执行而非过滤器落空)。修复后静态重放:24 chunk → **23 送 API + 1 跳过**,送出的最大块 5997 字符、最坏 prompt+预算 15192 tokens(**余量 38.2%**)、**0 块触顶预算**,拼接恒等 True。**真实 API 端到端复跑实测通过**:**退出 0**(修复前 75),stderr **仅一条**警告即新增的那条(带来源前缀、报告 109948 字符),**零**其他警告(无占位符丢失/校验失败/表格行数不一致);`SKILL_zh.md` 209105 字符(源 217835),体检:被跳过的 109948 字符块**逐字节存在且仅出现 1 次**、`@@@` 残留 **0** 处、frontmatter 完好(`---`×2、`name` key 未译、`description` 已译)、代码围栏 源 0 → 译 0、**文件结尾逐字节一致**(`</a2ui-json>`);剔除跳过块后的可译段落 **0 段原样未变**(即其余内容确实都译了),中文占比 2.7%(该文件过半篇幅是机器 JSON,符合预期)。**踩坑**:变异测试用 `sed -i` 改比较符,GNU sed 在 Windows 上把 `translator.py` 整文件行尾由 CRLF 打成 LF(CLAUDE.md 早有行尾告诫,但只针对「脚本批量改写文档」,未覆盖 sed)——已用二进制读写还原为 381 CRLF / 0 裸 LF,`git diff --stat` 复核仍为 +17 行而非整文件重写;**本仓库做变异测试应改用 Edit 工具,不要用 sed**。

巨型 frontmatter 整文件失败修复(2026-11-12):用户报 gh-aw 工作流文件 `azure-devops.md` 翻译退出 75「网关返回错误: 请求参数或格式有误」。系统化排查沿用既有方法论:**静态重放**分块管线(零 API 调用)先证明正文侧完全健康——11 个 chunk、最大块 6000(= `FORCE_SPLIT_LIMIT`)、最大预算 12200,即 v0.7.1/0.7.3 的强制切分与封顶都生效;异常出在 frontmatter:**72471 字符 / 1923 行**,比正文(63666 字符)还大,内容是 `connectors`(65481)+ `import-schema`(6982)的纯机器配置(471 个纯 key、123 个列表项、39 个 URL、正则 `pattern:`、`${{ }}` 模板表达式)。再做**真实 API 单变量探针**:A 完整 frontmatter(prompt 72675 字符 + 8192)→ HTTP 200 + `invalid_request`、0 内容分片、1.4s 速败;B 同模板前 12000 字符 → 成功、2844 分片;C 前 60000 字符 → 成功但**分片数 8193 = 触顶截断**。根因:`_translate_frontmatter` 无条件整块单次调用、预算固定 `MAX_TOKENS_SINGLE=8192`,既不受 `SINGLE_CALL_LIMIT` 约束也不受 `FORCE_SPLIT_LIMIT`/`MAX_TOKENS_CEILING` 保护,而它是 `_translate_document` 的第一个 API 调用,故正文一个 chunk 都没译就退出 75。探针 C 还顺带挖出一条**潜伏 bug**:按实测输出比 ≈0.383 tokens/源字符,frontmatter 超过约 21000 字符(8192 ÷ 0.383)时即使网关接受也会被静默截断,而该路径「不校验、不重译、不回退」,截断无从发现。修法(用户裁决「超阈值不译」而非「分段翻译」):`len(fm) > SINGLE_CALL_LIMIT` 时不送 API、`head = fm` 原样保留,经 `_warn` 输出带 `{source}: ` 前缀的警告(stdin 模式为 `<stdin>`)。阈值复用 `SINGLE_CALL_LIMIT` 而非另立常量:15000 字符正是 8192 预算不截断的上界(15000 × 0.383 ≈ 5745 < 8192),与正文「超过则分段」的既有语义同源。**关键教训**:探针 C 的「通过」是假阳性——只看有没有 error 分片会以为 60000 字符可行,分片数恰好等于 max_tokens 才暴露它其实被截断;判断网关是否接受,必须同时看输出是否触顶。279/279 通过(新增 2 项:巨型 frontmatter 原样保留 + 警告、恰好等于阈值时仍翻译以钉住比较符是 `>` 而非 `>=`);变异测试把 `>` 改成 `>=` 后边界用例立即报警(1 failed、78 deselected,已核对确有用例执行而非过滤器落空)。

ponytail-review finding 2/3 与变异测试(2026-11-11):①`RETRYABLE_STATUS = {408, 412, 429}` 此前只有 412 被覆盖,408/429 无测试——谁删掉 429,限流就不再重试而全套测试仍绿。改法是把三个近似重复的重试测试合并为两个 `parametrize` 用例(可重试 `[408,412,429,500,502,503]`、永久 4xx `[400,401,403,404,422]`),净减 13 行。**关键教训**:第一版参数列表写成 `sorted(api.RETRYABLE_STATUS) + [500, 503]`(从被测常量派生),变异测试实测——删掉 429 后参数列表自动缩成 4 个、**全绿**;从被测对象派生测试数据的测试,永远发现不了被测对象被改坏。改为字面量列表后变异立即报警,注释里写明「改常量必须同时改这里,这正是想要的摩擦」。②`tests/test_api.py` 的 autouse fixture 去掉 RED 阶段残留的 `raising=False`:该参数会静默容忍属性名写错,`api.sleep` 一旦被重命名,打桩失效、测试开始真的等待(套件 3s → 数十秒)且无任何提示;去掉后重命名立刻 `AttributeError`。三项变异验证(删 429 / `api.sleep` 改名 / 去掉 4xx 快速失败分支)全部被捕获,`git checkout` 还原后 277/277 通过(269 + 8 参数化展开)。**变异测试还抓到一次假阳性**:首次跑「sleep 改名」变异时用了 `-k "backoff"`,而用例名是 `test_retry_backs_off_between_attempts`,结果 `36 deselected`、零用例执行却被当成通过——过滤器没命中和测试通过长得一样,必须核对「有用例真的跑了」。

强制切分退化切点修复(2026-11-11,ponytail-review finding 1):v0.7.1 引入的强制切分存在回归——`_split_oversized` 无条件采纳找到的第一个切点,当超长块在前 6000 字符内只有一个极早空白时(如表格行 `"| "` 后接一长串不含空白的单元格:base64/长 hash/压缩 JSON),会切出 **2 字符的微小首片**。该碎片独占一次完整 API 请求(实测 prompt 152 字符、预算 4096),模型对无可译内容返回空白即触发 `API 返回空结果`,重试耗尽后上抛,`translate_file` 映射为**退出码 75 整文件失败**;并附带一条假的「表格行数不一致(原文 1 行,译文 0 行)」警告,且把表格行的 `| ` 标记从行内容上切下来。而这种切分毫无收益:尾巴仍超过 `FORCE_SPLIT_LIMIT`(实测块长序列 `[2, 8011, 2997, ...]`)。**第一版修法(切点过早即放弃切分)经静态重放否决**:它让真实 70KB SKILL.md 的分块从 16 段退化为 14 段并冒出 6416 字符的超限块——因为代码优先找换行,而该块前 6000 字符内唯一的换行在索引 16(占位符令牌之后),阈值判定直接放弃而未尝试空格。**最终修法为降级而非放弃**:换行切点缺失或过早(首片不足 `FORCE_SPLIT_LIMIT // 2` = 3000)→ 退到空格切点;两者都不可用 → 整块保留走预算封顶。两处 `if cut < 0` 统一为同一阈值判断(`-1+1 = 0 < 3000`,原语义自然被包含),净增 0 个分支。269/269 通过(新增 2 项:退化切点整块保留、换行切点过早时回退空格);模糊测试 5000 组 × 4 种 `max_chars` 拼接恒等/无空片/无微小首片全 0 破损,2000 组令牌原子性 0 破损;阈值边界实测首片 2999 不切、3000 起切。退化案例修复后:9 块→8 块、最小块 2→517 字符、最短 prompt 152→1151 字符、首块为完整表格行。真实文件恢复 16 段/最大块 6000/最大预算 12200/**0 块触顶**。真实 API 端到端复跑:16/16 调用成功、退出 0、**零警告**、7m53s,`SKILL_zh.md` 44892 字符、0 处 `@@@` 残留、frontmatter 完好、结尾完整;**代码围栏 18→18**(修复前那次为 18→22,即上下文尾部重发造成的 +2 对重复未复现)——但这是单次运行且分块边界已移动,只能说明该重复与边界位置相关,**不能视为已从机制上消除**。方法论教训:比对分块序列时曾把结论写成硬编码打印文本(无论比对真假都输出「验证结果仍适用」),实际比对为 False;结论必须由计算得出。

重试指数退避修复间歇 412(2026-11-11):用户报「翻译 API 错误: 412 Client Error: Precondition Failed」间歇出现、手动稍后重试即成功,并问是否该加强重试策略。代码核查结论:**412 本就在重试范围内**(`raise_for_status()` 抛的 `HTTPError` 是 `requests.RequestException` 子类,被 api.py 的 except 接住,`RETRY_TIMES = 2` 即三次尝试),真正缺陷是循环内**没有任何 `sleep`**(grep `sleep|backoff|Retry` 零命中)——三次尝试在数十毫秒内打完,网关侧瞬时状态无从消退,故三次全败;用户的手动重试之所以成功,只是因为过了几秒。所以修复方向不是加次数(若 412 源于限流,加次数只会往同一故障窗口塞更多请求),而是**加间隔**:新增 `RETRY_BACKOFF = 1.0` 指数退避(1s、2s)。同时补状态码分类 `RETRYABLE_STATUS = {408, 412, 429}`:这些加 5xx 与网络错误可重试,其余 4xx(如 400 参数非法)立即失败——否则退避会把必然失败的请求从 0.9s 拖到约 4s(该路径 CLAUDE.md 早有「无谓快速重试」记录)。`except requests.HTTPError` 须排在 `except requests.RequestException` 之前(子类优先)。新增 4 项测试(退避序列 `[1.0, 2.0]`、412 重试至上限后抛错、5xx 可重试、400 快速失败且 `sleep` 未被调用)与一个 autouse fixture 拦截 `api.sleep`(否则重试类测试会真等、套件显著变慢;实测最慢用例 setup 仍 0.01s);api.py 改 `from time import sleep` 以便按模块属性打桩,不去污染全局 stdlib。268/268 通过。

v0.7.2 发版工具链与版本号去重(2026-11-11,提交 27475b0):168 个提交中有 10 个(约 6%)纯粹为同步版本号/测试数而存在(如「docs: README 测试数同步 148」、「docs: 同步 README 徽章与 pyproject 版本号至 0.2.1」),本版把「同步数字」从人工改为工具。①`pyproject.toml` 移除 `[project].version`,改 `dynamic = ["version"]` + `[tool.setuptools.dynamic] version = {attr = "md2zh.__version__"}`,`src/md2zh/__init__.py` 成为唯一真源;②加 `[tool.commitizen]`(`name = "cz_customize"`),`cz bump` 一次精确改动 4 个文件各 1 行(`__init__.py`、`[tool.commitizen].version`、README 徽章、CLAUDE.md「当前版本」),`--files-only` 实测不误伤 CLAUDE.md 历史版本记述、不建多余 tag(验证后已完整回滚);③`customize.schema_pattern` 在 Conventional Commits 默认类型上追加本仓库既有的 `release` 类型——**改工具认约定,而不是改 167 个历史提交**,全历史 `cz check` 不合规数由 3 降到 1(仅剩 `dfe98d4`,subject 误粘贴成 `modified:   .gitignore`;不改写已发布历史);④`test_version.py` 由硬编码断言改为 semver 格式 +「`__version__` == 包元数据 version」一致性校验(后者是 `dynamic` 配置失效的哨兵,且 bump 时无需跟改);⑤文档去掉易失数字:删 README `tests-N passed` 徽章(仓库无 CI,静态徽章无法验证且必然陈旧)、正文测试数改「全部测试」、「最新 tag」改「见 `git describe --tags`」,Recent Updates 的历史记载属事实保持原样。**刻意不引入生成式 CHANGELOG**:现有条目含实证数据、根因分析与验证结果,工具生成的一行式摘要是降级,故 `update_changelog_on_bump = false`。commitizen **不列入 dev 依赖**:它要求 `argcomplete<3.7`,与 pipx 的 `>=3.7.2` 互斥——实测装进 anaconda 全局环境会把 argcomplete 降到 3.6.3 并破坏 pipx(已卸载并恢复 3.7.2,`pip check` 复核),故一律 `pipx run --spec commitizen cz ...` 隔离执行。踩坑记录(均已实测纠正):`version_provider = "scm"` 是**只读**的,`cz bump` 无法写版本,须用默认 provider + `version_files`;`bump_map` 在 cz 4.x 必须是内联表,旧字符串写法报 `AttributeError: 'String' object has no attribute 'items'`;**且键值方向必须是 `{正则模式: 增量名}`**——cz_customize 按 `for pattern, increment in bump_map.items()` 消费(`cz/customize/customize.py:42`),写反成 `{增量名: 模式}` 会让它拿 `"MAJOR"`/`"MINOR"`/`"PATCH"` 当正则、永不命中,`cz bump` 报 `NO_COMMITS_TO_BUMP` 而**自动定级静默失效**(2026-11-12 实测:该缺陷已潜伏三个版本,因显式 `--increment` 可用而无人察觉;守卫见 `tests/test_version.py::test_commitizen_bump_map_is_pattern_to_increment`)。**排查方法论**:先跑 `cz bump --dry-run --increment PATCH` 做二分——能算出版本号说明提交收集正常、坏的是增量判定;再直接读 site-packages 源码确认消费方向,不要靠记忆猜配置格式;`name` 若写 `cz_conventional_commits` 会让整个 `customize` 块被静默忽略(表现是所有提交都被判不合规);可执行名是 `cz` 而非 `commitizen`,`--patch` 在 4.x 已改为 `--increment PATCH`。264/264 测试通过;`pip install -e .` 后 `md2zh`/`txt2zh --version` 与包元数据三者一致。另:重装时若 `md2zh.exe` 被占用会报 `WinError 5 拒绝访问` 并整体失败,但 pip 会自动回滚、既有安装健全,不必反复重试。

超长块强制切分(2026-11-11):真实 70KB SKILL.md(seurat-local,爬取页面)单文件翻译退出 75「网关返回错误: 请求参数或格式有误」。系统化排查:先用**静态重放**分块管线(零 API 调用)定位 chunk #1 为 31739 字符却仅 3 行——爬取页面换行被压平、无空行可切,分块器按「不可分割块」整体送译,预算公式 `len*2+200` 触顶 16384;再对同一 prompt 做 max_tokens 单变量探针:4096 ✅(9682 字符,截断)、8192 ✅(20465 字符,仅覆盖 67.5% 源文,截断)、12288 ✅(24218 字符,完整,尾部与源文一致)、16384 ❌(1.0s invalid_request);对照 prompt 17894 字符 + 16384 ✅ → 实锤网关限的是「prompt + max_tokens **总量**」(≈24576 tokens),而非 max_tokens 单项。故 60d5dbb 的常量封顶只治症状:压低了预算,没压低 prompt。又完整译文需约 12137 tokens、12288 仅留 **1.2% 余量** → 单改预算公式是刀尖走路,必须结构性限块长。修复:`markdown.py` 增 `FORCE_SPLIT_LIMIT = 6000`,`pack_blocks` 对超限块按空白边界强制切分(优先换行→大表格按行断开,其次空格→超长单行)。**只在空白处切、不做硬切**:占位符令牌不含空白故切点永不落在令牌内部(硬切会撕碎 HTML 的 `@@@HTMLTAG_n@@@` 令牌并损坏还原),整块无空白时保持完整、由预算封顶兜底;md/html/txt 经 `pack_blocks` 统一生效,`html.py`/`txt.py` 零改动。阈值取 6000 而非 `max_chars` 3000:按 3000 切会使本文件调用数 9→24 并拆碎本可一次译完的大表格;6000 下 prompt+预算约 1.5 万 tokens(≥25% 余量)、输出预算约 5 倍余量(实测输出 ≈0.383 tokens/源字符)。263/263 测试通过(新增 6 项切分语义 + 1 项本 bug 回归守卫;3 个既有「超限块保持完整」测试原样通过,因其语料为无空白串);唯一改写的既有测试是 `test_oversized_chunk_budget_capped`(改用无空白块,以保留封顶路径覆盖)。模糊测试 3000 组随机输入 × 5 种 `max_chars`:拼接恒等 0 破损、无超限片、无空片、无死循环。真实 API 端到端复跑:16/16 调用成功、退出 0、**零警告**、7m14s,`SKILL_zh.md` 生成(67070 字节 / 42851 字符,源 70428);体检:0 处 `@@@` 残留、frontmatter 完好(`name` key 未译、`description` 已译)、结尾完整(「## 更新」小节)、中文占比 26%。重复率对照:同口径下**源文**长句重复率 35.54%(爬取页面每节重复引用同一片段),**译文**仅 5.85% → 未见切分引入的成规模重复;唯一残留痕迹是代码围栏由源文 18 处增至译文 22 处(+2 对 `hclust`/`Seurat`),系模型在切分边界重发「上下文参考」尾部所致(既有已知限制:模型可能不遵守『不得输出上下文参考』硬约束),范围有界。

特大块预算封顶与网关错误透出(2026-11-11,提交 60d5dbb/b3e3e09):真实 139KB SKILL.md(含约 19K 字符巨型表格)单文件翻译连续 3 次退出 75(「API 返回空结果」)。系统化排查:最小探针/frontmatter/静态可疑 chunk 单发均通过 → 带仪表重放整条管线定位第 21 号调用(prompt 19982 字符、预算 38106、0.9s 三次重试速败)→ 重放落盘 prompt 抓原始 SSE,实锤网关返回 HTTP 200 + `invalid_request` 错误分片(38106 被拒),同 prompt 预算 16384 正常流式(1878 内容分片,输出以 `|` 开头证实巨表)。根因:不可分割超限块的预算公式 `len*2+200` 无封顶,超出网关 max_tokens 上限;次因:SSE 解析器静默跳过不含 `choices` 的 error 分片,误报「空结果」且无谓快速重试 3 次(无退避)。修复:①translator 增 `MAX_TOKENS_CEILING=16384` 封顶(新测试锁定封顶、原缩放测试不回归);②api 对 error 分片透出「网关返回错误: {消息}」(新测试锁定)。256/256 测试通过。真实 API 端到端复跑:42/42 调用成功、零警告,SKILL_zh.md 正常生成(147KB、无 @@@ 残留);封顶路径实际救回 4 个大块(#21/#33/#35/#40,原公式将分别请求约 38.1K/16.6K/24.6K/17.2K,首次运行在 #21 即中止故后三者此前从未被触达),#21 返回 14775 字符完整表格译文(未触顶截断)。

批量重复条目去重(2026-11-11,提交 55d28b0/17ace3a):`run_batch` 入口增加 `dict.fromkeys` 保序去重——此前 filelist 中同一文件出现多行且译文尚不存在时,各行均通过存在性前置检查并进入线程池,worker 双查(translator.py:81)均早于任一方写盘,导致重复调用 API(进程内双译竞态);现同一文件单次运行至多一个任务,汇总按文件计一次(重复条目的「跳过/成功」不再按行重复计,如译文已存在的重复行由「跳过 2」改为「跳过 1」);`--force` 仍为显式覆盖,单文件模式与 worker 双查逻辑不变。新增 2 项测试锁定语义(重复条目仅翻译一次、译文已存在重复条目跳过计一次),254/254 通过。跨进程并发(两个 md2zh 进程跑重叠列表)的 TOCTOU 竞态仍在,无锁文件(YAGNI 裁决)。顺带环境修复:发现 anaconda 中 md2zh 为非可编辑安装(site-packages 副本遮蔽 `src/` 改动,此前测试实际运行的是安装副本),清理 pip 卸载中断残留(`~d2zh` 垃圾目录)后重装 `pip install -e .`,导入直指 `src/`,`md2zh`/`txt2zh` CLI 入口实测正常。

v0.7.0 批量前置判断顺序优化:6028b50..ea9f092 共 6 个提交(规格 + 计划 + 任务 1-3 实施 + 终审修复波),本提交为发布文档与版本号同步;252/252 测试通过。`run_batch` 前置判断顺序改为「译文已存在(非 `--force`)→ 忽略名单 → 提交线程池」:已存在译文的文件在主线程 1 次 stat 即跳过,不再做忽略匹配与线程池提交(重跑场景效率与命中率分布对齐);`translate_file` 保持不动(worker 内双查防 TOCTOU、供 run_single 复用)。语义变更(用户裁决):交叉情形(译文已存在且命中忽略,非 force)由计「忽略」改为计「跳过」;跳过警告由随完成乱序改为前置按文件列表顺序;源文件已删但译文存在由「失败(66)」改为「跳过」。终审修复波:锁定 `--force` 忽略优先的汇总断言、术语统一为「忽略列表」。真实 API 手工验证(增量重跑场景)5/5 实测完成:①首轮批量 2/2 成功;②重跑跳过 2/2(跳过警告前置按序输出,退出 0);③交叉情形(译文已存在且命中忽略)计「跳过 1、忽略 0」;④`--force` 重译成功;⑤`--force` 下忽略优先不变(命中忽略文件仍计「忽略」)。发布门槛通过。

v0.6.0 多格式支持(HTML/TXT):74e59b3..6a38b20 共 17 个提交(规格 + 计划 + 任务 1-6 实施与审查修复 + 终审修复波 + 验证结果回填),247/247 测试通过(含合并结果复验)。CLI 从仅 .md 扩展为多格式翻译工具:格式按扩展名推断(`.md/.markdown`、`.html/.htm`、`.txt`;未知扩展名回落 md,非 .md 文件不再拒绝),新增 `--format md|html|txt` 显式覆盖(stdin 模式缺省 md;批量模式显式值全局覆盖、缺省逐文件推断)与 `txt2zh` 命令别名(同一入口,usage/--version 随入口名显示,非别名回落 md2zh)。新增格式注册表(formats.py)与 HTML/TXT 适配器:HTML 经引号感知状态机单遍扫描——标签/属性/注释/doctype/实体与 script/style/pre/code 原始块占位隔离(还原字节级保真,不引入解析器),校验新增 `check_html_text`;提示词约束按格式分派(md 默认输出逐字节不变);共享分段工具抽取(pack_blocks/split_blank_lines);translator/api 按 `fmt` 贯穿分派(内部缺省回落 md)。实施与审查期修复:块级译文首尾空白回挂(原仅末尾,HTML 令牌边界分段暴露块首空白丢失)、`_find_close` 改定宽切片比较(修复 `text.lower()` 偏移错位致静默 HTML 损坏)。保护机制经 spike 实证(正则与 html.parser 方案否决,自研状态机 16/16 陷阱语料 + CRLF 页面全 PASS)。已 fast-forward 合并回 main、功能分支已删除,终审修复波闭环,已推送 origin 并打 tag v0.6.0。真实 API 手工验证(规格 §6 全部 6 项)实测完成:①HTML 单文件——标签/属性/实体字节级完好(`title="a &gt; b example"`、`href="/docs?a=1&b=2"` 原样)、script/style/pre 原样、文本节点全译、0 警告、无 @@@ 残留;②TXT 直通正确(术语 API/SDK 保留);③stdin `--format html` 退出 0、stderr 空、输出与文件模式一致;④重装后 `txt2zh --version` = `txt2zh 0.6.0`;⑤混合格式批量(md/html/txt)3/3 成功、退出 0、乱序输出、零警告;⑥md 回归 0 警告。发布门槛通过。

v0.5.0 `--ollama` 本地后端:dfd1e91..77f02a9 共 10 个提交(规格 + 计划 + 任务 1-4 实施 + 终审修复波与口径同步),164/164 测试通过。新增 `--ollama`:改用本地 ollama 的 OpenAI 兼容端点(`http://localhost:11434/v1`,模型 `index-translate-9b:latest`)离线翻译,api 层按标志省略 B 站特有的 `chat_template_kwargs` 与 User-Agent 要求;`ollama` 布尔标志经 cli→translator→api 贯穿(translator 线程池逻辑不变);cli 层冲突检测:与显式 `--api-base`/`--model`/`-c N(N≠1)` 冲突报错退出 64(`-c 1` 合法),并在 CLI 层强制单线程(`max_threads=1`)。终审修复波:边界透传守卫测试(frontmatter+分段长文)、`-c N≠1` 冲突语义(用户裁决)、文档回填与 .gitignore 真实 API 产物忽略。已 fast-forward 合并回 main,已推送 origin 并打 tag v0.5.0。真实 ollama 手工验证:规格 §6 全部 6 项实测完成。第 1/2/4/6 项(单文件 34s、stdin 17s、三组冲突均退出 64、无 @@@ 与 `</think>` 残留);真实 README 单文件复验(译文 8.8KB)0 警告、退出 0,总耗时 >120s 未触发超时——120s 为单次请求上限,首次调用含模型加载,超时风险集中于单个超限块的单次推理(实测未见);第 3 项 filelist 批量:3 文件 31s 全部成功、单线程顺序输出、汇总「成功 3」零警告、译文无残留;第 5 项停服:终止 ollama 进程后运行,重试耗尽退出 75(13s,stderr 报 WinError 10061 连接拒绝),服务恢复后连通正常。

v0.4.0 filelist 批量多线程:bbbc777..b48ec5b 共 10 个提交(设计/计划 + 任务 1-4 实施与审查修复),本提交为文档同步;148/148 测试通过。新增 `-c N, --max-threads N`(默认 10,仅批量模式生效);`run_batch` 改 ThreadPoolExecutor 并行:忽略命中前置不提交、译文路径完成即输出(乱序)、未知异常兜底计失败;批量 stderr(线程内与主线程)统一经模块级锁 `_warn` 串行化;终审修复:任意基类异常(KeyboardInterrupt/下游管道关闭)取消未启动任务后重抛——此前管道关闭时 run_batch 未关停线程池,atexit 哨兵排在任务队列尾部,进程退出前会译完整批剩余文件,现已闭环并由 broken_pipe 测试锁定。汇总与退出码契约不变;已 fast-forward 合并回 main 并推送 origin,已打 tag v0.4.0。真实 API 复验(opencode 130 文件,`-c 5`):成功 117、跳过 13、失败 0,完成即输出(乱序)与 stderr 无行间交错;3 块「占位符丢失」警告(2.6%,不回退语义既定取舍)。

v0.3.0 修复重译开关与不回退语义:0e8aa87..880c704 共 7 个提交(计划 + 任务 1-2 实施),本提交为文档同步;129/129 测试通过。--repair N 开关(默认 0);校验失败一律采用译文,不再回退原文。真实 API 复验:opensre 默认 repair=0 无「保留原文」警告、链接失败块仅 1 次「校验失败,采用译文」警告(默认不重译生效),该块为中译文且无 @@@ 残留;SKILL.md 0 警告;观察项 --repair 2:重译(1/2)→(2/2)→耗尽,链接类重译仍不收敛(与历史一致),耗尽后采用译文。

v0.2.5 frontmatter 校验移除:d83ee6f..4175751 共 2 个提交(计划 + 任务 1 实施),本提交为文档同步;124/124 测试通过。frontmatter 翻译后不再校验,译文直接采用。真实 API 复验:SKILL.md 0 警告,frontmatter 全译为中文(key 与 --- 标记完好,折叠标量续行不再误判);opensre_system_prompt.md 回归:加黑 0、链接 1 块(v0.2.3 已知错位残余,≤1 达标)。

v0.2.4 重译计数器修复与加黑校验移除:7777b6b..ca43b2a 共 3 个提交(规格/计划 + 任务 1-2 实施),本提交为文档同步;127/127 测试通过。真实 API 复验(opensre_system_prompt.md):失败块 2→1,加黑类 1→0(验收达标),链接残留 1 块为 v0.2.3 已知占位符错位残余(≤1 达标);计数器序列为 重译(1/2)→重译(2/2)→重译耗尽,无越界。

v0.2.3 链接 URL 占位符化与提示词稀疏化:9896253..20f5945 共 3 个提交(规格/计划 + 任务 1-2 实施),本提交为文档同步;128/128 测试通过。链接 URL 以 @@@URL_n@@@ 物理隔离(模型不可见),提示词格式约束并条去枚举;真实 API 验证:失败块 4→2(加黑 3→1),链接残留 1 块为多链接占位符错位(URL 改写已结构性杜绝),已裁决随行发布。

v0.2.2 上下文占位符泄漏修复:2dff2fa..913c0b8 共 3 个提交(规格/计划 + 任务 1-2 实施),本提交为文档同步;123/123 测试通过。长文分段上下文发送前还原占位符(占位符令牌不进 API 请求),提示词追加上下文隔离硬约束,消除「出现未知占位符」整块回退根因。

v0.2.1 警告补文件上下文:295781c..9b637d5 共 5 个提交(规格/计划 + SDD 3 任务 × 实施/审查),120/120 测试通过。块级修复的两条警告(校验失败重译、重译耗尽保留原文)补 `{路径}: ` 前缀,批量模式下可定位问题文件;stdin 模式显示 `<stdin>`;`source` 为空(内部直接调用)时保持原格式。

v0.2.0 忽略列表功能:29091d2..0c42ffa 共 18 个提交(SDD 6 任务 × 实施/审查 + 4 次审查修复波),114/114 测试通过,opus 全分支终审 "Ready to merge: Yes",已推送 origin/main 并打 tag v0.2.0。`--filelist` 批量模式自动读取当前目录 `.translateignore`(精确路径 + `**`/段内通配,`UTF-8-sig→GBK` 回退,非法规则警告降级),命中文件略过并计入「忽略」汇总。

v0.1.0 初版完成:12 个任务全部落地(20 个提交,主分支 main),终审 "Ready to merge: Yes",76/76 测试通过,真实 API 手工验证 5/5。执行期经审查修复的计划缺陷:嵌套反引号围栏截断、分段分隔符颠倒、源文奇数加黑校验死锁、提示词装配重复、分段边界焊接/超限块预算/修复循环重复、User-Agent 412、SSE 非 dict 分片防护、换行保真、BOM 文件列表。

同日发布至 GitHub:添加远程 origin(https://github.com/wzlu/bilibli-translator),main 建立上游跟踪并推送全部 21 个提交;发布版 README 改写、CLAUDE.md、docs/ 与 references/ 由未跟踪转为入库(提交 0c3b03a)。

同日完成 stdin 管道过滤器与 unix-cli 审计修复:新增 `md2zh -`(stdin 读入、译文写 stdout,字节保真输出);unix-cli 44 规则审计修复 SIGPIPE 静默退出(141,flush-through + errno 感知)与 `--help` 示例;88/88 测试通过。SDD 全流程:3 任务 × 实施/双重审查 + opus 全分支终审 "Ready to merge: Yes"(修复波后),推送 origin/main(提交 5eb2da4..86fcb14)。

## Important Notes

- **`references/call_api.py` 是参考实现,不得修改**
- stdin 模式注意:`--force` 为 no-op;纯空白输入静默退出(退出 0、无输出,不调用 API);输出统一 LF(与文件模式行尾保真不同);`run_stdin` 的断管/读写错误分支无专属测试(行为经 main 处理器等价覆盖)
- 已知限制(终审裁决随行发布):SSE `delta` 为非 dict 时的极端畸形分片未防护(与参考实现同款);表格行跨表按全局下标配对、紧凑表格 `|--|--|` 不识别等启发式边界——最坏后果为无谓重译或该块以损坏译文写出(警告提示),损害有界。**重开触发**:真实网关出现非 dict 的 `delta` 分片并导致崩溃(而非被静默跳过);或一次真实批量中表格/占位符类校验误报率明显超过 v0.4.0 实测基线(3/117 ≈ 2.6%)
- v0.3.0 已知限制(终审分流随行发布):`repair` 为负值的库级误用会静默产出空译文(CLI `choices` 已拦截,仅直接库调用可达);校验失败被采用的块可能残留字面 `@@@...@@@` 令牌(不回退语义的既定取舍,实测无残留);stdin/批量模式的 `repair` 透传无经 `main()` 的专属测试(与文件模式同构,行为经代码核验与 file 模式测试覆盖)。**重开触发**:md2zh 被当作库(而非仅 CLI)使用——届时给 `repair` 加下界校验;或实测译文出现残留 `@@@` 令牌;或改动 stdin/批量的 `repair` 透传路径时补经 `main()` 的专属测试
- v0.4.0 已知限制(终审随行发布):批量模式 Ctrl+C/下游管道关闭后,运行中的请求至多延续重试×超时(最坏约 6 分钟)进程才退出(**2026-12-14 修订:取消令牌落地后,心跳/正常流的在飞 worker 秒级收尾(残留 = 当前流式行/chunk 边界 + 退避 sleep ≤2s);流静默(无任何行到达)时最坏 = 120s 读超时 + ≤2s 退避——取消检查为行粒度,静默期须等读超时抛错才进 except 短路;整体仍远优于原「约 6 分钟」口径**;未启动任务已取消,`test_run_batch_broken_pipe_cancels_pending` 锁定该语义);`-c` 无上界(线程按文件数懒创建,用户自限);批量译文路径完成即输出、顺序不定(按设计);两个时序测试依赖 0.5s/0.05s 时差(10 倍余量,复跑稳定);真实 API 复验实测 3/117 块「占位符丢失」(INLINE 令牌,采用译文并警告,不回退语义既定取舍)。**重开触发**:取消令牌已于 2026-12-14 落地(见 Recent Updates),该触发条件已兑现;或时序测试在 CI/慢机器上出现 flaky(届时改为事件驱动而非依赖 sleep 时差)
- v0.5.0 已知限制(终审观察项随行发布):本地 ollama 模型 thinking 输出会消耗 max_tokens 预算(超长输出可能被静默截断,finish_reason 未检测);120s 超时对本地慢速推理余量有限;代理环境下 localhost 请求未豁免 HTTP_PROXY(如需直连需自行设置 no_proxy)。均为本地后端边缘行为,损害有界。**重开触发**:换用更大或更慢的本地模型;或 ollama 模式实测出现译文截断或超时退出 75;或代理环境下用户报 localhost 连接失败
- v0.7.0 已知限制(终审随行发布):目录名恰好为 `*_zh.<扩展名>`(如 `a_zh.md` 是目录)时,前置 exists 会将其误判为已存在译文而跳过(§4.3.3 同型病理,重命名目录即恢复);跳过警告在批量模式统一前置输出,不再与完成输出交错(按设计)。**重开触发**:真实出现该命名冲突(用户报「明明没有译文却被跳过」)——修法是把前置 `exists` 换成 `isfile`,一行;跳过警告前置为按设计,不改
- v0.6.0 已知限制(终审随行发布):HTML 属性(alt/title/placeholder)不译,`lang`/`meta` 不改写;HTML5 双重转义态(如 script 内 `<!--<script>`)与 textarea/title 的 RCDATA 语义不特判,CDATA 内含 `>` 在首个 `>` 截断;正文以 `<`+字母 开头(如 `<apple`)误判为标签,最坏该段误保护不翻译;畸形 HTML(未闭合标签/引号)余文不保护地进入送译文本(protect→restore 往返恒等;译文若改写余文将触发裸字符校验警告);模型可能自造 `**` 等非 HTML 格式标记(提示词硬约束缓解,校验无法拦截);源文字面 `@@@...@@@` 与占位符令牌冲突概率极低(与 md 同取舍);minified HTML 依赖占位符令牌边界分段,超长单块在无空白切点时保持完整(按块长缩放输出预算并封顶);未知扩展名回落 md;`txt2zh` 调用的 stderr 前缀仍为 `md2zh:`;库级 fmt 非法值仅库调用可达。**重开触发**:出现需要翻译 `alt`/`title` 的无障碍需求;或真实 HTML 语料出现被误保护而整段未译(用户报「某段没翻译」);或 minified HTML 的超长单块触发截断类校验警告
- 忽略列表已知限制(规格 §11):无 `**` 的相对模式可能轻微过匹配段边界(如 `docs/a*.md` 会命中 `xdocs/a.md`);含字面 `*`/`?` 的路径按通配处理;不支持 `!` 反排除与逐目录继承;目录模式为直接子文件语义(与 ds-translator 追加 `**` 的递归行为略有差异)。项目根 `.translateignore` 为用户本地文件(已入 .gitignore,不入库)。**重开触发**:用户确实需要 `!` 反排除或逐目录继承(届时再引入,避免现在做无人用的功能);或出现过匹配导致文件被意外跳过(stderr 的「忽略」行可审计)
- v0.7.1 已知限制(特大块预算封顶,0.7.5 起作用域收窄):封顶仅对「无空白切点因而无法强制切分」的块生效(HTML 令牌块、无空白病理串);此类块超过 `UNSENDABLE_LIMIT` 已改为原样保留不译,故封顶路径实际作用域收窄到 6000~12000 字符区间;该区间内译文若超出预算仍会被截断(finish_reason 未检测,块级校验警告为唯一提示)。封顶值与 `FORCE_SPLIT_LIMIT` 均为公共网关实证推导值,网关规格变化需重校
- v0.7.1 已知限制(强制切分,0.7.5 修订):切点只识别换行与空格,不识别制表符——仅含 tab 分隔的超长块(如 TSV)无切点;换行切点缺失或过早(首片不足 `FORCE_SPLIT_LIMIT // 2` = 3000 字符)时退到空格切点,两者都过早则**整块保留**——这是为了消除「微小首片」回归(2 字符的 `"| "` 碎片会独占一次 API 调用,模型返回空白即触发「API 返回空结果」→ 整文件退出 75)。整块保留后若超过 `translator.UNSENDABLE_LIMIT = 12000` 则**不送 API、原样保留并警告**(0.7.5 起;此前无条件整块送译,压缩 JSON 实测被网关拒 → 退出 75),未超过则回到预算封顶路径;超过 6000 字符的大表格按行拆分后各片独立校验(片段内行数/列数自洽,不产生额外警告),但译文片段不含表头行,术语一致性依赖既有的前段上下文参考。**重开触发**:出现以 tab 为主要分隔的超长输入(TSV 类);或用户报「压缩 JSON / 长 hash 段落没翻译」且确实需要译——届时引入令牌感知的硬切(0.7.5 已评估并由用户裁决不做:硬切使模型看到括号不配对的 JSON 碎片,改写结构的风险高于收益,且该文件实测 50.5% 篇幅是机器配置);或大表格拆片后出现术语不一致的用户反馈
- 无空白超大块不译已知限制(0.7.5):阈值 12000 是「网关总量 24576 − 封顶预算 16384 = 8192 prompt tokens,按密集 JSON 保守下界 2.0 字符/token 折算 16384 字符,再留 25% 余量」的推导值,**非网关直接标定**;实测英文 markdown 的 prompt 在 17894/19982 字符 + 16384 预算下均被接受(即真实比率 ≥2.2~2.4),故 12000~约 17000 字符之间存在「网关其实会接受、但被本工具跳过不译」的区间——偏保守是有意的(跳过只损失翻译覆盖率并有警告可审计,送过头则整文件退出 75)。**重开触发**:用户报大量 12000~17000 字符的无空白块被跳过(届时把阈值上调到实证接受的 17000,或引入真实 tokenizer 按 token 数而非字符数判定)
- 批量 hang 三修复已知限制(2026-12-14):`STREAM_DEADLINE=600s` 对 `--ollama` 慢硬件的合法慢流存在误杀窗口(12200 token 预算在 ~20 token/s 推理即达 600s——16384 预算对应 ~27 token/s;纯 CPU 推理 5~15 token/s 必触发;云端健康 chunk 实测 30~90s、余量 ≥6 倍)——**重开触发**:ollama 实测合法流被「流式响应超时」截断重试(届时随 max_tokens 缩放或加 CLI 开关);取消检查点为「尝试顶部/流式逐行/chunk 边界」,退避 sleep(≤2s)与流静默期不感知取消(sleep 不可打断;静默期无行可查,最坏等 120s 读超时进 except 短路,不修);带超时等待的 ~50ms 信号切片轮询是 CPython Windows 实证行为而非文档承诺(`test_run_batch_ctrl_c_reaches_main_and_cancels_workers` 行为测试钉住);主线程 O(1) 完成通知(done-callback+Queue)**无套件内自动哨兵**——判别性时序测试不可构造(瞬时 fake 被批量收割摊平、慢 fake 被 worker 地板掩盖,实测踩过),机制证据在 `temp/bench_wait_vs_queue.py`(wait() 100 万 futures 单轮 0.61s vs Queue O(1)),**重开触发**:任何人把主线程等待改回 `wait`/`as_completed` 轮询时,必须重新评估百万级 O(pending)/轮成本;百万级 filelist 仍一次性 submit 全部 futures(178 万行实测私有内存 ~1.1GB,有界未动)——**重开触发**:用户反馈超大列表内存不可接受(届时改有界提交/生成器消费)
- 504 长退避已知限制(2026-12-24):`GATEWAY_TIMEOUT_BACKOFF=5.0` 为经验起点,未按 504 恢复窗口实测标定(412 有「数秒恢复」实证,504 无);若 504 源于后端确定性超时,任何退避/重试都不收敛,3 次尝试后仍整文件退出 75。**重开触发**:用户报 504 重试仍全败(届时上调退避基数或给 504 增加重试次数);或实测 504 恢复窗口量级(届时按实证重新标定)
- v0.7.1 已知限制(批量去重):去重按路径字符串精确匹配,同一文件的不同写法(`a.md` 与 `./a.md`、Windows 大小写差异)不去重——罕见且损害有界(多一次 API 调用,原子写保证结果正确);跨进程并发竞态需锁文件才能根治,维持 YAGNI 裁决。**重开触发**:两个 md2zh 进程并发跑重叠列表成为真实用法(届时加锁文件);或用户列表混写 `a.md` 与 `./a.md` 导致重复翻译(届时改用 `os.path.normcase`/`normpath` 归一后再去重)
- **已明确推迟的决策(2026-11-11):永久性 API 错误的退出码语义**。现状:永久错误(参数非法、`--api-base`/`--model` 写错)与瞬时错误同样映射为退出码 75「API 临时不可用」,而 sysexits 的 75 语义是「请稍后重试」,存在偏差。**推迟理由**:①实测该网关的永久错误一律以 **HTTP 200 + SSE `error` 分片**(`invalid_request`)返回,不是 HTTP 4xx——`api.py` 新增的「非可重试 4xx 快速失败」分支针对的是**尚未观测到**的情形,唯一实测到的真实 4xx 是 412 且属瞬时;②要正确分类必须区分「本工具的 bug(如预算公式导致 `invalid_request`)」与「用户配置错误」,**分错会把用户引向排查命令行而不是报 bug**——这个三阶效应比粗粒度但诚实的 75 更糟;③新增退出码需同步 cli 映射 + README 表 + 本文件契约 + 测试,而当前无外部消费者(未发布 PyPI,靠 git clone 安装),收益不成立;④用户本轮的诉求是修间歇 412,扩到退出码体系属 scope creep。**推迟期间的默认行为**:永久错误继续退出 75(脚本按「非 0 即失败」处理不受影响;按 75 重试的脚本会对必然失败的请求多重试几次,浪费但无害)。**重新评估触发条件**(满足任一即重开):观测到永久错误以真实 HTTP 4xx 返回;或发布到 PyPI / 出现按退出码分支的外部脚本;或有用户反馈「对必然失败的请求反复重试」造成实际困扰。**可逆性**:双向门(改动量 <1 小时;采「新增码」而非「改 75 语义」即向后兼容),故不需要现在决定
- 巨型 frontmatter 已知限制(2026-11-12):超过 `SINGLE_CALL_LIMIT`(15000 字符)的 frontmatter **一律不译、原样保留**,即使其中确有人读散文(如 gh-aw 的 42 条 JSON-schema `description`)也整块跳过——粒度是「整个 frontmatter」而非「按 key 挑散文」,因为没有 YAML 感知的价值判断;阈值 15000 是「8192 预算不截断」的推导值,不是网关 token 总量的直接标定值,故 15000~约 60000 字符之间存在一个「网关其实会接受、但译文必然被静默截断」的区间,现在统一走不译(比静默截断诚实)。**重开触发**:出现以散文为主的大 frontmatter 语料(用户报「frontmatter 里的说明文字没翻译」)——届时引入 YAML 感知的分段(仅译 `description`/`prompt` 类 value,其余原样),并给 frontmatter 补最低限度的结构校验(行数与 `---` 标记);或网关上调总量上限使 8192 预算能覆盖更长 frontmatter
- 行尾提示:本仓库除 `LICENSE` 外**全部文件为 CRLF**,且无 `.gitattributes` 约束。用脚本批量改写文档/源码时必须按 `\r\n` 切分并以 `\r\n` 回写(读 binary→decode→`split("\r\n")`→`join("\r\n")`→写 binary);若按 `\n` 切分再拼接,追加的文本会落在行尾 `\r` 之后,产生嵌在行中的裸 CR 并把整文件行尾打乱(2026-11-11 实测踩过,`git diff` 表现为整文件 165 行全改而非预期的 9 行)。改完用 `git diff --stat` 核对改动行数是否符合预期。另:bash heredoc 传递含反斜杠的 Python 源码不可靠(2026-11-12 实测 `\n` 被吃成真换行,导致插入的测试出现语法错误),生成脚本一律用 Write 工具落盘再执行、不走 heredoc
- 环境提示:anaconda 全局 pytest-asyncio 插件会产生 `PytestDeprecationWarning`(非本项目代码所致);Pyright 对可编辑安装的 `md2zh` 导入解析警告同理可忽略;确认安装为可编辑(`python -c "import md2zh; print(md2zh.__file__)"` 应指向 `src/`)——非可编辑安装会遮蔽源码改动,修复用 `pip install -e .`(2026-11-11 曾发现并修复一例)
- 重装提示(2026-11-11 实测):`pip install -e .` 若遇 `d:\anaconda3\scripts\md2zh.exe` 被占用会报 `WinError 5 拒绝访问` 并整体失败,但 pip 会自动回滚,**既有安装不受影响**(`pip show md2zh` 与 `md2zh --version` 仍正常);不要因此反复重试或手工删 site-packages,先确认安装是否已健全。`site-packages` 下 `~` 开头的垃圾目录属其他包(websockets/pydantic_core/yaml)的历史残留,与本项目无关
- 提交信息门禁:`pipx run --spec commitizen cz check --rev-range <上一个 tag>..HEAD`。全历史范围(`v0.1.0..HEAD`)会稳定报 1 条——`dfe98d4`(subject 误粘贴成 `modified:   .gitignore`),改写已发布历史代价过高故保留原样;日常只需校验新增提交
- 远程仓库:https://github.com/wzlu/bilibli-translator(main 跟踪 origin/main,最新 tag 见 `git describe --tags`,不在文档中硬编码);`temp/`、`reports/`、`.superpowers/` 由 .gitignore 忽略,`.serena/`、`.pytest_cache/` 有意不入库
