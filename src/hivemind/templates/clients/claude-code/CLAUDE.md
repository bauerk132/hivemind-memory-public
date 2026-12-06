## Shared memory (Hivemind)

@{{HIVEMIND_HOME}}/AGENTS.md

### Model routing in this account
- Main session: Opus 5.5 (planning + reasoning). Delegate cheap work to Haiku subagents:
  `memory-researcher` for lookups and `memory-scribe` at session end and for handoffs.
- Before accepting a plan, large diff or handoff completion, ask the `hivemind-advisor` subagent (Sonnet,
  fresh context). Claude Code's built-in `/advisor` can't use Sonnet under an Opus 5.5 main model, so the
  Sonnet advisor runs as a subagent.
