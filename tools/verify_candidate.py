"""Run the release rehearsal in temporary databases, without configuring desktop apps."""

import argparse
import asyncio
from compression import zstd
from contextlib import AsyncExitStack, asynccontextmanager, closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent_bridge.service import Bridge
from agent_bridge.snapshot import capture, verify


def interpreter(code):
    if code == ROOT:
        return sys.executable
    for relative in (".venv/Scripts/python.exe", ".venv/bin/python"):
        candidate = code / relative
        if candidate.is_file():
            return str(candidate)
    return sys.executable


@asynccontextmanager
async def client(code, author, data, sources, *, gemini_saved_only=False):
    args = [str(code / "bridge.py"), "--author", author, "--data-dir", str(data)]
    for source in sources:
        args += ["--source-root", str(source)]
    if gemini_saved_only:
        args.append("--gemini-saved-only")
    params = StdioServerParameters(command=interpreter(code), args=args, cwd=str(data.parent),
                                   env={"PYTHONDONTWRITEBYTECODE": "1"})
    async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as session:
        await session.initialize()
        yield session


async def call(client_session, name, **args):
    result = await client_session.call_tool(name, args)
    assert not result.isError, result.content
    return result.structuredContent


async def check_competing_writes(codex, dsh):
    task = {"project": "example", "task": "concurrency"}
    params = dict(**task, topics=["决定"], handoff={"doing": "协作", "decisions": [],
                  "tried": [], "next_steps": [], "unverified": []}, expected_revision=0)
    sessions = [codex, dsh]
    args = [dict(**params, session=name, request_id=name) for name in ("codex-try", "dsh-try")]
    results = await asyncio.gather(*(client.call_tool("save", fields)
                                     for client, fields in zip(sessions, args)))
    assert sorted(bool(r.isError) for r in results) == [False, True]
    winner = next(i for i, result in enumerate(results) if not result.isError)
    replay = await call(sessions[winner], "save", **args[winner])
    assert replay["replayed"] and replay["record_id"] == results[winner].structuredContent["record_id"]
    view = await call(sessions[1 - winner], "load", **task)
    assert view["revision"] == 1 and len(view["recent_topics"]) == 1


async def check_title_reading(codex, dsh, dsh_root, codex_root, data):
    title = "导入复核会议"
    dsh_id = "00000000-0000-4000-8000-000000000001"
    codex_id = "00000000-0000-4000-8000-000000000002"
    dsh_message = "本次抽查两行样本"
    codex_message = "第二次抽查改为三行"
    directory = dsh_root / "demo" / dsh_id
    directory.mkdir(parents=True)
    rows = [
        {"type": "session", "version": 4, "id": dsh_id},
        {"type": "turn/start", "data": {}},
        {"type": "session/title", "data": {"title": title, "source": {"kind": "user"}, "messageSeqs": []}},
        {"type": "user/message", "data": {"content": dsh_message}},
    ]
    with zstd.open(directory / "session.v4.jsonl.zstd", "wt", encoding="utf-8") as out:
        for row in rows:
            out.write(json.dumps(row, ensure_ascii=False) + "\n")

    counts = "SELECT (SELECT count(*) FROM records), (SELECT count(*) FROM bindings)"
    with closing(sqlite3.connect(data / "bridge.sqlite3")) as db:
        before = db.execute(counts).fetchone()
        only = await call(codex, "read_chat", title=title)
        assert only["status"] == "found" and only["source_page"]["source_session"] == dsh_id
        record = only["source_page"]["records"][0]
        assert (record["line"], record["role"], record["text"]) == (4, "user", dsh_message)

        path = codex_root / "sessions" / f"rollout-2025-01-01T00-00-00-{codex_id}.jsonl"
        rows = [
            {"type": "session_meta", "payload": {"id": codex_id}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": codex_message}},
        ]
        path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
        index_row = {"id": codex_id, "thread_name": title, "updated_at": "2025-01-01T00:00:00Z"}
        (codex_root / "session_index.jsonl").write_text(json.dumps(index_row) + "\n", encoding="utf-8")
        duplicate = await call(codex, "read_chat", title=title)
        assert duplicate["status"] == "ambiguous" and "source_page" not in duplicate
        response_text = json.dumps(duplicate, ensure_ascii=False)
        assert dsh_message not in response_text and codex_message not in response_text
        choices = {(c["harness"], c["session_id"]) for c in duplicate["candidates"]}
        assert choices == {("codex", codex_id), ("dsh", dsh_id)}
        selected = await call(dsh, "read_chat", title=title, harness="codex", session_id=codex_id)
        assert selected["status"] == "found" and selected["source_page"]["source_session"] == codex_id
        record = selected["source_page"]["records"][0]
        assert (record["line"], record["role"], record["text"]) == (2, "user", codex_message)
        assert db.execute(counts).fetchone() == before


async def check_gemini_reading(codex, dsh, data):
    title, native = "界面评审样本", "a12345"
    prompt = "检查图例间距"
    keyword = "等宽数字"
    answer = "保持刻度对齐。" * 240 + keyword
    payload = {"format": "gemini-chat-v1", "scope": "loaded_messages",
               "title": title, "session_id": native,
               "messages": [{"role": "user", "text": prompt}, {"role": "assistant", "text": answer}]}
    directory = data / "gemini-chats"
    directory.mkdir(exist_ok=True)
    (directory / f"{native}.gemini.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    params = {"harness": "gemini", "title": title, "limit": 1}
    assert (await call(codex, "read_chat", title=title))["status"] == "not_found"
    first = await call(codex, "read_chat", **params)
    assert first["status"] == "found" and first["chat"]["session_id"] == native
    page = first["source_page"]
    assert page["has_more"] and page["source_session"] == native
    assert (page["origin"], page["scope"]) == ("saved_copy", "loaded_messages")
    user, = page["records"]
    assert (user["role"], user["text"]) == ("user", prompt)

    parts = []
    for _ in range((len(answer) + 1199) // 1200):
        cursor = page["through"]
        selected = await call(dsh, "read_chat", **params, session_id=native, after=cursor)
        page = selected["source_page"]
        assert page["through"] > cursor
        record, = page["records"]
        assert record["role"] == "assistant" and 0 < len(record["text"]) <= 1200
        parts.append(record["text"])
    assert not page["has_more"] and "".join(parts) == answer
    match = await call(codex, "read_chat", **params, query=keyword)
    record, = match["source_page"]["records"]
    assert record["role"] == "assistant" and keyword in record["text"]
    missing = await call(codex, "read_chat", harness="gemini", title=title + "（无副本）")
    assert missing["status"] == "not_found" and "source_page" not in missing


async def rehearse(temp, baseline):
    codex_root = temp / ".codex"
    active, archive = codex_root / "sessions", codex_root / "archived_sessions"
    dsh_root = temp / ".dsh" / "sessions"
    active.mkdir(parents=True)
    archive.mkdir()
    dsh_root.mkdir(parents=True)
    roots = [active, archive, dsh_root]
    data = temp / "data"
    target = {"project": "example", "task": "review"}
    label = "old-window"
    path = active / "rollout-release-example.jsonl"
    header = {"type": "session_meta", "payload": {"id": "release-example"}}
    message = {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                     "content": "保留原因码"}}
    path.write_text("\n".join(json.dumps(i) for i in [header, message]) + "\n", encoding="utf-8")
    card = {"doing": "核对样本", "decisions": [], "tried": [], "unverified": [], "next_steps": []}
    async with client(baseline or ROOT, "codex", data, roots) as first:
        res = await call(first, "save", **target, session=label, topics=["初次交接"],
                         handoff=card, through=2, source_ref=str(path), expected_revision=0)
        assert res["revision"] == 1
    with closing(sqlite3.connect(data / "bridge.sqlite3")) as src:
        with closing(sqlite3.connect(temp / "before.sqlite3")) as dst:
            src.backup(dst)
    relocated = archive / path.name
    path.rename(relocated)
    async with AsyncExitStack() as stack:
        codex = await stack.enter_async_context(client(ROOT, "codex", data, roots, gemini_saved_only=True))
        dsh = await stack.enter_async_context(client(ROOT, "dsh", data, roots, gemini_saved_only=True))
        await check_competing_writes(codex, dsh)
        assert {t.name for t in (await dsh.list_tools()).tools} == {"save", "find", "load", "read_chat"}
        await check_title_reading(codex, dsh, dsh_root, codex_root, data)
        await check_gemini_reading(codex, dsh, data)
        state = await call(dsh, "load", **target)
        assert state["handoff"] == card and state["source_checks"][0]["status"] == "available"
        hit = await call(dsh, "find", **target, session=label, query="原因码")
        assert hit["source_page"]["records"][0]["line"] == 2
        await call(dsh, "save", **target, session="review-window", topics=["复核完成"])
        state = await call(codex, "load", **target)
        assert state["freshness"]["status"] == "review_needed"
        assert state["recent_topics"][0]["author"] == "dsh"
        await call(codex, "save", **target, session=label, topics=["复核已阅"])
        first_page = await call(dsh, "find", **target, query="复核", limit=1)
        assert first_page["more"] and first_page["matches"][0]["author"] == "codex"
        next_page = await call(dsh, "find", **target, query="复核", limit=1,
                               before_record_id=first_page["next_before_record_id"])
        assert not next_page["more"] and next_page["matches"][0]["author"] == "dsh"
        m = capture(Bridge(data, roots), "example", "review", label)
        relocated.unlink()
        verify(data, m["snapshot_id"])
        hit = await call(codex, "find", **target, session=label, snapshot_id=m["snapshot_id"],
                         query="原因码")
        assert hit["source_page"]["status"] == "snapshot" and hit["source_page"]["records"][0]["line"] == 2
    # Restore a pre-upgrade backup into a fresh database and open with the original program.
    rollback = temp / "rollback"
    rollback.mkdir()
    (temp / "before.sqlite3").replace(rollback / "bridge.sqlite3")
    async with client(baseline or ROOT, "codex", rollback, roots) as session:
        state = await call(session, "load", **target)
        assert state["revision"] == 1 and state["handoff"] == card


def benchmark(code, repeats):
    command = [interpreter(code), str(ROOT / "tools" / "bench_bridge.py"),
               "--implementation", str(code), "--repeats", str(repeats)]
    output = subprocess.check_output(command, text=True, env={**os.environ, "PYTHONUTF8": "1"})
    return {r["format"]: r for r in map(json.loads, output.splitlines())}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--baseline", type=Path, help="旧版本的源码或稳定版目录，只运行程序，另用临时库")
    p.add_argument("--perf", action="store_true", help="增加相同夹具的性能对照")
    p.add_argument("--repeats", type=int, default=5)
    args = p.parse_args()
    if args.repeats < 1:
        p.error("--repeats must be positive")
    baseline = args.baseline.resolve() if args.baseline else None
    if baseline and not (baseline / "bridge.py").is_file():
        p.error("baseline requires bridge.py")
    if baseline == ROOT:
        p.error("use a separate checkout of the previous release for --baseline")
    if not __debug__ or os.environ.get("PYTHONOPTIMIZE"):
        p.error("run without Python assertion optimization")
    subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", ".", "-v"],
                   cwd=ROOT, check=True)
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(asyncio.wait_for(rehearse(Path(tmp), baseline), timeout=120))
    print("PASS: stdio exchange, unbound chat title lookup, offline Gemini transcript paging, "
          "archive lookup, stale-card signal, "
          "snapshot lookup and backup restore", flush=True)
    if baseline:
        print(f"Compatibility baseline: {baseline} (Python: {interpreter(baseline)})", flush=True)
    else:
        print("Candidate-only rehearsal. Cross-version compatibility and performance comparison require --baseline.", flush=True)
    if args.perf:
        reference = benchmark(baseline, args.repeats) if baseline else {}
        current = benchmark(ROOT, args.repeats)
        print(json.dumps({"baseline": reference, "candidate": current}, indent=2))
        for fmt, old in reference.items():
            for key, allowance in (("warm_load", 3), ("append_note", 3), ("warm_full_miss", 30)):
                budget = old[key]["wall_median_ms"] * 1.25 + allowance
                if current[fmt][key]["wall_median_ms"] > budget:
                    raise SystemExit(f"Performance review required: {fmt} {key} exceeded {budget:.2f} ms")
    print("PASS: candidate rehearsal complete")


if __name__ == "__main__":
    main()
