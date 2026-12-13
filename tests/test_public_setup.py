"""Public setup defaults and scripts remain usable in a fresh checkout."""
import os
import shutil
import subprocess
from pathlib import Path

from hivemind.config import load_config


ROOT = Path(__file__).resolve().parents[1]


def test_public_integrations_require_opt_in(tmp_path):
    cfg = load_config(tmp_path)
    assert cfg.backup["enabled"] is False
    assert cfg.email["enabled"] is False
    (tmp_path / "hivemind.toml").write_text(
        '[backup]\nenabled = true\n[email]\nenabled = true\n', encoding="utf-8"
    )
    cfg = load_config(tmp_path)
    assert cfg.backup["enabled"] is True
    assert cfg.email["enabled"] is True


def test_shell_scripts_are_lf_and_parse():
    scripts = [ROOT / "install.sh", *(ROOT / "src/hivemind/templates").rglob("*.sh")]
    for script in scripts:
        assert b"\r\n" not in script.read_bytes(), script
        if os.name == "posix" and shutil.which("bash"):
            subprocess.run(["bash", "-n", str(script)], check=True)
