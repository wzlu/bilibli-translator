# 变更日志

本项目所有值得注意的变更都将记录于此文件。

格式基于 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/),
本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [0.9.0] - 2026-12-25

### 新增

- `-v/--verbose` 诊断开关(用户需求):模块级标志 `api.VERBOSE`(默认关闭,main() 派发前设置一次),打开后在 stderr 追加两类诊断——API 重试/退避细节(每次重试前打印「第 N/M 次尝试失败: <原因>; X.Xs 后重试」,X 为 jitter 后实际值,长退避 5m/10m 期间可见)与块级翻译进度(frontmatter/单次/分段各一行:字符数、输出预算、`{source}: ` 来源前缀,stdin 为 `<stdin>`)。stdout 数据契约不变,默认输出逐字节不变。跨层 stderr 串行化:translator._warn 与 api._vprint 共享 `api._stderr_lock`(opuse 终审实证:两层独立锁时跨层并发可交错 328/400 行)。316/316 测试通过(新增 12 项,含跨层交错 RED→GREEN 守卫)。

## [0.8.0] - 2026-12-24

### 新增

- CLI 补齐 unix-cli 规范项:`-V` 短选项(等价 `--version`);`--help` 末尾增加「报告问题」入口(GitHub Issues 链接);`--version` 输出补版权与许可证行(GNU 格式,首行「程序名 版本」不变,自动解析兼容)。303/303 测试通过(新增 3 项)。

## [0.7.8] - 2026-12-24

### 变更

- 412 前置拒绝的退避策略与 504 对齐(2026-12-24,用户裁决):HTTP 412/504 共用专属计划 `GATEWAY_TIMEOUT_BACKOFFS = (25, 50, 300, 600)`(25s/50s 快速两轮 + 5m/10m 长退避,4 次重试、5 次尝试);408/429/其余 5xx/网络错误保持 1s/2s 短计划,可重试状态码集合不变。300/300 测试通过(412 移入长计划耗尽参数化 [412,504],412 退避序列与 jitter 期望同步长计划);变异测试报警(`in (412, 504)` 改回 `== 504` 被 412 用例捕获)。

## [0.7.7] - 2026-12-24

### 修复

- 504 网关超时重试退避加长、可取消、带抖动(2026-12-24,用户实测驱动):504 重试改为**专属计划** `GATEWAY_TIMEOUT_BACKOFFS = (25.0, 50.0, 300.0, 600.0)`——25s/50s 快速两轮 + 5m/10m 长退避,共 4 次重试、5 次尝试。演进链:首版按瞬时 412 标定的 5s/10s 经用户实测不足 → 上调 5 倍至 25s/50s → 仍不足 → 追加 5m/10m;网关 504 意味着已放弃等待后端、后端仍在忙/过载,秒级退避不足以让故障窗口消退,恢复窗口可达分钟级。退避等待由不可打断的 `sleep` 改为 `cancel.wait(timeout)`(cancel=None 仍走 sleep,单文件/stdin 行为不变):长退避下不可打断的 sleep 会让批量 Ctrl+C 残留可达 10 分钟,与 2026-12-14 落地的「秒级收尾」口径相悖;退避上扩 0~50% 随机量 `uniform(1.0, 1.5)`,下限保持标定基数不被稀释——`-c 500` 批量齐步退避会在恢复瞬间齐步重试、集中冲击刚恢复的网关(「退避无 jitter」的既有 shortcut 台账随实现落地消除)。300/300 测试通过(新增 4 项:混合 504→502 序列钉住按最近一次错误逐次评估、退避中取消唤醒、批量主路径 cancel 非 None 未置位等满返回 False(覆盖完整 4 轮计划)、jitter 上扩与边界;另补 504 计划耗尽 5 次尝试与序列字面值钉死;经 CodeBuddy 外部全代码评审补上批量主路径测试盲区);变异测试报警(删 jitter、cancel 分支改回裸 sleep、删 5m/10m、耗尽判定改 `>` 均被捕获)。已知取舍:5m/10m 仍未按 504 恢复窗口精确标定(412 有「数秒恢复」实证,504 无),确定性 504 下任何退避都不收敛、5 次尝试后仍整文件退出 75;单请求总最坏 5×120s + (25+50+300+600)×1.5 ≈ 34 分钟。

## [0.7.6] - 2026-12-14

### 修复

- 批量模式无限 hang 且 **Ctrl+C 完全无反应**(2026-12-14 现场实证:`--filelist` 1786114 行 + `-c 500`,进程自 7:46 运行、CPU 累计 4h21m、私有内存 1.1GB、netstat 1134 个 CLOSE_WAIT):三个独立缺陷叠加,经 py-spy 三次栈快照 + 远端 IP 对比定位。① **SSE 流无总时长上限**:主线程外唯一在飞的 worker 卡在 `iter_lines → ssl recv`,`timeout=120` 只约束单次 socket 读,网关心跳字节在每个 120s 窗口内到达即可无限续命(SSE 注释行/空行被过滤跳过但已重置读超时);两次快照间远端 IP 由 218.60.18.x 变为 221.204.56.92,证明处于「停滞→超时→重连」慢循环或心跳续命中。新增 `api.STREAM_DEADLINE = 600`(5×REQUEST_TIMEOUT;健康 chunk 实测 30~90s、余量 ≥6 倍,同时为 `--ollama` 慢硬件合法慢流留空间),流循环逐行检查 monotonic,超限抛「流式响应超时」走既有重试轨道。② **主线程等待不可中断**:499 个 worker 已空闲、队列已空,主线程停在 `as_completed` 的**无超时** `Event.wait()`——Windows 上无超时锁等待是 INFINITE 内核等待,Ctrl+C 的信号标志永远得不到检查;带超时的等待以 ~50ms 切片轮询信号,可中断(信号可达性的分水岭)。`run_batch` 主线程改为 done-callback 入队 + `Queue.get(timeout=WAIT_POLL_INTERVAL=0.5)` 定时取件(终审修复波:初版采用 `wait(pending, timeout, FIRST_COMPLETED)` 轮询,实测发现其**每轮**全量扫描所有 pending future——100 万 futures 单轮 ≈0.61s,且扫描期间持有全部 future 条件锁、阻塞 worker 的 `set_result`,海量待决场景主线程 O(N²) 持续付费;定时 `Queue.get` 与定时 `wait` 同为可中断的定时等待,Windows Ctrl+C 可达性一致,每完成 O(1)),「完成即输出」乱序语义不变。③ **无取消令牌**:即便信号可达,`shutdown(wait=False)` 后解释器退出仍要 join non-daemon worker,在飞文件会把剩余 chunk 全部译完(原「最坏约 6 分钟」口径只覆盖单请求,大文件可达小时级)。`run_batch` 现创建 `threading.Event`,`except BaseException` **先 cancel.set() 再 shutdown**;令牌经 `cancel=None` 关键字贯穿 translate_file→_translate_document→_translate_chunk/_translate_long/_translate_frontmatter→_repair→api.translate_text,检查点:尝试顶部、流式逐行、两个 except 分支短路(包装为 `TranslateError("已取消")`,防裸 ConnectionError 穿透 translate_file 的 except 面打堆栈)、chunk 边界;被取消文件以 failed 收尾、**不落半成品译文**,重跑天然增量续传;单文件/stdin 模式 `cancel=None`,行为逐字节不变。292/292 测试通过(新增 10 项:deadline 字面值钉扎、超限走重试轨道、==600s 边界钉住 `>` 比较符、取消前置零请求、取消中途不重试不退避、取消与网络错误同刻类型安全短路、全链路透传守卫(含 frontmatter/分段)、chunk 边界取消、不落半成品译文、`_thread.interrupt_main()` 模拟 Ctrl+C 的 KI 全链路行为测试(测中断→worker 感知 <2s,4 倍余量);既有 22 处测试 fake 机械补 `cancel=None` 签名,断言零改写,先例 v0.5.0 ollama 贯穿);变异测试 5/5 全部报警(含以 `timeout=None` 单点变异等效替代 as_completed 结构回退)。已知取舍:600s 对极慢 ollama 硬件存在合法慢流误杀窗口(重开触发已记录);退避 sleep(≤2s)与流静默期不感知取消(取消检查为行粒度,静默期最坏等 120s 读超时进 except 短路);百万级列表仍一次性 submit 全部 futures(内存有界,本次未动)。真实 API 冒烟:sample_en.md 7.2s、退出 0、零警告、无 `@@@` 残留;批量 Ctrl+C 实机验证依赖终端,清单移交用户。

## [0.7.5] - 2026-11-17

### 修复

- 无空白切点的超大块导致**整个文件翻译失败退出 75**(`网关返回错误: 请求参数或格式有误`):`_split_oversized` 对超过 `FORCE_SPLIT_LIMIT`(6000 字符)的块按空白边界强制切分,但当换行与空格切点都缺失或过早(首片不足 3000 字符)时,v0.7.3 为消除「微小首片」回归而加的守卫会让它**整块保留**;该块随后仍被无条件送 API,而 `MAX_TOKENS_CEILING` 只能压低输出预算、**压不了 prompt**,于是必然超出网关「prompt + max_tokens」总量上限(≈24576 tokens)而被拒。实证:a2ui-playground 的 `SKILL.md`(217835 字符)第 10 行是 **196937 字符的单行压缩 JSON**,且未加代码围栏故未被占位符保护,最大逻辑块 196959 字符;强制切分前 15 步正常切出 5348~5997 字符的片,第 16 步剩余 **109948 字符**、其前 6000 字符内最后一个空格位于索引 1953 → 整块保留 → prompt ≈110K 字符 ≈37K~55K tokens + 封顶预算 16384 = **上限的 2.2~2.9 倍** → HTTP 200 + SSE `invalid_request`;且它是第 20/24 个 chunk,前 19 次调用白跑后才失败。现改为 `translator` 新增 `UNSENDABLE_LIMIT = 12000`,`_translate_long` 对超限块**不送 API、原样保留**,stderr 输出带来源前缀的警告。阈值推导:24576 − 封顶预算 16384 = 8192 tokens 留给 prompt,按密集 JSON 的保守下界 2.0 字符/token 折算 ≈16384 字符,再留 25% 余量(与 `FORCE_SPLIT_LIMIT` 同一口径)→ 取整 12000;该值刻意高于既有封顶测试的 10001 字符夹具,使预算封顶路径保持可达。`markdown.py` **零改动**——其 `break` 本就正确保留了整块,缺的只是「别送出去」,而 `_warn` 与 `source` 都属编排层。取舍:采「整块不译」而非「令牌感知硬切」——硬切会让模型看到括号不配对的 JSON 碎片,改写结构的风险高于收益,且该文件 50.5% 篇幅是机器配置。已知取舍:12000~约 17000 字符的无空白块属「网关其实会接受但被保守跳过」的区间(实测英文 markdown 的 prompt 在 17894/19982 字符 + 16384 预算下均被接受),跳过只损失翻译覆盖率且有警告可审计,送过头则整文件退出 75。真实 API 端到端复跑实测:**退出 0**、stderr 仅新增那一条警告、`SKILL_zh.md` 209105 字符(源 217835),被跳过的 109948 字符块**逐字节保留且仅出现 1 次**、`@@@` 残留 0 处、frontmatter 完好(`name` key 未译、`description` 已译)、文件结尾逐字节一致、其余可译段落 0 段漏译。

## [0.7.4] - 2026-11-12

### 修复

- 巨型 frontmatter 导致**整个文件翻译失败退出 75**(`网关返回错误: 请求参数或格式有误`):frontmatter 此前无条件作为**单次** API 调用发出、预算固定 `MAX_TOKENS_SINGLE`(8192),既不受 `SINGLE_CALL_LIMIT` 约束,也不受强制切分与预算封顶保护;而它是文档级翻译的**第一个**调用,故正文一个 chunk 都来不及翻译。实证:gh-aw 工作流文件 `azure-devops.md`(138922 字符)的 frontmatter 是 72471 字符的机器配置(`connectors` 65481 + `import-schema` 6982,1923 行,含 URL、正则 `pattern:`、`${{ }}` 模板表达式),prompt 72675 字符 + 8192 预算超出网关「prompt + max_tokens」总量上限(≈24576 tokens),返回 HTTP 200 + SSE `invalid_request`(1.4s 速败,三次重试同样必然失败);同一提示词模板截取前 12000 字符则正常返回 2844 个内容分片——单变量确认触发条件就是体积。现改为 frontmatter 超过 `SINGLE_CALL_LIMIT`(15000 字符)时**不送 API、原样保留**,stderr 输出一条带来源前缀的警告。同时修掉一条潜伏 bug:按实测输出比 ≈0.383 tokens/源字符,frontmatter 超过约 21000 字符时**即使网关接受**,译文也会被 8192 预算静默截断且无任何提示(实测 60000 字符那次返回正好 8193 个分片 = 触顶),而 frontmatter 路径「不校验、不重译、不回退」,截断无从发现。取舍:不分段翻译 frontmatter——该路径没有校验网,分段后模型看不到全局 YAML 结构,译坏缩进/正则/`${{ }}` 的损害不可检测,而巨型 frontmatter 实证是机器配置(本例 1923 行里仅 42 条 JSON-schema `description` 属人读散文)。
- `cz bump` 的**自动定级从未生效**(报 `NO_COMMITS_TO_BUMP`,「The commits found are not eligible to be bumped」):`[tool.commitizen.customize].bump_map` 的键值方向写反了。commitizen 4.x 的 cz_customize 按 `for pattern, increment in bump_map.items()` 消费该表(源码 `cz/customize/customize.py:42`),即 `{正则模式: 增量名}`;仓库写的是 `{增量名: 正则模式}`,于是它拿 `"MAJOR"`/`"MINOR"`/`"PATCH"` 当正则去匹配提交信息、永不命中。**该缺陷可潜伏而不被发现**:显式 `--increment PATCH` 绕过 bump_map,发版看起来一切正常,故历次发版实际都是靠显式指定完成的(本次实测:`--increment PATCH` 正常算出 0.7.4,自动定级则失败)。已把键值方向调正并加注释,新增 `tests/test_version.py` 守卫(断言值集合 ⊆ {MAJOR,MINOR,PATCH} 且键不含这三个词),防止再次写反;修正后 `cz bump --dry-run` 自动判出 `increment detected: PATCH`、0.7.3 → 0.7.4。

## [0.7.3] - 2026-11-11

### 修复

- 强制切分在「切点过早」时会产出微小首片,可导致**整个文件翻译失败退出 75**(v0.7.1 引入的回归):`_split_oversized` 此前无条件采纳找到的第一个切点,当超长块在前 6000 字符内只有一个极早的空白时(如表格行 `"| "` 后接一长串不含空白的单元格——base64、长 hash、压缩 JSON 都会这样),会切出一个 2 字符的首片。该碎片独占一次完整 API 请求(实测 prompt 152 字符、输出预算 4096),模型对无可译内容返回空白即触发 `API 返回空结果`,重试耗尽后异常上抛,`translate_file` 映射为退出码 75;同时产生一条假的「表格行数不一致」警告,并把表格行的 `| ` 标记从行内容上切下来。且这种切分毫无收益——剩下的尾巴仍超过 `FORCE_SPLIT_LIMIT`。现改为:换行切点缺失或过早(首片不足 `FORCE_SPLIT_LIMIT // 2`)时退到空格切点,两者都过早则放弃切分、整块保留走输出预算封顶

## [0.7.2] - 2026-11-11

### 修复

- 间歇性 `412 Client Error: Precondition Failed` 导致整文翻译失败(退出 75),手动稍后重试即成功:重试循环内**没有任何等待**,`RETRY_TIMES = 2` 的三次尝试在数十毫秒内打光,网关侧瞬时状态(抖动/限流)来不及消退故三次全败。现加入指数退避(`RETRY_BACKOFF = 1.0`,间隔 1s、2s);同时区分状态码——408/412/429、5xx 与网络错误可重试,其余 4xx 源于请求本身(如参数非法)立即失败,避免退避把必然失败的请求拖得更慢。该缺陷此前已在 CLAUDE.md 记为「无谓快速重试(无退避)」但未修

### 变更

- 版本号改为**单一来源**:`pyproject.toml` 移除 `[project].version`,改由 `dynamic = ["version"]` + `[tool.setuptools.dynamic] version = {attr = "md2zh.__version__"}` 从 `src/md2zh/__init__.py` 取值。此前版本号散落 5 处(pyproject / `__init__.py` / `test_version.py` / README 徽章 / CLAUDE.md),历史上有 10 个提交(约占总数 6%)纯粹为同步这些数字而存在
- 引入 commitizen 配置(**仅 bump 与 check,不生成 CHANGELOG**):`cz bump` 一次精确改动 4 个文件各 1 行(`__init__.py`、`[tool.commitizen].version`、README 徽章、CLAUDE.md「当前版本」),不误伤 CLAUDE.md 里的历史版本记述;`[tool.commitizen.customize]` 在 Conventional Commits 默认类型上追加本仓库既有的 `release` 类型(改工具认约定,而非改 167 个历史提交)。刻意**不列入 dev 依赖**——commitizen 要求 `argcomplete<3.7` 而 pipx 要求 `>=3.7.2`,同环境共存会破坏 pipx(已实测踩到并修复),故用 `pipx run --spec commitizen cz ...` 隔离执行
- 文档不再硬编码易失数字:移除 README 的 `tests-N passed` 徽章(仓库无 CI,静态徽章无法验证且必然陈旧),README/CLAUDE.md 正文的「263 项测试」改为「全部测试」,CLAUDE.md 的「最新 tag v0.7.1」改为「见 `git describe --tags`」。历史记录(如 Recent Updates 里的「256/256 测试通过」)属事实记载,保持原样
- `tests/test_version.py` 不再断言硬编码版本号(否则每次 bump 都要跟着改),改为校验 semver 格式 + 「`__version__` == 包元数据 version」,后者正是 `dynamic` 配置失效的哨兵

## [0.7.1] - 2026-11-11

### 修复

- 无空行超长块导致整文翻译失败(退出 75)与静默截断:分块器此前仅在空行/逻辑边界切分,爬取页面常见的「超长单行」(实证 31739 字符仅 3 行)被当作不可分割块整体送译——输出预算触顶 16384 后被网关按「prompt + max_tokens 总量」拒绝(实证 prompt 31888 字符时 16384 拒、12288 通过,总量上限约 24576 tokens),退到可接受的预算则译文静默截断(8192 tokens 仅覆盖 67.5% 源文,完整约需 12137 tokens,余量仅 1.2%)。现新增 `markdown.FORCE_SPLIT_LIMIT = 6000`,超限块按空白边界强制切分(优先换行,其次空格),md/html/txt 三格式经 `pack_blocks` 统一生效;每块 prompt 与预算之和回落到约 1.5 万 tokens(≥25% 余量),输出预算有约 5 倍余量,不再截断
- 批量列表重复条目去重:`--filelist` 中同一文件出现多行且译文尚不存在时,此前各行均通过存在性前置检查并进入线程池,并行 worker 的存在性双查均早于任一方写盘,导致重复调用翻译 API;现入口保序去重,同一文件单次运行至多翻译一次(跨进程并发的同型竞态不在本次范围,无锁文件)
- 特大不可分割块(如约 19K 字符的表格)整文翻译失败(退出 75):输出预算公式 `len*2+200` 可产生超网关上限的 max_tokens(实证 38106 被拒、16384 通过),网关以 HTTP 200 返回 invalid_request 错误分片;现预算封顶 16384(取舍:极端块译文可能截断,由块级校验警告提示,优于整文失败)
- 网关错误分片不再被静默吞掉:SSE 流含 `error` 分片时透出真实错误(如「网关返回错误: 请求参数格式错误」),修复被误报为「API 返回空结果」导致排障困难的问题

### 变更

- 分块语义:超过 `FORCE_SPLIT_LIMIT`(6000 字符)的块不再「保持完整」,改按空白边界切分(大表格按行断开,`"".join(chunks) == text` 拼接恒等不变);未达该阈值的超限块行为不变。占位符令牌不含空白,故切点永不落在令牌内部;整块无空白时(HTML 令牌块、病理串)仍保持完整,由输出预算封顶兜底
- 批量汇总按文件计一次:重复条目的「跳过/成功」不再按列表行重复计(如译文已存在的重复行由「跳过 2」改为「跳过 1」)

## [0.7.0] - 2026-10-22

### 变更

- 批量模式前置判断顺序:非 `--force` 下「译文已存在」优先于「忽略列表」,命中即在主线程直接跳过(不再做忽略匹配与线程池提交)
- 跳过警告由「随完成乱序输出」改为「前置按文件列表顺序输出」;交叉情形(译文已存在且命中忽略)由计「忽略」改为计「跳过」;源文件已删但译文存在由「失败」改为「跳过」

## [0.6.0] - 2026-10-15

### 新增

- 多格式支持:Markdown / HTML / TXT 按扩展名自动推断(`.md/.markdown`、`.html/.htm`、`.txt`),新增 `--format md|html|txt` 显式覆盖(stdin 模式缺省 md;批量模式显式值全局覆盖,缺省逐文件推断)
- HTML 适配器:引号感知状态机单遍扫描——标签、属性、注释、doctype、实体与 `script/style/pre/code` 原始块经占位符物理隔离(模型不可见,仅文本节点送译),还原字节级保真;新增 `check_html_text` 校验,拦截模型自造的标签/实体
- TXT 适配器:零保护直通、空行分段
- `txt2zh` 命令别名(与 `md2zh` 同一入口;usage 与 `--version` 随入口名显示)
- 格式注册表与按格式分派的提示词约束:各格式适配器自带保护/还原/分段/校验/约束定义
- 共享分段工具抽取(`pack_blocks`/`split_blank_lines`/朴素占位还原)供各格式适配器复用

### 变更

- 非 .md 文件不再拒绝:未知扩展名回落 Markdown(向后兼容);退出码契约不变(EX_NOINPUT 仅保留「文件不存在」)
- 默认提示词约束逐字迁移至 Markdown 适配器,输出与 0.5.0 逐字节一致(机制变化,行为不变)

### 修复

- 块级译文首尾空白回挂(原仅回挂末尾):修复令牌边界分段路径下块首空白被 API strip 后丢失(HTML 可达;Markdown 同型潜在缺陷)
- HTML 状态机 `_find_close` 改定宽切片比较:修复 `text.lower()` 偏移与原文错位(如 U+0130)导致的静默 HTML 损坏,并补 `/`、`\f` 终止符、消除 O(n·k) 扫描
- `--help` 中 txt2zh 别名示例措辞修正:别名不强制 txt,格式仍按扩展名/`--format` 决定(与实现一致)

## [0.5.0] - 2026-10-13

### 新增

- `--ollama` 本地翻译后端:使用本地 ollama OpenAI 兼容端点(固定 http://localhost:11434/v1,模型 index-translate-9b:latest)离线翻译;请求省略 B 站特有的 `chat_template_kwargs` 与 User-Agent 要求;强制单线程
- `--ollama` 与显式 `--api-base`/`--model`/`-c N(N≠1)` 冲突报错,按用法错误退出 64(`-c 1` 合法)

## [0.4.0] - 2026-10-13

### 新增

- `-c N, --max-threads N`:`--filelist` 批量模式最大并发线程数(默认 10,仅批量模式生效;非法值按用法错误退出 64)
- `--filelist` 批量模式改线程池并行翻译:忽略命中前置不提交、未知异常兜底计失败并继续处理其余文件;`-c 1` 等价于原顺序行为
- 批量模式 stderr 串行化:翻译线程警告与主线程打印统一经模块级锁输出,消除多线程行间交错
- 中断与断管清理:KeyboardInterrupt/下游管道关闭时取消未启动任务、不等待运行中请求(Ctrl+C 立即反馈并退出 130;管道关闭退出 141 不再译完剩余队列)

### 变更

- 批量模式译文路径输出顺序由「按列表顺序」改为「完成即输出」(顺序不定;汇总与退出码契约不变)
- 批量模式 Ctrl+C 后运行中的请求至多延续「重试×超时」(最坏约 6 分钟)进程才退出(取舍:未启动任务已取消,已发出的请求不打断)

## [0.3.0] - 2026-10-13

### 新增

- `--repair N` 修复重译开关:校验失败后的重译次数 0-2,默认 0(关闭)

### 变更

- 校验失败不再回退原文:一律采用最后一次译文并打印警告(取舍:损坏块如丢链接/占位符将以译文形态写出,警告为唯一提示;实证修复重译对链接类失败无收敛)

## [0.2.5] - 2026-10-12

### 变更

- 不再校验 frontmatter:按现有提示词规则翻译后译文直接采用,不重译、不回退(消除 YAML 折叠标量续行被冒号启发式误判导致的整块回退;取舍:模型若改 key 或丢 --- 标记将直接写出,由提示词约束保持)

## [0.2.4] - 2026-10-12

### 修复

- 重译计数器越界:耗尽路径不再打印「重译(3/2)」,仅在后续确有重译时打印「重译(x/2)」

### 变更

- 不再校验加黑 ** 标记:块级校验收敛为链接/表格/占位符三重,模型自行增删加黑不再触发重译/回退(取舍:译文可能含不成对 **,由提示词约束与模型自行保持)

## [0.2.3] - 2026-10-12

### 修复

- 链接 URL 以 `@@@URL_n@@@` 占位符物理隔离:URL 不再进入 API 请求,模型无从改写;还原时拼回原 url(残余:多链接间占位符错位仍会触发校验回退,损害有界)

### 变更

- 提示词格式约束由 5 条并为 3 条,不再逐项点名加黑与链接标记(稀疏化,降低模型对标记的过度改写)

## [0.2.2] - 2026-10-12

### 修复

- 长文分段上下文发送前还原占位符:占位符令牌不再进入 API 请求,消除「出现未知占位符」警告与整块回退英文原文的根因;携带上下文的提示词追加硬约束,输出不得包含上下文参考内容

## [0.2.1] - 2026-10-12

### 修复

- 块级修复警告补文件路径前缀(如 `md2zh: 警告: docs/a.md: 块重译耗尽,保留原文: ...`),批量模式下可定位问题文件;stdin 模式显示 `<stdin>`

## [0.2.0] - 2026-10-12

### 新增

- `md2zh -` 从 stdin 读入、译文写 stdout,可用作管道过滤器
- `--filelist` 批量模式自动读取当前目录 `.translateignore`,命中文件略过不翻译(精确路径 + 通配模式)

### 修复

- 下游管道提前关闭(如 `md2zh x | head`)按 128+SIGPIPE 静默退出,不再打印堆栈
- 数据输出改为 flush-through 并识别 errno(EPIPE/EINVAL),静默退出覆盖文件/批量模式的缓冲写路径
- stdin 输出前折叠 API 混入的 CRLF,保证 LF 源输出 LF

### 变更

- `--help` 增加实用示例
- 批量汇总增加「忽略」计数,格式为 成功/跳过/忽略/失败

## [0.1.0] - 2026-10-12

首个版本:基于 Bilibili Index-Translate 免费翻译 API 的英文 Markdown 转中文命令行工具。

### 新增

- 五模块分层架构:cli(参数解析与退出码)/ api(请求与提示词)/ markdown(块解析)/ checks(格式校验)/ translator(编排与批量)
- 代码块与行内代码占位符物理隔离,内容不发送给翻译 API
- frontmatter 拆分与独立翻译(仅译 value)
- 超长文档按逻辑边界分段,附前段上下文保证术语延续
- 块级格式校验(加黑配对、链接、表格、frontmatter、占位符)与自动修复循环(≤2 次重译,失败回退原文)
- 术语表支持:`--glossary` 与用户配置目录默认术语表
- 流式翻译请求与网络重试,User-Agent 防网关 412
- CLI:单文件与 `--filelist` 批量模式、`--force`、`--api-base`、`--model`
- 标准退出码契约:0 / 1 / 64 / 65 / 66 / 74 / 75 / 130
- 76 项自动化测试(API 全 mock,不依赖网络)
- MIT 开源许可证(LICENSE 文件与 pyproject.toml 声明)

### 修复

- 嵌套反引号围栏被错误截断
- 逻辑块合并分支分隔符顺序颠倒
- 源文奇数加黑时校验死锁
- 分段边界焊接、超限块输出预算、修复循环重复
- 翻译请求缺少 User-Agent 触发网关 412
- SSE 畸形分片防护、CRLF/LF 换行保真、BOM 文件列表解析
- 非 UTF-8 文件列表返回 EX_DATAERR 而非打印堆栈
- 翻译失败异常保留原始异常链
- 默认术语表非 JSON 对象时输出警告

### 变更

- 抽取提示词约束装配共享逻辑
- README 补充代码仓库链接、git clone 安装路径与许可证章节
- CLAUDE.md 更新远程仓库与文件跟踪状态说明

[0.9.0]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.9.0
[0.8.0]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.8.0
[0.7.8]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.7.8
[0.7.7]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.7.7
[0.7.6]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.7.6
[0.7.5]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.7.5
[0.7.4]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.7.4
[0.7.3]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.7.3
[0.7.2]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.7.2
[0.7.1]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.7.1
[0.7.0]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.7.0
[0.6.0]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.6.0
[0.5.0]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.5.0
[0.4.0]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.4.0
[0.3.0]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.3.0
[0.2.5]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.2.5
[0.2.4]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.2.4
[0.2.3]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.2.3
[0.2.2]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.2.2
[0.2.1]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.2.1
[0.2.0]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.2.0
[0.1.0]: https://github.com/wzlu/bilibli-translator/releases/tag/v0.1.0
