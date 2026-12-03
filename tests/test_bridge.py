import json
import tempfile
import unittest
from pathlib import Path

from agent_bridge.service import Bridge


def append(path, row):
    with path.open("ab") as file:
        file.write(json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n")


def message(text):
    return {"type": "response_item", "payload": {"type": "message", "role": "user",
            "content": [{"type": "input_text", "text": text}]}}


class HandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.sources = root / "sessions"
        self.sources.mkdir()
        self.path = self.sources / "sample.jsonl"
        append(self.path, {"type": "session_meta", "payload": {"id": "codex-test"}})
        append(self.path, message("缺数时保留原因码"))
        self.writer = Bridge(root / "data", [self.sources])
        self.reader = Bridge(root / "data", [self.sources])
        self.card = {"doing": "检查采集结果", "decisions": [], "tried": [],
                     "next_steps": ["核查样本"], "unverified": ["未跑真机"]}
        self.payload = dict(topics=["采集结果"], handoff=self.card,
                            evidence=[{"kind": "tool_result", "text": "fixture exit=0", "ref": "本地测试"}],
                            source_ref=str(self.path), through=2, expected_revision=0,
                            author="codex", request_id="first")

    def test_cross_agent_recovery_and_task_isolation(self):
        receipt = self.writer.save("demo-app", "采集", "开发窗口", **self.payload)
        self.writer.save("demo-app", "报告", "另一个窗口", topics=["图表"])
        append(self.path, message("暂缓合入"))
        state = self.reader.load("demo-app", "采集")
        self.assertEqual(state["handoff"], self.card)
        self.assertEqual(state["source_checks"][0]["first_unread_line"], 3)
        self.assertEqual([r["session"] for r in state["recent_topics"]], ["开发窗口"])
        evidence = self.reader.find("demo-app", f"#{receipt['record_id']}")["matches"][0]["evidence"]
        self.assertEqual(evidence, self.payload["evidence"])
        hit = self.reader.find("demo-app", "原因码", session="开发窗口")["source_page"]["records"][0]
        self.assertEqual((hit["line"], hit["role"], hit["text"]), (2, "user", "缺数时保留原因码"))
        self.assertEqual(self.reader.find("demo-app", "", session="开发窗口", after=2)
                         ["source_page"]["records"][0]["text"], "暂缓合入")
        self.assertEqual(self.reader.find("其他项目", "采集")["matches"], [])
        with self.assertRaisesRegex(ValueError, "revision"):
            self.reader.save("demo-app", "采集", "审核窗口", topics=["审核"],
                             handoff=self.card, expected_revision=0)

    def test_disappearing_and_replaced_source(self):
        self.writer.save("demo-app", "采集", "开发窗口", **self.payload)
        self.path.unlink()
        self.assertTrue(self.writer.save("demo-app", "采集", "开发窗口", **self.payload)["replayed"])
        result = self.reader.load("demo-app", "采集")
        self.assertEqual(result["handoff"], self.card)
        self.assertEqual(result["source_checks"][0]["status"], "unavailable")
        append(self.path, {"type": "session_meta", "payload": {"id": "another"}})
        append(self.path, message("其他任务的私有内容"))
        page = self.reader.find("demo-app", "私有", session="开发窗口")["source_page"]
        self.assertEqual(page["status"], "unavailable")
        self.assertNotIn("records", page)

    def test_invalid_cursor_and_root(self):
        with self.assertRaises(ValueError):
            self.writer.save("p", "t", "s", **{**self.payload, "through": 500})
        outside = self.sources.parent / "outside.jsonl"
        with self.assertRaises(ValueError):
            self.writer.save("p", "t", "s", **{**self.payload, "source_ref": str(outside)})
        self.assertEqual(self.reader.load("p")["tasks"], [])


if __name__ == "__main__":
    unittest.main()
