import tempfile
import unittest

from agent_bridge.service import Bridge


class RecordPagingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.bridge = Bridge(temp.name, [])

    def test_scoped_cursor_remains_stable_across_concurrent_appends(self):
        scope = {"task": "t", "session": "s"}
        ids = []
        for i in range(53):
            saved = self.bridge.save("p", "t", "s", topics=["关键词"],
                                     evidence=[{"kind": "tool_result", "text": str(i)}])
            ids.append(saved["record_id"])
            if i == 1:
                for project, task, session in (("q", "t", "s"), ("p", "u", "s"), ("p", "t", "z")):
                    self.bridge.save(project, task, session, topics=["关键词"])

        first = self.bridge.find("p", "关键词", limit=50, **scope)
        self.assertEqual([row["record_id"] for row in first["matches"]], ids[:2:-1])
        self.assertTrue(first["more"])
        self.assertEqual(first["next_before_record_id"], ids[3])
        self.assertIn("source_page", first)
        self.bridge.save("p", "t", "s", topics=["关键词"])

        second = self.bridge.find("p", "关键词", limit=50,
                                  before_record_id=first["next_before_record_id"], **scope)
        self.assertEqual([row["record_id"] for row in second["matches"]], ids[2::-1])
        self.assertFalse(second["more"])
        self.assertIsNone(second["next_before_record_id"])
        self.assertNotIn("source_page", second)
        expanded = self.bridge.find("p", f"#{ids[0]}", **scope)
        self.assertEqual(expanded["matches"][0]["evidence"][0]["text"], "0")
        self.assertFalse(self.bridge.find("p", f"#{ids[0]}", task="u")["matches"])

    def test_cursor_validation_and_shared_facts(self):
        for _ in range(2):
            self.bridge.save("p", "t", "s", topics=["公共"], shared_facts=["公共事实"])
        for invalid in (0, -1, True, "2", 2**63):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.bridge.find("p", "公共", before_record_id=invalid)
        for query, other in (("#1", {}), ("公共", {"after": 1}), ("公共", {"snapshot_id": "sample"}),
                             ("", {"session": "s"})):
            with self.subTest(query=query, other=other), self.assertRaises(ValueError):
                self.bridge.find("p", query, before_record_id=2, **other)
        first = self.bridge.find("p", "公共", limit=1)
        self.assertTrue(first["shared_facts"])
        second = self.bridge.find("p", "公共", limit=1, before_record_id=first["next_before_record_id"])
        self.assertEqual(len(second["matches"]), 1)
        self.assertFalse(second["more"])
        self.assertEqual(second["shared_facts"], [])


if __name__ == "__main__":
    unittest.main()
