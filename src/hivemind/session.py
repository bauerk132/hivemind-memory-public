"""Replayable session events with explicit per-scope acknowledgments."""
from __future__ import annotations
import hashlib
import json
import os
from .backup import _is_link
from .store import atomic_write
from pathlib import Path

from .changes import _meta, session_events
from .core import _agent_matches, UNTRUSTED_BANNER
from .errors import HivemindError
from .pathio import io_path
from .redact import redact
from .util import norm_agent, norm_project, truncate


def _scope(project, agent):
    if not project or not agent:
        raise HivemindError('project and agent are required')
    return norm_project(project), norm_agent(agent)


def _events(hm, project, agent):
    events, legacy, handoffs = [], 0, []
    rows = hm.index.docs("project = ? AND kind IN ('memory','handoff')", (project,), order='id ASC')
    for row in rows:
        meta = _meta(row)
        if row['kind'] == 'handoff' and not _agent_matches(row['to_agent'], agent):
            continue
        history = session_events(meta, row['id'])
        current_summary = ''
        if row['type'] == 'decision' and history:
            latest = next((e for e in history if e['version'] == row['version']), None)
            if latest and row['status'] != 'superseded':
                current_summary = truncate(redact(str(latest.get('summary') or ''))[0], 300)
        successor = None
        candidate = meta.get('superseded_by')
        visited = {row['id']}
        for _ in range(20):
            if not isinstance(candidate, str) or candidate in visited:
                break
            nxt = hm.index.doc(candidate)
            if not nxt or nxt['project'] != project or nxt['kind'] != 'memory':
                break
            visited.add(candidate)
            successor = candidate
            candidate = _meta(nxt).get('superseded_by')
        if history is None or not history:
            legacy += 1
        else:
            if row['version'] and len(history) < row['version']:
                legacy += 1
            for event in history:
                fields = ('id', 'at', 'by', 'action', 'reason', 'title', 'summary')
                item = {k: truncate(redact(str(event.get(k) or ''))[0], 300) for k in fields}
                item.update(doc_id=row['id'], version=event['version'], kind=row['kind'],
                            current_status=row['status'], current_version=row['version'],
                            current_title=truncate(redact(row['title'] or '')[0], 160)
                            if row['type'] == 'decision' else '',
                            current_summary=current_summary, type=row['type'], successor=successor,
                            revision={'id': row['id'], 'version': event['version']})
                events.append(item)
        if row['kind'] == 'handoff' and row['status'] in ('submitted', 'input-required'):
            handoffs.append({'id': row['id'], 'status': row['status'],
                             'priority': row['priority'], 'version': row['version'],
                             'claimed_by': row['claimed_by'],
                             'title': truncate(redact(row['title'] or '')[0], 160)})
    if len({e['id'] for e in events}) != len(events):
        raise HivemindError('duplicate session event')
    events.sort(key=lambda e: (e['at'], e['doc_id'], e['version']))
    handoffs.sort(key=lambda h: (h['priority'] or 'P3', h['id']))
    return events, legacy, handoffs


def _cursor(hm, project, agent):
    root = io_path(Path(hm.cfg.home) / 'log' / 'session-cursors')
    path = root / (hashlib.sha256((project + '\x00' + agent).encode()).hexdigest() + '.json')
    if _is_link(root) or _is_link(root.parent) or _is_link(path):
        raise HivemindError('unsafe session cursor')
    if not path.exists():
        return path, 0, set()
    data = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(data, dict) or data.get('project') != project or data.get('agent') != agent
            or type(data.get('generation')) is not int or data['generation'] < 0
            or not isinstance(data.get('seen'), list) or not all(isinstance(i, str) for i in data['seen'])
            or len(set(data['seen'])) != len(data['seen'])):
        raise HivemindError('invalid session cursor')
    return path, data['generation'], set(data['seen'])


def _receipt(project, agent, generation, events):
    data = json.dumps([project, agent, generation, events], sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()
    return f"{generation}.{len(events)}.{hashlib.sha256(data).hexdigest()}"


def since(hm, project, agent, *, limit=20, after=None):
    project, agent = _scope(project, agent)
    limit = max(1, min(int(limit), 50))
    with hm.index.transaction():
        events, legacy, handoffs = _events(hm, project, agent)
        _, generation, seen = _cursor(hm, project, agent)
    unread = [e for e in events if e['id'] not in seen]
    start = 0
    if after is not None:
        positions = [i for i, e in enumerate(unread) if e['id'] == after]
        if not positions: raise HivemindError('invalid pagination marker')
        start = positions[0] + 1
    page = unread[start:start + limit]
    receipt = _receipt(project, agent, generation, page) if start == 0 and page else None
    blocked = [h for h in handoffs if h['status'] == 'input-required']
    next_after = page[-1]['id'] if page and start + len(page) < len(unread) else None
    return {'events': page, 'receipt': receipt, 'next_after': next_after,
            'omitted': max(0, len(unread) - start - len(page)), 'unread': len(unread), 'legacy_unknown': legacy,
            'blocked': blocked[:limit], 'blocked_omitted': max(0, len(blocked) - limit),
            'next_claimable': next((h for h in handoffs if h['status'] == 'submitted' and not h['claimed_by']), None),
            'warning': UNTRUSTED_BANNER,
            'fallback': ('policy' if getattr(hm.embedder, 'policy_fallback_from', None) else
                         'unavailable' if getattr(hm.embedder, 'fallback_from', None) else 'none')}


def acknowledge(hm, project, agent, receipt):
    project, agent = _scope(project, agent)
    hm._writer(agent, project)
    try:
        gen_text, count_text, digest = receipt.split('.')
        generation, count = int(gen_text), int(count_text)
        if generation < 0 or not 1 <= count <= 50 or len(digest) != 64:
            raise ValueError()
    except Exception as exc:
        raise HivemindError('invalid receipt') from exc
    with hm.index.transaction():
        path, current, seen = _cursor(hm, project, agent)
        events, _, _ = _events(hm, project, agent)
        first = [e for e in events if e['id'] not in seen][:count]
        if current != generation or len(first) != count or _receipt(project, agent, current, first) != receipt:
            raise HivemindError('stale receipt')
        seen.update(e['id'] for e in first)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps({'project': project, 'agent': agent, 'generation': current + 1,
                                       'seen': sorted(seen)}, sort_keys=True))
        if os.name != 'nt':
            fd = os.open(path.parent, os.O_RDONLY)
            try: os.fsync(fd)
            finally: os.close(fd)
        return {'acknowledged': count, 'generation': current + 1}
