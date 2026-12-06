"""Runs only where google-adk is installed (pip install 'hivemind-memory[adk]')."""

import asyncio
import importlib
import os
import sys
from pathlib import Path

import pytest

adk = pytest.importorskip("google.adk")
from google.adk.events import Event  # noqa: E402
from google.adk.memory.memory_entry import MemoryEntry  # noqa: E402
from google.adk.sessions import InMemorySessionService  # noqa: E402
from google.genai import types  # noqa: E402

from hivemind.adk import HivemindMemoryService  # noqa: E402

APP = "support-bot"


def _ev(author, text):
    return Event(author=author, content=types.Content(role="user" if author == "user" else "model",
                                                      parts=[types.Part(text=text)]))


def test_session_round_trip_is_idempotent(hm):
    async def go():
        svc = HivemindMemoryService(hm, project_map={APP: "agentscope"})
        sessions = InMemorySessionService()
        s = await sessions.create_session(app_name=APP, user_id="owner")
        await sessions.append_event(s, _ev("user", "The staging deploy uses branch sprint1-staging."))
        await svc.add_session_to_memory(s)
        await sessions.append_event(s, _ev("worker", "Noted: staging deploys from sprint1-staging."))
        s = await sessions.get_session(app_name=APP, user_id="owner", session_id=s.id)
        await svc.add_session_to_memory(s)  # ADK may call this every turn
        eps = hm.index.docs("kind='memory' AND type='episode' AND project='agentscope'")
        assert len(eps) == 1 and eps[0]["agent"] == f"adk:{APP}"
        res = await svc.search_memory(app_name=APP, user_id="owner", query="staging deploy branch")
        assert res.memories and "sprint1-staging" in res.memories[0].content.parts[0].text
        assert res.memories[0].id == eps[0]["id"]
    asyncio.run(go())


def test_add_memory_entries(hm):
    async def go():
        svc = HivemindMemoryService(hm, project_map={APP: "agentscope"})
        await svc.add_memory(app_name=APP, user_id="owner", memories=[MemoryEntry(
            content=types.Content(parts=[types.Part(text="the operator prefers terse status updates.")]),
            author="worker", custom_metadata={"type": "preference", "title": "Terse status updates"})])
        hit = hm.search("terse status updates", project="agentscope")[0]
        assert hit["type"] == "preference" and hit["agent"] == f"adk:{APP}"
    asyncio.run(go())


def test_example_agent_builds_and_mcp_toolset_filters(home):
    pytest.importorskip("anthropic")
    os.environ["HIVEMIND_HOME"] = str(home)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples"))
    mod = importlib.import_module("adk_agent.agent")
    assert mod.root_agent.model.model == "claude-haiku-5-5"
    names = {getattr(t, "name", "") for t in mod.root_agent.tools}
    assert {"preload_memory", "load_memory", "planner", "advisor"} <= names

    async def go():
        tools = await mod.hivemind_tools.get_tools()
        await mod.hivemind_tools.close()
        return {t.name for t in tools}
    assert asyncio.run(go()) == {"handoff_list", "handoff_claim", "handoff_update", "handoff_create", "memory_write"}
