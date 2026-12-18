import os
from pathlib import Path
import pytest
from hivemind import backup
from hivemind.config import Config


def test_windows_long_paths_backup_and_restore(tmp_path):
    root = backup._io_path(tmp_path)
    home = root / ('s' * 80) / ('h' * 80)
    home.mkdir(parents=True)
    (home / 'hivemind.toml').write_text('', encoding='utf-8')
    (home / 'memory').mkdir()
    (home / 'memory' / 'note.md').write_text('---\nid: note-1\n---\nbody', encoding='utf-8')
    target = root / ('t' * 80) / ('d' * 80) / ('x' * 65)
    result = backup.run_backup(Config(home=backup._display_path(home)), targets=[{'kind': 'folder', 'root': backup._display_path(target)}])
    assert result['ok'], result
    mirror = target / 'Hivemind Backups' / backup.host_name() / 'mirror'
    assert (mirror / 'memory' / 'note.md').is_file()
    assert len(result['targets'][0]['snapshot']) > 260
    snapshot = backup._io_path(Path(result['targets'][0]['snapshot']))
    assert snapshot.is_file()
    for source, name in [(snapshot, 'zip'), (mirror, 'mirror')]:
        dest = root / ('r' * 80) / ('u' * 80) / name
        outcome = backup.restore(Config(home=backup._display_path(dest)), backup._display_path(source))
        assert Path(outcome['restored_to']) == backup._display_path(dest)
        assert (dest / 'memory' / 'note.md').is_file()


def test_restored_long_home_accepts_normal_public_cli_write(tmp_path):
    import json
    import subprocess
    import sys
    root = backup._io_path(tmp_path)
    mirror = root / 'mirror'
    mirror.mkdir()
    (mirror / 'hivemind.toml').write_text('', encoding='utf-8')
    (mirror / 'memory' / 'demo').mkdir(parents=True)
    (mirror / 'memory' / 'demo' / 'old.md').write_text(
        '---\nid: mem_old\nkind: memory\ntype: fact\nproject: demo\ntitle: Existing\nstatus: active\nversion: 1\n---\n\nold body\n', encoding='utf-8')
    dest = root / ('a' * 80) / ('b' * 80) / 'home'
    backup.restore(Config(home=backup._display_path(dest)), backup._display_path(mirror))
    public = backup._display_path(dest)
    proc = subprocess.run([sys.executable, '-m', 'hivemind.cli', '--home', str(public), '--agent', 'codex',
                           'add', 'fact', 'Restored home', '--project', 'demo'], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    item = json.loads(proc.stdout)
    assert not item['path'].startswith('\\\\?\\')
    get = subprocess.run([sys.executable, '-c',
                          'import sys; from hivemind.config import load_config; from hivemind.core import Hivemind; '
                          'hm=Hivemind(load_config(sys.argv[1])); assert hm.get(sys.argv[2])["meta"]["id"] == sys.argv[2]',
                          str(public), item['id']],
                         capture_output=True, text=True, timeout=30)
    assert get.returncode == 0, (get.stdout, get.stderr)
    audit = subprocess.run([sys.executable, '-m', 'hivemind.cli', '--home', str(public), 'key-audit'],
                           capture_output=True, text=True, timeout=30)
    assert audit.returncode == 0, (audit.stdout, audit.stderr)
    update = subprocess.run([sys.executable, '-c',
                             'import sys; from hivemind.config import load_config; from hivemind.core import Hivemind; '
                             'hm=Hivemind(load_config(sys.argv[1])); '
                             'hm.update_memory(sys.argv[2], expected_version=1, agent="codex", body="updated"); '
                             'assert hm.get(sys.argv[2])["meta"]["version"] == 2', str(public), item['id']],
                            capture_output=True, text=True, timeout=30)
    assert update.returncode == 0, (update.stdout, update.stderr)
    verify = subprocess.run([sys.executable, '-m', 'hivemind.cli', '--home', str(public), 'reindex', '--verify-clean'],
                            capture_output=True, text=True, timeout=30)
    assert verify.returncode == 0, (verify.stdout, verify.stderr)

def test_windows_extended_unc_and_missing_path(tmp_path):
    if os.name == 'nt':
        assert str(backup._io_path(Path(r'\\server\share\missing\leaf'))) == r'\\?\UNC\server\share\missing\leaf'
    missing = tmp_path / 'missing' / 'leaf'
    if os.name == 'nt':
        assert str(backup._io_path(missing)).startswith('\\\\?\\')
    backup._outside_home(tmp_path / 'elsewhere', missing)
    with pytest.raises(Exception, match='outside the live home'):
        backup._outside_home(tmp_path, missing)


def test_relative_home_reopens_existing_record(tmp_path):
    import json
    import subprocess
    import sys
    home = tmp_path / 'relative-home'
    home.mkdir()
    (home / 'hivemind.toml').write_text('', encoding='utf-8')
    args = [sys.executable, '-m', 'hivemind.cli', '--home', 'relative-home']
    create = subprocess.run(args + ['--agent', 'codex', 'add', 'fact', 'Relative path'],
                            cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert create.returncode == 0, (create.stdout, create.stderr)
    item = json.loads(create.stdout)
    verify = subprocess.run(args + ['reindex', '--verify-clean'], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert verify.returncode == 0, (verify.stdout, verify.stderr, item)


def test_cli_init_with_long_plain_home(tmp_path):
    import subprocess
    import sys
    dest = backup._io_path(tmp_path) / ('a' * 80) / ('b' * 80) / 'home'
    result = subprocess.run([sys.executable, '-m', 'hivemind.cli', '--home', str(backup._display_path(dest)), 'init'],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert (dest / 'hivemind.toml').is_file()

def test_long_path_restore_rolls_back_failed_swap(tmp_path, monkeypatch):
    root = backup._io_path(tmp_path) / ('d' * 100) / ('e' * 100)
    home, mirror = root / 'home', root / 'mirror'
    home.mkdir(parents=True)
    (home / 'original').write_text('keep', encoding='utf-8')
    mirror.mkdir()
    (mirror / 'hivemind.toml').write_text('', encoding='utf-8')
    real_replace = backup.os.replace
    def fail_stage(src, dst):
        if Path(src).name.startswith('.home-restore-'):
            raise OSError('swap failed')
        return real_replace(src, dst)
    monkeypatch.setattr(backup.os, 'replace', fail_stage)
    with pytest.raises(OSError, match='swap failed'):
        backup.restore(Config(home=home), mirror, force=True)
    assert (home / 'original').read_text(encoding='utf-8') == 'keep'

def test_long_path_snapshot_rejects_traversal_before_swap(tmp_path):
    import json
    import zipfile
    root = backup._io_path(tmp_path) / ('d' * 100) / ('e' * 100)
    root.mkdir(parents=True)
    home = root / 'home'
    home.mkdir()
    (home / 'original').write_text('keep', encoding='utf-8')
    archive = root / 'snapshot.zip'
    with zipfile.ZipFile(archive, 'w') as z:
        z.writestr('../escape', 'bad')
        z.writestr('SNAPSHOT.json', json.dumps({'files': 1}))
    with pytest.raises(Exception, match='Unsafe or duplicate path'):
        backup.restore(Config(home=home), archive, force=True)
    assert (home / 'original').read_text(encoding='utf-8') == 'keep'
    assert not (root / 'escape').exists()

def test_long_path_snapshot_includes_sqlite_index(tmp_path):
    import sqlite3
    import zipfile
    root = backup._io_path(tmp_path) / ('s' * 100) / ('t' * 100)
    home = root / 'home'
    home.mkdir(parents=True)
    (home / 'hivemind.toml').write_text('', encoding='utf-8')
    cfg = Config(home=backup._display_path(home))
    index_path = backup._io_path(cfg.db_path)
    index_path.parent.mkdir(parents=True)
    db = sqlite3.connect(str(index_path))
    db.execute('create table evidence (value text)')
    db.execute("insert into evidence values ('ok')")
    db.commit()
    db.close()
    out = root / 'snap' / 'snapshot.zip'
    backup.make_snapshot(cfg, out)
    with zipfile.ZipFile(out) as archive:
        assert 'index/hivemind.db' in archive.namelist()
        copy = root / 'copy.db'
        copy.write_bytes(archive.read('index/hivemind.db'))
    db = sqlite3.connect(str(copy))
    try:
        assert db.execute('select value from evidence').fetchone() == ('ok',)
    finally:
        db.close()

def test_restore_simple_caller_path_reopens_index(tmp_path):
    from hivemind.config import load_config
    from hivemind.core import Hivemind
    mirror = tmp_path / 'mirror'
    (mirror / 'memory').mkdir(parents=True)
    (mirror / 'hivemind.toml').write_text('', encoding='utf-8')
    (mirror / 'memory' / 'note.md').write_text('---\nid: note-1\n---\nbody', encoding='utf-8')
    home = tmp_path / 'home'
    backup.restore(Config(home=home), mirror)
    cfg = load_config(home)
    assert cfg.home == home
    hm = Hivemind(cfg, auto_sync=False)
    try:
        row = hm.index.db.execute('select path from docs where id = ?', ('note-1',)).fetchone()
        assert row is not None
        assert Path(row['path']) == home / 'memory' / 'note.md'
        assert not str(row['path']).startswith('\\\\?\\')
        assert not hm.sync(force=True)['errors']
    finally:
        hm.index.db.close()

def test_mirror_rejects_linked_destination_subdirectory(tmp_path):
    from hivemind.errors import HivemindError
    home, mirror, outside = (tmp_path / name for name in ('home', 'mirror', 'outside'))
    (home / 'memory').mkdir(parents=True)
    (home / 'memory' / 'note.md').write_text('note', encoding='utf-8')
    mirror.mkdir()
    outside.mkdir()
    link = mirror / 'memory'
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        # Windows machines without link privileges still exercise this guard via a stub.
        original = backup._is_link
        from unittest.mock import patch
        with patch.object(backup, '_is_link', side_effect=lambda p: backup._display_path(p) == link or original(p)):
            with pytest.raises(HivemindError, match='Unsafe mirror destination'):
                backup._mirror(home, mirror)
    else:
        with pytest.raises(HivemindError, match='Unsafe mirror destination'):
            backup._mirror(home, mirror)
    assert not (outside / 'note.md').exists()


def test_junction_fallback_without_pathlib_support():
    class FakePath:
        def is_symlink(self):
            return False
        def lstat(self):
            class Info:
                st_reparse_tag = 0xA0000003
            return Info()
    assert backup._is_link(FakePath())

def test_stale_linked_directory_cannot_be_pruned(tmp_path):
    from hivemind.errors import HivemindError
    home, mirror, outside = (tmp_path / name for name in ('home', 'mirror', 'outside'))
    home.mkdir()
    mirror.mkdir()
    outside.mkdir()
    (outside / 'keep').write_text('safe', encoding='utf-8')
    link = mirror / 'stale'
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        # Exercise the pre-prune directory check even without link privileges.
        link.mkdir()
        original = backup._is_link
        from unittest.mock import patch
        with patch.object(backup, '_is_link', side_effect=lambda p: backup._display_path(p) == link or original(p)):
            with pytest.raises(HivemindError, match='Unsafe mirror destination'):
                backup._mirror(home, mirror)
    else:
        with pytest.raises(HivemindError, match='Unsafe mirror destination'):
            backup._mirror(home, mirror)
    assert (outside / 'keep').read_text(encoding='utf-8') == 'safe'

def test_mirror_temporary_name_is_not_predictable(tmp_path, monkeypatch):
    home, mirror = tmp_path / 'home', tmp_path / 'mirror'
    home.mkdir()
    mirror.mkdir()
    (home / 'note').write_text('new', encoding='utf-8')
    stale = mirror / '.tmp-note'
    stale.write_text('old', encoding='utf-8')
    created = []
    real_mkstemp = backup.tempfile.mkstemp
    def track(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        created.append(backup._display_path(name))
        return fd, name
    monkeypatch.setattr(backup.tempfile, 'mkstemp', track)
    backup._mirror(home, mirror)
    assert created and stale not in created
    assert (mirror / 'note').read_text(encoding='utf-8') == 'new'

@pytest.mark.parametrize('linked', ['snapshots', 'snapshots/daily', 'snapshots/monthly'])
@pytest.mark.parametrize('second', [False, True])
def test_backup_rejects_linked_snapshot_directories(tmp_path, linked, second):
    from unittest.mock import patch
    home, target, outside = (tmp_path / name for name in ('home', 'target', 'outside'))
    home.mkdir()
    (home / 'hivemind.toml').write_text('', encoding='utf-8')
    target.mkdir()
    outside.mkdir()
    decoy = outside / 'hivemind-2000-01-01.zip'
    decoy.write_text('safe', encoding='utf-8')
    base = target / 'Hivemind Backups' / backup.host_name()
    link = base.joinpath(*linked.split('/'))
    link.parent.mkdir(parents=True)
    targets = ([{'kind': 'folder', 'root': tmp_path / 'first'}] if second else [])
    targets.append({'kind': 'folder', 'root': target})
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        link.mkdir()
        original = backup._is_link
        with patch.object(backup, '_is_link', side_effect=lambda p: backup._display_path(p) == link or original(p)):
            result = backup.run_backup(Config(home=home), targets=targets)
    else:
        result = backup.run_backup(Config(home=home), targets=targets)
    assert not result['ok']
    if second:
        assert result['targets'][0]['ok']
    assert 'Unsafe backup destination' in result['targets'][-1]['error']
    assert decoy.read_text(encoding='utf-8') == 'safe'
    assert not (base / 'mirror').exists()
