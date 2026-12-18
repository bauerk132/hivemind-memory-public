"""Check interpreter selection without installing a package or writing to the user's home."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(os.name != "posix" or not shutil.which("bash"), reason="requires Bash")
def test_installer_skips_python_without_venv_support(tmp_path):
    bad = tmp_path / "python3.13"
    good = tmp_path / "python3.12"
    bad.write_text("""#!/bin/sh
case "$2" in *ensurepip*) exit 1;; esac
if [ "$1" = "-c" ]; then exit 0; fi
exit 43
""")
    good.write_text("""#!/bin/sh
if [ "$1" = "-c" ]; then exit 0; fi
if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then exit 42; fi
exit 44
""")
    bad.chmod(0o700)
    good.chmod(0o700)
    env = dict(
        os.environ,
        HOME=str(tmp_path),
        HIVEMIND_APP=str(tmp_path / "app"),
        HIVEMIND_HOME=str(tmp_path / "data"),
        PATH=f"{tmp_path}:{os.environ['PATH']}",
    )
    script = Path(__file__).resolve().parents[1] / "install.sh"
    result = subprocess.run(["bash", str(script), "--no-schedule"], env=env, text=True, capture_output=True)
    assert result.returncode == 42, result.stderr
