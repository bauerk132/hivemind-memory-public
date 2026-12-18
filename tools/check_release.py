#!/usr/bin/env python3
"""Check an exact release wheel against tests from its recorded Git commit."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import venv
import zipfile
from email.parser import BytesParser

ROOT = Path(__file__).resolve().parents[1]
CRITICAL = ("test_reliability.py", "test_journal_cleanup.py", "test_transaction_recovery.py", "test_restore_safety.py", "test_write_boundaries.py", "test_concurrency.py", "test_mcp.py", "test_backup_long_paths.py", "test_m2_crash.py", "test_key_audit.py", "test_index_confidence.py", "test_delivery.py", "test_notion_delivery.py", "test_outbound_safety.py", "test_doctor_recovery.py", "test_health.py", "test_session.py", "test_session_restore.py", "test_mcp_session.py", "test_context_history_regressions.py", "test_config_defaults.py")


def run(args, *, cwd, env, capture=False):
    print("+", " ".join(map(str, args)), flush=True)
    return subprocess.run(list(map(str, args)), cwd=cwd, env=env, check=True, text=True,
                          capture_output=capture)


def validate(wheel, manifest_path, commit):
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("--commit must be a full lowercase Git SHA")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = manifest["wheel"]
    if manifest["commit"] != commit or entry["filename"] != wheel.name:
        raise ValueError("manifest commit or wheel filename does not match")
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    if not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]) or digest != entry["sha256"]:
        raise ValueError("wheel SHA-256 does not match manifest")
    return digest


def validate_payload(wheel, archive):
    """Compare every Python module with Git's committed bytes, including omissions."""
    with tarfile.open(fileobj=io.BytesIO(archive)) as tf:
        expected = {member.name.removeprefix("src/"): tf.extractfile(member).read()
                    for member in tf.getmembers() if member.isfile() and member.name.endswith(".py")}
    with zipfile.ZipFile(wheel) as zf:
        names = [name for name in zf.namelist() if name.startswith("hivemind/") and name.endswith(".py")]
        if len(names) != len(set(names)) or not expected or set(names) != set(expected):
            raise ValueError("wheel Python module set differs from commit")
        if any(zf.read(name) != contents for name, contents in expected.items()):
            raise ValueError("wheel Python module bytes differ from commit")


def extract_tests(archive, root):
    root = root.resolve(strict=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tf:
        for member in tf.getmembers():
            if not (member.isfile() or member.isdir()) or not (root / member.name).resolve().is_relative_to(root):
                raise ValueError("unsafe entry in test archive")
        tf.extractall(root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--wheelhouse", type=Path, help="offline dependency wheel directory")
    parser.add_argument("--mcp-version", help="pin MCP SDK version")
    parser.add_argument("--smoke-only", action="store_true")
    args = parser.parse_args()
    wheel = args.wheel.resolve(strict=True)
    digest = validate(wheel, args.manifest.resolve(strict=True), args.commit)
    actual = subprocess.check_output(["git", "rev-parse", args.commit + "^{commit}"], cwd=ROOT, text=True).strip()
    if actual != args.commit:
        raise ValueError("commit is not an exact commit object")
    project = tomllib.loads(subprocess.check_output(["git", "show", args.commit + ":pyproject.toml"], cwd=ROOT).decode("utf-8"))["project"]
    with zipfile.ZipFile(wheel) as zf:
        metadata_files = [n for n in zf.namelist() if n.endswith(".dist-info/METADATA") and n.count("/") == 1]
        if len(metadata_files) != 1:
            raise ValueError("wheel must contain exactly one distribution metadata file")
        metadata = BytesParser().parsebytes(zf.read(metadata_files[0]))
        if metadata["Name"] != project["name"] or metadata["Version"] != project["version"]:
            raise ValueError("wheel distribution name or version does not match commit")
    source_archive = subprocess.check_output(["git", "-c", "core.autocrlf=false", "archive", "--format=tar", args.commit, "src/hivemind"], cwd=ROOT)
    validate_payload(wheel, source_archive)
    archive = subprocess.check_output(["git", "-c", "core.autocrlf=false", "archive", "--format=tar", args.commit, "tests", "install.sh"], cwd=ROOT)
    with tempfile.TemporaryDirectory(prefix="hivemind-wheel-check-") as directory:
        temp = Path(directory).resolve(strict=True)
        # Only the two named Git paths are archived; reject links and traversal anyway.
        extract_tests(archive, temp)
        for name in CRITICAL:
            if not (temp / "tests" / name).is_file():
                raise ValueError(f"missing mandatory test file: {name}")
        env = dict(os.environ)
        for key in list(env):
            if key.startswith("HIVEMIND_") or key in ("PYTHONPATH", "PYTHONHOME", "PYTHONOPTIMIZE", "PYTEST_ADDOPTS", "PYTEST_PLUGINS") or key.upper().endswith(("_KEY", "_TOKEN", "_PASSWORD", "_SECRET")):
                env.pop(key, None)
        env.update(HIVEMIND_HOME=str(temp / "home"), HIVEMIND_NO_KEYCHAIN="1", HIVEMIND_EMBEDDER="hash",
                   PYTHONNOUSERSITE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
        venv.EnvBuilder(with_pip=True).create(temp / "venv")
        python = temp / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        pip = [python, "-m", "pip", "install"]
        if args.wheelhouse:
            pip += ["--no-index", "--find-links", args.wheelhouse.resolve(strict=True)]
        requirements = [wheel, "pytest>=8", "httpx>=0.27"]
        requirements.append("mcp==" + args.mcp_version if args.mcp_version else "mcp>=2,<3")
        run(pip + requirements, cwd=temp, env=env)
        # Avoid conftest's source-tree insertion; no src directory exists in this archive.
        run([python, "-c", "import pathlib,sys,hivemind; p=pathlib.Path(hivemind.__file__).resolve(); v=pathlib.Path(sys.prefix).resolve(); print('installed import:',p); assert p.is_relative_to(v), p"], cwd=temp, env=env)
        run([python, "-c", "import sys, hivemind; from importlib.metadata import version; assert hivemind.__version__ == version('hivemind-memory') == sys.argv[1]", project["version"]], cwd=temp, env=env)
        (temp / "test_release_smoke.py").write_text(SMOKE, encoding="utf-8")
        run([python, "-m", "pytest", "-q", "-ra", "test_release_smoke.py"], cwd=temp, env=env)
        if not args.smoke_only:
            (temp / "release_guard.py").write_text(GUARD, encoding="utf-8")
            run([python, "-m", "pytest", "-q", "-ra", "-p", "release_guard", "tests"], cwd=temp, env=env)
        print(f"PASS commit={args.commit} wheel={wheel.name} sha256={digest}", flush=True)


GUARD = r'''
from pathlib import Path
import os
import pytest
CRITICAL = __CRITICAL__
MCP = {"test_in_memory_tools_round_trip", "test_read_only_server_hides_write_tools", "test_stdio_two_agents_share_one_store"}
SYMLINK = {"test_restore_rejects_mirror_symlink", "test_restore_rejects_symlink_source", "test_backup_skips_symlinks"}
def pytest_collection_finish(session):
    counts = {name: 0 for name in CRITICAL}
    for item in session.items:
        name = Path(str(item.path)).name
        if name in counts: counts[name] += 1
    if counts["test_reliability.py"] < 18 or any(n == 0 for n in counts.values()):
        raise pytest.UsageError("mandatory release tests missing: " + repr(counts))
    found = {item.name for item in session.items if Path(str(item.path)).name == "test_mcp.py"}
    if not MCP <= found:
        raise pytest.UsageError("mandatory MCP tests missing: " + repr(MCP - found))
    print("mandatory collected:", counts)
def pytest_runtest_logreport(report):
    if report.skipped and any(name in report.nodeid for name in CRITICAL):
        allowed = os.name == "nt" and any("::" + name in report.nodeid for name in SYMLINK) and "symlinks unavailable" in str(report.longrepr)
        if not allowed: raise pytest.UsageError("mandatory release test skipped: " + report.nodeid)
'''
GUARD = GUARD.replace('__CRITICAL__', repr(set(CRITICAL)))


SMOKE = r'''
import os
import pytest
from hivemind.config import Config
from hivemind.core import Hivemind
from hivemind.backup import make_snapshot, restore
from hivemind import embed
from hivemind.errors import HivemindError

def test_lifecycle(tmp_path):
    cfg = Config(home=tmp_path / "source", default_agent="codex", embedder="hash")
    hm = Hivemind(cfg)
    record = hm.write_memory(type="fact", title="Orchid release regression", project="demo")
    assert hm.get(record["id"])
    archive = tmp_path / "snapshot.zip"
    make_snapshot(cfg, archive)
    restored = Config(home=tmp_path / "restored", default_agent="codex", embedder="hash")
    restore(restored, archive)
    other = Hivemind(restored, auto_sync=False)
    other.sync(force=True)
    assert other.verify_index()["ok"]
    assert other.get(record["id"])
    assert any(hit["id"] == record["id"] for hit in other.search("Orchid release regression"))

def test_distributed_defaults_are_opt_in():
    import importlib.resources, tomllib
    template = importlib.resources.files('hivemind').joinpath('templates/hivemind.toml').read_bytes()
    cfg = tomllib.loads(template.decode('utf-8'))
    assert not cfg['backup']['enabled'] and not cfg['email']['enabled']
    assert not cfg['email']['from'] and not cfg['email']['to']
    assert not cfg['notion']['handoff_log'] and not cfg.get('projects')
    assert not cfg['nightly']['maintainer_commands']
    assert cfg['email']['writer'] == 'none' and not cfg['email'].get('writer_env')

def test_embedder_fallback_and_strict(tmp_path, monkeypatch):
    def fail(*args, **kwargs): raise HivemindError("unavailable test backend")
    monkeypatch.setattr(embed.FastEmbedEmbedder, "__init__", fail)
    cfg = Config(home=tmp_path, embedder="fastembed")
    monkeypatch.delenv("HIVEMIND_STRICT_EMBEDDER", raising=False)
    assert embed.get_embedder(cfg).fallback_from == "fastembed"
    monkeypatch.setenv("HIVEMIND_STRICT_EMBEDDER", "1")
    with pytest.raises(HivemindError): embed.get_embedder(cfg)

def test_mcp_stdio(tmp_path, monkeypatch):
    import anyio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    import sys
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP") if key in os.environ}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), HIVEMIND_HOME=str(tmp_path / "mcp"), HIVEMIND_NO_KEYCHAIN="1", HIVEMIND_EMBEDDER="hash", HIVEMIND_AGENT="codex")
    async def go():
        async with stdio_client(StdioServerParameters(command=sys.executable, args=["-m", "hivemind", "serve"], env=env)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.list_tools()
                assert {"memory_write", "memory_get", "memory_search"} <= {tool.name for tool in result.tools}
                written = await session.call_tool("memory_write", {"type": "fact", "title": "MCP orchid release", "project": "demo"})
                assert not getattr(written, "is_error", getattr(written, "isError", False)), written
                import json
                payload = getattr(written, "structured_content", None) or getattr(written, "structuredContent", None) or json.loads(written.content[0].text)
                if set(payload) == {"result"}: payload = payload["result"]
                got = await session.call_tool("memory_get", {"id": payload["id"]})
                assert not getattr(got, "is_error", getattr(got, "isError", False)) and "MCP orchid release" in str(got)
    anyio.run(go)
'''


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        print(f"release check failed: {exc}", file=sys.stderr)
        sys.exit(1)
