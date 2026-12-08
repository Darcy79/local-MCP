import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from agent_bridge.service import Bridge
from agent_bridge.titles import ChatCandidate, TitleLookupError


class ReadChatTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        sources = self.root / "sources"
        sources.mkdir()
        self.path = sources / "one.jsonl"
        self.write_codex(self.path, "one")
        self.bridge = Bridge(self.root / "db", [sources])
        self.codex = Mock()
        self.codex.locate.side_effect = lambda chat: self.bridge.locator.locate(chat.session_id)
        self.dsh = Mock()
        self.gemini = Mock()
        self.bridge._title_catalogs = {"codex": self.codex, "dsh": self.dsh}
        self.bridge._gemini_titles = self.gemini
        self.chat = ChatCandidate("codex", "Export", "one", self.path)
        self.codex.lookup.return_value = [self.chat]
        self.dsh.lookup.return_value = []
        self.gemini.lookup.return_value = []

    @staticmethod
    def write_codex(path, native_id):
        rows = [{"type": "session_meta", "payload": {"id": native_id}},
                {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                       "content": "first request"}},
                {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                                       "content": "second answer"}}]
        path.write_text("\n".join(map(json.dumps, rows)) + "\n", encoding="utf-8")

    def test_read_by_title_and_continue_from_physical_line(self):
        hit = self.bridge.read_chat("Export", limit=1)
        self.assertEqual(hit["status"], "found")
        page = hit["source_page"]
        self.assertTrue(page["has_more"])
        self.assertEqual((page["through"], page["records"][0]["text"]), (2, "first request"))
        hit = self.bridge.read_chat("Export", harness="codex", session_id="one",
                                    after=page["through"], query="answer")
        self.assertEqual(hit["source_page"]["records"][0]["line"], 3)
        self.assertEqual(hit["chat"]["session_id"], "one")
        self.assertNotIn("path", hit["chat"])
        self.assertEqual(self.dsh.lookup.call_count, 1)

    def test_incomplete_catalog_does_not_open_a_possible_namesake(self):
        self.dsh.lookup.side_effect = TitleLookupError("读取未完成")
        with patch("agent_bridge.service.read_source") as opened:
            result = self.bridge.read_chat("Export")
            self.assertEqual(result, {"status": "incomplete", "errors": {"dsh": "读取未完成"}})
            opened.assert_not_called()
        self.assertEqual(self.bridge.read_chat("Export", harness="codex")["status"], "found")

    def test_gemini_matched_by_title_without_opening_a_namesake(self):
        candidate = ChatCandidate("gemini", "Export", "design", None)
        self.gemini.lookup.return_value = [candidate, ChatCandidate("gemini", "Export", "other", None)]
        self.assertEqual(self.bridge.read_chat("Export")["chat"]["harness"], "codex")
        self.gemini.lookup.assert_not_called()
        result = self.bridge.read_chat("Export", harness="gemini", keep_copy=True)
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual({item["session_id"] for item in result["candidates"]}, {"design", "other"})
        self.gemini.read.assert_not_called()

        page = {"format": "gemini", "source_session": "design", "records": [], "through": 4,
                "has_more": True}
        self.gemini.read.return_value = page
        result = self.bridge.read_chat("Export", harness="gemini", session_id="design",
                                       after=2, limit=1, query="layout", keep_copy=True)
        self.assertEqual(result, {"chat": candidate.metadata(), "status": "found", "source_page": page})
        self.gemini.read.assert_called_once_with(candidate, after=2, query="layout", limit=1,
                                                 keep_copy=True)
        self.assertEqual(self.codex.lookup.call_count, 1)
        self.assertEqual(self.bridge.read_chat("Export", harness="gemini", session_id="unknown")["status"],
                         "not_found")

    def test_gemini_unavailable_after_title_lookup(self):
        self.gemini.lookup.return_value = [ChatCandidate("gemini", "Export", "design", None)]
        self.gemini.read.side_effect = FileNotFoundError()
        result = self.bridge.read_chat("Export", harness="gemini")
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("source_page", result)
        self.assertFalse(self.gemini.read.call_args.kwargs["keep_copy"])

    def test_ambiguous_candidates_have_no_text_and_page_separately(self):
        self.dsh.lookup.return_value = [ChatCandidate("dsh", "Export", str(i), self.path)
                                        for i in range(21)]
        with patch("agent_bridge.service.read_source") as opened:
            page = self.bridge.read_chat("Export")
            self.assertEqual(page["candidate_count"], 22)
            self.assertEqual(len(page["candidates"]), 20)
            last = self.bridge.read_chat("Export", candidate_offset=page["next_candidate_offset"])
            self.assertEqual(len(last["candidates"]), 2)
            self.assertIsNone(last["next_candidate_offset"])
            self.assertNotIn("source_page", page)
            opened.assert_not_called()

    def test_source_must_match_root_harness_and_native_id(self):
        outside = self.root / "outside.jsonl"
        self.write_codex(outside, "one")
        for harness, native, path in [("codex", "one", outside), ("dsh", "one", self.path),
                                      ("codex", "another", self.path)]:
            with self.subTest(harness=harness, native=native, path=path):
                catalog = self.bridge._title_catalogs[harness]
                catalog.lookup.return_value = [ChatCandidate(harness, "Export", native, path)]
                result = self.bridge.read_chat("Export", harness=harness)
                self.assertEqual(result["status"], "unavailable")
                self.assertNotIn("source_page", result)

        # A file can be globally allowed yet belong to another native catalog.
        self.codex.lookup.return_value = [ChatCandidate("codex", "Export", "one", self.path,
                                                         roots=(self.root / "another-home",))]
        result = self.bridge.read_chat("Export", harness="codex")
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("source_page", result)

    def test_missing_archived_path_recovers_by_identity_without_binding(self):
        self.path.rename(self.path.with_name("archived.jsonl"))
        self.assertEqual(self.bridge.read_chat("Export")["source_page"]["source_session"], "one")
        self.assertEqual(self.bridge.store.sources("demo"), [])

    def test_no_match_or_invalid_arguments(self):
        self.codex.lookup.return_value = []
        self.assertEqual(self.bridge.read_chat("Export"), {"status": "not_found"})
        for args in [dict(harness="other"), dict(session_id=""), dict(limit=51), dict(after=-1),
                     dict(candidate_offset=-1), dict(query="x" * 2001), dict(keep_copy=True),
                     dict(harness="codex", keep_copy=True), dict(harness="gemini", keep_copy="yes")]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.bridge.read_chat("Export", **args)

    def test_existing_tools_do_not_build_sidebar_catalogs(self):
        existing = Bridge(self.root / "other-db", [self.path.parent])
        existing.save("demo", "task", "one", topics=["Export"], source_ref=str(self.path))
        existing.load("demo", "task")
        existing.find("demo", "request", task="task", session="one")
        self.assertNotIn("_title_catalogs", existing.__dict__)
        self.assertNotIn("_gemini_titles", existing.__dict__)
