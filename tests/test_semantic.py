"""Semantic recall with the local ONNX embedder (pip install 'hivemind-memory[local-embeddings]').
Skipped when fastembed isn't installed. eval-v0.1 E01/E02 again, with paraphrased queries."""

import pytest

pytest.importorskip("fastembed")

P = "sample-project"


@pytest.fixture
def shm(make_hm, monkeypatch):
    # The autouse fixture clears this variable, so set it here after that fixture.
    # Semantic coverage must fail, rather than quietly exercising the hash fallback.
    monkeypatch.setenv("HIVEMIND_STRICT_EMBEDDER", "1")
    hm = make_hm(embedder="fastembed")
    assert hm.embedder.name.startswith("fastembed:")
    assert not getattr(hm.embedder, "fallback_from", None)
    hm.write_memory(type="decision", title="Nimbus uses SQLite WAL for v1", project=P, agent="claude-primary",
                    body="Chosen over Postgres for single-machine simplicity.")
    hm.write_memory(type="fact", title="Staging deploys from branch sprint1-staging", project=P, agent="codex")
    hm.write_memory(type="gotcha", title="pytest -n auto breaks the fixture DB; run serially", project=P,
                    agent="opencode")
    return hm


def test_paraphrase_recall(shm):
    assert shm.search("which database does nimbus use", project=P)[0]["title"].startswith("Nimbus uses SQLite")
    assert shm.search("where do we ship the preview environment from", project=P)[0]["title"].startswith("Staging")
    assert shm.search("how should I run the test suite", project=P)[0]["type"] == "gotcha"


def test_semantic_abstain(shm):
    assert shm.search("what is Robin's blood type", project=P) == []


def test_semantic_conflict_flag(shm):
    a = shm.write_memory(type="fact", title="Reviewer model for NMB is Sonnet 5.5", project=P, agent="claude-primary")
    b = shm.write_memory(type="fact", title="Reviewer model for NMB is Opus 5.5", project=P, agent="codex")
    assert a["id"] in [d["id"] for d in b.get("possible_duplicates", [])]
