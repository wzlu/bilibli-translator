# 批量模式 hang 三修复短设计

日期:2026-12-14
状态:已获用户批准(对话内裁决,本文档为落盘记录)
分支:fix/batch-hang

## 背景与根因(现场实证)

2026-12-14 用户报告 `md2zh --filelist all_markdown_files.txt -c 500`(178 万行列表)hang 住且 Ctrl+C 无反应。py-spy 三次栈快照 + netstat 取证(附录)钉死四层因果:

1. 500 并发猛打免费网关,大片连接被对端关闭(1134 个 CLOSE_WAIT),批量跑了数小时后只剩最后 1 个文件在译,499 个 worker 空闲、队列已空。
2. 唯一在飞的 worker(ThreadPoolExecutor-0_56)卡在 `translate_text(api.py:148) → iter_lines → ssl recv`;两次快照间远端 IP 变化,说明它在「读停滞 → 120s 超时 → 退避重连」循环或被心跳字节续命——`timeout=120` 只约束单次 socket 读,**流没有总时长上限**,尾部可无限拖延。
3. 主线程停在 `as_completed → Event.wait()`(threading.py:320,**无超时**)。Windows 上无超时锁等待是 INFINITE 内核等待,Ctrl+C 信号标志永远得不到检查——**结构性无法中断**;带超时的等待则以 ~50ms 切片轮询信号,可中断。
4. 即便信号可达,`shutdown(wait=False)` 后解释器退出仍要 join non-daemon worker(无取消令牌,在飞文件会把剩余 chunk 全部译完)。

## 意图

修三处工具侧实证缺陷:(a) 无人值守批量不被「心跳续命流」无限拖住;(b) Windows 批量模式 Ctrl+C 可送达;(c) 中断后在飞 worker 秒级收尾、进程干净退出 130。

## 目标(三修复)

1. **流总时长上限(api.py)**:`translate_text` 每次尝试记 `time.monotonic()` 起点,`iter_lines` 循环逐行检查,超过 `STREAM_DEADLINE = 600` 抛 `TranslateError("流式响应超时")` → 走既有重试轨道。`api.py` 增加 `from time import monotonic`(与既有 `sleep` 同款,便于按模块属性打桩)。
2. **批量等待可中断(translator.py run_batch)**:`as_completed(futures)` 换成 `concurrent.futures.wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)` 轮询循环。「完成即乱序输出」语义不变(至多晚 0.5s 被注意);Windows 上恢复 Ctrl+C 送达。(**2026-12-14 终审修复波回填**:初版按此实现,实测 `wait()` 每轮全量扫描所有 pending future——100 万 futures 单轮 ≈0.61s、扫描期间持有全部 future 条件锁阻塞 worker 的 set_result,海量待决下主线程 O(N²) 持续付费;终版改为 done-callback 入队 + `Queue.get(timeout=WAIT_POLL_INTERVAL=0.5)` 定时取件——同为可中断的定时等待,每完成 O(1),中断/乱序/汇总语义经既有测试原样复验。)
3. **取消令牌贯穿**:`run_batch` 创建 `threading.Event`,经关键字参数 `cancel=None` 贯穿 `translate_file → _translate_document → _translate_long/_translate_chunk/_repair/_translate_frontmatter → api.translate_text`。`except BaseException` 分支**先 `cancel.set()` 再 `shutdown(wait=False, cancel_futures=True)`**。检查点:流循环逐行、重试尝试之间、`_translate_long` chunk 之间。命中抛 `TranslateError("已取消")`;`translate_text` 的 except 分支检测到 cancel 已置位则**直接重抛,不重试、不退避**。被取消文件走 failed 路径 → **不写盘半成品译文**,重跑天然增量续传。单文件/stdin 模式 `cancel=None`,所有检查 no-op,行为逐字节不变。

Ctrl+C 全链路:信号送达(修复2)→ `cancel.set` → 在飞 worker 秒级收尾(修复3)→ `_python_exit` join 快速完成 → 退出 130;178 万条待处理队列由既有 `cancel_futures=True` 清空。

## 非目标

- `-c` 维持无上限、不加告警(用户明确裁决)。
- 单文件/stdin 模式不引入取消合作(主线程本就在 socket 循环里,Windows 上信号可达;recv 沉默期最坏 120s、被修复1 的 600s 封顶)。
- 不做语言检测(中文文件被送译的浪费是另一议题)。
- 不做百万级 filelist 的内存优化(一次性 submit 保留;本次 1.1GB 实测可接受)。

## 反目标(做到也算失败)

- 改变默认输出字节流或提示词约束文案。
- 迫使既有测试改写(新参数一律关键字、带默认值;若必须改既有断言,说明侵入了既有语义)。实施事实(2026-12-14 回填):22 处测试 fake 机械补 `cancel=None` 签名(10 处 api.translate_text fake + 12 处 translate_file fake),**断言零改写**,符合本条精神——先例 v0.5.0 ollama 贯穿。

## 约束

- 严格 TDD(RED→GREEN→提交);运行期依赖仅 `requests`;注释与用户可见输出中文;全文件 CRLF。
- 分层:cancel 的**所有权在编排层**(run_batch 创建、置位),api 只被动接受停止信号;警告仍走 `_warn`。
- 发版:Conventional Commits,`pipx run --spec commitizen cz bump` PATCH。

## 方案取舍(Approaches)

| 决策点 | 采纳 | 否决的备选与理由 |
|---|---|---|
| deadline 值 | `STREAM_DEADLINE = 600`(5×REQUEST_TIMEOUT) | 240s 级紧值:误杀 `--ollama` 慢硬件合法慢流(12200 token 本地推理可达数分钟);按 max_tokens 比例折算:过度工程 |
| 可中断等待 | `wait(timeout=0.5, FIRST_COMPLETED)` 轮询 | `signal.set_wakeup_fd`/自建唤醒管道:Windows 上复杂且无必要;`as_completed(timeout=N)`:N 是整批总时长、大列表定不了值 |
| 取消的异常类型 | 复用 `TranslateError("已取消")` | 新增 `Cancelled` 异常类:零新概念收益,批量中断时该结果本就无人读取 |
| 取消后文件处置 | 不写盘,failed 收尾 | 写半成品译文:损坏不可检测,且破坏增量续传语义 |

## 留给实施者

- `translate_text` 内检查的确切落点(逐行顶部 + 每次尝试顶部)与 except 内 cancel 短路重抛的写法。
- 各层签名的参数排布(keyword-only,默认 `None`)。
- 测试设计:修复1 用假时钟(monkeypatch `api.monotonic`);中断链路测试可用 `_thread.interrupt_main()` + `Event` 协同,时差保持仓库既有的 10 倍余量口径。
- 风险点:两个依赖时差的既有批量测试(0.5s/0.05s)可能受 0.5s 轮询影响,全量跑验证,必要时仅放大余量。
- 变异测试:逐一破坏每个新检查点,确认至少一个测试报警,并核对确有用例执行(防 `-k` 过滤假阳性)。

## 验收

- 新增测试覆盖:流超总时长抛错并重试、cancel 命中立即终止(不重试不退避)、`run_batch` 收 KI 后返回 130 且在飞 worker 快速收尾、被取消文件不产生 `_zh` 文件、`cancel=None` 时行为与既有逐字节一致(既有测试全绿即证)。
- 既有测试断言 0 改写(实测:22 处 fake 签名机械补 `cancel=None`;无时差余量调整,既有时序测试原样通过)。
- 全量 pytest 通过;`cz check` 新增提交合规。

## 附录:现场证据

- 栈快照:`temp/pyspy_7212.txt`、`temp/pyspy_7212_locals.txt`(py-spy --locals 在中文串上 panic,但泄露了在译内容片段)、`temp/pyspy_7212_snap3.txt`。
- 进程 7212(已 taskkill 终止):启动 07:46,CPU 累计 4h21m,私有内存 1.1GB(工作集被裁剪至 76MB);538 线程 = 主线程(as_completed 无超时 Event.wait)+ 499 空闲 worker(queue.get)+ 1 在飞 worker(ssl recv)+ 35 个 urllib3 idle_conn_watch 观察线程。
- netstat:1134 CLOSE_WAIT + 2→1 个 ESTABLISHED(远端 IP 在快照间变化:218.60.18.x → 221.204.56.92,均为网关 CDN 节点)。
- 命令行:`md2zh --filelist D:\ai\extensions_agents_commands\find-tools\all_markdown_files.txt -c 500`,列表 1,786,114 行。
