"""Local, append-only handoff records shared by independent agent processes."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


def existing_data_dir():
    """Reuse a deployed database next to the program when no location is specified."""
    directory = Path(__file__).resolve().parents[1] / "data"
    return directory if (directory / "bridge.sqlite3").is_file() else None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id INTEGER PRIMARY KEY,
    project TEXT NOT NULL, task TEXT NOT NULL, session TEXT NOT NULL, author TEXT NOT NULL,
    created TEXT NOT NULL, topics TEXT NOT NULL, handoff TEXT, evidence TEXT NOT NULL,
    source_ref TEXT, through INTEGER, revision INTEGER, searchable TEXT NOT NULL,
    request_id TEXT, fingerprint TEXT,
    UNIQUE (project, request_id), UNIQUE (project, task, revision)
);
CREATE INDEX IF NOT EXISTS task_records ON records (project, task, id);
CREATE INDEX IF NOT EXISTS session_records ON records (project, session, task, id);
CREATE INDEX IF NOT EXISTS task_sessions ON records (project, task, session);
CREATE TABLE IF NOT EXISTS bindings (
    project TEXT NOT NULL, session TEXT NOT NULL, source_ref TEXT NOT NULL,
    source_session_id TEXT,
    PRIMARY KEY (project, session)
);
CREATE TABLE IF NOT EXISTS source_moves (
    id INTEGER PRIMARY KEY, project TEXT NOT NULL, session TEXT NOT NULL,
    old_ref TEXT NOT NULL, new_ref TEXT NOT NULL, native_id TEXT NOT NULL, created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS binding_moves ON source_moves (project, session, id);
CREATE TABLE IF NOT EXISTS shared_facts (
    id INTEGER PRIMARY KEY, record_id INTEGER NOT NULL REFERENCES records(id),
    fact TEXT NOT NULL, folded TEXT NOT NULL, UNIQUE(record_id, folded)
);
"""


def _text(name, value, limit=256):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
        raise ValueError(f"{name} 需要非空文本，最多 {limit} 个字符")
    return value.strip()


def _strings(name, values, count, length):
    if not isinstance(values, list) or len(values) > count:
        raise ValueError(f"{name} 需要列表，最多 {count} 条")
    return [_text(name, item, length) for item in values]


def _number(name, value):
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError(f"{name} 需要非负整数")
    return value


def _card(value):
    fields = ("decisions", "tried", "next_steps", "unverified")
    if not isinstance(value, dict) or set(value) - {"doing", *fields}:
        raise ValueError("handoff 字段为 doing, decisions, tried, next_steps, unverified")
    card = {"doing": _text("doing", value.get("doing"), 1000)}
    for field in fields:
        default = [] if field == "unverified" else None
        card[field] = _strings(field, value.get(field, default), 12, 500)
    return card


def _evidence(values):
    if not isinstance(values, list) or len(values) > 12:
        raise ValueError("evidence 需要列表，最多 12 条")
    result = []
    for entry in values:
        if not isinstance(entry, dict) or set(entry) - {"kind", "text", "ref"}:
            raise ValueError("证据字段为 kind, text, ref")
        kind = entry.get("kind")
        if kind not in ("user_quote", "tool_result", "assistant_note", "inference"):
            raise ValueError("未知的证据类型")
        item = {"kind": kind, "text": _text("evidence.text", entry.get("text"), 4000)}
        if entry.get("ref") is not None:
            item["ref"] = _text("evidence.ref", entry["ref"], 2048)
        result.append(item)
    return result


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _fragments(topics, handoff, evidence):
    yield from topics
    if handoff:
        yield handoff["doing"]
        for field in ("decisions", "tried", "next_steps", "unverified"):
            yield from handoff[field]
    for item in evidence:
        yield item["text"]
        if "ref" in item:
            yield item["ref"]


def _metadata(row):
    return {
        "record_id": row["id"], "task": row["task"], "session": row["session"],
        "author": row["author"], "created": row["created"],
        "topics": json.loads(row["topics"]), "source_ref": row["source_ref"],
        "through": row["through"], "revision": row["revision"],
    }


class Store:
    def __init__(self, data_dir):
        root = Path(data_dir).expanduser()
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / "bridge.sqlite3"
        with closing(self._connect()) as conn, conn:
            conn.executescript(_SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(bindings)")}
            if "source_session_id" not in columns:
                conn.execute("ALTER TABLE bindings ADD COLUMN source_session_id TEXT")

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @staticmethod
    def _revision(conn, project, task):
        return conn.execute(
            "SELECT coalesce(max(revision),0) FROM records WHERE project=? AND task=?",
            (project, task),
        ).fetchone()[0]

    def save(
        self, project, task, session, *, topics, handoff=None, evidence=None, source_ref=None,
        through=None, expected_revision=None, author="unknown", request_id=None, shared_facts=None,
        verify_source=None, verify_binding=None,
    ):
        project, task, session, author = (
            _text(name, value) for name, value in
            (("project", project), ("task", task), ("session", session), ("author", author))
        )
        topics = _strings("topics", topics, 16, 240)
        evidence = _evidence([] if evidence is None else evidence)
        facts = _strings("shared_facts", [] if shared_facts is None else shared_facts, 8, 500)
        if not topics:
            raise ValueError("topics 至少需要一条话题")
        if handoff is not None:
            handoff = _card(handoff)
        if handoff is not None or expected_revision is not None:
            _number("expected_revision", expected_revision)
        if through is not None:
            _number("through", through)
        if source_ref is not None:
            source_ref = _text("source_ref", source_ref, 32767)
        fingerprint = None
        if request_id is not None:
            request_id = _text("request_id", request_id)
            payload = [task, session, author, topics, evidence, facts, handoff, source_ref,
                       through, expected_revision]
            fingerprint = hashlib.sha256(_json(payload).encode()).hexdigest()

        source_session_id = None
        if verify_source is not None and (source_ref is not None or through is not None):
            # Reading a compressed source may take time. Keep SQLite's write lock
            # free and recheck both replay and binding under the lock below.
            with closing(self._connect()) as conn:
                prior = self._replay(conn, project, request_id, fingerprint)
                if prior:
                    return prior
                bound = conn.execute(
                    "SELECT * FROM bindings WHERE project=? AND session=?", (project, session)
                ).fetchone()
                if bound and not verify_binding and source_ref and source_ref != bound["source_ref"]:
                    if not self._was_bound(conn, project, session, source_ref):
                        raise ValueError("此 project/session 已绑定其他来源，请核对会话")
                path = bound["source_ref"] if bound else source_ref
                if path is None:
                    raise ValueError("through 需要当前会话已绑定 source_ref")
            header = verify_binding(dict(bound), through) if bound and verify_binding else verify_source(path, through)
            if header is not None:
                source_session_id = _text("source_session_id", header)

        with closing(self._connect()) as conn, conn:
            # Reserve the write lock before inspecting the revision or idempotency key.
            conn.execute("BEGIN IMMEDIATE")
            prior = self._replay(conn, project, request_id, fingerprint)
            if prior:
                return prior
            revision = self._revision(conn, project, task)
            if expected_revision is not None and expected_revision != revision:
                raise ValueError(f"交接卡已更新，当前 revision={revision}。请重新 load 并合并改动")
            bound = conn.execute(
                "SELECT source_ref,source_session_id FROM bindings WHERE project=? AND session=?",
                (project, session),
            ).fetchone()
            if bound:
                if source_ref and bound["source_ref"] != source_ref and not self._was_bound(
                    conn, project, session, source_ref
                ):
                    raise ValueError("此 project/session 已绑定其他来源，请核对会话")
                source_ref = bound["source_ref"]
                if source_session_id is not None:
                    previous_id = bound["source_session_id"]
                    if previous_id is not None and previous_id != source_session_id:
                        raise ValueError("来源文件的会话标识已变化，请核对后重新绑定到新 session")
                    if previous_id is None:
                        conn.execute(
                            "UPDATE bindings SET source_session_id=? WHERE project=? AND session=?",
                            (source_session_id, project, session),
                        )
            elif source_ref:
                conn.execute(
                    "INSERT INTO bindings(project,session,source_ref,source_session_id) VALUES (?,?,?,?)",
                    (project, session, source_ref, source_session_id),
                )
            if through is not None:
                if not source_ref:
                    raise ValueError("through 需要当前会话已绑定 source_ref")
                previous = conn.execute(
                    "SELECT max(through) FROM records WHERE project=? AND session=? AND task=?",
                    (project, session, task),
                ).fetchone()[0]
                if previous is not None and through < previous:
                    raise ValueError(f"through 小于此前记录的 {previous}")
            record_revision = revision + 1 if handoff else None
            searchable = "\n".join(_fragments(topics, handoff, evidence)).casefold()
            cursor = conn.execute(
                """INSERT INTO records (project,task,session,author,created,topics,handoff,evidence,
                   source_ref,through,revision,searchable,request_id,fingerprint)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (project, task, session, author, datetime.now(timezone.utc).isoformat(),
                 _json(topics), _json(handoff) if handoff else None, _json(evidence),
                 source_ref, through, record_revision, searchable, request_id, fingerprint),
            )
            record_id = cursor.lastrowid
            conn.executemany(
                "INSERT OR IGNORE INTO shared_facts(record_id,fact,folded) VALUES(?,?,?)",
                [(record_id, fact, fact.casefold()) for fact in facts],
            )
            row = conn.execute("SELECT * FROM records WHERE id=?", (record_id,)).fetchone()
            return self._receipt(conn, row, replayed=False)

    def _replay(self, conn, project, request_id, fingerprint):
        if request_id is None:
            return None
        row = conn.execute(
            "SELECT * FROM records WHERE project=? AND request_id=?", (project, request_id)
        ).fetchone()
        if row is None:
            return None
        if row["fingerprint"] != fingerprint:
            raise ValueError("request_id 已被另一组参数使用")
        return self._receipt(conn, row, replayed=True)

    def _receipt(self, conn, row, *, replayed):
        # A retry must return the revision the caller actually observed. A newer
        # revision here could authorize overwriting a card the caller never read.
        revision = conn.execute(
            "SELECT coalesce(max(revision),0) FROM records WHERE project=? AND task=? AND id<=?",
            (row["project"], row["task"], row["id"]),
        ).fetchone()[0]
        return {
            "project": row["project"], "task": row["task"], "session": row["session"],
            "record_id": row["id"], "revision": revision,
            "record_revision": row["revision"], "replayed": replayed,
        }

    @staticmethod
    def _shared(conn, needle="", limit=5):
        rows = conn.execute(
            """SELECT f.fact,r.id AS record_id,r.project,r.task,r.session,r.author
               FROM shared_facts f JOIN records r ON f.record_id=r.id
               WHERE instr(f.folded,?)>0 ORDER BY f.id DESC LIMIT ?""", (needle, limit),
        )
        return [dict(row) for row in rows]

    def load(self, project, task=None):
        project = _text("project", project)
        if task is not None:
            task = _text("task", task)
        with closing(self._connect()) as conn:
            conn.execute("BEGIN")
            result = {"project": project, "task": task, "shared_facts": self._shared(conn)}
            if task is None:
                tasks = conn.execute(
                    """SELECT task,max(id) AS latest_record_id,coalesce(max(revision),0) AS revision
                       FROM records WHERE project=? GROUP BY task ORDER BY max(id) DESC LIMIT 51""",
                    (project,),
                ).fetchall()
                result.update(tasks=[dict(row) for row in tasks[:50]], more_tasks=len(tasks) > 50)
                return result
            card = conn.execute(
                """SELECT * FROM records WHERE project=? AND task=? AND revision IS NOT NULL
                   ORDER BY revision DESC LIMIT 1""", (project, task),
            ).fetchone()
            recent = conn.execute(
                "SELECT * FROM records WHERE project=? AND task=? ORDER BY id DESC LIMIT 9",
                (project, task),
            ).fetchall()
            # Two index seeks; older sessions outside recent_topics may have unbound history.
            other_sessions = False
            if card:
                other_sessions = bool(conn.execute(
                    """SELECT EXISTS(SELECT 1 FROM records WHERE project=?1 AND task=?2 AND session<?3)
                           OR EXISTS(SELECT 1 FROM records WHERE project=?1 AND task=?2 AND session>?3)""",
                    (project, task, card["session"]),
                ).fetchone()[0])
            result.update(
                revision=card["revision"] if card else 0,
                handoff=json.loads(card["handoff"]) if card else None,
                checkpoint=_metadata(card) if card else None,
                other_sessions=other_sessions,
                recent_topics=[_metadata(row) for row in recent[:8]], more_topics=len(recent) > 8,
            )
            return result

    def sources(self, project, task=None, session=None):
        clauses, params = self._scope(project, task, session)
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """WITH latest AS (
                     SELECT project,task,session,max(through) AS through,max(id) AS latest_record_id
                     FROM records WHERE """ + clauses + """ AND source_ref IS NOT NULL
                     GROUP BY project,task,session
                   )
                   SELECT latest.*, b.source_ref, b.source_session_id,
                          m.old_ref AS previous_source_ref, m.created AS relocated_at
                   FROM latest JOIN bindings b USING (project,session)
                   LEFT JOIN source_moves m ON m.id=(
                       SELECT max(id) FROM source_moves WHERE project=b.project AND session=b.session
                   )
                   ORDER BY latest_record_id DESC""", params,
            )
            return [dict(row) for row in rows]

    @staticmethod
    def _was_bound(conn, project, session, source_ref):
        return conn.execute(
            "SELECT 1 FROM source_moves WHERE project=? AND session=? AND old_ref=? LIMIT 1",
            (project, session, source_ref),
        ).fetchone() is not None

    def relocate_source(self, source, new_ref):
        """Update the live path and append its provenance atomically, without rewriting records."""
        project, session = source["project"], source["session"]
        old_ref, native_id = source["source_ref"], source["source_session_id"]
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            changed = conn.execute(
                """UPDATE bindings SET source_ref=? WHERE project=? AND session=?
                   AND source_ref=? AND source_session_id=?""",
                (new_ref, project, session, old_ref, native_id),
            ).rowcount
            if changed:
                conn.execute(
                    """INSERT INTO source_moves(project,session,old_ref,new_ref,native_id,created)
                       VALUES(?,?,?,?,?,?)""",
                    (project, session, old_ref, new_ref, native_id, datetime.now(timezone.utc).isoformat()),
                )
                return
            current = conn.execute(
                "SELECT source_ref,source_session_id FROM bindings WHERE project=? AND session=?",
                (project, session),
            ).fetchone()
            if not current or tuple(current) != (new_ref, native_id):
                raise ValueError("查找期间绑定已变化，请重新读取")

    @staticmethod
    def _scope(project, task, session):
        clauses, params = ["project=?"], [_text("project", project)]
        for field, value in (("task", task), ("session", session)):
            if value is not None:
                clauses.append(field + "=?")
                params.append(_text(field, value))
        return " AND ".join(clauses), params

    def find(self, project, query, task=None, session=None, limit=10, before_record_id=None):
        clauses, params = self._scope(project, task, session)
        query = _text("query", query, 500)
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit 应为 1 至 50")
        exact = re.fullmatch(r"#([1-9][0-9]{0,17})", query)
        if before_record_id is not None:
            if type(before_record_id) is not int or not 1 <= before_record_id <= 2**63 - 1:
                raise ValueError("before_record_id 应为有效的正整数记录号")
            if exact:
                raise ValueError("#记录号直接展开，请省略 before_record_id")
            clauses += " AND id<?"
            params.append(before_record_id)
        needle = query.casefold()
        if exact:
            clauses += " AND id=?"
            params.append(int(exact[1]))
        else:
            clauses += " AND instr(searchable,?)>0"
            params.append(needle)
        with closing(self._connect()) as conn:
            conn.execute("BEGIN")
            rows = conn.execute(
                "SELECT * FROM records WHERE " + clauses + " ORDER BY id DESC LIMIT ?",
                [*params, limit + 1],
            ).fetchall()
            matches = []
            for row in rows[:limit]:
                item = _metadata(row)
                card = json.loads(row["handoff"]) if row["handoff"] else None
                evidence = json.loads(row["evidence"])
                if exact:
                    item.update(handoff=card, evidence=evidence)
                else:
                    for fragment in _fragments(item["topics"], card, evidence):
                        start = fragment.casefold().find(needle)
                        if start >= 0:
                            item["excerpt"] = fragment[max(0, start - 80):start + len(query) + 180]
                            break
                matches.append(item)
            return {
                "matches": matches,
                "more": len(rows) > limit,
                "next_before_record_id": matches[-1]["record_id"] if len(rows) > limit else None,
                "shared_facts": [] if exact or session or task or before_record_id is not None
                                else self._shared(conn, needle, limit),
            }
