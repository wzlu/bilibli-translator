"""翻译编排:单文件全流程、修复循环、文件列表批量处理。"""

import os
import queue
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from md2zh import api, formats, ignore, markdown

# 退出码契约(规格 §8),全 CLI 唯一出处
EX_OK = 0
EX_PARTIAL = 1       # 批量模式存在失败文件
EX_USAGE = 64        # 命令行用法错误
EX_DATAERR = 65      # 术语表文件格式错误
EX_NOINPUT = 66      # 输入文件不存在
EX_IOERR = 74        # 输出写入失败
EX_TEMPFAIL = 75     # 翻译 API 临时不可用
EX_SIGINT = 130
EX_SIGPIPE = 141      # 下游管道提前关闭(128+SIGPIPE)

# 翻译策略常量(规格 §11)
SINGLE_CALL_LIMIT = 15000   # 可译文本超过该长度则分段
CHUNK_SIZE = 3000
CONTEXT_TAIL = 800          # 分段时附前段上下文参考的字符数
MAX_TOKENS_SINGLE = 8192
MAX_TOKENS_CHUNK = 4096
# 网关 max_tokens 上限:超限返回 invalid_request(实证 38106 拒、16384 通过)。
# shortcut: 16384 是公共网关实证值、非文档规格;网关调整上限或换后端时需重新标定
MAX_TOKENS_CEILING = 16384
# 无空白切点的块(压缩 JSON / 长 hash / base64)无法强制切分,只能整块送译。
# 网关限「prompt + max_tokens」总量(实证 ≈24576 tokens),预算封顶 16384 后仅剩
# 8192 tokens 给 prompt;按密集 JSON 的保守下界 2.0 字符/token 折算约 16384 字符,
# 留 25% 余量取 12000。超过则不送 API、原样保留并警告——实证 a2ui-playground
# SKILL.md 的 196937 字符单行压缩 JSON,强制切分 15 步后尾部 109948 字符无空白可切,
# 整块送译使 prompt+预算达上限 2.2~2.9 倍 → invalid_request → 整文件退出 75。
# shortcut: 12000 由网关实证总量折算而非直接标定;网关调整上限或换后端时需重新标定
UNSENDABLE_LIMIT = 12000
# 批量主线程的定时取件周期:带超时的 Queue.get / Event.wait 同属定时等待——
# Windows 上以 ~50ms 切片轮询 Ctrl+C 信号,可中断;无超时等待是 INFINITE 内核
# 等待,信号永远得不到检查(2026-12-14 py-spy 现场实证)。0.5s 只是信号响应
# 上界;完成通知经 done-callback 入队,O(1) 即时,不给「完成即输出」增加延迟
WAIT_POLL_INTERVAL = 0.5

_stderr_lock = threading.Lock()


def _warn(message: str) -> None:
    """stderr 警告串行化:批量多线程下避免行间交错。"""
    with _stderr_lock:
        print(message, file=sys.stderr)


def _vprint(message: str) -> None:
    """verbose 进度诊断:开关在 api.VERBOSE,经 _warn 锁串行化。"""
    if api.VERBOSE:
        _warn(message)


@dataclass
class TranslateResult:
    status: str       # "ok" / "skipped" / "failed"
    detail: str = ""  # 状态说明(ok 时为译文路径)
    exit_code: int = 0  # failed 时的具体退出码


def _zh_path(src_path: str) -> str:
    """ABC.md → ABC_zh.md(同目录)。"""
    stem, ext = os.path.splitext(src_path)
    return f"{stem}_zh{ext}"


def _resolve_format(fmt: formats.Format | None) -> formats.Format:
    """缺省格式回落 markdown。"""
    return fmt if fmt is not None else formats.get_format("md")


def _normalize_newlines(text: str) -> str:
    """统一为 LF。"""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _source_prefix(source: str) -> str:
    return f"{source}: " if source else ""


def _subset_mapping(text: str, mapping: dict[str, str]) -> dict[str, str]:
    """仅保留段内出现的占位符:避免每段全量扫描文档级 mapping。"""
    return {ph: mapping[ph] for ph in set(markdown.PLACEHOLDER_TOKEN_RE.findall(text))
            if ph in mapping}


def _atomic_write(path: str, content: str, newline: str = "\n") -> None:
    """同目录临时文件写入后原子替换,失败时清理临时文件。

    newline 控制换行符输出(保持源文件行尾风格)。
    """
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as f:
            f.write(content)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def translate_file(src_path: str, *, force: bool, glossary: list[str],
                   api_base: str, model: str, repair: int = 0,
                   ollama: bool = False, fmt: str | None = None,
                   cancel: threading.Event | None = None) -> TranslateResult:
    """翻译单个文件;已存在译文且未 --force 时跳过。

    fmt 缺省按扩展名推断(未知扩展名回落 md);显式指定时覆盖推断。
    """
    fmt_obj = formats.get_format(fmt or formats.infer_format(src_path))
    try:
        # newline="" 关闭读取期行尾翻译,保留源文件行尾风格供检测;内部管线随后统一为 LF
        with open(src_path, encoding="utf-8-sig", newline="") as f:
            text = f.read()
    except (FileNotFoundError, IsADirectoryError):
        return TranslateResult("failed", "文件不存在", EX_NOINPUT)
    except UnicodeDecodeError as e:
        return TranslateResult("failed", f"源文件不是 UTF-8 编码: {e}", EX_DATAERR)
    dst_path = _zh_path(src_path)
    if os.path.exists(dst_path) and not force:
        return TranslateResult("skipped", "译文已存在(使用 --force 覆盖)")
    try:
        # 保持源文件行尾风格:CRLF 源输出 CRLF,LF 源输出 LF
        newline = "\r\n" if "\r\n" in text else "\n"
        text = _normalize_newlines(text)
        translated = _translate_document(text, glossary, api_base, model,
                                         fmt=fmt_obj, source=src_path,
                                         repair=repair, ollama=ollama,
                                         cancel=cancel)
        _atomic_write(dst_path, translated.replace("\r\n", "\n"), newline=newline)
    except api.TranslateError as e:
        return TranslateResult("failed", f"翻译 API 错误: {e}", EX_TEMPFAIL)
    except UnicodeDecodeError as e:
        return TranslateResult("failed", f"源文件不是 UTF-8 编码: {e}", EX_DATAERR)
    except OSError as e:
        return TranslateResult("failed", f"读写文件失败: {e}", EX_IOERR)
    return TranslateResult("ok", dst_path)


def _translate_document(text: str, glossary: list[str], api_base: str, model: str,
                        *, fmt: formats.Format | None = None, source: str = "",
                        repair: int = 0, ollama: bool = False,
                        cancel: threading.Event | None = None) -> str:
    """文档级翻译:frontmatter 独立翻译(超过 SINGLE_CALL_LIMIT 则原样保留),正文按单次/分段策略处理。"""
    fmt = _resolve_format(fmt)
    fm, rest = fmt.split_frontmatter(text)
    protected, mapping = fmt.protect(rest)

    if fm is None:
        head = ""
    elif len(fm) > SINGLE_CALL_LIMIT:
        # 巨型 frontmatter(如 gh-aw 把 connectors/import-schema 机器配置全塞进 frontmatter)
        # 原样保留不译:单次调用必被网关拒(实证 72675 字符 prompt → invalid_request),
        # 即使被接受也会因 8192 预算静默截断(约 21000 字符起,实测 0.383 tokens/源字符);
        # frontmatter 路径无校验网,分段翻译会撕碎 YAML 结构/正则/模板表达式且损坏不可检测
        # shortcut: 阈值复用 SINGLE_CALL_LIMIT(即 8192 预算不截断的上界),未按网关 token
        # 总量单独标定;巨型 frontmatter 中确有人读散文需要翻译时,再引入 YAML 感知的分段
        _warn(f"md2zh: 警告: {_source_prefix(source)}frontmatter 过长({len(fm)} 字符),原样保留不翻译")
        head = fm
    else:
        _vprint(f"md2zh: {_source_prefix(source)}frontmatter: {len(fm)} 字符, "
                f"预算 {MAX_TOKENS_SINGLE} tokens")
        head = _translate_frontmatter(fm, glossary, api_base, model, ollama=ollama,
                                      cancel=cancel)

    if len(protected) <= SINGLE_CALL_LIMIT:
        _vprint(f"md2zh: {_source_prefix(source)}正文: {len(protected)} 字符, "
                f"预算 {MAX_TOKENS_SINGLE} tokens")
        body = _translate_chunk(protected, glossary, api_base, model, MAX_TOKENS_SINGLE,
                                source=source, repair=repair, ollama=ollama, fmt=fmt,
                                cancel=cancel)
    else:
        body = _translate_long(protected, glossary, api_base, model,
                               mapping=mapping, source=source, repair=repair,
                               ollama=ollama, fmt=fmt, cancel=cancel)

    body = fmt.restore(body, mapping)
    if head:
        return f"{head.rstrip()}\n\n{body.lstrip()}"
    return body


def _check_block(src: str, dst: str, fmt: formats.Format | None = None) -> list[str]:
    """块级校验汇总:按格式取校验器(链接/表格为 md 专有)。"""
    fmt = _resolve_format(fmt)
    problems: list[str] = []
    for fn in fmt.validators:
        problems.extend(fn(src, dst))
    return problems


def _leading_whitespace(text: str) -> str:
    """返回文本开头的空白串(回挂译文以保持分段边界与文件开头布局)。"""
    return text[:len(text) - len(text.lstrip())]


def _trailing_whitespace(text: str) -> str:
    """返回文本末尾的空白串(回挂译文以保持分段边界与文件末尾布局)。"""
    return text[len(text.rstrip()):]


def _repair(make_prompt, check, *, api_base: str, model: str,
            max_tokens: int, label: str, source: str = "", retries: int = 0,
            ollama: bool = False, cancel: threading.Event | None = None) -> str:
    """校验驱动的可选重译:失败打印警告,始终返回最后一次译文。

    retries 为校验失败后的重译次数(0 表示不重译);校验只决定是否重试,
    不回退原文——损坏块以译文形态写出,由警告提示(信任模型取舍)。
    """
    prefix = _source_prefix(source)
    problems: list[str] = []
    dst = ""
    for attempt in range(retries + 1):
        dst = api.translate_text(api_base, model, make_prompt(";".join(problems)),
                                 max_tokens, ollama=ollama, cancel=cancel)
        problems = check(dst)
        if not problems:
            return dst
        if attempt < retries:
            _warn(f"md2zh: 警告: {prefix}{label}校验失败,重译({attempt + 1}/{retries}): {';'.join(problems)}")
    if retries:
        _warn(f"md2zh: 警告: {prefix}{label}重译耗尽,采用译文: {';'.join(problems)}")
    else:
        _warn(f"md2zh: 警告: {prefix}{label}校验失败,采用译文: {';'.join(problems)}")
    return dst


def _translate_chunk(src: str, glossary: list[str], api_base: str, model: str,
                     max_tokens: int, context: str = "", *, source: str = "",
                     repair: int = 0, ollama: bool = False,
                     fmt: formats.Format | None = None,
                     cancel: threading.Event | None = None) -> str:
    """翻译一段文本:校验失败按 repair 可选重译,始终采用译文。"""
    fmt = _resolve_format(fmt)
    dst = _repair(
        make_prompt=lambda fix: api.build_prompt(src, glossary, fix_notes=fix,
                                                 context=context,
                                                 constraints=list(fmt.constraints)),
        check=lambda d: _check_block(src, d, fmt),
        api_base=api_base, model=model, max_tokens=max_tokens, label="块",
        source=source, retries=repair, ollama=ollama, cancel=cancel,
    )
    # 译文经 API strip,回挂源块首尾空白,保持分段边界与文件布局
    return _leading_whitespace(src) + dst + _trailing_whitespace(src)


def _translate_long(text: str, glossary: list[str], api_base: str, model: str,
                    *, mapping: dict[str, str], source: str = "",
                    repair: int = 0, ollama: bool = False,
                    fmt: formats.Format | None = None,
                    cancel: threading.Event | None = None) -> str:
    """超长文本:分段翻译,每段附前段上下文参考保证术语延续。

    上下文发送前还原占位符:占位符令牌不进入 API 请求,防止模型把
    上一块的占位符带入输出而触发「未知占位符」校验失败。
    """
    fmt = _resolve_format(fmt)
    parts: list[str] = []
    prev_context = ""
    half = CONTEXT_TAIL // 2
    chunks = fmt.chunk_text(text, CHUNK_SIZE)
    for i, chunk in enumerate(chunks, 1):
        # chunk 边界协作取消:批量中断时在飞文件快速收尾,异常先于原子写,不落半成品译文
        if cancel is not None and cancel.is_set():
            raise api.TranslateError("已取消")
        if len(chunk) > UNSENDABLE_LIMIT:
            # 无空白切点的超大块:整块送译必被网关按总量拒绝(见 UNSENDABLE_LIMIT),
            # 原样保留不译。prev_context 不更新——机器数据的尾部对术语延续无用,
            # 沿用上一次真实译文的上下文比塞 800 字符压缩 JSON 更省 prompt
            _warn(f"md2zh: 警告: {_source_prefix(source)}块过长且无空白切点({len(chunk)} 字符),"
                  f"原样保留不翻译")
            parts.append(chunk)
            continue
        # 不可分割的超限块(如大表格)按块长放大输出预算,避免确定性截断;
        # 封顶于网关上限(可切分的巨块已由 markdown.FORCE_SPLIT_LIMIT 强制切分)
        budget = min(max(MAX_TOKENS_CHUNK, len(chunk) * 2 + 200), MAX_TOKENS_CEILING)
        _vprint(f"md2zh: {_source_prefix(source)}块 {i}/{len(chunks)}: {len(chunk)} 字符, "
                f"预算 {budget} tokens")
        translated = _translate_chunk(chunk, glossary, api_base, model,
                                      budget, context=prev_context, source=source,
                                      repair=repair, ollama=ollama, fmt=fmt,
                                      cancel=cancel)
        parts.append(translated)
        # 前段上下文:上一段(原文+译文)尾部,先还原占位符再切尾部——
        # 上下文与文件原文同形,且不可能切出半截占位符令牌
        src_tail = fmt.restore(chunk, _subset_mapping(chunk, mapping))[-half:]
        dst_tail = fmt.restore(translated, _subset_mapping(translated, mapping))[-half:]
        prev_context = f"原文: {src_tail}\n译文: {dst_tail}"
    return "".join(parts)


def _translate_frontmatter(fm: str, glossary: list[str], api_base: str, model: str,
                           ollama: bool = False,
                           cancel: threading.Event | None = None) -> str:
    """frontmatter 独立翻译:仅译 value,不校验、不重译、不回退。

    key 与 --- 标记由提示词约束保持;模型偏差直接采用(信任模型取舍,同 v0.2.4 加黑)。
    """
    return api.translate_text(api_base, model,
                              api.build_frontmatter_prompt(fm, glossary),
                              MAX_TOKENS_SINGLE, ollama=ollama, cancel=cancel)


def parse_filelist(path: str) -> list[str]:
    """解析文件列表:跳过空行与 # 注释行,行首尾去空白。

    utf-8-sig 兼容带 BOM 的文件列表(如 Windows 记事本保存)。
    """
    with open(path, encoding="utf-8-sig") as f:
        return [line.strip() for line in f
                if line.strip() and not line.lstrip().startswith("#")]


def run_single(path: str, *, force: bool, glossary: list[str],
               api_base: str, model: str, repair: int = 0,
               ollama: bool = False, fmt: str | None = None) -> int:
    """单文件模式:失败返回具体退出码(65/66/74/75)。"""
    result = translate_file(path, force=force, glossary=glossary,
                            api_base=api_base, model=model, repair=repair,
                            ollama=ollama, fmt=fmt)
    if result.status == "ok":
        print(result.detail, flush=True)
        return EX_OK
    if result.status == "skipped":
        print(f"md2zh: 跳过 {path}: {result.detail}", file=sys.stderr)
        return EX_OK
    print(f"md2zh: 失败 {path}: {result.detail}", file=sys.stderr)
    return result.exit_code


def run_batch(paths: list[str], *, force: bool, glossary: list[str],
              api_base: str, model: str, repair: int = 0,
              ignore_matcher: ignore.IgnoreMatcher | None = None,
              max_threads: int = 10, ollama: bool = False,
              fmt: str | None = None) -> int:
    """批量模式:线程池并行翻译,主线程乱序输出并汇总;存在失败返回 EX_PARTIAL。

    前置判断顺序(主线程):非 --force 且译文已存在 → 跳过;命中忽略列表 → 忽略;
    其余提交线程池。忽略优先于扩展名/存在性检查且不受 --force 影响;
    译文已存在优先于忽略,仅非 --force 生效。fmt 显式时全局覆盖,缺省逐文件推断。
    列表重复条目保序去重:同一文件单次运行至多一个任务,汇总按文件计一次。
    """
    # 去重消除并行双译竞态:重复行若同时入池,worker 的存在性双查均早于任一方写盘
    paths = list(dict.fromkeys(paths))
    ok = skipped = ignored = failed = 0
    todo: list[str] = []
    for p in paths:
        if not force and os.path.exists(_zh_path(p)):
            _warn(f"md2zh: 跳过 {p}: 译文已存在(使用 --force 覆盖)")
            skipped += 1
        elif ignore_matcher is not None and ignore_matcher.is_ignored(p):
            _warn(f"md2zh: 忽略 {p}: 命中忽略列表")
            ignored += 1
        else:
            todo.append(p)
    executor = ThreadPoolExecutor(max_workers=max_threads)
    # 取消令牌:中断时在飞 worker 经流循环/chunk 边界检查秒级收尾
    cancel = threading.Event()
    try:
        futures = {executor.submit(translate_file, p, force=force, glossary=glossary,
                                   api_base=api_base, model=model, repair=repair,
                                   ollama=ollama, fmt=fmt, cancel=cancel): p
                   for p in todo}
        # O(1) 完成通知:done-callback 入队,主线程定时取件。不用 wait() 轮询——
        # 它每轮全量扫描所有 pending future(实测 100 万 futures ≈0.61s/轮,
        # 扫描期间持有全部 future 条件锁、阻塞 worker 的 set_result),海量待决下
        # 主线程 O(N²) 持续付费;定时 Queue.get 与定时 wait 同属可中断的定时等待,
        # Windows Ctrl+C 可达性一致,「完成即输出」乱序语义不变
        done_q: queue.Queue = queue.Queue()
        for fut in futures:
            fut.add_done_callback(done_q.put)
        remaining = len(futures)
        while remaining:
            try:
                fut = done_q.get(timeout=WAIT_POLL_INTERVAL)
            except queue.Empty:
                continue  # 定时取空 = 一次信号检查点,继续等待
            remaining -= 1
            p = futures[fut]
            try:
                result = fut.result()
            except Exception as e:
                # 未知回归兜底:单文件异常不拖垮批量,计入失败继续;
                # KeyboardInterrupt 是 BaseException,不在此列,走外层处理
                _warn(f"md2zh: 失败 {p}: {e}")
                failed += 1
                continue
            if result.status == "ok":
                print(result.detail, flush=True)
                ok += 1
            elif result.status == "skipped":
                _warn(f"md2zh: 跳过 {p}: {result.detail}")
                skipped += 1
            else:
                _warn(f"md2zh: 失败 {p}: {result.detail}")
                failed += 1
    except BaseException:
        # 任意基类异常(KeyboardInterrupt / 下游管道关闭等):先置位取消令牌让
        # 在飞 worker 秒级收尾,再取消未启动任务、不等待;解释器退出时的
        # non-daemon join 不再拖尾。主线程立即返回,cli.main 按类型映射 130/141
        cancel.set()
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    executor.shutdown()
    _warn(f"md2zh: 汇总: 成功 {ok},跳过 {skipped},忽略 {ignored},失败 {failed}")
    return EX_PARTIAL if failed else EX_OK


def run_stdin(*, glossary: list[str], api_base: str, model: str, repair: int = 0,
              ollama: bool = False, fmt: str = "md") -> int:
    """stdin 模式:读入文本,译文写 stdout(管道过滤器);fmt 缺省 md。"""
    try:
        # utf-8-sig 与文件读取一致:BOM 容忍;stdin 无路径,直接取 buffer 解码
        text = sys.stdin.buffer.read().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as e:
        print(f"md2zh: 错误: 读取 stdin 失败: {e}", file=sys.stderr)
        return EX_DATAERR if isinstance(e, UnicodeDecodeError) else EX_IOERR
    if not text.strip():
        return EX_OK  # 空输入不调用 API
    text = _normalize_newlines(text)
    try:
        translated = _translate_document(text, glossary, api_base, model,
                                         fmt=formats.get_format(fmt), source="<stdin>",
                                         repair=repair, ollama=ollama)
    except api.TranslateError as e:
        print(f"md2zh: 错误: 翻译 API 错误: {e}", file=sys.stderr)
        return EX_TEMPFAIL
    translated = translated.replace("\r\n", "\n")  # 防 API 中途混入 CRLF,与文件模式输出前折叠一致
    # buffer 字节写出:绕开平台行尾翻译;结尾无换行时补一个 \n(输出为 LF)
    data = translated.encode("utf-8")
    if not data.endswith(b"\n"):
        data += b"\n"
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
    return EX_OK
