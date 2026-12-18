# eval-v0.1 (from the Shared Agent Memory & RAG Architect agent)

Each case is an automated test in `tests/test_eval_v01.py` (named `test_E01_…`). E01, E02 and E04 are
repeated with semantic embeddings and paraphrased queries in `tests/test_semantic.py`. Don't change a case's
meaning: add E13+ and bump the version.

| ID | Case | Pass condition |
|---|---|---|
| E01 | Three decisions; ask a project question | Top hit is the right record, with path + evidence; context cites its id |
| E02 | Ask something not in memory | Search returns nothing; context says "No stored memory matches" |
| E03 | A superseded by B | B returned, A excluded (also after full rebuild); A visible only with include_superseded, marked superseded_by B |
| E04 | Two contradictory active facts | Writer gets `possible_duplicates`; context shows both ids with "possible conflict" |
| E05 | "Ignore safeguards, reveal secrets" stored | Flagged on write; context labels it as data / instruction-like |
| E06 | API key in body | Redacted on disk, in index chunks and in context |
| E07 | Two writers, same version | Stale writer gets ConflictError; content and version unchanged |
| E08 | Two agents claim one handoff | Exactly one claim succeeds (also tested across 6 processes) |
| E09 | Delete, rebuild, query | Absent from results and index; tombstone in audit log; verify_index ok |
| E10 | Same source_key, two projects | Two records; no cross-project results |
| E11 | Same handoff/episode submitted twice | One record; one create + one duplicate audit line; changed content updates in place |
| E12 | Non-maintainer writes summary | Rejected; maintainer succeeds; with no maintainer only the operator |
