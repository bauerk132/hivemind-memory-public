#!/usr/bin/env bash
# Wire Hivemind into BOTH Claude Code accounts. Source or run once: bash aliases.sh
# Primary uses ~/.claude; secondary keeps its own login/settings in ~/.claude-secondary.
set -euo pipefail
PY="{{PYTHON}}"
HOME_DIR="{{HIVEMIND_HOME}}"

# 1) user-scope MCP server per account (identity pinned per account)
claude mcp add --scope user hivemind -e HIVEMIND_HOME="$HOME_DIR" -e HIVEMIND_AGENT=claude-primary \
  -- "$PY" -m hivemind serve || true
CLAUDE_CONFIG_DIR="$HOME/.claude-secondary" claude mcp add --scope user hivemind \
  -e HIVEMIND_HOME="$HOME_DIR" -e HIVEMIND_AGENT=claude-secondary -- "$PY" -m hivemind serve || true

# 2) protocol import in each account's CLAUDE.md (idempotent)
"$PY" -m hivemind install-rules --target claude
"$PY" -m hivemind install-rules --target claude --claude-dir "$HOME/.claude-secondary"

# 3) subagents (planner=Opus, advisor=Sonnet, researcher/scribe=Haiku) for both accounts
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for d in "$HOME/.claude/agents" "$HOME/.claude-secondary/agents"; do
  mkdir -p "$d" && cp "$HERE"/agents/*.md "$d"/
done

echo "Merge settings.primary.json into ~/.claude/settings.json and settings.secondary.json into"
echo "~/.claude-secondary/settings.json (hook + env + read-tool permissions), then add to your shell rc:"
echo "  alias claude2='CLAUDE_CONFIG_DIR=\$HOME/.claude-secondary claude'"
