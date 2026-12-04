from __future__ import annotations

import sys

import pytest

from soundbook.util.process import run


def test_command_timeout_is_bounded_and_clear(monkeypatch):
    monkeypatch.setenv("SOUNDBOOK_FFMPEG_TIMEOUT", "0.01")
    with pytest.raises(RuntimeError, match="timed out after 0.01s"):
        run([sys.executable, "-c", "import time; time.sleep(10)"])


def test_command_timeout_must_be_positive(monkeypatch):
    monkeypatch.setenv("SOUNDBOOK_FFMPEG_TIMEOUT", "0")
    with pytest.raises(ValueError, match="must be positive"):
        run([sys.executable, "-c", "pass"])
