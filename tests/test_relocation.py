import json
import shutil
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from compression import zstd

from agent_bridge.service import Bridge
from agent_bridge.source import source_identity


def transcript(path, native_id="id-123", text="记住缺数原因"):
    rows = [{"type": "session_meta", "payload": {"id": native_id}},
            {"type": "response_item", "payload": {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": text}]}}]
    path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))


class RelocationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.active, self.archived = root / "active", root / "archived"
        self.active.mkdir()
        self.archived.mkdir()
        self.roots = [self.active, self.archived]
        self.data = root / "data"
        self.bridge = Bridge(self.data, self.roots)
        self.old = self.active / "current.jsonl"
        self.new = self.archived / "renamed.jsonl"
        transcript(self.old)
        self.params = dict(topics=["第一次"], source_ref=str(self.old), through=1, request_id="1")
        self.bridge.save("p", "t", "s", **self.params)

    def page(self, bridge=None):
        return (bridge or self.bridge).find("p", "缺数", session="s")["source_page"]

    def ledger(self):
        with closing(sqlite3.connect(self.bridge.store.path)) as conn:
            return conn.execute("SELECT old_ref,new_ref,native_id FROM source_moves").fetchall()

    def test_read_relocates_and_preserves_original_record_and_retries(self):
        self.old.rename(self.new)
        page = self.page()
        self.assertEqual(page["records"][0]["line"], 2)
        self.assertEqual(page["source_ref"], str(self.new))
        self.assertEqual(page["source_relocation"]["verified_by"], "native_session_id")
        copy = Bridge(self.data, self.roots)
        with patch.object(copy.locator, "locate", side_effect=AssertionError("扫描正常来源")):
            self.assertEqual(self.page(copy)["source_ref"], str(self.new))
            self.assertTrue(copy.save("p", "t", "s", **self.params)["replayed"])
            copy.save("p", "t", "s", topics=["第二次"], through=2, source_ref=str(self.old))
        self.assertEqual(copy.find("p", "#1")["matches"][0]["source_ref"], str(self.old))
        self.assertEqual(len(copy.store.sources("p", "t")), 1)
        self.assertEqual(self.ledger(), [(str(self.old), str(self.new), "id-123")])

    def test_save_with_cursor_discovers_compressed_source_without_load(self):
        new = self.new.with_suffix(".jsonl.zst")
        new.write_bytes(zstd.compress(self.old.read_bytes()))
        self.old.unlink()
        self.bridge.save("p", "t", "s", topics=["后来"], through=2)
        self.assertEqual(self.ledger()[0][1], str(new))
        self.assertEqual(self.page()["records"][0]["line"], 2)

    def test_preserve_cursor_across_relocation_and_tasks(self):
        self.bridge.save("p", "t", "s", topics=["读过"], through=2)
        self.bridge.save("p", "other", "s", topics=["别的任务"], through=1)
        self.old.rename(self.new)
        self.assertEqual(self.bridge.load("p", "t")["source_checks"][0]["saved_through"], 2)
        self.assertEqual(self.bridge.load("p", "other")["source_checks"][0]["first_unread_line"], 2)
        with self.assertRaisesRegex(ValueError, "小于"):
            self.bridge.save("p", "t", "s", topics=["读过"], through=1)

    def test_explicit_new_path_is_verified_before_rebinding(self):
        self.old.rename(self.new)
        transcript(self.old, native_id="foreign")
        self.bridge.save("p", "t", "s", topics=["新位置"], source_ref=str(self.new), through=2)
        self.assertEqual(self.ledger(), [(str(self.old), str(self.new), "id-123")])
        with self.assertRaisesRegex(ValueError, "其他来源"):
            self.bridge.save("p", "t", "s", topics=["错误来源"], source_ref=str(self.archived / "foreign.jsonl"))

    def test_replaced_path_checks_identity_before_reading_foreign_cursor(self):
        self.old.rename(self.new)
        self.old.write_text('{"type":"session_meta","payload":{"id":"foreign"}}\n', encoding="utf-8")
        self.bridge.save("p", "t", "s", topics=["新位置"], through=2)
        self.assertEqual(self.ledger(), [(str(self.old), str(self.new), "id-123")])

    def test_two_servers_recover_one_audit_row(self):
        self.old.rename(self.new)
        clients = [Bridge(self.data, self.roots) for _ in range(4)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            pages = list(pool.map(self.page, clients))
        self.assertEqual([p["status"] for p in pages], ["available"] * 4)
        self.assertEqual(len(self.ledger()), 1)

    def test_multiple_candidates_stay_unavailable_with_bounded_repeated_cost(self):
        shutil.copyfile(self.old, self.archived / "other.jsonl")
        self.old.rename(self.new)
        self.assertEqual(self.page()["reason"], "ambiguous")
        with patch.object(self.bridge.locator, "_scan", side_effect=AssertionError("重复扫描")):
            self.assertEqual(self.page()["reason"], "ambiguous")
        self.assertFalse(self.ledger())

    def test_wrong_native_id_or_outside_root_never_used(self):
        self.old.rename(self.active.parent / "outside.jsonl")
        transcript(self.new, native_id="wrong")
        page = self.page()
        self.assertEqual(page["reason"], "not_found")
        self.assertNotIn("records", page)
        self.assertFalse(self.ledger())

    def test_exhausted_search_refuses_a_partial_match(self):
        self.old.rename(self.new)
        transcript(self.archived / "more.jsonl", native_id="other")
        with patch("agent_bridge.locator._MAX_FILES", 1):
            self.assertEqual(self.page()["reason"], "search_limit")
        self.assertFalse(self.ledger())

    def test_unreadable_candidate_prevents_binding_to_visible_copy(self):
        self.old.rename(self.new)
        hidden = self.archived / "other.jsonl"
        transcript(hidden, native_id="other")

        def read_header(path, **kwargs):
            if path == hidden:
                raise PermissionError("unreadable header")
            return source_identity(path, **kwargs)

        with patch("agent_bridge.locator.source_identity", side_effect=read_header):
            self.assertEqual(self.page()["reason"], "search_incomplete")
        self.assertFalse(self.ledger())

    def test_budget_includes_invalid_and_unsupported_headers(self):
        self.old.rename(self.new)
        invalid = self.archived / "other.jsonl"
        invalid.write_bytes(b"X" * 100 + b"\n")
        with patch("agent_bridge.locator._MAX_HEADER_BYTES", 110):
            self.assertEqual(self.page()["reason"], "search_limit")
        self.assertFalse(self.ledger())

    def test_headerless_old_binding_never_inferred_from_alias(self):
        with closing(sqlite3.connect(self.bridge.store.path)) as conn, conn:
            conn.execute("UPDATE bindings SET source_session_id=NULL")
        self.old.rename(self.new)
        self.assertEqual(self.page()["reason"], "missing_identity")
        self.assertFalse(self.ledger())


if __name__ == "__main__":
    unittest.main()
