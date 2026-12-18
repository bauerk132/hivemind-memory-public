"""Hybrid retrieval: BM25 (FTS5) + vectors -> Reciprocal Rank Fusion -> recency/importance -> MMR -> optional LLM rerank."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone

import numpy as np

from .util import norm_project, parse_iso, truncate
from .errors import ConflictError
from .outbound import models_allowed, scrub

_STOP = set(
    "a an the and or of to in on for with is are was were be been by at as it this that from how what why "
    "when which who do does did we i you our my your can should would could not no yes".split()
)
INACTIVE = ("superseded", "archived")


def query_terms(text: str) -> list[str]:
    seen: list[str] = []
    for tok in re.findall(r"[A-Za-z0-9_]+", (text or "").lower()):
        if len(tok) > 1 and tok not in _STOP and tok not in seen:
            seen.append(tok)
    return seen[:32]


def fts_query(text: str) -> str:
    return " OR ".join(f'"{t}"' for t in query_terms(text))


def _coverage(terms: list[str], text: str) -> int:
    """How many distinct query terms appear in text (5-char prefix match ~ cheap stemming)."""
    words = {w[:5] for w in re.findall(r"[a-z0-9_]+", text.lower())}
    return sum(1 for t in terms if t[:5] in words)


def build_filter(*, project=None, include_global=True, types=None, kinds=None, tags=None, agent=None,
                 statuses=None, include_superseded=False, exclude_ids=()) -> tuple[str, tuple]:
    clauses, params = [], []
    if not include_superseded:
        clauses.append(f"(d.status IS NULL OR d.status NOT IN ({','.join('?' * len(INACTIVE))}))")
        params += INACTIVE
    if project:
        p = norm_project(project)
        if include_global and p != "_global":
            clauses.append("d.project IN (?, '_global')")
        else:
            clauses.append("d.project = ?")
        params.append(p)
    for col, values in (("d.type", types), ("d.kind", kinds), ("d.status", statuses)):
        if values:
            values = [values] if isinstance(values, str) else list(values)
            clauses.append(f"{col} IN ({','.join('?' * len(values))})")
            params += values
    for tag in tags or []:
        clauses.append("d.tags LIKE ?")
        params.append(f'%"{tag}"%')
    if agent:
        clauses.append("d.agent = ?")
        params.append(agent)
    if exclude_ids:
        clauses.append(f"d.id NOT IN ({','.join('?' * len(exclude_ids))})")
        params += list(exclude_ids)
    return (" AND ".join(clauses) or "1=1"), tuple(params)


def _recency(row, half_life: dict, now: datetime) -> float:
    hl = float(half_life.get(row["type"] or row["kind"], 0) or 0)
    if hl <= 0:
        return 1.0
    ts = parse_iso(row["updated"] or row["created"])
    if not ts:
        return 1.0
    age_days = max(0.0, (now - ts).total_seconds() / 86400)
    return 0.5 ** (age_days / hl)


def _passage(text, query, limit):
    terms = query_terms(query)
    match = next((m for m in re.finditer(r"[A-Za-z0-9_]+", text)
                  if any(m.group(0).lower()[:5] == term[:5] for term in terms)), None)
    if match is None:
        return truncate(text, limit), "best-chunk fallback"
    start = max(0, match.start() - max(0, limit // 3))
    return text[start:start + limit], "lexical match"


def hybrid_search(hm, query: str, *, project=None, include_global=True, types=None, kinds=None, tags=None,
                  agent=None, statuses=None, include_superseded=False, k=None, exclude_ids=(), rerank=None,
                  snippet_chars: int = 700) -> list[dict]:
    cfg, index = hm.cfg, hm.index
    generation = index.generation() if hasattr(index, "generation") else None
    def checked(results):
        if generation is not None and index.generation() != generation:
            raise ConflictError("Search index changed during retrieval; retry the search.")
        return results
    k = int(k or cfg.top_k)
    where, params = build_filter(project=project, include_global=include_global, types=types, kinds=kinds,
                                 tags=tags, agent=agent, statuses=statuses,
                                 include_superseded=include_superseded, exclude_ids=tuple(exclude_ids))
    queries = [query]
    permitted = models_allowed(cfg, project) and (not include_global or models_allowed(cfg, '_global'))
    if hm.llm.enabled and cfg.features.get("query_expansion") and permitted:
        queries += hm.llm.expand(query, project=project)[:3]

    floor = cfg.min_similarity if cfg.min_similarity is not None else getattr(hm.embedder, "min_similarity", 0.2)
    fused: dict[int, float] = {}
    chunk_doc: dict[int, str] = {}
    signals: dict[int, dict] = {}
    ids, doc_ids, mat = index.vectors()
    allowed = index.allowed_doc_ids(where, params) if len(ids) else set()
    mask = np.array([d in allowed for d in doc_ids], dtype=bool) if len(ids) else np.zeros(0, dtype=bool)

    for query_index, q in enumerate(queries):
        # lexical leg
        match = fts_query(q)
        if match:
            for rank, (cid, did, _score) in enumerate(index.fts(match, where, params, limit=50)):
                fused[cid] = fused.get(cid, 0.0) + 1.0 / (cfg.rrf_k + rank + 1)
                chunk_doc[cid] = did
                sig = signals.setdefault(cid, {})
                if "bm25_rank" not in sig:
                    sig.update(bm25_rank=rank + 1, bm25_query_index=query_index)
        # semantic leg
        if mask.any():
            qv = hm.embedder.embed([q], kind="query")[0]
            if qv.shape[0] == mat.shape[1]:
                sims = mat @ qv
                sims[~mask] = -np.inf
                top = np.argsort(-sims)[:50]
                for rank, j in enumerate(top):
                    if not np.isfinite(sims[j]) or sims[j] < floor:  # weak vector match = noise
                        break
                    cid = int(ids[j])
                    fused[cid] = fused.get(cid, 0.0) + 1.0 / (cfg.rrf_k + rank + 1)
                    chunk_doc[cid] = doc_ids[j]
                    sig = signals.setdefault(cid, {})
                    if "vector_rank" not in sig:
                        sig.update(vector_rank=rank + 1, vector_query_index=query_index,
                                   cosine=round(float(sims[j]), 3))

    if not fused:
        return checked([])

    # collapse to documents (best chunk wins, other chunks add a little)
    by_doc: dict[str, dict] = {}
    for cid, score in fused.items():
        did = chunk_doc[cid]
        entry = by_doc.setdefault(did, {"best": cid, "best_score": score, "total": 0.0})
        entry["total"] += score
        if score > entry["best_score"]:
            entry["best"], entry["best_score"] = cid, score

    marks = ",".join("?" for _ in by_doc)
    rows = {r["id"]: r for r in index.db.execute(f"SELECT * FROM docs WHERE id IN ({marks})", tuple(by_doc))}

    # Relevance gate (lets callers abstain): keep a doc if a vector leg vouched for it, or if it matches enough
    # distinct query terms. One shared common word ("owner", "agent") is not evidence.
    terms = query_terms(query)
    need = 1 if len(terms) <= 2 else 2
    best_text = index.chunk_texts([e["best"] for e in by_doc.values()])
    vouched_docs = {chunk_doc[c] for c, sig in signals.items() if "cosine" in sig}
    for did in list(by_doc):
        e, row = by_doc[did], rows.get(did)
        if did not in vouched_docs and row is not None:
            text = f"{row['title']} {best_text.get(e['best'], '')}"
            if _coverage(terms, text) < need:
                del by_doc[did]
    if not by_doc:
        return checked([])
    now = datetime.now(timezone.utc)
    target = norm_project(project) if project else None
    scored = []
    for did, e in by_doc.items():
        row = rows.get(did)
        if row is None:
            continue
        base = e["best_score"] + 0.15 * (e["total"] - e["best_score"])
        rec = _recency(row, cfg.half_life, now)
        imp = int(row["importance"] or 3)
        score = base * (0.75 + 0.25 * rec) * (1 + 0.08 * (imp - 3))
        if target and row["project"] == target:
            score *= 1.1
        scored.append((score, did, e["best"], rec))
    scored.sort(reverse=True)

    # MMR diversity over the best chunk vectors
    pos = {int(c): i for i, c in enumerate(ids)} if len(ids) else {}
    pool = scored[: max(k * 3, 10)]
    chosen: list[tuple] = []
    lam = 0.75
    top_score = pool[0][0] if pool else 1.0
    while pool and len(chosen) < k:
        best_i, best_val = 0, -1e9
        for i, cand in enumerate(pool):
            rel = cand[0] / top_score
            red = 0.0
            if chosen and cand[2] in pos:
                v = mat[pos[cand[2]]]
                sims_c = [float(mat[pos[c[2]]] @ v) for c in chosen if c[2] in pos]
                red = max(sims_c) if sims_c else 0.0
            val = lam * rel - (1 - lam) * red
            if val > best_val:
                best_i, best_val = i, val
        chosen.append(pool.pop(best_i))

    texts = index.chunk_texts([c[2] for c in chosen])
    results = []
    for score, did, cid, rec in chosen:
        row = rows[did]
        meta = json.loads(row["meta_json"] or "{}")
        passage, passage_reason = _passage(texts.get(cid, ""), query, snippet_chars)
        results.append({
            "id": did, "kind": row["kind"], "type": row["type"], "project": row["project"], "title": row["title"],
            "status": row["status"], "agent": row["agent"], "to_agent": row["to_agent"],
            "revision": {"id": did, "version": row["version"], "content_hash": row["content_hash"]},
            "pin_reason": None,
            "created": row["created"], "updated": row["updated"], "version": row["version"],
            "tags": json.loads(row["tags"] or "[]"), "path": row["path"],
            "score": round(score * 1000, 2), "snippet": truncate(texts.get(cid, ""), snippet_chars),
            "matched_passage": passage, "passage_reason": passage_reason,
            "signals": {**signals.get(cid, {}), "recency": round(rec, 3)},
            "evidence": meta.get("evidence") or [], "flags": meta.get("flags") or [],
            "related": meta.get("related") or [], "superseded_by": meta.get("superseded_by"),
        })

    checked(results)
    use_rerank = cfg.features.get("rerank") if rerank is None else rerank
    if use_rerank and hm.llm.enabled and len(results) > 2 and permitted and all(models_allowed(cfg, r['project']) for r in results):
        selected_ids = [r['id'] for r in results]
        marks = ','.join('?' for _ in selected_ids)
        counts = {r['doc_id']: r['n'] for r in index.db.execute(
            f'SELECT doc_id, COUNT(*) AS n FROM chunks WHERE doc_id IN ({marks}) GROUP BY doc_id', selected_ids)}
        # Scrub before any truncation. A secret may straddle a chunk boundary,
        # so multi-chunk documents send only their title for reranking.
        outgoing = [{"title": r["title"], "snippet": "" if counts.get(r["id"], 0) != 1 else
                     truncate(scrub(texts.get(by_doc[r["id"]]["best"], "")), snippet_chars)}
                    for r in results]
        order = hm.llm.rerank(scrub(query), outgoing, project=project)
        if order:
            results = [results[i] for i in order if 0 <= i < len(results)] + [
                r for i, r in enumerate(results) if i not in set(order)
            ]
    return results
