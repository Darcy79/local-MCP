import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_bridge.service import Bridge


class FreshnessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bridge = Bridge(self.root / "db", [self.root])
        self.path = self.root / "session.jsonl"
        self.append({"type": "session_meta", "payload": {"id": "native-1"}})
        self.message("选择 A")
        self.card = dict(doing="测试", decisions=["选择 A"], tried=[], next_steps=[])

    def append(self, row):
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

    def message(self, text):
        self.append({"type": "response_item", "payload": {
            "type": "message", "role": "user", "content": text}})

    def save(self, **fields):
        return self.bridge.save("p", "t", "one", topics=["进度"], **fields)

    def load(self):
        return self.bridge.load("p", "t")

    def test_later_note_does_not_refresh_old_card(self):
        self.save(handoff=self.card, expected_revision=0, source_ref=str(self.path), through=2)
        self.assertEqual(self.load()["freshness"]["status"], "no_new_activity_observed")
        self.message("改为 B")
        fresh = self.load()["freshness"]
        self.assertEqual((fresh["status"], fresh["card_source"]), ("review_needed", "unread_entries"))
        self.save(through=3)
        state = self.load()
        fresh = state["freshness"]
        self.assertIsNone(state["source_checks"][0]["first_unread_line"])
        self.assertEqual((fresh["ledger"], fresh["card_source"]), ("records_after_card", "cursor_advanced"))
        self.assertEqual((fresh["card_through"], fresh["latest_saved_through"]), (2, 3))
        self.assertEqual(fresh["status"], "review_needed")

    def test_missing_cursors_files_and_cards_are_explicit(self):
        self.assertEqual(self.load()["freshness"]["status"], "no_handoff")
        self.save(handoff=self.card, expected_revision=0)
        self.assertEqual(self.load()["freshness"]["card_source"], "unbound")
        self.save(handoff=self.card, expected_revision=1, source_ref=str(self.path))
        fresh = self.load()["freshness"]
        self.assertEqual((fresh["status"], fresh["card_source"]), ("unknown", "unknown_cursor"))
        self.assertIsNone(fresh["latest_saved_through"])
        self.path.unlink()
        self.assertEqual(self.load()["freshness"]["card_source"], "unavailable")

    def test_other_sessions_are_detected_even_outside_recent_topics(self):
        self.bridge.save("p", "t", "secondary", topics=["other session"])
        for _ in range(8):
            self.save()
        self.save(handoff=self.card, expected_revision=0, source_ref=str(self.path), through=2)
        fresh = self.load()["freshness"]
        self.assertEqual(fresh["card_source"], "no_new_visible_entries")
        self.assertTrue(fresh["other_sessions"])
        self.assertEqual(fresh["status"], "unknown")

    def test_legacy_binding_without_native_id(self):
        self.bridge.store.save("p", "t", "one", topics=["历史卡"], handoff=self.card,
                               expected_revision=0, source_ref=str(self.path), through=2)
        fresh = self.load()["freshness"]
        self.assertEqual((fresh["status"], fresh["card_source"]), ("unknown", "unknown_identity"))

    def test_partial_scan_does_not_imply_that_the_card_is_current(self):
        self.save(handoff=self.card, expected_revision=0, source_ref=str(self.path), through=2)
        with self.path.open("ab") as f:
            f.write(b'{"type":"event_msg"}\n' * 1000)
        self.message("下一页还有新消息")
        fresh = self.load()["freshness"]
        self.assertEqual((fresh["status"], fresh["card_source"]), ("unknown", "incomplete_check"))

    def test_cache_invalidates_on_append_and_file_replacement(self):
        self.save(handoff=self.card, expected_revision=0, source_ref=str(self.path), through=2)
        with patch.object(self.bridge, "_page", wraps=self.bridge._page) as probe:
            self.load()
            self.load()
            self.assertEqual(probe.call_count, 1)
            self.message("变更")
            state = self.load()
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(state["freshness"]["card_source"], "unread_entries")

        # Replace with a different session of equal size and preserve the timestamp.
        st = self.path.stat()
        replacement = self.path.with_suffix(".new")
        replacement.write_bytes(self.path.read_bytes().replace(b"native-1", b"native-2"))
        os.utime(replacement, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.replace(replacement, self.path)
        self.assertEqual(self.load()["freshness"]["card_source"], "unavailable")


if __name__ == "__main__":
    unittest.main()
