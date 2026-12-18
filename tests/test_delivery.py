from conftest import NOTION_TEST_ID
"""Delivery tests use fake SMTP, local disposable stores and no network."""
import json
import smtplib
import threading
from datetime import date, timedelta

import pytest

from hivemind.delivery import Ledger, key
from hivemind.errors import HivemindError
from hivemind.nightly import _Lock, run_nightly
from hivemind.pathio import io_path
from hivemind import recap
from test_recap import FakeSMTP, mail, _email_step
from test_nightly import FakeNotion, client


def test_lock_is_not_stolen_and_released_on_exit(tmp_path):
    path = tmp_path / 'lock'
    with _Lock(path, stale_seconds=0):
        with pytest.raises(HivemindError):
            with _Lock(path, stale_seconds=0):
                pass
    with _Lock(path, stale_seconds=0):
        pass


def test_deep_home_lock_and_delivery_round_trip(tmp_path):
    home = tmp_path
    while len(str(home)) < 300:
        home = home / ('segment' * 5)
    io_path(home).mkdir(parents=True)
    with _Lock(home / 'log' / 'nightly.lock'):
        ledger = Ledger(home)
        ledger.begin(['2026-12-14'], ['a@example.test'], '<deep>')
        assert Ledger(home).rows[key('2026-12-14', 'a@example.test')]['status'] == 'pending'


def test_reconcile_is_per_day_and_recipient(tmp_path):
    ledger = Ledger(tmp_path)
    ledger.begin(['2026-12-14', '2026-12-15'], ['a@example.test', 'b@example.test'], '<id>')
    ledger.resolve('2026-12-14', 'a@example.test', 'retry')
    with pytest.raises(HivemindError):
        ledger.begin(['2026-12-14'], ['b@example.test'], '<another>')
    assert Ledger(tmp_path).rows[key('2026-12-15', 'a@example.test')]['message_id'] == '<id>'


@pytest.mark.parametrize('row', [{}, {'status': 'sent'}, {'status': 'mystery'}])
def test_malformed_delivery_row_fails_closed(tmp_path, row):
    path = tmp_path / 'log' / 'delivery.json'
    path.parent.mkdir()
    path.write_text(json.dumps({key('2026-12-14', 'a@example.test'): row}))
    with pytest.raises(HivemindError, match='Invalid delivery ledger'):
        Ledger(tmp_path)


@pytest.mark.parametrize('kind', ['disconnect', 'partial'])
def test_uncertain_smtp_is_never_blindly_retried(mail, kind):
    setup, _ = mail
    hm = setup(mode='fail')
    class Broken(FakeSMTP):
        calls = 0
        def send_message(self, msg):
            Broken.calls += 1
            if kind == 'partial':
                return {'other@example.test': (550, b'no')}
            raise smtplib.SMTPServerDisconnected('unknown after DATA')
    d = date(2026, 12, 14)
    opts = {'smtp_factory': Broken, 'force': True}
    first = run_nightly(hm, day=d, skip={'maintainer', 'backup', 'notion'}, email_kwargs=opts)
    assert not _email_step(first)['ok'] and Broken.calls == 1
    second = run_nightly(hm, day=d, skip={'maintainer', 'backup', 'notion'}, email_kwargs=opts)
    assert not _email_step(second)['ok'] and Broken.calls == 1
    rows = json.loads((hm.cfg.home / 'log' / 'delivery.json').read_text())
    assert next(iter(rows.values()))['status'] == 'pending'


def test_quit_failure_after_acceptance_is_not_retried(mail):
    setup, _ = mail
    hm = setup(mode='fail')
    class QuitFails(FakeSMTP):
        def __exit__(self, *args):
            raise smtplib.SMTPServerDisconnected('QUIT')
    res = run_nightly(hm, day=date(2026, 12, 14), skip={'maintainer', 'backup', 'notion'},
                      email_kwargs={'smtp_factory': QuitFails})
    assert _email_step(res)['ok'] and len(FakeSMTP.sent) == 1


def test_connection_failure_does_not_leave_ambiguous_intent(mail):
    setup, _ = mail
    hm = setup(mode='fail')
    class CannotConnect(FakeSMTP):
        def __init__(self, *args, **kwargs):
            raise OSError('offline')
    res = run_nightly(hm, day=date(2026, 12, 14), skip={'maintainer', 'backup', 'notion'},
                      email_kwargs={'smtp_factory': CannotConnect})
    assert not _email_step(res)['ok']
    assert not (hm.cfg.home / 'log' / 'delivery.json').exists()


def test_reconcile_retry_can_send_after_uncertain_delivery(mail):
    setup, _ = mail
    hm = setup(mode='fail')
    class Broken(FakeSMTP):
        def send_message(self, msg):
            raise smtplib.SMTPServerDisconnected('unknown')
    day = date(2026, 12, 14)
    args = {'day': day, 'skip': {'maintainer', 'backup', 'notion'}}
    assert not _email_step(run_nightly(hm, **args, email_kwargs={'smtp_factory': Broken}))['ok']
    Ledger(hm.cfg.home).resolve(day.isoformat(), 'owner@example.com', 'retry')
    assert _email_step(run_nightly(hm, **args, email_kwargs={'smtp_factory': FakeSMTP}))['ok']
    assert len(FakeSMTP.sent) == 1


def test_catchup_excludes_days_already_sent(mail):
    setup, _ = mail
    hm = setup(mode='fail')
    day = date(2026, 12, 14)
    skip = {'maintainer', 'backup', 'notion'}
    assert _email_step(run_nightly(hm, day=day, skip=skip, email_kwargs={'smtp_factory': FakeSMTP}))['ok']
    state_path = hm.cfg.home / 'log' / 'nightly-state.json'
    state = json.loads(state_path.read_text())
    state['last_email_date'] = (day - timedelta(days=1)).isoformat()
    state_path.write_text(json.dumps(state))
    res = run_nightly(hm, day=day + timedelta(days=1), skip=skip, email_kwargs={'smtp_factory': FakeSMTP})
    assert _email_step(res)['ok'] and len(FakeSMTP.sent) == 2
    assert '(catch-up)' not in FakeSMTP.sent[-1]['msg']['Subject']


def test_writer_policy_and_scrub_before_truncate(mail, monkeypatch):
    setup, _ = mail
    hm = setup()
    calls = []
    monkeypatch.setattr(recap, 'which', lambda x: x)
    def runner(*args, **kwargs):
        calls.append(kwargs['input'])
        return type('Result', (), {'returncode': 0, 'stdout': '- Safe'})()
    hm.cfg.projects['restricted'] = {'external_models': False}
    recap.write_short_version(hm.cfg, 'anything', writer='claude', runner=runner)
    assert not calls
    hm.cfg.projects['restricted']['external_models'] = True
    secret = 'ntn_' + 'x' * 40
    recap.write_short_version(hm.cfg, ('a ' * 14995) + secret, writer='claude', runner=runner)
    assert calls and secret not in calls[0] and 'ntn_' not in calls[0]


def test_clean_cli_uses_restricted_policy_hash_fallback(hm, monkeypatch, capsys):
    from types import SimpleNamespace
    from hivemind import config
    from hivemind.cli import cmd_reindex
    hm.cfg.embedder = 'openai'
    hm.cfg.projects['restricted'] = {'external_models': False}
    from hivemind.core import Hivemind
    Hivemind(hm.cfg).sync(force=True)
    monkeypatch.setattr(config, 'load_config', lambda home: hm.cfg)
    cmd_reindex(SimpleNamespace(home=str(hm.cfg.home), verify_clean=True, full=False, verify=False))
    assert json.loads(capsys.readouterr().out)['ok']


def test_fresh_first_email_failure_catches_up_next_day(mail):
    setup, _ = mail
    hm = setup(mode='fail')
    class Offline(FakeSMTP):
        def __init__(self, *args, **kwargs):
            raise OSError('offline')
    first_day = date(2026, 12, 14)
    skip = {'maintainer', 'backup', 'notion'}
    assert not _email_step(run_nightly(hm, day=first_day, skip=skip, email_kwargs={'smtp_factory': Offline}))['ok']
    result = run_nightly(hm, day=first_day + timedelta(days=1), skip=skip, email_kwargs={'smtp_factory': FakeSMTP})
    assert result['days'] == ['2026-12-14', '2026-12-15']
    assert _email_step(result)['ok']


def test_fresh_first_notion_failure_catches_up_next_day(hm):
    from hivemind.notion_push import NotionClient
    fake = FakeNotion()
    def denied(method, url, headers, body):
        if method == 'GET' and '/data_sources/' in url:
            return 403, {}, b'{"message":"denied"}'
        return fake(method, url, headers, body)
    first_day = date(2026, 12, 14)
    skip = {'maintainer', 'backup', 'email'}
    first = run_nightly(hm, day=first_day, skip=skip, client=NotionClient('t', transport=denied))
    assert not next(s for s in first['steps'] if s['name'] == 'Notion export')['ok']
    second = run_nightly(hm, day=first_day + timedelta(days=1), skip=skip, client=client(fake))
    assert second['days'] == ['2026-12-14', '2026-12-15']


def test_duplicate_recipient_only_appears_once_in_envelope(mail):
    setup, _ = mail
    hm = setup(mode='fail')
    hm.cfg.email['to'] = 'the operator <owner@example.com>, owner@example.com'
    result = run_nightly(hm, day=date(2026, 12, 14), skip={'maintainer', 'backup', 'notion'}, email_kwargs={'smtp_factory': FakeSMTP})
    assert _email_step(result)['ok']
    from email.utils import getaddresses
    assert [a.lower() for _, a in getaddresses([FakeSMTP.sent[-1]['msg']['To']])] == ['owner@example.com']


def test_concurrent_nightly_cannot_send_overlapping_runs(mail, monkeypatch):
    setup, _ = mail
    hm = setup(mode='fail')
    entered, release = threading.Event(), threading.Event()
    original = hm.sync
    def paused_sync(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args, **kwargs)
    monkeypatch.setattr(hm, 'sync', paused_sync)
    args = {'day': date(2026, 12, 14), 'skip': {'maintainer', 'backup', 'notion'},
            'email_kwargs': {'smtp_factory': FakeSMTP}}
    outcomes, errors = [], []
    def run():
        try:
            outcomes.append(run_nightly(hm, **args))
        except BaseException as exc:
            errors.append(exc)
    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert entered.wait(10)
        with pytest.raises(HivemindError, match='lock'):
            run_nightly(hm, **args)
    finally:
        release.set()
        thread.join(10)
    assert not thread.is_alive() and not errors and _email_step(outcomes[0])['ok']
    assert len(FakeSMTP.sent) == 1


def test_prework_interruption_preserves_first_day_for_catchup(mail, monkeypatch):
    setup, _ = mail
    hm = setup(mode='fail')
    original = hm.sync
    def stop(*args, **kwargs):
        raise KeyboardInterrupt('simulated interruption')
    monkeypatch.setattr(hm, 'sync', stop)
    first = date(2026, 12, 14)
    skip = {'maintainer', 'backup', 'notion'}
    with pytest.raises(KeyboardInterrupt):
        run_nightly(hm, day=first, skip=skip, email_kwargs={'smtp_factory': FakeSMTP})
    monkeypatch.setattr(hm, 'sync', original)
    result = run_nightly(hm, day=first + timedelta(days=1), skip=skip, email_kwargs={'smtp_factory': FakeSMTP})
    assert result['days'] == ['2026-12-14', '2026-12-15']
    assert _email_step(result)['ok']


def test_uncertain_first_day_is_not_resent_next_day(mail):
    setup, _ = mail
    hm = setup(mode='fail')
    class Broken(FakeSMTP):
        calls = 0
        def send_message(self, msg):
            Broken.calls += 1
            raise smtplib.SMTPServerDisconnected('unknown')
    first = date(2026, 12, 14)
    skip = {'maintainer', 'backup', 'notion'}
    assert not _email_step(run_nightly(hm, day=first, skip=skip, email_kwargs={'smtp_factory': Broken}))['ok']
    result = run_nightly(hm, day=first + timedelta(days=1), skip=skip, email_kwargs={'smtp_factory': Broken})
    assert result['days'] == ['2026-12-14', '2026-12-15']
    assert not _email_step(result)['ok'] and Broken.calls == 1


def test_first_multiday_failure_then_older_backfill_preserves_later_dates(mail):
    setup, _ = mail
    hm = setup(mode='fail')
    state_path = hm.cfg.home / 'log' / 'nightly-state.json'
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({'last_local_report_date': '2026-12-10'}))
    class Offline(FakeSMTP):
        def __init__(self, *args, **kwargs):
            raise OSError('offline')
    skip = {'maintainer', 'backup', 'notion'}
    first = run_nightly(hm, day=date(2026, 12, 14), skip=skip, email_kwargs={'smtp_factory': Offline})
    assert first['days'] == ['2026-12-11', '2026-12-12', '2026-12-13', '2026-12-14']
    backfill = run_nightly(hm, day=date(2026, 12, 12), skip=skip, email_kwargs={'smtp_factory': FakeSMTP})
    assert backfill['days'] == ['2026-12-11', '2026-12-12']
    saved = json.loads(state_path.read_text())
    assert saved['email_pending_days']['owner@example.com'] == ['2026-12-13', '2026-12-14']
    resumed = run_nightly(hm, day=date(2026, 12, 15), skip=skip, email_kwargs={'smtp_factory': FakeSMTP})
    assert resumed['days'] == ['2026-12-13', '2026-12-14', '2026-12-15']
    assert _email_step(resumed)['ok']


def test_catchup_limit_retains_older_pending_for_manual_backfill(mail):
    setup, _ = mail
    hm = setup(mode='fail')
    state_path = hm.cfg.home / 'log' / 'nightly-state.json'
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({'email_pending_days': {'owner@example.com': ['2026-12-01']},
                                      'last_local_report_date': '2026-12-14'}))
    result = run_nightly(hm, day=date(2026, 12, 15), skip={'maintainer', 'backup', 'notion'},
                         email_kwargs={'smtp_factory': FakeSMTP})
    assert result['days'] == ['2026-12-15']
    assert json.loads(state_path.read_text())['email_pending_days']['owner@example.com'] == ['2026-12-01']


def test_switch_email_destination_preserves_old_pending_without_sending_it(mail):
    setup, _ = mail
    hm = setup(mode='fail')
    class Offline(FakeSMTP):
        def __init__(self, *args, **kwargs):
            raise OSError('offline')
    skip = {'maintainer', 'backup', 'notion'}
    first = run_nightly(hm, day=date(2026, 12, 14), skip=skip, email_kwargs={'smtp_factory': Offline})
    assert not _email_step(first)['ok']
    hm.cfg.email['to'] = 'new@example.com'
    second = run_nightly(hm, day=date(2026, 12, 15), skip=skip, email_kwargs={'smtp_factory': FakeSMTP})
    assert second['days'] == ['2026-12-15'] and _email_step(second)['ok']
    state = json.loads((hm.cfg.home / 'log' / 'nightly-state.json').read_text())
    assert state['email_pending_days']['owner@example.com'] == ['2026-12-14']
    assert state['email_pending_days']['new@example.com'] == []


def test_switch_notion_destination_keeps_old_pending_isolated(hm):
    from hivemind.notion_push import NotionClient
    def denied(method, url, headers, body):
        return 403, {}, b'{"message":"denied"}'
    skip = {'maintainer', 'backup', 'email'}
    first = run_nightly(hm, day=date(2026, 12, 14), skip=skip, client=NotionClient('t', transport=denied))
    assert not next(s for s in first['steps'] if s['name'] == 'Notion export')['ok']
    hm.cfg.notion['handoff_log'] = 'collection://11111111-1111-1111-1111-111111111111'
    second = run_nightly(hm, day=date(2026, 12, 15), skip=skip, client=NotionClient('t', transport=denied))
    assert second['days'] == ['2026-12-15']
    state = json.loads((hm.cfg.home / 'log' / 'nightly-state.json').read_text())
    assert state['notion_pending_days'][NOTION_TEST_ID.replace("-", "")] == ['2026-12-14']
    assert state['notion_pending_days']['11111111111111111111111111111111'] == ['2026-12-15']


def test_other_channel_catchup_does_not_send_old_days_to_new_email(mail):
    setup, _ = mail
    hm = setup(mode='fail')
    from hivemind.notion_push import NotionClient
    def denied(method, url, headers, body):
        return 403, {}, b'{"message":"denied"}'
    class Offline(FakeSMTP):
        def __init__(self, *args, **kwargs):
            raise OSError('offline')
    skip = {'maintainer', 'backup'}
    run_nightly(hm, day=date(2026, 12, 14), skip=skip, client=NotionClient('t', transport=denied),
                email_kwargs={'smtp_factory': Offline})
    hm.cfg.email['to'] = 'new@example.com'
    result = run_nightly(hm, day=date(2026, 12, 15), skip=skip, client=NotionClient('t', transport=denied),
                         email_kwargs={'smtp_factory': FakeSMTP})
    assert result['days'] == ['2026-12-14', '2026-12-15']
    assert _email_step(result)['ok']
    state = json.loads((hm.cfg.home / 'log' / 'nightly-state.json').read_text())
    assert state['emails']['2026-12-15']['days'] == ['2026-12-15']
    assert state['email_pending_days']['owner@example.com'] == ['2026-12-14']
