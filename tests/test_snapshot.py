import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from agent_bridge.service import Bridge
from agent_bridge.snapshot import capture, verify


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        source_root = self.root / "sessions"
        source_root.mkdir()
        self.path = source_root / "example.jsonl"
        rows = [
            {"type": "session_meta", "payload": {"id": "sample"}},
            {"type": "response_item", "payload": {
                "type": "message", "role": "user", "content": "保留缺数原因码"}},
        ]
        self.path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                             encoding="utf-8")
        self.data = self.root / "data"
        self.bridge = Bridge(self.data, [source_root])
        self.bridge.save("p", "t", "s", topics=["进度"], source_ref=str(self.path))

    def test_restore_without_client_transcript_or_original_database(self):
        m = capture(self.bridge, "p", "t", "s")
        self.assertEqual(m["sha256"], hashlib.sha256(self.path.read_bytes()).hexdigest())
        self.assertEqual(capture(self.bridge, "p", "t", "s"), m)
        self.path.unlink()
        target = self.root / "restored"
        shutil.copytree(self.data / "snapshots", target / "snapshots")
        self.assertEqual(verify(target, m["snapshot_id"]), m)
        restored = Bridge(target, [])
        kwargs = dict(task="t", session="s", snapshot_id=m["snapshot_id"])
        page = restored.find("p", "原因码", **kwargs)["source_page"]
        self.assertEqual((page["status"], page["records"][0]["line"]), ("snapshot", 2))
        with self.assertRaises(ValueError):
            restored.find("another", "原因码", **kwargs)
        payload = target / "snapshots" / m["snapshot_id"] / m["file"]
        payload.write_bytes(b"x" * m["bytes"])
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            verify(target, m["snapshot_id"])

    def test_limit_does_not_publish_incomplete_snapshot(self):
        with self.assertRaisesRegex(ValueError, "上限"):
            capture(self.bridge, "p", "t", "s", max_bytes=1)
        self.assertEqual(list((self.data / "snapshots").iterdir()), [])
        with self.assertRaisesRegex(ValueError, "尚未绑定"):
            capture(self.bridge, "other", "t", "s")

    def test_legacy_source_needs_verified_binding(self):
        self.bridge.store.save("p", "t", "legacy", topics=["旧记录"], source_ref=str(self.path))
        with self.assertRaisesRegex(ValueError, "旧绑定缺少原生会话标识"):
            capture(self.bridge, "p", "t", "legacy")
