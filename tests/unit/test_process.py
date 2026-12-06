from __future__ import annotations

import subprocess
import sys

import pytest

from soundbook.util.process import run


def test_command_timeout_is_bounded_and_clear(monkeypatch):
    monkeypatch.setenv("SOUNDBOOK_FFMPEG_TIMEOUT", "0.01")
    with pytest.raises(RuntimeError, match="timed out after 0.01s"):
        run([sys.executable, "-c", "import time; time.sleep(10)"])


def test_timeout_kills_the_whole_process_group(monkeypatch):
    child_code = "import time; time.sleep(20)"
    script = (
        "import subprocess, time; "
        f"subprocess.Popen([{sys.executable!r}, '-c', {child_code!r}]); "
        "time.sleep(20)"
    )
    monkeypatch.setenv("SOUNDBOOK_FFMPEG_TIMEOUT", "0.1")
    with pytest.raises(RuntimeError, match="timed out"):
        run([sys.executable, "-c", script])
    # The spawned child must not survive after the parent command times out.
    output = subprocess.check_output(["ps", "-eo", "args"], text=True)
    assert child_code not in output


def test_missing_executable_is_not_masked_by_cleanup(monkeypatch):
    monkeypatch.setenv("SOUNDBOOK_FFMPEG_TIMEOUT", "1")
    with pytest.raises(FileNotFoundError):
        run(["/nonexistent/soundbook-command"])


def test_command_timeout_must_be_positive(monkeypatch):
    for value in ("0", "-1", "nan", "inf", "abc"):
        monkeypatch.setenv("SOUNDBOOK_FFMPEG_TIMEOUT", value)
        with pytest.raises(ValueError, match="must be a finite positive number"):
            run([sys.executable, "-c", "pass"])
