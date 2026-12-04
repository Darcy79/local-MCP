"""Look up the current sidebar title in DSH's append-only v4 logs."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
from threading import Lock

from .source import _open_stream, _read_header
from .titles import ChatCandidate, TitleLookupError, norm_title


_NAMES = {"session.v4.jsonl", "session.v4.jsonl.zst", "session.v4.jsonl.zstd"}
_MAX_ENTRIES = 12_000
_MAX_FILES = 2_048
_MAX_BYTES = 256 * 1024 * 1024
_MAX_LINE = 8 * 1024 * 1024

# The workspace sidebar localizes these two labels; they are not title events.
_UNTITLED = {norm_title(t) for t in ("未命名", "Untitled", "無題", "Sin título", "Sans titre",
                                     "Ohne Titel", "Без названия", "Sem título")}
_NEW_SESSION = {norm_title(t) for t in ("新会话", "New Session", "新しいセッション", "Nueva sesión",
                                        "Nouvelle séance", "Neue Sitzung", "Новая сессия", "Nova sessão")}


def _log_paths(roots):
    pending = list(roots)
    seen = set()
    paths = []
    entries = 0
    while pending:
        directory = pending.pop()
        if directory in seen:
            continue
        seen.add(directory)
        try:
            listing = os.scandir(directory)
        except FileNotFoundError:
            if directory in roots:
                continue
            raise
        with listing:
            for entry in listing:
                entries += 1
                if entries > _MAX_ENTRIES:
                    raise TitleLookupError("DSH 标题查找达到目录项上限")
                if entry.is_symlink() or entry.is_junction():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                elif entry.name.casefold() in _NAMES and entry.is_file(follow_symlinks=False):
                    path = Path(entry.path)
                    if not any(path.resolve().is_relative_to(root) for root in roots):
                        raise TitleLookupError("DSH 标题文件超出允许目录")
                    paths.append(path)
                    if len(paths) > _MAX_FILES:
                        raise TitleLookupError("DSH 标题查找达到文件数上限")
    return paths


def _fold(path, budget):
    """Fold only the two top-level events used by DSH's sidebar projections."""
    if budget <= 0:
        raise TitleLookupError("DSH 标题读取达到字节上限")
    with _open_stream(path) as stream:
        fmt, native_id, used = _read_header(stream, min(budget, 1024 * 1024))
        if (fmt != "dsh-v4" or not isinstance(native_id, str)
                or not native_id.strip() or len(native_id) > 256):
            raise TitleLookupError("DSH 标题文件的会话标识无效")
        title = None
        blank = True
        while True:
            maximum = min(_MAX_LINE, budget - used)
            raw = stream.readline(maximum + 1)
            if len(raw) > maximum:
                raise TitleLookupError("DSH 标题读取达到行长或总字节上限")
            used += len(raw)
            if not raw.endswith(b"\n"):
                break  # A writer may not yet have finished the final event.
            # DSH emits canonical JSONL. Skip conversation and tool payloads
            # without decoding them; nested text is never a sidebar title.
            if b'"session/title"' not in raw and (not blank or b'"turn/start"' not in raw):
                continue
            row = json.loads(raw)
            if isinstance(row, dict) and row.get("type") == "session/title":
                data = row.get("data")
                if (not isinstance(data, dict) or not isinstance(data.get("title"), str)
                        or len(data["title"]) > 2000):
                    raise TitleLookupError("DSH 标题事件无效")
                title = data["title"]
            elif isinstance(row, dict) and row.get("type") == "turn/start":
                blank = False
    return (native_id, title, blank), used


def _signature(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


class DshTitles:
    def __init__(self, roots):
        roots = (Path(root).resolve() for root in roots)
        self.roots = tuple(path for path in roots if path.name.casefold() != ".codex"
                           and not (path.parent.name.casefold() == ".codex"
                                   and path.name.casefold() in ("sessions", "archived_sessions")))
        self._cache = {}
        self._lock = Lock()

    def lookup(self, title):
        target = norm_title(title)
        with self._lock:
            try:
                return self._lookup(target, title)
            except TitleLookupError:
                raise
            except (OSError, EOFError, ValueError, RecursionError) as exc:
                raise TitleLookupError("无法完整读取 DSH 标题目录或会话元数据") from exc

    def _lookup(self, target, requested_title):
        paths = _log_paths(self.roots)
        self._cache = {p: self._cache[p] for p in paths if p in self._cache}
        candidates = []
        budget = _MAX_BYTES
        for path in paths:
            st = path.stat()
            signature = _signature(st)
            cached = self._cache.get(path)
            if cached and st.st_ino and signature == cached[0]:
                native_id, title, blank = cached[1]
            else:
                record, used = _fold(path, budget)
                budget -= used
                if _signature(path.stat()) != signature:
                    raise TitleLookupError("读取期间 DSH 会话发生变化，请重试")
                self._cache[path] = (signature, record)
                native_id, title, blank = record
            if blank:
                if target in _NEW_SESSION:
                    raise TitleLookupError("DSH 的「新会话」取决于当前选中窗口，无法仅凭日志识别")
                continue
            if not title and target in _UNTITLED:
                title = requested_title.strip()
            if title and norm_title(title) == target:
                updated = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat()
                candidates.append(ChatCandidate("dsh", title, native_id, path, updated))
        return candidates
