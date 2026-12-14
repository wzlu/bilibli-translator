# 批量模式 hang 三修复实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修复 2026-12-14 现场实证的批量模式无限 hang:SSE 流无总时长上限、Windows 上 as_completed 无超时等待不可被 Ctrl+C 中断、无取消令牌导致中断后在飞任务拖尾。

**Architecture:** 三处独立又协同的修复全部落在 api.py 与 translator.py:①`translate_text` 流循环加 monotonic 总时长 deadline;②`run_batch` 主线程等待换 `concurrent.futures.wait(timeout=0.5, FIRST_COMPLETED)` 轮询(带超时等待在 Windows 上以 ~50ms 切片轮询信号,可中断);③`threading.Event` 取消令牌经关键字参数 `cancel=None` 从 run_batch 贯穿到 api 流循环,中断后在飞 worker 秒级收尾。cli.py 及其余六模块零改动。

**Tech Stack:** Python ≥3.10 标准库(threading/time/concurrent.futures)+ requests;pytest。

**Spec:** `docs/superpowers/specs/2026-12-14-batch-hang-fixes-design.md`(现场取证附录含 py-spy 三快照结论)

## Global Constraints

- 运行期依赖仅 `requests`,不新增第三方依赖。
- 严格 TDD:先写失败测试确认 RED,再最小实现确认 GREEN,再提交。
- 代码注释与用户可见输出一律中文;错误消息 GNU 格式既有约定不变。
- 全部文件 CRLF:用 Edit 工具改既有 CRLF 文件安全;任何脚本/Write 落盘后必须跑 CRLF 归一(见 Task 6)并 `git diff --stat` 复核。
- **变异测试一律用 Edit 工具改源码,严禁 sed**(GNU sed 在 Windows 会把 CRLF 打成 LF,实测踩过)。
- 不改提示词约束文案、不改默认输出字节流、不改退出码契约。
- `-c` 维持无上限、不加告警(用户明确裁决,不要"顺手"加)。
- 既有测试**断言零改动**;允许的机械适配仅一种:fake 签名补 `cancel=None`(线程化关键字参数的必然结果,先例:v0.5.0 ollama 贯穿)。
- 提交信息 Conventional Commits,以 `Co-Authored-By: Claude Code <noreply@anthropic.com>` 结尾。
- 测试数、版本号不写死进文档。

## Review Focus

规格暗示但最可能咬人的五类输入/时序,及钉住它们的测试:

1. 流总时长**恰好等于** `STREAM_DEADLINE`(慢但合法的流,如 ollama 慢硬件):不得误杀 → Task 1 `test_translate_text_stream_at_deadline_not_raised` 钉住比较符是 `>`。
2. 取消与网络错误**同刻发生**:必须以 `TranslateError("已取消")` 短路退出;若让裸 `ConnectionError` 逃逸,`translate_file` 的 except 面接不住,单文件模式会打 Python 堆栈 → Task 2 `test_translate_text_cancel_with_network_error_exits_as_translate_error`。
3. 已译若干块后中断:**不得留下半成品 `_zh` 文件**(重跑增量续传的前提)→ Task 3 `test_translate_file_cancel_writes_no_partial_zh`(异常先于 `_atomic_write`,契约显式钉住)。
4. Ctrl+C 落在 worker **退避 sleep(1s/2s)期间**:sleep 不可被 cancel 打断,最坏残留 = 本次 sleep 余量(≤2s),醒来即由尝试顶部检查退出——秒级可接受,不修 sleep 本身 → Task 2 `test_translate_text_cancel_before_attempt_makes_no_request` 钉住尝试顶部检查;sleep 不可打断为注明的预期行为,无专属测试。
5. 大列表中断时**海量未启动任务**:由既有 `cancel_futures=True` 清队,中断后不得再译剩余文件 → 既有 `test_run_batch_broken_pipe_cancels_pending`(断言不动)+ Task 4 KI 测试。

## File Structure

- Modify: `src/md2zh/api.py` — 加 `monotonic` 导入、`STREAM_DEADLINE` 常量、`translate_text` 的 `cancel` 参数与三处检查(Task 1、2)
- Modify: `src/md2zh/translator.py` — 六个内部函数签名贯穿 `cancel`、`_translate_long` chunk 边界检查、`run_batch` 轮询等待 + 取消令牌(Task 3、4)
- Test: `tests/test_api.py`、`tests/test_translator.py`
- Docs: `CHANGELOG.md`、`CLAUDE.md`、spec 措辞修正(Task 6)
- 零改动:`cli.py`、`formats.py`、`markdown.py`、`html.py`、`txt.py`、`checks.py`、`ignore.py`

---

### Task 1: api.py 流总时长上限(STREAM_DEADLINE)

**Files:**
- Modify: `src/md2zh/api.py`(导入行、常量区、`translate_text` 的 `iter_lines` 循环)
- Test: `tests/test_api.py`

**Interfaces:**
- Consumes: 既有 `_FakeResponse`/`_sse`/`sleep_calls` fixture(tests/test_api.py:99-145)。
- Produces: `api.STREAM_DEADLINE = 600`(模块常量);`api.monotonic`(模块属性,`from time import monotonic, sleep` 合并在既有导入行);`translate_text` 流循环顶部新检查抛 `TranslateError(f"流式响应超时(总时长超过 {STREAM_DEADLINE}s)")`,经既有重试轨道。

- [ ] **Step 1: 写失败测试**

在 tests/test_api.py 的 `_FakeStatusResponse` 之后加辅助类与两个测试(文件已 `import pytest`;无需新导入):

```python
class _TickingResponse(_FakeResponse):
    """每吐一行把假时钟推进 step 秒:模拟被心跳续命的慢流。"""

    def __init__(self, lines, clock, step):
        super().__init__(lines)
        self._clock, self._step = clock, step

    def iter_lines(self):
        for ln in self._lines:
            self._clock[0] += self._step
            yield ln.encode("utf-8")


def test_stream_deadline_is_literal_value():
    # 值钉死为字面量(不从实现派生):改常量必须同时改这里,这正是想要的摩擦
    assert api.STREAM_DEADLINE == 600


def test_translate_text_stream_deadline_exceeded(monkeypatch, sleep_calls):
    # 心跳续命流:每次读都按时返回但总时长无界——2026-12-14 现场实证的 hang 根因。
    # 超过 STREAM_DEADLINE 必须抛错并走既有重试轨道
    clock = [0.0]
    monkeypatch.setattr(api, "monotonic", lambda: clock[0])
    count = {"n": 0}

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        # ": keepalive" 是 SSE 注释行,会被 data: 过滤器跳过——检查必须在过滤器之前
        return _TickingResponse([": keepalive"] * 10, clock, 61)

    monkeypatch.setattr(api.requests, "post", fake_post)
    with pytest.raises(api.TranslateError) as e:
        api.translate_text("http://x/v1", "m", "p", 1024)
    assert "流式响应超时" in str(e.value)
    assert count["n"] == api.RETRY_TIMES + 1
    assert sleep_calls == [api.RETRY_BACKOFF, api.RETRY_BACKOFF * 2]


def test_translate_text_stream_at_deadline_not_raised(monkeypatch):
    # 钉住比较符为「>」:总时长恰好等于 STREAM_DEADLINE 的慢流不误杀
    clock = [0.0]
    monkeypatch.setattr(api, "monotonic", lambda: clock[0])
    step = api.STREAM_DEADLINE / 2  # 2 行 × 300s = 600s == 阈值

    def fake_post(url, json, timeout, stream, headers=None):
        return _TickingResponse([_sse("好"), "data: [DONE]"], clock, step)

    monkeypatch.setattr(api.requests, "post", fake_post)
    assert api.translate_text("http://x/v1", "m", "p", 1024) == "好"
```

- [ ] **Step 2: 跑测试确认 RED**

Run: `python -m pytest tests/test_api.py -k "deadline or at_deadline" -v`
Expected: FAIL,`AttributeError: ... no attribute 'STREAM_DEADLINE'`(并核对确有用例执行,防 `-k` 落空假阳性)。

- [ ] **Step 3: 最小实现**

`src/md2zh/api.py`:
1. 导入行 `from time import sleep` 改为 `from time import monotonic, sleep`。
2. `REQUEST_TIMEOUT = 120` 之后加常量(带注释,说明推导:健康 chunk 实测 30~90s;600s = 5×REQUEST_TIMEOUT,为 ollama 慢硬件合法慢流留余量;`shortcut: 600 是经验值,ollama 实测合法流超 600s 被误杀时改为随 max_tokens 缩放或加 CLI 开关`——按 CLAUDE.md 留痕格式写成代码注释)。
3. `translate_text` 内:每次尝试进入 `try` 前记 `start = monotonic()`;`for raw in resp.iter_lines():` 循环体**顶部**(在 `if not raw: continue` 与 `data:` 过滤之前)加:

```python
if monotonic() - start > STREAM_DEADLINE:
    raise TranslateError(f"流式响应超时(总时长超过 {STREAM_DEADLINE}s)")
```

抛出的 TranslateError 被既有 `except (requests.RequestException, TranslateError)` 接住 → 重试 → 耗尽后既有 `raise TranslateError(str(last_error))` 透出消息。

- [ ] **Step 4: 跑测试确认 GREEN + 全量不回归**

Run: `python -m pytest tests/test_api.py -v` → 全 PASS;`python -m pytest -q` → 全 PASS。

- [ ] **Step 5: Commit**

```bash
git add src/md2zh/api.py tests/test_api.py
git commit -m "fix(api): SSE 流增加总时长上限,防心跳续命流无限挂起

现场实证(py-spy 三快照):timeout=120 只约束单次 socket 读,网关心跳
字节可使 iter_lines 无限循环。新增 STREAM_DEADLINE=600s 总时长检查,
超限走既有重试轨道。

Co-Authored-By: Claude Code <noreply@anthropic.com>"
```

---

### Task 2: api.translate_text 取消令牌

**Files:**
- Modify: `src/md2zh/api.py`(`translate_text` 签名与三处检查)
- Test: `tests/test_api.py`(需新增 `import threading`)

**Interfaces:**
- Consumes: Task 1 后的 `translate_text` 循环结构。
- Produces: `api.translate_text(api_base: str, model: str, prompt: str, max_tokens: int, ollama: bool = False, cancel: threading.Event | None = None) -> str`;取消语义:抛 `TranslateError("已取消")`,不重试、不退避;`cancel=None` 时所有检查为 no-op(单文件/stdin 路径行为逐字节不变)。api.py 顶部加 `import threading`(仅类型注解与 Event 协议,stdlib)。

**实现要点(检查落点,签名与测试已钉死语义):**
1. `for attempt in range(RETRY_TIMES + 1):` 循环顶部(`try` 之外):`if cancel is not None and cancel.is_set(): raise TranslateError("已取消")`。
2. `iter_lines` 循环顶部、Task 1 的 deadline 检查**之前**:同款检查抛 `TranslateError("已取消")`(取消比超时更紧迫,先判)。
3. 两个 except 分支(`requests.HTTPError` 与 `(requests.RequestException, TranslateError)`)各自**最前面**加:`if cancel is not None and cancel.is_set(): raise TranslateError("已取消") from e`——短路,不进入 last_error/重试/退避;包装成 TranslateError 保证异常类型对调用方安全(裸 ConnectionError 会穿透 translate_file 的 except 面打堆栈)。

- [ ] **Step 1: 写失败测试**

tests/test_api.py 顶部加 `import threading`;在 Task 1 测试之后加:

```python
def test_translate_text_cancel_before_attempt_makes_no_request(monkeypatch, sleep_calls):
    # cancel 已置位:不发请求、不重试、不退避
    cancel = threading.Event()
    cancel.set()
    count = {"n": 0}

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        return _FakeResponse([_sse("好"), "data: [DONE]"])

    monkeypatch.setattr(api.requests, "post", fake_post)
    with pytest.raises(api.TranslateError) as e:
        api.translate_text("http://x/v1", "m", "p", 1024, cancel=cancel)
    assert "已取消" in str(e.value)
    assert count["n"] == 0
    assert sleep_calls == []


class _CancelMidwayResponse(_FakeResponse):
    """吐完第一行后置位 cancel:模拟主线程在流中途按下 Ctrl+C。"""

    def __init__(self, lines, cancel):
        super().__init__(lines)
        self._cancel = cancel

    def iter_lines(self):
        it = super().iter_lines()
        yield next(it)
        self._cancel.set()
        yield from it


def test_translate_text_cancel_midstream_no_retry(monkeypatch, sleep_calls):
    cancel = threading.Event()
    count = {"n": 0}

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        return _CancelMidwayResponse(
            [_sse("部分"), _sse("后续"), "data: [DONE]"], cancel)

    monkeypatch.setattr(api.requests, "post", fake_post)
    with pytest.raises(api.TranslateError) as e:
        api.translate_text("http://x/v1", "m", "p", 1024, cancel=cancel)
    assert "已取消" in str(e.value)
    assert count["n"] == 1        # 不重试
    assert sleep_calls == []      # 不退避


def test_translate_text_cancel_with_network_error_exits_as_translate_error(
        monkeypatch, sleep_calls):
    # 网络错误与取消同刻发生:必须包装为 TranslateError 短路——裸 ConnectionError
    # 会穿透 translate_file 的 except 面,单文件模式打 Python 堆栈
    cancel = threading.Event()
    count = {"n": 0}

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        cancel.set()
        raise requests.ConnectionError("网络错误")

    monkeypatch.setattr(api.requests, "post", fake_post)
    with pytest.raises(api.TranslateError) as e:
        api.translate_text("http://x/v1", "m", "p", 1024, cancel=cancel)
    assert "已取消" in str(e.value)
    assert count["n"] == 1
    assert sleep_calls == []
```

- [ ] **Step 2: 跑测试确认 RED**

Run: `python -m pytest tests/test_api.py -k "cancel" -v`
Expected: 3 个 FAIL,`TypeError: translate_text() got an unexpected keyword argument 'cancel'`;核对确有用例执行。

- [ ] **Step 3: 最小实现**

按上方「实现要点」改 `translate_text`(签名加 `cancel: threading.Event | None = None`;三处检查;`import threading`)。

- [ ] **Step 4: GREEN + 全量**

Run: `python -m pytest tests/test_api.py -v` 全 PASS;`python -m pytest -q` 全 PASS(cancel=None 缺省,translator 侧尚未传参,既有 fake 不受影响)。

- [ ] **Step 5: Commit**

```bash
git add src/md2zh/api.py tests/test_api.py
git commit -m "fix(api): translate_text 支持取消令牌,命中即短路退出不重试不退避

Co-Authored-By: Claude Code <noreply@anthropic.com>"
```

---

### Task 3: translator 链路贯穿 cancel + chunk 边界协作取消

**Files:**
- Modify: `src/md2zh/translator.py`(`translate_file`/`_translate_document`/`_translate_long`/`_translate_chunk`/`_repair`/`_translate_frontmatter` 签名与转发)
- Test: `tests/test_translator.py`

**Interfaces:**
- Consumes: Task 2 的 `api.translate_text(..., cancel=...)`。
- Produces(后续任务与测试依赖的确切签名,全部 keyword 追加、默认 None):
  - `translate_file(src_path, *, force, glossary, api_base, model, repair=0, ollama=False, fmt=None, cancel: threading.Event | None = None)`
  - `_translate_document(text, glossary, api_base, model, *, fmt=None, source="", repair=0, ollama=False, cancel=None)`
  - `_translate_long(text, glossary, api_base, model, *, mapping, source="", repair=0, ollama=False, fmt=None, cancel=None)`
  - `_translate_chunk(src, glossary, api_base, model, max_tokens, context="", *, source="", repair=0, ollama=False, fmt=None, cancel=None)`
  - `_repair(make_prompt, check, *, api_base, model, max_tokens, label, source="", retries=0, ollama=False, cancel=None)`
  - `_translate_frontmatter(fm, glossary, api_base, model, ollama=False, cancel=None)`
  - `_translate_long` 的 chunk 循环顶部:`if cancel is not None and cancel.is_set(): raise api.TranslateError("已取消")`(在 UNSENDABLE_LIMIT 判断之前)。
  - `run_single`/`run_stdin` 不创建令牌(缺省 None,行为逐字节不变)。

- [ ] **Step 1: 写失败测试**

tests/test_translator.py 末尾加(文件已有 `import threading`):

```python
def test_cancel_threaded_to_api_across_paths(monkeypatch, tmp_path):
    # cancel 沿 translate_file 全链路透传到 api.translate_text(单次调用路径 +
    # frontmatter/分段长文路径),与 ollama 透传守卫同构
    seen = []

    def fake(api_base, model, prompt, max_tokens, ollama=False, cancel=None):
        seen.append(cancel)
        return "译文"

    monkeypatch.setattr(api, "translate_text", fake)
    cancel = threading.Event()
    short = tmp_path / "s.md"
    short.write_text("# Hi", encoding="utf-8")
    r = translator.translate_file(str(short), force=False, glossary=[],
                                  api_base="http://x", model="m", cancel=cancel)
    assert r.status == "ok"
    assert seen == [cancel]                     # 短文档单次调用路径

    long_src = tmp_path / "l.md"
    long_src.write_text("---\ntitle: Hello\n---\n" + "正文\n\n" * 1500,
                        encoding="utf-8")
    monkeypatch.setattr(translator, "SINGLE_CALL_LIMIT", 100)
    seen.clear()
    r = translator.translate_file(str(long_src), force=False, glossary=[],
                                  api_base="http://x", model="m", cancel=cancel)
    assert r.status == "ok"
    assert len(seen) >= 3 and all(c is cancel for c in seen)  # frontmatter + 分段


def test_translate_long_stops_between_chunks_on_cancel(monkeypatch):
    # chunk 边界协作取消:置位后剩余 chunk 不再送 API
    cancel = threading.Event()
    calls = {"n": 0}

    def fake(api_base, model, prompt, max_tokens, ollama=False, cancel=None):
        calls["n"] += 1
        cancel.set()          # 第一个 chunk 译完后取消到达
        return "译文段"

    monkeypatch.setattr(api, "translate_text", fake)
    monkeypatch.setattr(translator, "CHUNK_SIZE", 100)
    text = "\n\n".join(f"第 {i} 段内容" for i in range(100))
    with pytest.raises(api.TranslateError) as e:
        translator._translate_long(text, [], "http://x", "m", mapping={},
                                   cancel=cancel)
    assert "已取消" in str(e.value)
    assert calls["n"] == 1


def test_translate_file_cancel_writes_no_partial_zh(monkeypatch, tmp_path):
    # 端到端契约:取消的文件不落半成品译文(重跑增量续传的前提)
    src = tmp_path / "A.md"
    src.write_text("# Hello", encoding="utf-8")
    cancel = threading.Event()
    cancel.set()

    def fake(api_base, model, prompt, max_tokens, ollama=False, cancel=None):
        raise api.TranslateError("已取消")

    monkeypatch.setattr(api, "translate_text", fake)
    result = translator.translate_file(str(src), force=False, glossary=[],
                                       api_base="http://x", model="m",
                                       cancel=cancel)
    assert result.status == "failed"
    assert result.exit_code == translator.EX_TEMPFAIL
    assert not (tmp_path / "A_zh.md").exists()
```

- [ ] **Step 2: RED**

Run: `python -m pytest tests/test_translator.py -k "cancel" -v`
Expected: 3 个 FAIL(`translate_file() got an unexpected keyword argument 'cancel'` 等);核对确有用例执行。

- [ ] **Step 3: 实现贯穿 + 机械补既有 fake 签名**

1. 按 Interfaces 的签名给六个函数加 `cancel=None` 并逐层转发:`translate_file → _translate_document → {_translate_frontmatter / _translate_chunk → _repair → api.translate_text / _translate_long(循环顶部检查 + _translate_chunk)}`。`_repair` 内 `api.translate_text(...)` 调用追加 `cancel=cancel`。
2. **机械适配**(断言零改动):tests/test_translator.py 中 9 个精确签名的 api.translate_text fake 补 `cancel=None`:`test_translate_file_preserves_code_block`、`test_oversized_chunk_budget_scaled`、`test_oversized_chunk_budget_capped`、`test_long_single_line_split_into_bounded_calls`、`test_unsplittable_giant_block_kept_as_is`、`test_block_at_unsendable_limit_still_translated`、`test_ollama_threads_to_translate_text`、`test_run_stdin_ollama_threads`、`test_ollama_threads_through_frontmatter_and_long_edges`。
3. 跑全量,若其他测试文件(test_cli/test_html/test_txt 等)再暴露 `unexpected keyword argument 'cancel'`,同款机械补齐;**禁止改任何断言**。

- [ ] **Step 4: GREEN + 全量**

Run: `python -m pytest -q` → 全 PASS。

- [ ] **Step 5: Commit**

```bash
git add src/md2zh/translator.py tests/
git commit -m "fix(translator): 取消令牌贯穿翻译链路,chunk 边界协作取消

被取消的文件以 failed 收尾、不落半成品译文,重跑天然增量续传;
cancel=None 时(单文件/stdin)行为逐字节不变。既有测试仅机械补
fake 签名,断言零改动(先例:v0.5.0 ollama 贯穿)。

Co-Authored-By: Claude Code <noreply@anthropic.com>"
```

---

### Task 4: run_batch 可中断轮询等待 + 取消联动

**Files:**
- Modify: `src/md2zh/translator.py`(`run_batch`、导入行、新常量)
- Test: `tests/test_translator.py`(需新增 `import _thread`)

**Interfaces:**
- Consumes: Task 3 的 `translate_file(..., cancel=...)`。
- Produces: `translator.WAIT_POLL_INTERVAL = 0.5`(模块常量,注释说明:无超时 Event.wait 在 Windows 上是 INFINITE 内核等待、信号结构性无法送达——2026-12-14 现场实证;带超时等待以 ~50ms 切片轮询信号);导入改为 `from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait`(移除 as_completed);`run_batch` 对外签名不变。

**实现要点:**
1. `executor = ThreadPoolExecutor(...)` 后创建 `cancel = threading.Event()`;`executor.submit(translate_file, p, ..., fmt=fmt)` 追加 `cancel=cancel`。
2. `for fut in as_completed(futures):` 循环替换为:

```python
pending = set(futures)
while pending:
    done, pending = wait(pending, timeout=WAIT_POLL_INTERVAL,
                         return_when=FIRST_COMPLETED)
    for fut in done:
        ...  # 既有循环体逐字不动(p = futures[fut] 起)
```

3. `except BaseException:` 分支第一行加 `cancel.set()`(在 `executor.shutdown(wait=False, cancel_futures=True)` 之前),注释说明:在飞 worker 经流循环/chunk 边界检查秒级收尾,解释器退出时的 non-daemon join 不再拖尾。

- [ ] **Step 1: 写失败测试**

tests/test_translator.py 顶部加 `import _thread`;末尾加:

```python
def test_run_batch_ctrl_c_reaches_main_and_cancels_workers(monkeypatch):
    # 现场实证:无超时 as_completed 等待使 Ctrl+C 在 Windows 上结构性无法送达。
    # 换带超时轮询后:interrupt_main 模拟的 Ctrl+C 在主线程等待期间送达 →
    # cancel 置位 → 在飞 worker 秒级收尾 → KI 重抛
    started = threading.Event()
    cancelled_seen = threading.Event()
    marks: dict[str, float] = {}

    def fake(src_path, *, force, glossary, api_base, model, repair,
             ollama=False, fmt=None, cancel=None):
        assert cancel is not None, "run_batch 未向 worker 透传 cancel"
        started.set()
        if not cancel.wait(10):
            raise AssertionError("cancel 未在 10s 内置位(worker 无法快速收尾)")
        marks["cancel_seen"] = time.monotonic()
        cancelled_seen.set()
        raise api.TranslateError("已取消")

    monkeypatch.setattr(translator, "translate_file", fake)

    def interrupter():
        assert started.wait(5), "worker 未启动"
        time.sleep(0.1)                      # 确保主线程已进入轮询等待
        marks["interrupt"] = time.monotonic()
        _thread.interrupt_main()

    t = threading.Thread(target=interrupter, daemon=True)
    t.start()
    with pytest.raises(KeyboardInterrupt):
        translator.run_batch(["a.md"], force=False, glossary=[],
                             api_base="http://x", model="m", max_threads=2)
    assert cancelled_seen.wait(5), "KI 后 cancel 未联动置位"
    t.join(5)
    assert not t.is_alive()
    # 中断送达 → cancel 置位 → worker 感知,全链路应在轮询周期 0.5s 的 4 倍余量内
    assert marks["cancel_seen"] - marks["interrupt"] < 2.0
```

- [ ] **Step 2: RED**

Run: `python -m pytest tests/test_translator.py::test_run_batch_ctrl_c_reaches_main_and_cancels_workers -v`
Expected: FAIL(`translate_file` fake 收到意外关键字 `cancel`,或 KI 未如期送达);核对确有用例执行。

- [ ] **Step 3: 实现 + 机械补既有 fake 签名**

1. 按「实现要点」改 `run_batch` 与导入。
2. **机械适配**(断言零改动):tests/test_translator.py 中 12 个精确签名的 translate_file fake 补 `cancel=None`:`test_run_batch_existing_translation_not_submitted`、`test_run_batch_duplicate_entries_translated_once`、`test_run_batch_skip_warn_precedes_workers`、`test_run_batch_parallel_submits_all`、`test_run_batch_completed_first_printed_first`、`test_run_batch_unexpected_error_continues`、`test_run_batch_keyboard_interrupt_reraises`、`test_run_batch_keyboard_interrupt_does_not_wait`、`test_run_batch_broken_pipe_cancels_pending`、`test_run_batch_stderr_goes_through_warn`、`test_run_batch_stderr_routes_all_branches`、`test_run_batch_threads_ollama_to_translate_file`。其他文件同款处理(如有)。

- [ ] **Step 4: GREEN + 全量(重点盯既有时序测试)**

Run: `python -m pytest -q` → 全 PASS。特别核对 `test_run_batch_completed_first_printed_first`(FIRST_COMPLETED 由 done 回调即时唤醒,0.5s 只是轮询上界,乱序语义不变)与 `test_run_batch_broken_pipe_cancels_pending` 不需改断言;若慢机器 flaky,仅允许放大既有时差余量并在提交信息注明。

- [ ] **Step 5: Commit**

```bash
git add src/md2zh/translator.py tests/test_translator.py
git commit -m "fix(translator): run_batch 改带超时轮询等待,Windows Ctrl+C 可中断并联动取消

无超时 Event.wait 在 Windows 上是 INFINITE 内核等待,信号结构性无法送达
(2026-12-14 py-spy 现场实证)。换 wait(timeout=0.5, FIRST_COMPLETED)
轮询;BaseException 分支先置位取消令牌再关停,在飞 worker 秒级收尾,
解释器退出的 non-daemon join 不再拖尾。

Co-Authored-By: Claude Code <noreply@anthropic.com>"
```

---

### Task 5: 变异测试 + 全量回归 + 真实 API 手工验证

**Files:** 无新增(验证关卡;若变异暴露缺陷,修复随对应任务文件提交)

**Interfaces:**
- Consumes: Task 1-4 的全部产物。
- Produces: 验证结论(记录到 `.superpowers/sdd/progress.md` 或执行日志)。

- [ ] **Step 1: 五项变异逐一验证(Edit 工具改源码,严禁 sed;每项跑完 `git checkout -- src/` 还原)**

| # | 变异(用 Edit) | 期望报警的测试 | Run |
|---|---|---|---|
| 1 | `api.py` deadline 检查 `>` 改 `>=` | `test_translate_text_stream_at_deadline_not_raised` | `python -m pytest tests/test_api.py -k at_deadline -v` |
| 2 | 删除 `api.py` 流循环内 cancel 检查 | `test_translate_text_cancel_midstream_no_retry` | `python -m pytest tests/test_api.py -k midstream -v` |
| 3 | 删除 `api.py` 两个 except 分支的 cancel 短路 | `test_translate_text_cancel_with_network_error_exits_as_translate_error`(count==3≠1) | `python -m pytest tests/test_api.py -k network_error_exits -v` |
| 4 | 删除 `_translate_long` chunk 边界检查 | `test_translate_long_stops_between_chunks_on_cancel` | `python -m pytest tests/test_translator.py -k stops_between -v` |
| 5 | `run_batch` 的 `wait(...)` 轮询改回 `as_completed(futures)` | `test_run_batch_ctrl_c_reaches_main_and_cancels_workers`(cancelled_seen 超时) | `python -m pytest tests/test_translator.py -k ctrl_c -v` |

每项必须核对输出**确有 ≥1 个用例执行且 FAILED**(`-k` 过滤落空的 0 用例执行不算通过——2026-11-11 实测踩过的假阳性)。变异 5 会让该测试跑约 10s(worker 的 cancel.wait 超时路径),属预期。

- [ ] **Step 2: 还原后全量回归**

Run: `python -m pytest -q` 与 `git status --short`(确认 src/ 无残留变异)。
Expected: 全 PASS、工作区干净(除计划内文件)。

- [ ] **Step 3: 提交信息门禁**

Run: `pipx run --spec commitizen cz check --rev-range v0.7.5..HEAD`
Expected: 全部合规。

- [ ] **Step 4: 真实 API 手工验证(需联网;无网则记录跳过)**

1. 正常路径不被 deadline 误杀:`md2zh data/sample_en.md --force` → 退出 0、零警告、`data/sample_zh.md` 无 `@@@` 残留(真实 API 产物不入库)。
2. 批量 Ctrl+C(**用户手工**,终端相关):造 3~5 个待译文件的小列表,`md2zh --filelist temp/tiny.txt -c 2` 运行中按 Ctrl+C → 预期 stderr 打印「md2zh: 已中断」、**秒级**退出、退出码 130(`echo $?`);已写盘译文完好,被中断文件无半成品 `_zh`。

- [ ] **Step 5: 记录验证结果**(无代码提交;结果写入进度台账)

---

### Task 6: 文档回填(CHANGELOG / CLAUDE.md / spec 措辞)

**Files:**
- Modify: `CHANGELOG.md`、`CLAUDE.md`、`docs/superpowers/specs/2026-12-14-batch-hang-fixes-design.md`

**Interfaces:**
- Consumes: Task 1-5 的实现与验证结论。
- Produces: 发布前文档就绪。

- [ ] **Step 1: CHANGELOG.md** 按既有条目风格(实证数据 + 根因 + 修复 + 验证)在 `[Unreleased]`(无则新建)写三修复条目,含:178 万行列表 + `-c 500` 现场、py-spy 取证结论、CLOSE_WAIT 1134、`interrupt_main` 测试手法、变异测试 5/5。先读既有条目再仿写,版本号留待 Task 7 的 bump 改名。

- [ ] **Step 2: CLAUDE.md** 三处:
1. Recent Updates 顶部新增「批量 hang 三修复(2026-12-14)」条目(含取证方法论:py-spy 多次快照对比线程栈与远端 IP、CLOSE_WAIT 计数判读、Windows 无超时等待不可中断的机理、`_thread.interrupt_main()` 行为测试手法)。
2. Important Notes:修订 v0.4.0 已知限制「Ctrl+C 后运行中请求至多延续约 6 分钟」——已被取消令牌取代(残留上界 = 当前流式行/chunk 边界 + 退避 sleep ≤2s);新增已知限制:`STREAM_DEADLINE=600s` 对 ollama 慢硬件合法慢流的误杀窗口(**重开触发**:ollama 实测合法流超 600s 被截断重试——届时按 max_tokens 缩放或加 CLI 开关)、取消检查粒度为「流式行/chunk 边界」而非字节级。
3. Architecture 段 `translator.py`/`api.py` 职责描述补取消令牌与 deadline 一笔。

- [ ] **Step 3: spec 措辞修正** `2026-12-14-batch-hang-fixes-design.md` 反目标与验收中「既有测试 0 改写」修正为「既有测试**断言** 0 改写;fake 签名随关键字参数线程化机械补 `cancel=None`(先例:v0.5.0 ollama 贯穿,实测 21 处)」——诚实反映实施事实。

- [ ] **Step 4: CRLF 归一与复核**(CLAUDE.md 行尾告诫:Edit 多行插入可能混入 LF):

```bash
python -c "
for p in ['CHANGELOG.md', 'CLAUDE.md', 'docs/superpowers/specs/2026-12-14-batch-hang-fixes-design.md']:
    d = open(p, 'rb').read()
    n = d.replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')
    if n != d: open(p, 'wb').write(n)
    print(p, 'CRLF=%d 裸LF=%d' % (n.count(b'\r\n'), n.count(b'\n') - n.count(b'\r\n')))"
git diff --stat   # 核对改动行数符合预期,不是整文件重写
```

- [ ] **Step 5: Commit**

```bash
git add CHANGELOG.md CLAUDE.md docs/superpowers/specs/2026-12-14-batch-hang-fixes-design.md
git commit -m "docs: 回填批量 hang 三修复的根因、取证方法论与已知限制修订

Co-Authored-By: Claude Code <noreply@anthropic.com>"
```

---

### Task 7: 发版与合并(含用户确认点)

**Files:**
- Modify: `src/md2zh/__init__.py`、`pyproject.toml`、`README.md`(徽章)——均由 cz bump 自动改

**Interfaces:**
- Consumes: Task 1-6 全部完成、全量测试绿。
- Produces: 新版本 tag 与 main 合并。

- [ ] **Step 1: bump 预演** `pipx run --spec commitizen cz bump --dry-run`(按 fix 提交自动定级,预期 PATCH 0.7.5 → 0.7.6;若自动定级异常,用 `--increment PATCH` 显式指定并核查 bump_map 守卫测试仍绿)。

- [ ] **Step 2: 正式 bump** `pipx run --spec commitizen cz bump`(精确改 3 个文件各 1 行 + 打 tag);CHANGELOG 的 `[Unreleased]` 改名为新版本并补链接引用。

- [ ] **Step 3: 版本一致性手工核对**(无自动哨兵,发版必做):`pip install -e .` 后比对 `python -c "import importlib.metadata; print(importlib.metadata.version('md2zh'))"`、`python -c "import md2zh; print(md2zh.__version__)"`、`md2zh --version` 三者一致。

- [ ] **Step 4: 全量回归** `python -m pytest -q` 全绿。

- [ ] **Step 5: 合并回 main(fast-forward)** `git checkout main && git merge --ff-only fix/batch-hang`。

- [ ] **Step 6: 【用户确认点】push origin main + tag**——外向操作,推送前征得用户同意:`git push origin main --follow-tags`。

---

## Self-Review 结论(计划作者已核)

- **Spec 覆盖**:修复1→Task 1;修复2→Task 4;修复3→Task 2+3+4;验收(变异/回归/手工)→Task 5;文档→Task 6;发版→Task 7;非目标(-c、语言检测、内存优化)无任务,正确。
- **类型一致**:`cancel` 参数名、`STREAM_DEADLINE`、`WAIT_POLL_INTERVAL`、`TranslateError("已取消")`/`("流式响应超时...")` 消息子串在任务间一致;测试断言的子串与实现消息逐字对应。
- **已知偏差(诚实标注)**:spec 原文「既有测试 0 改写」在实施中为「断言 0 改写 + 21 处 fake 签名机械补参」,Task 6 Step 3 修正 spec 措辞。
- **Review Focus 5 项**均已落到具体任务的具名测试。
