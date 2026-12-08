from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from click.testing import CliRunner

from soundbook.cli import cli

pytestmark = pytest.mark.e2e

need_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None,
                                 reason="ffmpeg not installed")


def _invoke(args, home):
    runner = CliRunner()
    return runner.invoke(cli, args,
                         env={"SOUNDBOOK_HOME": str(home / "home"),
                              "SOUNDBOOK_CACHE_DIR": str(home / "cache")},
                         catch_exceptions=False)


@need_ffmpeg
def test_run_fake_end_to_end(book_path, home):
    out = home / "book.m4b"
    result = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert result.exit_code == 0, result.output
    assert out.is_file() and out.stat().st_size > 1000
    assert "wrote" in result.output

    # chapters: 5 non-skippable chapters (none flagged — equal-length chapters)
    from soundbook.assemble.m4b import probe_chapters

    chapters = probe_chapters(out)
    assert len(chapters) == 5
    assert all(c["tags"]["title"] for c in chapters)


@need_ffmpeg
def test_chapter_starts_match_timeline(book_path, home):

    from soundbook.assemble.concat import build_timeline
    from soundbook.assemble.m4b import verify_output
    from soundbook.config import db_path
    from soundbook.db import connect

    out = home / "book.m4b"
    result = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert result.exit_code == 0, result.output

    from soundbook.util.hashing import sha256_file

    db = connect(db_path())
    book_id = sha256_file(book_path)
    timeline = build_timeline(db, book_id, str(home / "work2"))
    problems = verify_output(out, timeline.spans, tolerance_ms=150)
    assert problems == []
    db.close()


@need_ffmpeg
def test_rerun_is_fully_cached_and_voice_switch_resynthesizes(book_path, home):
    out = home / "book.m4b"
    first = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert first.exit_code == 0, first.output

    second = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert second.exit_code == 0, second.output
    assert "synth:" not in second.output
    assert "up to date" in second.output

    # a different voice invalidates every segment; identical texts across
    # chapters still hit the cache, so this is "some new, some cached"
    third = _invoke(["run", str(book_path), "--tts", "fake",
                     "--voice", "other", "-o", str(out)], home)
    assert third.exit_code == 0, third.output
    assert "synth:" in third.output
    assert "0 new" not in third.output
    assert "wrote" in third.output

    # switching back hits the audio cache — zero synthesis; the file is
    # reassembled once because the previous run overwrote it
    fourth = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert fourth.exit_code == 0, fourth.output
    assert "0 new" in fourth.output
    assert "wrote" in fourth.output

    # fifth run: everything matches, nothing to do
    fifth = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert fifth.exit_code == 0, fifth.output
    assert "synth:" not in fifth.output
    assert "up to date" in fifth.output


@need_ffmpeg
def test_inspect_json(book_path, home):
    import json

    result = _invoke(["inspect", str(book_path), "--json"], home)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["strategy"] == "nav"
    assert payload["n_chapters"] == 5
    assert payload["n_segments"] > 5
    assert len(payload["text_fingerprint"]) == 64


def test_status_json(book_path, home):
    import json

    inspected = _invoke(["inspect", str(book_path)], home)
    assert inspected.exit_code == 0, inspected.output
    result = _invoke(["status", str(book_path), "--json"], home)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "ready"
    assert payload["segments_total"] == 0
    assert payload["failed"] == []


def test_doctor_checks_selected_tts_backend(home):
    result = _invoke(["doctor", "--tts", "kokoro"], home)
    assert result.exit_code == 1
    assert "install epub2m4b[kokoro]" in result.output
    assert _invoke(["doctor", "--tts", "fake"], home).exit_code == 0


def test_doctor_never_fails_on_missing_inputs(home):
    result = _invoke(["doctor"], home)
    assert result.exit_code in (0, 1)


@need_ffmpeg
def test_inspect_does_not_downgrade_finished_status(book_path, home):
    """After a successful run, `inspect` must not flip the book back to `ready`."""

    out = home / "book.m4b"
    result = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert result.exit_code == 0, result.output

    from soundbook.db import connect

    db = connect(home / "home" / "state.sqlite")
    status_row = db.execute("SELECT status FROM books").fetchone()
    assert status_row["status"] == "done"
    db.close()

    inspected = _invoke(["inspect", str(book_path)], home)
    assert inspected.exit_code == 0, inspected.output

    db = connect(home / "home" / "state.sqlite")
    status_row = db.execute("SELECT status FROM books").fetchone()
    assert status_row["status"] == "done"
    db.close()


def test_inspect_blocks_while_book_is_locked(book_path, home):
    from filelock import FileLock

    from soundbook.util.hashing import sha256_file

    locks = home / "home" / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(locks / f"{sha256_file(book_path)}.lock"))
    lock.acquire(timeout=0)
    try:
        result = _invoke(["inspect", str(book_path)], home)
    finally:
        lock.release()
    assert result.exit_code == 1, result.output
    assert "already working on this book" in result.output


@need_ffmpeg
def test_second_run_on_a_locked_book_exits_1(book_path, home):
    """Book-level mutual exclusion must fail fast and clearly, not crash."""

    from filelock import FileLock

    from soundbook.util.hashing import sha256_file

    locks = home / "home" / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(locks / f"{sha256_file(book_path)}.lock"))
    lock.acquire(timeout=0)
    try:
        result = _invoke(
            ["run", str(book_path), "--tts", "fake", "-o", str(home / "x.m4b")],
            home)
    finally:
        lock.release()
    assert result.exit_code == 1, result.output
    assert "already working on this book" in result.output


@need_ffmpeg
@pytest.mark.parametrize("option", [
    "--rate=0", "--rate=-1", "--rate=nan", "--rate=inf", "--rate=-inf",
    "--jobs=0", "--jobs=129", "--max-retries=0", "--max-retries=1001",
])
def test_invalid_numeric_options_exit_1(book_path, home, option):
    result = _invoke(
        ["run", str(book_path), "--tts", "fake", option, "-o", str(home / "x.m4b")],
        home)
    assert result.exit_code == 1, result.output
    assert "epub2m4b:" in result.output


@need_ffmpeg
@pytest.mark.parametrize("bitrate", [
    "abc", "0", "0k", "-1", "64kbps", ".5M",
    "1000000000000000000000000000000M", "99999999999999999999k",
])
def test_invalid_bitrate_is_rejected_before_synthesis(book_path, home, bitrate):
    """An unparsable --bitrate must fail before hours of TTS work."""

    result = _invoke(
        ["run", str(book_path), "--tts", "fake", "--bitrate", bitrate,
         "-o", str(home / "x.m4b")], home)
    assert result.exit_code == 1, result.output
    assert "--bitrate must be a positive AAC bitrate" in result.output
    assert "synth" not in result.output
    assert not (home / "x.m4b").exists()


@need_ffmpeg
@pytest.mark.parametrize("bitrate", ["128", "64k", "1.5M"])
def test_valid_bitrate_is_accepted(book_path, home, bitrate):
    result = _invoke(
        ["run", str(book_path), "--tts", "fake", "--bitrate", bitrate,
         "-o", str(home / "x.m4b")], home)
    assert result.exit_code == 0, result.output
    assert "wrote" in result.output


@need_ffmpeg
def test_loudnorm_on_silence_is_skipped_with_warning(book_path, home):
    """Plan §3.1: two-pass loudnorm on silence must degrade, not crash."""

    from soundbook import config
    from soundbook.config import Policies
    from soundbook.db import connect
    from soundbook.pipeline import build_artifact, prepare, synthesize
    from soundbook.tts.base import synth_fingerprint_for
    from soundbook.tts.fake import FakeBackend

    config.ensure_dirs()
    policies = Policies()
    tts = FakeBackend()
    fp = synth_fingerprint_for(tts.info(), tts.config)
    db = connect(config.db_path())
    prepared = prepare(db, book_path, policies, write_segments=True, synth_fp=fp)
    report = synthesize(db, prepared.book.info.book_id,
                        backend_factory=FakeBackend, synth_fp=fp)
    assert report.failed == []
    result = build_artifact(db, prepared.book, policies=policies,
                            output=home / "loud.m4b", allow_loudnorm=True)
    assert result.loudnorm_used is False
    assert any("silent" in w for w in result.warnings)
    db.close()


@need_ffmpeg
def test_work_files_are_per_book(book_path, home):
    """Concurrent runs on different books must not share concat/ffmeta/cover."""

    from helpers import Chapter, make_epub

    from soundbook.assemble.m4b import probe_chapters

    other = make_epub(
        home / "other.epub",
        [Chapter(title=f"另一本第{i + 1}章", paragraphs=[f"这是另一本书的第{i + 1}段正文。"])
         for i in range(3)],
    )
    for path in (book_path, other):
        result = _invoke(
            ["run", str(path), "--tts", "fake", "-o", str(home / f"{path.stem}.m4b")],
            home)
        assert result.exit_code == 0, result.output

    # No legacy shared work files, and per-book scratch dirs are cleaned up.
    work = home / "home" / "work"
    assert not (work / "concat.txt").exists()
    leftovers = [p for p in work.rglob("*") if p.is_file()]
    assert leftovers == [], f"work/ must be garbage-collected after success: {leftovers}"

    # Each output carries its own book's chapters (no cross-contamination).
    first_chapters = probe_chapters(home / "book.m4b")
    second_chapters = probe_chapters(home / "other.m4b")
    assert len(first_chapters) == 5 and len(second_chapters) == 3
    assert "风雪夜归人" in first_chapters[0]["tags"]["title"]
    assert "另一本" in second_chapters[0]["tags"]["title"]


@need_ffmpeg
def test_relative_output_rerun_from_another_cwd_is_up_to_date(book_path, home, monkeypatch):
    """The artifact path is stored resolved, so cwd changes do not force a rebuild."""

    first_dir = home / "first"
    second_dir = home / "second"
    first_dir.mkdir()
    second_dir.mkdir()
    out = first_dir / "rel.m4b"

    monkeypatch.chdir(first_dir)
    first = _invoke(["run", str(book_path), "--tts", "fake", "-o", "rel.m4b"], home)
    assert first.exit_code == 0, first.output
    assert "wrote" in first.output

    monkeypatch.chdir(second_dir)
    again = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert again.exit_code == 0, again.output
    assert "up to date" in again.output


def test_status_on_missing_file_exits_3_with_a_message(home):
    result = _invoke(["status", str(home / "nope.epub")], home)
    assert result.exit_code == 3, result.output
    assert "cannot read" in result.output


@need_ffmpeg
def test_status_reports_a_deleted_output(book_path, home):
    """A recorded artifact whose file vanished must not look healthy."""

    import json

    out = home / "book.m4b"
    built = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert built.exit_code == 0, built.output
    out.unlink()

    text = _invoke(["status", str(book_path)], home)
    assert text.exit_code == 0, text.output
    assert "MISSING" in text.output

    payload = json.loads(_invoke(["status", str(book_path), "--json"], home).output)
    assert payload["output"]["missing"] is True

    rebuilt = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert rebuilt.exit_code == 0, rebuilt.output
    assert "up to date" not in rebuilt.output
    assert json.loads(
        _invoke(["status", str(book_path), "--json"], home).output)["output"]["missing"] is False


def test_doctor_low_space_is_advisory(home, monkeypatch):
    """Small free space must warn, not fail doctor: the preflight is authoritative."""

    import shutil as _shutil
    from types import SimpleNamespace

    real = _shutil.disk_usage

    def tiny(path):
        usage = real(path)
        return SimpleNamespace(total=usage.total, used=usage.used, free=100 * 1024 * 1024)

    monkeypatch.setattr("shutil.disk_usage", tiny)
    result = _invoke(["doctor"], home)
    assert result.exit_code == 0, result.output
    assert "WARN" in result.output and "MB free" in result.output
    assert "FAIL" not in result.output


@need_ffmpeg
def test_small_book_runs_with_modest_free_space(book_path, home, monkeypatch):
    """A 100 MB disk satisfies this book; doctor must not veto it at 512 MB."""

    import shutil as _shutil
    from types import SimpleNamespace

    real = _shutil.disk_usage

    def tiny(path):
        usage = real(path)
        return SimpleNamespace(total=usage.total, used=usage.used, free=100 * 1024 * 1024)

    monkeypatch.setattr("shutil.disk_usage", tiny)
    out = home / "small.m4b"
    result = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert result.exit_code == 0, result.output
    assert out.is_file()
    assert "WARN" in result.output


@need_ffmpeg
def test_packaging_space_check_uses_the_output_filesystem(book_path, home, monkeypatch):
    """A cached run still needs output space; running out must exit 5, not 1."""

    from types import SimpleNamespace

    out = home / "cached.m4b"
    first = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert first.exit_code == 0, first.output

    monkeypatch.setattr("shutil.disk_usage",
                        lambda path: SimpleNamespace(total=0, used=0, free=0))
    second = _invoke(
        ["run", str(book_path), "--tts", "fake", "-o", str(home / "other.m4b")], home)
    assert second.exit_code == 5, second.output
    assert "disk space" in second.output


@need_ffmpeg
def test_cached_synthesis_does_not_require_new_flac_space(book_path, home, monkeypatch):
    out = home / "cached-space.m4b"
    first = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert first.exit_code == 0, first.output
    from soundbook import config

    monkeypatch.setattr(config, "cache_dir", lambda: home / "cache")
    monkeypatch.setattr("soundbook.pipeline.cache_dir", lambda: home / "cache")
    monkeypatch.setattr("soundbook.pipeline.check_space",
                        lambda path, pending, total: (_ for _ in ()).throw(
                            AssertionError(f"cached synthesis was charged for {pending} chars"))
                        if pending else None)
    second = _invoke(
        ["run", str(book_path), "--tts", "fake", "-o", str(home / "cached-space-2.m4b")], home)
    assert second.exit_code == 0, second.output


@need_ffmpeg
def test_duplicate_uncached_segments_charge_disk_space_once(book_path, home, monkeypatch):
    from soundbook import config
    from soundbook.db import connect
    from soundbook.pipeline import prepare, synthesize
    from soundbook.tts.base import synth_fingerprint_for
    from soundbook.tts.fake import FakeBackend

    config.ensure_dirs()
    tts = FakeBackend()
    fp = synth_fingerprint_for(tts.info(), tts.config)
    db = connect(config.db_path())
    try:
        prepared = prepare(db, book_path, config.Policies(), write_segments=True,
                           synth_fp=fp)
        rows = db.execute("SELECT text, COUNT(*) AS n FROM segments GROUP BY text").fetchall()
        assert any(row["n"] > 1 for row in rows)
        seen = []
        monkeypatch.setattr("soundbook.pipeline.check_space",
                            lambda path, pending, total: seen.append(pending))
        assert synthesize(db, prepared.book.info.book_id,
                          backend_factory=FakeBackend, synth_fp=fp).failed == []
    finally:
        db.close()
    unique_pending = sum(len(row["text"]) for row in rows)
    assert seen == [unique_pending]
    assert unique_pending < sum(len(row["text"]) * row["n"] for row in rows)


@need_ffmpeg
def test_cached_validation_rejects_zero_samples(home, monkeypatch):
    from soundbook.db import connect
    from soundbook.pipeline import verify_cached_segments

    monkeypatch.setenv("SOUNDBOOK_HOME", str(home / "home"))
    db = connect(home / "state.sqlite")
    db.execute("INSERT INTO books(book_id,title,path,created_at,updated_at) "
               "VALUES('book','title','book.epub',0,0)")
    db.execute("INSERT INTO segments(book_id,chapter_idx,seg_idx,text,text_sha256,audio_key,"
               "synth_fp,status,audio_path,n_samples,updated_at) "
               "VALUES('book',0,0,'text','hash','key','fp','done','zero.flac',0,0)")
    db.commit()
    monkeypatch.setattr("soundbook.pipeline.flac_total_samples", lambda _: 0)
    assert verify_cached_segments(db, "book") == 1
    assert db.execute("SELECT status FROM segments").fetchone()["status"] == "pending"
    db.close()


def test_duplicate_segments_synthesize_once(book_path, home, monkeypatch):
    import threading

    from soundbook import config
    from soundbook.db import connect
    from soundbook.pipeline import prepare, synthesize
    from soundbook.tts.base import synth_fingerprint_for
    from soundbook.tts.fake import FakeBackend

    config.ensure_dirs()
    tts = FakeBackend()
    fp = synth_fingerprint_for(tts.info(), tts.config)
    db = connect(config.db_path())
    calls = []
    lock = threading.Lock()

    class CountingBackend(FakeBackend):
        def synth(self, text):
            with lock:
                calls.append(text)
            return super().synth(text)

    try:
        prepared = prepare(db, book_path, config.Policies(), write_segments=True,
                           synth_fp=fp)
        report = synthesize(db, prepared.book.info.book_id,
                            backend_factory=CountingBackend, synth_fp=fp, jobs=4)
        assert report.failed == []
        assert len(calls) == len(set(calls))
        rows = db.execute("SELECT audio_path FROM segments").fetchall()
        assert all(Path(row["audio_path"]).is_file() for row in rows)
    finally:
        db.close()


def test_odd_length_backend_pcm_is_rejected(book_path, home):
    from soundbook import config
    from soundbook.db import connect
    from soundbook.pipeline import prepare, synthesize
    from soundbook.tts.base import synth_fingerprint_for
    from soundbook.tts.fake import FakeBackend

    config.ensure_dirs()
    tts = FakeBackend()
    fp = synth_fingerprint_for(tts.info(), tts.config)

    class OddBackend(FakeBackend):
        def synth(self, text):
            return b"\0"

    db = connect(config.db_path())
    try:
        prepared = prepare(db, book_path, config.Policies(), write_segments=True,
                           synth_fp=fp)
        report = synthesize(db, prepared.book.info.book_id,
                            backend_factory=OddBackend, synth_fp=fp, max_retries=1)
        assert report.failed
        assert all("odd-length" in reason for _, _, reason in report.failed)
        assert not db.execute(
            "SELECT 1 FROM segments WHERE audio_path IS NOT NULL").fetchone()
    finally:
        db.close()


@need_ffmpeg
def test_non_default_output_sample_rate_keeps_the_timeline_accurate(book_path, home):
    """Segments stay 24 kHz; only the finished M4B is resampled (ADR-025)."""

    from dataclasses import replace

    from soundbook import config
    from soundbook.assemble.concat import build_timeline
    from soundbook.assemble.m4b import verify_output
    from soundbook.config import AudioPolicy, Policies
    from soundbook.db import connect
    from soundbook.pipeline import build_artifact, prepare, synthesize
    from soundbook.tts.base import synth_fingerprint_for
    from soundbook.tts.fake import FakeBackend
    from soundbook.util.audio import ffprobe_duration_ms

    config.ensure_dirs()
    policies = replace(Policies(), audio=AudioPolicy(sample_rate=48_000))
    tts = FakeBackend()
    fp = synth_fingerprint_for(tts.info(), tts.config)
    db = connect(config.db_path())
    try:
        prepared = prepare(db, book_path, policies, write_segments=True, synth_fp=fp)
        assert synthesize(db, prepared.book.info.book_id,
                          backend_factory=FakeBackend, synth_fp=fp).failed == []
        out = home / "resampled.m4b"
        build_artifact(db, prepared.book, policies=policies, output=out,
                       allow_loudnorm=False)
        timeline = build_timeline(db, prepared.book.info.book_id,
                                  str(workdir_for(home)))
    finally:
        db.close()

    assert timeline.sample_rate == 24_000
    assert verify_output(out, timeline.spans) == []
    assert abs(ffprobe_duration_ms(out) - timeline.total_ms) < 150


def workdir_for(home):
    path = home / "home" / "work"
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.mark.parametrize("alias", [False, True], ids=["same-path", "symlink"])
@pytest.mark.parametrize("overwrite", [False, True], ids=["default", "overwrite"])
def test_run_never_overwrites_input_epub(book_path, home, alias, overwrite):
    original = book_path.read_bytes()
    output = home / "alias.epub"
    if alias:
        output.symlink_to(book_path)
    else:
        output = book_path

    args = ["run", str(book_path), "--tts", "fake", "-o", str(output)]
    if overwrite:
        args.append("--overwrite")
    result = _invoke(args, home)

    assert result.exit_code == 3, result.output
    assert "output path must not be the input EPUB" in result.output
    assert book_path.read_bytes() == original
    assert not any((home / "cache").rglob("*"))


def test_output_must_be_m4b(book_path, home):
    result = _invoke(["run", str(book_path), "--tts", "fake", "-o",
                      str(home / "cache.flac")], home)
    assert result.exit_code == 3
    assert "output path must use the .m4b extension" in result.output


@need_ffmpeg
def test_output_owned_by_another_book_requires_overwrite(book_path, home):
    """Two books must never silently write the same output file."""

    from helpers import Chapter, make_epub

    other = make_epub(
        home / "other.epub",
        [Chapter(title=f"另一本第{i + 1}章", paragraphs=[f"另一本正文{i}。"])
         for i in range(3)],
    )
    out = home / "shared.m4b"
    first = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert first.exit_code == 0, first.output

    blocked = _invoke(["run", str(other), "--tts", "fake", "-o", str(out)], home)
    assert blocked.exit_code == 1, blocked.output
    assert "built for another book" in blocked.output

    allowed = _invoke(
        ["run", str(other), "--tts", "fake", "-o", str(out), "--overwrite"], home)
    assert allowed.exit_code == 0, allowed.output
    assert "wrote" in allowed.output


@need_ffmpeg
def test_edited_book_releases_its_old_output_ownership(book_path, home):
    from helpers import Chapter, make_epub

    original = book_path.read_bytes()
    out = home / "shared.m4b"
    first = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert first.exit_code == 0, first.output
    make_epub(book_path, [
        Chapter(f"修订第{i + 1}章", [f"修订后的正文{i}。"]) for i in range(3)
    ])
    edited = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert edited.exit_code == 0, edited.output
    book_path.write_bytes(original)
    restored = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert restored.exit_code == 0, restored.output
    assert out.is_file()


@need_ffmpeg
def test_staged_artifact_hash_failure_preserves_existing_output(book_path, home, monkeypatch):
    from soundbook.assemble import m4b

    out = home / "book.m4b"
    out.write_bytes(b"known-good")
    monkeypatch.setattr(m4b, "sha256_file",
                        lambda _: (_ for _ in ()).throw(OSError("read failed")))
    result = CliRunner().invoke(cli, ["run", str(book_path), "--tts", "fake", "--overwrite",
                                      "-o", str(out)],
                                env={"SOUNDBOOK_HOME": str(home / "home"),
                                     "SOUNDBOOK_CACHE_DIR": str(home / "cache")})
    assert result.exit_code == 1
    assert out.read_bytes() == b"known-good"
    assert not list(home.glob("book.m4b.*.tmp.m4b"))


@need_ffmpeg
def test_same_book_at_renamed_path_releases_artifact(book_path, home):
    from soundbook.db import connect

    out = home / "shared.m4b"
    assert _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home).exit_code == 0
    renamed = home / "renamed.epub"
    book_path.rename(renamed)
    result = _invoke(["run", str(renamed), "--tts", "fake", "-o", str(out)], home)
    assert result.exit_code == 0, result.output
    db = connect(home / "home" / "state.sqlite")
    assert db.execute("SELECT COUNT(*) FROM artifacts WHERE output_path=?",
                      (str(out),)).fetchone()[0] == 1
    db.close()


@need_ffmpeg
def test_failed_rebuild_preserves_previous_output_ownership(book_path, home, monkeypatch):
    from soundbook.db import connect
    original = book_path.read_bytes()
    out = home / "shared.m4b"
    first = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert first.exit_code == 0, first.output
    from helpers import Chapter, make_epub
    make_epub(book_path, [Chapter(f"修订{i}", [f"新正文{i}"]) for i in range(3)])

    def fail_build(*args, **kwargs):
        raise OSError("disk failure")

    monkeypatch.setattr("soundbook.cli.build_artifact", fail_build)
    failed = CliRunner().invoke(cli, ["run", str(book_path), "--tts", "fake", "-o", str(out)],
                                env={"SOUNDBOOK_HOME": str(home / "home"),
                                     "SOUNDBOOK_CACHE_DIR": str(home / "cache")})
    assert failed.exit_code == 1
    db = connect(home / "home" / "state.sqlite")
    count = db.execute("SELECT COUNT(*) FROM artifacts WHERE output_path=?",
                       (str(out),)).fetchone()[0]
    assert count == 1
    db.close()
    book_path.write_bytes(original)
    restored = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert restored.exit_code == 0, restored.output


@need_ffmpeg
def test_run_blocks_while_another_process_writes_the_output(book_path, home):
    """The per-output lock must fail fast instead of interleaving ffmpeg runs."""

    from filelock import FileLock

    from soundbook.config import sha256_text

    out = home / "locked.m4b"
    locks = home / "home" / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    out_lock = FileLock(str(locks / f"out-{sha256_text(str(out.resolve()))[:32]}.lock"))
    out_lock.acquire(timeout=0)
    try:
        result = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    finally:
        out_lock.release()
    assert result.exit_code == 1, result.output
    assert "already writing" in result.output


@need_ffmpeg
def test_legacy_shared_work_files_are_removed_on_run(book_path, home):
    """Pre-0.3.2 scratch files in work/ must not survive a run (ADR-025/026)."""

    work = home / "home" / "work"
    work.mkdir(parents=True, exist_ok=True)
    legacy = [work / "concat.txt", work / "chapters.ffmeta",
              work / "silence-24000-220ms.flac", work / "cover.jpg"]
    for path in legacy:
        path.write_bytes(b"stale")

    result = _invoke(
        ["run", str(book_path), "--tts", "fake", "-o", str(home / "book.m4b")], home)
    assert result.exit_code == 0, result.output
    assert all(not path.exists() for path in legacy)


@need_ffmpeg
def test_truncated_output_is_rebuilt_not_reported_up_to_date(book_path, home):
    out = home / "book.m4b"
    first = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert first.exit_code == 0, first.output
    full_size = out.stat().st_size
    out.write_bytes(out.read_bytes()[: full_size // 2])

    again = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert again.exit_code == 0, again.output
    assert "up to date" not in again.output
    assert out.stat().st_size == full_size


@need_ffmpeg
def test_same_size_output_mutation_is_rebuilt(book_path, home):
    out = home / "book.m4b"
    first = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert first.exit_code == 0, first.output
    original = out.read_bytes()
    changed = bytearray(original)
    changed[len(changed) // 2] ^= 1
    out.write_bytes(changed)
    assert out.stat().st_size == len(original)

    again = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert again.exit_code == 0, again.output
    assert "up to date" not in again.output
    assert out.read_bytes() == original


def test_status_reports_unreadable_output_as_missing(book_path, home, monkeypatch):
    import pathlib

    out = home / "book.m4b"
    built = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert built.exit_code == 0, built.output

    real_is_file = pathlib.Path.is_file

    def deny(self):
        if self.suffix == ".m4b":
            raise PermissionError("synthetic denial")
        return real_is_file(self)

    monkeypatch.setattr(pathlib.Path, "is_file", deny)
    result = _invoke(["status", str(book_path)], home)
    assert result.exit_code == 0, result.output
    assert "MISSING" in result.output


def test_status_reports_directory_output_as_missing(book_path, home):
    out = home / "book.m4b"
    built = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert built.exit_code == 0, built.output
    out.unlink()
    out.mkdir()
    result = _invoke(["status", str(book_path)], home)
    assert result.exit_code == 0, result.output
    assert "MISSING" in result.output


@need_ffmpeg
def test_unowned_existing_output_requires_overwrite(book_path, home):
    """An existing file we never wrote must not be clobbered silently."""

    notes = home / "notes.m4b"
    notes.write_text("重要的个人笔记")

    blocked = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(notes)], home)
    assert blocked.exit_code == 1, blocked.output
    assert "is not recorded as built by" in blocked.output
    assert notes.read_text() == "重要的个人笔记"

    allowed = _invoke(
        ["run", str(book_path), "--tts", "fake", "-o", str(notes), "--overwrite"], home)
    assert allowed.exit_code == 0, allowed.output
    assert "wrote" in allowed.output
    assert notes.read_bytes()[:4] != "重要".encode()[:4]


def test_cover_is_atomically_published(book_path, home, monkeypatch):
    from soundbook.ingest.loader import load_book
    from soundbook.pipeline import write_cover

    monkeypatch.setenv("SOUNDBOOK_HOME", str(home / "home"))
    monkeypatch.setenv("SOUNDBOOK_CACHE_DIR", str(home / "cache"))
    book = replace(load_book(book_path), cover_bytes=b"JPEG test payload",
                   cover_media_type="image/jpeg")
    published = []

    def record(path, data, mode=0o644):
        published.append((Path(path), data))
        return Path(path)

    monkeypatch.setattr("soundbook.pipeline.atomic_write_bytes", record)
    result = write_cover(book, home / "work")
    assert published == [(home / "work" / "cover.jpg", b"JPEG test payload")]
    assert result[0] == str(home / "work" / "cover.jpg")
    (home / "work" / "cover.jpg").write_bytes(b"corrupted cover!!")
    write_cover(book, home / "work")
    assert len(published) == 2


@need_ffmpeg
def test_timeline_verification_timeout_preserves_output(book_path, home, monkeypatch):
    import soundbook.pipeline as pipeline

    monkeypatch.setenv("SOUNDBOOK_HOME", str(home / "home"))
    monkeypatch.setenv("SOUNDBOOK_CACHE_DIR", str(home / "cache"))
    from soundbook.config import Policies, ensure_dirs
    from soundbook.db import connect
    from soundbook.tts.base import synth_fingerprint_for
    from soundbook.tts.fake import FakeBackend

    ensure_dirs()
    db = connect(home / "home" / "state.sqlite")
    try:
        tts = FakeBackend()
        fingerprint = synth_fingerprint_for(tts.info(), tts.config)
        prepared = pipeline.prepare(db, book_path, Policies(), synth_fp=fingerprint)
        assert not pipeline.synthesize(db, prepared.book.info.book_id,
                                      backend_factory=FakeBackend,
                                      synth_fp=fingerprint).failed
        monkeypatch.setattr("soundbook.assemble.m4b.verify_output",
                            lambda *args: (_ for _ in ()).throw(
                                RuntimeError("ffprobe timed out")))
        result = pipeline.build_artifact(db, prepared.book, policies=Policies(),
                                        output=home / "timed.m4b", allow_loudnorm=False)
    finally:
        db.close()
    assert result.warnings == [
        "could not verify chapter timeline: ffprobe timed out"]
    assert (home / "timed.m4b").is_file()


@need_ffmpeg
def test_published_output_without_artifact_record_needs_overwrite(
        book_path, home, monkeypatch):
    """A run that wrote the M4B but failed to record it must be resumable."""

    import soundbook.pipeline as pipeline

    out = home / "book.m4b"

    def fail(*args, **kwargs):
        raise RuntimeError("db failed")

    monkeypatch.setattr(pipeline, "save_artifact", fail)
    broken = CliRunner().invoke(
        cli, ["run", str(book_path), "--tts", "fake", "-o", str(out)],
        env={"SOUNDBOOK_HOME": str(home / "home"),
             "SOUNDBOOK_CACHE_DIR": str(home / "cache")},
        catch_exceptions=True)
    assert broken.exit_code == 1, broken.output
    assert out.is_file()

    monkeypatch.undo()
    blocked = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert blocked.exit_code == 1, blocked.output
    assert "is not recorded as built by" in blocked.output

    allowed = _invoke(
        ["run", str(book_path), "--tts", "fake", "-o", str(out), "--overwrite"], home)
    assert allowed.exit_code == 0, allowed.output
