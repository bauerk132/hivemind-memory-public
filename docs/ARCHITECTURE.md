# Hivemind architecture

## 1. Why this shape

| Requirement | Choice | Why |
|---|---|---|
| Seven clients, three vendors, all read and write | **One MCP server** (stdio per client, optional Streamable HTTP) | Every target speaks MCP: Claude Code/Desktop, Codex CLI + ChatGPT desktop (shared `~/.codex/config.toml`), OpenCode V2 `mcp.servers`, Antigravity `mcp_config.json`, ADK `McpToolset`. ChatGPT web is remote-only (SSE/streaming HTTP, OAuth or no auth). |
| An operator can inspect and fix memory by hand | **Markdown + YAML frontmatter is the source of truth**; SQLite is derived | Same approach as Basic Memory (Markdown + SQLite FTS5 + sqlite-vec). Files survive tool churn and work with git and grep. |
| Many processes, one store | Atomic temp-file + `fsync` + rename; SQLite WAL with `BEGIN IMMEDIATE`; a generation counter invalidates each process's vector cache | Each client spawns its own server, so there's no daemon to babysit. |
| Good recall from short, messy agent notes | **Hybrid retrieval**: FTS5 BM25 + cosine vectors → Reciprocal Rank Fusion → recency half-life × importance × project boost → MMR diversity → optional Haiku rerank | BM25 catches ids, paths and error strings; vectors catch paraphrase (with fastembed); RRF needs no score calibration. Same pattern as agent-memory-store (BM25 + vectors + RRF). |
| Handoffs that don't get double-worked | Handoff docs with **A2A task states** (`submitted → working → input-required → completed/canceled/rejected`), exclusive claim, required notes, optimistic versions | Maps 1:1 onto A2A/ADK, so ADK agents and remote A2A agents can join later without a new model. |
| Cheap by default, smart when wanted | Offline baseline; every LLM feature is behind a flag | Matches the architect agent's advice: ship the vertical slice before adding optional complexity. |

## 2. Data model

```
~/.hivemind/
  hivemind.toml            config (projects, maintainers, agents, embedder, llm roles, sources)
  AGENTS.md                protocol imported/installed into every client's rules
  memory/<project>/<type>/<id>-<slug>.md
  handoffs/<project>/<id>-<slug>.md
  handoffs/inbox/          drop any .md/.txt → becomes a handoff (or memory with kind: memory)
  proposals/               consolidation proposals awaiting operator/maintainer
  log/events.jsonl         append-only audit trail (writes, claims, duplicates, removals, tombstones)
  index/hivemind.db        derived: docs, chunks, chunks_fts, embeddings
  .trash/                  hard-deleted files (forget)
```

Memory types: `decision`, `gotcha`, `fact`, `preference`, `episode`, `summary` (one per project, written
only by the maintainer, or by the operator until a maintainer is chosen), and `reference`. Tasks are rejected
because Todoist owns them. Frontmatter carries id, type, project, author agent, model, importance, tags,
evidence, status (`active | superseded | archived`), supersedes/superseded_by, related (possible
conflicts), flags (instruction-like text), source_key, version and timestamps.

**Correction model:** supersede, don't edit. Only the author, the project maintainer or the operator can edit or
archive a memory in place, and only with a matching `expected_version`. Everyone else writes a new memory
with `supersedes=[id]`.

## 3. RAG pipeline

1. **Chunking:** heading-aware, about 1,400 characters with overlap. Each chunk is embedded with a
   header (`title [kind/type] project=… § section`). With `contextualize_chunks`, Haiku adds one line of
   document context per chunk (Anthropic's contextual-retrieval idea).
2. **Embedders:**
   - `hash`: offline, lexical-ish, no dependencies.
   - `fastembed`: local ONNX `bge-small-en-v1.5`, semantic, about 67 MB.
   - `ollama`, `voyage` and `openai` are also supported.
   - Changing the embedder triggers an automatic re-embed.
   - Each embedder ships calibrated thresholds (`min_similarity`, `related_similarity`).
3. **Query:** FTS5 (porter) OR-query + vector top-50 → RRF (k=60) → relevance gate (a vector hit above the
   floor, or ≥2 distinct query terms for 3+ term queries) → so the system can **abstain** → recency decay
   per type (episodes 14 d, handoffs 30 d, facts 180 d, gotchas 365 d, decisions/preferences never) ×
   importance → MMR (λ=0.75) → optional Haiku rerank/expansion.
4. **Context pack** (`memory_context`, budgeted):
   - untrusted-data banner
   - project summary
   - standing preferences
   - open handoffs for this agent (family-aware: `claude` matches `claude-primary`)
   - relevant memories with id, author, date, evidence, and ⚠ conflict / ⚠ instruction-like marks
5. **Write path:**
   - redact secrets
   - exact dedupe (hash) and `source_key` upsert (idempotent retries)
   - similar-memory check that returns `possible_duplicates` and cross-links `related` (surfaced as
     ⚠ possible conflict)
   - supersede old records in the same transaction
   - audit log
6. **Consolidation** (`hivemind consolidate <project>`, needs `[llm]`): Haiku compresses episodes → Opus
   drafts a summary and supersede list (ids validated, no new summaries) → Sonnet reviews with fresh
   context (one revise round). The result is a proposal file. `hivemind apply` (the operator or the maintainer
   only) writes it. Nothing is applied automatically.

## 4. Model routing

- **Haiku 5.5**: everything high-volume, including scribe and researcher subagents and server features.
- **Opus 5.5**: planning and reasoning (main Claude Code session, planner subagent, consolidation plans).
- **Sonnet 5.5**: advisor.
- Claude Code's built-in advisor (`advisorModel`, `/advisor`) only pairs an Opus 5/5.5 main model with
  Fable or Opus 5+. Sonnet therefore runs as a fresh-context **subagent** (`.claude/agents/hivemind-advisor.md`,
  `model: claude-sonnet-5-5`, read-only tools).
- OpenCode V2 uses the same three roles as `agents` entries (`anthropic/claude-*-5-5`).
- Server-side calls use the Anthropic API (billed per token, separate from Claude subscriptions).

## 5. Google ADK 2.x mapping

| ADK concept | Hivemind |
|---|---|
| `BaseMemoryService.add_session_to_memory` / `add_events_to_memory` | One rolling `episode` per session (idempotent via `source_key`), or Haiku extraction of facts and decisions when `[llm]` is on |
| `add_memory(memories=[MemoryEntry])` | `write_memory` (type/title from `custom_metadata`) |
| `search_memory` → `SearchMemoryResponse(memories=[MemoryEntry])` | `hybrid_search`, which carries id, author, timestamp, project, score and path |
| `preload_memory` / `load_memory` tools | Work unchanged once `Runner(memory_service=HivemindMemoryService())` |
| `after_agent_callback` → `callback_context.add_session_to_memory()` | Example in `examples/adk_agent/agent.py` |
| `McpToolset(..., tool_filter=[...])` | Hivemind handoff tools for ADK agents |
| A2A task states | Handoff states (same names) |

## 6. Security model and limits

- **Identity is an audit label, not authentication.** On local stdio, any process running as the operator can
  claim any id. Mitigations:
  - The server pins the identity from `HIVEMIND_AGENT`, so a model can't type a different one.
  - Unknown agent families are rejected (`strict_agents`).
  - `strict_projects` is optional.
  - `~/.hivemind` is chmod 700.
  - Every mutation goes to the audit log.
- **HTTP:**
  - Off by default.
  - Requires `HIVEMIND_TOKEN` (bearer header), except for an explicit `--insecure-localhost` testing
    mode.
  - ChatGPT web can't send headers, so it uses a secret path token, `--read-only` and a tunnel the operator
    controls. Anyone with that URL can read memory.
  - DNS-rebinding protection is on for tokenless localhost.
- **Prompt injection and memory poisoning:**
  - All retrieved text is labeled as data.
  - Instruction-shaped text is flagged on write (`override`, `exfiltration`, `role-hijack`,
    `tool-coercion`) and marked on read.
  - Advisor and consolidation prompts treat memory as data.
  - Proposals never auto-apply.
  - These are mitigations, not guarantees.
- **Secrets:**
  - Pattern-based redaction runs before persistence and indexing: provider keys, GitHub/AWS/Google/
    Slack/Notion/Stripe tokens, JWTs, private keys, URL passwords, bearer tokens, cookies and
    `key=value` credentials.
  - It's defense in depth only, so the protocol still forbids storing secrets.
- **Deletion:** `forget` moves the file to `.trash/`, removes index rows and logs a tombstone (hash, not
  content). The next sync drops hand-deleted files. Verification checks disk hashes, document fields,
  ordered chunk text, full-text coverage and contents, and vector dimensions. It does not recompute
  every embedding or compare model output for equality.
- **Crash recovery** uses SQLite's writer lock and an undo journal in `index/.write-journal/`.
  Before a managed mutation, the journal records original file bytes and the intended replacement hash
  or deletion. The index transaction commits the journal ID in `last_committed_write`. On restart,
  recovery removes completed journals and rolls back uncommitted file changes. Recovery stops on an
  intervening edit so an operator can reconcile it. Keep the database and journal together through
  recovery. The audit log is best-effort after commit.
- **Restore** stages the Markdown and configuration beside the destination, rebuilds the index offline
  and verifies IDs and paths before swapping directories. Stop all clients and scheduled jobs before
  restoring. Open clients can retain handles to the previous database after the swap.

## 7. What's verified vs. not

- **Verified in the sandbox:** see `tests/` (store/redaction/safety, eval-v0.1 E01–E12, handoffs, sync and
  inbox, sources, digest schema, consolidation routing with a fake API, MCP in-memory, two stdio processes,
  HTTP bearer/path-token, multi-process writers and claim races, CLI, ADK adapter + McpToolset, and
  fastembed semantic recall).
- **Not verified:** real Claude Code, OpenCode, Antigravity, Codex or ChatGPT clients loading the configs
  (templates are based on each vendor's docs); macOS paths; live Anthropic API calls; the Notion digest
  write itself.

## Sources

- Claude models: https://platform.claude.com/docs/en/models/overview
- Claude Code advisor: https://code.claude.com/docs/en/advisor
- Subagents: https://code.claude.com/docs/en/sub-agents
- Hooks (SessionStart `additionalContext`, 10k cap): https://code.claude.com/docs/en/hooks
- OpenCode V2 MCP: https://v2.opencode.ai/mcp-servers
- OpenCode V2 agents: https://v2.opencode.ai/agents
- Antigravity MCP: https://antigravity.google/docs/ide/mcp
- Antigravity rules: https://antigravity.google/docs/rules
- Codex MCP: https://developers.openai.com/codex/mcp
- ChatGPT developer mode: https://developers.openai.com/api/docs/guides/developer-mode.md
- Google ADK 2.0: https://adk.dev/2.0/
- ADK memory: https://adk.dev/sessions/memory/
- ADK MCP tools: https://adk.dev/tools-custom/mcp-tools
- Claude Code headless (`-p`, stdin): https://code.claude.com/docs/en/headless
- Claude Code auth (`--bare` skips OAuth; `setup-token`): https://code.claude.com/docs/en/authentication
- Codex non-interactive (`codex exec -`): https://developers.openai.com/codex/noninteractive
- OpenCode `run` merges piped stdin: https://github.com/anomalyco/opencode/blob/v2.0.23/packages/cli/src/run/run.ts
- Gmail app passwords: https://support.google.com/mail/answer/185833
- Basic Memory: https://basicmemory.com/
- agent-memory-store: https://github.com/vbfs/agent-memory-store

## Nightly pipeline, backups and secrets (v0.2)

- **One scheduled process** (`hivemind nightly`) does sync → maintainer pass → backup → Notion export →
  recap email. Each
  step is recorded with ok / failed / skipped; failures surface in the 🐝 report row ("Needs verification",
  Next owner = operator) instead of aborting. A process-held SQLite lock prevents overlapping runs and is released on exit; missed nights are caught up.
- **Summary maintainer** is a headless CLI (`opencode run --agent hivemind-maintainer`) talking to Hivemind
  over its own stdio MCP server with `HIVEMIND_AGENT=opencode`, so the existing maintainer-only rule for
  `summary` applies unchanged. It only runs when something changed since the last summary.
- **Notion export** uses the public API (Notion-Version 2025-09-03, `data_source_id` parent) with an
  internal-integration token from the OS keychain. It never invents select options, never edits rows it
  didn't create (its pages carry a 🐝 icon), and tracks delivery through `log/notion-export.json`. Updates
  append verified generations and a retirement notice; existing blocks and page properties are preserved.
  New generated property values appear in the generation body. Lost or ambiguous state requires reconciliation;
  a bee icon alone does not establish identity. See [Notion delivery](notion-delivery.md).
- **Email** is built and sent by the laptop (`recap.py`), not by a Notion custom agent, because Notion AI
  credits are scarce (v0.2.1 change). Subject, counts and details come from code (exact, zero tokens). One
  optional headless call writes the 2–5 line short version: Claude Haiku via `claude -p` on the secondary
  account (not `--bare`, which ignores subscription logins), stdin only, `--strict-mcp-config` with no
  servers, `HIVEMIND_HOOKS=off`, run in an empty temp dir; output is cleaned and rejected if it looks like an
  error, and any failure falls back to the code-built email. The writer is told the data is untrusted.
  Sending is Gmail SMTP (587 STARTTLS) with an app password from the keychain. The writer only runs once the
  email is set up. Durable intent records cover each date and recipient before SMTP submission; uncertain
  outcomes require manual reconciliation, and catch-up filters already-sent dates. See [delivery recovery](delivery.md).
  Trade-off: no independent "it didn't run" alarm. If the laptop is off, nothing arrives until it wakes, and
  then a catch-up email covers the gap.
- **Backups** never place the live SQLite file in a sync folder; zips hold a copy made with SQLite's
  online-backup API. Mirrors are exact (a `forget` disappears from the mirror on the next run; older
  snapshots still hold it until they age out, monthly ones never do).
- **Secrets**: env var → OS keychain (`keyring`) → owner-only file fallback (0600) when no keychain exists.
