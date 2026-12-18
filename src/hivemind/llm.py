"""Optional server-side model routing: Haiku = scribe, Sonnet = advisor, Opus = planner.

Uses the Anthropic Messages API (ANTHROPIC_API_KEY, API billing). Everything in Hivemind works with this off.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request

from .errors import HivemindError
from .util import truncate
from .outbound import models_allowed, scrub

API_URL = "https://api.anthropic.com/v1/messages"


def extract_json(text: str):
    text = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    for opener, closer in (("{", "}"), ("[", "]")):
        start, end = text.find(opener), text.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                continue
    raise HivemindError(f"Model did not return valid JSON: {truncate(text, 200)}")


class LLM:
    def __init__(self, cfg, transport=None):
        self.cfg = cfg
        self.key = os.environ.get("ANTHROPIC_API_KEY")
        self._transport = transport or self._http
        self.enabled = bool(cfg.llm_enabled and (self.key or transport))

    def model(self, role: str) -> str:
        return self.cfg.roles[role]

    def _http(self, payload: dict) -> dict:
        req = urllib.request.Request(
            API_URL,
            data=json.dumps(payload).encode(),
            headers={"x-api-key": self.key or "", "anthropic-version": "2023-06-01", "content-type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            raise HivemindError(f"Anthropic API error {e.code}: {e.read().decode(errors='replace')[:300]}") from e

    def complete(self, role: str, system: str, prompt: str, max_tokens: int = 1500, *, project=None) -> str:
        if not self.enabled:
            raise HivemindError("LLM features are off. Set [llm] enabled = true and ANTHROPIC_API_KEY.")
        if not models_allowed(self.cfg, project):
            raise HivemindError('Project policy prohibits external models')
        payload = {
            "model": self.model(role),
            "max_tokens": max_tokens,
            "system": scrub(system),
            "messages": [{"role": "user", "content": scrub(prompt)}],
        }
        data = self._transport(payload)
        return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()

    def json(self, role: str, system: str, prompt: str, max_tokens: int = 4000, *, project=None):
        return extract_json(self.complete(role, system + "\nReply with one JSON value only. No prose.", prompt, max_tokens, project=project))

    # ---- Haiku (scribe) jobs ------------------------------------------
    def contextualize(self, title: str, doc_text: str, chunk: str, *, project=None) -> str:
        """Anthropic-style contextual retrieval: one sentence situating the chunk in its document."""
        try:
            return self.complete(
                "scribe",
                "You write one short sentence that situates a chunk within its document to improve search retrieval.",
                f"<document title=\"{scrub(title)}\">\n{truncate(scrub(doc_text), 12000)}\n</document>\n<chunk>\n{scrub(chunk)}\n</chunk>\n"
                "Answer with only the sentence.",
                max_tokens=120, project=project,
            )
        except HivemindError:
            return ""

    def expand(self, query: str, *, project=None) -> list[str]:
        try:
            out = self.json("scribe", "You rewrite search queries for a developer's memory store.",
                            f"Give up to 3 alternative phrasings (synonyms, likely identifiers) for: {query}\n"
                            'Format: {"queries": ["..."]}', max_tokens=200, project=project)
            return [q for q in out.get("queries", []) if isinstance(q, str)]
        except HivemindError:
            return []

    def rerank(self, query: str, results: list[dict], *, project=None) -> list[int]:
        items = "\n".join(f"[{i}] {scrub(r['title'])} — {truncate(scrub(r['snippet']), 300)}" for i, r in enumerate(results))
        try:
            out = self.json("scribe", "You rank search results by how well they answer the query.",
                            f"Query: {query}\n\n{items}\n\nReturn {{\"order\": [indices best first]}}", max_tokens=200, project=project)
            return [int(i) for i in out.get("order", [])]
        except (HivemindError, ValueError, TypeError):
            return []

    def extract(self, transcript: str, project: str) -> list[dict]:
        """Session -> durable memories (the ADK add_session_to_memory analog)."""
        if not models_allowed(self.cfg, project):
            raise HivemindError('Project policy prohibits external models')
        out = self.json(
            "scribe",
            "You extract durable, reusable memories from an agent session for other agents. Skip chit-chat, "
            "tasks/to-dos, secrets and anything already obvious from code.",
            f"Project: {project}\n<session>\n{truncate(scrub(transcript), 30000)}\n</session>\n"
            'Return {"memories": [{"type": "fact|decision|gotcha|preference|episode", "title": "...", '
            '"body": "...", "tags": ["..."]}]} with at most 6 items. Always include one episode summarizing the session.',
            max_tokens=2000, project=project,
        )
        return [m for m in out.get("memories", []) if isinstance(m, dict)]
