import sys
import threading
import time

import pytest

from md2zh import api


def test_load_glossary_default_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "DEFAULT_GLOSSARY", str(tmp_path / "no.json"))
    assert api.load_glossary(None) == []


def test_load_glossary_explicit_missing():
    with pytest.raises(FileNotFoundError):
        api.load_glossary("/nonexistent/glossary.json")


def test_load_glossary_ok(tmp_path):
    p = tmp_path / "g.json"
    p.write_text('{"carbon fiber": "碳纤维", "API": "API"}', encoding="utf-8")
    assert api.load_glossary(str(p)) == ["carbon fiber→碳纤维", "API→API"]


def test_load_glossary_bad_json(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("不是 json", encoding="utf-8")
    with pytest.raises(ValueError):
        api.load_glossary(str(p))

def test_load_glossary_default_non_dict_warns(tmp_path, monkeypatch, capsys):
    # 默认术语表不是 JSON 对象时与格式错误同样警告,而非静默忽略
    p = tmp_path / "g.json"
    p.write_text("[1, 2]", encoding="utf-8")
    monkeypatch.setattr(api, "DEFAULT_GLOSSARY", str(p))
    assert api.load_glossary(None) == []
    assert "警告" in capsys.readouterr().err


def test_build_prompt_contains_constraints():
    prompt = api.build_prompt("Hello", [], "")
    assert "【源文】" in prompt and "Hello" in prompt
    assert "【约束要求】" in prompt
    assert "严格保留 markdown 语法结构" in prompt
    assert "不得翻译或修改 @@@...@@@ 占位符" in prompt
    assert "只输出译文,不要有任何额外说明。" in prompt


def test_build_prompt_glossary_and_fix():
    prompt = api.build_prompt("x", ["A→甲"], "加黑标记不成对")
    assert "【硬性要求】专名/术语对照: A→甲" in prompt
    assert "上次翻译存在以下问题,请修正: 加黑标记不成对" in prompt


def test_build_prompt_with_context():
    prompt = api.build_prompt("x", [], context="前文参考")
    assert "【上下文参考】" in prompt
    assert "前文参考" in prompt


def test_build_prompt_context_adds_isolation_constraint():
    # 携带上下文时追加硬约束:输出不得包含上下文参考的任何内容
    prompt = api.build_prompt("x", [], context="前文参考")
    assert "【硬性要求】输出仅包含【源文】的译文,不得翻译或输出【上下文参考】中的任何内容。" in prompt


def test_build_prompt_without_context_has_no_isolation_constraint():
    # 无上下文时约束行数与现状一致,不出现隔离约束
    prompt = api.build_prompt("x", [], "")
    assert "不得翻译或输出【上下文参考】" not in prompt


def test_build_prompt_sparse_constraints():
    # 稀疏化实验:约束并条,不再逐项点名加黑与链接标记
    prompt = api.build_prompt("x", [], "")
    assert "严格保留 markdown 语法结构,全部格式标记与链接结构原样保留,仅翻译文字内容。" in prompt
    assert "不得翻译或修改 @@@...@@@ 占位符。" in prompt
    assert "表格保持行数与列数,分隔行保持。" in prompt
    assert "加黑标记必须成对出现" not in prompt
    assert "只翻译显示文本" not in prompt


def test_build_frontmatter_prompt():
    prompt = api.build_frontmatter_prompt("---\ntitle: Hi\n---", [], "")
    assert "key 保持不变,只翻译 value" in prompt
    assert "title: Hi" in prompt
    assert "保持首尾 --- 标记" in prompt


def test_build_frontmatter_prompt_glossary_and_fix():
    # 钉住共享约束装配逻辑在 frontmatter 侧的文本,防止两处漂移
    prompt = api.build_frontmatter_prompt("---\ntitle: Hi\n---", ["A→甲"], "缺 --- 标记")
    assert "【硬性要求】专名/术语对照: A→甲" in prompt
    assert "上次翻译存在以下问题,请修正: 缺 --- 标记" in prompt


import json

import requests


class _FakeResponse:
    """模拟 requests 流式响应。"""

    def __init__(self, lines):
        self._lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        pass

    def iter_lines(self):
        for ln in self._lines:
            yield ln.encode("utf-8")


def _sse(delta: str) -> str:
    return "data: " + json.dumps({"choices": [{"delta": {"content": delta}}]})


class _FakeStatusResponse(_FakeResponse):
    """raise_for_status 抛指定状态码的 HTTPError(模拟网关 4xx/5xx)。"""

    def __init__(self, status_code):
        super().__init__([])
        self._status = status_code

    def raise_for_status(self):
        resp = requests.Response()
        resp.status_code = self._status
        raise requests.HTTPError(f"{self._status} Error", response=resp)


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

    monkeypatch.setattr(api, "uniform", lambda lo, hi: 1.0)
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


def test_translate_text_cancel_during_backoff_wakes_immediately(
        monkeypatch, sleep_calls):
    # 504 长退避(25s)期间取消置位:cancel.wait 立即唤醒并短路,
    # 不再发起下一次请求——不可打断的 sleep 会让 Ctrl+C 残留可达 50s
    count = {"n": 0}

    class _CancelDuringBackoff(threading.Event):
        def __init__(self):
            super().__init__()
            self.wait_calls = []

        def wait(self, timeout=None):
            self.wait_calls.append(timeout)
            return True  # 退避等待期间取消置位

    cancel = _CancelDuringBackoff()

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        return _FakeStatusResponse(504)

    monkeypatch.setattr(api, "uniform", lambda lo, hi: 1.0)
    monkeypatch.setattr(api.requests, "post", fake_post)
    with pytest.raises(api.TranslateError) as e:
        api.translate_text("http://x/v1", "m", "p", 1024, cancel=cancel)
    assert "已取消" in str(e.value)
    assert count["n"] == 1
    assert cancel.wait_calls == [api.GATEWAY_TIMEOUT_BACKOFFS[0]]
    assert sleep_calls == []


def test_backoff_with_unset_cancel_waits_full_delay(monkeypatch, sleep_calls):
    # 批量生产路径:cancel 非 None 且未置位时,退避经 cancel.wait 等满时返回 False
    # (记录调用而不真等),不落到 sleep 分支——这是批量 504 长退避的主路径。
    # 用假 Event 的 wait 恒 True 只能钉住唤醒,钉不住这条路径;
    # 504 四轮失败后成功,覆盖含 5m/10m 在内的完整计划
    class _SpyEvent(threading.Event):
        def __init__(self):
            super().__init__()
            self.wait_calls = []

        def wait(self, timeout=None):
            self.wait_calls.append(timeout)
            return False  # 未置位,等待期满

    cancel = _SpyEvent()
    count = {"n": 0}

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        if count["n"] < 5:
            return _FakeStatusResponse(504)
        return _FakeResponse([_sse("译文"), "data: [DONE]"])

    monkeypatch.setattr(api, "uniform", lambda lo, hi: 1.0)
    monkeypatch.setattr(api.requests, "post", fake_post)
    assert api.translate_text("http://x/v1", "m", "p", 1024, cancel=cancel) == "译文"
    assert count["n"] == 5
    assert cancel.wait_calls == list(api.GATEWAY_TIMEOUT_BACKOFFS)
    assert sleep_calls == []  # cancel 路径不走 sleep


@pytest.fixture(autouse=True)
def sleep_calls(monkeypatch):
    """重试退避不真等:记录 sleep 秒数供断言,避免拖慢测试套件。

    刻意不加 raising=False:api.sleep 一旦被重命名,这里必须立刻报错。
    否则打桩静默失效、测试开始真的等待,套件从 3 秒变成几十秒且无任何提示。
    """
    calls = []
    monkeypatch.setattr(api, "sleep", calls.append)
    return calls


def test_translate_text_stream(monkeypatch):
    calls = {}

    def fake_post(url, json, timeout, stream, headers=None):
        calls["payload"] = json
        calls["headers"] = headers
        return _FakeResponse([_sse("你"), _sse("好"), "data: [DONE]"])

    monkeypatch.setattr(api.requests, "post", fake_post)
    result = api.translate_text("http://x/v1", "m", "提示词", 1024)
    assert result == "你好"
    assert calls["payload"]["stream"] is True
    assert calls["payload"]["chat_template_kwargs"] == {"enable_thinking": False}
    # 网关对默认 UA 返回 412,必须显式携带 User-Agent
    assert calls["headers"]["User-Agent"] == "Index-Translate-Client/1.0"


def test_translate_text_retries_then_raises(monkeypatch):
    count = {"n": 0}

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        raise requests.ConnectionError("网络错误")

    monkeypatch.setattr(api.requests, "post", fake_post)
    with pytest.raises(api.TranslateError):
        api.translate_text("http://x/v1", "m", "p", 1024)
    assert count["n"] == api.RETRY_TIMES + 1


def test_retry_backs_off_between_attempts(monkeypatch, sleep_calls):
    # 瞬时 412(网关抖动/限流)需退避后再试:此前循环内无 sleep,3 次尝试在
    # 数十毫秒内打光,故障窗口未消退即全部失败(用户实测稍后手动重试即成功)。
    # 412 与 504 共用长计划(用户裁决),快速两轮取计划前两档
    count = {"n": 0}

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        if count["n"] < 3:
            return _FakeStatusResponse(412)
        return _FakeResponse([_sse("译文"), "data: [DONE]"])

    monkeypatch.setattr(api, "uniform", lambda lo, hi: 1.0)  # jitter 钉 1.0,序列断言取精确值
    monkeypatch.setattr(api.requests, "post", fake_post)
    assert api.translate_text("http://x/v1", "m", "p", 1024) == "译文"
    assert count["n"] == 3
    assert sleep_calls == [api.GATEWAY_TIMEOUT_BACKOFFS[0],
                           api.GATEWAY_TIMEOUT_BACKOFFS[1]]  # 412 与 504 共用长计划


def test_gateway_timeout_504_backs_off_longer(monkeypatch, sleep_calls):
    # 504 网关超时:网关已放弃等待后端,秒级退避(按瞬时 412 标定)不足以让
    # 故障窗口消退,需较长退避再试
    count = {"n": 0}

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        if count["n"] < 3:
            return _FakeStatusResponse(504)
        return _FakeResponse([_sse("译文"), "data: [DONE]"])

    monkeypatch.setattr(api, "uniform", lambda lo, hi: 1.0)
    monkeypatch.setattr(api.requests, "post", fake_post)
    assert api.translate_text("http://x/v1", "m", "p", 1024) == "译文"
    assert count["n"] == 3
    assert sleep_calls == [api.GATEWAY_TIMEOUT_BACKOFFS[0], api.GATEWAY_TIMEOUT_BACKOFFS[1]]


def test_other_5xx_keeps_short_backoff(monkeypatch, sleep_calls):
    # 长退避仅限 504:其余 5xx 与瞬时 4xx 共用秒级退避(钉住比较符是 == 504 而非 >= 500)
    count = {"n": 0}

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        if count["n"] < 3:
            return _FakeStatusResponse(502)
        return _FakeResponse([_sse("译文"), "data: [DONE]"])

    monkeypatch.setattr(api, "uniform", lambda lo, hi: 1.0)
    monkeypatch.setattr(api.requests, "post", fake_post)
    assert api.translate_text("http://x/v1", "m", "p", 1024) == "译文"
    assert count["n"] == 3
    assert sleep_calls == [api.RETRY_BACKOFF, api.RETRY_BACKOFF * 2]


def test_backoff_follows_last_error_504_then_502(monkeypatch, sleep_calls):
    # 退避按「最近一次错误」逐次评估:504→长退避,紧接 502→回到秒级
    # (防实现改成「出现过 504 即永久长退避」)
    count = {"n": 0}

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        if count["n"] == 1:
            return _FakeStatusResponse(504)
        if count["n"] == 2:
            return _FakeStatusResponse(502)
        return _FakeResponse([_sse("译文"), "data: [DONE]"])

    monkeypatch.setattr(api, "uniform", lambda lo, hi: 1.0)
    monkeypatch.setattr(api.requests, "post", fake_post)
    assert api.translate_text("http://x/v1", "m", "p", 1024) == "译文"
    assert count["n"] == 3
    assert sleep_calls == [api.GATEWAY_TIMEOUT_BACKOFFS[0], api.RETRY_BACKOFF * 2]


def test_backoff_jitter_spreads_retry_waves(monkeypatch, sleep_calls):
    # 退避上扩 0~50% 随机量:批量多线程齐步退避会在恢复瞬间齐步重试、
    # 集中冲击刚恢复的网关;下限保持标定基数不被 jitter 稀释
    bounds = []
    monkeypatch.setattr(api, "uniform",
                        lambda lo, hi: bounds.append((lo, hi)) or 1.5)
    count = {"n": 0}

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        if count["n"] < 3:
            return _FakeStatusResponse(412)
        return _FakeResponse([_sse("译文"), "data: [DONE]"])

    monkeypatch.setattr(api.requests, "post", fake_post)
    assert api.translate_text("http://x/v1", "m", "p", 1024) == "译文"
    assert bounds == [(1.0, 1.5), (1.0, 1.5)]
    assert sleep_calls == [api.GATEWAY_TIMEOUT_BACKOFFS[0] * 1.5,
                           api.GATEWAY_TIMEOUT_BACKOFFS[1] * 1.5]


def test_gateway_timeout_backoff_is_literal_value():
    # 值钉死为字面量(不从实现派生):改常量必须同时改这里,这正是想要的摩擦
    assert api.GATEWAY_TIMEOUT_BACKOFFS == (25.0, 50.0, 300.0, 600.0)


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503])
def test_retryable_status_exhausts_retries(monkeypatch, sleep_calls, status):
    # 可重试状态码(412/504 除外,二者共用「快速两轮 + 5m/10m 长退避」专属计划,
    # 见 test_long_backoff_plan_exhausts_after_five_attempts):退避重试至上限后才抛错。
    # 状态码列表刻意写成字面量、不从 api.RETRYABLE_STATUS 派生——若从常量派生,
    # 常量被改坏时参数列表会跟着缩小,测试永远发现不了(实测:删掉 429 后本用例
    # 从 5 个降到 4 个、全绿)。改常量必须同时改这里,这正是想要的摩擦。
    count = {"n": 0}

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        return _FakeStatusResponse(status)

    monkeypatch.setattr(api.requests, "post", fake_post)
    with pytest.raises(api.TranslateError):
        api.translate_text("http://x/v1", "m", "p", 1024)
    assert count["n"] == api.RETRY_TIMES + 1
    assert len(sleep_calls) == api.RETRY_TIMES  # 最后一次失败后不再等待


@pytest.mark.parametrize("status", [412, 504])
def test_long_backoff_plan_exhausts_after_five_attempts(monkeypatch, sleep_calls, status):
    # 412 前置拒绝与 504 网关超时共用长计划:25s/50s 快速两轮 + 5m/10m 长退避,
    # 4 次重试(5 次尝试)后才耗尽。序列写成字面量钉死,防 25/50/300/600 顺序被改乱
    count = {"n": 0}

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        return _FakeStatusResponse(status)

    monkeypatch.setattr(api, "uniform", lambda lo, hi: 1.0)
    monkeypatch.setattr(api.requests, "post", fake_post)
    with pytest.raises(api.TranslateError):
        api.translate_text("http://x/v1", "m", "p", 1024)
    assert count["n"] == 5
    assert sleep_calls == [25.0, 50.0, 300.0, 600.0]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_permanent_4xx_fails_fast(monkeypatch, sleep_calls, status):
    # 非可重试 4xx 源于请求本身(参数非法/鉴权/不存在),重试不会变好:
    # 立即失败,否则退避会把必然失败的请求拖得更慢
    count = {"n": 0}

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        return _FakeStatusResponse(status)

    monkeypatch.setattr(api.requests, "post", fake_post)
    with pytest.raises(api.TranslateError):
        api.translate_text("http://x/v1", "m", "p", 1024)
    assert count["n"] == 1
    assert sleep_calls == []


def test_translate_text_surfaces_gateway_error(monkeypatch):
    # 网关对参数错误(如 max_tokens 超限)返回 HTTP 200 + error 分片:
    # 曾因无 choices 被静默跳过 → 误报「API 返回空结果」,掩盖 invalid_request 真因
    err_line = "data: " + json.dumps(
        {"error": {"message": "请求参数格式错误", "type": "invalid_request"}})

    def fake_post(url, json, timeout, stream, headers=None):
        return _FakeResponse([err_line])

    monkeypatch.setattr(api.requests, "post", fake_post)
    with pytest.raises(api.TranslateError) as exc:
        api.translate_text("http://x/v1", "m", "p", 38106)
    assert "请求参数格式错误" in str(exc.value)

def test_translate_text_error_preserves_cause(monkeypatch):
    # 重试耗尽抛出的 TranslateError 应保留原始异常链,便于排查根因
    def fake_post(url, json, timeout, stream, headers=None):
        raise requests.ConnectionError("网络错误")

    monkeypatch.setattr(api.requests, "post", fake_post)
    with pytest.raises(api.TranslateError) as e:
        api.translate_text("http://x/v1", "m", "p", 1024)
    assert e.value.__cause__ is not None


def test_translate_text_recovers_on_second_try(monkeypatch):
    count = {"n": 0}

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        if count["n"] == 1:
            raise requests.ConnectionError("网络错误")
        return _FakeResponse([_sse("好"), "data: [DONE]"])

    monkeypatch.setattr(api.requests, "post", fake_post)
    assert api.translate_text("http://x/v1", "m", "p", 1024) == "好"


def test_translate_text_strips_think(monkeypatch):
    def fake_post(url, json, timeout, stream, headers=None):
        return _FakeResponse([_sse("<think>思考</think>译文"), "data: [DONE]"])

    monkeypatch.setattr(api.requests, "post", fake_post)
    assert api.translate_text("http://x/v1", "m", "p", 1024) == "译文"


def test_translate_text_empty_result_raises(monkeypatch):
    def fake_post(url, json, timeout, stream, headers=None):
        return _FakeResponse(["data: [DONE]"])

    monkeypatch.setattr(api.requests, "post", fake_post)
    with pytest.raises(api.TranslateError):
        api.translate_text("http://x/v1", "m", "p", 1024)


def test_translate_text_skips_non_dict_chunk(monkeypatch):
    # 网关可能发送非对象分片(如 data: []),应跳过而不是崩溃
    def fake_post(url, json, timeout, stream, headers=None):
        return _FakeResponse(["data: []", _sse("好"), "data: [DONE]"])

    monkeypatch.setattr(api.requests, "post", fake_post)
    assert api.translate_text("http://x/v1", "m", "p", 1024) == "好"


def test_translate_text_ollama_omits_bilibili_specifics(monkeypatch):
    # ollama 分支:payload 不带 chat_template_kwargs,不发送特殊 User-Agent
    calls = {}

    def fake_post(url, json, timeout, stream, headers=None):
        calls["payload"] = json
        calls["headers"] = headers
        return _FakeResponse([_sse("你"), _sse("好"), "data: [DONE]"])

    monkeypatch.setattr(api.requests, "post", fake_post)
    result = api.translate_text("http://localhost:11434/v1",
                                "index-translate-9b:latest", "提示词", 1024,
                                ollama=True)
    assert result == "你好"
    assert "chat_template_kwargs" not in calls["payload"]
    assert calls["payload"]["stream"] is True
    assert calls["headers"] == {}


def test_translate_text_ollama_retries_and_strips_think(monkeypatch):
    # ollama 分支沿用重试与 </think> 剥离:首次连接失败,第二次成功并剥离
    count = {"n": 0}

    def fake_post(url, json, timeout, stream, headers=None):
        count["n"] += 1
        if count["n"] == 1:
            raise requests.ConnectionError("连接被拒绝")
        return _FakeResponse([_sse("<think>思考</think>译文"), "data: [DONE]"])

    monkeypatch.setattr(api.requests, "post", fake_post)
    assert api.translate_text("http://localhost:11434/v1", "m", "p", 1024,
                              ollama=True) == "译文"
    assert count["n"] == 2


def test_build_prompt_custom_constraints():
    # 显式 constraints 替换默认 md 约束(html/txt 分派路径)
    prompt = api.build_prompt("x", [], "", constraints=["只输出纯文本译文。", "不得翻译占位符。"])
    assert "只输出纯文本译文。" in prompt
    assert "严格保留 markdown 语法结构" not in prompt


def test_build_prompt_default_is_md_constraints():
    # 缺省回落 markdown.CONSTRAINTS(等价断言,防 api 副本漂移——Task 1 审查 Important 流转)
    from md2zh import markdown
    prompt = api.build_prompt("x", [], "")
    assert all(c in prompt for c in markdown.CONSTRAINTS)
    assert "只输出纯文本译文" not in prompt  # html/txt 约束不得混入默认路径
    assert "严格保留 markdown 语法结构,全部格式标记与链接结构原样保留,仅翻译文字内容。" in prompt
    assert "表格保持行数与列数,分隔行保持。" in prompt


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


class _SplitWriter:
    """把每次 write 拆两半并让出 GIL:无锁并发下必然交错,有锁则行完整。"""

    def __init__(self):
        self.buf = ""

    def write(self, s):
        half = len(s) // 2
        self.buf += s[:half]
        time.sleep(0.001)  # 让出 GIL,给另一线程交错窗口
        self.buf += s[half:]
        return len(s)

    def flush(self):
        pass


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
