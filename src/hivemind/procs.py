"""Run the agent CLIs (opencode, claude, codex) from the nightly job.

Schedulers (launchd, Task Scheduler, systemd) start with a minimal PATH and no console, so binaries are looked up
in the usual install dirs too, their own folder is put on PATH (npm-installed CLIs need `node` next to them), output
is decoded as UTF-8, and Windows never flashes a console window at 3:30 AM.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

EXTRA_PATH = ["~/.opencode/bin", "~/.local/bin", "~/bin", "/opt/homebrew/bin", "/usr/local/bin", "~/.bun/bin",
              "~/.npm-global/bin", "~/.claude/local", "~/AppData/Roaming/npm", "~/AppData/Local/Programs/opencode",
              "~/.cargo/bin"]


def which(cmd: str) -> str | None:
    if os.path.isabs(cmd):
        return cmd if os.path.exists(cmd) else None
    extra = os.pathsep.join(str(Path(p).expanduser()) for p in EXTRA_PATH)
    return shutil.which(cmd) or shutil.which(cmd, path=extra)


def tool_env(exe: str, extra: dict | None = None) -> dict:
    dirs = [str(Path(exe).parent)] + [str(Path(p).expanduser()) for p in EXTRA_PATH]
    env = {**os.environ, **{k: str(Path(v).expanduser()) if str(v).startswith("~") else str(v)
                            for k, v in (extra or {}).items()}}
    env["PATH"] = os.pathsep.join([env.get("PATH", "")] + [d for d in dirs if d not in env.get("PATH", "")])
    return env


def run_tool(argv: list[str], *, env: dict, cwd, timeout: float, input: str | None = None):
    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(argv, cwd=cwd, env=env, input=input, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, **kwargs)
