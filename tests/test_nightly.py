from conftest import NOTION_TEST_ID
"""Nightly pipeline: changes, backups, Notion export (fake API), maintainer pass, scheduling, secrets."""

import json
import os
import plistlib
import stat
import sys
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from hivemind import backup, changes, notion_push, schedule, secrets
from hivemind.config import load_config
from hivemind.core import Hivemind
from hivemind.nightly import report_date, run_nightly

ET = ZoneInfo("America/New_York")
P = "sample-project"
SRC = str(Path(__file__).resolve().parents[1] / "src")


def today():
    return datetime.now(ET).date()


# ---------------------------------------------------------------- fake Notion API
class FakeNotion:
    def __init__(self):
        self.pages, self.children, self.trashed, self.calls, self.fail_once = {}, {}, set(), [], set()
        self.n = 0

    def _id(self):
        self.n += 1
        return f"00000000-0000-0000-0000-{self.n:012d}"

    @staticmethod
    def _stored(props):
        return {k: {"type": next(iter(v)), **v} for k, v in props.items()}

    def seed(self, day, project, assistant, title="manual row"):
        pid = self._id()
        self.pages[pid] = {"id": pid, "parent": {"type": "data_source_id", "data_source_id": NOTION_TEST_ID}, "icon": None, "properties": self._stored({
            "Entry": {"title": [{"text": {"content": title}}]}, "Date": {"date": {"start": day}},
            "Project": {"select": {"name": project}}, "Assistant / Account": {"select": {"name": assistant}}})}
        self.children[pid] = []
        return pid

    def __call__(self, method, url, headers, body):
        path = url.replace(notion_push.API, "")
        self.calls.append((method, path))
        assert headers["Notion-Version"] == notion_push.NOTION_VERSION and headers["Authorization"] == "Bearer t"
        if (method, path.split("?")[0]) in self.fail_once:
            self.fail_once.discard((method, path.split("?")[0]))
            return 429, {"Retry-After": "0"}, b"{}"
        data = json.loads(body) if body else {}
        ok = lambda obj: (200, {}, json.dumps(obj).encode())  # noqa: E731
        if method == "GET" and path.startswith("/data_sources/"):
            return ok({"properties": {n: {"type": "select", "select": {"options": [{"name": o} for o in opts]}}
                                      for n, opts in notion_push.DEFAULT_OPTIONS.items()}})
        if method == "POST" and path.endswith("/query"):
            day = data["filter"]["date"]["equals"]
            res = [p for pid, p in self.pages.items() if pid not in self.trashed
                   and p["properties"].get("Date", {}).get("date", {}).get("start") == day]
            return ok({"results": res, "has_more": False})
        if method == "POST" and path == "/pages":
            assert data["parent"] == {"type": "data_source_id", "data_source_id": NOTION_TEST_ID}
            for v in data["properties"].values():
                for t in v.get("rich_text", []) + v.get("title", []):
                    assert len(t["text"]["content"]) <= 2000
            pid = self._id()
            self.pages[pid] = {"id": pid, "parent": data["parent"], "icon": data.get("icon"), "properties": self._stored(data["properties"])}
            self.children[pid] = [{"id": self._id(), **b} for b in data.get("children", [])]
            return ok(self.pages[pid])
        if method == "GET" and path.startswith("/pages/"):
            pid = path.split("/")[2]
            if pid in self.trashed or pid not in self.pages:
                return 404, {}, json.dumps({"message": "Could not find page"}).encode()
            return ok(self.pages[pid])
        if method == "PATCH" and path.startswith("/pages/"):
            pid = path.split("/")[2]
            if pid in self.trashed or pid not in self.pages:
                return 404, {}, json.dumps({"message": "Could not find page"}).encode()
            self.pages[pid]["properties"].update(self._stored(data["properties"]))
            return ok(self.pages[pid])
        if method == "GET" and "/children" in path:
            bid = path.split("/")[2]
            return ok({"results": self.children.get(bid, []), "has_more": False})
        if method == "DELETE" and path.startswith("/blocks/"):
            bid = path.split("/")[2]
            for kids in self.children.values():
                kids[:] = [k for k in kids if k["id"] != bid]
            return ok({})
        if method == "PATCH" and path.endswith("/children"):
            bid = path.split("/")[2]
            added = [{"id": self._id(), **b} for b in data["children"]]
            self.children.setdefault(bid, []).extend(added)
            return ok({"results": added, "has_more": False})
        if method == "PATCH" and path.startswith("/blocks/"):
            bid = path.split("/")[2]
            for kids in self.children.values():
                for block in kids:
                    if block["id"] == bid:
                        block[block["type"]].update(data[block["type"]])
                        return ok(block)
            return 404, {}, b'{}'
        raise AssertionError(f"unexpected {method} {path}")

    def ours(self):
        return {pid: p for pid, p in self.pages.items() if (p.get("icon") or {}).get("emoji") == "🐝"
                and pid not in self.trashed}


def client(fake):
    return notion_push.NotionClient("t", transport=fake, sleep=lambda s: None)


def title(p):
    return "".join(t["text"]["content"] for t in p["properties"]["Entry"]["title"])


# ---------------------------------------------------------------- changes
def test_day_changes_capture_decisions_supersedes_conflicts_and_summary_diff(hm):
    a = hm.write_memory(type="decision", title="Use SQLite for the index", project=P, agent="claude-primary")
    hm.write_memory(type="decision", title="Use SQLite WAL mode for the index", project=P, agent="codex",
                    supersedes=[a["id"]])
    hm.write_memory(type="gotcha", title="FTS5 needs porter tokenizer", project=P, agent="codex")
    s1 = hm.write_memory(type="summary", title="sample-project summary", body="## Current state\nAlpha.", project=P,
                         agent="claude-primary")
    hm.write_memory(type="summary", title="sample-project summary v2", body="## Current state\nBeta.", project=P,
                    agent="claude-primary", supersedes=[s1["id"]])
    c = changes.day_changes(hm, today())[P]
    assert sorted(i["title"] for i in c["new"]["decision"]) == ["Use SQLite WAL mode for the index", "Use SQLite for the index"]
    assert c["superseded"][0]["by_title"] == "Use SQLite WAL mode for the index"
    diff = next(d for d in c["summary_diffs"] if d["previous_id"] == s1["id"])["diff"]
    assert "-Alpha." in diff and "+Beta." in diff
    md = changes.render(c, "sample-project")
    assert "Replaced:" in md and "```diff" in md and "New gotcha: FTS5" in md
    only_codex = changes.filter_agent(c, "Codex")
    assert "decision" in only_codex["new"] and not only_codex["summary_diffs"]


# ---------------------------------------------------------------- backups
def _fake_cloud(tmp_path):
    uh = tmp_path / "user"
    od = uh / "Library" / "CloudStorage" / "OneDrive-Personal"
    gd = uh / "Library" / "CloudStorage" / "GoogleDrive-test@example.com" / "My Drive"
    od.mkdir(parents=True)
    gd.mkdir(parents=True)
    return uh, od, gd


def test_detect_cloud_roots_mac_and_windows_layouts(tmp_path):
    uh, od, gd = _fake_cloud(tmp_path)
    found = backup.detect_cloud_roots(uh, env={})
    assert found["onedrive"] == [od] and found["google-drive"] == [gd]
    win = tmp_path / "winhome" / "OneDrive"
    win.mkdir(parents=True)
    assert backup.detect_cloud_roots(tmp_path / "nohome", env={"OneDrive": str(win)})["onedrive"] == [win]


def test_backup_mirror_snapshots_retention_and_forget(hm, tmp_path_factory):
    # Keep the cloud target short enough for Windows' legacy path limit while
    # preserving the realistic provider layout and full backup assertions.
    tmp_path = tmp_path_factory.mktemp("b")
    uh, od, gd = _fake_cloud(tmp_path)
    hm.cfg.backup["local_dir"] = str(tmp_path / "laptop-backups")
    m = hm.write_memory(type="decision", title="Keep memories forever", project=P, agent="owner")
    gone = hm.write_memory(type="fact", title="Temporary note", project=P, agent="owner")
    d = today()
    res = backup.run_backup(hm.cfg, today=d, home_dir=uh, env={})
    assert res["ok"] and {t["kind"] for t in res["targets"]} == {"onedrive", "google-drive", "local"}, res
    host = backup.host_name()
    base = od / "Hivemind Backups" / host
    mirrored = {p.name for p in (base / "mirror").rglob("*.md")}
    assert any(m["id"] in n for n in mirrored) and "hivemind.toml" in {p.name for p in (base / "mirror").iterdir()}
    assert not (base / "mirror" / "index").exists()  # live SQLite never goes into a sync folder
    with zipfile.ZipFile(base / "snapshots" / "daily" / f"hivemind-{d}.zip") as z:
        names = z.namelist()
        assert "index/hivemind.db" in names and any(m["id"] in n for n in names) and z.testzip() is None
    assert (base / "snapshots" / "monthly" / f"hivemind-{d:%Y-%m}.zip").exists()
    assert not (tmp_path / "laptop-backups" / "Hivemind Backups" / host / "mirror").exists()  # local = snapshots only
    # retention: daily pruned after 30 days, monthly kept forever
    old = base / "snapshots" / "daily" / f"hivemind-{d - timedelta(days=45)}.zip"
    old.write_bytes(b"x")
    oldm = base / "snapshots" / "monthly" / "hivemind-2020-01.zip"
    oldm.write_bytes(b"x")
    hm.forget(gone["id"], agent="owner")
    res2 = backup.run_backup(hm.cfg, today=d, home_dir=uh, env={})
    assert old.name in next(t for t in res2["targets"] if t["kind"] == "onedrive")["pruned"]
    assert oldm.exists()
    assert not any(gone["id"] in p.name for p in (base / "mirror").rglob("*.md"))
    assert json.loads((base / "LAST_BACKUP.json").read_text())["date"] == d.isoformat()


def test_restore_from_snapshot_roundtrip(hm, tmp_path, home):
    m = hm.write_memory(type="decision", title="Restore drills work", project=P, agent="owner")
    snap = backup.make_snapshot(hm.cfg, tmp_path / "snap.zip")
    cfg2 = load_config(home)
    cfg2.home = tmp_path / "restored"
    out = backup.restore(cfg2, Path(snap["zip"]))
    assert out["restored_to"] == str(cfg2.home)
    hm2 = Hivemind(load_config(cfg2.home))
    assert hm2.get(m["id"])["meta"]["title"] == "Restore drills work"
    with pytest.raises(Exception):
        backup.restore(cfg2, Path(snap["zip"]))  # refuses to overwrite without --force


# ---------------------------------------------------------------- Notion export
def test_payload_builders_never_invent_select_options_and_split_text():
    w = []
    props = notion_push.to_properties({"Entry": "x", "date:Date:start": "2026-10-15", "Assistant / Account": "ADK",
                                       "Project": "Sample project", "What was done": "a" * 4500,
                                       "Next owner": "Unassigned", "Work status": "Completed"},
                                      notion_push.DEFAULT_OPTIONS, w)
    assert "Assistant / Account" not in props and "ADK" in w[0]
    assert [len(t["text"]["content"]) for t in props["What was done"]["rich_text"]] == [2000, 2000, 500]
    blocks = notion_push.md_to_blocks("## H\n- item\n```diff\n-a\n+b\n```\nplain")
    assert [b["type"] for b in blocks] == ["heading_2", "bulleted_list_item", "code", "paragraph"]
    assert blocks[2]["code"]["language"] == "diff"


def test_client_retries_rate_limits():
    fake = FakeNotion()
    fake.fail_once = {("GET", "/data_sources/abc")}
    c = client(fake)
    assert "Project" in c.select_options("abc")
    assert c.calls == 2


def test_nightly_export_is_idempotent_fills_gaps_and_writes_report(hm):
    d = today().isoformat()
    hm.write_memory(type="decision", title="Claude decided the router design", project=P, agent="claude-primary")
    hm.write_memory(type="gotcha", title="Codex: pytest needs -p no:cacheprovider", project=P, agent="codex")
    hm.create_handoff(title="Wire the router", next_step="Add tests", project=P, to_agent="codex",
                      from_agent="claude-primary")
    fake = FakeNotion()
    manual = fake.seed(d, "Sample project", "Claude", f"{d} — Claude's own row")
    res = run_nightly(hm, day=today(), skip={"maintainer", "backup"}, client=client(fake))
    assert res["ok"], res["steps"]
    ours = fake.ours()
    titles = sorted(title(p) for p in ours.values())
    assert any(notion_push.REPORT_TITLE in t for t in titles)
    assert len(ours) == 2  # report + Codex gap row; Claude already logged its own row
    codex = next(p for p in ours.values() if p["properties"].get("Assistant / Account", {}).get("select", {}).get("name") == "Codex")
    assert codex["properties"]["Project"]["select"]["name"] == "Sample project"
    report = next(pid for pid, p in ours.items() if notion_push.REPORT_TITLE in title(p))
    body = "\n".join(b[b["type"]]["rich_text"][0]["text"]["content"] for b in fake.children[report] if b[b["type"]]["rich_text"])
    assert "Run status" in body and "Claude decided the router design" in body and "Changes to shared memory" in body
    assert fake.pages[manual]["properties"]["Entry"]["title"][0]["text"]["content"].endswith("own row")  # untouched
    n_children = len(fake.children[report])
    # A changed report is staged on the same page; previous content remains.
    res2 = run_nightly(hm, day=today(), skip={"maintainer", "backup"}, client=client(fake))
    assert res2["ok"] and len(fake.ours()) == 2 and len(fake.children[report]) >= n_children
    notion = next(s for s in res2["steps"] if s["name"] == "Notion export")
    assert notion["report"]["action"] == "updated"
    # A 404 could be a permission change; never create a duplicate automatically.
    fake.trashed.add(report)
    res3 = run_nightly(hm, day=today(), skip={"maintainer", "backup"}, client=client(fake))
    assert not next(s for s in res3["steps"] if s["name"] == "Notion export")["ok"]
    fake.trashed.remove(report)
    # lost local state (new laptop): finds its own pages by the 🐝 icon instead of duplicating
    (hm.cfg.home / "log" / "notion-export.json").unlink()
    before = len(fake.ours())
    run_nightly(hm, day=today(), skip={"maintainer", "backup"}, client=client(fake))
    assert len(fake.ours()) == before


def test_nightly_without_token_skips_notion_but_succeeds(hm, monkeypatch):
    monkeypatch.setenv("HIVEMIND_NO_KEYCHAIN", "1")
    res = run_nightly(hm, day=today(), skip={"maintainer", "backup"})
    step = next(s for s in res["steps"] if s["name"] == "Notion export")
    assert step["ok"] is None and "secrets set notion-token" in step["summary"] and res["ok"]


# ---------------------------------------------------------------- maintainer pass
FAKE_MAINTAINER = r'''
import sys
sys.path.insert(0, {src!r})
from hivemind.config import load_config
from hivemind.core import Hivemind
hm = Hivemind(load_config())
p = sys.argv[1]
cur = hm.index.docs("kind='memory' AND type='summary' AND project=? AND status='active'", (p,), limit=1)
hm.write_memory(type="summary", title=p + " summary", body="## Current state\nRouter designed.", project=p,
                supersedes=[cur[0]["id"]] if cur else None)
print("UPDATED")
'''


def test_maintainer_pass_runs_headless_command_and_updates_summary(home, tmp_path):
    script = tmp_path / "fake_opencode.py"
    script.write_text(FAKE_MAINTAINER.format(src=SRC), encoding="utf-8")
    toml = home / "hivemind.toml"
    text = toml.read_text().replace('maintainer = "claude-primary"', 'maintainer = "opencode"')
    text += f'\n[nightly.maintainer_commands]\nopencode = [{json.dumps(sys.executable)}, {json.dumps(str(script))}, "{{project}}"]\n'
    toml.write_text(text)
    hm = Hivemind(load_config(home))
    with pytest.raises(Exception):
        hm.write_memory(type="summary", title="x", project=P, agent="claude-primary")  # only the maintainer
    hm.write_memory(type="decision", title="Router uses RRF", project=P, agent="claude-primary")
    res = run_nightly(hm, day=today(), skip={"backup", "notion"})
    step = next(s for s in res["steps"] if s["name"] == f"Summary maintainer · {P}")
    assert step["ok"] is True and "summary updated by OpenCode" in step["summary"], step
    assert "Project summary updated by OpenCode" in res["report_markdown"]
    assert "Router designed." in res["report_markdown"]  # summary diff shown in the report
    res2 = run_nightly(hm, day=today(), skip={"backup", "notion"})
    step2 = next(s for s in res2["steps"] if s["name"] == f"Summary maintainer · {P}")
    assert step2["ok"] is None and "nothing new" in step2["summary"]


def test_missing_maintainer_binary_is_reported_not_fatal(home):
    toml = home / "hivemind.toml"
    toml.write_text(toml.read_text().replace('maintainer = "claude-primary"', 'maintainer = "opencode"')
                    + '\n[nightly.maintainer_commands]\nopencode = ["definitely-not-opencode-xyz", "run", "{prompt}"]\n')
    hm = Hivemind(load_config(home))
    hm.write_memory(type="decision", title="Something new", project=P, agent="codex")
    res = run_nightly(hm, day=today(), skip={"backup", "notion"})
    step = next(s for s in res["steps"] if s["name"].startswith("Summary maintainer"))
    assert step["ok"] is False and "not found" in step["summary"]
    assert not res["ok"] and "Needs verification" == res["report_row"]["Work status"]
    assert res["report_row"]["Next owner"] == "the operator"


# ---------------------------------------------------------------- dates / catch-up
def test_report_date_and_catch_up(hm):
    assert report_date(hm.cfg, datetime(2026, 10, 16, 3, 30, tzinfo=ET)) == date(2026, 10, 15)
    assert report_date(hm.cfg, datetime(2026, 10, 15, 21, 0, tzinfo=ET)) == date(2026, 10, 15)
    st = hm.cfg.home / "log" / "nightly-state.json"
    st.parent.mkdir(parents=True, exist_ok=True)
    st.write_text(json.dumps({"last_report_date": "2026-10-12"}))
    res = run_nightly(hm, day=date(2026, 10, 15), dry_run=True)
    assert res["days"] == ["2026-10-13", "2026-10-14", "2026-10-15"]  # the day after the last report onward
    assert json.loads(st.read_text())["last_report_date"] == "2026-10-12"  # dry run changes nothing


# ---------------------------------------------------------------- scheduling
def test_schedule_plans_for_every_platform(tmp_path):
    home = tmp_path / ".hivemind"
    mac = schedule.render(home, time="03:30", platform="macos", remote=True, user_home=tmp_path)
    plist = plistlib.loads(mac["files"][0][1].encode())
    assert plist["StartCalendarInterval"] == {"Hour": 3, "Minute": 30}
    assert plist["ProgramArguments"][-1] == "nightly" and str(home) in plist["ProgramArguments"]
    srv = plistlib.loads(mac["files"][1][1].encode())
    assert srv["KeepAlive"] and "--read-only" in srv["ProgramArguments"] and "chatgpt-web" in srv["ProgramArguments"]
    win = schedule.render(home, time="03:30", platform="windows", remote=True, user_home=tmp_path)
    ps = win["files"][0][1]
    assert "-StartWhenAvailable" in ps and "-Daily -At '03:30'" in ps and "-AtLogOn" in ps
    lin = schedule.render(home, time="23:05", platform="linux", user_home=tmp_path)
    timer = dict(lin["files"])[tmp_path / ".config/systemd/user/hivemind-nightly.timer"]
    assert "OnCalendar=*-*-* 23:05:00" in timer and "Persistent=true" in timer
    with pytest.raises(Exception):
        schedule.render(home, time="25:00", platform="linux")
    lin["commands"] = [["definitely-missing-systemctl-xyz", "--user", "daemon-reload"]]  # never touch the real OS
    res = schedule.install(lin)
    assert all(Path(f).exists() for f in res["written"]) and res["commands"][0]["error"] == "not found"


def test_schedule_remote_write_omits_read_only_flag(tmp_path):
    home = tmp_path / ".hivemind"
    mac = schedule.render(home, time="03:30", platform="macos", remote=True, remote_read_only=False, user_home=tmp_path)
    srv = plistlib.loads(mac["files"][1][1].encode())
    assert "--path-token" in srv["ProgramArguments"] and "--read-only" not in srv["ProgramArguments"]
    win = schedule.render(home, time="03:30", platform="windows", remote=True, remote_read_only=False, user_home=tmp_path)
    ps = win["files"][0][1]
    assert "--path-token --port 8765" in ps and "--read-only" not in ps
    lin = schedule.render(home, time="03:30", platform="linux", remote=True, remote_read_only=False, user_home=tmp_path)
    unit = dict(lin["files"])[tmp_path / ".config/systemd/user/hivemind-remote.service"]
    assert "--path-token --port 8765" in unit and "--read-only" not in unit


# ---------------------------------------------------------------- secrets
def test_secrets_file_fallback_is_owner_only(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVEMIND_NO_KEYCHAIN", "1")
    monkeypatch.delenv("HIVEMIND_NOTION_TOKEN", raising=False)
    assert secrets.where("notion-token", tmp_path) == "missing"
    assert secrets.set_secret("notion-token", "ntn_abc\n", tmp_path) == "file"
    f = tmp_path / "secrets" / "notion-token"
    if os.name != "nt":
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert secrets.get_secret("notion-token", tmp_path) == "ntn_abc"
    monkeypatch.setenv("HIVEMIND_NOTION_TOKEN", "from-env")
    assert secrets.get_secret("notion-token", tmp_path) == "from-env" and secrets.where("notion-token", tmp_path).startswith("env")
    assert secrets.delete_secret("notion-token", tmp_path) == ["file"]


def test_secrets_prefer_os_keychain(tmp_path, monkeypatch):
    store = {}

    class FakeKR:
        def get_password(self, s, n):
            return store.get((s, n))

        def set_password(self, s, n, v):
            store[(s, n)] = v

        def delete_password(self, s, n):
            store.pop((s, n))

    monkeypatch.setattr(secrets, "_keyring", lambda: FakeKR())
    assert secrets.set_secret("http-token", "tok", tmp_path) == "keychain"
    assert not (tmp_path / "secrets").exists() and secrets.get_secret("http-token", tmp_path) == "tok"


# ---------------------------------------------------------------- config / embedder
def test_project_matched_by_folder_name_anywhere(hm, tmp_path):
    hm.cfg.projects[P]["names"] = ["sample-project", "sprint1-staging"]
    assert hm.cfg.project_for_path(tmp_path / "Documents" / "GitHub" / "sample-project" / "src") == P
    assert hm.cfg.project_for_path(tmp_path / "work" / "sprint1-staging") == P
    assert hm.cfg.project_for_path(tmp_path / "elsewhere") is None


def test_fastembed_unavailable_falls_back_to_hash(monkeypatch, home):
    from hivemind import embed
    from hivemind.errors import HivemindError

    def boom(self, *a, **k):
        raise HivemindError("fastembed is not installed")

    monkeypatch.setattr(embed.FastEmbedEmbedder, "__init__", boom)
    cfg = load_config(home)
    cfg.embedder = "fastembed"
    e = embed.get_embedder(cfg)
    assert e.name.startswith("hash") and e.fallback_from == "fastembed"
