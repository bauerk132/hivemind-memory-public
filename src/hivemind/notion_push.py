"""Push the nightly report (and rows for agents that didn't log themselves) to the 🌙 Nightly Handoff Log.

Uses the public Notion API with an internal-integration token from the OS keychain. Idempotent: a local
state file maps each logical row to its page, so re-runs update pages instead of duplicating them.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

from .errors import HivemindError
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
    "Project": {"Job search", "ECHT / echt-ops", "Job board", "Life Dashboard", "Support Hub Simulator",
                "Portfolio website", "Agent operations", "School", "Other"},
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

    def create_page(self, data_source_id: str, properties: dict, children: list[dict]) -> dict:
        page = self.request("POST", "/pages", {
            "parent": {"type": "data_source_id", "data_source_id": data_source_id},
            "icon": {"type": "emoji", "emoji": ICON}, "properties": properties, "children": children[:100]})
        self.append(page["id"], children[100:])
        return page

    def update_page(self, page_id: str, properties: dict, children: list[dict]) -> dict:
        page = self.request("PATCH", f"/pages/{page_id}", {"properties": properties})
        if page.get("archived") or page.get("in_trash"):
            raise NotionAPIError(404, "page is in trash")
        cursor, old = None, []
        while True:
            q = f"?page_size=100{'&start_cursor=' + cursor if cursor else ''}"
            r = self.request("GET", f"/blocks/{page_id}/children{q}")
            old += [b["id"] for b in r.get("results", [])]
            if not r.get("has_more"):
                break
            cursor = r.get("next_cursor")
        for bid in old:
            self.request("DELETE", f"/blocks/{bid}")
        self.append(page_id, children)
        return page

    def append(self, block_id: str, children: list[dict]) -> None:
        for i in range(0, len(children), 100):
            self.request("PATCH", f"/blocks/{block_id}/children", {"children": children[i:i + 100]})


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


class Exporter:
    """Upserts rows into the log. State: ~/.hivemind/log/notion-export.json."""

    def __init__(self, cfg, client: NotionClient):
        self.cfg, self.client = cfg, client
        ds = (cfg.notion.get("handoff_log") or "").replace("collection://", "")
        if not ds:
            raise HivemindError("[notion] handoff_log is not set in hivemind.toml")
        self.ds = ds
        self.state_path = cfg.home / "log" / "notion-export.json"
        self.state = json.loads(self.state_path.read_text(encoding="utf-8")) if self.state_path.exists() else {}
        self.state.setdefault("pages", {})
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
        atomic_write(self.state_path, json.dumps(self.state, indent=2, sort_keys=True))

    def rows_on(self, day: str) -> list[dict]:
        return self.client.query(self.ds, {"property": "Date", "date": {"equals": day}})

    def upsert(self, key: str, row: dict, body_md: str, *, find=None) -> tuple[str, str]:
        props = to_properties(row, self.options, self.warnings)
        blocks = md_to_blocks(body_md)
        page_id = self.state["pages"].get(key)
        if not page_id and find:  # state lost (new laptop / restore): find our page by its 🐝 icon
            page_id = next((p["id"] for p in find() if _is_ours(p)), None)
        if page_id:
            try:
                self.client.update_page(page_id, props, blocks)
                self.state["pages"][key] = page_id
                return "updated", page_id
            except NotionAPIError as e:
                if e.status not in (400, 404):
                    raise
        page = self.client.create_page(self.ds, props, blocks)
        self.state["pages"][key] = page["id"]
        return "created", page["id"]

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