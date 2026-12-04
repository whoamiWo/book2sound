from __future__ import annotations

import os
import shutil

import pytest

from soundbook import config
from soundbook.config import Policies
from soundbook.db import connect
from soundbook.pipeline import build_artifact, prepare, synthesize
from soundbook.tts.base import synth_fingerprint_for
from soundbook.tts.fake import FakeBackend

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def test_m4b_is_durably_published(book_path, home, monkeypatch):
    monkeypatch.setenv("SOUNDBOOK_HOME", str(home / "home"))
    monkeypatch.setenv("SOUNDBOOK_CACHE_DIR", str(home / "cache"))
    config.ensure_dirs()
    db = connect(config.db_path())
    try:
        tts = FakeBackend()
        fingerprint = synth_fingerprint_for(tts.info(), tts.config)
        prepared = prepare(db, book_path, Policies(), synth_fp=fingerprint)
        assert not synthesize(db, prepared.book.info.book_id,
                              backend_factory=FakeBackend, synth_fp=fingerprint).failed
        syncs = []
        directories = []
        real_fsync = os.fsync

        def record_fsync(fd):
            try:
                from pathlib import Path

                if Path(f"/proc/self/fd/{fd}").resolve().name.endswith(".tmp.m4b"):
                    syncs.append(fd)
            except OSError:
                pass
            real_fsync(fd)

        monkeypatch.setattr("soundbook.assemble.m4b.os.fsync", record_fsync)
        monkeypatch.setattr("soundbook.assemble.m4b._fsync_dir", directories.append)
        output = home / "durable.m4b"
        build_artifact(db, prepared.book, policies=Policies(), output=output,
                       allow_loudnorm=False)
    finally:
        db.close()
    assert output.is_file()
    assert len(syncs) == 1
    assert directories == [home]
