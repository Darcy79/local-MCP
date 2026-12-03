"""Explicit, portable snapshots. Normal saves and loads never copy a transcript."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

from bridge_source import read_source, source_identity
from bridge_store import existing_data_dir


_SUFFIXES = (".jsonl.zstd", ".jsonl.zst", ".jsonl")


def _snapshot_id(project, task, session, digest):
    encoded = json.dumps([project, task, session, digest], ensure_ascii=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def _open_manifest(data_dir, snapshot_id):
    if not isinstance(snapshot_id, str) or not re.fullmatch(r"[0-9a-f]{64}", snapshot_id):
        raise ValueError("快照编号应为 64 位十六进制字符串")
    root = (Path(data_dir) / "snapshots").resolve()
    folder = root / snapshot_id
    index = folder / "manifest.json"
    if folder.resolve() != folder or index.resolve() != index:
        raise ValueError("快照路径指向其他位置")
    m = json.loads(index.read_text(encoding="utf-8"))
    if m["version"] != 1 or m["file"] not in {"source" + ext for ext in _SUFFIXES}:
        raise ValueError("不支持的快照清单")
    if (m["snapshot_id"] != snapshot_id
            or _snapshot_id(m["project"], m["task"], m["session"], m["sha256"]) != snapshot_id):
        raise ValueError("快照编号与清单不一致")
    path = folder / m["file"]
    if path.resolve() != path or path.stat().st_size != m["bytes"]:
        raise ValueError("快照文件位置或大小已变化")
    return m, path


def verify(data_dir, snapshot_id):
    m, path = _open_manifest(data_dir, snapshot_id)
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != m["sha256"]:
            raise ValueError("快照 SHA-256 校验失败")
    return m


def capture(bridge, project, task, session, *, max_bytes=None):
    sources = bridge.store.sources(project, task=task, session=session)
    if not sources:
        raise ValueError("此任务和会话尚未绑定来源")
    bound = sources[0]
    if not bound["source_session_id"]:
        raise ValueError("旧绑定缺少原生会话标识，请先核实来源并重新保存绑定")
    page = bridge._page(bound, after=0, query=None, limit=1)
    if page["status"] != "available":
        raise ValueError(page.get("detail", "来源不可读"))
    path = bridge._source_path(page["source_ref"])
    native = page["source_session"]
    if not native:
        raise ValueError("原文缺少原生会话标识")
    suffix = next(ext for ext in _SUFFIXES if path.name.lower().endswith(ext))
    data_dir = bridge.store.path.parent
    root = data_dir / "snapshots"
    root.mkdir(exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".capturing-", dir=root))
    try:
        payload = tmp / ("source" + suffix)
        digest = hashlib.sha256()
        with path.open("rb") as src, payload.open("xb") as dst:
            initial = os.fstat(src.fileno())
            if max_bytes is not None and initial.st_size > max_bytes:
                raise ValueError("原文超过本次快照容量上限")
            if initial.st_size > shutil.disk_usage(root).free:
                raise ValueError("快照目录空间不足")
            remaining = initial.st_size
            while remaining:
                chunk = src.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise ValueError("原文在复制期间被截断，请重试")
                dst.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
            dst.flush()
            os.fsync(dst.fileno())
            current = path.stat()
            if (not os.path.samestat(initial, current) or initial.st_size != current.st_size
                    or initial.st_mtime_ns != current.st_mtime_ns):
                raise ValueError("原文在复制期间有变化，请重试")
        if source_identity(payload)[0] != native:
            raise ValueError("复制件的会话标识不匹配")
        snapshot_id = _snapshot_id(project, task, session, digest.hexdigest())
        m = {"version": 1, "snapshot_id": snapshot_id, "project": project, "task": task,
             "session": session, "source_session": native, "source_ref": str(path),
             "created": datetime.now(timezone.utc).isoformat(), "file": payload.name,
             "bytes": initial.st_size, "sha256": digest.hexdigest(),
             "saved_through": bound["through"], "latest_record_id": bound["latest_record_id"]}
        with (tmp / "manifest.json").open("x", encoding="utf-8") as index:
            json.dump(m, index, ensure_ascii=False, indent=2)
            index.flush()
            os.fsync(index.fileno())
        final = root / snapshot_id
        try:
            tmp.rename(final)
        except OSError:
            if not final.is_dir():
                raise
            return verify(data_dir, snapshot_id)
        return m
    finally:
        if tmp.exists():
            shutil.rmtree(tmp)


def read_snapshot(data_dir, snapshot_id, *, project, task, session, query, after, limit):
    m, path = _open_manifest(data_dir, snapshot_id)
    if (m["project"], m["task"], m["session"]) != (project, task, session):
        raise ValueError("快照与指定的项目、任务或会话不匹配")
    page = read_source(path, query=query or None, after=after, limit=limit,
                       expected_session=m["source_session"])
    return {**page, "status": "snapshot", "snapshot_id": snapshot_id, "captured_at": m["created"],
            "integrity_check": "size_and_session_id",
            "session": session, "source_ref": m["source_ref"]}


def main():
    p = argparse.ArgumentParser(description="为明确选定的已绑定会话创建或验证本地原文快照")
    existing = existing_data_dir()
    p.add_argument("--data-dir", type=Path, default=existing, required=existing is None,
                   help="服务使用的数据目录。省略时复用程序旁已有的 data/bridge.sqlite3")
    sub = p.add_subparsers(dest="action", required=True)
    create = sub.add_parser("capture")
    for key in ("project", "task", "session"):
        create.add_argument(key)
    create.add_argument("--max-bytes", type=int, help="本次快照允许复制的最大原文件字节数")
    create.add_argument("--source-root", type=Path, action="append")
    sub.add_parser("verify").add_argument("snapshot_id")
    args = p.parse_args()
    try:
        if args.action == "capture":
            from bridge_service import Bridge
            m = capture(Bridge(args.data_dir, args.source_root), args.project, args.task,
                        args.session, max_bytes=args.max_bytes)
        else:
            m = verify(args.data_dir, args.snapshot_id)
    except (OSError, ValueError, KeyError) as exc:
        p.exit(1, f"快照操作失败：{exc}\n")
    print(json.dumps(m, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
