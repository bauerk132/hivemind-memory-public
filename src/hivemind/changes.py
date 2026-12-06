"""What changed in shared memory on one day. Feeds the nightly Notion report and the recap email."""

from __future__ import annotations

import difflib
import json
from datetime import date, datetime, timedelta
from pathlib import Path

from .store import read_doc
from .util import norm_project, to_iso, truncate, zone

LISTED_TYPES = ("decision", "gotcha", "preference", "fact", "reference")  # shown by title; others are counted


def day_bounds(cfg, d: date) -> tuple[str, str]:
    tz = zone(cfg.timezone)
    start = datetime(d.year, d.month, d.day, tzinfo=tz)
    return to_iso(start), to_iso(start + timedelta(days=1))


def _meta(row) -> dict:
    try:
        return json.loads(row["meta_json"] or "{}")
    except (TypeError, ValueError):
        return {}


def _body(row) -> str:
    p = Path(row["path"]) if row and row["path"] else None
    return read_doc(p).body if p and p.exists() else ""


def _empty() -> dict:
    return {"new": {}, "superseded": [], "conflicts": [], "flagged": [], "summary_diffs": [],
            "handoffs_opened": [], "handoffs_completed": [], "handoffs_blocked": []}


def day_changes(hm, d: date, project: str | None = None) -> dict[str, dict]:
    """{project: {new{type:[items]}, superseded, conflicts, flagged, summary_diffs, handoffs_*}}.
    Items carry `agent` (Notion label) so callers can filter per Assistant / Account."""
    lo, hi = day_bounds(hm.cfg, d)
    rows = hm.index.docs("kind IN ('memory', 'handoff') AND updated >= ? AND updated < ?", (lo, hi),
                         order="updated ASC")
    want = norm_project(project) if project else None
    out: dict[str, dict] = {}

    def title_of(doc_id: str) -> str:
        r = hm.index.docs("id = ?", (doc_id,), limit=1)
        return r[0]["title"] if r else doc_id

    for r in rows:
        if want and r["project"] != want:
            continue
        m, b = _meta(r), out.setdefault(r["project"], _empty())
        label = hm.cfg.agent_label(r["agent"])
        item = {"id": r["id"], "title": r["title"], "agent": label, "type": r["type"]}
        created_today = lo <= (r["created"] or "") < hi
        if r["kind"] == "memory":
            if created_today:
                b["new"].setdefault(r["type"], []).append(item)
                if m.get("flags"):
                    b["flagged"].append({**item, "flags": m["flags"]})
                for rel in m.get("related") or []:
                    b["conflicts"].append({**item, "other_id": rel, "other_title": title_of(rel)})
                if r["type"] == "summary":
                    old_id = (m.get("supersedes") or [None])[0]
                    old = hm.index.docs("id = ?", (old_id,), limit=1) if old_id else []
                    old_text = _body(old[0]) if old else ""
                    diff = list(difflib.unified_diff(old_text.splitlines(), _body(r).splitlines(),
                                                     "previous", "new", lineterm="", n=1))
                    b["summary_diffs"].append({**item, "previous_id": old_id, "diff": "\n".join(diff[:80]),
                                               "truncated": len(diff) > 80})
            if r["status"] == "superseded" and m.get("superseded_by"):
                b["superseded"].append({**item, "by_id": m["superseded_by"], "by_title": title_of(m["superseded_by"])})
        else:
            item["to"] = hm.cfg.agent_label(r["to_agent"]) if r["to_agent"] not in (None, "any") else "Unassigned"
            if created_today:
                b["handoffs_opened"].append(item)
            if r["status"] == "completed":
                b["handoffs_completed"].append(item)
            elif r["status"] == "input-required":
                b["handoffs_blocked"].append(item)
    return out


def is_empty(ch: dict) -> bool:
    return not any(ch.get(k) for k in _empty())


def filter_agent(ch: dict, label: str) -> dict:
    """Only the items one Assistant / Account produced (summary diffs and conflicts included)."""
    f = _empty()
    for k in f:
        if k == "new":
            f["new"] = {t: [i for i in items if i["agent"] == label] for t, items in ch.get("new", {}).items()}
            f["new"] = {t: v for t, v in f["new"].items() if v}
        else:
            f[k] = [i for i in ch.get(k, []) if i["agent"] == label]
    return f


def render(ch: dict, heading: str | None = None, level: int = 3) -> str:
    """Markdown (subset that notion_push converts to blocks)."""
    h = "#" * level
    lines = [f"{h} {heading}"] if heading else []
    for t in LISTED_TYPES:
        for i in ch.get("new", {}).get(t, []):
            lines.append(f"- New {t}: {truncate(i['title'], 160)} ({i['agent']}, {i['id']})")
    counted = {t: len(v) for t, v in ch.get("new", {}).items() if t not in LISTED_TYPES + ("summary",)}
    if counted:
        lines.append("- Also logged: " + ", ".join(f"{n} {t}{'s' if n > 1 else ''}" for t, n in sorted(counted.items())))
    for i in ch.get("superseded", []):
        lines.append(f"- Replaced: \"{truncate(i['title'], 90)}\" → \"{truncate(i['by_title'], 90)}\"")
    for i in ch.get("conflicts", []):
        lines.append(f"- Possible conflict (your call): \"{truncate(i['title'], 90)}\" vs \"{truncate(i['other_title'], 90)}\""
                     f" ({i['id']} / {i['other_id']})")
    for i in ch.get("flagged", []):
        lines.append(f"- Flagged as instruction-like text: {truncate(i['title'], 120)} ({i['id']})")
    for i in ch.get("handoffs_opened", []):
        lines.append(f"- Handoff opened: {truncate(i['title'], 140)} → {i['to']} ({i['agent']})")
    for i in ch.get("handoffs_completed", []):
        lines.append(f"- Handoff completed: {truncate(i['title'], 140)}")
    for i in ch.get("handoffs_blocked", []):
        lines.append(f"- Handoff waiting on input: {truncate(i['title'], 140)}")
    for i in ch.get("summary_diffs", []):
        lines.append(f"- Project summary updated by {i['agent']} ({i['id']}"
                     + (f", replaces {i['previous_id']})" if i.get("previous_id") else ", first summary)"))
        if i.get("diff"):
            lines += ["```diff", i["diff"] + ("\n… (diff truncated)" if i.get("truncated") else ""), "```"]
    if len(lines) == (1 if heading else 0):
        lines.append("- No memory changes.")
    return "\n".join(lines)