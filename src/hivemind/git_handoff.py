"""Portable handoff metadata and bounded, offline checkout inspection."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import urlsplit

from .errors import HivemindError
from .redact import redact


def validate_git(value):
    if value is None:
        return None
    fields = {"repository", "branch", "commit", "changed_paths", "tests", "acceptance"}
    if not isinstance(value, dict) or set(value) - fields:
        raise HivemindError("Invalid structured Git handoff fields.")
    repo = value.get("repository")
    pattern = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
    if (not isinstance(repo, str) or not re.fullmatch(pattern, repo)
            or any(x in (".", "..") for x in repo.split("/"))):
        raise HivemindError("repository must be a portable host/owner/repository identifier.")
    if redact(repo)[1]:
        raise HivemindError("repository contains sensitive data.")
    result = {"repository": repo}
    branch, commit = value.get("branch"), value.get("commit")
    if branch is not None:
        if (not isinstance(branch, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,254}", branch)
                or ".." in branch or "//" in branch or branch.endswith(("/", ".", ".lock"))):
            raise HivemindError("Invalid branch.")
        if redact(branch)[1]:
            raise HivemindError("branch contains sensitive data.")
        result["branch"] = branch
    if commit is not None:
        if not isinstance(commit, str) or not re.fullmatch(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})", commit):
            raise HivemindError("commit must be a full Git object ID.")
        result["commit"] = commit.lower()
    paths = value.get("changed_paths", [])
    if not isinstance(paths, list) or len(paths) > 1000:
        raise HivemindError("changed_paths must be a bounded list of repository-relative paths.")
    for path in paths:
        if (not isinstance(path, str) or not path or "\\" in path or any(ord(c) < 32 for c in path)
                or PurePosixPath(path).is_absolute() or PureWindowsPath(path).drive
                or any(part in (".", "..", "") for part in path.split("/"))):
            raise HivemindError("changed_paths must be repository-relative paths.")
    if any(redact(path)[1] for path in paths):
        raise HivemindError("changed_paths contain sensitive data.")
    result["changed_paths"] = paths
    tests = value.get("tests", [])
    if (not isinstance(tests, list) or len(tests) > 100
            or any(not isinstance(t, dict) or set(t) != {"command", "result"}
                   or any(not isinstance(t[k], str) or len(t[k]) > 2000
                          for k in ("command", "result")) for t in tests)):
        raise HivemindError("tests must contain command/result string pairs.")
    acceptance = value.get("acceptance", [])
    if (not isinstance(acceptance, list) or len(acceptance) > 100
            or any(not isinstance(x, str) or len(x) > 2000 for x in acceptance)):
        raise HivemindError("acceptance must be a list of strings.")
    result["tests"] = [{k: redact(t[k])[0] for k in ("command", "result")} for t in tests]
    result["acceptance"] = [redact(x)[0] for x in acceptance]
    return result


def _identity(origin):
    # Never expose credentials, local origins, or origin text in the report.
    try:
        if origin.startswith(("https://", "http://", "ssh://")):
            url = urlsplit(origin)
            defaults = {"https": 443, "http": 80, "ssh": 22}
            if not url.hostname or (url.port and url.port != defaults[url.scheme]):
                return None
            host, path = url.hostname.lower(), url.path.lstrip("/")
        else:
            match = re.fullmatch(r"[^/@:]+@([^/:]+):(.+)", origin)
            if not match:
                return None
            host, path = match.group(1).lower(), match.group(2)
        path = path.rstrip("/")
        if path.endswith(".git"):
            path = path[:-4]
        value = f"{host}/{path}"
        return value if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value) else None
    except ValueError:
        return None


def inspect_checkout(git, checkout):
    try:
        git = validate_git(git)
        if git is None:
            raise HivemindError("Missing Git metadata.")
    except (HivemindError, TypeError, ValueError):
        return {"status": "inspection_failed"}
    report = {"status": "unavailable", "repository_match": None, "branch_match": None,
              "commit_match": None, "dirty": None, "expected_repository": git["repository"],
              "expected_branch": git.get("branch"), "expected_commit": git.get("commit")}
    if not checkout:
        report["status"] = "local_checkout_required"
        return report
    try:
        root = Path(checkout).resolve(strict=True)
        if not root.is_dir():
            report["status"] = "missing_repository"
            return report
    except (OSError, ValueError):
        report["status"] = "missing_repository"
        return report
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("GIT_"):
            env.pop(key)
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0",
               GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    executable = shutil.which("git")
    if not executable:
        report["status"] = "git_unavailable"
        return report
    executable = str(Path(executable).resolve())

    def run_bytes(*args):
        command = [executable, "--no-optional-locks", "-c", "core.fsmonitor=false",
                   "-c", "core.untrackedCache=false", *args]
        return subprocess.run(command, cwd=root, env=env, capture_output=True,
                              timeout=10, check=True).stdout

    def run(*args):
        return run_bytes(*args).decode("utf-8").strip()
    try:
        try:
            top = Path(run("rev-parse", "--show-toplevel")).resolve()
        except subprocess.CalledProcessError:
            report["status"] = "missing_repository"
            return report
        if top != root:
            report["status"] = "missing_repository"
            return report
        head = run("rev-parse", "--verify", "HEAD")
        try:
            ref = run("symbolic-ref", "--quiet", "HEAD")
            branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else None
        except subprocess.CalledProcessError:
            branch = None
        porcelain = run_bytes("status", "--porcelain=v1", "-z", "--untracked-files=all",
                              "--ignore-submodules=none")
        dirty = bool(porcelain)
        try:
            origin = run("config", "--get", "remote.origin.url")
        except subprocess.CalledProcessError:
            origin = ""
        actual_repository = _identity(origin)
        host, path = git["repository"].split("/", 1)
        expected_repository = f"{host.lower()}/{path}"
        report.update(status="checked", repository_match=actual_repository == expected_repository,
                      branch_match=(branch == git["branch"]) if git.get("branch") else None,
                      commit_match=(head.lower() == git["commit"]) if git.get("commit") else None, dirty=dirty,
                      actual_repository=actual_repository, actual_branch=redact(branch)[0] if branch else None,
                      actual_commit=head.lower(),
                      dirty_fingerprint=hashlib.sha256(porcelain).hexdigest())
        return report
    except FileNotFoundError:
        report["status"] = "git_unavailable"
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        report["status"] = "inspection_failed"
    return report


def clean_match(report):
    return (report["status"] == "checked" and report["repository_match"] is True
            and report["branch_match"] is not False and report["commit_match"] is not False
            and report["dirty"] is False)
