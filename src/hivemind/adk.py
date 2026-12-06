"""Google ADK 2.x adapter: Hivemind as an ADK BaseMemoryService.

Plugs into ADK's built-in `preload_memory` / `load_memory` tools and `callback_context.add_session_to_memory()`,
so ADK agents read and write the same store as Claude, Codex, OpenCode and Antigravity.
"""

from __future__ import annotations

import asyncio
from typing import Mapping, Sequence

from google.adk.memory.base_memory_service import BaseMemoryService, SearchMemoryResponse
from google.adk.memory.memory_entry import MemoryEntry
from google.genai import types

from .core import Hivemind
from .errors import HivemindError
from .util import norm_agent, truncate


def _event_text(events) -> str:
    lines = []
    for e in events or []:
        content = getattr(e, "content", None)
        for part in (getattr(content, "parts", None) or []):
            text = getattr(part, "text", None)
            if text and text.strip():
                lines.append(f"{getattr(e, 'author', 'unknown')}: {text.strip()}")
    return "\n".join(lines)


class HivemindMemoryService(BaseMemoryService):
    def __init__(self, hm: Hivemind | None = None, *, project_map: Mapping[str, str] | None = None,
                 k: int = 6, max_episode_chars: int = 6000):
        self.hm = hm or Hivemind()
        self.project_map = dict(project_map or {})
        self.k = k
        self.max_episode_chars = max_episode_chars

    def _project(self, app_name: str) -> str:
        return self.project_map.get(app_name, app_name)

    @staticmethod
    def _agent(app_name: str) -> str:
        return norm_agent(f"adk:{app_name}")

    # ---- ingestion -------------------------------------------------------
    async def add_session_to_memory(self, session) -> None:
        await self.add_events_to_memory(app_name=session.app_name, user_id=session.user_id,
                                        events=session.events, session_id=session.id, _full=True)

    async def add_events_to_memory(self, *, app_name: str, user_id: str, events: Sequence, session_id: str | None = None,
                                   custom_metadata: Mapping[str, object] | None = None, _full: bool = False) -> None:
        transcript = _event_text(events)
        if not transcript:
            return
        await asyncio.to_thread(self._ingest, app_name, user_id, transcript, session_id, _full)

    def _ingest(self, app_name, user_id, transcript, session_id, full) -> None:
        hm, project, agent = self.hm, self._project(app_name), self._agent(app_name)
        key = f"adk:{app_name}:{session_id}" if session_id else None
        if hm.llm.enabled:
            for m in hm.llm.extract(transcript, project):
                try:
                    hm.write_memory(type=m.get("type", "fact"), title=m.get("title", "ADK memory"),
                                    body=m.get("body", ""), project=project, tags=(m.get("tags") or []) + ["adk"],
                                    agent=agent, model=hm.cfg.roles["scribe"])
                except HivemindError:
                    continue
            return
        # No LLM: keep one rolling episode per session (ADK may add the same session many times).
        existing = hm.find_by_source_key(key) if key else None
        if existing:
            body = transcript if full else f"{hm.get(existing['id'])['body']}\n{transcript}"
            hm.update_memory(existing["id"], expected_version=existing["version"], agent=existing["agent"],
                             body=truncate(body[-self.max_episode_chars:], self.max_episode_chars))
            return
        hm.write_memory(type="episode", title=f"ADK session {session_id or ''} ({app_name})".strip(),
                        body=truncate(transcript[-self.max_episode_chars:], self.max_episode_chars),
                        project=project, tags=["adk", user_id], agent=agent, source_key=key)

    async def add_memory(self, *, app_name: str, user_id: str, memories: Sequence[MemoryEntry],
                         custom_metadata: Mapping[str, object] | None = None) -> None:
        def run():
            for m in memories:
                text = "\n".join(p.text for p in (m.content.parts or []) if getattr(p, "text", None))
                if not text.strip():
                    continue
                meta = {**(custom_metadata or {}), **(m.custom_metadata or {})}
                self.hm.write_memory(type=str(meta.get("type", "fact")), title=str(meta.get("title") or truncate(text, 80)),
                                     body=text, project=self._project(app_name),
                                     tags=["adk", user_id] + ([f"author-{m.author}"] if m.author else []),
                                     agent=self._agent(app_name))
        await asyncio.to_thread(run)

    # ---- retrieval -------------------------------------------------------
    async def search_memory(self, *, app_name: str, user_id: str, query: str) -> SearchMemoryResponse:
        hits = await asyncio.to_thread(self.hm.search, query, project=self._project(app_name), k=self.k)
        memories = [
            MemoryEntry(
                content=types.Content(role="user", parts=[types.Part(text=f"[{h['type']}] {h['title']}: {h['snippet']}")]),
                id=h["id"], author=h["agent"], timestamp=h["updated"] or h["created"],
                custom_metadata={"project": h["project"], "kind": h["kind"], "score": h["score"], "path": h["path"]},
            )
            for h in hits
        ]
        return SearchMemoryResponse(memories=memories)