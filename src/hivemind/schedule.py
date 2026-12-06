"""Install the nightly job (and optionally the always-on remote server) with the OS's own scheduler.

macOS: launchd LaunchAgents (a run missed while asleep starts on wake).
Windows: Task Scheduler via PowerShell (StartWhenAvailable catches up missed runs; pythonw = no console flash).
Linux: systemd user timer (Persistent=true catches up), else a crontab line.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

from .errors import HivemindError

LABEL = "com.hivemind.nightly"
REMOTE_LABEL = "com.hivemind.remote"
WIN_TASK = "Hivemind Nightly"
WIN_REMOTE = "Hivemind Remote"


def detect_platform() -> str:
    return {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")


def _hhmm(t: str) -> tuple[int, int]:
    try:
        h, m = (int(x) for x in t.split(":"))
        assert 0 <= h < 24 and 0 <= m < 60
        return h, m
    except Exception as e:  # noqa: BLE001
        raise HivemindError(f"--time must be HH:MM (24h), got {t!r}") from e


def _argv(home: Path, *args: str, python: str | None = None) -> list[str]:
    return [python or sys.executable, "-m", "hivemind", "--home", str(home), *args]


REMOTE_ARGS = ("--agent", "chatgpt-web", "serve", "--http", "--path-token", "--read-only", "--port", "8765")
REMOTE_WRITE_ARGS = ("--agent", "chatgpt-web", "serve", "--http", "--path-token", "--port", "8765")


def render(home: Path, *, time: str = "03:30", platform: str | None = None, remote: bool = False,
           remote_read_only: bool = True, python: str | None = None, user_home: Path | None = None) -> dict:
    """Return {"files": [(path, text)], "commands": [[argv]...], "notes": [...]} without touching the system."""
    platform = platform or detect_platform()
    h, m = _hhmm(time)
    uh = Path(user_home or Path.home())
    logs = home / "log" / "nightly"
    files, cmds, notes = [], [], []
    rargs = REMOTE_ARGS if remote_read_only else REMOTE_WRITE_ARGS
    rdesc = "Hivemind read-only server for ChatGPT web" if remote_read_only else "Hivemind remote server (scoped write)"
    path_env = os.pathsep.join([str(Path(python or sys.executable).parent), str(uh / ".opencode" / "bin"),
                                str(uh / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"])
    if platform == "macos":
        la = uh / "Library" / "LaunchAgents"
        nightly = {
            "Label": LABEL, "ProgramArguments": _argv(home, "nightly", python=python),
            "EnvironmentVariables": {"HIVEMIND_HOME": str(home), "PATH": path_env},
            "StartCalendarInterval": {"Hour": h, "Minute": m},
            "StandardOutPath": str(logs / "launchd.out.log"), "StandardErrorPath": str(logs / "launchd.err.log"),
            "ProcessType": "Background", "LowPriorityIO": True,
        }
        files.append((la / f"{LABEL}.plist", plistlib.dumps(nightly).decode()))
        cmds += [["launchctl", "bootout", f"gui/{os.getuid() if hasattr(os, 'getuid') else 501}",
                  str(la / f"{LABEL}.plist")],
                 ["launchctl", "bootstrap", f"gui/{os.getuid() if hasattr(os, 'getuid') else 501}",
                  str(la / f"{LABEL}.plist")]]
        if remote:
            srv = {"Label": REMOTE_LABEL, "ProgramArguments": _argv(home, *rargs, python=python),
                   "EnvironmentVariables": {"HIVEMIND_HOME": str(home), "PATH": path_env},
                   "RunAtLoad": True, "KeepAlive": True,
                   "StandardOutPath": str(logs / "remote.out.log"), "StandardErrorPath": str(logs / "remote.err.log")}
            files.append((la / f"{REMOTE_LABEL}.plist", plistlib.dumps(srv).decode()))
            uid = os.getuid() if hasattr(os, "getuid") else 501
            cmds += [["launchctl", "bootout", f"gui/{uid}", str(la / f"{REMOTE_LABEL}.plist")],
                     ["launchctl", "bootstrap", f"gui/{uid}", str(la / f"{REMOTE_LABEL}.plist")]]
        notes.append(f"Runs daily at {time} Mac local time; if the Mac is asleep it runs when it wakes.")
    elif platform == "windows":
        py = Path(python or sys.executable)
        pyw = py.with_name("pythonw.exe")
        exe = str(pyw if pyw.exists() or not py.exists() else py)

        def ps_args(args):
            return " ".join(f'"{a}"' if " " in a else a for a in args).replace("'", "''")
        nightly_args = ps_args(_argv(home, "nightly", python=exe)[1:])
        ps = [
            "$ErrorActionPreference = 'Stop'",
            f"$a = New-ScheduledTaskAction -Execute '{exe}' -Argument '{nightly_args}'",
            f"$t = New-ScheduledTaskTrigger -Daily -At '{h:02d}:{m:02d}'",
            "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries "
            "-DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 2)",
            f"Register-ScheduledTask -TaskName '{WIN_TASK}' -Action $a -Trigger $t -Settings $s "
            "-Description 'Hivemind: sync, summary maintainer, backup, Notion report, recap email' -Force | Out-Null",
        ]
        if remote:
            remote_args = ps_args(_argv(home, *rargs, python=exe)[1:])
            ps += [
                f"$a2 = New-ScheduledTaskAction -Execute '{exe}' -Argument '{remote_args}'",
                "$t2 = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME",
                "$s2 = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
                "-ExecutionTimeLimit (New-TimeSpan) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)",
                f"Register-ScheduledTask -TaskName '{WIN_REMOTE}' -Action $a2 -Trigger $t2 -Settings $s2 "
                f"-Description '{rdesc}' -Force | Out-Null",
                f"Start-ScheduledTask -TaskName '{WIN_REMOTE}'",
            ]
        script = home / "log" / "install-schedule.ps1"
        files.append((script, "\r\n".join(ps) + "\r\n"))
        cmds.append(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)])
        notes.append(f"Runs daily at {time} Windows local time; a run missed while off/asleep starts when available.")
    else:
        ud = uh / ".config" / "systemd" / "user"
        q = " ".join(f'"{a}"' if " " in a else a for a in _argv(home, "nightly", python=python))
        files += [
            (ud / "hivemind-nightly.service",
             f"[Unit]\nDescription=Hivemind nightly (sync, maintainer, backup, Notion report)\n\n[Service]\nType=oneshot\n"
             f"Environment=HIVEMIND_HOME={home}\nEnvironment=PATH={path_env}\nExecStart={q}\n"),
            (ud / "hivemind-nightly.timer",
             f"[Unit]\nDescription=Run Hivemind nightly\n\n[Timer]\nOnCalendar=*-*-* {h:02d}:{m:02d}:00\nPersistent=true\n\n"
             "[Install]\nWantedBy=timers.target\n"),
        ]
        cmds += [["systemctl", "--user", "daemon-reload"],
                 ["systemctl", "--user", "enable", "--now", "hivemind-nightly.timer"]]
        if remote:
            rq = " ".join(f'"{a}"' if " " in a else a for a in _argv(home, *rargs, python=python))
            files.append((ud / "hivemind-remote.service",
                          f"[Unit]\nDescription={rdesc}\n\n[Service]\n"
                          f"Environment=HIVEMIND_HOME={home}\nExecStart={rq}\nRestart=always\nRestartSec=10\n\n"
                          "[Install]\nWantedBy=default.target\n"))
            cmds.append(["systemctl", "--user", "enable", "--now", "hivemind-remote.service"])
        notes.append(f"crontab fallback: {m} {h} * * * {q} >> {logs}/cron.log 2>&1")
    return {"platform": platform, "time": time, "files": files, "commands": cmds, "notes": notes, "dirs": [logs]}


def install(plan: dict, *, run=subprocess.run) -> dict:
    written = []
    for d in plan.get("dirs", []):  # launchd won't create log folders itself
        Path(d).mkdir(parents=True, exist_ok=True)
    for path, text in plan["files"]:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(text, encoding="utf-8")
        written.append(str(path))
    results = []
    for i, argv in enumerate(plan["commands"]):
        if not shutil.which(argv[0]):
            results.append({"cmd": argv[0], "ok": False, "error": "not found"})
            continue
        p = run(argv, capture_output=True, text=True)
        ok = p.returncode == 0 or (argv[:2] == ["launchctl", "bootout"])  # bootout fails harmlessly if not loaded
        results.append({"cmd": " ".join(argv[:3]), "ok": ok, "stderr": (p.stderr or "").strip()[:300]})
    return {"platform": plan["platform"], "written": written, "commands": results, "notes": plan["notes"],
            "ok": all(r["ok"] for r in results)}


def remove(home: Path, *, platform: str | None = None, run=subprocess.run) -> dict:
    platform = platform or detect_platform()
    out = []
    if platform == "macos":
        la = Path.home() / "Library" / "LaunchAgents"
        uid = os.getuid() if hasattr(os, "getuid") else 501
        for label in (LABEL, REMOTE_LABEL):
            p = la / f"{label}.plist"
            if p.exists():
                run(["launchctl", "bootout", f"gui/{uid}", str(p)], capture_output=True)
                p.unlink()
                out.append(str(p))
    elif platform == "windows":
        for name in (WIN_TASK, WIN_REMOTE):
            r = run(["schtasks", "/Delete", "/TN", name, "/F"], capture_output=True, text=True)
            if r.returncode == 0:
                out.append(name)
    else:
        ud = Path.home() / ".config" / "systemd" / "user"
        for unit in ("hivemind-nightly.timer", "hivemind-remote.service"):
            run(["systemctl", "--user", "disable", "--now", unit], capture_output=True)
        for f in ("hivemind-nightly.timer", "hivemind-nightly.service", "hivemind-remote.service"):
            if (ud / f).exists():
                (ud / f).unlink()
                out.append(str(ud / f))
    return {"removed": out}