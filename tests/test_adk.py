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


def test_single_user_binding_persists_across_instances(hm, make_hm):
    from hivemind.errors import HivemindError
    first = HivemindMemoryService(hm)
    first._check_user('one')
    other = make_hm()
    try:
        second = HivemindMemoryService(other)
        second._check_user('one')
        with pytest.raises(HivemindError):
            second._check_user('two')
        with pytest.raises(HivemindError):
            second._check_user('')
    finally:
        other.index.db.close()


def _ev(author, text):
    return Event(author=author, content=types.Content(role="user" if author == "user" else "model",
                                                      parts=[types.Part(text=text)]))


def test_session_round_trip_is_idempotent(hm):
    async def go():
        svc = HivemindMemoryService(hm, project_map={APP: "sample-project"})
        sessions = InMemorySessionService()
        s = await sessions.create_session(app_name=APP, user_id="owner")
        await sessions.append_event(s, _ev("user", "The staging deploy uses branch sprint1-staging."))
        await svc.add_session_to_memory(s)
        await sessions.append_event(s, _ev("worker", "Noted: staging deploys from sprint1-staging."))
        s = await sessions.get_session(app_name=APP, user_id="owner", session_id=s.id)
        await svc.add_session_to_memory(s)  # ADK may call this every turn
        eps = hm.index.docs("kind='memory' AND type='episode' AND project='sample-project'")
        assert len(eps) == 1 and eps[0]["agent"] == f"adk:{APP}"
        res = await svc.search_memory(app_name=APP, user_id="owner", query="staging deploy branch")
        assert res.memories and "sprint1-staging" in res.memories[0].content.parts[0].text
        assert res.memories[0].id == eps[0]["id"]
    asyncio.run(go())


def test_add_memory_entries(hm):
    async def go():
        svc = HivemindMemoryService(hm, project_map={APP: "sample-project"})
        await svc.add_memory(app_name=APP, user_id="owner", memories=[MemoryEntry(
            content=types.Content(parts=[types.Part(text="the operator prefers terse status updates.")]),
            author="worker", custom_metadata={"type": "preference", "title": "Terse status updates"})])
        hit = hm.search("terse status updates", project="sample-project")[0]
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


def test_session_key_lookup_is_scoped_and_owner_checked(hm):
    from hivemind.errors import ConflictError
    key = f'adk:{APP}:same'
    other = hm.write_memory(type='episode', title='Other project', project='demo', agent='codex', source_key=key)
    svc = HivemindMemoryService(hm, project_map={APP: 'sample-project'})
    svc._ingest(APP, 'owner', 'First', 'same', True)
    svc._ingest(APP, 'owner', 'Second', 'same', True)
    assert hm.get(other['id'])['body'] == 'Other project'
    assert len(hm.index.docs("kind='memory' AND project='sample-project'")) == 1
    owned_by_other = hm.write_memory(type='episode', title='Other owner', project='sample-project', agent='codex',
                                     source_key=f'adk:{APP}:foreign')
    with pytest.raises(ConflictError):
        svc._ingest(APP, 'owner', 'Do not overwrite', 'foreign', True)
    assert hm.get(owned_by_other['id'])['body'] == 'Other owner'
