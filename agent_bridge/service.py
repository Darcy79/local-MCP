"""Connect task records to explicitly bound, local conversation sources."""

from functools import cached_property
from pathlib import Path
from threading import Lock

from .locator import LocationError, SourceLocator
from .source import SourceIdentityChanged, read_source, source_identity
from .store import Store
from .titles import TitleLookupError, norm_title


def _card_source_state(card, check):
    if not card["source_ref"]:
        return "unbound"
    if check is None:
        return "not_checked"
    if check["status"] != "available":
        return "unavailable"
    if not check["identity_known"]:
        return "unknown_identity"
    if card["through"] is None:
        return "unknown_cursor"
    if check["saved_through"] > card["through"]:
        return "cursor_advanced"
    if check["first_unread_line"] is not None:
        return "unread_entries"
    if (check["has_more"] or check["incomplete_tail"]
            or check["invalid_lines"] or check["oversized_lines"]):
        return "incomplete_check"
    return "no_new_visible_entries"


def _handoff_freshness(result, checks):
    card = result["checkpoint"]
    latest = result["recent_topics"][0]["record_id"] if result["recent_topics"] else None
    view = {"status": "no_handoff", "ledger": "no_handoff", "card_source": "no_handoff",
            "latest_record_id": latest}
    if card is None:
        return view
    own = next((item for item in checks if item["session"] == card["session"]), None)
    source_state = _card_source_state(card, own)
    newer = latest > card["record_id"]
    if newer or source_state in ("cursor_advanced", "unread_entries"):
        status = "review_needed"
    elif source_state == "no_new_visible_entries" and not result["other_sessions"]:
        status = "no_new_activity_observed"
    else:
        status = "unknown"
    view.update(
        status=status, ledger="records_after_card" if newer else "card_is_latest_record",
        card_source=source_state, card_session=card["session"], card_through=card["through"],
        latest_saved_through=own["saved_through"] if own and own["cursor_known"] else None,
        other_sessions=result["other_sessions"],
    )
    return view


class Bridge:
    def __init__(self, data_dir, source_roots=None, *, gemini_roots=None, gemini_saved_only=False):
        home = Path.home()
        if source_roots is None:
            source_roots = [
                home / ".codex" / "sessions",
                home / ".codex" / "archived_sessions",
                home / ".dsh" / "sessions",
            ]
        self.source_roots = tuple(Path(root).expanduser().resolve() for root in source_roots)
        self.locator = SourceLocator(self.source_roots, self._source_path)
        self.store = Store(data_dir)
        self.gemini_roots = tuple(Path(root).expanduser().resolve() for root in (gemini_roots or ()))
        self.gemini_saved_only = gemini_saved_only
        self._check_cache = {}
        self._check_lock = Lock()

    def _source_path(self, source_ref):
        path = Path(source_ref)
        if not path.is_absolute() or path.drive.startswith("\\\\"):
            raise ValueError("来源必须是本机绝对路径")
        path = path.resolve()
        if path.drive.startswith("\\\\") or not any(
            path.is_relative_to(root) for root in self.source_roots
        ):
            raise ValueError("来源超出配置的会话目录")
        if not path.name.lower().endswith((".jsonl", ".jsonl.zstd", ".jsonl.zst")):
            raise ValueError("来源需要是受支持的会话 JSONL 或 JSONL.ZSTD 文件")
        return path

    @cached_property
    def _title_catalogs(self):
        from .codex_titles import CodexTitles
        from .dsh_titles import DshTitles
        return {"codex": CodexTitles(self.source_roots), "dsh": DshTitles(self.source_roots)}

    @cached_property
    def _gemini_titles(self):
        from .gemini_titles import GeminiTitles
        return GeminiTitles(self.store.path.parent, roots=self.gemini_roots, saved_only=self.gemini_saved_only)

    def read_chat(self, title, *, harness=None, session_id=None, query="", after=0, limit=10,
                  candidate_offset=0, keep_copy=False):
        if not isinstance(title, str) or not norm_title(title) or len(title) > 2000:
            raise ValueError("请提供完整侧边栏标题，最多 2000 字符")
        if harness not in (None, "codex", "dsh", "gemini"):
            raise ValueError("不支持的聊天客户端")
        if type(keep_copy) is not bool or (keep_copy and harness != "gemini"):
            raise ValueError("keep_copy 仅适用于明确选择 Gemini 的读取")
        if session_id is not None and (not isinstance(session_id, str) or not 1 <= len(session_id) <= 256):
            raise ValueError("session_id 应为候选列表中的原生会话 ID")
        if not isinstance(query, str) or len(query) > 2000:
            raise ValueError("query 最多 2000 字符")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit 需要在 1 到 50 之间")
        if any(type(n) is not int or n < 0 for n in (after, candidate_offset)):
            raise ValueError("after 和 candidate_offset 需要为非负整数")

        matches = []
        errors = {}
        catalogs = {"gemini": self._gemini_titles} if harness == "gemini" else self._title_catalogs
        for name, catalog in catalogs.items():
            if harness is not None and name != harness:
                continue
            try:
                matches.extend(chat for chat in catalog.lookup(title)
                               if session_id is None or chat.session_id == session_id)
            except TitleLookupError as exc:
                errors[name] = str(exc)
        if errors:
            return {"status": "incomplete", "errors": errors}
        if not matches:
            if harness == "gemini":
                hint = ("请核对已保存副本的标题或会话标识。" if self.gemini_saved_only else
                        "请在 Gemini 桌面端打开目标对话，或使用已保存副本的标题。")
                return {"status": "not_found", "hint": hint}
            return {"status": "not_found"}
        if len(matches) > 1:
            if len({(chat.harness, chat.session_id) for chat in matches}) == 1:
                return {"status": "unavailable", "reason": "duplicate_native_id"}
            matches.sort(key=lambda chat: (chat.harness, chat.session_id))
            end = candidate_offset + 20
            return {"status": "ambiguous", "candidate_count": len(matches),
                    "candidates": [chat.metadata() for chat in matches[candidate_offset:end]],
                    "next_candidate_offset": end if end < len(matches) else None}

        return self._read_title_match(matches[0], query=query, after=after, limit=limit, keep_copy=keep_copy)

    def _read_title_match(self, chat, *, query, after, limit, keep_copy):
        result = {"chat": chat.metadata()}

        def read(path):
            path = self._source_path(path)
            if chat.roots and not any(path.is_relative_to(root) for root in chat.roots):
                raise ValueError("来源超出此标题索引对应的会话目录")
            return read_source(path, after=after, query=query or None, limit=limit,
                               expected_session=chat.session_id,
                               expected_format={"codex": "codex", "dsh": "dsh-v4"}[chat.harness])

        try:
            if chat.harness == "gemini":
                page = self._gemini_titles.read(chat, query=query, after=after, limit=limit,
                                               keep_copy=keep_copy)
                return {**result, "status": "found", "source_page": page}
            if chat.path is not None:
                try:
                    return {**result, "status": "found", "source_page": read(chat.path)}
                except (FileNotFoundError, SourceIdentityChanged):
                    pass  # An indexed path can be stale after an archive or move.
            if chat.harness != "codex":
                return {**result, "status": "unavailable", "reason": "source_changed"}
            page = read(self._title_catalogs["codex"].locate(chat))
        except LocationError as exc:
            return {**result, "status": "unavailable", "reason": exc.reason}
        except OSError:
            return {**result, "status": "unavailable", "reason": "source_unreadable"}
        except ValueError as exc:
            return {**result, "status": "unavailable", "detail": str(exc)}
        return {**result, "status": "found", "source_page": page}

    def save(self, project, task, session, *, topics, handoff=None, evidence=None,
             source_ref=None, through=None, expected_revision=None, author="unknown",
             request_id=None, shared_facts=None):
        if source_ref is not None:
            source_ref = str(self._source_path(source_ref))
        return self.store.save(
            project, task, session, topics=topics, handoff=handoff, evidence=evidence,
            source_ref=source_ref, through=through, expected_revision=expected_revision,
            author=author, request_id=request_id, shared_facts=shared_facts,
            verify_source=self._verify_source,
            verify_binding=lambda bound, cursor: self._verify_source(bound["source_ref"], cursor, bound),
        )

    def _verify_source(self, source_ref, through, bound=None):
        def verify(path, expected):
            if through is None or through <= 1:
                native_id, _ = source_identity(path)
                if expected and native_id != expected:
                    raise SourceIdentityChanged("此路径的会话标识已变化")
            else:
                page = read_source(path, after=through, limit=1, expected_session=expected)
                native_id = page["source_session"]
                if not isinstance(native_id, str) or not native_id.strip():
                    raise ValueError("来源文件的会话标识缺失")
            return native_id

        try:
            if bound is None:
                return verify(self._source_path(source_ref), None)
            native_id, _ = self._read_bound(bound, verify)
            return native_id
        except (ValueError, OSError) as exc:
            raise ValueError(f"无法确认会话来源及交接行号：{exc}") from exc

    def _read_bound(self, source, read):
        path = self._source_path(source["source_ref"])
        native_id = source.get("source_session_id")
        try:
            return read(path, native_id), path
        except (FileNotFoundError, SourceIdentityChanged):
            if not native_id:
                raise LocationError("missing_identity", "缺少历史会话 ID，无法核对迁移后的文件")
        found = self._source_path(self.locator.locate(native_id))
        result = read(found, native_id)
        if found != path:
            self.store.relocate_source(source, str(found))
        return result, found

    def _page(self, source, *, after, query, limit):
        page = {"session": source["session"], "source_ref": source["source_ref"]}
        if source.get("relocated_at"):
            page.update(previous_source_ref=source["previous_source_ref"], relocated_at=source["relocated_at"])
        def read(path, native_id):
            return read_source(path, after=after, query=query, limit=limit, expected_session=native_id)

        try:
            result, found = self._read_bound(source, read)
            if str(found) != source["source_ref"]:
                page.update(source_ref=str(found), previous_source_ref=source["source_ref"])
                page.pop("relocated_at", None)
                page["source_relocation"] = {"from_ref": source["source_ref"], "to_ref": str(found),
                                             "verified_by": "native_session_id"}
        except LocationError as exc:
            return {**page, "status": "unavailable", "reason": exc.reason, "detail": str(exc)}
        except (ValueError, OSError) as exc:
            return {**page, "status": "unavailable", "detail": str(exc)}
        return {**page, **result, "status": "available"}

    def _source_check(self, source):
        after = source.get("through") or 0
        # Cache only status/line metadata, scoped to this instance and binding.
        try:
            path = self._source_path(source["source_ref"])
            st = path.stat()
            signature = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            key = (source.get("project"), source["session"], str(path), source.get("source_session_id"),
                   source.get("through"), signature)
            with self._check_lock:
                previous = self._check_cache.get(key)
            if st.st_ino and previous is not None:
                return {**previous, "probe": "unchanged_file_metadata"}
        except (ValueError, OSError):
            key = None

        page = self._page(source, after=after, query=None, limit=1)
        records = page.pop("records", [])
        page["saved_through"] = after
        page["cursor_known"] = source.get("through") is not None
        page["identity_known"] = bool(source.get("source_session_id"))
        page["first_unread_line"] = records[0]["line"] if records else None
        page["probe"] = "source_read"
        if (key is not None and st.st_ino and page["status"] == "available"
                and page["source_ref"] == source["source_ref"]):
            with self._check_lock:
                if len(self._check_cache) >= 32:
                    self._check_cache.clear()
                self._check_cache[key] = page.copy()
        return page

    def load(self, project, task=None):
        result = self.store.load(project, task)
        if task is not None:
            bindings = self.store.sources(project, task=task)
            # Opening a task should not dump raw transcript content into a client.
            # Only check whether the bound source has activity beyond the checkpoint.
            checks = [self._source_check(source) for source in bindings[:3]]
            result["source_checks"] = checks
            result["additional_sources"] = max(0, len(bindings) - len(checks))
            result["freshness"] = _handoff_freshness(result, checks)
        return result

    def find(self, project, query, task=None, session=None, limit=10, after=0, snapshot_id=None,
             before_record_id=None):
        if before_record_id is not None:
            if snapshot_id is not None or type(after) is not int or after != 0:
                raise ValueError("台账续页请仅使用 before_record_id，原文续页使用 after")
            return self.store.find(project, query, task=task, session=session, limit=limit,
                                   before_record_id=before_record_id)
        if snapshot_id is not None:
            from .snapshot import read_snapshot
            if not task or not session or type(limit) is not int or not 1 <= limit <= 50:
                raise ValueError("读取快照需要指定任务、会话及 1 到 50 的 limit")
            page = read_snapshot(self.store.path.parent, snapshot_id, project=project,
                                 task=task, session=session, query=query, after=after, limit=limit)
            return {"matches": [], "shared_facts": [], "source_page": page}
        if type(after) is not int or after < 0:
            raise ValueError("after 必须为非负整数")
        if not session and (after or not query.strip()):
            raise ValueError("按行翻阅原文需要指定 session")
        if not query.strip() and session:
            if type(limit) is not int or not 1 <= limit <= 50:
                raise ValueError("limit 应在 1 到 50 之间")
            result = {"matches": [], "shared_facts": []}
        else:
            result = self.store.find(project, query, task=task, session=session, limit=limit)
        if session and not (query.startswith("#") and query[1:].isdigit()):
            sources = self.store.sources(project, task=task, session=session)
            if sources:
                result["source_page"] = self._page(
                    sources[0], after=after, query=query.strip() or None, limit=limit,
                )
            else:
                result["source_page"] = {"status": "unbound", "session": session}
        return result
