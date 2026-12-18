"""Several MCP server processes (one per client) hit the same ~/.hivemind at once."""

import multiprocessing as mp
import os

P = "sample-project"


def _writer(home, agent, n, q):
    os.environ["HIVEMIND_HOME"] = home
    from hivemind.config import load_config
    from hivemind.core import Hivemind
    hm = Hivemind(load_config(home))
    ids = [hm.write_memory(type="episode", title=f"{agent} step {i}", body=f"{agent} did step {i}", project=P,
                           agent=agent)["id"] for i in range(n)]
    q.put(ids)


def _claimer(home, agent, hid, q):
    os.environ["HIVEMIND_HOME"] = home
    from hivemind.config import load_config
    from hivemind.core import Hivemind
    from hivemind.errors import HivemindError
    hm = Hivemind(load_config(home))
    try:
        hm.transition_handoff(hid, status="working", agent=agent)
        q.put(("won", agent))
    except HivemindError as e:
        q.put(("lost", type(e).__name__))


def test_parallel_writers_lose_nothing(hm, home):
    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    agents = ["codex", "opencode", "antigravity", "claude-primary"]
    procs = [ctx.Process(target=_writer, args=(str(home), a, 12, q)) for a in agents]
    for p in procs:
        p.start()
    ids = [i for _ in procs for i in q.get(timeout=120)]
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    assert len(set(ids)) == 48
    hm.sync()
    n = hm.index.db.execute("SELECT COUNT(*) FROM docs WHERE kind='memory'").fetchone()[0]
    assert n == 48 and hm.verify_index()["ok"]


def test_parallel_claims_exactly_one_winner(hm, home):
    h = hm.create_handoff(title="Race me", project=P, from_agent="owner", next_step="whoever claims first")
    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    agents = ["codex", "opencode", "antigravity", "claude-primary", "claude-secondary", "chatgpt-desktop"]
    procs = [ctx.Process(target=_claimer, args=(str(home), a, h["id"], q)) for a in agents]
    for p in procs:
        p.start()
    results = [q.get(timeout=120) for _ in procs]
    for p in procs:
        p.join(60)
    winners = [r for r in results if r[0] == "won"]
    assert len(winners) == 1, results
    hm.sync(force=True)
    assert hm.get(h["id"])["meta"]["claimed_by"] == winners[0][1]
