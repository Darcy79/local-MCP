"""Read Codex sidebar metadata; conversation contents stay in their rollout files."""

from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from stat import S_ISREG
from time import monotonic

from .locator import LocationError, SourceLocator
from .source import SourceIdentityChanged, _open_stream
from .titles import ChatCandidate, TitleLookupError, norm_title


_MAX_ENTRIES = 4096
_MAX_ROWS = 50_000
_MAX_METADATA_BYTES = 16 * 1024 * 1024
_MAX_INDEX_LINE = 64 * 1024
_MAX_INDEX_PROBES = 20


def _signature(path):
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if not S_ISREG(st.st_mode) or path.is_junction():
        raise TitleLookupError("Codex 标题索引需要使用本地常规文件")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _database(home):
    # Known filenames are siblings of sessions/. During schema migrations choose
    # the newest version, rather than combining stale catalogs distinct by version.
    latest = None
    try:
        entries = os.scandir(home)
    except FileNotFoundError:
        return None
    with entries:
        for count, entry in enumerate(entries, 1):
            if count > _MAX_ENTRIES:
                raise TitleLookupError("Codex 元数据目录达到查找上限")
            m = re.fullmatch(r"state_([0-9]{1,8})\.sqlite", entry.name)
            if m and (latest is None or int(m[1]) > latest[0]):
                latest = int(m[1]), home / entry.name
    return latest[1] if latest else None


def _index_titles(path, wanted):
    # Keep an ID marker even for nonmatches: a later rename suppresses the old
    # title in both the JSONL history and legacy databases with only threads.title.
    titles = {}
    with path.open("rb") as stream:
        total = 0
        while line := stream.readline(_MAX_INDEX_LINE + 1):
            total += len(line)
            if total > _MAX_METADATA_BYTES or len(line) > _MAX_INDEX_LINE:
                raise TitleLookupError("Codex 标题日志达到读取上限")
            row = json.loads(line)
            if not isinstance(row, dict):
                raise TitleLookupError("不支持的 Codex 标题日志")
            native, name = row.get("id"), row.get("thread_name")
            if not isinstance(native, str) or not 0 < len(native) <= 256 or not isinstance(name, str):
                raise TitleLookupError("Codex 标题日志行缺少会话 ID 或标题")
            titles[native] = (name, row.get("updated_at")) if norm_title(name) == wanted else None
            if len(titles) > _MAX_ROWS:
                raise TitleLookupError("Codex 标题日志的会话数达到读取上限")
    return titles


def _rollout_path(raw, roots):
    # Codex can store Windows drive paths with the extended-length prefix.
    if not isinstance(raw, str) or not raw:
        return None
    if os.name == "nt" and re.match(r"^\\\\\?\\[a-zA-Z]:\\", raw):
        raw = raw[4:]
    path = Path(raw)
    if not path.is_absolute() or path.drive.startswith("\\\\"):
        return None
    path = path.resolve()
    if (path.name.lower().endswith((".jsonl", ".jsonl.zst", ".jsonl.zstd"))
            and any(path.is_relative_to(root) for root in roots)):
        return path
    return None


def _stamp(value):
    if isinstance(value, str):
        return value[:64]
    if isinstance(value, int):
        try:
            return datetime.fromtimestamp(value, timezone.utc).isoformat()
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _internal(source, thread_source):
    if thread_source in ("guardian_review", "subagent") or source == "subagent":
        return True
    if isinstance(source, str) and source.lstrip().startswith("{"):
        source = json.loads(source)
    return isinstance(source, dict) and "subagent" in source


def _visible_header(path, native):
    try:
        with _open_stream(path) as stream:
            line = stream.readline(1024 * 1024 + 1)
    except EOFError as exc:
        raise TitleLookupError("Codex 会话首行无法完整核实") from exc
    if len(line) > 1024 * 1024 or not line.endswith(b"\n"):
        raise TitleLookupError("Codex 会话首行无法完整核实")
    row = json.loads(line)
    meta = row.get("payload") if isinstance(row, dict) and row.get("type") == "session_meta" else None
    if not isinstance(meta, dict) or (meta.get("id") or meta.get("session_id")) != native:
        raise SourceIdentityChanged("索引与 Codex 原会话身份不匹配")
    return not _internal(meta.get("source"), meta.get("thread_source"))


def _database_matches(db, wal_signature, wanted, roots, index):
    # Opening a WAL database read-only may create sidecars when they do not
    # exist. For a closed database use immutable; a live WAL needs its SHM.
    uri = db.as_uri() + ("?mode=ro" if wal_signature else "?mode=ro&immutable=1")
    if wal_signature and not _signature(db.with_name(db.name + "-shm")):
        raise TitleLookupError("Codex 活动数据库缺少共享内存索引，稍后重试")
    matches = []
    with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MAX_METADATA_BYTES)
        deadline = monotonic() + 3
        conn.set_progress_handler(lambda: monotonic() > deadline, 1000)
        columns = {r[1] for r in conn.execute("PRAGMA table_info(threads)")}
        if not {"id", "title", "rollout_path"} <= columns:
            raise TitleLookupError("不支持的 Codex 线程目录结构")
        # All selected identifiers are fixed; older schemas omit some fields.
        fields = ("id", "name", "title", "rollout_path", "updated_at", "source", "thread_source")
        select = ", ".join(col if col in columns else "NULL" for col in fields)
        sql = f"SELECT {select} FROM threads LIMIT ?"
        missing = object()
        chars = 0
        for count, row in enumerate(conn.execute(sql, (_MAX_ROWS + 1,)), 1):
            chars += sum(len(x) for x in row if isinstance(x, str))
            if count > _MAX_ROWS or chars > _MAX_METADATA_BYTES:
                raise TitleLookupError("Codex 线程目录达到读取上限")
            native, name, title, raw_path, updated, source, thread_source = row
            log = index.pop(native, missing)
            if isinstance(name, str) and name.strip():
                title = name
            elif log is not missing:
                if log is None:
                    continue
                title, updated = log
            if not isinstance(title, str) or norm_title(title) != wanted:
                continue
            if _internal(source, thread_source):
                continue
            if not isinstance(native, str) or not 0 < len(native) <= 256:
                raise TitleLookupError("Codex 标题对应的会话 ID 无效")
            path = _rollout_path(raw_path, roots)
            if path is not None:
                if not source and not thread_source:
                    # Older catalogs may omit visibility. A currently readable
                    # header can still distinguish user and internal sessions.
                    try:
                        if not _visible_header(path, native):
                            continue
                    except (FileNotFoundError, SourceIdentityChanged):
                        # Verification by the native ID follows if this chat is opened.
                        pass
                matches.append(ChatCandidate("codex", title, native, path, _stamp(updated), roots))
    return matches


class CodexTitles:
    def __init__(self, roots):
        self._homes = {}
        for root in roots:
            root = Path(root).resolve()
            if root.name.lower() in {"sessions", "archived_sessions"}:
                home = root.parent
                selected = (root,)
            elif root.name.lower() == ".codex":
                home = root
                selected = (root / "sessions", root / "archived_sessions")
            else:
                continue
            if home.name.lower() not in {".dsh", "dsh"}:
                self._homes.setdefault(home, []).extend(selected)
        self._homes = {home: tuple(dict.fromkeys(group)) for home, group in self._homes.items()}
        self._locators = {}
        self._last = {}

    def locate(self, chat):
        roots = chat.roots
        if not roots or roots not in self._homes.values():
            raise TitleLookupError("无法核实 Codex 目录归属")
        if roots not in self._locators:
            def allowed(path):
                resolved = _rollout_path(str(path), roots)
                if resolved is None:
                    raise TitleLookupError("Codex 来源超出配置目录")
                return resolved
            self._locators[roots] = SourceLocator(roots, allowed)
        path = self._locators[roots].locate(chat.session_id)
        if not _visible_header(path, chat.session_id):
            raise LocationError("not_found", "内部代理没有可打开的侧边栏会话")
        return path

    def _lookup_home(self, home, roots, wanted):
        index = home / "session_index.jsonl"
        db = _database(home)
        index_sig = _signature(index)
        wal = db.with_name(db.name + "-wal") if db else None
        wal_sig = _signature(wal) if wal else None
        key = (wanted, index_sig, db, _signature(db) if db else None, wal_sig)
        cached = self._last.get(home)
        # WAL writes can reuse an existing file without changing visible metadata.
        # Also on Windows the last-write time may lag until an open handle closes.
        if not wal_sig and cached and cached[0] == key:
            return cached[1]
        if wal_sig:
            self._last.pop(home, None)
        indexed = _index_titles(index, wanted) if index_sig else {}
        found = _database_matches(db, wal_sig, wanted, roots, indexed) if db else []
        found.extend(ChatCandidate("codex", item[0], native, None, _stamp(item[1]), roots)
                     for native, item in indexed.items() if item)
        if index_sig != _signature(index) or (not wal_sig and wal and _signature(wal)):
            raise TitleLookupError("Codex 标题数据库正在更新，重试即可")
        if not wal_sig:
            self._last[home] = key, tuple(found)
        return found

    def lookup(self, title):
        try:
            wanted = norm_title(title)
            result = []
            probes = 0
            for home, roots in self._homes.items():
                for candidate in self._lookup_home(home, roots, wanted):
                    if candidate.path is None:
                        probes += 1
                        if probes > _MAX_INDEX_PROBES:
                            raise TitleLookupError("Codex 日志同名候选达到来源核实上限")
                        try:
                            candidate = replace(candidate, path=self.locate(candidate))
                        except LocationError as exc:
                            if exc.reason == "not_found":
                                continue
                            raise TitleLookupError("无法核实 Codex 日志中的同名候选") from exc
                    result.append(candidate)
            return result
        except TitleLookupError:
            raise
        except (OSError, sqlite3.Error, ValueError, RecursionError) as exc:
            raise TitleLookupError("无法完整读取 Codex 标题目录，请核对索引或稍后重试") from exc
