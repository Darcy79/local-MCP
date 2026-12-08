"""Private snapshots of the messages loaded in an explicitly selected Gemini chat."""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from stat import S_ISREG
from tempfile import NamedTemporaryFile

from .titles import ChatCandidate, TitleLookupError, norm_title


_ID = re.compile(r"[a-f0-9]{1,64}")
_SUFFIX = ".gemini.json"
_MAX_ENTRIES = 4096
_MAX_FILE = 8 * 1024 * 1024
_MAX_SCAN = 64 * 1024 * 1024
_MAX_HEADER = 16 * 1024
_MAX_MESSAGES = 5000


def _metadata(data, expected_id=None):
    if not isinstance(data, dict) or data.get("format") != "gemini-chat-v1":
        raise ValueError("不是 Bridge 的 Gemini 对话快照")
    native = data.get("session_id")
    title = data.get("title")
    if (not isinstance(native, str) or not _ID.fullmatch(native)
            or (expected_id is not None and native != expected_id)):
        raise ValueError("Gemini 快照的会话编号无效或已变化")
    if not isinstance(title, str) or not title.strip() or len(title) > 2000:
        raise ValueError("Gemini 快照的标题无效")
    if data.get("scope") != "loaded_messages":
        raise ValueError("无法识别 Gemini 快照的采集范围")
    return {"format": "gemini-chat-v1", "session_id": native,
            "title": title, "scope": "loaded_messages"}


def _payload(data, expected_id=None):
    result = _metadata(data, expected_id)
    messages = data.get("messages")
    if not isinstance(messages, list) or not 1 <= len(messages) <= _MAX_MESSAGES:
        raise ValueError("Gemini 快照缺少消息或超过条数上限")
    chars = 0
    result["messages"] = []
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") not in ("user", "assistant"):
            raise ValueError("Gemini 消息角色无效")
        text = msg.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Gemini 消息正文无效")
        chars += len(text)
        if chars > _MAX_FILE:
            raise ValueError("Gemini 快照正文超过容量上限")
        result["messages"].append({"role": msg["role"], "text": text})
    return result


def _signature(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _load(path, *, metadata=False, budget=_MAX_FILE):
    st = path.lstat()
    if not S_ISREG(st.st_mode) or path.resolve() != path or path.is_junction():
        raise ValueError("Gemini 快照必须是指定目录中的常规文件")
    if st.st_size > _MAX_FILE:
        raise ValueError("Gemini 快照超过容量上限")
    native = path.name.removesuffix(_SUFFIX)
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(st, opened) or st.st_size != opened.st_size:
            raise ValueError("Gemini 快照正在变化，请重试")
        header = b""
        if metadata:
            # The writer puts the four metadata fields on the first line so a
            # cold title lookup does not deserialize every chat in the folder.
            header = stream.readline(min(budget + 1, _MAX_HEADER))
            if len(header) > budget:
                raise ValueError("Gemini 快照目录超过读取预算")
            if len(header) > st.st_size:
                raise ValueError("Gemini 快照正在变化，请重试")
            if (header.startswith(b'{"format": "gemini-chat-v1", "session_id": ')
                    and header.endswith(b'"scope": "loaded_messages",\n')):
                return _metadata(json.loads(header[:-2] + b"}"), native), len(header)
        if st.st_size > budget:
            raise ValueError("Gemini 快照目录超过读取预算")
        raw = header + stream.read(st.st_size - len(header) + 1)
        if len(raw) != st.st_size or _signature(opened) != _signature(os.fstat(stream.fileno())):
            raise ValueError("Gemini 快照正在变化，请重试")
    try:
        data = json.loads(raw)
    except RecursionError as exc:
        raise ValueError("Gemini 快照 JSON 嵌套过深") from exc
    return (_metadata(data, native) if metadata else _payload(data, native)), len(raw)


@contextmanager
def _write_lock(root):
    # os.replace is atomic but the read/compare/replace sequence also needs
    # serialization across the independent stdio processes of multiple clients.
    path = root / ".bridge-gemini.lock"
    if path.resolve() != path:
        raise ValueError("Gemini 快照锁的位置无效")
    with path.open("a+b") as stream:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield  # Closing the file releases the OS lock, including after a crash.


def _covers(longer, shorter):
    size = len(shorter)
    if len(longer) < size:
        return False
    if longer[:size] == shorter or longer[-size:] == shorter:
        return True
    # The last visible model response can still be streaming when captured.
    return (longer[:size - 1] == shorter[:-1]
            and longer[size - 1]["role"] == shorter[-1]["role"] == "assistant"
            and longer[size - 1]["text"].startswith(shorter[-1]["text"]))


class GeminiExports:
    def __init__(self, roots):
        # The writable subdirectory must stay beneath the shared data root,
        # including when a junction is already present before the first read.
        primary, *extra = map(Path, roots)
        self.roots = tuple(dict.fromkeys((primary.parent.resolve() / primary.name,
                                          *(root.resolve() for root in extra))))
        self._cache = {}

    def lookup(self, title):
        target = norm_title(title)
        matches = []
        seen = set()
        repeated = set()
        cache = {}
        count = 0
        budget = _MAX_SCAN
        try:
            for root in self.roots:
                if root.resolve() != root:
                    raise ValueError("Gemini 快照目录位置已变化")
                try:
                    listing = os.scandir(root)
                except FileNotFoundError:
                    continue
                with listing:
                    for entry in listing:
                        count += 1
                        if count > _MAX_ENTRIES:
                            raise ValueError("Gemini 快照目录超过条目上限")
                        native = entry.name.removesuffix(_SUFFIX)
                        if native == entry.name or not _ID.fullmatch(native):
                            continue
                        if not entry.is_file(follow_symlinks=False) or entry.is_junction():
                            continue
                        path = Path(entry.path)
                        # On Windows DirEntry.stat() can omit the file index.
                        st = path.lstat()
                        sig = _signature(st)
                        prior = self._cache.get(path)
                        if prior and st.st_ino and prior[0] == sig:
                            name = prior[1]
                        else:
                            info, used = _load(path, metadata=True, budget=budget)
                            budget -= used
                            name = info["title"]
                        cache[path] = (sig, name)
                        if native in seen:
                            repeated.add(native)
                        seen.add(native)
                        if norm_title(name) == target:
                            updated = datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat()
                            matches.append(ChatCandidate("gemini", name, native, path, updated))
            if any(chat.session_id in repeated for chat in matches):
                raise ValueError("多个 Gemini 快照目录中存在同一会话编号，请核对重复来源")
        except OSError as exc:
            raise TitleLookupError("无法打开 Gemini 快照目录或文件") from exc
        except (ValueError, RecursionError) as exc:
            raise TitleLookupError(f"无法完整读取 Gemini 快照目录：{exc}") from exc
        self._cache = cache
        return matches

    def read(self, chat):
        path = chat.path
        if (chat.harness != "gemini" or not isinstance(path, Path)
                or path.parent not in self.roots or not isinstance(chat.session_id, str)
                or not _ID.fullmatch(chat.session_id)
                or path.name != chat.session_id + _SUFFIX):
            raise ValueError("Gemini 快照来源超出指定目录或会话编号不匹配")
        data, _ = _load(path)
        if norm_title(data["title"]) != norm_title(chat.title):
            raise ValueError("Gemini 对话已更名，请重新按标题查找")
        return data

    def capture(self, root, payload):
        root = Path(root).resolve()
        if not self.roots or root != self.roots[0]:
            raise ValueError("只允许写入主 Gemini 快照目录")
        data = _payload(payload)
        path = root / (data["session_id"] + _SUFFIX)
        for other in self.roots[1:]:
            try:
                (other / path.name).lstat()
            except FileNotFoundError:
                continue
            raise ValueError("其他 Gemini 快照目录已含此会话编号，保留原副本")
        root.mkdir(parents=True, exist_ok=True)
        with _write_lock(root):
            try:
                old, _ = _load(path)
            except FileNotFoundError:
                old = None
            if old is not None:
                if not _covers(data["messages"], old["messages"]):
                    if not _covers(old["messages"], data["messages"]):
                        raise ValueError("本次加载的消息与已有 Gemini 快照分歧，保留原快照")
                    data["messages"] = old["messages"]
                if data == old:
                    return path
            header = {k: v for k, v in data.items() if k != "messages"}
            raw = (json.dumps(header, ensure_ascii=False)[:-1] + ',\n"messages":'
                   + json.dumps(data["messages"], ensure_ascii=False) + "}\n").encode()
            if len(raw) > _MAX_FILE:
                raise ValueError("Gemini 快照超过容量上限")
            tmp = None
            try:
                with NamedTemporaryFile(dir=root, prefix=".gemini-", delete=False) as stream:
                    tmp = Path(stream.name)
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                if old is None:
                    # Both operations refuse to overwrite a racing creator.
                    if os.name == "nt":
                        os.rename(tmp, path)
                    else:
                        os.link(tmp, path)
                else:
                    os.replace(tmp, path)
            finally:
                if tmp is not None:
                    tmp.unlink(missing_ok=True)
        return path
