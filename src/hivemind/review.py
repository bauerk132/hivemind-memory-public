"""Local, explicit review of linked active memories."""
from __future__ import annotations

import hashlib
import json

from .errors import ConflictError, HivemindError, PermissionDenied
from .journal import write_transaction
from .redact import redact
from .store import render_markdown
from .util import new_id, norm_project, now_iso


def _related(doc):
    value = doc.meta.get("related", [])
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ConflictError("Malformed related links; repair the record before review.")
    return value


def _active_memory(hm, project, doc_id, *, summary=False):
    doc = hm._read(doc_id)
    doc = hm._checked_current(doc)
    meta = doc.meta
    if (meta.get("kind") != "memory" or meta.get("status") != "active"
            or meta.get("project") != project
            or (meta.get("type") == "summary") != summary):
        raise ConflictError("Review inputs must be active memories of the requested project.")
    return doc


def _snapshot(doc):
    # Bind the token to the exact document displayed, not a second filesystem read.
    rendered = render_markdown(doc.meta, doc.body).encode("utf-8")
    return {"version": doc.version, "hash": hashlib.sha256(rendered).hexdigest()}


def _record(doc):
    meta = doc.meta
    return {"id": doc.id, "title": meta.get("title", ""), "body": doc.body,
            "type": meta.get("type"), "author": meta.get("agent"),
            "created": meta.get("created"), "updated": meta.get("updated"),
            "version": doc.version, "evidence": meta.get("evidence") or [],
            "links": meta.get("links") or [], "source_key": meta.get("source_key"),
            "model": meta.get("model"), "status": meta.get("status"), "related": _related(doc),
            "history": meta.get("review_history") or [],
            "revisions": meta.get("hivemind_revisions") or [],
            "supersedes": meta.get("supersedes") or [],
            "superseded_by": meta.get("superseded_by")}


def _summary_docs(hm, project):
    rows = hm.index.docs("kind='memory' AND type='summary' AND status='active' AND project=?", (project,))
    return [_active_memory(hm, project, row["id"], summary=True) for row in rows]


def _pair(hm, project, left, right):
    if not isinstance(left, str) or not isinstance(right, str) or left == right:
        raise HivemindError("Choose two distinct memory IDs.")
    a, b = (_active_memory(hm, project, item) for item in (left, right))
    if b.id not in _related(a) and a.id not in _related(b):
        raise ConflictError("The memories are no longer linked for review.")
    return a, b


def _receipt(project, a, b, summaries):
    data = {"project": project,
            "memories": {doc.id: _snapshot(doc) for doc in (a, b)},
            "summaries": {doc.id: _snapshot(doc) for doc in summaries}}
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def list_reviews(hm, project):
    project = norm_project(project)
    hm.maybe_sync()
    rows = hm.index.docs("kind='memory' AND type!='summary' AND status='active' AND project=?", (project,))
    docs = {row["id"]: _active_memory(hm, project, row["id"]) for row in rows}
    pairs = set()
    for doc in docs.values():
        for target in _related(doc):
            if target in docs and target != doc.id:
                pairs.add(tuple(sorted((doc.id, target))))
    result = []
    for left, right in sorted(pairs):
        events = docs[left].meta.get("review_history", [])
        if not isinstance(events, list) or any(not isinstance(event, dict) for event in events):
            raise ConflictError("Malformed review history; repair the record before review.")
        latest = next((event for event in reversed(events)
                       if isinstance(event.get("inputs"), list)
                       and all(isinstance(item, str) for item in event["inputs"])
                       and set(event["inputs"]) == {left, right}), None)
        result.append({"left": left, "right": right,
                       "left_title": docs[left].meta.get("title", ""),
                       "right_title": docs[right].meta.get("title", ""),
                       "status": "evidence-requested" if latest and latest.get("action") == "request-evidence" else "open",
                       "latest_review": latest})
    return result


def show_review(hm, project, left, right):
    project = norm_project(project)
    hm.maybe_sync()
    a, b = _pair(hm, project, left, right)
    summaries = _summary_docs(hm, project)
    # All active summaries bind the receipt. Show those referencing either input.
    affected = []
    for doc in summaries:
        references = json.dumps({"body": doc.body, "supersedes": doc.meta.get("supersedes"),
                                 "links": doc.meta.get("links"), "evidence": doc.meta.get("evidence")},
                                ensure_ascii=False, default=str)
        citations = [doc_id for doc_id in (a.id, b.id) if doc_id in references]
        if citations:
            affected.append({"id": doc.id, "title": doc.meta.get("title", ""),
                             "body": doc.body, "version": doc.version, "citations": citations,
                             "evidence": doc.meta.get("evidence") or [],
                             "links": doc.meta.get("links") or [],
                             "supersedes": doc.meta.get("supersedes") or []})
    return {"project": project, "left": _record(a), "right": _record(b),
            "summaries": affected, "token": _receipt(project, a, b, summaries)}


def resolve_review(hm, project, left, right, *, token, action, reason, winner=None, agent=None):
    project = norm_project(project)
    actor = hm._writer(agent, project)
    if actor not in ("owner", hm.cfg.maintainer(project)):
        raise PermissionDenied("Only the operator or the project maintainer can resolve reviews.")
    if action not in ("keep-both", "replace", "request-evidence"):
        raise HivemindError("Unknown review action.")
    if not isinstance(reason, str) or not reason.strip():
        raise HivemindError("A review reason is required.")
    clean_reason = redact(reason.strip())[0]
    if len(clean_reason) > 2000:
        raise HivemindError("Review reason is too long.")
    if action == "replace":
        if winner not in (left, right):
            raise HivemindError("Replace requires the explicit winner ID.")
    elif winner is not None:
        raise HivemindError("A winner is only valid for replacement.")
    if not isinstance(token, str) or len(token) != 64 or any(c not in "0123456789abcdef" for c in token):
        raise ConflictError("Invalid review token; show the review again.")
    initial_a, initial_b = _pair(hm, project, left, right)
    with write_transaction(hm, [initial_a.path, initial_b.path]):
        a, b = _pair(hm, project, left, right)
        summaries = _summary_docs(hm, project)
        if token != _receipt(project, a, b, summaries):
            raise ConflictError("Review inputs or summaries changed; show the review again.")
        # External editors do not take the database lock. Check each unchanged
        # source again immediately before beginning the journaled writes.
        for source in (a, b, *summaries):
            hm._checked_current(source)
        review_id = new_id("rev")
        timestamp = now_iso()
        versions = {a.id: a.version, b.id: b.version}
        history = {"id": review_id, "at": timestamp, "by": actor, "action": action,
                   "reason": clean_reason, "inputs": [a.id, b.id], "input_versions": versions,
                   "winner": winner, "sources": [a.id, b.id],
                   "summaries": [doc.id for doc in summaries]}
        for doc, other in ((a, b), (b, a)):
            hm._checked_current(doc)
            existing = doc.meta.get("review_history", [])
            if not isinstance(existing, list) or any(not isinstance(item, dict) for item in existing):
                raise ConflictError("Malformed review history; repair the record before review.")
            doc.meta["review_history"] = [*existing, history]
            if action != "request-evidence":
                doc.meta["related"] = [item for item in _related(doc) if item != other.id]
            if action == "replace":
                if doc.id == winner:
                    prior = doc.meta.get("supersedes", [])
                    if not isinstance(prior, list) or any(not isinstance(item, str) for item in prior):
                        raise ConflictError("Malformed supersedes metadata; repair the record before review.")
                    doc.meta["supersedes"] = list(dict.fromkeys([*prior, other.id]))
                else:
                    doc.meta.update(status="superseded", superseded_by=winner, superseded_reason=clean_reason,
                                    review_superseded_at=timestamp, review_superseded_by=actor)
            doc.meta.update(updated=timestamp, version=doc.version + 1)
            hm._record_edit(doc, actor, "review-" + action)
            hm._session_event(doc.meta, actor, "review-" + action, clean_reason,
                              f"Reviewed {a.id} and {b.id}: {action}")
            hm._save_meta_only(doc)
        hm._log("review_" + action, actor, review_id, project=project, left=a.id, right=b.id)
    return {"status": "resolved" if action != "request-evidence" else "evidence-requested",
            "id": review_id, "action": action, "left": a.id, "right": b.id,
            "winner": winner, "versions": {a.id: a.version, b.id: b.version}}
