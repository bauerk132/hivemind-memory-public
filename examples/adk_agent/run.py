"""Run one turn of the ADK worker against Hivemind:  python examples/adk_agent/run.py "your question"."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from google.adk.runners import Runner  # noqa: E402
from google.adk.sessions import InMemorySessionService  # noqa: E402
from google.genai import types  # noqa: E402

from adk_agent.agent import APP_NAME, root_agent  # noqa: E402
from hivemind.adk import HivemindMemoryService  # noqa: E402


async def main(prompt: str) -> None:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise SystemExit("Set ANTHROPIC_API_KEY (the agent's models are Claude Haiku/Sonnet/Opus).")
    memory = HivemindMemoryService(project_map={APP_NAME: os.environ.get("HIVEMIND_PROJECT", "demo")})
    runner = Runner(app_name=APP_NAME, agent=root_agent, session_service=InMemorySessionService(),
                    memory_service=memory, auto_create_session=True)
    async for event in runner.run_async(user_id="owner", session_id="demo-session",
                                        new_message=types.Content(role="user", parts=[types.Part(text=prompt)])):
        if event.content and event.content.parts and event.is_final_response():
            print("".join(p.text or "" for p in event.content.parts))


if __name__ == "__main__":
    asyncio.run(main(" ".join(sys.argv[1:]) or "What handoffs are waiting for ADK?"))
