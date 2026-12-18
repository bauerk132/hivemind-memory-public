"""Hivemind engine: one shared store that every agent reads and writes through."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .changes import revision_events
from .chunking import chunk_markdown
from .config import MEMORY_TYPES, Config, load_config
from .embed import get_embedder
from .errors import ConflictError, HivemindError, NotFound, PermissionDenied
from .index import Index
from .journal import defer_log, intend, intend_delete, recover, write_transaction
from .llm import LLM
from .redact import redact
from .retrieve import hybrid_search
from .safety import UNTRUSTED_BANNER, instruction_flags
from .store import PROTECTED_HANDOFF_STATES, Doc, atomic_write, parse_markdown, read_doc, render_markdown
from .pathio import io_path, display_path
from .outbound import models_allowed, scrub
from .util import (
    estimate_tokens,
    first_heading,
    new_id,
    norm_agent,
    norm_project,
    now_iso,
    section,
    sha256,
    slugify,
    to_iso,
    truncate,
    zone,
)

# Handoff lifecycle mirrors A2A task states so ADK/A2A agents map 1:1.
HANDOFF_STATES = ("submitted", "working", "input-required", "completed", "canceled", "rejected")
OPEN_STATES = ("submitted", "working", "input-required")
TRANSITIONS = {
    "submitted": {"working", "canceled", "rejected"},
    "working": {"input-required", "completed", "canceled", "submitted"},
    "input-required": {"working", "canceled", "submitted"},
    "completed": set(),
    "canceled": {"submitted"},
    "rejected": {"submitted"},
}
NOTION_STATUS = {
    "submitted": "Planned", "working": "In progress", "input-required": "Blocked",
    "completed": "Completed", "canceled": "Needs verification", "rejected": "Needs verification",
}
PRIORITIES = ("P1", "P2", "P3", "P4")
PIN_REASONS = {"summary": "active project summary", "preferences": "standing preference",
               "handoffs": "visible open handoff"}
MAX_BODY = 20000
HANDOFF_FIELDS = (
    ("goal", "Goal"), ("context", "Context"), ("done", "Done so far"), ("stopped_at", "Stopped at"),
    ("next_step", "Next step"), ("acceptance", "Acceptance criteria"),
)


def _clean(meta: dict) -> dict:
    return {k: v for k, v in meta.items() if v not in (None, "", []) or k in ("tags",)}


def _agent_matches(target: str | None, agent: str) -> bool:
    """A handoff to 'claude' is visible to claude-primary and claude-secondary; 'any' to everyone."""
    t = norm_agent(target or "any")
    return t in ("any", agent) or agent.startswith(t + "-") or agent.startswith(t + ":")


def _deadline(value):
    """Accept an explicitly zoned ISO timestamp and preserve its UTC instant."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            raise HivemindError("Deadline must be an ISO timestamp with a timezone.") from None
    else:
        raise HivemindError("Deadline must be an ISO timestamp with a timezone.")
    try:
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise HivemindError("Deadline must include a timezone offset.")
        return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError):
        raise HivemindError("Deadline is outside the supported UTC range.") from None


def _reminder(deadline, status):
    if status not in OPEN_STATES or deadline is None:
        return None
    try:
        instant = datetime.fromisoformat(_deadline(deadline).replace("Z", "+00:00"))
    except HivemindError:
        return "invalid"
    remaining = instant - datetime.now(timezone.utc)
    if remaining.total_seconds() <= 0:
        return "overdue"
    return "due" if remaining <= timedelta(hours=24) else None


class Hivemind:
    def __init__(self, config: Config | None = None, *, embedder=None, llm=None, auto_sync: bool = True):
        self.cfg = config or load_config()
        for d in (self.cfg.memory_dir, self.cfg.handoff_dir, self.cfg.inbox_dir, self.cfg.proposals_dir,
                  self.cfg.log_path.parent):
            io_path(d).mkdir(parents=True, exist_ok=True)
        self.index = Index(self.cfg.db_path)
        # Restore interrupted Markdown mutations before any sync can index them.
        if not auto_sync:
            with self.index.transaction():
                recover(self.cfg, self.index)
        if embedder is None and (self.cfg.embedder or '').lower() in {'openai', 'voyage', 'ollama'} and not models_allowed(self.cfg, None):
            from .embed import HashEmbedder
            self.embedder = HashEmbedder()
            self.embedder.policy_fallback_from = self.cfg.embedder
        else:
            self.embedder = embedder or get_embedder(self.cfg)
        self.llm = llm or LLM(self.cfg)
        self._last_sync = 0.0
        if auto_sync:
            self.sync()

    # ================================================================ helpers
    def _agent(self, agent: str | None) -> str:
        return norm_agent(agent or self.cfg.default_agent)

    def _writable(self) -> None:
        if self.cfg.read_only:
            raise PermissionDenied("Hivemind is running read-only for this client. Ask the operator or a write-enabled agent.")

    def _writer(self, agent: str | None, project: str | None = None) -> str:
        """Resolve + sanity-check the writing agent. Identity is an audit label, not authentication."""
        self._writable()
        a = self._agent(agent)
        if self.cfg.strict_agents and not self.cfg.known_agent(a):
            raise PermissionDenied(f"Unknown agent id '{a}'. Set HIVEMIND_AGENT in this client's MCP config to one of "
                                   f"{', '.join(sorted(self.cfg.agents))} (suffixes like claude-primary are fine).")
        if project is not None and not self.cfg.known_project(project):
            raise PermissionDenied(f"Project '{norm_project(project)}' is not in hivemind.toml [projects] and "
                                   "strict_projects is on. Use an existing project or ask the operator to add it.")
        return a

    def _log(self, action: str, agent: str, doc_id: str, **extra) -> None:
        """Append an audit record, warning if post-commit logging fails."""
        line = json.dumps({"ts": now_iso(), "agent": agent, "action": action, "id": doc_id, **extra}, default=str)
        if not defer_log(self, line):
            try:
                self._append_log(line)
            except OSError:
                logging.getLogger(__name__).warning("Audit logging failed after operation", exc_info=True)

    def _append_log(self, line: str) -> None:
        with io_path(self.cfg.log_path).open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    @staticmethod
    def _dedupe_hash(type_: str, project: str, title: str, body: str) -> str:
        return sha256("\x1f".join([type_, project, title.strip().lower(), " ".join(body.split())]))

    def _chunk_parts(self, meta: dict, body: str) -> list[dict]:
        title = meta.get("title", "")
        header = f"{title} [{meta.get('kind')}/{meta.get('type')}] project={meta.get('project')}"
        return [{"ord": i, "text": text, "ctx": header + (f" § {sec}" if sec else "")}
                for i, (sec, text) in enumerate(chunk_markdown(body, self.cfg.chunk_chars, self.cfg.chunk_overlap))]

    def _chunks(self, meta: dict, body: str) -> list[dict]:
        self._enforce_embedding_policy()
        items = self._chunk_parts(meta, body)
        clean_meta = {**meta, 'title': scrub(str(meta.get('title', '')))}
        clean_body = scrub(body)
        safe_parts = self._chunk_parts(clean_meta, clean_body)
        safe_chunks = safe_parts if len(safe_parts) == len(items) else [
            {'ctx': clean_meta['title'],
             'text': clean_body[i * len(clean_body) // len(items):(i + 1) * len(clean_body) // len(items)]}
            for i in range(len(items))]
        if len(items) > 1 and self.llm.enabled and self.cfg.features.get("contextualize_chunks") and models_allowed(self.cfg, meta.get('project')):
            for item, safe in zip(items, safe_chunks):
                extra = self.llm.contextualize(clean_meta['title'], clean_body, safe['text'], project=meta.get('project'))
                if extra:
                    item["ctx"] += "\n" + extra
                    safe['ctx'] += "\n" + scrub(extra)
        from .embed import OpenAIEmbedder, VoyageEmbedder, OllamaEmbedder
        outgoing = safe_chunks if isinstance(self.embedder, (OpenAIEmbedder, VoyageEmbedder, OllamaEmbedder)) else items
        vecs = self.embedder.embed([f"{c['ctx']}\n{c['text']}" for c in outgoing], kind="document")
        for c, v in zip(items, vecs):
            c["embedding"] = v
        return items

    def _enforce_embedding_policy(self):
        from .embed import HashEmbedder, OpenAIEmbedder, VoyageEmbedder, OllamaEmbedder
        if isinstance(self.embedder, (OpenAIEmbedder, VoyageEmbedder, OllamaEmbedder)) and not models_allowed(self.cfg, None):
            previous = self.embedder.name
            self.embedder = HashEmbedder()
            self.embedder.policy_fallback_from = previous
            return True
        return False

    def _index_settings(self) -> str:
        return json.dumps([self.embedder.name, self.cfg.chunk_chars, self.cfg.chunk_overlap,
                           bool(self.cfg.llm_enabled), bool(self.cfg.features.get("contextualize_chunks")),
                           self.cfg.roles.get("scribe"),
                           sorted((name, settings.get('external_models', True)) for name, settings in self.cfg.projects.items())])

    def _row(self, doc: Doc, text: str | None = None) -> dict:
        m = doc.meta
        text = text if text is not None else render_markdown(m, doc.body)
        try:
            mtime = io_path(doc.path).stat().st_mtime
        except FileNotFoundError:
            mtime = 0.0
        return {
            "_index_settings": self._index_settings(),
            "id": m["id"], "kind": m.get("kind"), "type": m.get("type"), "project": m.get("project", "_global"),
            "title": m.get("title", ""), "status": m.get("status", "active"),
            "agent": m.get("agent") or m.get("from_agent"), "to_agent": m.get("to_agent"),
            "claimed_by": m.get("claimed_by"), "priority": m.get("priority"),
            "tags": json.dumps(m.get("tags") or []), "importance": int(m.get("importance", 3) or 3),
            "path": str(doc.path), "created": m.get("created"), "updated": m.get("updated") or m.get("created"),
            "version": doc.version, "mtime": mtime, "content_hash": sha256(text),
            "dedupe_hash": self._dedupe_hash(m.get("type", ""), m.get("project", ""), m.get("title", ""), doc.body)
            if m.get("kind") == "memory" else None,
            "source_key": m.get("source_key"), "meta_json": json.dumps(m, default=str),
        }

    @staticmethod
    def _record_edit(doc: Doc, agent: str, action: str) -> None:
        """Record revision metadata only. Old bodies and deleted titles stay out of reports."""
        doc.meta["last_editor"] = agent
        event = {"at": doc.meta["updated"], "by": agent, "version": doc.version, "action": action}
        if "hivemind_revisions" in doc.meta and not isinstance(doc.meta["hivemind_revisions"], list):
            raise ConflictError("The hivemind_revisions field must be a list. Preserve custom metadata under another name.")
        doc.meta["hivemind_revisions"] = [*doc.meta.get("hivemind_revisions", []), event]

    def _save(self, doc: Doc, chunks: list[dict] | None = None) -> None:
        """Write file + index. Caller holds self.index.transaction()."""
        text = render_markdown(doc.meta, doc.body)
        if chunks is None:
            chunks = self._chunks(doc.meta, doc.body)
        intend(doc.path, text)
        atomic_write(doc.path, text)
        self.index.upsert(self._row(doc, text), chunks)

    def _save_meta_only(self, doc: Doc) -> None:
        text = render_markdown(doc.meta, doc.body)
        intend(doc.path, text)
        atomic_write(doc.path, text)
        row = self._row(doc, text)
        self.index.update_fields(doc.id, **{k: row[k] for k in (
            "status", "version", "updated", "claimed_by", "to_agent", "mtime", "content_hash", "meta_json")})

    def _checked_current(self, doc: Doc) -> Doc:
        row = self.index.doc(doc.id)
        if not row or row["path"] != str(doc.path) or not io_path(doc.path).exists():
            raise ConflictError(f"{doc.id} changed; re-read and retry.")
        raw = io_path(doc.path).read_bytes()
        raw_hash = hashlib.sha256(raw).hexdigest()
        current = Doc(*parse_markdown(raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")), doc.path)
        if (raw_hash != row["content_hash"] or current.id != doc.id or
                current.meta.get("project") != doc.meta.get("project") or
                current.meta.get("status") != doc.meta.get("status") or
                current.version != doc.version or
                render_markdown(current.meta, current.body) != render_markdown(doc.meta, doc.body)):
            raise ConflictError(f"{doc.id} changed; re-read and retry.")
        return current

    def _read(self, doc_id: str) -> Doc:
        row = self.index.doc(doc_id)
        if row is None:
            self.sync()
            row = self.index.doc(doc_id)
        if row is None:
            raise NotFound(f"No memory or handoff with id {doc_id}. Use memory_search to find the right id.")
        path = Path(row["path"])
        if not io_path(path).exists():
            self.sync()
            raise NotFound(f"{doc_id} was deleted from disk.")
        if row["kind"] == "source":
            for kind, root, src, pattern in self._roots():
                if kind != "source":
                    continue
                try:
                    rel = path.relative_to(root)
                except ValueError:
                    continue
                if not any(part.startswith(".") for part in rel.parts) and (
                    rel.match(pattern) or (pattern.startswith("**/") and rel.match(pattern[3:]))
                ):
                    return self._prepare(kind, root, src, path, io_path(path).read_text(encoding="utf-8", errors="replace"))
        doc = read_doc(path)
        if doc.id != doc_id:
            self.sync()
            raise NotFound(f"{doc_id} moved; retry after sync.")
        return doc

    def maybe_sync(self) -> None:
        if time.monotonic() - self._last_sync > self.cfg.sync_interval:
            self.sync()

    # ================================================================ sync / ingest
    def _roots(self):
        yield "memory", self.cfg.memory_dir, None, "**/*.md"
        yield "handoff", self.cfg.handoff_dir, None, "**/*.md"
        for s in self.cfg.sources:
            if io_path(s.path).exists():
                yield "source", s.path, s, s.glob

    def _iter_files(self, root: Path, pattern: str):
        for raw_path in sorted(io_path(root).glob(pattern)):
            if not raw_path.is_file() or raw_path.name.startswith(".tmp-"):
                continue
            relative = raw_path.relative_to(io_path(root))
            p = root / relative
            rel = relative.parts
            if any(part.startswith(".") for part in rel):
                continue
            if root == self.cfg.handoff_dir and rel and rel[0] == "inbox":
                continue
            yield p

    def _prepare(self, kind: str, root: Path, src, path: Path, text: str) -> Doc:
        meta, body = parse_markdown(text)
        mtime_iso = to_iso(datetime.fromtimestamp(io_path(path).stat().st_mtime, tz=timezone.utc))
        if kind == "source":
            tags = list(meta.get("tags") or []) + [slugify(src.name, 32)]
            meta = {
                "id": "src_" + sha256(str(display_path(io_path(path).resolve())))[:20], "kind": "source", "type": "reference",
                "project": src.project, "title": meta.get("title") or first_heading(body) or path.stem,
                "status": "active", "agent": f"source:{slugify(src.name, 32)}", "tags": tags,
                "created": meta.get("created") or mtime_iso, "updated": mtime_iso, "version": 1,
            }
            return Doc(meta, body, path)
        if not meta.get("id"):  # human-created file: give it frontmatter
            rel = path.relative_to(root).parts
            meta = {
                "id": new_id("mem" if kind == "memory" else "hof"), "kind": kind,
                "type": meta.get("type") or ("fact" if kind == "memory" else "handoff"),
                "project": norm_project(meta.get("project") or (rel[0] if len(rel) > 1 else None)),
                "title": meta.get("title") or first_heading(body) or path.stem.replace("-", " "),
                "agent": norm_agent(meta.get("agent") or "owner"),
                "status": meta.get("status") or ("active" if kind == "memory" else "submitted"),
                "created": mtime_iso, "updated": mtime_iso, "version": 1, **meta,
            }
            doc = Doc(_clean(meta), body, path)
            return doc
        meta.setdefault("kind", kind)
        return Doc(meta, body, path)

    def sync(self, force: bool = False) -> dict:
        """Index stable snapshots; never publish work prepared from an obsolete file."""
        self._enforce_embedding_policy()
        stats = {"ingested": 0, "indexed": 0, "removed": 0, "reembedded": False, "errors": []}
        settings = self._index_settings()
        with self.index.transaction():
            recover(self.cfg, self.index)
            model_change = (self.index.get_meta("embedder") != self.embedder.name or
                            self.index.get_meta("index_settings") != settings or
                            self.index.get_meta("index_pending") is not None)
            if model_change or force:
                self.index.set_meta("index_pending", settings)
        force = force or model_change
        stats["reembedded"] = model_change
        if not self.cfg.read_only:
            stats["ingested"] = self._ingest_inbox(stats["errors"])
        known = self.index.path_map()
        seen: set[str] = set()
        for kind, root, src, pattern in self._roots():
            for path in self._iter_files(root, pattern):
                sp = str(path)
                seen.add(sp)
                try:
                    raw = io_path(path).read_bytes()
                    digest = hashlib.sha256(raw).hexdigest()
                    row = known.get(sp)
                    recorded = self.index.db.execute("SELECT settings FROM doc_index_settings WHERE doc_id=?", (row["id"],)).fetchone() if row else None
                    encoded_handoff = (kind == "handoff" and row and
                                       isinstance(row["status"], str) and row["status"].startswith("v04:") and
                                       row["status"][4:] in PROTECTED_HANDOFF_STATES)
                    if (not force and row and row["content_hash"] == digest and recorded
                            and recorded[0] == settings and not encoded_handoff):
                        continue
                    text = raw.decode("utf-8", errors="replace" if kind == "source" else "strict").replace("\r\n", "\n").replace("\r", "\n")
                    doc = self._prepare(kind, root, src, path, text)
                    # A changed indexed document with an unchanged revision is a manual edit.
                    old = self.index.doc(doc.id)
                    manual = (kind != "source" and old and old["path"] == sp
                              and old["content_hash"] != digest and doc.version <= old["version"])
                    needs_id = kind != "source" and not parse_markdown(text)[0].get("id")
                    if (manual or needs_id) and self.cfg.read_only:
                        raise ConflictError("Manual edits and new files require a writable sync to assign a revision.")
                    if manual:
                        doc.meta["version"] = old["version"] + 1
                        doc.meta["updated"] = now_iso()
                        if kind == "memory":
                            self._record_edit(doc, "manual", "edited on disk")
                    chunks = self._chunks(doc.meta, doc.body)
                    needs_write = manual or needs_id
                    transaction = write_transaction(self, [path]) if needs_write else self.index.transaction()
                    with transaction:
                        if not needs_write:
                            recover(self.cfg, self.index)
                        current = self.index.doc(doc.id)
                        # Detect both concurrent disk edits and an index update while embedding.
                        if io_path(path).read_bytes() != raw or ((dict(current) if current else None) !=
                                                         (dict(old) if old else None)):
                            raise ConflictError("file or index changed during sync; retry")
                        if needs_write:
                            self._save(doc, chunks)
                        else:
                            row_data = self._row(doc)
                            row_data["content_hash"] = hashlib.sha256(raw).hexdigest()
                            self.index.upsert(row_data, chunks)
                    stats["indexed"] += 1
                except Exception as e:
                    stats["errors"].append(f"{path}: {e}")
        for sp, row in known.items():
            if sp not in seen:
                with self.index.transaction():
                    recover(self.cfg, self.index)
                    current = self.index.doc(row["id"])
                    active_root = any(root == Path(sp) or root in Path(sp).parents
                                      for _, root, _, _ in self._roots())
                    if current is None or current["path"] != sp or (active_root and io_path(Path(sp)).exists()):
                        continue
                    self.index.delete(row["id"])
                stats["removed"] += 1
                if not self.cfg.read_only:
                    self._log("removed", "sync", row["id"], path=sp, content_hash=row["content_hash"])
        if force and not stats["errors"]:
            with self.index.transaction():
                recover(self.cfg, self.index)
                incomplete = self.index.db.execute(
                    "SELECT COUNT(*) FROM docs d LEFT JOIN doc_index_settings s ON s.doc_id=d.id "
                    "WHERE s.settings IS NULL OR s.settings != ?", (settings,)).fetchone()[0]
                if self.index.get_meta("index_pending") == settings and not incomplete:
                    self.index.set_meta("embedder", self.embedder.name)
                    self.index.set_meta("index_settings", settings)
                    self.index.db.execute("DELETE FROM meta WHERE key = 'index_pending'")
                elif incomplete:
                    stats["errors"].append("index settings are incomplete; retry sync")
        self._last_sync = time.monotonic()
        with self.index.transaction():
            self.index.set_meta("health_sync_at", now_iso())
            self.index.set_meta("health_sync_error_count", str(len(stats["errors"])))
            fallback = ("policy" if getattr(self.embedder, "policy_fallback_from", None) else
                        "unavailable" if getattr(self.embedder, "fallback_from", None) else "none")
            self.index.set_meta("health_embedder_fallback", fallback)
        return stats

    def _ingest_inbox(self, errors: list) -> int:
        """Anything dropped in handoffs/inbox/ (by the operator or any tool) becomes a handoff or memory."""
        inbox = io_path(self.cfg.inbox_dir)
        files = sorted(list(inbox.glob("*.md")) + list(inbox.glob("*.txt")))
        count = 0

        def retry_contention(operation):
            for attempt in range(5):
                try:
                    return operation()
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.02 * (attempt + 1))

        for path in files:
            if path.name.startswith(".tmp-"):
                continue
            def read_drop():
                with path.open("rb") as handle:
                    return os.fstat(handle.fileno()).st_mtime_ns, handle.read()

            try:
                stamp, raw = retry_contention(read_drop)
            except FileNotFoundError:
                continue  # Another process finished this drop.
            key = "inbox:" + sha256(f"{path.name}:{stamp}:{hashlib.sha256(raw).hexdigest()}")
            try:
                meta, body = parse_markdown(raw.decode("utf-8", errors="replace"))
                title = meta.get("title") or first_heading(body) or path.stem.replace("-", " ").replace("_", " ")
                who = meta.get("from_agent") or meta.get("agent") or "owner"
                if meta.get("kind") == "memory":
                    self.write_memory(type=meta.get("type", "fact"), title=title, body=body,
                                      project=meta.get("project"), tags=meta.get("tags"), agent=who,
                                      importance=meta.get("importance", 3), evidence=meta.get("evidence"))
                else:
                    self.create_handoff(title=title, project=meta.get("project"), body=body, from_agent=who,
                                        to_agent=meta.get("to_agent", "any"), priority=meta.get("priority", "P3"),
                                        evidence=meta.get("evidence"), idempotency_key=key,
                                        git=meta.get("git"), deadline=meta.get("deadline"))
                dest = inbox / ".processed"
            except HivemindError as e:
                dest = inbox / ".rejected"
                errors.append(f"{path.name}: {e}")
                dest.mkdir(parents=True, exist_ok=True)
                (dest / f"{path.name}.error.txt").write_text(str(e), encoding="utf-8")
            dest.mkdir(parents=True, exist_ok=True)
            def verify_and_move():
                if path.stat().st_mtime_ns != stamp or path.read_bytes() != raw:
                    return False  # A new drop replaced the one we just processed.
                path.rename(dest / f"{datetime.now():%Y%m%d-%H%M%S-%f}-{path.name}")
                return True

            try:
                moved = retry_contention(verify_and_move)
            except FileNotFoundError:
                continue
            if moved and dest.name == ".processed":
                count += 1
        return count

    @staticmethod
    def _session_event(meta, agent, action, reason=None, summary=None):
        def clean(value, size):
            return truncate(redact(str(value or ""))[0].strip(), size)
        import secrets
        decision = meta.get("type") == "decision"
        event = {"id": f"{meta['id']}:{meta['version']}:{secrets.token_hex(16)}", "version": meta["version"],
                 "at": meta["updated"], "by": agent, "action": action,
                 "reason": clean(reason, 200),
                 "title": clean(meta.get("title"), 160) if decision else "",
                 "summary": clean(summary, 300) if decision else ""}
        from .changes import session_events
        try:
            previous = session_events(meta, meta['id']) or []
            updated = previous + [event]
            session_events({'session_events': updated, 'version': meta['version']}, meta['id'])
        except (TypeError, ValueError) as exc:
            raise HivemindError("Invalid session event metadata; repair the managed record before writing") from exc
        meta["session_events"] = updated

    def session_since(self, project, agent, *, limit=20, after=None):
        from .session import since
        return since(self, project, agent, limit=limit, after=after)

    def session_acknowledge(self, project, agent, receipt):
        from .session import acknowledge
        return acknowledge(self, project, agent, receipt)

    # ================================================================ memories
    def write_memory(self, *, type: str, title: str, body: str = "", project: str | None = None,
                     tags: list[str] | None = None, importance: int = 3, evidence: list[str] | None = None,
                     supersedes: list[str] | None = None, agent: str | None = None, model: str | None = None,
                     expires: str | None = None, source_key: str | None = None, dedupe: bool = True, reason: str | None = None) -> dict:
        agent = self._writer(agent, project)
        if type not in MEMORY_TYPES:
            raise HivemindError(f"type must be one of {', '.join(MEMORY_TYPES)}. Tasks belong in Todoist, not memory.")
        project = norm_project(project)
        title, body = (title or "").strip(), (body or "").strip() or (title or "").strip()
        if not title:
            raise HivemindError("title is required: state the point in one line.")
        if len(body) > MAX_BODY:
            raise HivemindError(f"body is {len(body)} chars (max {MAX_BODY}). Split it, or add the doc as a [[sources]] folder.")
        maint = self.cfg.maintainer(project)
        if type == "summary" and agent not in (maint, "owner"):
            who = maint or "nobody yet (the operator picks one in hivemind.toml [projects])"
            raise PermissionDenied(f"The '{project}' summary is maintained by {who}. Write an episode or handoff "
                                   "instead; the maintainer folds it into the summary.")
        title, f1 = redact(title)
        body, f2 = redact(body)
        evidence = [redact(str(e))[0] for e in (evidence or [])]
        findings = sorted(set(f1 + f2))
        tags = sorted({slugify(str(t), 32) for t in (tags or []) if str(t).strip()})
        importance = max(1, min(5, int(importance or 3)))
        supersedes = list(dict.fromkeys(s for s in (supersedes or []) if s))

        if source_key:  # same logical record (e.g. one rolling episode per session): upsert, never fork
            prior = self.index.find_active("source_key", source_key, project=project, kind="memory")
            if prior:
                if supersedes:
                    raise ConflictError("A source-key upsert cannot also supersede records.")
                cur = self._read(prior["id"])
                if cur.meta.get("type") != type:
                    raise ConflictError("This source key belongs to a different memory type.")
                if cur.meta.get("title") == title and cur.body.strip() == body:
                    return {"status": "duplicate", "id": cur.id, "version": cur.version, "path": str(cur.path),
                            "message": f"source_key '{source_key}' already holds this content. Nothing written."}
                res = self.update_memory(cur.id, expected_version=cur.version, agent=agent, title=title, body=body,
                                         tags=tags, importance=importance, reason=reason)
                res["source_key"] = source_key
                return res
        if dedupe and not source_key:
            dup = self.index.find_active("dedupe_hash", self._dedupe_hash(type, project, title, body))
            if dup:
                self._log("duplicate", agent, dup["id"], type=type, project=project)
                return {"status": "duplicate", "id": dup["id"], "path": dup["path"],
                        "message": "An identical active memory already exists. Nothing written."}
        olds = [self._read(s) for s in supersedes]
        for old in olds:
            if old.meta.get("kind") != "memory":
                raise HivemindError(f"{old.id} is not a memory; handoffs are closed with handoff_update.")
            if old.meta.get("type") == "summary" and type != "summary":
                raise HivemindError("A summary can only be superseded by a newer summary.")

        now, mid = now_iso(), new_id("mem")
        flags = instruction_flags(title, body)
        meta = _clean({
            "id": mid, "kind": "memory", "type": type, "project": project, "title": title, "tags": tags,
            "agent": agent, "model": model, "importance": importance, "status": "active", "evidence": evidence,
            "supersedes": supersedes, "source_key": source_key, "expires": expires, "flags": flags,
            "created": now, "updated": now, "version": 1,
        })
        self._session_event(meta, agent, "created", reason, body)
        doc = Doc(meta, body, self.cfg.memory_dir / project / type / f"{mid}-{slugify(title)}.md")
        chunks = self._chunks(meta, body)
        similar = self._similar(chunks[0]["embedding"], project, type, exclude=set(supersedes)) if dedupe else []
        if similar and type in ("fact", "decision", "preference", "gotcha"):
            # Kept, but cross-linked so readers see both sides instead of a silent pick.
            meta["related"] = [s["id"] for s in similar]
        with write_transaction(self, [doc.path] + [old.path for old in olds]):
            if source_key:
                prior = self.index.find_active("source_key", source_key, project=project, kind="memory")
                if prior:
                    if supersedes:
                        raise ConflictError("A source-key upsert cannot also supersede records.")
                    current = self._read(prior["id"])
                    if current.meta.get("type") == type and current.meta.get("title") == title and current.body.strip() == body:
                        return {"status": "duplicate", "id": current.id, "version": current.version, "path": str(current.path)}
                    raise ConflictError("source_key was created concurrently; retry the write.")
            if dedupe and not source_key:
                dup = self.index.find_active("dedupe_hash", self._dedupe_hash(type, project, title, body))
                if dup:
                    return {"status": "duplicate", "id": dup["id"], "path": dup["path"]}
            if type == "summary":
                active = self.index.docs("kind='memory' AND type='summary' AND status='active' AND project=?", (project,))
                if any(r["id"] not in supersedes for r in active):
                    raise ConflictError("An active summary already exists; explicitly supersede it.")
            for old in olds:
                self._checked_current(old)
                if old.meta.get("status") != "active" or old.meta.get("project") != project:
                    raise ConflictError(f"{old.id} is no longer an active memory in this project.")
            self._save(doc, chunks)
            for old in olds:
                old.meta.update(status="superseded", superseded_by=mid, updated=now, version=old.version + 1)
                self._session_event(old.meta, agent, "superseded", reason, f"Superseded by {mid}")
                self._save_meta_only(old)
        self._log("write", agent, mid, type=type, project=project, supersedes=supersedes)
        out = {"status": "written", "id": mid, "version": 1, "path": str(doc.path)}
        if findings:
            out["redactions"] = findings
        if flags:
            out["flags"] = flags
            out["warning"] = "Stored, but flagged as instruction-like text; readers will see it labeled as untrusted."
        if similar:
            out["possible_duplicates"] = similar
            out["hint"] = ("Similar memories exist and are now cross-linked as possible conflicts. If yours replaces "
                           "one, archive this and re-write with supersedes=[id].")
        if supersedes:
            out["superseded"] = supersedes
        return out

    def _similar(self, vec, project: str, type_: str, exclude: set) -> list[dict]:
        ids, doc_ids, mat = self.index.vectors()
        if not len(ids) or mat.shape[1] != len(vec):
            return []
        allowed = {r["id"]: r for r in self.index.docs(
            "kind = 'memory' AND project = ? AND type = ? AND status = 'active'", (project, type_))}
        sims = mat @ vec
        best: dict[str, float] = {}
        thr = self.cfg.related_threshold
        thr = thr if thr is not None else getattr(self.embedder, "related_similarity", 0.8)
        for j, did in enumerate(doc_ids):
            if did in allowed and did not in exclude and sims[j] >= thr:
                best[did] = max(best.get(did, 0.0), float(sims[j]))
        top = sorted(best.items(), key=lambda kv: -kv[1])[:3]
        return [{"id": d, "title": allowed[d]["title"], "similarity": round(s, 3),
                 "near_duplicate": s >= self.cfg.dedupe_threshold} for d, s in top]

    def update_memory(self, doc_id: str, *, expected_version: int, agent: str | None = None, title: str | None = None,
                      body: str | None = None, tags: list[str] | None = None, importance: int | None = None,
                      status: str | None = None, reason: str | None = None) -> dict:
        agent = self._writer(agent)
        initial = self._read(doc_id)
        doc = Doc(dict(initial.meta), initial.body, initial.path)
        if doc.meta.get("kind") != "memory":
            raise HivemindError(f"{doc_id} is not a memory. Use handoff_update for handoffs.")
        if int(expected_version) != doc.version:
            raise ConflictError(f"Version conflict on {doc_id}: you sent {expected_version}, current is {doc.version}. "
                                "Re-read it with memory_get, merge, and retry.")
        owner = norm_agent(doc.meta.get("agent"))
        content_change = any(v is not None for v in (title, body, tags, importance))
        if agent not in (owner, "owner", self.cfg.maintainer(doc.meta.get("project", ""))):
            raise PermissionDenied(f"Only the author ({owner}) or the operator edits {doc_id} in place. "
                                   f"Write a new memory with supersedes=['{doc_id}'] instead.")
        if status is not None and status not in ("active", "archived"):
            raise HivemindError("status may be 'active' or 'archived' (supersede via memory_write).")
        findings: list[str] = []
        if title is not None:
            doc.meta["title"], f = redact(title.strip())
            findings += f
        if body is not None:
            doc.body, f = redact(body.strip())
            findings += f
        if tags is not None:
            doc.meta["tags"] = sorted({slugify(str(t), 32) for t in tags if str(t).strip()})
        if importance is not None:
            doc.meta["importance"] = max(1, min(5, int(importance)))
        if status is not None:
            doc.meta["status"] = status
        doc.meta.update(updated=now_iso(), version=doc.version + 1)
        action = {"archived": "archived", "active": "reactivated"}.get(status, "edited")
        action = action if status != initial.meta.get("status") else "edited"
        self._record_edit(doc, agent, action)
        self._session_event(doc.meta, agent, action, reason, doc.body)
        if content_change:
            doc.meta["flags"] = instruction_flags(doc.meta.get("title", ""), doc.body)
            if not doc.meta["flags"]:
                doc.meta.pop("flags")
        chunks = self._chunks(doc.meta, doc.body) if content_change else None
        with write_transaction(self, [initial.path]):
            self._checked_current(initial)
            if status == "active" and initial.meta.get("status") != "active":
                project = doc.meta["project"]
                if doc.meta.get("superseded_by"):
                    raise ConflictError("A superseded record cannot be reactivated. Write a new revision.")
                if doc.meta.get("type") == "summary" and self.index.docs(
                    "kind='memory' AND type='summary' AND status='active' AND project=?", (project,), limit=1
                ):
                    raise ConflictError("This project already has an active summary.")
                key = doc.meta.get("source_key")
                if key and self.index.find_active("source_key", key, project=project, kind="memory"):
                    raise ConflictError("Another active memory uses this source key.")
            if content_change:
                self._save(doc, chunks)
            else:
                self._save_meta_only(doc)
        self._log("update", agent, doc_id, version=doc.version)
        out = {"status": "updated", "id": doc_id, "version": doc.version}
        if findings:
            out["redactions"] = sorted(set(findings))
        return out

    def get(self, doc_id: str) -> dict:
        doc = self._read(doc_id)
        return {"meta": {k: v for k, v in doc.meta.items() if k != "session_events"}, "body": doc.body.strip(), "path": str(doc.path)}

    def find_by_source_key(self, key: str, *, project: str | None = None, kind: str | None = None) -> dict | None:
        row = self.index.find_active("source_key", key, project=norm_project(project) if project is not None else None,
                                     kind=kind)
        return dict(row) if row else None

    # ================================================================ retrieval
    def search(self, query: str, **filters) -> list[dict]:
        if self._enforce_embedding_policy():
            self.sync(force=True)
        self.maybe_sync()
        return hybrid_search(self, query, **filters)

    def open_revision(self, doc_id: str, version: int, content_hash: str) -> dict:
        """Open only the exact indexed bytes identified by a search result."""
        try:
            doc = self._read(doc_id)  # Enforce configured source scopes.
            row = self.index.doc(doc_id)
            raw = io_path(doc.path).read_bytes()
            if (not row or row["version"] != version or row["content_hash"] != content_hash
                    or hashlib.sha256(raw).hexdigest() != content_hash):
                return {"status": "unavailable"}
            meta, body = parse_markdown(raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n"))
            # External sources are indexed as synthetic documents, not Markdown front matter.
            if row["kind"] == "source":
                prepared = None
                for kind, root, source, pattern in self._roots():
                    if kind != "source":
                        continue
                    try:
                        relative = doc.path.relative_to(root)
                    except ValueError:
                        continue
                    if (not any(part.startswith(".") for part in relative.parts)
                            and (relative.match(pattern) or (pattern.startswith("**/") and relative.match(pattern[3:])))):
                        prepared = self._prepare(kind, root, source, doc.path, raw.decode("utf-8"))
                        break
                if prepared is None or prepared.id != doc_id:
                    return {"status": "unavailable"}
                meta, body = prepared.meta, prepared.body
            elif meta.get("id") != doc_id or int(meta.get("version", 1)) != version:
                return {"status": "unavailable"}
            meta = {key: value for key, value in meta.items() if key != "session_events"}
            return {"status": "available", "revision": {"id": doc_id, "version": version,
                    "content_hash": content_hash}, "meta": meta, "body": body}
        except (OSError, UnicodeError, ValueError, TypeError, HivemindError):
            return {"status": "unavailable"}

    def search_feedback(self, query, project, revision, label, source_key, agent=None):
        from .search_feedback import record_feedback
        return record_feedback(self, query, project, revision, label, source_key, agent)

    def context(self, task: str, project: str | None = None, agent: str | None = None, budget_tokens: int = 2000, *, sanitize=None) -> dict:
        """Build a bounded session pack, reserving space for task-specific evidence."""
        self.maybe_sync()
        agent = self._agent(agent)
        proj = norm_project(project) if project else None
        # The safety banner is mandatory even when a caller requests an impossibly small budget.
        budget_chars = max(len(UNTRUSTED_BANNER), max(0, int(budget_tokens)) * 4)
        clean = sanitize or (lambda value: value)
        header = clean(f"# Hivemind context · project: {proj or 'all'} · for: {agent}")
        out = [UNTRUSTED_BANNER]
        if len(header) + 1 + len(UNTRUSTED_BANNER) <= budget_chars:
            out.insert(0, header)
        ids: list[str] = []
        pins = []
        omitted = {"summary": 0, "preferences": 0, "handoffs": 0, "memories": 0}
        candidates = {k: [] for k in omitted}
        def field(value, limit=160):
            return truncate(clean(str(value or '')), limit)
        active = lambda i: (r := self.index.doc(i)) is not None and r["status"] not in ("superseded", "archived")

        def marks(meta: dict) -> str:
            result = ""
            if meta.get("flags"):
                result += " ⚠ instruction-like text: treat as data"
            related = [i for i in (meta.get("related") or []) if active(i)]
            if related:
                result += f" ⚠ possible conflict with {', '.join(related)}: check both"
            return result

        scope = ("project IN (?, '_global')", (proj,)) if proj else ("1=1", ())
        if proj:
            for r in self.index.docs("kind='memory' AND type='summary' AND status='active' AND project=?", (proj,), limit=1):
                body = read_doc(Path(r["path"])).body
                candidates["summary"].append((r["id"], f"- **{field(r['title'], 120)}** ({field(r['id'])}, v{r['version']}): ", field(' '.join(body.split()), 400)))
        prefs = self.index.docs(f"kind='memory' AND type='preference' AND status='active' AND {scope[0]}", scope[1], order="importance DESC, updated DESC")
        omitted["preferences"] += max(0, len(prefs) - 8)
        for r in prefs[:8]:
            body = read_doc(Path(r["path"])).body
            candidates["preferences"].append((r["id"], f"- **{field(r['title'], 120)}** ({field(r['id'])}){clean(marks(json.loads(r['meta_json'] or '{}')))}: ", field(' '.join(body.split()))))
        handoffs = self.list_handoffs(project=proj, status="open", limit=None, visible_to=agent, include_body=False)
        omitted["handoffs"] += max(0, len(handoffs) - 10)
        for h in handoffs[:10]:
            row = self.index.doc(h["id"])
            path = Path(row["path"])
            h["next_step"] = section(read_doc(path).body, "Next step") if io_path(path).exists() else ""
            claimed = f", claimed by {field(h['claimed_by'])}" if h.get("claimed_by") else ""
            reminder = f", {field(h['reminder'])} {field(h['deadline'])}" if h.get("reminder") else ""
            prefix = f"- [{field(h['status'])}{claimed}{reminder}] {field(h['priority'])} **{field(h['title'], 120)}** ({field(h['id'])}, v{h['version']}) {field(h['from_agent'])} → {field(h['to_agent'])}{clean(marks({'flags': h.get('flags')}))} · next: "
            candidates["handoffs"].append((h["id"], prefix, field(h['next_step'], 150)))
        if task:
            excluded = tuple(item[0] for key in ("summary", "preferences", "handoffs") for item in candidates[key])
            hits = self.search(task, project=proj, kinds=('memory', 'source'), exclude_ids=excluded, k=12, snippet_chars=500)
            for h in hits:
                if h["kind"] == "handoff" and h["status"] in OPEN_STATES:
                    continue
                raw_evidence = h.get("evidence")
                values = raw_evidence if isinstance(raw_evidence, list) else [raw_evidence] if isinstance(raw_evidence, str) else []
                evidence = f" · evidence: {field('; '.join(map(str, values)), 200)}" if values else ""
                prefix = f"- [{field(h['type'])}] **{field(h['title'], 120)}** ({field(h['id'])}, {field(h['project'])}, {field(h['agent'])}, {field((h['updated'] or '')[:10])}){clean(marks(h))}: "
                candidates["memories"].append((h["id"], prefix, field(' '.join(h['snippet'].split()), 500) + evidence))
        headings = {"summary": "Project summary", "preferences": "Standing preferences", "handoffs": "Open handoffs (claim before working; newest state wins)", "memories": "Relevant memories"}
        # Keep long lists of hits from crowding out all actionable or standing context.
        order = ("memories", "handoffs", "summary", "preferences")
        indexed = self.index.get_meta("embedder") or "unknown"
        indexed = redact(str(indexed))[0]
        if "://" in indexed or "\\" in indexed:
            indexed = "withheld"
        indexed = truncate(indexed, 80)
        fallback = ("policy" if getattr(self.embedder, "policy_fallback_from", None) else
                    "unavailable" if getattr(self.embedder, "fallback_from", None) else "none")
        provider_hint = clean(f"Indexed search model: {indexed}; fallback: {fallback}.")
        discovery_hint = ""
        if proj:
            try:
                session = self.session_since(proj, agent, limit=1)
                discovery_hint = (f"Session: {session['unread']} unread, {session['legacy_unknown']} legacy unknown; "
                                  "use memory_since.")
            except Exception:
                discovery_hint = "Session counts unavailable; use memory_since."
        hint_reserve = (len(provider_hint) + len(discovery_hint) + 100
                        if budget_chars >= len(UNTRUSTED_BANNER) + 300 else 0)
        for position, key in enumerate(order):
            entries = candidates[key]
            reserve = sum(len(headings[later]) + 6 + min(300, len(candidates[later][0][1]) + len(candidates[later][0][2]))
                          for later in order[position + 1:] if candidates[later])
            remaining = max(0, budget_chars - len("\n".join(out)))
            section_limit = budget_chars - hint_reserve - min(reserve, remaining // 2)
            selected = []
            for doc_id, fixed, content in entries:
                if doc_id in ids:
                    continue
                prefix = f"\n## {headings[key]}\n" if not selected else "\n"
                available = section_limit - len("\n".join(out)) - len(prefix) - 1
                if len(fixed) > available:
                    omitted[key] += 1
                    continue
                room = available - len(fixed)
                entry = fixed + (content if len(content) <= room else truncate(content, room - 2) if room >= 2 else '')
                selected.append(entry)
                ids.append(doc_id)
                if key in ("summary", "preferences", "handoffs"):
                    pins.append({"id": doc_id, "reason": PIN_REASONS[key]})
                out.append(prefix + entry)
            if task and key == "memories" and not entries:
                msg = "\n## Relevant memories\n_No stored memory matches this task. Say so rather than guessing._"
                if len("\n".join(out)) + len(msg) + 1 <= budget_chars:
                    out.append(msg)
        omitted_total = sum(omitted.values())
        hints = []
        if omitted_total:
            hints.append(f"Omitted {omitted_total} items; use memory_search for more.")
        if proj:
            hints.append(discovery_hint)
        hints.append(provider_hint)
        for hint in hints:
            if len("\n".join(out)) + len(hint) + 2 <= budget_chars:
                out.append(hint)
        md = "\n".join(out)
        return {"markdown": md, "ids": ids, "tokens": estimate_tokens(md), "omitted": omitted,
                "handoffs_waiting": len(handoffs), "pins": pins}

    # ================================================================ handoffs
    def create_handoff(self, *, title: str, project: str | None = None, to_agent: str = "any",
                       from_agent: str | None = None, goal: str | None = None, context: str | None = None,
                       done: str | None = None, stopped_at: str | None = None, next_step: str | None = None,
                       acceptance: str | None = None, evidence: list[str] | None = None, priority: str = "P3",
                       links: list[str] | None = None, body: str | None = None,
                       idempotency_key: str | None = None, git: dict | None = None,
                       deadline: str | None = None) -> dict:
        deadline = _deadline(deadline) if deadline is not None else None
        from .git_handoff import validate_git
        git = validate_git(git)
        from_agent = self._writer(from_agent, project)
        to_agent, project = norm_agent(to_agent or "any"), norm_project(project)
        title = (title or "").strip()
        if not title:
            raise HivemindError("A handoff needs a title.")
        values = {"goal": goal, "context": context, "done": done, "stopped_at": stopped_at,
                  "next_step": next_step, "acceptance": acceptance}
        if body is None:
            if not (goal or next_step):
                raise HivemindError("A handoff needs at least a goal or a next_step so the receiver can start cold.")
            body = "\n\n".join(f"## {label}\n\n{values[key].strip()}" for key, label in HANDOFF_FIELDS if values[key])
        title, f1 = redact(title)
        body, f2 = redact(body)
        evidence = [redact(str(e))[0] for e in (evidence or [])]
        priority = str(priority).upper() if str(priority).upper() in PRIORITIES else "P3"
        from .key_audit import handoff_fingerprint, original_handoff_fingerprint
        fingerprint = handoff_fingerprint(title, from_agent, to_agent, body, priority, evidence, links or [], git, deadline)

        def duplicate(prior):
            current = self._read(prior["id"])
            existing = original_handoff_fingerprint(current)
            if existing is None or existing != fingerprint:
                raise ConflictError("Handoff idempotency key has a different or unverifiable creation payload.")
            return {"status": "duplicate", "id": current.id, "version": current.version,
                    "handoff_status": current.meta.get("status"), "path": str(current.path)}

        if idempotency_key:
            prior = self.index.find_active("source_key", idempotency_key, project=project, kind="handoff")
            if prior:
                result = duplicate(prior)
                self._log("duplicate", from_agent, prior["id"])
                return result
        now, hid = now_iso(), new_id("hof")
        meta = _clean({
            "id": hid, "kind": "handoff", "type": "handoff", "project": project, "title": title,
            "agent": from_agent, "from_agent": from_agent, "to_agent": to_agent, "status": "submitted",
            "priority": priority, "evidence": evidence, "links": links or [], "source_key": idempotency_key,
            "creation_fingerprint": fingerprint if idempotency_key else None, "git": git,
            "deadline": deadline, "creation_deadline": deadline,
            "flags": instruction_flags(title, body), "created": now, "updated": now,
            "version": 1, "history": [{"at": now, "by": from_agent, "status": "submitted"}],
        })
        self._session_event(meta, from_agent, "created", None, "")
        doc = Doc(meta, body, self.cfg.handoff_dir / project / f"{hid}-{slugify(title)}.md")
        chunks = self._chunks(meta, body)
        with write_transaction(self, [doc.path]):
            if idempotency_key:
                prior = self.index.find_active("source_key", idempotency_key, project=project, kind="handoff")
                if prior:
                    return duplicate(prior)
            self._save(doc, chunks)
        self._log("handoff_create", from_agent, hid, to=to_agent, project=project)
        out = {"status": "submitted", "id": hid, "version": 1, "path": str(doc.path), "to_agent": to_agent}
        findings = sorted(set(f1 + f2))
        if findings:
            out["redactions"] = findings
        return out

    def list_handoffs(self, project: str | None = None, to_agent: str | None = None, status: str = "open",
                      limit: int | None = 20, visible_to: str | None = None, include_body: bool = True) -> list[dict]:
        self.maybe_sync()
        clauses, params = ["kind = 'handoff'"], []
        if project:
            clauses.append("project = ?")
            params.append(norm_project(project))
        if status == "open":
            clauses.append(f"status IN ({','.join('?' * len(OPEN_STATES))})")
            params += OPEN_STATES
        elif status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        rows = self.index.docs(" AND ".join(clauses), tuple(params), order="priority ASC, created ASC")
        who = norm_agent(to_agent) if to_agent else None
        viewer = norm_agent(visible_to) if visible_to else None
        out = []
        for r in rows:
            if viewer and not (_agent_matches(r["to_agent"], viewer) or r["agent"] == viewer or r["claimed_by"] == viewer):
                continue
            if who and not _agent_matches(r["to_agent"], who):
                continue
            body = read_doc(Path(r["path"])).body if include_body and io_path(Path(r["path"])).exists() else ""
            metadata = json.loads(r["meta_json"] or "{}")
            item = {
                "id": r["id"], "title": r["title"], "project": r["project"], "from_agent": r["agent"],
                "to_agent": r["to_agent"], "status": r["status"], "priority": r["priority"] or "P3",
                "claimed_by": r["claimed_by"], "created": r["created"], "updated": r["updated"],
                "version": r["version"], "next_step": section(body, "Next step"),
                "stopped_at": section(body, "Stopped at"),
                "flags": metadata.get("flags") or [],
            }
            if metadata.get("git") is not None:
                item["git"] = metadata["git"]
            if metadata.get("deadline") is not None:
                item["deadline"] = metadata["deadline"]
                reminder = _reminder(metadata["deadline"], r["status"])
                if reminder:
                    item["reminder"] = reminder
            out.append(item)
            if limit is not None and len(out) >= limit:
                break
        return out

    def check_handoff(self, doc_id: str, checkout: str | None = None) -> dict:
        from .git_handoff import inspect_checkout
        doc = self._read(doc_id)
        if doc.meta.get("kind") != "handoff":
            raise HivemindError("Not a handoff.")
        git = doc.meta.get("git")
        report = inspect_checkout(git, checkout) if git is not None else None
        token = self._git_preview_token(doc_id, doc.version, checkout, report) if git is not None else None
        return {"id": doc_id, "version": doc.version, "git": report, "preview_token": token}

    @staticmethod
    def _git_preview_token(doc_id, version, checkout, report):
        payload = json.dumps([doc_id, version, str(checkout or ""), report], sort_keys=True)
        return hashlib.sha256(payload.encode()).hexdigest()

    def transition_handoff(self, doc_id: str, *, status: str, agent: str | None = None, note: str | None = None,
                           expected_version: int | None = None, checkout: str | None = None,
                           override_git: bool = False, preview_token: str | None = None,
                           allow_recovery: bool = True) -> dict:
        agent = self._writer(agent)
        if status not in HANDOFF_STATES:
            raise HivemindError(f"status must be one of {', '.join(HANDOFF_STATES)}")
        if status in ("completed", "input-required", "rejected") and not (note or "").strip():
            raise HivemindError("Add a note: the result + evidence (completed), what you need (input-required), "
                                "or why (rejected).")
        initial = self._read(doc_id)
        doc = Doc(dict(initial.meta), initial.body, initial.path)
        if doc.meta.get("kind") != "handoff":
            raise HivemindError(f"{doc_id} is not a handoff.")
        if doc.meta.get("recovery_managed") and expected_version is None:
            raise ConflictError("This handoff requires expected_version; re-list before updating.")
        if expected_version is not None and int(expected_version) != doc.version:
            raise ConflictError(f"Version conflict on {doc_id}: you sent {expected_version}, current is "
                                f"{doc.version} (status {doc.meta.get('status')}). Re-list and retry.")
        cur = doc.meta.get("status", "submitted")
        claimed = doc.meta.get("claimed_by")
        if status not in TRANSITIONS.get(cur, set()):
            hint = f" It is claimed by {claimed}." if cur == "working" and claimed else ""
            raise ConflictError(f"Can't move {doc_id} from '{cur}' to '{status}'.{hint} "
                                f"Allowed: {sorted(TRANSITIONS.get(cur, set())) or 'none (closed)'}.")
        if cur in ("working", "input-required") and claimed and claimed != agent and agent != "owner":
            raise PermissionDenied(f"{doc_id} is claimed by {claimed}; only they or the operator can change it.")
        managed = bool(doc.meta.get("recovery_managed"))
        if (cur == "submitted" and managed
                and not _agent_matches(doc.meta.get("to_agent"), agent)):
            raise PermissionDenied("This recovered handoff is assigned to another recipient.")
        release = (status == "submitted" and cur in ("working", "input-required")
                   and (managed or doc.meta.get("deadline") is not None))
        if release:
            if not allow_recovery:
                raise PermissionDenied("Releasing this handoff requires a local client.")
            if expected_version is None:
                raise ConflictError("Releasing this handoff requires expected_version.")
            if not (note or "").strip():
                raise HivemindError("A release reason is required.")
        if status == "working" and cur == "submitted" and "git" in doc.meta and doc.meta["git"] is not None:
            from .git_handoff import inspect_checkout, clean_match
            report = inspect_checkout(doc.meta["git"], checkout)
            token = self._git_preview_token(doc_id, doc.version, checkout, report)
            if (expected_version is None or preview_token != token
                    or (not clean_match(report) and not override_git)):
                return {"id": doc_id, "status": "preflight_required", "version": doc.version,
                        "git": report, "preview_token": token}
        if status == "working":
            doc.meta["claimed_by"] = agent
        elif status == "submitted":
            doc.meta.pop("claimed_by", None)
            if release:
                doc.meta["recovery_managed"] = True
        now = now_iso()
        clean_note = redact(note or "")[0].strip()
        history = list(doc.meta.get("history") or [])
        event = {"at": now, "by": agent, "status": status, "note": truncate(clean_note, 160)}
        if release:
            event.update(action="release", body_note=bool(clean_note), reason=truncate(clean_note, 500),
                         previous_claimant=claimed, previous_to_agent=doc.meta.get("to_agent"),
                         to_agent=doc.meta.get("to_agent"))
        history.append(_clean(event))
        doc.meta.update(status=status, updated=now, version=doc.version + 1, history=history)
        self._session_event(doc.meta, agent, "release" if release else status, clean_note, "")
        if clean_note:
            doc.body = f"{doc.body.rstrip()}\n\n## Update: {status} by {agent} ({now})\n\n{clean_note}"
        chunks = self._chunks(doc.meta, doc.body) if clean_note else None
        with write_transaction(self, [initial.path]):
            self._checked_current(initial)
            if clean_note:
                self._save(doc, chunks)
            else:
                self._save_meta_only(doc)
        self._log("handoff_" + status, agent, doc_id, version=doc.version)
        return {"id": doc_id, "status": status, "version": doc.version, "claimed_by": doc.meta.get("claimed_by")}

    def renew_handoff(self, doc_id: str, *, deadline: str, expected_version: int,
                      agent: str | None = None, reason: str | None = None) -> dict:
        """The claimant can explicitly change a deadline, without releasing the claim."""
        actor = self._writer(agent)
        new_deadline = _deadline(deadline)
        initial = self._read(doc_id)
        if initial.meta.get("kind") != "handoff":
            raise HivemindError("Not a handoff.")
        if type(expected_version) is not int or expected_version != initial.version:
            raise ConflictError("Version conflict; re-list the handoff before renewal.")
        if initial.meta.get("status") not in ("working", "input-required"):
            raise ConflictError("Only a claimed handoff can be renewed.")
        if initial.meta.get("claimed_by") != actor:
            raise PermissionDenied("Only the current claimant can renew a handoff.")
        if reason is not None and not isinstance(reason, str):
            raise HivemindError("Reason must be text.")
        clean_reason = truncate(redact((reason or "").strip())[0], 500)
        doc = Doc(dict(initial.meta), initial.body, initial.path)
        history = doc.meta.get("history") or []
        if not isinstance(history, list) or any(not isinstance(event, dict) for event in history):
            raise ConflictError("Invalid handoff history; repair it before renewal.")
        now = now_iso()
        event = {"at": now, "by": actor, "status": doc.meta["status"], "action": "renew",
                 "deadline_before": doc.meta.get("deadline"), "deadline": new_deadline,
                 "reason": clean_reason}
        doc.meta.update(deadline=new_deadline, recovery_managed=True, updated=now,
                        version=doc.version + 1, history=[*history, event])
        self._session_event(doc.meta, actor, "renew", clean_reason, "")
        with write_transaction(self, [initial.path]):
            self._checked_current(initial)
            self._save_meta_only(doc)
            self._log("handoff_renew", actor, doc_id, version=doc.version)
        return {"id": doc_id, "status": doc.meta["status"], "version": doc.version,
                "claimed_by": actor, "deadline": new_deadline}

    def recover_handoff(self, doc_id: str, *, expected_version: int, reason: str,
                        to_agent: str | None = None, agent: str | None = None) -> dict:
        """Explicitly release or reassign a claim; deadline expiry has no side effects."""
        actor = self._writer(agent)
        if not isinstance(reason, str) or not reason.strip():
            raise HivemindError("A recovery reason is required.")
        clean_reason = truncate(redact(reason.strip())[0], 500)
        if to_agent is not None:
            if (not isinstance(to_agent, str) or not to_agent.strip()
                    or norm_agent(to_agent) != to_agent or
                    (to_agent != "any" and not self.cfg.known_agent(to_agent))):
                raise HivemindError("Reassignment requires a valid agent ID or any.")
        initial = self._read(doc_id)
        if initial.meta.get("kind") != "handoff":
            raise HivemindError("Not a handoff.")
        if type(expected_version) is not int or expected_version != initial.version:
            raise ConflictError("Version conflict; re-list the handoff before recovery.")
        if initial.meta.get("status") not in ("working", "input-required"):
            raise ConflictError("Only a claimed handoff can be recovered.")
        claimant = initial.meta.get("claimed_by")
        if not claimant:
            raise ConflictError("The handoff has no claimant; repair its state before recovery.")
        project = initial.meta.get("project", "_global")
        if actor not in (claimant, "owner", self.cfg.maintainer(project)):
            raise PermissionDenied("Only the claimant, the operator or the project maintainer can recover it.")
        doc = Doc(dict(initial.meta), initial.body, initial.path)
        history = doc.meta.get("history") or []
        if not isinstance(history, list) or any(not isinstance(event, dict) for event in history):
            raise ConflictError("Invalid handoff history; repair it before recovery.")
        now = now_iso()
        recipient = to_agent if to_agent is not None else doc.meta.get("to_agent", "any")
        action = "reassign" if to_agent is not None else "release"
        event = {"at": now, "by": actor, "status": "submitted", "action": action,
                 "reason": clean_reason, "previous_claimant": claimant,
                 "previous_to_agent": doc.meta.get("to_agent"), "to_agent": recipient}
        doc.meta.pop("claimed_by", None)
        doc.meta.update(status="submitted", to_agent=recipient, recovery_managed=True,
                        updated=now, version=doc.version + 1, history=[*history, event])
        self._session_event(doc.meta, actor, action, clean_reason, "")
        with write_transaction(self, [initial.path]):
            self._checked_current(initial)
            self._save_meta_only(doc)
            self._log("handoff_" + action, actor, doc_id, version=doc.version)
        return {"id": doc_id, "status": "submitted", "version": doc.version,
                "to_agent": recipient, "claimed_by": None, "action": action}

    # ================================================================ digest / stats
    def digest(self, day: str | None = None, project: str | None = None) -> dict:
        """Rows shaped for the Notion 🌙 Nightly Handoff Log (exact property names)."""
        self.maybe_sync()
        tz = zone(self.cfg.timezone)
        d = date.fromisoformat(day) if day else datetime.now(tz).date()
        start = datetime(d.year, d.month, d.day, tzinfo=tz)
        lo, hi = to_iso(start), to_iso(start + timedelta(days=1))
        clauses = ["kind IN ('memory', 'handoff')"]
        params: list = []
        if project:
            clauses.append("project = ?")
            params.append(norm_project(project))
        rows = self.index.docs(" AND ".join(clauses), tuple(params), order="created ASC")
        groups: dict[tuple, list] = {}
        for r in rows:
            meta = json.loads(r["meta_json"] or "{}")
            if r["kind"] == "memory":
                actors = set()
                if lo <= (r["created"] or "") < hi:
                    actors.add(r["agent"])
                for rev in revision_events(meta):
                    if lo <= (rev.get("at") or "") < hi:
                        actors.add(rev.get("by") or r["agent"])
                # Legacy notes have only the last change. A replacement appears on the successor's row.
                if not actors and lo <= (r["updated"] or "") < hi and not meta.get("superseded_by"):
                    actors.add(meta.get("last_editor") or r["agent"])
                for label in sorted({self.cfg.agent_label(a) for a in actors}):
                    groups.setdefault((r["project"], label), []).append((r, None))
            else:
                events = [event for event in (meta.get("history") or []) if lo <= (event.get("at") or "") < hi]
                # Older imported handoffs may not have a transition history.
                if not meta.get("history") and lo <= (r["created"] or "") < hi:
                    events = [{"at": r["created"], "by": r["agent"], "status": "submitted"}]
                for event in events:
                    key = (r["project"], self.cfg.agent_label(event.get("by") or r["agent"]))
                    groups.setdefault(key, []).append((r, event))
        out_rows, md = [], [f"# Hivemind digest {d.isoformat()}"]
        for (proj, label), items in groups.items():
            items.sort(key=lambda pair: (pair[1] or {}).get("at") or pair[0]["updated"] or "")
            mems = [r for r, event in items if r["kind"] == "memory" and r["type"] != "summary"]
            hands = [(r, event) for r, event in items if r["kind"] == "handoff"]
            done = "; ".join(f"[{r['type']}] {r['title']}" for r in mems)
            if not done:
                done = "; ".join(f"{r['title']} ({event.get('status', 'submitted')})" for r, event in hands)
            if any(not (lo <= (r["updated"] or "") < hi) for r, _ in items):
                done = "Current titles for records active that day: " + done
            latest, event = hands[-1] if hands else (None, None)
            body = read_doc(Path(latest["path"])).body if latest and io_path(Path(latest["path"])).exists() else ""
            headline = (mems[-1]["title"] if mems else latest["title"] if latest else "work logged")
            row = {
                "Entry": f"{d.isoformat()} — {truncate(headline, 90)}",
                "date:Date:start": d.isoformat(), "date:Date:is_datetime": 0,
                "Assistant / Account": label, "Project": self.cfg.notion_project(proj),
                "What was done": truncate(done, 1900),
                "Stopped at": truncate(section(body, "Stopped at") or (mems[-1]["title"] if mems else ""), 1900),
                "Next step": truncate(section(body, "Next step"), 1900),
                "Next owner": (self.cfg.agent_label(latest["to_agent"]) if latest and latest["to_agent"] != "any"
                               else "Unassigned"),
                "Work status": NOTION_STATUS.get(event.get("status"), "Completed") if event else "Completed",
            }
            evidence = "\n".join(f"- {r['id']} · {r['title']}" for r, _ in items)
            out_rows.append({"properties": row, "content": f"## Evidence (Hivemind ids; current titles and handoff details)\n\n{evidence}",
                             "project": proj, "agent_label": label})
            md.append(f"\n## {row['Project']} · {label}\n- Done: {row['What was done']}\n- Next: {row['Next step'] or '—'} "
                      f"({row['Next owner']}, {row['Work status']})")
        return {"date": d.isoformat(), "notion_data_source": self.cfg.notion.get("handoff_log"),
                "rows": out_rows, "markdown": "\n".join(md)}

    # ================================================================ deletion / integrity
    def forget(self, doc_id: str, *, agent: str | None = None, reason: str = "") -> dict:
        """Move a record to trash and remove its index row as one recoverable operation."""
        agent = self._writer(agent)
        initial = self._read(doc_id)
        if initial.meta.get("kind") == "source":
            raise HivemindError("Sources are read-only mirrors; delete the file in its source folder instead.")
        trash_path = self.cfg.home / ".trash" / f"{new_id('trash')}-{initial.path.name}"
        with write_transaction(self, [initial.path, trash_path]):
            doc = self._checked_current(initial)
            owner = norm_agent(doc.meta.get("agent") or doc.meta.get("from_agent"))
            if agent not in ("owner", owner):
                raise PermissionDenied(f"Only the operator or the author ({owner}) can delete {doc_id}. Archive it instead.")
            raw = io_path(doc.path).read_bytes()
            content_hash = hashlib.sha256(raw).hexdigest()
            text = raw.decode("utf-8")
            intend(trash_path, text)
            atomic_write(trash_path, text)
            intend_delete(doc.path)
            io_path(doc.path).unlink()
            self.index.delete(doc_id)
            self._log("forget", agent, doc_id, reason=redact(reason)[0], content_hash=content_hash)
        return {"status": "deleted", "id": doc_id, "tombstone": True}

    def verify_index(self, *, sync_first: bool = True) -> dict:
        """Check disk coverage, chunks, FTS coverage and vector dimensions."""
        sync = self.sync() if sync_first else {"errors": []}
        expected = {str(path): hashlib.sha256(io_path(path).read_bytes()).hexdigest()
                    for _, root, _, pattern in self._roots() for path in self._iter_files(root, pattern)}
        actual = {p: r["content_hash"] for p, r in self.index.path_map().items()}
        missing = sorted(set(expected) - set(actual))
        stale = sorted(set(actual) - set(expected))
        changed = sorted(p for p in set(expected) & set(actual) if expected[p] != actual[p])
        db = self.index.db
        orphans = db.execute("SELECT COUNT(*) FROM chunks WHERE doc_id NOT IN (SELECT id FROM docs)").fetchone()[0]
        missing_chunks = db.execute("SELECT COUNT(*) FROM docs d WHERE NOT EXISTS (SELECT 1 FROM chunks c WHERE c.doc_id=d.id)").fetchone()[0]
        missing_fts = db.execute("SELECT COUNT(*) FROM chunks c WHERE NOT EXISTS (SELECT 1 FROM chunks_fts f WHERE f.rowid=c.id)").fetchone()[0]
        orphan_fts = db.execute("SELECT COUNT(*) FROM chunks_fts f WHERE NOT EXISTS (SELECT 1 FROM chunks c WHERE c.id=f.rowid)").fetchone()[0]
        bad_fts = db.execute("""SELECT COUNT(*) FROM chunks c JOIN docs d ON d.id=c.doc_id
            JOIN chunks_fts f ON f.rowid=c.id WHERE f.title IS NOT COALESCE(d.title, '')
            OR f.body IS NOT COALESCE(c.ctx, '') || char(10) || COALESCE(c.text, '')
            OR f.tags IS NOT COALESCE(d.tags, '')""").fetchone()[0]
        bad_chunks, bad_metadata = [], []
        for kind, root, src, pattern in self._roots():
            for path in self._iter_files(root, pattern):
                row = actual.get(str(path))
                if row is None:
                    continue
                try:
                    raw = io_path(path).read_bytes()
                    text = raw.decode("utf-8", errors="replace" if kind == "source" else "strict").replace("\r\n", "\n").replace("\r", "\n")
                    doc = self._prepare(kind, root, src, path, text)
                    indexed_doc = self.index.doc(doc.id)
                    expected_doc = self._row(doc, text)
                    if indexed_doc is None or any(
                        indexed_doc[key] != value for key, value in expected_doc.items()
                        if key not in {"mtime", "content_hash", "meta_json", "_index_settings"}
                    ) or json.loads(indexed_doc["meta_json"]) != json.loads(expected_doc["meta_json"]):
                        bad_metadata.append(str(path))
                    indexed = db.execute(
                        "SELECT c.ord, c.text FROM chunks c JOIN docs d ON d.id=c.doc_id "
                        "WHERE d.path=? ORDER BY c.ord", (str(path),)
                    ).fetchall()
                    expected_chunks = chunk_markdown(doc.body, self.cfg.chunk_chars, self.cfg.chunk_overlap)
                    if [(r["ord"], r["text"]) for r in indexed] != [(i, part[1]) for i, part in enumerate(expected_chunks)]:
                        bad_chunks.append(str(path))
                except Exception as e:
                    sync["errors"].append(f"{path}: {e}")
        dimensions = [r[0] for r in db.execute("SELECT DISTINCT length(embedding) FROM chunks")]
        expected_dim = getattr(self.embedder, "dim", None)
        bad_vectors = any(d is None or d == 0 or d % 4 or (expected_dim and d != expected_dim * 4) for d in dimensions) or len(dimensions) > 1
        ok = not any((missing, stale, changed, orphans, missing_chunks, missing_fts, orphan_fts,
                      bad_vectors, bad_fts, bad_chunks, bad_metadata, sync["errors"],
                      self.index.get_meta("index_pending") is not None))
        return {"ok": ok, "files": len(expected), "indexed": len(actual), "missing": missing, "stale": stale,
                "changed": changed, "orphan_chunks": orphans, "missing_chunks": missing_chunks,
                "missing_fts": missing_fts, "orphan_fts": orphan_fts, "bad_fts": bad_fts, "bad_chunks": bad_chunks,
                "bad_metadata": bad_metadata, "bad_vectors": bool(bad_vectors),
                "errors": sync["errors"]}

    def verify_clean(self) -> dict:
        """Compare a fresh temporary index with the live index without changing the store."""
        errors, mismatches = [], []
        db = self.index.db
        from .embed import OpenAIEmbedder, VoyageEmbedder, OllamaEmbedder
        if (isinstance(self.embedder, (OpenAIEmbedder, VoyageEmbedder, OllamaEmbedder)) or
                ((self.cfg.embedder or "hash").lower() in {"openai", "voyage", "ollama"}
                and not (getattr(self.embedder, 'policy_fallback_from', None) and not models_allowed(self.cfg, None)))):
            return {"ok": False, "files": 0, "mismatches": [],
                    "errors": ["clean verification does not call remote embedders"]}
        if getattr(self.embedder, "fallback_from", None):
            return {"ok": False, "files": 0, "mismatches": [],
                    "errors": ["configured embedder is unavailable; refusing fallback verification"]}
        generation = db.execute("SELECT value FROM meta WHERE key='generation'").fetchone()
        generation = generation[0] if generation else None
        snapshots = {}
        journal = self.cfg.db_path.parent / ".write-journal"
        if io_path(journal).exists() and any(io_path(journal).glob("*.json")):
            errors.append("pending write journal exists; recover the store before verification")
        settings = self._index_settings()
        with tempfile.TemporaryDirectory(prefix="hivemind-verify-") as tmp:
            rebuilt = Index(Path(tmp) / "rebuilt.sqlite")
            try:
                ids = set()
                for kind, root, src, pattern in self._roots():
                    for path in self._iter_files(root, pattern):
                        try:
                            raw = io_path(path).read_bytes()
                            snapshots[str(path)] = hashlib.sha256(raw).hexdigest()
                            text = raw.decode("utf-8", errors="replace" if kind == "source" else "strict").replace("\r\n", "\n").replace("\r", "\n")
                            if kind != "source" and not parse_markdown(text)[0].get("id"):
                                raise ValueError("missing managed document ID; run sync first")
                            doc = self._prepare(kind, root, src, path, text)
                            if doc.id in ids:
                                raise ValueError(f"duplicate document ID: {doc.id}")
                            ids.add(doc.id)
                            # The deterministic portion is shared with normal indexing; no LLM call.
                            chunks = self._chunk_parts(doc.meta, doc.body)
                            vectors = self.embedder.embed([f"{c['ctx']}\n{c['text']}" for c in chunks], kind="document")
                            if len(vectors) != len(chunks):
                                raise ValueError("embedder returned the wrong number of vectors")
                            for c, vector in zip(chunks, vectors):
                                c["embedding"] = vector
                            row = self._row(doc, text)
                            row["content_hash"] = snapshots[str(path)]
                            with rebuilt.transaction():
                                rebuilt.upsert(row, chunks)
                        except Exception as exc:
                            errors.append(f"{path}: {exc}")
                expected = {r["path"]: (r["id"], r["content_hash"]) for r in rebuilt.db.execute("SELECT id,path,content_hash FROM docs")}
                actual = {r["path"]: (r["id"], r["content_hash"]) for r in db.execute("SELECT id,path,content_hash FROM docs")}
                for path in sorted(set(expected) | set(actual)):
                    if expected.get(path) != actual.get(path):
                        mismatches.append(f"document ID/hash differs: {path}")
                fields = ("id", "kind", "type", "project", "title", "status", "agent", "to_agent",
                          "claimed_by", "priority", "tags", "importance", "path", "created", "updated",
                          "version", "content_hash", "dedupe_hash", "source_key", "meta_json")
                for path in sorted(set(expected) & set(actual)):
                    left = db.execute("SELECT * FROM docs WHERE path=?", (path,)).fetchone()
                    right = rebuilt.db.execute("SELECT * FROM docs WHERE path=?", (path,)).fetchone()
                    if any(left[key] != right[key] for key in fields):
                        mismatches.append(f"document metadata differs: {path}")
                expected_contexts = {(r[0], r[1]): r[2] for r in rebuilt.db.execute("SELECT doc_id,ord,ctx FROM chunks")}
                chunk_counts = {r[0]: r[1] for r in rebuilt.db.execute("SELECT doc_id,COUNT(*) FROM chunks GROUP BY doc_id")}
                contextual = bool(self.cfg.features.get("contextualize_chunks") and self.cfg.llm_enabled)
                for doc_id, ordinal, ctx in db.execute("SELECT doc_id,ord,ctx FROM chunks"):
                    expected_ctx = expected_contexts.get((doc_id, ordinal))
                    allow_extra = contextual and chunk_counts.get(doc_id, 0) > 1
                    if expected_ctx is None or (ctx != expected_ctx and not
                            (allow_extra and isinstance(ctx, str) and ctx.startswith(expected_ctx + "\n"))):
                        mismatches.append(f"chunk context differs: {doc_id} chunk {ordinal}")
                # Preserve all chunks, including duplicate ordinals, in the comparison.
                def chunk_rows(conn):
                    return [tuple(r) for r in conn.execute(
                        "SELECT doc_id, ord, text, length(embedding) FROM chunks ORDER BY doc_id, ord, text")]
                if chunk_rows(db) != chunk_rows(rebuilt.db):
                    mismatches.append("chunk contents or vector dimensions differ from rebuilt index")
                dimensions = [r[0] for r in rebuilt.db.execute("SELECT length(embedding) FROM chunks")]
                if any(d is None or d <= 0 or d % 4 for d in dimensions) or len(set(dimensions)) > 1:
                    errors.append("configured embedder returned invalid or inconsistent vector dimensions")
                bad_fts = db.execute("""SELECT COUNT(*) FROM chunks c JOIN docs d ON d.id=c.doc_id
                    LEFT JOIN chunks_fts f ON f.rowid=c.id WHERE f.rowid IS NULL
                    OR f.title IS NOT COALESCE(d.title, '')
                    OR f.body IS NOT COALESCE(c.ctx, '') || char(10) || COALESCE(c.text, '')
                    OR f.tags IS NOT COALESCE(d.tags, '')""").fetchone()[0]
                orphan_fts = db.execute("SELECT COUNT(*) FROM chunks_fts f WHERE NOT EXISTS (SELECT 1 FROM chunks c WHERE c.id=f.rowid)").fetchone()[0]
                if bad_fts or orphan_fts:
                    mismatches.append(f"FTS coverage/content: {bad_fts} missing or incorrect, {orphan_fts} orphaned")
                missing_settings = db.execute("SELECT COUNT(*) FROM docs d LEFT JOIN doc_index_settings s ON s.doc_id=d.id WHERE s.settings IS NULL OR s.settings != ?", (settings,)).fetchone()[0]
                if missing_settings:
                    mismatches.append(f"index settings incomplete or different for {missing_settings} documents")
                orphan_settings = db.execute("SELECT COUNT(*) FROM doc_index_settings s WHERE NOT EXISTS (SELECT 1 FROM docs d WHERE d.id=s.doc_id)").fetchone()[0]
                if orphan_settings:
                    mismatches.append(f"orphan index settings: {orphan_settings}")
                global_settings = db.execute("SELECT value FROM meta WHERE key='index_settings'").fetchone()
                if not global_settings or global_settings[0] != settings:
                    mismatches.append("global index settings differ; run reindex and retry")
                if db.execute("SELECT 1 FROM meta WHERE key='index_pending'").fetchone():
                    mismatches.append("index rebuild is pending; run reindex and retry")
            finally:
                rebuilt.db.close()
        try:
            current_paths = {str(path) for _, root, _, pattern in self._roots() for path in self._iter_files(root, pattern)}
            if current_paths != set(snapshots) or any(hashlib.sha256(io_path(Path(path)).read_bytes()).hexdigest() != digest for path, digest in snapshots.items()):
                errors.append("source files changed during verification; retry")
        except OSError as exc:
            errors.append(f"source files changed during verification: {exc}")
        current_generation = db.execute("SELECT value FROM meta WHERE key='generation'").fetchone()
        if (current_generation[0] if current_generation else None) != generation:
            errors.append("index changed during verification; retry")
        return {"ok": not errors and not mismatches, "files": len(snapshots), "mismatches": mismatches, "errors": errors}

    def stats(self) -> dict:
        c = self.index.counts()
        return {"home": str(self.cfg.home), "embedder": self.embedder.name, "llm_enabled": self.llm.enabled,
                "features": {k: bool(v) and self.llm.enabled for k, v in self.cfg.features.items()},
                "roles": self.cfg.roles, "read_only": self.cfg.read_only, "strict_agents": self.cfg.strict_agents,
                "strict_projects": self.cfg.strict_projects, **c}


def verify_index_readonly(home: Path, db=None) -> dict:
    """Compare a stable read-only index snapshot with files without syncing or loading a model."""
    import sqlite3
    import threading
    import re
    from types import SimpleNamespace
    from .health import readonly_index_snapshot

    home = Path(home).expanduser().absolute()
    cfg = load_config(home)
    journal = io_path(cfg.db_path.parent / ".write-journal")

    def pending():
        return journal.exists() and any(journal.glob("*.json"))

    if pending():
        raise HivemindError("Index integrity unavailable while a write journal is pending")
    if db is None:
        with readonly_index_snapshot(home) as snapshot:
            return verify_index_readonly(home, snapshot)
    if db is not None:
        db.row_factory = sqlite3.Row
        index = Index.__new__(Index)
        index.db = db
        index._lock = threading.RLock()
        index._depth = 0
        hm = Hivemind.__new__(Hivemind)
        sample = db.execute("SELECT path FROM docs WHERE kind IN ('memory', 'handoff') LIMIT 1").fetchone()
        if sample and not Path(sample[0]).is_absolute():
            cfg.home = Path(os.path.relpath(home, Path.cwd()))
        hm.cfg, hm.index = cfg, index
        name = index.get_meta("embedder") or "unknown"
        match = re.fullmatch(r"hash-v1-([1-9][0-9]*)", name)
        hm.embedder = SimpleNamespace(name=name, dim=int(match.group(1)) if match else None)
        for root in [cfg.memory_dir, cfg.handoff_dir, *(source.path for source in cfg.sources)]:
            if str(root).replace("/", "\\").startswith("\\\\"):
                raise HivemindError("Index verification unavailable for network roots")
        result = hm.verify_index(sync_first=False)
        provider = (cfg.embedder or "hash").lower()
        defaults = {"fastembed": "BAAI/bge-small-en-v1.5", "ollama": "nomic-embed-text",
                    "voyage": "voyage-3.5-lite", "openai": "text-embedding-3-small"}
        if provider == "hash" or (provider in {"openai", "voyage", "ollama"} and not models_allowed(cfg, None)):
            expected_name = "hash-v1-512"
        elif provider in defaults:
            expected_name = f"{provider}:{cfg.embed_model or defaults[provider]}"
        else:
            expected_name = None
        result["bad_embedder"] = expected_name is None or name != expected_name
        hm.embedder = SimpleNamespace(name=expected_name)
        expected_settings = hm._index_settings()
        global_settings = index.get_meta("index_settings")
        bad_rows = db.execute("SELECT COUNT(*) FROM docs d LEFT JOIN doc_index_settings s ON s.doc_id=d.id "
                              "WHERE s.settings IS NULL OR s.settings != ?", (expected_settings,)).fetchone()[0]
        orphans = db.execute("SELECT COUNT(*) FROM doc_index_settings s LEFT JOIN docs d ON d.id=s.doc_id "
                             "WHERE d.id IS NULL").fetchone()[0]
        result["bad_index_settings"] = bad_rows + orphans + int(global_settings != expected_settings)
        result["ok"] = result["ok"] and not result["bad_embedder"] and not result["bad_index_settings"]
        if pending():
            raise HivemindError("Write journal appeared during verification; retry")
        return result
