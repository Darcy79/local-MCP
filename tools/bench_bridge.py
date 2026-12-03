"""Measure local calls on synthetic transcripts; never open the production database."""

import argparse
from compression import zstd
import json
from pathlib import Path
from statistics import median
import sys
import tempfile
from time import perf_counter, process_time


def timed(call, repeats):
    wall, cpu = [], []
    for _ in range(repeats):
        start, used = perf_counter(), process_time()
        call()
        wall.append(1000 * (perf_counter() - start))
        cpu.append(1000 * (process_time() - used))
    return {"wall_median_ms": round(median(wall), 2), "cpu_median_ms": round(median(cpu), 2)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--implementation", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--rows", type=int, default=24000)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.rows < 1 or args.repeats < 1:
        parser.error("rows and repeats must be positive")
    sys.dont_write_bytecode = True
    implementation = args.implementation.resolve()
    sys.path.insert(0, str(implementation))
    if (implementation / "agent_bridge" / "__init__.py").is_file():
        from agent_bridge import service
    elif (implementation / "bridge_service.py").is_file():
        import bridge_service as service
    else:
        parser.error("--implementation must contain the Bridge service")
    if not Path(service.__file__).resolve().is_relative_to(implementation):
        parser.error("loaded service is outside the selected implementation")

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        raw = root / "session.jsonl"
        with raw.open("wb") as out:
            out.write(b'{"type":"session_meta","payload":{"id":"bench"}}\n')
            for i in range(args.rows):
                row = {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                           "content": f"{i:08d} " + "x" * 512}}
                out.write(json.dumps(row).encode() + b"\n")
        compressed = root / "session.jsonl.zst"
        compressed.write_bytes(zstd.compress(raw.read_bytes()))
        for path in (raw, compressed):
            store = service.Bridge(root / ("db" + path.suffix), [root])
            store.save("bench", "task", "s", topics=["topic"], source_ref=str(path),
                       through=args.rows + 1,
                       handoff={"doing": "bench", "decisions": [], "tried": [], "next_steps": []},
                       expected_revision=0)

            def search():
                after = pages = 0
                while True:
                    page = store.find("bench", "absent-keyword", task="task", session="s",
                                      after=after)["source_page"]
                    assert page["status"] == "available" and not page["records"]
                    pages += 1
                    if not page["has_more"]:
                        assert page["through"] == args.rows + 1
                        return pages
                    assert page["through"] > after
                    after = page["through"]

            def load_card():
                result = store.load("bench", "task")
                assert result["revision"] == 1 and result["source_checks"][0]["status"] == "available"

            def append_note():
                store.save("bench", "writes", "writer", topics=["milestone"])

            load_card()
            append_note()
            pages = search()
            print(json.dumps({"format": path.suffix, "rows": args.rows, "pages": pages,
                              "stored_bytes": path.stat().st_size, "repeats": args.repeats,
                              "warm_load": timed(load_card, args.repeats),
                              "append_note": timed(append_note, args.repeats),
                              "warm_full_miss": timed(search, args.repeats)}), flush=True)


if __name__ == "__main__":
    main()
