# md2zh `-v/--verbose` 诊断输出(设计)

日期:2026-12-25

## 意图与动机

504/412 网关故障期间工具长时间无输出(专属退避计划 25s/50s→5m/10m,jitter 上扩后单请求最坏约 34 分钟静默),分段翻译时也看不到进度。加 `-v/--verbose` 开关,打开后在 stderr 追加两类诊断:API 重试/退避细节、块级翻译进度(用户已选定此组合)。

## 目标 / 非目标

- 目标:重试与退避可观测(尝试序数、失败原因、实际等待秒数);分段进度可观测(块序号/总数、字符数、输出预算)。
- 非目标:不改 stdout 数据契约(译文路径/译文正文仍可管道);不引入日志级别或 `-vv`;不改退出码;默认(无 -v)输出与既有逐字节一致。

## 约束

- unix-cli:诊断一律走 stderr,stdout 只出数据;`-v` 与既有 `-V/--version` 不冲突(argparse 大小写敏感)。
- 批量多线程:诊断行单行内不交错——translator 与 api 共享 `api._stderr_lock`(终审修正:两层各持一把模块级锁互不排斥,跨层并发可交错)。
- 层方向:api 不 import translator;translator 读 `api.VERBOSE` 合法(既有 import 方向)。

## 方案与取舍

1. 显式线程参数(沿 `--ollama` 模式:cli→translator→api,约 15 处签名、既有测试 22+ 处 fake 补参)——改动面大,否决。
2. 模块级标志 `api.VERBOSE`(默认 False;cli 在 main() 解析后设置一次,线程池启动前只读)——单一来源、最小改动,选定。

## 产出内容

- `api.translate_text`:每次重试前打印 `md2zh: 第 N/M 次尝试失败: <原因>; X.Xs 后重试`(X 为 jitter 后实际值)。
- `translator`:单次调用路径打印一行(字符数、预算);分段路径每块一行(块序号/总数、字符数、预算),带 `{source}: ` 文件前缀(stdin 为 `<stdin>`);frontmatter 翻译打印一行。
- 取消与最终失败不再重复打印(caller 已打印,verbose 不接管错误路径)。

## 留给实施者的

消息具体措辞、测试断言值、README/CLAUDE.md 文档同步行。
