"""`hivemind` command line: setup, serving, and the same operations the MCP tools expose."""

from __future__ import annotations

import argparse
import json
import os
import platform
import sqlite3
import sys
from pathlib import Path

from .errors import HivemindError

START, END = "<!-- hivemind:start -->", "<!-- hivemind:end -->"
RULE_TARGETS = {
    "codex": "~/.codex/AGENTS.md",
    "opencode": "~/.config/opencode/AGENTS.md",
    "antigravity": "~/.gemini/AGENTS.md",
    "claude": "~/.claude/CLAUDE.md",
}


# ---------------------------------------------------------------- helpers
def _home(args) -> Path:
    return Path(args.home or os.environ.get("HIVEMIND_HOME") or (Path.home() / ".hivemind")).expanduser()


def _hm(args, *, auto_sync: bool = True):
    from .config import load_config
    from .core import Hivemind

    cfg = load_config(_home(args))
    if getattr(args, "agent", None):
        cfg.default_agent = args.agent
    elif cfg.default_agent == "unknown":
        cfg.default_agent = "owner"  # a human at the terminal
    if getattr(args, "read_only", False):
        cfg.read_only = True
    return Hivemind(cfg, auto_sync=auto_sync)


def _out(data, as_json: bool = False) -> None:
    if isinstance(data, str) and not as_json:
        print(data)
    else:
        print(json.dumps(data, indent=2, default=str, ensure_ascii=False))


def _body(args) -> str:
    if getattr(args, "body_file", None):
        return Path(args.body_file).read_text(encoding="utf-8")
    if args.body is not None:
        return args.body
    if not sys.stdin.isatty():
        return sys.stdin.read()
    return ""


def _render(text: str, home: Path) -> str:
    exe = Path(sys.executable)
    # Forward slashes are accepted in Windows paths and are not escape
    # sequences in JSON, JSONC or TOML client configurations.
    return (text.replace("{{PYTHON}}", exe.as_posix())
            .replace("{{HIVEMIND_HOME}}", home.as_posix())
            .replace("{{HIVEMIND}}", (exe.parent / "hivemind").as_posix()))


def _upsert_block(path: Path, block: str) -> str:
    """Idempotently place `block` between hivemind markers in `path` (keeps everything else)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    wrapped = f"{START}\n{block.strip()}\n{END}"
    if START in text and END in text:
        pre, rest = text.split(START, 1)
        post = rest.split(END, 1)[1]
        new = pre + wrapped + post
        action = "updated"
    else:
        new = (text.rstrip() + "\n\n" if text.strip() else "") + wrapped + "\n"
        action = "added"
    if new == text:
        return "unchanged"
    path.write_text(new, encoding="utf-8")
    return action


# ---------------------------------------------------------------- commands
def cmd_key_audit(args) -> None:
    from .config import load_config
    from .key_audit import activate_constraint, scan_keys

    cfg = load_config(_home(args))
    if args.enable_constraint:
        report = activate_constraint(cfg)
        report["constraint"] = "enabled"
    else:
        _, report = scan_keys(cfg)
        report["constraint"] = "unchanged"
    _out(report, True)
    if report["collisions"] or report["errors"]:
        raise SystemExit(1)


def cmd_init(args) -> None:
    from .resources import template_text
    from .pathio import io_path

    home = _home(args)
    for sub in ("memory", "handoffs/inbox", "proposals", "log", "index"):
        io_path(home / sub).mkdir(parents=True, exist_ok=True)
    with_perm = []
    try:
        os.chmod(io_path(home), 0o700)  # memory is the operator's: keep other OS users out
        with_perm.append("chmod 700")
    except OSError:
        pass
    toml = home / "hivemind.toml"
    if not io_path(toml).exists() or args.force:
        io_path(toml).write_text(_render(template_text("hivemind.toml"), home), encoding="utf-8")
    io_path(home / "AGENTS.md").write_text(template_text("AGENTS.md"), encoding="utf-8")
    hm = _hm(args)
    _out({"home": str(home), "config": str(toml), "protocol": str(home / "AGENTS.md"), "permissions": with_perm,
          "index": hm.stats()["docs"], "next": [
              "edit hivemind.toml: pick a maintainer per project, add [[sources]] if wanted",
              "hivemind clients --write ./clients   # per-client MCP configs",
              "hivemind install-rules --target claude|codex|opencode|antigravity",
              "hivemind doctor"]}, True)


def cmd_serve(args) -> None:
    from .server import build_http_app, build_server

    hm = _hm(args, auto_sync=False)
    if args.agent:
        hm.cfg.default_agent = args.agent
    elif not os.environ.get("HIVEMIND_AGENT"):
        hm.cfg.default_agent = "unknown"  # MCP clients must say who they are
    if not args.http:
        server = build_server(hm, read_only=args.read_only or None, include_local_paths=args.include_local_paths)
        hm.sync()
        server.run("stdio")
        return
    import uvicorn

    if args.insecure_localhost and args.host not in ("127.0.0.1", "localhost"):
        raise SystemExit("--insecure-localhost only binds to 127.0.0.1/localhost.")
    from .secrets import get_remote_token, get_secret

    home = _home(args)
    if args.path_token:  # connector server: its own token (falls back to http-token until rotated)
        def provider():
            return get_remote_token(home)[0]
    else:  # main server: main client’s bearer token
        def provider():
            return get_secret("http-token", home)
    token = provider()
    # Provider-backed tokens refresh on expiry, so rotation needs no restart.
    remote = args.path_token or args.host.lower() not in ("127.0.0.1", "localhost", "::1")
    if remote and args.include_local_paths:
        raise SystemExit("--include-local-paths is only available to trusted local clients")
    app, path = build_http_app(hm, token=token, path_token=args.path_token, read_only=args.read_only or None, remote=remote,
                               include_local_paths=args.include_local_paths,
                               allow_unauthenticated_localhost=args.insecure_localhost, token_provider=provider)
    hm.sync()
    shown = '/mcp/<token>' if args.path_token else path
    from contextlib import ExitStack

    headless = sys.stdout is None or sys.stderr is None
    with ExitStack() as stack:
        if sys.stdout is None:
            sys.stdout = stack.enter_context(open(os.devnull, "w", encoding="utf-8"))
        if sys.stderr is None:
            sys.stderr = stack.enter_context(open(os.devnull, "w", encoding="utf-8"))
        print(f"hivemind: Streamable HTTP on http://{args.host}:{args.port}{shown} "
              f"({'read-only' if hm.cfg.read_only else 'read-write'})", file=sys.stderr)
        run_kwargs = {"host": args.host, "port": args.port, "access_log": False, "log_level": "warning"}
        if headless:
            run_kwargs["log_config"] = None
        uvicorn.run(app, **run_kwargs)


def cmd_sync(args) -> None:
    _out(_hm(args, auto_sync=False).sync(), True)


def cmd_reindex(args) -> None:
    if args.verify_clean:
        if args.full or args.verify:
            raise HivemindError("--verify-clean cannot be combined with --full or --verify")
        from types import SimpleNamespace
        from .config import load_config
        from .core import Hivemind
        from .embed import get_embedder, HashEmbedder
        from .outbound import models_allowed
        from .pathio import io_path
        from urllib.parse import quote

        cfg = load_config(_home(args))
        remote_provider = (cfg.embedder or "hash").lower() in {"openai", "voyage", "ollama"}
        policy_fallback = remote_provider and not models_allowed(cfg, None)
        if remote_provider and not policy_fallback:
            _out({"ok": False, "mismatches": [], "errors": ["clean verification does not call remote embedders"]}, True)
            sys.exit(1)
        hm = object.__new__(Hivemind)
        try:
            hm.cfg = cfg
            hm.embedder = HashEmbedder() if policy_fallback else get_embedder(cfg, local_files_only=True)
            if policy_fallback:
                hm.embedder.policy_fallback_from = cfg.embedder
            db = sqlite3.connect("file:" + quote(str(io_path(cfg.db_path)), safe=":") + "?mode=ro", uri=True)
            db.row_factory = sqlite3.Row
            hm.index = SimpleNamespace(db=db)
            try:
                res = hm.verify_clean()
            finally:
                db.close()
        except (sqlite3.Error, OSError, HivemindError) as exc:
            res = {"ok": False, "mismatches": [], "errors": [str(exc)]}
        _out(res, True)
        if not res["ok"]:
            sys.exit(1)
        return
    hm = _hm(args, auto_sync=False)
    res = hm.sync(force=args.full)
    if args.verify:
        res["verify"] = hm.verify_index()
    _out(res, True)
    if res["errors"] or (args.verify and not res["verify"]["ok"]):
        sys.exit(1)


def cmd_search(args) -> None:
    hits = _hm(args).search(args.query, project=args.project, types=args.type or None, k=args.k,
                            include_superseded=args.all)
    if args.json:
        _out(hits, True)
        return
    for h in hits:
        warn = " ⚠" + ",".join(h["flags"]) if h.get("flags") else ""
        print(f"{h['score']:>7}  [{h['type']}] {h['title']}  ({h['id']}, {h['project']}, {h['agent']}){warn}")
        print(f"         {' '.join(h['snippet'].split())[:200]}")
    if not hits:
        print("no matches")


def cmd_revision(args) -> None:
    _out(_hm(args).open_revision(args.id, args.version, args.content_hash), True)


def cmd_feedback(args) -> None:
    hm = _hm(args)
    if args.list:
        from .search_feedback import evaluation_for_query, list_feedback
        _out(evaluation_for_query(hm, args.query, args.project) if args.query else list_feedback(hm), True)
    else:
        revision = {"id": args.id, "version": args.version, "content_hash": args.content_hash}
        _out(hm.search_feedback(args.query, args.project, revision, args.label, args.source_key), True)


def cmd_context(args) -> None:
    if args.hook:  # Claude Code SessionStart hook: never fail, never block the session
        if os.environ.get("HIVEMIND_HOOKS", "").lower() in ("off", "0", "false"):
            return  # scripted runs (the recap writer) don't need memory context
        try:
            payload = json.loads(sys.stdin.read() or "{}") if not sys.stdin.isatty() else {}
            hm = _hm(args)
            if not os.environ.get("HIVEMIND_AGENT") and not args.agent:
                hm.cfg.default_agent = "claude"
            cwd = payload.get("cwd") or os.getcwd()
            project = args.project or hm.cfg.project_for_path(cwd)
            task = args.task or " ".join(filter(None, [project, Path(cwd).name, payload.get("session_title")]))
            md = hm.context(task, project=project, budget_tokens=args.budget or 1800)["markdown"]
            if payload.get("source") in ("compact", "clear"):
                md += "\n_(Re-loaded after context reset; your earlier claims and handoffs are listed above.)_"
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                     "additionalContext": md[:9500]}}))
        except Exception as e:  # noqa: BLE001
            print(f"hivemind hook skipped: {e}", file=sys.stderr)
        return
    hm = _hm(args)
    project = args.project or hm.cfg.project_for_path(os.getcwd())
    _out(hm.context(args.task or "", project=project, budget_tokens=args.budget or 2000)["markdown"])


def cmd_add(args) -> None:
    hm = _hm(args)
    _out(hm.write_memory(type=args.type, title=args.title, body=_body(args), project=args.project,
                         tags=args.tag, evidence=args.evidence, supersedes=args.supersedes,
                         importance=args.importance, source_key=args.source_key), True)


def cmd_handoff(args) -> None:
    hm = _hm(args)
    if args.hcmd == "new":
        try:
            git_data = json.loads(args.git) if args.git else None
        except ValueError:
            from .errors import HivemindError
            raise HivemindError("Invalid Git handoff JSON.") from None
        _out(hm.create_handoff(title=args.title, project=args.project, to_agent=args.to, goal=args.goal,
                               context=args.context, done=args.done, stopped_at=args.stopped_at,
                               next_step=args.next_step, acceptance=args.acceptance, evidence=args.evidence,
                               priority=args.priority, idempotency_key=args.idempotency_key,
                               git=git_data, deadline=args.deadline), True)
    elif args.hcmd == "list":
        rows = hm.list_handoffs(project=args.project, to_agent=args.to, status=args.status, limit=args.limit)
        if args.json:
            _out(rows, True)
            return
        for r in rows:
            who = f" claimed by {r['claimed_by']}" if r.get("claimed_by") else ""
            print(f"{r['priority']} [{r['status']}{who}] {r['title']}  ({r['id']} v{r['version']}, "
                  f"{r['project']}, {r['from_agent']} → {r['to_agent']})")
            if r.get("deadline"):
                reminder = f" ({r['reminder']})" if r.get("reminder") else ""
                print(f"     deadline: {r['deadline']}{reminder}")
            if r.get("next_step"):
                print(f"     next: {r['next_step'][:160]}")
        if not rows:
            print("no handoffs")
    elif args.hcmd == "renew":
        _out(hm.renew_handoff(args.id, deadline=args.deadline, expected_version=args.expected_version,
                              reason=args.reason), True)
    elif args.hcmd == "recover":
        _out(hm.recover_handoff(args.id, expected_version=args.expected_version,
                                reason=args.reason, to_agent=args.to), True)
    elif args.hcmd == "check":
        _out(hm.check_handoff(args.id, checkout=args.checkout), True)
    elif args.hcmd == "claim":
        _out(hm.transition_handoff(args.id, status="working", expected_version=args.expected_version,
                                   checkout=args.checkout, override_git=args.override_git,
                                   preview_token=args.preview_token), True)
    elif args.hcmd == "update":
        _out(hm.transition_handoff(args.id, status=args.status, note=args.note,
                                   expected_version=args.expected_version, checkout=args.checkout,
                                   override_git=args.override_git,
                                   preview_token=args.preview_token), True)


def cmd_digest(args) -> None:
    d = _hm(args).digest(day=args.date, project=args.project)
    _out(d if args.json else d["markdown"], args.json)


def cmd_review(args) -> None:
    from .review import list_reviews, resolve_review, show_review

    hm = _hm(args)
    if args.rcmd == "list":
        result = list_reviews(hm, args.project)
    elif args.rcmd == "show":
        result = show_review(hm, args.project, args.left, args.right)
    else:
        result = resolve_review(hm, args.project, args.left, args.right, token=args.token,
                                action=args.action, reason=args.reason, winner=args.winner)
    _out(result, True)


def cmd_consolidate(args) -> None:
    from .consolidate import consolidate

    _out(consolidate(_hm(args), args.project), True)


def cmd_apply(args) -> None:
    from .consolidate import apply_proposal

    _out(apply_proposal(_hm(args), args.proposal_id, force=args.force), True)


def cmd_forget(args) -> None:
    _out(_hm(args).forget(args.id, reason=args.reason or ""), True)


def cmd_stats(args) -> None:
    _out(_hm(args).stats(), True)


def cmd_clients(args) -> None:
    from .resources import iter_templates

    home = _home(args)
    if not args.write:
        for rel, _ in iter_templates("clients"):
            print(rel)
        print("\n(use --write DIR to render them with this machine's paths)")
        return
    out = Path(args.write).expanduser()
    for rel, text in iter_templates("clients"):
        dest = out / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(_render(text, home), encoding="utf-8")
        if dest.suffix == ".sh":
            dest.chmod(0o755)
        print(dest)


def cmd_install_rules(args) -> None:
    from .resources import template_text

    home = _home(args)
    if not args.dry_run:
        home.mkdir(parents=True, exist_ok=True)
        (home / "AGENTS.md").write_text(template_text("AGENTS.md"), encoding="utf-8")
    results = {}
    for target in args.target:
        if target == "claude":
            base = Path(args.claude_dir or os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()
            path = base / "CLAUDE.md"
            block = ("## Shared memory (Hivemind)\n\nFollow the shared-memory protocol for every session:\n\n"
                     f"@{home / 'AGENTS.md'}")
        else:
            path = Path(RULE_TARGETS.get(target, target)).expanduser()
            block = template_text("AGENTS.md")
        results[str(path)] = "would " + ("write" if not path.exists() else "update") if args.dry_run \
            else _upsert_block(path, block)
    _out(results, True)


def cmd_doctor(args) -> None:
    home = _home(args)
    if args.restore_drill:
        from .recovery import run_drill
        result = run_drill(home, Path(args.restore_drill))
        _out(result, True)
        if not result.get("ok"):
            sys.exit(1)
        return

    from .health import health_lines, health_report
    report = health_report(home)
    index = report["index"]
    sync = index["sync"]
    healthy = (report["config"]["status"] == "ok" and index["status"] == "ok" and index["integrity"]["status"] == "ok"
               and sync["index_pending"] is False and sync["error_count"] in (0, None)
               and sync.get("evidence") != "invalid"
               and index["fallback"] != "unavailable")
    if args.json:
        _out(report, True)
        if not healthy:
            sys.exit(1)
        return
    for line in health_lines(report):
        print(line)

    checks: list[tuple[str, bool, str]] = []

    def check(name, fn):
        try:
            ok, detail = fn()
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"{type(e).__name__}: check unavailable"
        checks.append((name, ok, detail))

    def py():
        return sys.version_info >= (3, 11), platform.python_version()

    def mcp_ver():
        from importlib.metadata import version
        return True, version("mcp")

    def fts5():
        db = sqlite3.connect(":memory:")
        db.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        return True, sqlite3.sqlite_version

    home = _home(args)

    def home_ok():
        p = home / "hivemind.toml"
        mode = oct(home.stat().st_mode & 0o777) if home.exists() else "missing"
        return p.exists(), f"{home} (mode {mode})" + ("" if p.exists() else " — run `hivemind init`")

    hm_box = {}

    def engine():
        from types import SimpleNamespace
        from .config import load_config
        cfg = load_config(home)
        hm_box["hm"] = SimpleNamespace(cfg=cfg)
        return index["fallback"] != "unavailable", "configuration loaded (read-only)"

    def index_ok():
        v = index["integrity"]
        return healthy, f"integrity={v['status']}; latest sync errors={sync['error_count']}"

    def llm_key():
        hm = hm_box["hm"]
        if not hm.cfg.llm_enabled:
            return True, "LLM features off (offline mode)"
        return bool(os.environ.get("ANTHROPIC_API_KEY")), "ANTHROPIC_API_KEY " + (
            "set" if os.environ.get("ANTHROPIC_API_KEY") else "missing")

    def maintainers():
        hm = hm_box["hm"]
        missing = [p for p, pc in hm.cfg.projects.items() if not pc.get("maintainer")]
        return not missing, "all projects have a summary maintainer" if not missing else \
            f"no maintainer yet: {', '.join(missing)} (the operator decides)"

    def notion_token():
        from .secrets import where
        w = where("notion-token", home)
        return w != "missing", (f"Notion token in {w}" if w != "missing"
                                else "missing: `hivemind secrets set notion-token` (nightly export is skipped)")

    def backups():
        from .backup import host_name, resolve_targets
        cfg = hm_box["hm"].cfg
        if not cfg.backup.get("enabled"):
            return True, "automatic backups off ([backup] enabled = false)"
        statuses = []
        all_present = True
        for target in resolve_targets(cfg):
            base = target["root"] / cfg.backup["folder_name"] / host_name()
            marker = base / "LAST_BACKUP.json"
            info = json.loads(marker.read_text(encoding="utf-8")) if marker.exists() else {}
            path = base / "snapshots" / "daily" / info.get("snapshot", "")
            present = path.is_file()
            all_present &= present
            status = f"last snapshot {info.get('date')}" if present else "no recorded daily snapshot found"
            statuses.append(f"{target['kind']} {base} ({status})")
        return bool(statuses) and all_present, ", ".join(statuses) or "no backup targets configured"

    def email():
        from .config import load_config
        from .secrets import where
        em = load_config(home).email
        if not em.get("enabled", True):
            return True, "recap email off ([email] enabled = false)"
        w = where("gmail-app-password", home)
        if not em.get("from"):
            return False, "set [email] from = \"you@gmail.com\" in hivemind.toml"
        if w == "missing":
            return False, "missing: `hivemind secrets set gmail-app-password` (no recap email until then)"
        return True, f"{em['from']} → {em.get('to') or em['from']} via {em.get('smtp_host')}; app password in {w}"

    def email_writer():
        from .config import load_config
        from .procs import which
        from .recap import WRITERS
        em = load_config(home).email
        if not em.get("enabled"):
            return True, "recap email off"
        name = (em.get("writer") or "none").lower()
        if name in ("none", "off", "template", ""):
            return True, "short version off (code-built email only, zero tokens)"
        argv = {**WRITERS, **em.get("writer_commands", {})}.get(name)
        exe = which(argv[0]) if argv else None
        return bool(exe), (f"{name} → {exe}" if exe else
                           f"{name} not found: emails still go out, without the short version")

    def last_nightly():
        st = home / "log" / "nightly-state.json"
        if not st.exists():
            return False, "never ran: `hivemind nightly --dry-run`, then `hivemind schedule install`"
        d = json.loads(st.read_text(encoding="utf-8"))
        return bool(d.get("last_ok")), (f"last run {d.get('last_run')} ok={d.get('last_ok')} "
                                        f"report={d.get('last_report_date')} email={d.get('last_email_date')}")

    for name, fn in (("python", py), ("mcp sdk", mcp_ver), ("sqlite fts5", fts5), ("home", home_ok),
                     ("engine", engine), ("index matches files", index_ok), ("llm", llm_key),
                     ("maintainers", maintainers), ("nightly: notion token", notion_token),
                     ("nightly: backups", backups), ("nightly: email", email), ("nightly: email writer", email_writer),
                     ("nightly: last run", last_nightly)):
        if name in ("index matches files", "llm", "maintainers", "nightly: backups") and "hm" not in hm_box:
            continue
        check(name, fn)

    for client, path in (("claude (primary)", "~/.claude.json"), ("claude desktop (mac)",
                         "~/Library/Application Support/Claude/claude_desktop_config.json"),
                         ("codex / chatgpt desktop", "~/.codex/config.toml"),
                         ("opencode", "~/.config/opencode/opencode.jsonc"),
                         ("antigravity", "~/.gemini/config/mcp_config.json")):
        p = Path(path).expanduser()
        if p.exists():
            has = "hivemind" in p.read_text(encoding="utf-8", errors="ignore")
            checks.append((f"client: {client}", has, f"{p} {'has' if has else 'lacks'} a hivemind server"))
    for target, path in RULE_TARGETS.items():
        p = Path(path).expanduser()
        if p.exists():
            has = START in p.read_text(encoding="utf-8", errors="ignore")
            checks.append((f"rules: {target}", has, str(p)))

    width = max(len(c[0]) for c in checks)
    for name, ok, detail in checks:
        print(f"{'✓' if ok else '✗'} {name.ljust(width)}  {detail}")
    sys.exit(0 if all(ok for name, ok, _ in checks
                      if not name.startswith(("client:", "rules:", "maintainers", "nightly:"))) else 1)


def cmd_secrets(args) -> None:
    import getpass

    from .secrets import KNOWN, delete_secret, generate_token, set_secret, where

    home = _home(args)
    if args.scmd == "status":
        _out({n: where(n, home) for n in KNOWN}, True)
    elif args.scmd == "delete":
        _out({"removed": delete_secret(args.name, home)}, True)
    else:
        if args.name in {'remote-token', 'http-token'} and os.environ.get(KNOWN[args.name]):
            raise SystemExit(f"{KNOWN[args.name]} overrides the stored token; update the environment instead.")
        if args.generate:
            value = generate_token()
        elif not sys.stdin.isatty():
            value = sys.stdin.read()
        else:
            value = getpass.getpass(f"Paste {args.name} (input hidden): ")
        backend = set_secret(args.name, value, home, args.backend, check=not args.no_check)
        _out({"stored": args.name, "backend": backend}, True)


def cmd_models(args) -> None:
    from .config import load_config
    from .embed import FastEmbedEmbedder

    cfg = load_config(_home(args))
    e = FastEmbedEmbedder(cfg.embed_model)
    e.embed(["warm-up"], kind="document")
    _out({"model": e.name, "ok": True}, True)


def cmd_backup(args) -> None:
    from .backup import detect_cloud_roots, resolve_targets, run_backup
    from .config import load_config

    cfg = load_config(_home(args))
    if args.to:
        cfg.backup["targets"] = list(args.to)
    if args.list:
        _out({"detected": {k: [str(p) for p in v] for k, v in detect_cloud_roots().items()},
              "targets": [{**t, "root": str(t["root"])} for t in resolve_targets(cfg)]}, True)
        return
    res = run_backup(cfg)
    _out(res, True)
    sys.exit(0 if res["ok"] else 1)


def cmd_restore(args) -> None:
    from .backup import restore
    from .config import load_config

    res = restore(load_config(_home(args)), Path(args.source), force=args.force)
    _out(res, True)


def cmd_nightly(args) -> None:
    from datetime import date

    from .config import load_config
    from .nightly import preview_nightly, run_nightly

    day = date.fromisoformat(args.date) if args.date else None
    skip = set(args.skip or ())
    if args.dry_run:
        cfg = load_config(_home(args))
        res = preview_nightly(cfg, day=day, skip=skip)
    else:
        hm = _hm(args, auto_sync=False)
        cfg = hm.cfg
        res = run_nightly(hm, day=day, skip=skip)
    if not args.date:
        print(f"hivemind: report date {res['date']} (runs before {cfg.nightly.get('report_after_hour', 20)}:00 "
              "report yesterday; use --date YYYY-MM-DD for another day)", file=sys.stderr)
    if args.json:
        _out(res, True)
    else:
        print(res["report_markdown"])
        print("\nDestinations: " + json.dumps(res.get("destinations", {}), default=str), file=sys.stderr)
        print("\n" + ("OK" if res["ok"] else "Some steps failed (see above)"), file=sys.stderr)
    sys.exit(0 if res["ok"] else 1)


def cmd_recap(args) -> None:
    from datetime import date, datetime
    from . import changes as ch
    from . import recap
    from .util import zone
    from .nightly import _Lock, _report, report_date
    from .notion_push import Exporter, NotionClient, _is_ours
    from .secrets import get_secret
    from .store import atomic_write

    hm = _hm(args)
    cfg = hm.cfg
    if args.check:
        lines = recap.check(cfg, get_secret("gmail-app-password", cfg.home))
        for ok, text in lines:
            print(f"{'✓' if ok else '✗' if ok is False else '–'} {text}")
        sys.exit(0 if lines and lines[-1][0] else 1)
    now = datetime.now(zone(cfg.timezone))
    d = date.fromisoformat(args.date) if args.date else report_date(cfg, now)
    ds = d.isoformat()
    changes, digests = {ds: ch.day_changes(hm, d)}, {ds: hm.digest(day=ds)}
    log = cfg.home / "log" / "nightly" / f"{ds}.json"
    steps = [s for s in json.loads(log.read_text(encoding="utf-8")).get("steps", []) if s.get("name") != "Email recap"] \
        if log.exists() else []
    report = _report(cfg, d, [d], steps, changes, digests, now)
    notion_rows, report_url = None, None
    token = None if args.no_notion else get_secret("notion-token", cfg.home)
    if token:
        try:
            ex = Exporter(cfg, NotionClient(token))
            pages = ex.rows_on(ds)
            notion_rows = {ds: [p for p in pages if not _is_ours(p)]}
            entry = ex.state.get("deliveries", {}).get(ex.delivery_key(f"{ds}|report"), {})
            pid = entry.get("page_id") if entry.get("completed_digest") and not entry.get("pending") else None
            if not any(p.get("id") == pid and _is_ours(p) and not p.get("archived") and not p.get("in_trash") for p in pages):
                pid = None
            report_url = "https://www.notion.so/" + pid.replace("-", "") if pid else None
        except Exception as e:  # noqa: BLE001 - the recap still works from shared memory alone
            print(f"hivemind: Notion rows skipped ({e})", file=sys.stderr)
    state_path = cfg.home / "log" / "nightly-state.json"

    def go(state):
        return recap.run(hm, days=[d], steps=steps, changes=changes, digests=digests, attention=report["attention"],
                         notion_rows=notion_rows, state=state, now=now, report_url=report_url,
                         send_mail=args.send, force=args.force, writer=args.writer)

    if args.send:
        with _Lock(cfg.home / "log" / "nightly.lock"):
            state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
            res = go(state)
            if res.get("message_id"):
                atomic_write(state_path, json.dumps(state, indent=2))
    else:
        res = go({})
    if args.json:
        _out(res, True)
    else:
        if res.get("subject"):
            print(f"Subject: {res['subject']}\n\n{res['text']}")
        print(f"\nhivemind: {res['summary']}", file=sys.stderr)
    sys.exit(1 if res.get("ok") is False or (args.send and not res.get("message_id") and not res.get("skipped"))
             else 0)


def cmd_delivery(args) -> None:
    from datetime import date
    from .delivery import Ledger
    from .nightly import _Lock
    home = _home(args)
    date.fromisoformat(args.date)
    with _Lock(home / 'log' / 'nightly.lock'):
        ledger = Ledger(home)
        ledger.resolve(args.date, args.recipient.strip().lower(), args.outcome)
    print('Delivery record reconciled')


def cmd_schedule(args) -> None:
    from .config import load_config
    from .schedule import install, remove, render

    home = _home(args)
    cfg = load_config(home)
    if args.action == "remove":
        _out(remove(home, platform=args.platform), True)
        return
    plan = render(home, time=args.time or cfg.nightly.get("time", "03:30"), platform=args.platform,
                  remote=args.remote, remote_read_only=bool(cfg.remote.get("read_only", True)))
    if args.action == "show":
        for path, text in plan["files"]:
            print(f"# ---- {path}\n{text}")
        for c in plan["commands"]:
            print("$ " + " ".join(c))
        for n in plan["notes"]:
            print(f"# {n}")
        return
    res = install(plan)
    _out(res, True)
    sys.exit(0 if res["ok"] else 1)


def _tailscale() -> tuple[str | None, str | None]:
    """(tailscale binary, this machine's tailnet DNS name). Either is None when Tailscale is not usable."""
    import shutil
    import subprocess

    ts = shutil.which("tailscale") or next((p for p in ("/Applications/Tailscale.app/Contents/MacOS/Tailscale",
                                                         r"C:\Program Files\Tailscale\tailscale.exe")
                                            if Path(p).exists()), None)
    host = None
    if ts:
        try:
            st = json.loads(subprocess.run([ts, "status", "--json"], capture_output=True, text=True,
                                           timeout=10).stdout or "{}")
            host = (st.get("Self", {}).get("DNSName") or "").rstrip(".") or None
        except Exception:  # noqa: BLE001
            host = None
    return ts, host


def _connector_url(host: str | None, token: str) -> str:
    return f"https://{host or '<your-tunnel-host>'}/mcp/{token}"


def cmd_remote(args) -> None:
    from .secrets import generate_token, get_remote_token, set_secret

    home = _home(args)
    if args.rcmd == 'setup' and args.rotate and os.environ.get('HIVEMIND_REMOTE_TOKEN'):
        raise SystemExit('Cannot rotate while HIVEMIND_REMOTE_TOKEN overrides the stored token; update the environment instead.')
    token, source = get_remote_token(home)
    if args.rcmd == "setup" and (not token or args.rotate):
        # Only remote-token is written. http-token (main client’s main-server token) is never touched here.
        set_secret("remote-token", generate_token(), home)
        token, source = get_remote_token(home)
    if not token:
        raise SystemExit("No remote token yet: run `hivemind remote setup`.")
    ts, host = _tailscale()
    url = _connector_url(host, token)
    out = {"chatgpt_connector_url": url, "token_source": source,
           "auth": "none (the token is in the URL; treat the URL as a password)"}
    if source.startswith("fallback:"):
        out["note"] = ("The connector still shares the main server's http-token (main client’s token). "
                       "`hivemind remote setup --rotate` gives the connector its own token and leaves main client alone.")
    out["steps"] = [
        "hivemind schedule install --remote   # keeps the read-only server running on 127.0.0.1:8765",
        (f"{ts or 'tailscale'} funnel --bg 8765   # publishes it at https://{host or '<machine>.<tailnet>.ts.net'}"),
        "ChatGPT → Settings → Apps & Connectors → Developer mode → add server: paste the URL, auth none",
        "Rotate the connector token any time: hivemind remote setup --rotate (main client keeps working; paste the new "
        "URL into ChatGPT; the running server picks up the new token within about 5 seconds, no restart)",
        "Check which token each server accepts: hivemind token check   |   copy: hivemind token copy connector",
    ]
    _out(out, True)


def _clipboard_command() -> list[str] | None:
    import shutil

    if sys.platform == "win32":
        return ["clip"] if shutil.which("clip") else None
    if sys.platform == "darwin":
        return ["pbcopy"] if shutil.which("pbcopy") else None
    for argv in (["wl-copy"], ["xclip", "-selection", "clipboard"]):
        if shutil.which(argv[0]):
            return argv
    return None


def _copy_to_clipboard(text: str) -> None:
    """Put `text` on the OS clipboard. Output is discarded so nothing is echoed to the terminal."""
    import subprocess

    argv = _clipboard_command()
    if argv is None:
        raise HivemindError("No clipboard tool found (Windows: clip; macOS: pbcopy; Linux: wl-copy or xclip). "
                            "Nothing copied.")
    try:
        subprocess.run(argv, input=text.encode("utf-8"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=10, check=True)
    except (OSError, subprocess.SubprocessError):
        raise HivemindError(f"{argv[0]} failed; nothing copied.") from None


def _probe(url: str, headers: dict) -> int | None:
    """HTTP status a server answers with, or None if nothing answers. Ignores proxies: tokens stay local."""
    import http.client
    import urllib.error
    import urllib.request

    req = urllib.request.Request(url, data=b"{}", method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream", **headers})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as e:  # a status is still an answer
        return e.code
    except (urllib.error.URLError, OSError, http.client.HTTPException):  # refused, timed out, reset, garbled
        return None


def _verdict(has_token: bool, code: int | None) -> str:
    if not has_token:
        return "NO TOKEN"
    if code is None:
        return "NOT RUNNING"
    if code == 401:
        return "WRONG TOKEN"
    return "OK"


def cmd_token(args) -> None:
    from .secrets import get_remote_token, get_secret, where

    home = _home(args)
    if args.tcmd == "copy":
        if args.which == "main":
            value, source = get_secret("http-token", home), where("http-token", home)
            if not value:
                raise HivemindError("No http-token yet: run `hivemind secrets set http-token --generate`.")
        else:
            value, source = get_remote_token(home)
            if not value:
                raise HivemindError("No remote token yet: run `hivemind remote setup`.")
            _, host = _tailscale()
            if not host:
                raise HivemindError("No Tailscale host found, so the connector URL can't be built. "
                                    "Start Tailscale and try again. Nothing copied.")
            value = _connector_url(host, value)
        _copy_to_clipboard(value)
        _out({"copied": args.which, "source": source}, True)
        return

    # check: ask each running server whether it accepts the token saved for it. Tokens are never printed.
    main_token = get_secret("http-token", home)
    remote_token, remote_source = get_remote_token(home)
    main_code = _probe(f"http://{args.host}:{args.main_port}/mcp",
                       {"Authorization": f"Bearer {main_token}"}) if main_token else None
    remote_code = _probe(f"http://{args.host}:{args.remote_port}/mcp/{remote_token}",
                         {}) if remote_token else None
    main_status = _verdict(bool(main_token), main_code)
    remote_status = _verdict(bool(remote_token), remote_code)
    shared = remote_source.startswith("fallback:")

    hints = []
    if main_status == "WRONG TOKEN" or remote_status == "WRONG TOKEN":
        hints.append("WRONG TOKEN: the server expects a different one. It picks up the saved token within a few "
                     "seconds, so run check again; if it still fails, the server is an old version: restart it.")
    if main_status == "NOT RUNNING":
        hints.append("Main server not running: start it with `hivemind serve --http`.")
    if remote_status == "NOT RUNNING":
        hints.append("Connector server not running: `hivemind schedule install --remote` (or restart it).")
    if shared:
        hints.append("The connector still shares the main token. `hivemind remote setup --rotate` separates them; "
                     "then paste `hivemind token copy connector` into ChatGPT.")
    if not hints:
        hints.append("Both servers accept their saved token.")
    statuses = (main_status, remote_status)
    _out({"main": {"status": main_status, "http_code": main_code, "token_source": where("http-token", home)},
          "connector": {"status": remote_status, "http_code": remote_code, "token_source": remote_source},
          "shared_token": shared, "next_step": " ".join(hints)}, True)
    sys.exit(0 if all(s == "OK" for s in statuses) and not shared else 1)


# ---------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    from .config import MEMORY_TYPES
    from .secrets import KNOWN as KNOWN_SECRETS

    p = argparse.ArgumentParser(prog="hivemind", description="Shared memory + handoffs for all of the operator's agents.")
    p.add_argument("--home", help="data dir (default $HIVEMIND_HOME or ~/.hivemind)")
    p.add_argument("--agent", help="who is acting (default $HIVEMIND_AGENT, or owner at a terminal)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("key-audit", help="audit legacy keys without changing the store")
    s.add_argument("--enable-constraint", action="store_true", help="enable scoped uniqueness after a clean audit and index check")
    s.set_defaults(fn=cmd_key_audit)

    s = sub.add_parser("init", help="create ~/.hivemind, config and protocol")
    s.add_argument("--force", action="store_true", help="overwrite hivemind.toml from the template")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("serve", help="run the MCP server (stdio by default)")
    s.add_argument("--http", action="store_true", help="Streamable HTTP instead of stdio")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--path-token", action="store_true", help="put HIVEMIND_TOKEN in the URL path (ChatGPT web)")
    s.add_argument("--read-only", action="store_true")
    s.add_argument("--include-local-paths", action="store_true", help="include paths for trusted local clients only")
    s.add_argument("--insecure-localhost", action="store_true", help="no token; localhost only; testing")
    s.set_defaults(fn=cmd_serve)

    sub.add_parser("sync", help="ingest inbox + re-scan files").set_defaults(fn=cmd_sync)
    s = sub.add_parser("reindex", help="rebuild the index from Markdown")
    s.add_argument("--full", action="store_true", help="re-embed everything")
    s.add_argument("--verify", action="store_true", help="check files, metadata, chunks, keyword index and vector sizes")
    s.add_argument("--verify-clean", action="store_true", help="compare a temporary rebuilt index without changing the store")
    s.set_defaults(fn=cmd_reindex)

    s = sub.add_parser("revision", help="open an exact search result revision")
    s.add_argument("id")
    s.add_argument("--version", required=True, type=int)
    s.add_argument("--content-hash", required=True)
    s.set_defaults(fn=cmd_revision)
    s = sub.add_parser("feedback", help="record or list local search feedback")
    s.add_argument("--list", action="store_true")
    s.add_argument("--query")
    s.add_argument("--project")
    s.add_argument("--id")
    s.add_argument("--version", type=int)
    s.add_argument("--content-hash")
    s.add_argument("--label", choices=("outdated", "wrong-project", "useful"))
    s.add_argument("--source-key")
    s.set_defaults(fn=cmd_feedback)

    s = sub.add_parser("search")
    s.add_argument("query")
    s.add_argument("--project")
    s.add_argument("--type", action="append", choices=MEMORY_TYPES + ("handoff",))
    s.add_argument("-k", type=int, default=8)
    s.add_argument("--all", action="store_true", help="include superseded/archived")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_search)

    s = sub.add_parser("context", help="session-start pack (use --hook from Claude Code SessionStart)")
    s.add_argument("task", nargs="?")
    s.add_argument("--project")
    s.add_argument("--budget", type=int)
    s.add_argument("--hook", action="store_true")
    s.set_defaults(fn=cmd_context)

    s = sub.add_parser("add", help="write a memory")
    s.add_argument("type", choices=MEMORY_TYPES)
    s.add_argument("title")
    s.add_argument("--body")
    s.add_argument("--body-file")
    s.add_argument("--project")
    s.add_argument("--tag", action="append")
    s.add_argument("--evidence", action="append")
    s.add_argument("--supersedes", action="append")
    s.add_argument("--importance", type=int, default=3)
    s.add_argument("--source-key")
    s.set_defaults(fn=cmd_add)

    s = sub.add_parser("handoff", help="create / list / claim / update handoffs")
    hs = s.add_subparsers(dest="hcmd", required=True)
    n = hs.add_parser("new")
    n.add_argument("title")
    n.add_argument("--next-step", required=True)
    n.add_argument("--to", default="any")
    n.add_argument("--project")
    for f in ("goal", "context", "done", "stopped-at", "acceptance", "idempotency-key"):
        n.add_argument(f"--{f}")
    n.add_argument("--evidence", action="append")
    n.add_argument("--git", help="JSON structured Git handoff metadata")
    n.add_argument("--deadline", help="ISO timestamp including a timezone")
    n.add_argument("--priority", default="P3", choices=("P1", "P2", "P3", "P4"))
    lst = hs.add_parser("list")
    lst.add_argument("--project")
    lst.add_argument("--to")
    lst.add_argument("--status", default="open")
    lst.add_argument("--limit", type=int, default=30)
    lst.add_argument("--json", action="store_true")
    renew = hs.add_parser("renew")
    renew.add_argument("id")
    renew.add_argument("--deadline", required=True)
    renew.add_argument("--expected-version", required=True, type=int)
    renew.add_argument("--reason")
    recover = hs.add_parser("recover")
    recover.add_argument("id")
    recover.add_argument("--expected-version", required=True, type=int)
    recover.add_argument("--reason", required=True)
    recover.add_argument("--to")
    check = hs.add_parser("check")
    check.add_argument("id")
    check.add_argument("--checkout")
    c = hs.add_parser("claim")
    c.add_argument("id")
    c.add_argument("--expected-version", type=int)
    c.add_argument("--checkout")
    c.add_argument("--override-git", action="store_true")
    c.add_argument("--preview-token")
    u = hs.add_parser("update")
    u.add_argument("id")
    u.add_argument("status", choices=("working", "input-required", "completed", "canceled", "rejected", "submitted"))
    u.add_argument("--note")
    u.add_argument("--expected-version", type=int)
    u.add_argument("--checkout")
    u.add_argument("--override-git", action="store_true")
    u.add_argument("--preview-token")
    s.set_defaults(fn=cmd_handoff)

    s = sub.add_parser("digest", help="rows for the Notion Nightly Handoff Log")
    s.add_argument("--date")
    s.add_argument("--project")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_digest)

    s = sub.add_parser("review", help="review linked active memories locally")
    reviews = s.add_subparsers(dest="rcmd", required=True)
    listing = reviews.add_parser("list")
    listing.add_argument("project")
    show = reviews.add_parser("show")
    show.add_argument("project")
    show.add_argument("left")
    show.add_argument("right")
    resolve = reviews.add_parser("resolve")
    resolve.add_argument("project")
    resolve.add_argument("left")
    resolve.add_argument("right")
    resolve.add_argument("--token", required=True)
    resolve.add_argument("--action", required=True, choices=("keep-both", "replace", "request-evidence"))
    resolve.add_argument("--reason", required=True)
    resolve.add_argument("--winner")
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser("consolidate", help="Haiku→Opus→Sonnet summary proposal (needs [llm])")
    s.add_argument("project")
    s.set_defaults(fn=cmd_consolidate)
    s = sub.add_parser("apply", help="apply an approved consolidation proposal (the operator/maintainer)")
    s.add_argument("proposal_id")
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_apply)

    s = sub.add_parser("forget", help="hard-delete a memory/handoff (the operator or author; tombstone logged)")
    s.add_argument("id")
    s.add_argument("--reason")
    s.set_defaults(fn=cmd_forget)

    sub.add_parser("stats").set_defaults(fn=cmd_stats)
    s = sub.add_parser("clients", help="list or render per-client config templates")
    s.add_argument("--write", metavar="DIR")
    s.set_defaults(fn=cmd_clients)
    s = sub.add_parser("install-rules", help="add the protocol to each agent's global rules file (idempotent)")
    s.add_argument("--target", action="append", required=True,
                   help="claude | codex | opencode | antigravity | /path/to/AGENTS.md (repeatable)")
    s.add_argument("--claude-dir", help="Claude config dir (secondary account: its CLAUDE_CONFIG_DIR)")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_install_rules)
    s = sub.add_parser("doctor", help="check install, index integrity and client wiring")
    s.add_argument("--restore-drill", metavar="SOURCE", help="verify an isolated restore from a snapshot")
    s.add_argument("--json", action="store_true", help="emit structured health or drill results")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("secrets", help="store tokens in the OS keychain (never in hivemind.toml)")
    ss = s.add_subparsers(dest="scmd", required=True)
    st = ss.add_parser("set")
    st.add_argument("name", choices=tuple(KNOWN_SECRETS))
    st.add_argument("--backend", default="auto", choices=("auto", "keychain", "file"))
    st.add_argument("--no-check", action="store_true", help="skip the format check (gmail-app-password)")
    st.add_argument("--generate", action="store_true", help="generate a random value (http-token)")
    ss.add_parser("status")
    sd = ss.add_parser("delete")
    sd.add_argument("name", choices=tuple(KNOWN_SECRETS))
    s.set_defaults(fn=cmd_secrets)

    s = sub.add_parser("models", help="download/warm the local fastembed model (works offline afterwards)")
    s.add_argument("action", nargs="?", default="pull", choices=("pull",))
    s.set_defaults(fn=cmd_models)

    s = sub.add_parser("backup", help="mirror + snapshot to OneDrive / Google Drive / this laptop")
    s.add_argument("--to", action="append", help="explicit target folder (repeatable); default from [backup]")
    s.add_argument("--list", action="store_true", help="show detected cloud folders and targets")
    s.set_defaults(fn=cmd_backup)
    s = sub.add_parser("restore", help="restore from a snapshot .zip or a mirror folder")
    s.add_argument("source")
    s.add_argument("--force", action="store_true", help="current data is moved aside (never deleted)")
    s.set_defaults(fn=cmd_restore)

    s = sub.add_parser("nightly", help="sync → summary maintainer → backup → Notion report → recap email (scheduled)")
    s.add_argument("--date", help="report date YYYY-MM-DD (default: yesterday before 8 PM, else today)")
    s.add_argument("--skip", action="append", choices=("maintainer", "backup", "notion", "email"))
    s.add_argument("--dry-run", action="store_true",
                   help="preview local memory and inbox in a temporary store without changing live data or contacting services")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_nightly)

    s = sub.add_parser("recap", help="preview (default) or send the nightly recap email for one date")
    s.add_argument("--date", help="YYYY-MM-DD (default: same rule as nightly)")
    s.add_argument("--send", action="store_true", help="send once per date and recipient")
    s.add_argument("--force", action="store_true", help="include quiet days; does not bypass delivery safeguards")
    s.add_argument("--writer", choices=("claude", "codex", "opencode", "none"),
                   help="who writes the short version (default: [email] writer)")
    s.add_argument("--no-notion", action="store_true", help="don't read agent-written rows from Notion")
    s.add_argument("--check", action="store_true", help="test the Gmail connection and password (sends nothing)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_recap)

    s = sub.add_parser("delivery", help="reconcile an email after checking the destination")
    s.add_argument("--date", required=True, help="report date YYYY-MM-DD")
    s.add_argument("--recipient", required=True, help="exact recipient email address")
    s.add_argument("--outcome", choices=("sent", "retry"), required=True,
                   help="confirmed sent, or confirmed not sent and safe to retry")
    s.set_defaults(fn=cmd_delivery)

    s = sub.add_parser("schedule", help="install/remove the nightly job (launchd / Task Scheduler / systemd)")
    s.add_argument("action", choices=("show", "install", "remove"))
    s.add_argument("--time", help="HH:MM local (default [nightly] time = 03:30)")
    s.add_argument("--remote", action="store_true", help="also keep the read-only ChatGPT-web server running")
    s.add_argument("--platform", choices=("macos", "windows", "linux"))
    s.set_defaults(fn=cmd_schedule)

    s = sub.add_parser("remote", help="ChatGPT web access: token + public URL (Tailscale Funnel)")
    rs = s.add_subparsers(dest="rcmd", required=True)
    r1 = rs.add_parser("setup")
    r1.add_argument("--rotate", action="store_true", help="new remote-token (main token untouched)")
    rs.add_parser("url")
    s.set_defaults(fn=cmd_remote)

    s = sub.add_parser("token", help="check the tokens the running servers accept; copy one to the clipboard")
    ts_ = s.add_subparsers(dest="tcmd", required=True)
    c = ts_.add_parser("check", help="ask each server whether its token is accepted (never prints tokens)")
    c.add_argument("--main-port", type=int, default=8766)
    c.add_argument("--remote-port", type=int, default=8765)
    c.add_argument("--host", default="127.0.0.1")
    cp = ts_.add_parser("copy", help="copy to the clipboard without printing it")
    cp.add_argument("which", choices=("main", "connector"),
                    help="main: main client’s bearer token; connector: the full ChatGPT/Claude connector URL")
    s.set_defaults(fn=cmd_token)
    return p


def main(argv: list[str] | None = None) -> None:
    from .errors import HivemindError

    for stream in (sys.stdout, sys.stderr):  # Windows pipes default to cp1252: never crash printing ✓ / emoji
        enc = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if stream is not None and enc != "utf8" and hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = build_parser().parse_args(argv)
    try:
        args.fn(args)
    except HivemindError as e:
        print(f"hivemind: {e}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
