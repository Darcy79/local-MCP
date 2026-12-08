import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_bridge.gemini_titles import GeminiTitles, _page
from agent_bridge.source import SourceIdentityChanged
from agent_bridge.titles import TitleLookupError


class GeminiTitlesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.catalog = GeminiTitles(Path(temp.name))
        self.identity = {"title": "Design Review", "session_id": "abcd"}
        self.messages = [{"role": "user", "text": "Keep the header."},
                         {"role": "assistant", "text": "Agree."}]
        self.doc = {**self.identity, "messages": self.messages}
        self.window = self.enterContext(patch("agent_bridge.gemini_titles._window"))
        self.window.side_effect = lambda mode, session_id=None: (
            {"chats": [self.identity]} if mode == "catalog" else self.doc)

    def test_capture_is_explicit_and_readable_offline(self):
        live, = self.catalog.lookup("design review")
        args = dict(query="header", after=0, limit=1)
        page = self.catalog.read(live, **args)
        self.assertFalse(self.catalog.directory.exists())
        self.assertEqual((page["origin"], page["records"][0]["role"]), ("desktop_window", "user"))
        self.assertEqual(self.catalog.read(live, keep_copy=True, **args)["copy_status"], "saved")
        self.assertEqual(self.catalog.lookup("Design Review"), [live])
        self.window.side_effect = AssertionError("saved-only must not contact the desktop")
        offline = GeminiTitles(self.catalog.directory.parent, saved_only=True)
        saved, = offline.lookup("Design Review")
        copy = offline.read(saved, query="", after=0, limit=10)
        self.assertEqual(copy["origin"], "saved_copy")
        self.assertEqual([row["text"] for row in copy["records"]], [m["text"] for m in self.messages])

    def test_stale_or_switched_window_does_not_capture_another_chat(self):
        live, = self.catalog.lookup("Design Review")
        self.window.side_effect = None
        self.window.return_value = {**self.doc, "session_id": "bbbb"}
        with self.assertRaises(SourceIdentityChanged):
            self.catalog.read(live, keep_copy=True, query="", after=0, limit=1)
        self.assertFalse(self.catalog.directory.exists())

    def test_renamed_live_chat_suppresses_old_title_and_snapshot_error_is_visible(self):
        self.catalog.exports.capture(self.catalog.directory, {
            **self.doc, "title": "Earlier", "format": "gemini-chat-v1", "scope": "loaded_messages"})
        self.assertEqual(self.catalog.lookup("Earlier"), [])
        live, = self.catalog.lookup("Design Review")
        with patch.object(self.catalog.exports, "capture", side_effect=ValueError("conflict")):
            page = self.catalog.read(live, keep_copy=True, query="", after=0, limit=1)
        self.assertEqual((page["copy_status"], page["copy_error"]), ("failed", "conflict"))
        self.assertEqual(page["records"][0]["role"], "user")

    def test_failure_of_live_catalog_is_not_misreported_as_absent(self):
        self.window.side_effect = ValueError("desktop unavailable")
        with self.assertRaises(TitleLookupError):
            self.catalog.lookup("Design Review")

    def test_literal_keyword_across_chunks_and_longer_than_a_chunk(self):
        for word in ("x.z", "xy" * 900):
            text = "a" * 1199 + word + "b" * 1300
            messages = [{"role": "assistant", "text": text}]
            rows, _, more = _page(messages, 0, word.upper(), 5)
            self.assertFalse(more)
            self.assertEqual(len(rows), 1)
            self.assertIn(word, rows[0]["text"])
            parts = []
            cursor = 0
            while True:
                page, cursor, more = _page(messages, cursor, "", 1)
                parts.extend(r["text"] for r in page)
                if not more:
                    break
            self.assertEqual("".join(parts), text)
            with self.assertRaises(ValueError):
                _page(messages, cursor + 1, "", 1)
