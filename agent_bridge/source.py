"""Read explicitly bound Codex and DSH session files without modifying them.

Line numbers refer to the decompressed JSONL stream. Only complete lines are
consumed. The cursor is independent of the query and the number of matches.
"""

from __future__ import annotations

import json
import os
import re
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from threading import Lock


_MAX_LINE = 8 * 1024 * 1024
_PAGE_BYTES = 16 * 1024 * 1024
_PAGE_LINES = 1000
_MAX_CURSOR_OFFSETS = 256
_offsets = OrderedDict()
_offset_lock = Lock()


def _version(stream):
    """Identify the open file, even if its original pathname has been reused."""
    try:
        st = os.fstat(stream.fileno())
    except (AttributeError, OSError):
        return None
    if not st.st_ino:
        return None
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _remember_offset(key, position):
    # No open files, decoder windows, or conversation text survive a call.
    with _offset_lock:
        _offsets[key] = position
        _offsets.move_to_end(key)
        if len(_offsets) > _MAX_CURSOR_OFFSETS:
            _offsets.popitem(last=False)


def _resume(stream, position, offset, compressed):
    if not compressed:
        stream.seek(offset)
        return
    # A single Zstd frame still needs its prefix decoded. Discard in blocks
    # instead of splitting the decoded prefix into Python objects for every row.
    remaining = offset - position
    while remaining > 0:
        block = stream.read(min(remaining, 256 * 1024))
        if not block:
            raise ValueError("会话比记录的游标短，请检查文件是否被截断或替换")
        remaining -= len(block)


@contextmanager
def _open_stream(path):
    suffix = path.name.lower()
    if suffix.endswith(".jsonl"):
        with path.open("rb") as stream:
            yield stream
        return
    if not suffix.endswith((".jsonl.zstd", ".jsonl.zst")):
        raise ValueError("会话文件扩展名应为 .jsonl、.jsonl.zstd 或 .jsonl.zst")
    try:
        from compression import zstd
    except ImportError:
        try:
            import zstandard as zstd
        except ImportError as exc:
            raise ValueError("读取 zstd 会话需要 Python 3.14+ 或 zstandard 包") from exc
    try:
        with zstd.open(path, "rb") as stream:
            yield stream
    except zstd.ZstdError as exc:
        raise ValueError("无法解压会话文件，请核对来源及压缩格式") from exc


def _read_line(stream):
    """Read or discard one physical row without allocating its full size."""
    fragment = stream.readline(_MAX_LINE + 1)
    length = len(fragment)
    if length <= _MAX_LINE:
        return fragment, length, fragment.endswith(b"\n")
    while not fragment.endswith(b"\n"):
        fragment = stream.readline(64 * 1024)
        if not fragment:
            return None, length, False
        length += len(fragment)
    return None, length, True


def _header(line):
    try:
        row = json.loads(line)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("无法识别会话首行") from exc
    if isinstance(row, dict):
        if row.get("type") == "session":
            if row.get("version") != 4:
                raise ValueError("当前仅读取 DSH v4 会话")
            return "dsh-v4", row.get("id")
        if row.get("type") == "session_meta" and isinstance(row.get("payload"), dict):
            meta = row["payload"]
            return "codex", meta.get("id") or meta.get("session_id")
    raise ValueError("未识别的会话格式，需要 Codex session_meta 或 DSH v4 session 首行")


class SourceHeaderTooLarge(ValueError):
    """A source header exceeds the caller's decompressed byte budget."""


class SourceFormatError(ValueError):
    """A complete header was read, but it does not describe a supported session."""

    def __init__(self, message, header_bytes):
        super().__init__(message)
        self.header_bytes = header_bytes


class SourceIdentityChanged(ValueError):
    """The session ID in the header differs from the saved binding."""


def _read_header(stream, max_bytes):
    try:
        line = stream.readline(max_bytes + 1)
    except EOFError as exc:
        raise ValueError("会话首行尚未完整写入") from exc
    if len(line) > max_bytes:
        raise SourceHeaderTooLarge("会话首行超出读取上限")
    if not line.endswith(b"\n"):
        raise ValueError("会话首行尚未完整写入")
    try:
        source_format, session = _header(line)
    except ValueError as exc:
        raise SourceFormatError(str(exc), len(line)) from exc
    return source_format, session, len(line)


def source_identity(path, *, max_bytes=_MAX_LINE):
    """Read only the native session ID and decompressed size of its header."""
    if type(max_bytes) is not int or not 1 <= max_bytes <= _MAX_LINE:
        raise ValueError("会话首行读取上限无效")
    with _open_stream(Path(path)) as stream:
        _, session, size = _read_header(stream, max_bytes)
    if not isinstance(session, str) or not session.strip():
        raise SourceFormatError("来源文件的会话标识缺失", size)
    return session, size


def _text(blocks):
    if isinstance(blocks, str):
        return blocks
    if not isinstance(blocks, list):
        return ""
    return "\n".join(
        block["text"] for block in blocks
        if isinstance(block, dict) and block.get("type") in ("text", "input_text", "output_text")
        and isinstance(block.get("text"), str)
    )


def _command(name, arguments):
    """Only surface the command field of a structured shell invocation."""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (ValueError, RecursionError):
            arguments = {}
    if isinstance(arguments, dict):
        for key in ("cmd", "command"):
            command = arguments.get(key)
            if isinstance(command, str):
                return command
    return name if isinstance(name, str) else ""


def _record(role, text, call_id=None, name=None):
    if not text:
        return None
    record = {"role": role, "text": text}
    if isinstance(call_id, str):
        record["call_id"] = call_id[:200]
    if isinstance(name, str):
        record["tool_name"] = name[:200]
    return record


def _dsh_record(row):
    data = row.get("data")
    if not isinstance(data, dict):
        return None
    event = row.get("type")
    if event == "user/message":
        source = data.get("source")
        if isinstance(source, dict) and source.get("kind") not in (None, "user"):
            return None
        return _record("user", _text(data.get("content")))
    if event == "tool/call":
        name = data.get("name")
        return _record("tool", _command(name, data.get("arguments")), data.get("callId"), name)
    msg = data.get("message")
    if not isinstance(msg, dict):
        return None
    if event == "assistant/message":
        return _record("assistant", _text(msg.get("content")))
    if event == "tool/result":
        text = _text(msg.get("content"))
        if msg.get("isError") is True:
            text = "[工具报告错误] " + text
        return _record("tool", text, msg.get("toolCallId"))
    return None


def _codex_record(row):
    # Other event streams can replay the same text or contain internal metadata.
    if row.get("type") != "response_item":
        return None
    item = row.get("payload")
    if not isinstance(item, dict):
        return None
    kind = item.get("type")
    role = item.get("role")
    if kind == "message" and role in ("user", "assistant"):
        if item.get("channel") == "analysis" or item.get("phase") == "analysis":
            return None
        blocks = item.get("content")
        metadata = item.get("internal_chat_message_metadata_passthrough")
        kinds = metadata.get("content_item_kinds") if isinstance(metadata, dict) else None
        if role == "user" and isinstance(kinds, list) and isinstance(blocks, list) and len(kinds) == len(blocks):
            blocks = [block for source, block in zip(kinds, blocks) if source == "user.text"]
        return _record(role, _text(blocks))
    if kind in ("function_call_output", "custom_tool_call_output"):
        return _record("tool", _text(item.get("output")), item.get("call_id"), item.get("name"))
    if kind in ("function_call", "custom_tool_call"):
        name = item.get("name")
        return _record("tool", _command(name, item.get("arguments")), item.get("call_id"), name)
    return None


def read_source(path, *, after=0, query=None, limit=20, max_chars=1200, expected_session=None,
                expected_format=None):
    """Read one bounded page, optionally filtering for a literal substring."""
    if type(after) is not int or after < 0:
        raise ValueError("after 需要为非负行号")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit 需要在 1 到 100 之间")
    if type(max_chars) is not int or not 1 <= max_chars <= 4000:
        raise ValueError("max_chars 需要在 1 到 4000 之间")
    if query is not None and (not isinstance(query, str) or len(query) > 2000):
        raise ValueError("query 需要为不超过 2000 字符的文字")
    pattern = re.compile(re.escape(query), re.IGNORECASE) if query else None
    result = {"records": [], "through": after, "has_more": False, "incomplete_tail": False,
              "invalid_lines": 0, "oversized_lines": 0}
    path = Path(path)
    with _open_stream(path) as stream:
        source_format, session, position = _read_header(stream, _MAX_LINE)
        if expected_format is not None and source_format != expected_format:
            raise SourceIdentityChanged("此文件的会话格式与所选客户端不符")
        if expected_session is not None and session != expected_session:
            raise SourceIdentityChanged("此路径的会话标识已变化，请检查来源文件")
        # load() and a first-record probe often request a single row from the
        # start. Reopening/validating an offset costs more than rereading it.
        simple_probe = after <= 1 and not query and limit == 1
        version = None if simple_probe else _version(stream)
        result.update(format=source_format, source_session=session, through=max(after, 1))
        normalize = _dsh_record if source_format == "dsh-v4" else _codex_record
        line_no = 1
        scanned = bytes_read = 0
        try:
            if version and after > 1:
                with _offset_lock:
                    offset = _offsets.get((version, after))
                if offset is not None:
                    _resume(stream, position, offset, not path.name.lower().endswith(".jsonl"))
                    position = offset
                    line_no = after
            while True:
                if scanned >= _PAGE_LINES or bytes_read >= _PAGE_BYTES or len(result["records"]) >= limit:
                    result["has_more"] = bool(stream.read(1))
                    break
                raw, size, complete = _read_line(stream)
                if not complete:
                    result["incomplete_tail"] = bool(size)
                    break
                line_no += 1
                position += size
                if line_no <= after:
                    continue
                scanned += 1
                bytes_read += size
                result["through"] = line_no
                if raw is None:
                    result["oversized_lines"] += 1
                    continue
                try:
                    row = json.loads(raw)
                except (ValueError, RecursionError):
                    result["invalid_lines"] += 1
                    continue
                if not isinstance(row, dict):
                    result["invalid_lines"] += 1
                    continue
                record = normalize(row)
                if record is None:
                    continue
                text = record["text"]
                start = 0
                if pattern:
                    match = pattern.search(text)
                    if not match:
                        continue
                    context = max(0, max_chars - len(match.group())) // 2
                    start = max(0, min(len(text) - max_chars, match.start() - context))
                record.update(line=line_no, text=text[start:start + max_chars], truncated=len(text) > max_chars)
                result["records"].append(record)
        except EOFError:
            result["incomplete_tail"] = True
        if line_no < after:
            raise ValueError("会话比记录的游标短，请检查文件是否被截断或替换")
        if version and line_no > 1 and version == _version(stream):
            _remember_offset((version, line_no), position)
    return result
