from __future__ import annotations

import shutil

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


def _cache_dir(home):
    return home / "cache"


def _make_valid_flac(path, n_samples=2_400):
    from soundbook.util.audio import write_silence_flac

    return write_silence_flac(path, n_samples)


@need_ffmpeg
def test_cache_size_verify_and_prune(book_path, home):
    # Populate the cache with referenced files via a real run.
    out = home / "book.m4b"
    result = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert result.exit_code == 0, result.output
    referenced = set()
    for path in _cache_dir(home).rglob("*.flac"):
        referenced.add(path)
    assert referenced

    # One orphan (unreferenced but valid) and one corrupt file.
    orphan = _make_valid_flac(home / "cache" / "zz" / "orphan.flac")
    corrupt = home / "cache" / "yy" / "corrupt.flac"
    corrupt.parent.mkdir(parents=True, exist_ok=True)
    corrupt.write_bytes(b"not a flac at all")

    size = _invoke(["cache", "size"], home)
    assert size.exit_code == 0, size.output
    assert f"{len(referenced) + 2} files" in size.output

    verify = _invoke(["cache", "verify"], home)
    assert verify.exit_code == 0, verify.output
    assert "1 corrupt" in verify.output

    pruned = _invoke(["cache", "verify", "--prune"], home)
    assert pruned.exit_code == 0, pruned.output
    assert not corrupt.is_file()
    assert not corrupt.parent.exists(), "empty shards must be removed with corrupt FLACs"
    assert orphan.is_file()

    prune = _invoke(["cache", "prune", "--unused", "--allow-shared-cache-prune"], home)
    assert prune.exit_code == 0, prune.output
    assert not orphan.is_file(), "--unused must remove the unreferenced orphan"
    survivors = {p for p in _cache_dir(home).rglob("*.flac")}
    assert survivors == referenced, "--unused must keep every referenced file"


@need_ffmpeg
def test_cache_prune_older_than_and_dry_run(book_path, home):
    out = home / "book.m4b"
    result = _invoke(["run", str(book_path), "--tts", "fake", "-o", str(out)], home)
    assert result.exit_code == 0, result.output
    total = len(list(_cache_dir(home).rglob("*.flac")))
    assert total > 0

    dry = _invoke(["cache", "prune", "--older-than", "0", "--dry-run"], home)
    assert dry.exit_code == 0, dry.output
    assert "would remove" in dry.output
    assert len(list(_cache_dir(home).rglob("*.flac"))) == total, "dry-run must not delete"

    done = _invoke(["cache", "prune", "--older-than", "0"], home)
    assert done.exit_code == 0, done.output
    assert len(list(_cache_dir(home).rglob("*.flac"))) == 0


def test_unused_prune_requires_shared_cache_confirmation(home):
    result = _invoke(["cache", "prune", "--unused"], home)
    assert result.exit_code == 1
    assert "--allow-shared-cache-prune" in result.output
    dry = _invoke(["cache", "prune", "--unused", "--dry-run"], home)
    assert dry.exit_code == 0, dry.output


def test_cache_symlink_is_not_used_or_deleted_as_external_audio(home):
    from soundbook.pipeline import _cached_samples

    outside = home / "outside.flac"
    _make_valid_flac(outside)
    link = home / "cache" / "zz" / "link.flac"
    link.parent.mkdir(parents=True)
    link.symlink_to(outside)
    assert _cached_samples(link) is None
    result = _invoke(["cache", "prune", "--older-than", "0"], home)
    assert result.exit_code == 0, result.output
    assert outside.is_file()
    assert link.is_symlink()


def test_cache_deletion_is_blocked_during_synthesis(home):
    from filelock import FileLock

    locks = home / "home" / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(home / "synthesis.lock"))
    cached = _make_valid_flac(home / "cache" / "zz" / "cached.flac")
    lock.acquire(timeout=0)
    try:
        pruned = _invoke(["cache", "prune", "--older-than", "0"], home)
        verified = _invoke(["cache", "verify", "--prune"], home)
        read_only = _invoke(["cache", "verify"], home)
        dry_run = _invoke(["cache", "prune", "--older-than", "0", "--dry-run"], home)
    finally:
        lock.release()

    for result in (pruned, verified):
        assert result.exit_code == 1, result.output
        assert "while synthesis is running" in result.output
    for result in (read_only, dry_run):
        assert result.exit_code == 0, result.output
    assert cached.is_file()


def test_shared_cache_locks_across_state_directories(home):
    from filelock import FileLock

    lock = FileLock(str(home / "synthesis.lock"))
    lock.acquire(timeout=0)
    try:
        result = _invoke(["cache", "prune", "--older-than", "0"], home)
        assert result.exit_code == 1
        other = home / "other"
        other.mkdir()
        from click.testing import CliRunner

        from soundbook.cli import cli
        result = CliRunner().invoke(
            cli, ["cache", "prune", "--older-than", "0"],
            env={"SOUNDBOOK_HOME": str(other), "SOUNDBOOK_CACHE_DIR": str(home / "cache")},
            catch_exceptions=False)
        assert result.exit_code == 1, result.output
        assert "while synthesis is running" in result.output
    finally:
        lock.release()


def test_prune_work_drops_leftover_directories(home):
    work = home / "home" / "work" / "deadbook"
    work.mkdir(parents=True)
    (work / "concat.txt").write_text("x" * 2000)

    sized = _invoke(["cache", "size"], home)
    assert sized.exit_code == 0, sized.output
    assert "work leftovers: 1 dir(s)" in sized.output

    dry = _invoke(["cache", "prune-work", "--dry-run"], home)
    assert dry.exit_code == 0, dry.output
    assert "would remove 1 work dir(s)" in dry.output
    assert (work / "concat.txt").is_file()

    real = _invoke(["cache", "prune-work"], home)
    assert real.exit_code == 0, real.output
    assert "removed 1 work dir(s)" in real.output
    assert not work.exists()
    assert "work leftovers" not in _invoke(["cache", "size"], home).output


def test_prune_work_is_blocked_during_synthesis(home):
    from filelock import FileLock

    locks = home / "home" / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    work = home / "home" / "work" / "deadbook"
    work.mkdir(parents=True)
    (work / "concat.txt").write_text("x")
    lock = FileLock(str(home / "synthesis.lock"))
    lock.acquire(timeout=0)
    try:
        blocked = _invoke(["cache", "prune-work"], home)
        dry_run = _invoke(["cache", "prune-work", "--dry-run"], home)
    finally:
        lock.release()

    assert blocked.exit_code == 1, blocked.output
    assert "while synthesis is running" in blocked.output
    assert dry_run.exit_code == 0, dry_run.output
    assert work.is_dir()


def test_dangling_cache_symlinks_do_not_break_inspection(home):
    shard = home / "cache" / "zz"
    shard.mkdir(parents=True)
    (shard / "gone.flac").symlink_to(home / "missing.flac")

    result = _invoke(["cache", "size"], home)
    assert result.exit_code == 0, result.output
    assert "0 files" in result.output


def test_prune_work_ignores_symlinked_directories(home):
    work = home / "home" / "work"
    work.mkdir(parents=True)
    outside = home / "outside"
    outside.mkdir()
    (outside / "important.txt").write_text("keep")
    (work / "deadbook").symlink_to(outside, target_is_directory=True)

    dry_run = _invoke(["cache", "prune-work", "--dry-run"], home)
    assert dry_run.exit_code == 0, dry_run.output
    assert "would remove 0" in dry_run.output
    result = _invoke(["cache", "prune-work"], home)
    assert result.exit_code == 0, result.output
    assert "removed 0" in result.output
    assert (outside / "important.txt").read_text() == "keep"
    assert (work / "deadbook").is_symlink()


def test_corrupt_state_database_is_reported_cleanly(home):
    (home / "home").mkdir(parents=True, exist_ok=True)
    (home / "home" / "state.sqlite").write_text("not sqlite")
    for args in (["status", "--json"],
                 ["cache", "prune", "--unused", "--allow-shared-cache-prune"]):
        result = _invoke(args, home)
        assert result.exit_code == 1, result.output
        assert "cannot read state database" in result.output


def test_status_closes_database_when_book_is_unknown(book_path, home, monkeypatch):
    closed = []
    from soundbook import db as db_module

    original = db_module.connect

    class TrackedConnection:
        def __init__(self, connection):
            self.connection = connection

        def close(self):
            closed.append(True)
            self.connection.close()

        def __getattr__(self, name):
            return getattr(self.connection, name)

    def tracked(*args):
        return TrackedConnection(original(*args))

    monkeypatch.setattr("soundbook.cli.connect", tracked)
    result = _invoke(["status", str(book_path)], home)
    assert result.exit_code == 1, result.output
    assert closed


def test_cache_size_tolerates_file_disappearing_after_scan(home, monkeypatch):
    cached = _make_valid_flac(home / "cache" / "zz" / "cached.flac")
    original = type(cached).stat

    def disappearing_stat(self, **kwargs):
        if self == cached:
            raise FileNotFoundError("removed by another process")
        return original(self, **kwargs)

    monkeypatch.setattr(type(cached), "stat", disappearing_stat)
    result = _invoke(["cache", "size"], home)
    assert result.exit_code == 0, result.output
    assert "0 files, 0.00 GB" in result.output


def test_cache_prune_reports_corrupt_database(home):
    (home / "home").mkdir(parents=True)
    (home / "home" / "state.sqlite").write_text("not sqlite")
    result = _invoke(["cache", "prune", "--unused", "--allow-shared-cache-prune"], home)
    assert result.exit_code == 1, result.output
    assert "cannot read state database" in result.output


def test_cache_prune_reports_deletion_failure(home, monkeypatch):
    cached = _make_valid_flac(home / "cache" / "zz" / "cached.flac")

    def deny_unlink(self):
        raise PermissionError("synthetic denial")

    monkeypatch.setattr("pathlib.Path.unlink", deny_unlink)
    result = _invoke(["cache", "prune", "--older-than", "0"], home)
    assert result.exit_code == 1, result.output
    assert "removed 0 file(s)" in result.output
    assert "could not delete" in result.output
    assert cached.is_file()


def test_cache_verify_does_not_delete_when_decoder_times_out(home, monkeypatch):
    cached = _make_valid_flac(home / "cache" / "zz" / "cached.flac")

    def timeout(*args, **kwargs):
        raise RuntimeError("command timed out")

    monkeypatch.setattr("soundbook.util.audio.run", timeout)
    result = _invoke(["cache", "verify", "--prune"], home)
    assert result.exit_code == 1
    assert cached.is_file()


def test_cache_verify_prune_deletes_unreadable_flac(home, monkeypatch):
    cached = _make_valid_flac(home / "cache" / "zz" / "cached.flac")
    monkeypatch.setattr(
        "soundbook.util.audio.flac_format",
        lambda path: (_ for _ in ()).throw(PermissionError("denied")))
    result = _invoke(["cache", "verify", "--prune"], home)
    assert result.exit_code == 0, result.output
    assert "1 unreadable" in result.output
    assert "could not read" in result.output
    assert "deleted 1 unreadable/corrupt file(s)" in result.output
    assert not cached.exists()
    assert not cached.parent.exists()


def test_cache_prune_without_options_is_an_error(home):
    result = _invoke(["cache", "prune"], home)
    assert result.exit_code == 1, result.output
    assert "nothing to do" in result.output


def test_cache_prune_rejects_negative_older_than(home):
    cached = _make_valid_flac(home / "cache" / "zz" / "cached.flac")

    result = _invoke(["cache", "prune", "--older-than", "-5"], home)
    assert result.exit_code == 1, result.output
    assert "--older-than must be 0 or more" in result.output
    assert cached.is_file()
