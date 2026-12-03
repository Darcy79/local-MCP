import json
import tempfile
import unittest
from compression import zstd
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import bridge_source
from bridge_source import (
    SourceFormatError, SourceHeaderTooLarge, SourceIdentityChanged, read_source, source_identity,
)


def row(obj):
    return json.dumps(obj).encode() + b"\n"


def header(session):
    return row({"type": "session_meta", "payload": {"id": session}})


def message(text):
    return row({"type": "response_item", "payload": {
        "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]
    }})


class SourcePagingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_sequential_pages_and_interleaved_queries(self):
        data = header("test") + 1000 * row({"type": "ignored"})
        data += message("one") + b"{bad}\n" + message("two") + b'{"unfinished"'
        for name in ("s.jsonl", "s.jsonl.zst"):
            with self.subTest(name=name):
                path = self.root / name
                path.write_bytes(zstd.compress(data) if name.endswith("zst") else data)
                first = read_source(path, query="missing")
                self.assertEqual(first["records"], [])
                self.assertTrue(first["has_more"])
                self.assertEqual(first["through"], 1001)
                with patch.object(bridge_source, "_read_line", wraps=bridge_source._read_line) as reads:
                    second = read_source(path, after=first["through"], limit=1)
                self.assertEqual(reads.call_count, 1)
                self.assertEqual(second["records"][0]["text"], "one")
                with ThreadPoolExecutor(2) as pool:
                    left = pool.submit(read_source, path, after=first["through"], query="two")
                    right = pool.submit(read_source, path, after=second["through"])
                for page in (left.result(), right.result()):
                    self.assertEqual([x["line"] for x in page["records"]], [1004])
                    self.assertEqual(page["invalid_lines"], 1)
                    self.assertEqual(page["through"], 1004)
                    self.assertTrue(page["incomplete_tail"])
                path.unlink()  # Windows permits deletion: the cache does not hold the file open.

    def test_updated_files_ignore_cached_offsets(self):
        path = self.root / "s.jsonl"
        path.write_bytes(header("id") + message("a" * 200))
        self.assertEqual(read_source(path)["through"], 2)
        with path.open("ab") as stream:
            stream.write(message("appended"))
        self.assertEqual(read_source(path, after=2)["records"][0]["text"], "appended")
        replacement = self.root / "replacement.jsonl"
        replacement.write_bytes(header("replaced") + message("b") + message("correct"))
        replacement.replace(path)
        page = read_source(path, after=2)
        self.assertEqual((page["source_session"], page["records"][0]["text"]), ("replaced", "correct"))
        with self.assertRaises(SourceIdentityChanged):
            read_source(path, after=1000, expected_session="id")
        path.write_bytes(header("truncated"))
        with self.assertRaisesRegex(ValueError, "游标"):
            read_source(path, after=2)

    def test_appended_zstd_frame_and_replacement(self):
        path = self.root / "v4.jsonl.zstd"
        meta = row({"type": "session", "version": 4, "id": "dsh"})

        def user(text):
            return row({"type": "user/message", "data": {"content": text}})

        path.write_bytes(zstd.compress(meta + user("old")))
        self.assertEqual(read_source(path)["through"], 2)
        with path.open("ab") as out:
            out.write(zstd.compress(user("new")))
        self.assertEqual(read_source(path, after=2)["records"][0]["text"], "new")
        path.write_bytes(zstd.compress(meta + user("different length") + user("changed")))
        self.assertEqual(read_source(path, after=2)["records"][0]["text"], "changed")

    def test_identity_budget_and_cursor_memory_limit(self):
        path = self.root / "s.jsonl"
        meta = header("test")
        path.write_bytes(meta + message("text") * 300)
        self.assertEqual(source_identity(path, max_bytes=len(meta)), ("test", len(meta)))
        with self.assertRaises(SourceHeaderTooLarge):
            source_identity(path, max_bytes=len(meta) - 1)
        for after in range(300):
            read_source(path, after=after, limit=1)
        self.assertLessEqual(len(bridge_source._offsets), bridge_source._MAX_CURSOR_OFFSETS)
        path.write_bytes(b"{bad}\n")
        with self.assertRaises(SourceFormatError) as failure:
            source_identity(path)
        self.assertEqual(failure.exception.header_bytes, 6)
