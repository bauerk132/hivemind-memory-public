#!/usr/bin/env bash
# Hivemind installer for macOS and Linux. Before upgrading, stop writers and jobs and back up the store and feedback database.
#   bash install.sh                 # app + local model + client configs + rules + nightly job
#   bash install.sh --remote        # also keep the read-only ChatGPT-web server running
#   bash install.sh --no-schedule   # skip the nightly job
#   bash install.sh --time=03:30    # nightly time (laptop local time)
set -euo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP="${HIVEMIND_APP:-$HOME/.hivemind-app}"      # program + virtualenv + rendered client configs
DATA="${HIVEMIND_HOME:-$HOME/.hivemind}"        # your memories (local disk, NOT inside OneDrive/Drive)
TIME="03:30"; REMOTE=""; SCHEDULE=1
for a in "$@"; do
  case "$a" in
    --remote) REMOTE="--remote" ;;
    --no-schedule) SCHEDULE=0 ;;
    --time=*) TIME="${a#*=}" ;;
    -h|--help) sed -n 2,6p "$0"; exit 0 ;;
    *) echo "unknown option $a"; exit 2 ;;
  esac
done

PY=""
for c in python3.13 python3.12 python3.11 python3; do
  if command -v "$c" >/dev/null 2>&1 &&
      "$c" -c 'import ensurepip, sys, venv; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
    PY="$(command -v "$c")"; break
  fi
done
if [ -z "$PY" ]; then
  echo "Python 3.11+ with venv and ensurepip is required. On Debian or Ubuntu install python3-venv. On macOS use python.org or Homebrew."; exit 1
fi

echo "→ Installing Hivemind app in $APP (data stays in $DATA)"
mkdir -p "$APP"
"$PY" -m venv "$APP/venv"
"$APP/venv/bin/python" -m pip install -q --upgrade pip
"$APP/venv/bin/python" -m pip install -q "$SRC[local-embeddings,keychain]"
HM="$APP/venv/bin/hivemind"
export HIVEMIND_HOME="$DATA"
mkdir -p "$HOME/.local/bin" && ln -sf "$HM" "$HOME/.local/bin/hivemind"   # `hivemind` on PATH (most shells)

"$HM" init >/dev/null                       # never overwrites an existing hivemind.toml
echo "→ Downloading the free local matching model (one time, ~70 MB)"
"$HM" models pull >/dev/null
"$HM" clients --write "$APP/clients" >/dev/null
"$HM" install-rules --target codex --target opencode --target antigravity >/dev/null

if command -v claude >/dev/null 2>&1; then
  echo "→ Wiring both Claude Code accounts"
  bash "$APP/clients/claude-code/aliases.sh" || echo "  (Claude Code wiring had warnings; see above)"
fi

if [ "$SCHEDULE" = 1 ]; then
  echo "→ Scheduling the nightly job at $TIME"
  "$HM" schedule install --time "$TIME" $REMOTE >/dev/null || echo "  (scheduler warning: run '$HM schedule show')"
fi

echo "→ Backup targets:"; "$HM" backup --list | sed 's/^/   /'
echo "Fresh installs disable nightly backup and email; configure destinations and enable them explicitly. Manual backup still writes to listed targets."
"$HM" doctor || true
cat <<NEXT

Hivemind is installed.
  Command:  hivemind   (linked in ~/.local/bin; if your shell can't find it, use $HM)
  Data:     $DATA
  Configs:  $APP/clients   (merge the OpenCode / Codex / Antigravity / Claude Desktop files; see README)

Remaining one-time steps:
  1. Notion export:   $HM secrets set notion-token     (paste the integration secret; stored in Keychain)
  2. Recap email:     $HM secrets set gmail-app-password   (Google app password; then: $HM recap --send)
  3. Try it now:      $HM nightly --dry-run
  4. ChatGPT web:     $HM remote setup                 (then follow the printed steps)
NEXT
