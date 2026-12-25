# md2zh `-v/--verbose` 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 为 md2zh 增加 `-v/--verbose` 开关,打开后在 stderr 追加 API 重试/退避诊断与块级翻译进度。

**Architecture:** 模块级标志 `api.VERBOSE`(默认 False),cli 在 `main()` 解析后设置一次、线程池启动前只读;api 层与 translator 层各自以条件打印(translator 复用既有 `_warn` 锁,api 层新增同构小锁),stdout 数据契约不变。

**Tech Stack:** Python ≥ 3.10、argparse、requests(运行期唯一依赖)、pytest。

**Spec:** `docs/superpowers/specs/2026-12-25-md2zh-verbose-design.md`

## Global Constraints

- 源码 `src/`、测试 `tests/`;代码注释与用户可见输出一律中文
- 除 LICENSE 外全部文件 CRLF;改完 `git diff --stat` 核对改动行数
- 严格 TDD:先写失败测试并确认 RED,再最小实现;API 全部 mock,不依赖真实网络
- stdout 只输出数据(译文路径/译文正文);诊断一律 stderr;退出码契约(0/1/64/65/66/74/75/130/141)不变
- 提交 Conventional Commits,末尾 `Co-Authored-By: Claude Code <noreply@anthropic.com>`
- 默认(无 `-v`)输出与既有逐字节一致

## Review Focus

1. verbose 不得污染 stdout(管道契约)——`test_verbose_stdin_keeps_stdout_clean`(Task 3)钉住 stdin 模式;文件模式 stdout 只打路径,既有 `test_run_single_ok_prints_path` 兜底。
2. 批量多线程诊断行单行不交错——`test_vprint_serializes_concurrent_lines`(Task 2)钉住 api 层锁;translator 侧复用既有 `_warn` 锁(已被 `test_warn_serializes_concurrent_lines` 守卫)。
3. 默认关闭时 stderr 逐字节不变——`test_verbose_off_prints_no_retry_diagnostics`(Task 2)与 `test_verbose_off_no_progress_lines`(Task 3);全套既有测试在 VERBOSE=False 下通过即回归护栏。
4. 长退避等待期间即可看到消息——打印语句位于 jitter 之后、`cancel.wait`/`sleep` 之前(Task 2 断言钉住消息含实际等待秒数)。
5. `-v` 与 `-V/--version` 大小写共存——argparse 大小写敏感,`-V` 已有 `test_version_short_flag_V` 覆盖,`-v` 由 Task 1 `test_verbose_flag_parses` 覆盖。

---

### Task 1: CLI 层 `-v/--verbose` 参数与全局开关

**Files:**
- Test: `tests/test_cli.py`
- Modify: `src/md2zh/cli.py`(add_argument + main 设置标志)
- Modify: `src/md2zh/api.py`(顶部加 `VERBOSE = False` 定义)

**Interfaces:**
- Produces: `api.VERBOSE: bool`(模块级,默认 False;`cli.main()` 每次运行按 `args.verbose` 覆写)。Task 2/3 消费。

- [ ] **Step 1: 写失败测试**

`tests/test_cli.py` 追加:

```python
@pytest.mark.parametrize("flag", ["-v", "--verbose"])
def test_verbose_flag_parses(flag):
    args = cli.parse_args(["a.md", flag])
    assert args.verbose is True
    assert cli.parse_args(["a.md"]).verbose is False


def test_main_sets_verbose_switch(monkeypatch, tmp_path):
    # -v 经 main 设置模块级开关 api.VERBOSE(线程池启动前只读);无 -v 时复位 False
    src = tmp_path / "A.md"
    src.write_text("# Hi", encoding="utf-8")
    monkeypatch.setattr(api, "load_glossary", lambda *a, **k: [])
    monkeypatch.setattr(api, "translate_text", lambda *a, **k: "# 你好")
    monkeypatch.setattr(api, "VERBOSE", False)
    assert cli.main(["-v", str(src)]) == translator.EX_OK
    assert api.VERBOSE is True
    assert cli.main([str(src)]) == translator.EX_OK
    assert api.VERBOSE is False


def test_help_contains_verbose(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--help"])
    assert e.value.code == 0
    assert "-v, --verbose" in capsys.readouterr().out
```

- [ ] **Step 2: 运行确认 RED**

Run: `python -m pytest tests/test_cli.py -k "verbose" -v`
Expected: 3 个新用例 FAIL(`-v` 被 argparse 拒绝退出 64 / `args.verbose` AttributeError / help 无该行)

- [ ] **Step 3: 最小实现**

`src/md2zh/cli.py`,在 `-V/--version` 参数定义前加:

```python
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="输出诊断信息到 stderr(API 重试/退避细节与块级进度;默认关闭)")
```

`main()` 内、`args = parse_args(argv)` 之后立即加(所有模式入口之前):

```python
        api.VERBOSE = args.verbose
```

`src/md2zh/api.py` 模块常量区(如 `RETRY_TIMES = 2` 附近)加:

```python
VERBOSE = False  # 详细诊断开关:cli 在 main() 解析后设置,线程池启动前只读
```

- [ ] **Step 4: 运行确认 GREEN**

Run: `python -m pytest tests/test_cli.py -v`
Expected: 全部 PASS(含既有 40+ 用例)

- [ ] **Step 5: 提交**

```bash
git add tests/test_cli.py src/md2zh/cli.py src/md2zh/api.py
git commit -m "feat(cli): -v/--verbose 参数与全局诊断开关透传"
```

---

### Task 2: api 层重试/退避诊断打印

**Files:**
- Test: `tests/test_api.py`
- Modify: `src/md2zh/api.py`(`_stderr_lock` + `_vprint`;`translate_text` 重试分支打印)

**Interfaces:**
- Consumes: `api.VERBOSE`(Task 1)
- Produces: `api._vprint(message: str) -> None`(verbose 且持锁时打印)

- [ ] **Step 1: 写失败测试**

`tests/test_api.py` 追加(复用既有 `_FakeResponse`/`_FakeStatusResponse`/`_sse`/`sleep_calls` fixture;`_SplitWriter` 类照抄 `tests/test_translator.py:1038` 的同名类,16 行):

```python
def test_verbose_retry_prints_diagnostics(monkeypatch, sleep_calls, capsys):
    # verbose 打开时每次重试前打印:尝试序数/总数、失败原因、实际等待秒数(jitter 后)
    count = {"n": 0}

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        if count["n"] < 3:
            return _FakeStatusResponse(504)
        return _FakeResponse([_sse("译文"), "data: [DONE]"])

    monkeypatch.setattr(api, "VERBOSE", True)
    monkeypatch.setattr(api, "uniform", lambda lo, hi: 1.0)
    monkeypatch.setattr(api.requests, "post", fake_post)
    assert api.translate_text("http://x/v1", "m", "p", 1024) == "译文"
    err = capsys.readouterr().err
    assert "md2zh: 第 1/5 次尝试失败" in err
    assert "25.0s 后重试" in err
    assert "md2zh: 第 2/5 次尝试失败" in err
    assert "50.0s 后重试" in err
    assert "504" in err


def test_verbose_off_prints_no_retry_diagnostics(monkeypatch, sleep_calls, capsys):
    # 默认关闭:重试期间 stderr 静默(既有行为不回归)
    count = {"n": 0}

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        if count["n"] < 3:
            return _FakeStatusResponse(504)
        return _FakeResponse([_sse("译文"), "data: [DONE]"])

    monkeypatch.setattr(api, "uniform", lambda lo, hi: 1.0)
    monkeypatch.setattr(api.requests, "post", fake_post)
    assert api.translate_text("http://x/v1", "m", "p", 1024) == "译文"
    assert "次尝试失败" not in capsys.readouterr().err


def test_vprint_serializes_concurrent_lines(monkeypatch):
    # api 层诊断行单行不交错:与 translator._warn 同构的模块级锁(_SplitWriter 模式)
    writer = _SplitWriter()
    monkeypatch.setattr(sys, "stderr", writer)
    monkeypatch.setattr(api, "VERBOSE", True)
    msg_a = "md2zh: " + "A" * 200
    msg_b = "md2zh: " + "B" * 200

    def spam(msg):
        for _ in range(100):
            api._vprint(msg)

    threads = [threading.Thread(target=spam, args=(m,)) for m in (msg_a, msg_b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert writer.buf, "并发 _vprint 无输出,断言失效"
    for line in writer.buf.split("\n"):
        if line:
            assert line in (msg_a, msg_b), "并发 _vprint 行间交错"
```

- [ ] **Step 2: 运行确认 RED**

Run: `python -m pytest tests/test_api.py -k "verbose or vprint" -v`
Expected: FAIL(`api._vprint` 不存在 AttributeError;前两个用例 err 为空断言失败)

- [ ] **Step 3: 最小实现**

`src/md2zh/api.py`,`VERBOSE` 定义后加:

```python
_stderr_lock = threading.Lock()


def _vprint(message: str) -> None:
    """verbose 诊断输出:批量多线程下与 translator._warn 同构的锁,单行不交错。"""
    if VERBOSE:
        with _stderr_lock:
            print(message, file=sys.stderr)
```

`translate_text` 重试分支:`delay *= uniform(1.0, 1.5)` 之后、`if cancel is not None:` 之前加:

```python
        _vprint(f"md2zh: 第 {attempt + 1}/{len(plan) + 1} 次尝试失败: {last_error}; {delay:.1f}s 后重试")
```

- [ ] **Step 4: 运行确认 GREEN**

Run: `python -m pytest tests/test_api.py -v`
Expected: 全部 PASS

- [ ] **Step 5: 提交**

```bash
git add tests/test_api.py src/md2zh/api.py
git commit -m "feat(api): verbose 下打印重试与退避诊断"
```

---

### Task 3: translator 块级进度打印 + 文档同步

**Files:**
- Test: `tests/test_translator.py`
- Modify: `src/md2zh/translator.py`(`_vprint` + 三处打印;`_translate_long` 循环改 enumerate)
- Modify: `README.md`、`CLAUDE.md`(选项说明各一行)

**Interfaces:**
- Consumes: `api.VERBOSE`(Task 1);translator 侧 `_vprint(message)` 为私有助手,只在本模块内使用。

- [ ] **Step 1: 写失败测试**

`tests/test_translator.py` 追加(复用既有 `_FakeStdin`):

```python
def test_verbose_long_document_prints_chunk_progress(monkeypatch, capsys):
    # verbose 下分段路径每块一行:块序号/总数、字符数、预算;带来源前缀
    monkeypatch.setattr(api, "VERBOSE", True)
    monkeypatch.setattr(api, "translate_text", lambda *a, **k: "译文")
    monkeypatch.setattr(translator, "SINGLE_CALL_LIMIT", 100)
    monkeypatch.setattr(translator, "CHUNK_SIZE", 100)
    paras = "\n\n".join(f"第 {i} 段内容" for i in range(30))
    translator._translate_document(paras, [], "http://x", "m", source="docs/a.md")
    err = capsys.readouterr().err
    assert "md2zh: docs/a.md: 块 1/" in err
    assert "预算 4096 tokens" in err
    assert err.count("md2zh: docs/a.md: 块 ") >= 2


def test_verbose_single_call_prints_one_line(monkeypatch, capsys):
    # 单次调用路径一行:字符数与 8192 预算
    monkeypatch.setattr(api, "VERBOSE", True)
    monkeypatch.setattr(api, "translate_text", lambda *a, **k: "译文")
    translator._translate_document("短正文", [], "http://x", "m")
    err = capsys.readouterr().err
    assert "md2zh: 正文: 3 字符, 预算 8192 tokens" in err


def test_verbose_frontmatter_prints_line(monkeypatch, capsys):
    # frontmatter 独立翻译也打印一行(预算 8192)
    monkeypatch.setattr(api, "VERBOSE", True)
    outputs = iter(["---\ntitle: 你好\n---", "译文"])
    monkeypatch.setattr(api, "translate_text", lambda *a, **k: next(outputs))
    translator._translate_document("---\ntitle: Hello\n---\n\nBody", [], "http://x", "m")
    err = capsys.readouterr().err
    assert "md2zh: frontmatter: " in err
    assert "预算 8192 tokens" in err


def test_verbose_off_no_progress_lines(monkeypatch, capsys):
    # 默认关闭:翻译过程 stderr 静默(既有行为不回归)
    monkeypatch.setattr(api, "translate_text", lambda *a, **k: "译文")
    translator._translate_document("短正文", [], "http://x", "m")
    assert capsys.readouterr().err == ""


def test_verbose_stdin_keeps_stdout_clean(monkeypatch, capsys):
    # verbose 诊断全走 stderr:stdin 模式的 stdout 仍只有译文正文(管道契约不变)
    monkeypatch.setattr(api, "VERBOSE", True)
    monkeypatch.setattr(api, "translate_text", lambda *a, **k: "译文")
    monkeypatch.setattr(sys, "stdin", _FakeStdin(b"# Hi"))
    assert translator.run_stdin(glossary=[], api_base="http://x", model="m") == translator.EX_OK
    captured = capsys.readouterr()
    assert captured.out == "译文\n"
    assert "md2zh: 正文: " in captured.err
```

- [ ] **Step 2: 运行确认 RED**

Run: `python -m pytest tests/test_translator.py -k "verbose" -v`
Expected: 5 个新用例 FAIL(err 断言落空)

- [ ] **Step 3: 最小实现**

`src/md2zh/translator.py`,`_warn` 定义后加:

```python
def _vprint(message: str) -> None:
    """verbose 进度诊断:开关在 api.VERBOSE,经 _warn 锁串行化。"""
    if api.VERBOSE:
        _warn(message)
```

三处打印:
1. `_translate_document` 的 frontmatter else 分支,`head = _translate_frontmatter(...)` 调用前:
   `_vprint(f"md2zh: {_source_prefix(source)}frontmatter: {len(fm)} 字符, 预算 {MAX_TOKENS_SINGLE} tokens")`
2. `_translate_document` 的单次调用分支,`body = _translate_chunk(...)` 调用前:
   `_vprint(f"md2zh: {_source_prefix(source)}正文: {len(protected)} 字符, 预算 {MAX_TOKENS_SINGLE} tokens")`
3. `_translate_long`:循环改 `chunks = fmt.chunk_text(text, CHUNK_SIZE)` + `for i, chunk in enumerate(chunks, 1):`;预算计算之后、`translated = _translate_chunk(...)` 之前:
   `_vprint(f"md2zh: {_source_prefix(source)}块 {i}/{len(chunks)}: {len(chunk)} 字符, 预算 {budget} tokens")`

- [ ] **Step 4: 运行确认 GREEN + 全套**

Run: `python -m pytest tests/test_translator.py -v` 然后 `python -m pytest -v`
Expected: 全部 PASS(全套约 300 用例在 VERBOSE=False 默认下通过即回归护栏)

- [ ] **Step 5: 文档同步**

- `README.md` 选项 bullet 区(`--repair` bullet 附近)加:`- -v/--verbose` 输出详细诊断到 stderr(API 重试/退避细节与块级进度;默认关闭),stdout 数据契约不变;
- `CLAUDE.md` 的「CLI 接口:」代码块加一行:`  -v/--verbose      输出诊断到 stderr(API 重试/退避细节与块级进度;默认关闭)`
- 两个文件均为 CRLF:若 Edit 产生混合行尾,用 python 二进制读写统一 CRLF(先 `split(b"\r\n")` 检测),`git diff --stat` 核对每个文件只增 1 行

- [ ] **Step 6: 提交**

```bash
git add tests/test_translator.py src/md2zh/translator.py
git commit -m "feat(translator): verbose 下打印块级翻译进度"
git add README.md CLAUDE.md
git commit -m "docs: README/CLAUDE.md 同步 -v/--verbose"
```

---

## 完成门槛

- 全套 `python -m pytest -v` 全绿,输出无新警告
- `md2zh --help` 含 `-v, --verbose`;`md2zh -V` 与 `md2zh -v a.md` 互不冲突
- 默认模式(不带 -v)输出与改动前逐字节一致(负向用例 + 全套回归)
