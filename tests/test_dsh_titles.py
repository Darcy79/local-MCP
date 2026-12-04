from compression import zstd
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_bridge import dsh_titles
from agent_bridge.dsh_titles import DshTitles
from agent_bridge.titles import TitleLookupError


def lines(*rows):
    return b"".join(json.dumps(row, ensure_ascii=False).encode() + b"\n" for row in rows)


def title_event(value):
    return {"type": "session/title", "data": {"title": value, "source": {"kind": "user"}}}


class DshTitleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.titles = DshTitles([self.root])

    def make_log(self, native, *events, compressed=False):
        directory = self.root / "workspace" / native
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / ("session.v4.jsonl.zstd" if compressed else "session.v4.jsonl")
        raw = lines({"type": "session", "version": 4, "id": native}, *events)
        path.write_bytes(zstd.compress(raw) if compressed else raw)
        return path

    def test_compressed_rename_is_visible_and_other_logs_are_not_reopened(self):
        a = self.make_log("a", {"type": "turn/start"}, title_event("初版"), compressed=True)
        self.make_log("b", {"type": "turn/start"}, title_event("另一个"))
        self.assertEqual([m.session_id for m in self.titles.lookup("初版")], ["a"])
        with patch.object(dsh_titles, "_fold", wraps=dsh_titles._fold) as fold:
            self.assertEqual(len(self.titles.lookup("另一个")), 1)
            self.assertEqual(fold.call_count, 0)
            with a.open("ab") as stream:
                stream.write(zstd.compress(lines(title_event("主题Ａ"))))
            self.assertEqual(self.titles.lookup("初版"), [])
            result = self.titles.lookup("主题a")[0]
            self.assertEqual((result.session_id, result.title, result.path), ("a", "主题Ａ", a.resolve()))
            self.assertEqual(fold.call_count, 1)

    def test_similar_body_text_and_nested_title_are_not_matches(self):
        self.make_log("a", {"type": "turn/start"},
                      {"type": "tool/result", "data": title_event("干扰")},
                      {"type": "user/message", "data": {"content": "干扰"}},
                      title_event("确切的干扰项"))
        self.assertEqual(self.titles.lookup("干扰"), [])
        self.assertEqual(len(self.titles.lookup("确切的干扰项")), 1)

    def test_known_codex_roots_are_not_scanned(self):
        dsh_path = self.make_log("a", {"type": "turn/start"}, title_event("例子"))
        codex = self.root / ".codex" / "sessions"
        codex.mkdir(parents=True)
        (codex / "session.v4.jsonl").write_bytes(b"unreadable")
        root = self.root / "workspace"
        lookup = DshTitles([root, codex, codex.parent / "archived_sessions"])
        self.assertEqual(lookup.roots, (root.resolve(),))
        self.assertEqual(lookup.lookup("例子")[0].path, dsh_path.resolve())

    def test_untitled_placeholder_shares_result_with_explicit_title(self):
        self.make_log("unnamed", {"type": "turn/start"})
        self.make_log("named", {"type": "turn/start"}, title_event("未命名"))
        self.make_log("provisional")  # Only DSH knows which blank row is selected.
        self.assertEqual({c.session_id for c in self.titles.lookup("未命名")}, {"unnamed", "named"})
        self.assertEqual([c.session_id for c in self.titles.lookup("Untitled")], ["unnamed"])
        with self.assertRaises(TitleLookupError):
            self.titles.lookup("新会话")

    def test_torn_last_event_is_not_used_and_subsequent_completion_invalidates_cache(self):
        p = self.make_log("a", {"type": "turn/start"}, title_event("可读"))
        with p.open("ab") as out:
            out.write(lines(title_event("完成"))[:-1])
        self.assertEqual(len(self.titles.lookup("可读")), 1)
        self.assertEqual(self.titles.lookup("完成"), [])
        with p.open("ab") as out:
            out.write(b"\n")
        self.assertEqual(len(self.titles.lookup("完成")), 1)

    def test_missing_files_incomplete_search_and_malformed_titles(self):
        p = self.make_log("a", {"type": "turn/start"}, title_event("保留"))
        with patch.object(dsh_titles, "_MAX_BYTES", p.stat().st_size - 1):
            with self.assertRaises(TitleLookupError):
                self.titles.lookup("保留")
        self.assertEqual(len(self.titles.lookup("保留")), 1)
        p.unlink()
        self.assertEqual(self.titles.lookup("保留"), [])
        self.make_log("a", {"type": "turn/start"}, {"type": "session/title", "data": {}})
        with self.assertRaises(TitleLookupError):
            self.titles.lookup("保留")
