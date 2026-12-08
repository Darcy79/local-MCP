import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_bridge import gemini_exports
from agent_bridge.gemini_exports import GeminiExports
from agent_bridge.titles import ChatCandidate, TitleLookupError


def payload(native="deadbeef", title="评审Ａ", messages=None):
    if messages is None:
        messages = [{"role": "user", "text": "原始要求"}, {"role": "assistant", "text": "首轮"}]
    return {"format": "gemini-chat-v1", "scope": "loaded_messages",
            "session_id": native, "title": title, "messages": messages}


class GeminiExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.root = base / "private"
        self.extra = base / "imported"
        self.catalog = GeminiExports([self.root, self.extra])

    def test_private_snapshot_roundtrip_metadata_cache_and_unicode_lookup(self):
        self.assertEqual(self.catalog.lookup("评审a"), [])
        self.assertFalse(self.root.exists())
        value = payload()
        value["irrelevant_ui_state"] = "不应保存"
        value["messages"][0]["button"] = "不应保存"
        path = self.catalog.capture(self.root, value)
        chat, = self.catalog.lookup(" 评审a ")
        self.assertEqual(chat.path, path)
        self.assertEqual(self.catalog.read(chat), payload())
        with patch.object(gemini_exports, "_load", side_effect=AssertionError):
            self.assertEqual(self.catalog.lookup("评审a"), [chat])
        self.assertEqual(json.loads(path.read_bytes()), payload())

    def test_partial_capture_rename_and_live_stream_preserve_earlier_text(self):
        old = payload()
        path = self.catalog.capture(self.root, old)
        mtime = path.stat().st_mtime_ns
        self.catalog.capture(self.root, payload(messages=old["messages"][-1:]))
        self.assertEqual(mtime, path.stat().st_mtime_ns)
        richer = payload(title="新版")
        richer["messages"][-1]["text"] += "的完整输出"
        richer["messages"].append({"role": "user", "text": "继续"})
        self.catalog.capture(self.root, richer)
        self.assertEqual(self.catalog.lookup("评审a"), [])
        chat, = self.catalog.lookup("新版")
        self.assertEqual(self.catalog.read(chat), richer)
        with self.assertRaisesRegex(ValueError, "保留"):
            self.catalog.capture(self.root, payload(messages=[{"role": "user", "text": "其他内容"}]))
        self.assertEqual(self.catalog.read(chat), richer)

    def test_discovery_is_bounded_skips_unrelated_files_and_rejects_duplicate_ids(self):
        path = self.catalog.capture(self.root, payload())
        (self.root / "other.json").write_bytes(b"not json")
        (self.root / "words.gemini.json").write_bytes(b"not json")
        self.assertEqual(len(self.catalog.lookup("评审a")), 1)
        self.extra.mkdir()
        (self.extra / path.name).write_bytes(path.read_bytes())
        with self.assertRaisesRegex(TitleLookupError, "同一会话编号"):
            self.catalog.lookup("评审a")
        path.unlink()
        with self.assertRaisesRegex(ValueError, "其他 Gemini 快照目录"):
            self.catalog.capture(self.root, payload())
        self.assertFalse(path.exists())
        with patch.object(gemini_exports, "_MAX_ENTRIES", 1), self.assertRaises(TitleLookupError):
            self.catalog.lookup("不存在")

    def test_distinct_same_title_and_file_identity_checked_on_open(self):
        self.catalog.capture(self.root, payload())
        self.catalog.capture(self.root, payload("123"))
        chats = self.catalog.lookup("评审a")
        self.assertEqual({c.session_id for c in chats}, {"123", "deadbeef"})
        chat = chats[0]
        chat.path.write_text(json.dumps(payload(chat.session_id, "新标题")), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "更名"):
            self.catalog.read(chat)
        chat.path.write_text(json.dumps(payload("ab12")), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "编号"):
            self.catalog.read(chat)

    def test_cold_lookup_reads_header_before_body_and_one_line_json_is_supported(self):
        value = payload()
        value["messages"][0]["text"] = "x" * 10000
        path = self.catalog.capture(self.root, value)
        with patch.object(gemini_exports, "_MAX_SCAN", 256):
            self.assertEqual(self.catalog.lookup("评审a")[0].path, path)
        path.write_text(json.dumps(value), encoding="utf-8")
        new_catalog = GeminiExports([self.root])
        self.assertEqual(new_catalog.read(new_catalog.lookup("评审a")[0]), value)

    def test_reject_untrusted_destinations_conflicting_files_and_invalid_payloads(self):
        with self.assertRaises(ValueError):
            self.catalog.capture(self.extra, payload())
        with self.assertRaises(ValueError):
            self.catalog.capture(self.root, payload(native="../aa"))
        self.assertFalse(self.root.exists())
        self.root.mkdir()
        path = self.root / "deadbeef.gemini.json"
        path.write_bytes(b"preexisting data")
        with self.assertRaises(ValueError):
            self.catalog.capture(self.root, payload())
        self.assertEqual(path.read_bytes(), b"preexisting data")
        other = ChatCandidate("gemini", "评审a", "deadbeef", self.extra.parent / path.name)
        with self.assertRaisesRegex(ValueError, "目录"):
            self.catalog.read(other)
        for changes in ({"scope": "full_history"}, {"messages": []},
                        {"messages": [{"role": "system", "text": "意外"}]}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.catalog.capture(self.root, payload() | changes)

    def test_failed_atomic_update_preserves_previous_file_and_cleans_temporary(self):
        path = self.catalog.capture(self.root, payload())
        initial = path.read_bytes()
        with patch.object(gemini_exports.os, "replace", side_effect=OSError("unavailable")):
            with self.assertRaises(OSError):
                self.catalog.capture(self.root, payload(title="更名"))
        self.assertEqual(path.read_bytes(), initial)
        self.assertFalse(list(self.root.glob(".gemini-*")))

    def test_existing_junction_never_redirects_the_primary_snapshot_directory(self):
        self.extra.mkdir()
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(self.extra), str(self.root))
        else:
            self.root.symlink_to(self.extra, target_is_directory=True)
        catalog = GeminiExports([self.root])
        with self.assertRaises(TitleLookupError):
            catalog.lookup("评审a")
        with self.assertRaises(ValueError):
            catalog.capture(self.root, payload())
        self.assertEqual(list(self.extra.iterdir()), [])

    def test_valid_catalog_entry_with_unreadable_body_reports_value_error(self):
        path = self.catalog.capture(self.root, payload())
        header = path.read_bytes().splitlines()[0]
        path.write_bytes(header + b'\n"messages":' + b"[" * 5000 + b"]" * 5000 + b"}")
        chat, = self.catalog.lookup("评审a")
        with self.assertRaises(ValueError):
            self.catalog.read(chat)
        with patch.object(json, "loads", side_effect=RecursionError), self.assertRaisesRegex(ValueError, "嵌套"):
            self.catalog.read(chat)

    def test_concurrent_writer_returns_busy_and_retry_recovers(self):
        path = self.catalog.capture(self.root, payload())
        initial = path.read_bytes()
        with gemini_exports._write_lock(self.catalog.roots[0]), self.assertRaises(OSError):
            self.catalog.capture(self.root, payload(title="新名称"))
        self.assertEqual(path.read_bytes(), initial)
        self.catalog.capture(self.root, payload(title="新名称"))
        self.assertEqual(self.catalog.lookup("新名称")[0].path, path)
