"""Read an open Gemini desktop chat, or an explicitly retained local copy."""

import json
import os
from pathlib import Path
import re
import subprocess

from .gemini_exports import GeminiExports
from .source import SourceIdentityChanged
from .titles import ChatCandidate, TitleLookupError, norm_title


_SESSION = re.compile(r"[0-9a-f]{1,64}")
_CHUNK = 1200


def _window(mode, session_id=None):
    """Use Windows' read-only accessibility interface in a short-lived process."""
    if os.name != "nt":
        return {"chats": []} if mode == "catalog" else {"error": "window_not_found"}
    system = os.environ.get("SystemRoot")
    if not system:
        raise ValueError("无法定位 Windows 桌面读取组件")
    powershell = Path(system) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = Path(__file__).with_name("gemini_window.ps1")
    env = os.environ.copy()
    env.pop("BRIDGE_GEMINI_SESSION", None)
    if session_id:
        env["BRIDGE_GEMINI_SESSION"] = session_id
    try:
        proc = subprocess.run(
            [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive",
             "-ExecutionPolicy", "RemoteSigned", "-File", str(script), "-Mode", mode],
            capture_output=True, timeout=20, env=env, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        result = json.loads(proc.stdout.decode("utf-8-sig"))
    except (OSError, subprocess.TimeoutExpired, UnicodeError, ValueError) as exc:
        raise ValueError("无法读取 Gemini 桌面；请检查交互桌面、Windows PowerShell 和读取权限") from exc
    if not isinstance(result, dict):
        raise ValueError("Gemini 桌面组件返回了无法识别的数据")
    if proc.returncode or "error" in result:
        reason = result.get("error")
        # Do not pass through native exceptions that may contain window text or paths.
        code = reason if isinstance(reason, str) and re.fullmatch("[a-z_]{1,64}", reason) else "read_failed"
        raise ValueError(f"Gemini 桌面读取未完成（{code}）；请确认目标聊天仍然打开")
    return result


def _page(messages, after, query, limit):
    # A long design review must be recoverable in full even without a keyword.
    # Each cursor position identifies a fixed-size part of one author's message.
    pattern = re.compile(re.escape(query), re.IGNORECASE) if query else None
    records = []
    cursor = 0
    for number, message in enumerate(messages, 1):
        text = message["text"]
        parts = (len(text) + _CHUNK - 1) // _CHUNK
        if cursor + parts <= after:
            cursor += parts
            continue
        start_part = max(0, after - cursor)
        cursor += start_part
        for part in range(start_part, parts):
            if len(records) == limit:
                return records, cursor, True
            cursor += 1
            start = part * _CHUNK
            end = min(len(text), start + _CHUNK)
            if pattern:
                # Include matches crossing a chunk boundary exactly once.
                match = pattern.search(text, start, min(len(text), end + len(query) - 1))
                if match is None or match.start() >= end:
                    continue
                if match.end() > end:
                    end = match.end()
                    start = max(0, end - max(_CHUNK, len(query)))
            records.append({"line": cursor, "message": number, "part": part + 1,
                            "role": message["role"], "text": text[start:end],
                            "truncated": start > 0 or end < len(text)})
    if after > cursor:
        raise ValueError("Gemini 当前消息比翻页位置短，请从第一页重新读取")
    return records, cursor, False


class GeminiTitles:
    def __init__(self, data_dir, *, roots=(), saved_only=False):
        self.directory = Path(data_dir) / "gemini-chats"
        self.exports = GeminiExports((self.directory, *roots))
        self.saved_only = saved_only

    def lookup(self, title):
        if self.saved_only:
            return self.exports.lookup(title)
        try:
            windows = _window("catalog")["chats"]
            if not isinstance(windows, list) or len(windows) > 64:
                raise ValueError("Gemini 窗口列表无效或超过读取上限")
            visible = set()
            matches = []
            for window in windows:
                native_id, name = window["session_id"], window["title"]
                if not isinstance(native_id, str) or not _SESSION.fullmatch(native_id):
                    raise ValueError("Gemini 窗口未提供有效会话 ID")
                if not isinstance(name, str) or not 1 <= len(name.strip()) <= 2000:
                    raise ValueError("Gemini 窗口未提供有效标题")
                visible.add(native_id)
                if norm_title(name) == norm_title(title):
                    matches.append(ChatCandidate("gemini", name, native_id, None))
        except (ValueError, TypeError, KeyError) as exc:
            raise TitleLookupError(f"Gemini 窗口目录不可用，可用 --gemini-saved-only 查询本地副本。{exc}") from exc
        # A currently open chat takes precedence over an older or renamed copy of itself.
        matches.extend(chat for chat in self.exports.lookup(title) if chat.session_id not in visible)
        return matches

    def read(self, chat, *, query, after, limit, keep_copy=False):
        if chat.path is None:
            result = _window("read", chat.session_id)
            if result.get("session_id") != chat.session_id or result.get("title") != chat.title:
                raise SourceIdentityChanged("Gemini 当前窗口已切换或标题已变，请重新按标题查找")
            payload = {"format": "gemini-chat-v1", "scope": "loaded_messages",
                       "title": chat.title, "session_id": chat.session_id,
                       "messages": result.get("messages")}
            origin = "desktop_window"
        else:
            payload = self.exports.read(chat)
            origin = "saved_copy"
        messages = payload["messages"]
        if not isinstance(messages, list) or not messages or not all(
            isinstance(item, dict) and item.get("role") in ("user", "assistant")
            and isinstance(item.get("text"), str) and item["text"] for item in messages
        ):
            raise ValueError("Gemini 未提供可核实说话人的聊天正文")
        records, through, more = _page(messages, after, query, limit)
        page = {"format": "gemini-chat-v1", "source_session": chat.session_id, "origin": origin,
                "scope": "loaded_messages", "message_count": len(messages), "records": records,
                "through": through, "has_more": more}
        if keep_copy:
            if origin == "desktop_window":
                try:
                    self.exports.capture(self.directory, payload)
                    page["copy_status"] = "saved"
                except (ValueError, OSError) as exc:
                    page["copy_status"] = "failed"
                    page["copy_error"] = str(exc) if isinstance(exc, ValueError) else "本地副本写入失败"
            else:
                page["copy_status"] = "already_saved"
        return page
