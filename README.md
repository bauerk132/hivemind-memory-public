# HiveMind: local-first shared memory and handoffs

> Public source snapshot. No live data, credentials, personal configuration or private Git history is included. Optional integrations require your own configuration. Keep the default MCP setup local unless you intentionally configure remote access.

One local memory that **Claude Code (primary + secondary account), Claude Desktop, Codex CLI, ChatGPT
desktop, OpenCode 2.0, Antigravity and Google ADK agents** all read and write through a single MCP server.
It supports dated **handoffs** between agents (A2A-style states, exclusive claims) and **hybrid RAG**
retrieval (BM25 + vectors → RRF → recency/importance → MMR, plus optional Haiku rerank).

- **Plain Markdown is the source of truth** (`~/.hivemind/memory/**.md`). You can read, search, version or edit it directly.
  SQLite (FTS5 + vectors) holds the search index. Rebuild it with `hivemind reindex --full --verify`.
- **Local retrieval by default.** Installation downloads dependencies and a FastEmbed model.
  Local search then works offline without an API key. Optional server-side Claude features: Haiku for chunk context, rerank, query expansion and
  extraction; Opus for consolidation plans; Sonnet to review them.
- **Doesn't duplicate your systems.** Todoist keeps tasks, Calendar keeps appointments, OneNote keeps raw
  notes, Notion keeps processed notes plus the 🌙 Nightly Handoff Log (fed by `memory_digest`), and repo
  handoff files are indexed read-only.

## Install (about 10 minutes, one command)

Use Python 3.11 or later with `venv` and `ensurepip`. On Debian or Ubuntu, install `python3-venv`.
Unzip the source, then run the installer for your laptop. For upgrades, see the [restore and upgrade guide](#restore-and-upgrade-to-026).

```bash
bash install.sh                                       # macOS / Linux
powershell -ExecutionPolicy Bypass -File install.ps1  # Windows: run the file; don't paste its contents
```

| What | Where | Why there |
|---|---|---|
| Program + virtualenv | `~/.hivemind-app` (`%USERPROFILE%\.hivemind-app`) | one private Python; updates never touch your data |
| Your memories | `~/.hivemind` (`%USERPROFILE%\.hivemind`) | local disk, **not** inside OneDrive/Google Drive: sync clients corrupt live SQLite files |
| Local model (free, ~70 MB) | `~/.cache/hivemind/fastembed` | downloaded once; works offline afterwards |
| Rendered client configs | `~/.hivemind-app/clients` | merge into each app (table below) |
| Backups (opt in) | Detected OneDrive / Google Drive folders and `~/HivemindBackups` by default | snapshots outside the live store |

The installer: creates the venv, installs `hivemind-memory[local-embeddings,keychain]`, runs `hivemind init`
(sets `embedder = "fastembed"`; the example project has no maintainer), downloads
the model, renders client configs, adds the protocol to Codex/OpenCode/Antigravity (and both Claude Code
accounts if `claude` is installed), schedules the nightly job, lists backup targets and runs `hivemind doctor`. It also puts `hivemind` on
your PATH (Windows: `%USERPROFILE%\.hivemind-app\bin`, macOS/Linux: `~/.local/bin`). **Open a new terminal**
afterwards, or the command won't be found yet.

Backup and recap email are **disabled by default**, including when their configuration sections are absent. The scheduled job still runs sync; Notion export requires a configured data-source ID and token. Review `~/.hivemind/hivemind.toml` (Windows: `%USERPROFILE%\.hivemind\hivemind.toml`), then run `hivemind doctor` and `hivemind backup --list` to inspect settings and candidate destinations. Listing targets does not create a backup. After enabling backups, run `hivemind backup` and check its result for snapshot paths; nightly run details are in `~/.hivemind/log/nightly/`.

Optional setup after it finishes:

1. **Notion export:** create an internal integration at notion.so/profile/integrations (capabilities: read,
   insert and update content), share the 🌙 Nightly Handoff Log with it (••• → Connections), then
   set `[notion] handoff_log = "collection://<your-data-source-id>"` in the config, then run
   `hivemind secrets set notion-token` and paste the secret (stored in Keychain / Credential Manager).
2. **Recap email:** set `[email] enabled = true` and your `from` address in the config. Turn on 2-Step Verification for your own Gmail account, create an app password at
   https://myaccount.google.com/apppasswords, copy it, then `Get-Clipboard | hivemind secrets set gmail-app-password`
   (macOS: `pbpaste | hivemind secrets set gmail-app-password`). `hivemind recap --check` tests the sign-in
   without sending. Preview with `hivemind recap` (one Haiku call; add `--writer none` for zero tokens), send one with
   `hivemind recap --send`.
3. **Backups:** set `[backup] enabled = true` and review `targets` and `local_dir` in the config.
   Run `hivemind backup --list`, then `hivemind backup` to create and inspect the first snapshot.
4. **Try a run:** `hivemind nightly --dry-run --date YYYY-MM-DD` prints the report without writing anything.
5. **ChatGPT web (optional):** `hivemind remote setup` (see "Internet access" below).

Then wire each client. Every client runs its own `hivemind serve` over stdio against the same
`~/.hivemind`, and `HIVEMIND_AGENT` sets its identity:

| Client | What to do (files are in `~/.hivemind-app/clients/…`) | Identity |
|---|---|---|
| Claude Code (both accounts) | `bash claude-code/aliases.sh` (user-scope MCP for `~/.claude` and `~/.claude-secondary`, protocol import, subagents), then merge `settings.primary.json` / `settings.secondary.json` (SessionStart hook, env, read-tool permissions). Use `alias claude2='CLAUDE_CONFIG_DIR=~/.claude-secondary claude'`. | `claude-primary`, `claude-secondary` |
| Claude Desktop | merge `claude-desktop/claude_desktop_config.json` | `claude-desktop` |
| Codex CLI + ChatGPT desktop | merge `codex/config.toml` into `~/.codex/config.toml` (shared by both); `hivemind install-rules --target codex` | `codex` (optional `chatgpt-desktop` entry) |
| OpenCode 2.0 | merge `opencode/opencode.jsonc` (V2 `mcp.servers` + `agents`); `hivemind install-rules --target opencode` | `opencode` |
| Antigravity | merge `antigravity/mcp_config.json` into `~/.gemini/config/mcp_config.json`; `hivemind install-rules --target antigravity` | `antigravity` |
| ChatGPT web (optional) | see `chatgpt-web/README.md`: read-only HTTP + path token + tunnel | `chatgpt-web` |
| Google ADK 2.x | `HivemindMemoryService` + `McpToolset`; see `examples/adk_agent/` | `adk:<app>` |

## Daily use

Agents follow `AGENTS.md` (installed into each tool's global rules):

- **Session start:** `memory_context(task, project)`, which Claude Code runs automatically from the
  SessionStart hook.
- **During work:** `memory_write` for each decision, gotcha, fact or preference, with evidence. Supersede
  instead of editing someone else's memory.
- **End of session or switching agents:** write an episode, then `handoff_create` with goal, done,
  stopped_at, next_step and acceptance. The receiver runs `handoff_claim` before starting and
  `handoff_update completed` with evidence when done.

Try these commands in a terminal.

```bash
hivemind context "Release tests" --project example
hivemind search "why sqlite" --project example
hivemind add decision "Use SQLite for local search" --project example --evidence "docs/ARCHITECTURE.md"
hivemind handoff new "Check release" --to codex --project example --next-step "Run the test suite"
hivemind handoff list --to claude
echo "# quick note" > ~/.hivemind/handoffs/inbox/note.md && hivemind sync   # inbox → handoff
hivemind digest --json            # what the nightly job exports to the 🌙 Nightly Handoff Log
hivemind nightly --dry-run        # preview tonight's report (no writes)
hivemind backup --list            # where backups go
hivemind reindex --full --verify  # rebuild, then check files, metadata, chunks, FTS and vector sizes
hivemind forget mem_… --reason "obsolete"   # hard delete (the operator/author), tombstone logged
```

## Nightly job, Notion report and email

`hivemind nightly` runs daily at **3:30 AM laptop time** (launchd / Task Scheduler / systemd timer; a run
missed while the laptop sleeps starts when it wakes). Runs before 8 PM report the previous day, so late-night
sessions count toward the right day. Steps, each reported separately (one failure never stops the rest):

1. **Sync** the index with the Markdown files.
2. **Summary maintainer** for each project with a configured `maintainer`:
   `opencode run --agent hivemind-maintainer` with the instructions on stdin, only if something changed since
   the last summary.
   The new summary supersedes the old one; nothing is overwritten.
3. **Backup**, if enabled (below).
4. **Notion export** to the 🌙 Nightly Handoff Log: one 🐝 `<date> — Hivemind nightly report` row (run
   status, what got done per project/agent, changes to shared memory with summary diffs, what needs the operator),
   plus rows for agents that didn't write their own (`rows = "fill-gaps"`). Re-runs update the same pages;
   missed nights are caught up (up to 7 days).
5. **Recap email**, if enabled and configured, sent by the laptop through Gmail (below).

None of this uses Notion AI credits: the Notion steps use the public API with an integration token, and
there is no Notion custom agent. Logs: `~/.hivemind/log/nightly/<date>.json`; maintainer transcripts next
to them.

### Recap email

Subject: `Hivemind recap — Thu Oct 15, 2026: 4 updates · 1 needs you` (or `quiet day`, or a catch-up range).
Body: **Short version** (2–5 lines) → **Needs you** → **What got done** by project → **Changes to shared
memory** → **Nightly run** status → link to the Notion report row.

- Everything except the short version is built by code from shared memory and the rows agents wrote in the
  🌙 Nightly Handoff Log, so counts are exact and it costs zero tokens.
- The short version is one small headless call: by default **Claude Haiku on the secondary account**
  (`CLAUDE_CONFIG_DIR=~/.claude-secondary claude -p --model haiku`, data on stdin, no MCP servers, no
  hooks). Switch with `[email] writer = "codex" | "opencode" | "none"`. If the call fails, times out or
  returns a login error, the email still goes out without it.
- One email per date (`hivemind recap --send --force` resends). If the laptop missed nights, the next email
  covers them all. No email in the morning? Run `hivemind doctor`.
- **Sending fails?** `hivemind recap --check` shows the address, the password's shape (length only, never the
  value), who issued the mail server's certificate and whether sign-in works. The sender tries port 587, then
  AUTH LOGIN, then port 465. A non-Google certificate means antivirus "mail shield" scanning is in the way:
  turn it off for outgoing mail. A bad password: make a new app password and store it with `Get-Clipboard |`
  as above (pasting into the hidden prompt on Windows can save Ctrl+V instead of the text).
- If a scheduled run can't use Claude's login, run `CLAUDE_CONFIG_DIR=~/.claude-secondary claude setup-token`
  and store the result with `hivemind secrets set claude-oauth-token`.

## Backups (memories are kept forever)

Nothing is pruned from memory: replaced memories are kept as `superseded`, deletions only happen through
`hivemind forget` (moved to `.trash`). `hivemind backup` writes, per target (nightly backup requires `[backup] enabled = true`):

- `mirror/`: an exact, browsable copy of every Markdown file, the log and the config;
- `snapshots/daily/hivemind-YYYY-MM-DD.zip`: kept 30 days, includes a consistent copy of the index;
- `snapshots/monthly/hivemind-YYYY-MM.zip`: kept forever.

Targets: OneDrive and Google Drive for desktop folders are found automatically (macOS `~/Library/CloudStorage`,
Windows `%OneDrive%` and `G:\My Drive`), plus snapshots in `~/HivemindBackups` on the laptop.
Use `hivemind backup --list` to see the destinations. Keep backups outside the live home.

### Restore and upgrade to 0.2.6

- Stop all agents, servers and scheduled jobs using the home before restoring or upgrading.
  Back up the current home before an upgrade. Restart every client on the same version.
- Run `hivemind restore <snapshot.zip-or-mirror-directory>`. A populated destination requires `--force`.
  Restore validates and indexes a temporary copy offline, keeps local secrets and moves the old home
  to the sibling directory printed as `previous_data`. Allow disk space for both copies.
- Run `hivemind reindex --full --verify` with the intended configuration. The first normal sync after
  restore replaces temporary hash embeddings with the configured model and includes external sources.
  A failed migration remains pending for retry.
- Regenerate and review older consolidation proposals. Version 0.2.6 requires a snapshot of the reviewed
  inputs. If a write conflicts with a manual edit, sync and read the latest revision before retrying.
- After an interrupted write, keep the entire `index/` folder until recovery completes. If recovery
  reports a conflicting edit, preserve a copy of the home, including `index/.write-journal/`, before
  reconciling the listed files. Do not delete the database or journal to clear the warning.
- `nightly --dry-run` previews local notes and pending inbox items in a temporary copy using hash embeddings.
  It skips external sources, model calls, backup and delivery. `install-rules --dry-run` leaves client
  files and the local protocol unchanged.

For the full test suite, install `python -m pip install '.[dev,adk,local-embeddings]'` in a virtual
environment and run `python -m pytest -ra`. The semantic tests need the local embedding model on first use.

## Internet access (ChatGPT web)

ChatGPT on the web can only reach servers on the internet. Hivemind exposes a **read-only** server for it:

```bash
hivemind remote setup                 # prints the connector URL; creates the connector's own token if none exists
hivemind schedule install --remote    # keeps `serve --http --path-token --read-only` running on 127.0.0.1:8765
tailscale funnel --bg 8765            # public HTTPS at https://<laptop>.<tailnet>.ts.net
```

Paste the printed `https://…/mcp/<token>` URL into ChatGPT developer mode with auth "none". Anyone with the
URL can read your memory: treat it like a password.

**Two tokens, two servers.** Keeping them separate means rotating one never breaks the other:

| Token (secret name) | Used by | Where it is checked |
|---|---|---|
| `http-token` | the main server (`hivemind serve --http`, port 8766), Muse's `Authorization: Bearer` setting | bearer header |
| `remote-token` | the connector URL (`/mcp/<token>`, port 8765) | the URL path |

- Until you run `hivemind remote setup --rotate` once, `remote-token` does not exist and the connector falls back to
  `http-token`, so your existing ChatGPT URL keeps working after an upgrade. `hivemind remote setup` says when it is
  still sharing the main token.
- `hivemind remote setup --rotate` writes a new `remote-token` only. It never changes `http-token`, so Muse keeps
  working. Paste the new URL into ChatGPT afterwards.
- Servers read the saved token again when a client's token does not match, at most every 5 seconds. After a rotate
  you do not need to restart anything; the new token works within about 5 seconds.

Check and copy without printing secrets:

```bash
hivemind token check                  # asks each running server whether its saved token is accepted
hivemind token copy main              # Muse's bearer token -> clipboard (for Muse's settings)
hivemind token copy connector         # full connector URL -> clipboard (for ChatGPT)
```

`token check` reports `OK`, `WRONG TOKEN` (the server expects a different one; wait a few seconds and run it again,
or restart an old server), or `NOT RUNNING`, and says whether the connector still shares the main token. Clipboard
support: `clip` on Windows, `pbcopy` on macOS, `wl-copy` or `xclip` on Linux.

Desktop apps (Claude, Codex, ChatGPT desktop, OpenCode, Antigravity) stay local and never need this.

## Model routing

| Role | Model | Where |
|---|---|---|
| Scribe / researcher | `claude-haiku-5-5` | Claude Code subagents `memory-researcher` and `memory-scribe`; OpenCode subagents; Hivemind server features (contextual chunks, rerank, expansion, ADK extraction, episode compression); ADK worker |
| Planner | `claude-opus-5-5` | Main Claude Code session; `hivemind-planner`; consolidation plans; ADK planner |
| Advisor | `claude-sonnet-5-5` | `hivemind-advisor` subagent (fresh context, read-only); consolidation review; ADK advisor |

Claude Code's built-in `/advisor` only accepts Fable or Opus 5+ under an Opus 5.5 main model, so the
Sonnet advisor runs as a **subagent**.

## Status

- **Implemented and tested in a sandbox** (Linux, Python 3.13, mcp 2.3.0, google-adk 2.12.0): see `tests/`,
  including the eval-v0.1 acceptance set (`evals/eval-v0.1.md`) and the nightly pipeline (`tests/test_nightly.py`).
- The nightly job sends mail only when configured. Set `[email] writer = "none"` for a recap without a model call.

See `docs/ARCHITECTURE.md` for design rationale, the security model and sources.
