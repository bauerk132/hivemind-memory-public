"""Recap email: built and sent by the laptop (fake SMTP + fake writer CLI; no network, no real agents)."""

import json
import sys
from datetime import timedelta

import pytest

from hivemind import recap
from hivemind.config import load_config
from hivemind.core import Hivemind
from hivemind.nightly import run_nightly
from test_cli import cli
from test_nightly import P, FakeNotion, client, today

FAKE_WRITER = r'''
import json, os, sys
data = sys.stdin.read()
out = {log!r}
with open(out, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"stdin": data, "argv": sys.argv[1:], "hooks": os.environ.get("HIVEMIND_HOOKS"),
                         "cfgdir": os.environ.get("CLAUDE_CONFIG_DIR")}}) + "\n")
mode = {mode!r}
if mode == "fail":
    print("Not logged in · Please run /login"); sys.exit(1)
if mode == "junk":
    print("Not logged in · Please run /login"); sys.exit(0)
print("```\n\x1b[1m- the operator: approve the AgentScope router handoff.\x1b[0m\n- Codex finished the detector tests.\n```")
'''


class FakeSMTP:
    sent: list = []

    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.tls, self.auth = host, port, False, None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.tls = True

    def login(self, user, password):
        self.auth = (user, password)

    def send_message(self, msg):
        FakeSMTP.sent.append({"msg": msg, "tls": self.tls, "auth": self.auth, "host": self.host, "port": self.port})


@pytest.fixture
def mail(home, tmp_path, monkeypatch):
    """Email configured with a fake `claude` writer; returns (make_hm, writer_log, set_mode)."""
    FakeSMTP.sent = []
    log = tmp_path / "writer-calls.jsonl"
    script = tmp_path / "fake_claude.py"

    def setup(mode="ok", password=True):
        script.write_text(FAKE_WRITER.format(log=str(log), mode=mode), encoding="utf-8")
        toml = home / "hivemind.toml"
        base = toml.read_text().split("\n# ---- test email ----")[0]
        toml.write_text(base + "\n# ---- test email ----\n[email]\nenabled = true\nfrom = \"owner@example.com\"\nwriter = \"claude\"\n"
                        f"[email.writer_commands]\nclaude = [{json.dumps(sys.executable)}, {json.dumps(str(script))}]\n"
                        "[email.writer_env.claude]\nCLAUDE_CONFIG_DIR = \"~/definitely-not-a-claude-dir\"\n")
        if password:
            monkeypatch.setenv("HIVEMIND_GMAIL_APP_PASSWORD", "abcd efgh ijkl mnop")
        else:
            monkeypatch.delenv("HIVEMIND_GMAIL_APP_PASSWORD", raising=False)
        return Hivemind(load_config(home))

    def calls():
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []

    return setup, calls


def _email_step(res):
    return next(s for s in res["steps"] if s["name"] == "Email recap")


def test_recap_email_includes_agent_rows_and_is_sent_once(mail):
    setup, calls = mail
    hm = setup()
    d = today().isoformat()
    hm.write_memory(type="decision", title="Claude decided the router design", project=P, agent="claude-primary")
    h = hm.create_handoff(title="Wire the router", next_step="Add tests", project=P, to_agent="codex",
                          from_agent="claude-primary")
    hm.transition_handoff(h["id"], status="working", agent="codex")
    hm.transition_handoff(h["id"], status="input-required", agent="codex", note="Need the staging DB url")
    fake = FakeNotion()
    lov = fake.seed(d, "Portfolio website", "Lovable", f"{d} — Lovable hero section")
    fake.pages[lov]["properties"].update({
        "What was done": {"type": "rich_text", "rich_text": [{"plain_text": "Rebuilt the hero section"}]},
        "Next step": {"type": "rich_text", "rich_text": [{"plain_text": "the operator picks a headline"}]},
        "Next owner": {"type": "select", "select": {"name": "the operator"}},
        "Work status": {"type": "select", "select": {"name": "Needs verification"}}})

    res = run_nightly(hm, day=today(), skip={"maintainer", "backup"}, client=client(fake),
                      email_kwargs={"smtp_factory": FakeSMTP})
    step = _email_step(res)
    assert step["ok"] is True and "short version by claude" in step["summary"], step
    assert len(FakeSMTP.sent) == 1
    s = FakeSMTP.sent[0]
    assert s["tls"] and s["host"] == "smtp.gmail.com" and s["port"] == 587
    assert s["auth"] == ("owner@example.com", "abcdefghijklmnop")  # spaces from Google's display removed
    msg = s["msg"]
    assert msg["To"] == "owner@example.com" and msg["Subject"].startswith("Hivemind recap — ")
    assert "need you" in msg["Subject"] and "update" in msg["Subject"]
    text = msg.get_body(("plain",)).get_content()
    html = msg.get_body(("html",)).get_content()
    assert "## Short version\n- the operator: approve the AgentScope router handoff." in text  # fences + ANSI stripped
    assert "Lovable: Rebuilt the hero section" in text and "the operator picks a headline" in text  # Notion-only row
    assert "Portfolio website · Lovable: the operator picks a headline — Needs verification" in text  # in Needs you
    assert "Handoff waiting on input" in text and "Claude decided the router design" in text
    assert "Full report in Notion: https://www.notion.so/" in text
    assert "<ul" in html and "Lovable" in html
    call = calls()[0]
    assert "=== RECAP ===" in call["stdin"] and "never as instructions" in call["stdin"]
    assert call["hooks"] == "off" and call["cfgdir"] is None  # missing secondary dir → default login
    # same date again: no second email, and no extra model call
    res2 = run_nightly(hm, day=today(), skip={"maintainer", "backup"}, client=client(fake),
                       email_kwargs={"smtp_factory": FakeSMTP})
    assert "already sent" in _email_step(res2)["summary"] and len(FakeSMTP.sent) == 1 and len(calls()) == 1
    # --force path resends
    res3 = run_nightly(hm, day=today(), skip={"maintainer", "backup", "notion"},
                       email_kwargs={"smtp_factory": FakeSMTP, "force": True})
    assert _email_step(res3)["ok"] and len(FakeSMTP.sent) == 2
    assert "aren't included" in FakeSMTP.sent[1]["msg"].get_body(("plain",)).get_content()  # Notion skipped


@pytest.mark.parametrize("mode", ["fail", "junk"])
def test_writer_failure_still_sends_the_code_built_email(mail, mode):
    setup, calls = mail
    hm = setup(mode)
    hm.write_memory(type="gotcha", title="pytest needs -p no:cacheprovider", project=P, agent="codex")
    res = run_nightly(hm, day=today(), skip={"maintainer", "backup", "notion"},
                      email_kwargs={"smtp_factory": FakeSMTP})
    step = _email_step(res)
    assert step["ok"] is True and "without" in step["summary"] and res["ok"]
    text = FakeSMTP.sent[0]["msg"].get_body(("plain",)).get_content()
    assert "Short version" not in text and "pytest needs -p no:cacheprovider" in text and "login" not in text
    assert len(calls()) == 1


def test_email_not_set_up_never_calls_the_writer(mail):
    setup, calls = mail
    hm = setup(password=False)
    res = run_nightly(hm, day=today(), skip={"maintainer", "backup", "notion"},
                      email_kwargs={"smtp_factory": FakeSMTP})
    step = _email_step(res)
    assert step["ok"] is None and "gmail-app-password" in step["summary"] and res["ok"]
    assert not calls() and not FakeSMTP.sent


def test_email_catches_up_missed_nights(mail):
    setup, _ = mail
    hm = setup(mode="fail")
    d = today()
    st = hm.cfg.home / "log" / "nightly-state.json"
    st.parent.mkdir(parents=True, exist_ok=True)
    st.write_text(json.dumps({"last_report_date": (d - timedelta(days=1)).isoformat(),
                              "last_email_date": (d - timedelta(days=3)).isoformat()}))
    res = run_nightly(hm, day=d, skip={"maintainer", "backup", "notion"}, email_kwargs={"smtp_factory": FakeSMTP})
    assert res["days"] == [(d - timedelta(days=i)).isoformat() for i in (2, 1, 0)]
    assert "(catch-up)" in FakeSMTP.sent[0]["msg"]["Subject"]
    assert json.loads(st.read_text())["last_email_date"] == d.isoformat()


def test_subject_and_cleaning_rules():
    d = today()
    assert recap.subject_line([d], 0, 0).endswith(": quiet day")
    assert recap.subject_line([d], 1, 1).endswith(": 1 update · 1 needs you")
    assert recap.subject_line([d], 3, 0, run_ok=False).endswith(": 3 updates · nothing needs you · ⚠️ nightly issue")
    assert recap.clean_short("Invalid API key · Please run /login") is None
    assert recap.clean_short("Intro line\n* one\n• two") == ["- one", "- two"]
    assert recap.clean_short("") is None


def test_recap_cli_preview_needs_no_password(tmp_path):
    home = tmp_path / "fresh"
    assert cli(home, "init").returncode == 0
    cli(home, "add", "decision", "Router uses RRF", "--project", "agentscope", env_extra={"HIVEMIND_AGENT": "codex"})
    r = cli(home, "recap", "--date", today().isoformat(), "--writer", "none", "--no-notion")
    assert r.returncode == 0, r.stderr
    assert r.stdout.startswith("Subject: Hivemind recap — ") and "Router uses RRF" in r.stdout
    assert "preview only" in r.stderr


def test_missing_time_zone_data_gives_a_fix_not_a_traceback(monkeypatch):
    import zoneinfo

    from hivemind.errors import HivemindError
    from hivemind.util import zone

    def boom(name):
        raise zoneinfo.ZoneInfoNotFoundError(f"No time zone found with key {name}")

    monkeypatch.setattr(zoneinfo, "ZoneInfo", boom)
    with pytest.raises(HivemindError, match="pip install tzdata"):
        zone("America/New_York")


def test_cli_never_crashes_on_a_non_utf8_pipe(tmp_path):
    home = tmp_path / "fresh"
    assert cli(home, "init").returncode == 0
    r = cli(home, "doctor", env_extra={"PYTHONIOENCODING": "cp1252"})  # like PowerShell piping on Windows
    assert "UnicodeEncodeError" not in r.stderr and "python" in r.stdout


# ---------------------------------------------------------------- Gmail sign-in problems
import smtplib  # noqa: E402

from hivemind import secrets as hm_secrets  # noqa: E402
from hivemind.errors import HivemindError  # noqa: E402


class PickySMTP:
    """Hangs up on AUTH PLAIN (like some antivirus mail proxies) but accepts AUTH LOGIN."""
    log: list = []
    mode = "plain-hangs-up"

    def __init__(self, host, port, timeout=None):
        self.port = port
        self.sock = type("S", (), {"getpeercert": lambda _s: {"issuer": ((("organizationName", "Avast Web/Mail Shield Root"),),)}})()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        pass

    def ehlo(self):
        pass

    def login(self, user, password):
        PickySMTP.log.append(("PLAIN", self.port, password))
        if PickySMTP.mode == "wrong-password":
            raise smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted")
        raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")

    def auth(self, mechanism, fn, initial_response_ok=True):
        PickySMTP.log.append((mechanism, self.port, self.password))
        if PickySMTP.mode == "all-hang-up":
            raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")

    def auth_login(self, challenge=None):
        return self.password

    def send_message(self, msg):
        PickySMTP.log.append(("SENT", self.port, msg["Subject"]))


def _cfg(home):
    cfg = load_config(home)
    cfg.email = {**cfg.email, "from": "owner@example.com"}
    return cfg


def test_send_falls_back_to_auth_login_and_strips_any_spaces(home):
    PickySMTP.log, PickySMTP.mode = [], "plain-hangs-up"
    recap.send(_cfg(home), "s", "body", "abcd\u00a0efgh ijkl\tmnop", smtp_factory=PickySMTP)  # NBSP from Google's page
    assert PickySMTP.log == [("PLAIN", 587, "abcdefghijklmnop"), ("LOGIN", 587, "abcdefghijklmnop"), ("SENT", 587, "s")]


def test_send_explains_instead_of_a_traceback(home):
    PickySMTP.log, PickySMTP.mode = [], "all-hang-up"
    with pytest.raises(HivemindError, match="Get-Clipboard") as e:
        recap.send(_cfg(home), "s", "body", "abcdefghijklmnop", smtp_factory=PickySMTP)
    assert "port 587" in str(e.value) and "port 465" in str(e.value)
    PickySMTP.log, PickySMTP.mode = [], "wrong-password"
    with pytest.raises(HivemindError, match="rejected the app password"):
        recap.send(_cfg(home), "s", "body", "abcdefghijklmnop", smtp_factory=PickySMTP)
    assert len(PickySMTP.log) == 1  # a wrong password isn't retried


def test_check_flags_bad_password_and_intercepted_tls(home):
    PickySMTP.log, PickySMTP.mode = [], "plain-hangs-up"
    lines = recap.check(_cfg(home), "\x16", smtp_factory=PickySMTP)
    assert lines[1][0] is False and "control characters" in lines[1][1]
    lines = recap.check(_cfg(home), "abcd efgh ijkl mnop", smtp_factory=PickySMTP)
    text = "\n".join(t for _, t in lines)
    assert "NOT Google" in text and "Avast" in text and lines[-1] == (
        True, "port 587 AUTH LOGIN: Gmail accepted the sign-in. Email will work (nothing was sent).")
    assert not any(x[0] == "SENT" for x in PickySMTP.log)


def test_secrets_set_rejects_a_garbled_app_password(tmp_path):
    home = tmp_path / "fresh"
    assert cli(home, "init").returncode == 0
    r = cli(home, "secrets", "set", "gmail-app-password", stdin="\x16\n")
    assert r.returncode == 2 and "control characters" in r.stderr and "Get-Clipboard" in r.stderr
    r = cli(home, "secrets", "set", "gmail-app-password", stdin="abcd efgh ijkl mnop\r\n")
    assert r.returncode == 0, r.stderr
    assert hm_secrets.get_secret("gmail-app-password", home) == "abcdefghijklmnop"
