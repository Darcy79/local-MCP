"""On a missing bound path, locate one matching native header inside the configured roots."""

import os
from collections import OrderedDict
from pathlib import Path
from threading import Lock
from time import monotonic

from bridge_source import SourceFormatError, SourceHeaderTooLarge, source_identity


_MAX_ENTRIES = 12_000
_MAX_FILES = 2_048
_MAX_HEADER = 1024 * 1024
_MAX_HEADER_BYTES = 64 * 1024 * 1024
_FAILURE_TTL = 3


class LocationError(ValueError):
    def __init__(self, reason, detail):
        super().__init__(detail)
        self.reason = reason


class SourceLocator:
    def __init__(self, roots, allowed_path):
        self.roots = roots
        self.allowed_path = allowed_path
        self.failures = OrderedDict()
        # One metadata entry per file from a completed scan. Never cache transcript text.
        self.headers = {}
        self.lock = Lock()

    def locate(self, native_id):
        """Successful results live in SQLite; brief negative caching bounds repeated polls."""
        with self.lock:
            recent = self.failures.get(native_id)
            if recent and monotonic() < recent[0]:
                raise LocationError(*recent[1:])
            try:
                return self._scan(native_id)
            except LocationError as exc:
                self.failures[native_id] = (monotonic() + _FAILURE_TTL, exc.reason, str(exc))
                self.failures.move_to_end(native_id)
                if len(self.failures) > 64:
                    self.failures.popitem(last=False)
                raise

    def _scan(self, native_id):
        pending = list(self.roots)
        visited = set()
        match = None
        headers = {}
        files = entries = total_bytes = 0
        try:
            while pending:
                directory = pending.pop()
                if directory in visited:
                    continue
                visited.add(directory)
                try:
                    listing = os.scandir(directory)
                except FileNotFoundError:
                    if directory in self.roots:
                        continue
                    raise
                with listing:
                    for item in listing:
                        entries += 1
                        if entries > _MAX_ENTRIES:
                            raise LocationError("search_limit", "目录项达到查找上限，无法确认唯一来源")
                        if item.is_symlink() or item.is_junction():
                            continue
                        if item.is_dir(follow_symlinks=False):
                            pending.append(Path(item.path))
                            continue
                        if not item.name.lower().endswith((".jsonl", ".jsonl.zst", ".jsonl.zstd")):
                            continue
                        if not item.is_file(follow_symlinks=False):
                            continue
                        files += 1
                        if files > _MAX_FILES:
                            raise LocationError("search_limit", "来源文件数达到查找上限，无法确认唯一来源")
                        path = Path(item.path)
                        # DirEntry.stat may omit inode/device on Windows.
                        st = path.stat(follow_symlinks=False)
                        signature = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                        cached = self.headers.get(path)
                        if st.st_ino and cached and cached[0] == signature:
                            candidate_id = cached[1]
                        else:
                            path = self.allowed_path(path)
                            remaining = min(_MAX_HEADER, _MAX_HEADER_BYTES - total_bytes)
                            if not remaining:
                                raise LocationError("search_limit", "会话首行读取达到查找上限，无法确认唯一来源")
                            try:
                                candidate_id, size = source_identity(path, max_bytes=remaining)
                            except SourceHeaderTooLarge as exc:
                                raise LocationError("search_limit", "会话首行读取达到查找上限，无法确认唯一来源") from exc
                            except SourceFormatError as exc:
                                candidate_id = None
                                size = exc.header_bytes
                            total_bytes += size
                            if candidate_id is not None and len(candidate_id) > 256:
                                candidate_id = None
                        headers[path] = (signature, candidate_id)
                        if candidate_id == native_id:
                            if match is not None and match != path:
                                raise LocationError("ambiguous", "多个来源具有同一原生会话 ID，未更改绑定")
                            match = path
        except LocationError:
            raise
        except (OSError, ValueError, EOFError) as exc:
            raise LocationError("search_incomplete", f"无法完成来源查找：{exc}") from exc
        self.headers = headers
        if match is None:
            raise LocationError("not_found", "允许目录内未找到原生会话 ID 相同的文件")
        return match
