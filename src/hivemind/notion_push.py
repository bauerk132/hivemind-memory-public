"""Push the nightly report (and rows for agents that didn't log themselves) to the 🌙 Nightly Handoff Log.

Uses the public Notion API with an internal-integration token from the OS keychain. Idempotent: a local
state file maps each logical row to its page, so re-runs update pages instead of duplicating them.
"""

from __future__ import annotations

import json
import hashlib
import os
import sqlite3
import time
import urllib.error
import urllib.request

from .errors import HivemindError
from .pathio import io_path
from .store import atomic_write

API = "https://api.notion.com/v1"
NOTION_VERSION = "2025-09-03"
ICON = "🐝"
REPORT_TITLE = "Hivemind nightly report"
TEXT_LIMIT = 2000
SELECTS = ("Assistant / Account", "Project", "Next owner", "Work status")
TEXTS = ("What was done", "Stopped at", "Next step")
DEFAULT_OPTIONS = {  # snapshot of the log's schema; refreshed from the API on every run
    "Assistant / Account": {"Claude", "ChatGPT", "Codex", "OpenCode", "Antigravity", "Lovable", "the operator"},
    "Project": {"Agent operations", "Other project", "Sample operations", "Sample board", "Sample dashboard", "Sample simulator",
                "Sample website", "Sample project", "School", "Other"},
    "Next owner": {"the operator", "Claude", "ChatGPT", "Codex", "OpenCode", "Antigravity", "Unassigned"},
    "Work status": {"Completed", "In progress", "Needs verification", "Blocked", "Planned"},
}


class NotionAPIError(HivemindError):
    def __init__(self, status: int, message: str):
        super().__init__(f"Notion API {status}: {message}")
        self.status = status


def urllib_transport(method: str, url: str, headers: dict, body: bytes | None, timeout: float = 60):
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read()


class NotionClient:
    def __init__(self, token: str, transport=None, *, max_retries: int = 4, sleep=time.sleep):
        if not token:
            raise HivemindError("No Notion token. Run: hivemind secrets set notion-token")
        self.token, self.transport, self.max_retries, self.sleep = token, transport or urllib_transport, max_retries, sleep
        self.calls = 0

    def request(self, method: str, path: str, body: dict | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self.token}", "Notion-Version": NOTION_VERSION,
                   "Content-Type": "application/json"}
        data = json.dumps(body).encode() if body is not None else None
        for attempt in range(self.max_retries + 1):
            self.calls += 1
            status, h, raw = self.transport(method, f"{API}{path}", headers, data)
            if status == 429 or status >= 500:
                # A write may have been applied even if its response failed.
                # The exporter records an intent before writing and resolves it
                # conservatively rather than automatically duplicating a write.
                if method in ("POST", "PATCH", "DELETE") and not path.endswith("/query"):
                    raise NotionAPIError(status, "write outcome uncertain; manual reconciliation required")
                if attempt == self.max_retries:
                    break
                wait = float({k.lower(): v for k, v in (h or {}).items()}.get("retry-after", 2 ** attempt))
                self.sleep(min(wait, 60))
                continue
            payload = json.loads(raw or b"{}")
            if status >= 400:
                raise NotionAPIError(status, payload.get("message") or payload.get("code") or "error")
            return payload
        raise NotionAPIError(status, "gave up after retries")

    # ---- endpoints -----------------------------------------------------
    def select_options(self, data_source_id: str) -> dict[str, set]:
        props = self.request("GET", f"/data_sources/{data_source_id}").get("properties", {})
        out = {}
        for name in SELECTS:
            p = props.get(name) or {}
            opts = (p.get(p.get("type") or "select") or {}).get("options") or []
            if opts:
                out[name] = {o["name"] for o in opts}
        return out

    def query(self, data_source_id: str, filter_: dict) -> list[dict]:
        res, cursor = [], None
        while True:
            body = {"filter": filter_, "page_size": 100, **({"start_cursor": cursor} if cursor else {})}
            page = self.request("POST", f"/data_sources/{data_source_id}/query", body)
            res += page.get("results", [])
            if not page.get("has_more"):
                return res
            cursor = page.get("next_cursor")

# ---- payload builders ----------------------------------------------------
def rich(text: str) -> list[dict]:
    text = text or ""
    return [{"type": "text", "text": {"content": text[i:i + TEXT_LIMIT]}} for i in range(0, len(text), TEXT_LIMIT)][:100]


def to_properties(row: dict, options: dict[str, set], warnings: list) -> dict:
    props = {"Entry": {"title": rich(row.get("Entry", ""))[:1]}}
    if row.get("date:Date:start"):
        props["Date"] = {"date": {"start": row["date:Date:start"]}}
    for name in TEXTS:
        props[name] = {"rich_text": rich(row.get(name) or "")}
    for name in SELECTS:
        v = row.get(name)
        if not v:
            continue
        if v in options.get(name, DEFAULT_OPTIONS[name]):
            props[name] = {"select": {"name": v}}
        else:  # never invent select options in the operator's schema
            warnings.append(f"'{v}' is not a '{name}' option in the log; left blank")
    return props


def _block(kind: str, text: str) -> dict:
    return {"object": "block", "type": kind, kind: {"rich_text": rich(text)}}


def md_to_blocks(md: str) -> list[dict]:
    blocks, code = [], None
    for line in (md or "").splitlines():
        if line.startswith("```"):
            if code is None:
                code = {"language": line[3:].strip() or "plain text", "lines": []}
            else:
                blocks.append({"object": "block", "type": "code",
                               "code": {"language": code["language"], "rich_text": rich("\n".join(code["lines"]))}})
                code = None
            continue
        if code is not None:
            code["lines"].append(line)
        elif not line.strip():
            continue
        elif line.startswith("### "):
            blocks.append(_block("heading_3", line[4:]))
        elif line.startswith("## "):
            blocks.append(_block("heading_2", line[3:]))
        elif line.startswith("# "):
            blocks.append(_block("heading_1", line[2:]))
        elif line.lstrip().startswith(("- ", "* ")):
            blocks.append(_block("bulleted_list_item", line.lstrip()[2:]))
        else:
            blocks.append(_block("paragraph", line))
    if code is not None:
        blocks.append({"object": "block", "type": "code",
                       "code": {"language": code["language"], "rich_text": rich("\n".join(code["lines"]))}})
    return blocks


def _title(page: dict) -> str:
    for p in (page.get("properties") or {}).values():
        if p.get("type") == "title":
            return "".join(t.get("plain_text") or t.get("text", {}).get("content", "") for t in p.get("title", []))
    return ""


def _select(page: dict, name: str) -> str | None:
    p = (page.get("properties") or {}).get(name) or {}
    return (p.get("select") or {}).get("name")


def _is_ours(page: dict) -> bool:
    return (page.get("icon") or {}).get("emoji") == ICON


def _contains(actual, expected):
    """Notion adds read-only fields; all submitted fields must still match."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and _contains(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(_contains(a, b) for a, b in zip(actual, expected))
    return actual == expected


def _parent_id(page):
    parent = page.get("parent") or {}
    return str(parent.get("data_source_id") or "").replace("-", "").lower()


class Exporter:
    """Upserts rows into the log. State: ~/.hivemind/log/notion-export.json."""

    def __init__(self, cfg, client: NotionClient):
        self.cfg, self.client = cfg, client
        ds = (cfg.notion.get("handoff_log") or "").replace("collection://", "")
        if not ds:
            raise HivemindError("[notion] handoff_log is not set in hivemind.toml")
        self.ds = ds
        self.state_path = io_path(cfg.home / "log" / "notion-export.json")
        self.state = json.loads(self.state_path.read_text(encoding="utf-8")) if self.state_path.exists() else {}
        self.state.setdefault("pages", {})
        self._normalize_deliveries()
        self.warnings: list[str] = []
        try:
            self.options = {**DEFAULT_OPTIONS, **client.select_options(ds)}
        except NotionAPIError as e:
            if e.status in (401, 403, 404):
                raise HivemindError(
                    f"{e}. Share the 🌙 Nightly Handoff Log with your Hivemind integration "
                    "(••• → Connections) and check the token.") from e
            self.options = dict(DEFAULT_OPTIONS)
            self.warnings.append(f"schema read failed ({e}); using built-in option list")

    def save(self) -> None:
        # Upserts persist while holding the interprocess lock. A stale exporter
        # must never overwrite another process's newer state at shutdown.
        pass

    def _save_locked(self) -> None:
        atomic_write(self.state_path, json.dumps(self.state, indent=2, sort_keys=True))
        if os.name != "nt":
            fd = os.open(self.state_path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def delivery_key(self, key: str) -> str:
        return self.ds.replace("-", "").lower() + "|" + key

    def _normalize_deliveries(self) -> None:
        normalized = {}
        for key, value in self.state.get("deliveries", {}).items():
            destination, sep, row_key = key.partition("|")
            if not sep:
                raise HivemindError("Malformed Notion delivery key")
            canonical = destination.replace("-", "").lower() + "|" + row_key
            if canonical in normalized:
                raise HivemindError("Conflicting Notion delivery records require reconciliation")
            normalized[canonical] = value
        self.state["deliveries"] = normalized

    def _write_with_intent(self, record, method, path, body, *, safe_reject=False):
        try:
            return self.client.request(method, path, body)
        except NotionAPIError as exc:
            # These responses reject the request. Only clear the intent when
            # no earlier batch in this generation needs reconciliation.
            if safe_reject and exc.status in (400, 403, 404):
                record.pop("pending", None)
                self._save_locked()
            raise

    def _lock(self):
        lock_path = io_path(self.cfg.home / "index" / ".notion-export-lock.sqlite3")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(str(lock_path), timeout=30, isolation_level=None)
        db.execute("BEGIN IMMEDIATE")
        return db

    def resolve_pending(self, key: str, digest: str, decision: str, *, destination: str, confirmed: bool = False,
                        page_id: str | None = None) -> None:
        """Resolve a reviewed intent. Never infer that an ambiguous write failed."""
        if not confirmed:
            raise HivemindError("Explicit operator confirmation is required")
        if destination.replace("-", "").lower() != self.ds.replace("-", "").lower():
            raise HivemindError("Destination does not match configured data source")
        lock = self._lock()
        try:
            self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
            self._normalize_deliveries()
            record = self.state["deliveries"].get(self.delivery_key(key))
            pending = (record or {}).get("pending") or {}
            if not pending or pending.get("digest") != digest:
                raise HivemindError("Pending delivery or digest does not match")
            if decision == "confirmed_absent":
                # Earlier successful batches or later phases make a simple
                # retry unsafe even when the last request was not applied.
                if pending.get("operation") not in ("create_page", "generation") or pending.get("batch", 0) != 0 or pending.get("block_ids"):
                    raise HivemindError("Partial generation requires manual reconciliation")
                if page_id is not None and page_id != record.get("page_id"):
                    raise HivemindError("Page identity does not match pending delivery")
            elif decision == "attach_created_page":
                if pending.get("operation") != "create_page" or not page_id or record.get("page_id"):
                    raise HivemindError("Intent is not an unattached page creation")
                page = self.client.request("GET", f"/pages/{page_id}")
                if (_parent_id(page) != self.ds.replace("-", "").lower() or not _is_ours(page)
                        or page.get("archived") or page.get("in_trash")):
                    raise HivemindError("Page is not an active Hivemind page in this destination")
                children = self.client.request("GET", f"/blocks/{page_id}/children?page_size=100")
                if children.get("results") or children.get("has_more"):
                    raise HivemindError("Created page is not empty; manual reconciliation required")
                record["page_id"] = page_id
                self.state.setdefault("pages", {})[key] = page_id
            else:
                raise HivemindError("Unknown reconciliation decision")
            record.pop("pending")
            self._save_locked()
        finally:
            lock.rollback()
            lock.close()

    def rows_on(self, day: str) -> list[dict]:
        return self.client.query(self.ds, {"property": "Date", "date": {"equals": day}})

    def upsert(self, key: str, row: dict, body_md: str, *, find=None) -> tuple[str, str]:
        lock = self._lock()
        try:
            self.state = json.loads(self.state_path.read_text(encoding="utf-8")) if self.state_path.exists() else {}
            self.state.setdefault("pages", {})
            self._normalize_deliveries()
            record = self.state["deliveries"].setdefault(self.delivery_key(key), {})
            if "pending" in record:
                raise HivemindError(f"Notion delivery {key} needs manual reconciliation before retry")
            props = to_properties(row, self.options, self.warnings)
            blocks = md_to_blocks(body_md)
            digest = hashlib.sha256(json.dumps({"properties": props, "blocks": blocks}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            page_id = record.get("page_id")
            expected_parent = self.ds.replace("-", "").lower()
            if not page_id and self.state["pages"].get(key):
                legacy_id = self.state["pages"][key]
                legacy_page = self.client.request("GET", f"/pages/{legacy_id}")
                parent_id = _parent_id(legacy_page)
                if not parent_id or legacy_page.get("archived") or legacy_page.get("in_trash"):
                    raise HivemindError(f"Cannot verify legacy Notion page for {key}")
                if parent_id == expected_parent:
                    page_id = legacy_id
            if not page_id and find:
                candidates = [p for p in find() if _is_ours(p)]
                if len(candidates) > 1:
                    raise HivemindError(f"Multiple Notion pages match {key}; manual reconciliation required")
                if candidates:
                    raise HivemindError(f"Cannot establish stable identity for existing Notion page for {key}")
            if page_id:
                record["page_id"] = page_id
                self._save_locked()
            created = False
            if not page_id:
                record["pending"] = {"operation": "create_page", "digest": digest}
                self._save_locked()
                page = self._write_with_intent(record, "POST", "/pages", {"parent": {"type": "data_source_id", "data_source_id": self.ds},
                    "icon": {"type": "emoji", "emoji": ICON}, "properties": props, "children": []}, safe_reject=True)
                page_id = page["id"]
                record["page_id"] = page_id
                self.state["pages"][key] = page_id
                record.pop("pending")
                self._save_locked()
                created = True
            # Access must be confirmed even for no-op replays. In particular,
            # 404 may be a permission change rather than a deleted page.
            remote_page = self.client.request("GET", f"/pages/{page_id}")
            if remote_page.get("archived") or remote_page.get("in_trash"):
                raise HivemindError(f"Notion page for {key} is in trash; manual reconciliation required")
            if _parent_id(remote_page) != expected_parent:
                raise HivemindError(f"Notion page for {key} no longer belongs to this destination")
            if record.get("completed_digest") == digest:
                return "updated", page_id
            marker = _block("paragraph", "Hivemind generation " + digest)
            # Properties on an existing page may have been edited by a person.
            # Publish the current generated values in the new generation instead
            # of attempting a read/compare/write without server-side CAS.
            summary = [_block("heading_3", "Generated properties for this generation")]
            for name in props:
                value = row.get("date:Date:start") if name == "Date" else row.get(name)
                summary.append(_block("paragraph", f"{name}: {value or ''}"))
            generation = [marker] + summary + blocks
            previous_marker = record.get("marker")
            record["pending"] = {"operation": "generation", "page_id": page_id, "digest": digest, "batch": 0}
            self._save_locked()
            block_ids, observed = [], []
            for i in range(0, len(generation), 100):
                batch = generation[i:i + 100]
                record["pending"]["batch"] = i // 100
                self._save_locked()
                response = self._write_with_intent(record, "PATCH", f"/blocks/{page_id}/children", {"children": batch}, safe_reject=i == 0)
                returned = response.get("results", [])
                if response.get("has_more") or len(returned) != len(batch) or any(not b.get("id") for b in returned):
                    raise HivemindError(f"Notion append response incomplete for {key}; manual reconciliation required")
                if (len({b["id"] for b in returned} | set(block_ids)) != len(returned) + len(block_ids)
                        or any(not _contains(got, want) for got, want in zip(returned, batch))):
                    raise HivemindError(f"Notion append response does not match {key}; manual reconciliation required")
                block_ids.extend(b["id"] for b in returned)
                observed.extend(returned)
                record["pending"]["block_ids"] = block_ids
                self._save_locked()
            cursor, found, listed_ids = None, {}, []
            while True:
                q = f"?page_size=100{'&start_cursor=' + cursor if cursor else ''}"
                result = self.client.request("GET", f"/blocks/{page_id}/children{q}")
                found.update({b["id"]: b for b in result.get("results", [])})
                listed_ids.extend(b["id"] for b in result.get("results", []))
                if not result.get("has_more"):
                    break
                cursor = result.get("next_cursor")
                if not cursor:
                    raise HivemindError("Notion pagination missing cursor")
            if [item for item in listed_ids if item in set(block_ids)] != block_ids:
                raise HivemindError(f"Notion generation order or identity mismatch for {key}")
            for block_id, expected in zip(block_ids, observed):
                actual = found.get(block_id) or {}
                if (actual.get("type") != expected.get("type") or
                        actual.get(expected.get("type")) != expected.get(expected.get("type")) or
                        actual.get("has_children", False) != expected.get("has_children", False)):
                    raise HivemindError(f"Notion generation readback mismatch for {key}; manual reconciliation required")
            if previous_marker:
                notice = _block("paragraph", "This generation supersedes Hivemind generation "
                                + previous_marker["digest"] + "; earlier content remains unchanged.")
                record["pending"]["operation"] = "retirement_notice"
                self._save_locked()
                response = self.client.request("PATCH", f"/blocks/{page_id}/children", {"children": [notice]})
                items = response.get("results", [])
                if response.get("has_more") or len(items) != 1 or not items[0].get("id") or not _contains(items[0], notice):
                    raise HivemindError(f"Notion retirement notice response incomplete for {key}")
                notice_id = items[0]["id"]
                if notice_id in found:
                    raise HivemindError(f"Notion retirement notice identity conflict for {key}")
                record["pending"]["notice_id"] = notice_id
                self._save_locked()
                cursor, verified = None, None
                while True:
                    q = f"?page_size=100{'&start_cursor=' + cursor if cursor else ''}"
                    page = self.client.request("GET", f"/blocks/{page_id}/children{q}")
                    for item in page.get("results", []):
                        if item.get("id") == notice_id:
                            if verified is not None:
                                raise HivemindError("Duplicate retirement notice identity")
                            verified = item
                    if not page.get("has_more"):
                        break
                    cursor = page.get("next_cursor")
                    if not cursor:
                        raise HivemindError("Notion pagination missing cursor")
                if (not verified or verified.get("type") != items[0].get("type")
                        or verified.get("paragraph") != items[0].get("paragraph")
                        or verified.get("has_children", False) != items[0].get("has_children", False)):
                    raise HivemindError(f"Notion retirement notice readback mismatch for {key}")
            record["marker"] = {"id": block_ids[0], "content": found[block_ids[0]]["paragraph"], "digest": digest}
            record["completed_digest"] = digest
            record.pop("pending")
            self._save_locked()
            return ("created" if created else "updated"), page_id
        finally:
            lock.rollback()
            lock.close()

    def export_gap_rows(self, day: str, digest_rows: list[dict], bodies: dict, mode: str = "fill-gaps",
                        existing: list[dict] | None = None) -> list[dict]:
        """mode: fill-gaps = only (Project, Assistant) pairs nobody logged by hand; all; none."""
        if mode == "none" or not digest_rows:
            return []
        existing = self.rows_on(day) if existing is None else existing
        manual = {(_select(p, "Project"), _select(p, "Assistant / Account")) for p in existing if not _is_ours(p)}
        out = []
        for r in digest_rows:
            props = r["properties"]
            pair = (props["Project"], props["Assistant / Account"])
            key = f"{day}|{r.get('project', props['Project'])}|{props['Assistant / Account']}"
            if mode == "fill-gaps" and pair in manual:
                out.append({"key": key, "action": "skipped (already logged by the agent)"})
                continue
            ours = [p for p in existing if _is_ours(p) and (_select(p, "Project"), _select(p, "Assistant / Account")) == pair]
            action, pid = self.upsert(key, props, bodies.get(key, r.get("content", "")), find=lambda o=ours: o)
            out.append({"key": key, "action": action, "page_id": pid})
        return out

    def export_report(self, day: str, row: dict, body_md: str) -> dict:
        key = f"{day}|report"

        def find():
            return [p for p in self.rows_on(day) if REPORT_TITLE in _title(p)]

        action, pid = self.upsert(key, row, body_md, find=find)
        return {"key": key, "action": action, "page_id": pid}
