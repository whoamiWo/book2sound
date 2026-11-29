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
    assert orphan.is_file()

    prune = _invoke(["cache", "prune", "--unused"], home)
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


@need_ffmpeg
def test_cache_prune_without_options_is_an_error(home):
    result = _invoke(["cache", "prune"], home)
    assert result.exit_code == 1, result.output
    assert "nothing to do" in result.output
