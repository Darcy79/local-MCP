from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from agent_bridge import codex_titles
from agent_bridge.codex_titles import CodexTitles
from agent_bridge.titles import TitleLookupError


class CodexTitleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / ".codex"
        self.active = self.home / "sessions"
        self.archive = self.home / "archived_sessions"
        self.active.mkdir(parents=True)
        self.archive.mkdir()
        self.active_file = self.active / "one.jsonl"
        self.archive_file = self.archive / "two.jsonl"
        self.db = self.home / "state_5.sqlite"
        self.adapter = CodexTitles([self.active, self.archive])

    def log(self, native, title):
        with (self.home / "session_index.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"id": native, "thread_name": title, "updated_at": "2025-01-01"})
                         + "\n")

    def state(self, rows, *, current=True):
        with closing(sqlite3.connect(self.db)) as conn:
            columns = "id TEXT, title TEXT, rollout_path TEXT, updated_at INTEGER"
            conn.execute(f"CREATE TABLE threads ({columns}{', name TEXT' if current else ''})")
            marks = "?, ?, ?, ?" + (", ?" if current else "")
            conn.executemany(f"INSERT INTO threads VALUES ({marks})", rows)
            conn.commit()

    @staticmethod
    def rollout(path, native, source="vscode"):
        path.write_bytes(json.dumps({"type": "session_meta", "payload": {
            "id": native, "source": source}}).encode() + b"\n")

    def test_current_name_and_duplicates_including_archive(self):
        self.state([("one", "旧标题", str(self.active_file), 42, "修复 Ａ"),
                    ("two", "另一个旧标题", str(self.archive_file), 41, "修复 A")])
        self.log("one", "索引中的旧名")
        self.assertFalse(self.adapter.lookup("旧标题"))
        self.assertFalse(self.adapter.lookup("索引中的旧名"))
        found = self.adapter.lookup("  修复 a ")
        self.assertEqual({(x.session_id, x.path) for x in found},
                         {("one", self.active_file), ("two", self.archive_file)})
        self.assertTrue(all(chat.roots == (self.active, self.archive) for chat in found))

    def test_legacy_index_and_db_only_names(self):
        self.log("one", "最早名")
        self.log("one", "现用名")
        self.log("unbound", "日志会话")
        unbound = self.active / "unbound.jsonl"
        self.rollout(unbound, "unbound")
        self.state([("one", "原始标题", str(self.active_file), 3),
                    ("two", "只在数据库", str(self.archive_file), 4)], current=False)
        self.assertFalse(self.adapter.lookup("原始标题"))
        self.assertFalse(self.adapter.lookup("最早名"))
        self.assertEqual(self.adapter.lookup("现用名")[0].path, self.active_file)
        self.assertEqual(self.adapter.lookup("只在数据库")[0].session_id, "two")
        self.assertEqual(self.adapter.lookup("日志会话")[0].path, unbound)

    def test_jsonl_only_rename_and_scope(self):
        self.log("one", "变更前")
        self.rollout(self.active_file, "one")
        self.assertEqual(len(self.adapter.lookup("变更前")), 1)
        self.log("one", "变更后")
        self.assertFalse(self.adapter.lookup("变更前"))
        self.assertEqual(self.adapter.lookup("变更后")[0].session_id, "one")
        self.state([("one", "某个会话", str(self.archive_file), 1, "变更后"),
                    ("two", "越界会话", str(self.home.parent / "outside.jsonl"), 1, None)])
        only_active = CodexTitles([self.active])
        self.assertFalse(only_active.lookup("变更后"))
        self.assertFalse(only_active.lookup("越界会话"))
        self.assertFalse(CodexTitles([]).lookup("变更后"))
        self.assertFalse(CodexTitles([self.home.parent / ".dsh" / "sessions"]).lookup("变更后"))

    def test_hidden_internal_threads_and_scoped_index_only_lookup(self):
        self.log("internal-index", "同名")
        self.log("internal-db", "同名")
        self.log("other-home-only", "同名")
        self.log("visible", "同名")
        self.rollout(self.active / "hidden.jsonl", "internal-index", {"subagent": {"review": {}}})
        self.rollout(self.active / "shown.jsonl", "visible")
        second_home = self.home.parent / "elsewhere" / "sessions"
        second_home.mkdir(parents=True)
        self.rollout(second_home / "wrong.jsonl", "other-home-only")
        self.state([("internal-db", "同名", str(self.active_file), 4, "同名")])
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("ALTER TABLE threads ADD COLUMN thread_source TEXT")
            conn.execute("UPDATE threads SET thread_source='guardian_review'")
            conn.commit()
        adapter = CodexTitles([self.home, second_home])
        matches = adapter.lookup("同名")
        self.assertEqual([m.session_id for m in matches], ["visible"])
        self.assertEqual(matches[0].roots, (self.active, self.archive))

    def test_wal_visible_and_closed_database_has_no_sidecars(self):
        self.state([])
        with closing(sqlite3.connect(self.db)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            writer.execute("INSERT INTO threads VALUES (?,?,?,?,?)",
                           ("one", "原始标题", str(self.active_file), 4, "更新前"))
            writer.commit()
            self.assertEqual(len(self.adapter.lookup("更新前")), 1)
            writer.execute("UPDATE threads SET name='更新后'")
            writer.commit()
            self.assertFalse(self.adapter.lookup("更新前"))
            self.assertEqual(len(self.adapter.lookup("更新后")), 1)
        before = set(self.home.iterdir())
        self.assertEqual(len(self.adapter.lookup("更新后")), 1)
        self.assertEqual(set(self.home.iterdir()), before)
        self.assertFalse(self.db.with_name(self.db.name + "-shm").exists())
        self.db.with_name(self.db.name + "-wal").touch()
        with self.assertRaises(TitleLookupError):
            self.adapter.lookup("更新后")
        self.assertFalse(self.db.with_name(self.db.name + "-shm").exists())

    def test_budget_and_corrupt_metadata_fail_closed(self):
        self.log("one", "样本")
        self.log("two", "样本")
        with patch.object(codex_titles, "_MAX_ROWS", 1), self.assertRaises(TitleLookupError):
            self.adapter.lookup("样本")
        with (self.home / "session_index.jsonl").open("ab") as stream:
            stream.write(b"{")
        with self.assertRaises(TitleLookupError):
            self.adapter.lookup("样本")
        (self.home / "session_index.jsonl").unlink()
        self.state([])
        (self.home / "state_6.sqlite").write_bytes(b"new unrecognised schema")
        with self.assertRaises(TitleLookupError):
            self.adapter.lookup("样本")

    @unittest.skipUnless(os.name == "nt", "Windows drive spelling")
    def test_extended_local_path(self):
        raw = "\\\\?\\" + str(self.active_file)
        self.state([("one", "标题", raw, 4, None)])
        self.assertEqual(self.adapter.lookup("标题")[0].path, self.active_file)
