import json
import os
import zipfile

import pytest

from hivemind import backup
from hivemind.config import Config
from hivemind.errors import HivemindError


def symlink_or_skip(link, target, **kwargs):
    try:
        link.symlink_to(target, **kwargs)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


def test_restore_guards_any_populated_home(tmp_path):
    home = tmp_path / "home"
    (home / "handoffs").mkdir(parents=True)
    (home / "handoffs" / "pending.txt").write_text("keep")
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    with pytest.raises(HivemindError):
        backup.restore(Config(home=home), mirror)
    assert (home / "handoffs" / "pending.txt").read_text() == "keep"


@pytest.mark.parametrize("name", ["../outside", "/absolute", "memory/../../escape", "memory\\escape"])
def test_restore_rejects_unsafe_zip_before_moving_home(tmp_path, name):
    home = tmp_path / "home"
    home.mkdir()
    (home / "original").write_text("keep")
    archive = tmp_path / "snapshot.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr(name, "bad")
        z.writestr("SNAPSHOT.json", json.dumps({"files": 1}))
    with pytest.raises(HivemindError):
        backup.restore(Config(home=home), archive, force=True)
    assert (home / "original").read_text() == "keep"
    assert not list(tmp_path.glob("home.before-restore-*"))


def test_restore_rejects_mirror_symlink(tmp_path):
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    symlink_or_skip(mirror / "link", tmp_path / "other")
    with pytest.raises(HivemindError):
        backup.restore(Config(home=tmp_path / "home"), mirror)


def test_restore_rolls_back_swap_failure(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "secrets").mkdir(parents=True)
    (home / "secrets" / "token").write_text("secret")
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    (mirror / "hivemind.toml").write_text("")
    real_replace = os.replace

    def fail_stage(src, dst):
        if str(src).startswith(str(tmp_path / ".home-restore-")):
            raise OSError("swap failed")
        return real_replace(src, dst)

    monkeypatch.setattr(backup.os, "replace", fail_stage)
    with pytest.raises(OSError, match="swap failed"):
        backup.restore(Config(home=home), mirror, force=True)
    assert (home / "secrets" / "token").read_text() == "secret"


def test_restore_keeps_secrets_and_previous_data(tmp_path):
    home = tmp_path / "home"
    (home / "secrets").mkdir(parents=True)
    (home / "secrets" / "token").write_text("secret")
    (home / "old").write_text("old data")
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    (mirror / "hivemind.toml").write_text("")
    result = backup.restore(Config(home=home), mirror, force=True)
    assert (home / "secrets" / "token").read_text() == "secret"
    assert (tmp_path / (result["previous_data"].split("/")[-1]) / "old").read_text() == "old data"


def test_restore_rejects_unrelated_or_empty_mirror(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "old").write_text("keep")
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    (mirror / "unrelated.txt").write_text("other")
    with pytest.raises(HivemindError, match="recognizable"):
        backup.restore(Config(home=home), mirror, force=True)
    assert (home / "old").read_text() == "keep"


def test_restore_rejects_unrelated_zip(tmp_path):
    archive = tmp_path / "backup.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("other.txt", "other")
        z.writestr("SNAPSHOT.json", json.dumps({"files": 1}))
    with pytest.raises(HivemindError, match="recognizable"):
        backup.restore(Config(home=tmp_path / "home"), archive)


def test_restore_rejects_source_ancestor(tmp_path):
    with pytest.raises(HivemindError, match="contain each other"):
        backup.restore(Config(home=tmp_path / "home"), tmp_path)


def test_restore_rejects_symlink_source(tmp_path):
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    link = tmp_path / "link"
    symlink_or_skip(link, mirror, target_is_directory=True)
    with pytest.raises(HivemindError, match="symlink"):
        backup.restore(Config(home=tmp_path / "home"), link)


def test_restore_rejects_windows_drive_path(tmp_path):
    archive = tmp_path / "backup.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("C:/bad", "bad")
        z.writestr("SNAPSHOT.json", json.dumps({"files": 1}))
    with pytest.raises(HivemindError, match="Unsafe"):
        backup.restore(Config(home=tmp_path / "home"), archive)


def test_restore_rejects_invalid_config_before_swap(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "old").write_text("keep")
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    (mirror / "hivemind.toml").write_text("[broken")
    with pytest.raises(HivemindError, match="configuration"):
        backup.restore(Config(home=home), mirror, force=True)
    assert (home / "old").read_text() == "keep"


def test_restore_uses_offline_rebuild(tmp_path, monkeypatch):
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    (mirror / "hivemind.toml").write_text('[retrieval]\nembedder = "openai"\n[llm]\nenabled = true\n')
    from hivemind import core

    original = core.get_embedder

    def offline_only(cfg):
        assert cfg.embedder == "hash"
        assert not cfg.llm_enabled
        return original(cfg)

    monkeypatch.setattr(core, "get_embedder", offline_only)
    result = backup.restore(Config(home=tmp_path / "home"), mirror)
    assert result["reindex"]["errors"] == []


def test_snapshot_excludes_manifest_in_home(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "hivemind.toml").write_text("")
    (home / "SNAPSHOT.json").write_text("stale")
    archive = tmp_path / "backup.zip"
    backup.make_snapshot(Config(home=home), archive)
    with zipfile.ZipFile(archive) as z:
        assert z.namelist().count("SNAPSHOT.json") == 1
        assert json.loads(z.read("SNAPSHOT.json"))["files"] == 1


def test_backup_excludes_case_insensitive_sensitive_directories(tmp_path):
    home = tmp_path / "home"
    (home / "Secrets").mkdir(parents=True)
    (home / "Secrets" / "token").write_text("secret")
    (home / "hivemind.toml").write_text("")
    archive = tmp_path / "backup.zip"
    backup.make_snapshot(Config(home=home), archive)
    with zipfile.ZipFile(archive) as z:
        assert "Secrets/token" not in z.namelist()


def test_mirror_read_error_stops_restore(tmp_path, monkeypatch):
    mirror = tmp_path / "mirror"
    mirror.mkdir()

    def broken_walk(source, **kwargs):
        kwargs["onerror"](OSError("unreadable"))
        yield

    monkeypatch.setattr(backup.os, "walk", broken_walk)
    with pytest.raises(HivemindError, match="unreadable"):
        backup.restore(Config(home=tmp_path / "home"), mirror)


def test_restore_adopts_unsynced_notes_only_in_stage(tmp_path):
    from hivemind.core import Hivemind
    from hivemind.store import parse_markdown

    mirror = tmp_path / "mirror"
    (mirror / "memory").mkdir(parents=True)
    note = mirror / "memory" / "note.md"
    note.write_text("# A human note\n\nKeep this text.\n")
    inbox = mirror / "handoffs" / "inbox"
    inbox.mkdir(parents=True)
    (inbox / "pending.md").write_text("Leave in inbox")
    home = tmp_path / "home"
    backup.restore(Config(home=home), mirror)
    meta, body = parse_markdown((home / "memory" / "note.md").read_text())
    assert meta["id"].startswith("mem_") and "Keep this text." in body
    assert note.read_text() == "# A human note\n\nKeep this text.\n"
    assert (home / "handoffs" / "inbox" / "pending.md").read_text() == "Leave in inbox"
    hm = Hivemind(Config(home=home), auto_sync=False)
    assert hm.index.doc(meta["id"]) is not None
    hm.index.db.close()


@pytest.mark.parametrize(
    "contents", ["---\nid: []\n---\nbody", '---\nid: ""\n---\nbody', "---\nid: [\n---\nbody", "---\nid: x\nbody"]
)
def test_restore_rejects_malformed_note_without_moving_home(tmp_path, contents):
    home = tmp_path / "home"
    home.mkdir()
    (home / "old").write_text("keep")
    mirror = tmp_path / "mirror"
    (mirror / "memory").mkdir(parents=True)
    (mirror / "memory" / "bad.md").write_text(contents)
    with pytest.raises(HivemindError):
        backup.restore(Config(home=home), mirror, force=True)
    assert (home / "old").read_text() == "keep"


def test_restore_rejects_duplicate_ids(tmp_path):
    mirror = tmp_path / "mirror"
    (mirror / "memory").mkdir(parents=True)
    for name in ("one", "two"):
        (mirror / "memory" / (name + ".md")).write_text("---\nid: repeated\n---\nbody")
    with pytest.raises(HivemindError, match="duplicate"):
        backup.restore(Config(home=tmp_path / "home"), mirror)


def test_backup_scan_error_does_not_prune_mirror(tmp_path, monkeypatch):
    home, mirror = tmp_path / "home", tmp_path / "mirror"
    home.mkdir()
    mirror.mkdir()
    (mirror / "old").write_text("keep")

    def broken_walk(source, **kwargs):
        kwargs["onerror"](OSError("unreadable"))
        yield

    monkeypatch.setattr(backup.os, "walk", broken_walk)
    with pytest.raises(HivemindError, match="unreadable"):
        backup._mirror(home, mirror)
    assert (mirror / "old").read_text() == "keep"
    with pytest.raises(HivemindError, match="unreadable"):
        backup.make_snapshot(Config(home=home), tmp_path / "backup.zip")


def test_backup_rejects_destination_inside_home(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    with pytest.raises(HivemindError, match="outside"):
        backup.make_snapshot(Config(home=home), home / "backup.zip")
    with pytest.raises(HivemindError, match="outside"):
        backup._mirror(home, home / "mirror")


def test_backup_skips_symlinks(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "private"
    outside.write_text("secret")
    symlink_or_skip(home / "link", outside)
    archive = tmp_path / "backup.zip"
    backup.make_snapshot(Config(home=home), archive)
    with zipfile.ZipFile(archive) as z:
        assert "link" not in z.namelist()


def test_mirror_copies_same_size_quick_edit(tmp_path):
    home, mirror = tmp_path / "home", tmp_path / "mirror"
    home.mkdir()
    src = home / "note"
    src.write_text("first")
    backup._mirror(home, mirror)
    src.write_text("other")
    st = (mirror / "note").stat()
    os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns))
    backup._mirror(home, mirror)
    assert (mirror / "note").read_text() == "other"
