"""``epub2m4b`` command line (spec §11).

Exit codes: 0 success · 1 general error · 2 failed/incomplete segments ·
3 input unusable · 4 TTS unavailable · 5 insufficient disk · 130 interrupted.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import sqlite3
import time
from dataclasses import replace
from pathlib import Path

import click
from filelock import FileLock, Timeout

from soundbook import DIST_NAME, PIPELINE_VERSION, __version__, config
from soundbook.assemble.m4b import metadata_digest
from soundbook.config import (
    AudioPolicy,
    Policies,
    SegmentPolicy,
    TTSConfig,
    sha256_text,
    text_fingerprint,
)
from soundbook.db import (
    connect,
    done_segments,
    failed_segments,
    get_artifact,
    get_chapters,
    segment_counts,
    set_book_meta,
)
from soundbook.ingest.loader import UnusableBook, book_id_from_path
from soundbook.pipeline import (
    all_done,
    build_artifact,
    content_signature,
    prepare,
    synthesize,
    verify_cached_segments,
)
from soundbook.tts.base import synth_fingerprint_for
from soundbook.util.disk import InsufficientSpace
from soundbook.util.hashing import sha256_file

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_SEGMENTS = 2
EXIT_INPUT = 3
EXIT_TTS = 4
EXIT_DISK = 5


def _policies(bitrate: str | None, loudnorm: bool, speak_titles: bool) -> Policies:
    audio = AudioPolicy(loudnorm=loudnorm)
    if bitrate:
        audio = replace(audio, bitrate=bitrate)
    return Policies(audio=audio, segment=SegmentPolicy(speak_titles=speak_titles))


def _fail(message: str, code: int) -> None:
    click.echo(f"{DIST_NAME}: {message}", err=True)
    raise SystemExit(code)


def _acquire_lock(lock: FileLock, message: str) -> None:
    try:
        lock.acquire(timeout=0)
    except Timeout:
        _fail(message, EXIT_ERROR)


def _synthesis_lock() -> FileLock:
    """Mutual exclusion must follow a shared cache, not each state directory."""
    return FileLock(str(config.cache_dir().parent / "synthesis.lock"))


def _format_duration(seconds: float) -> str:
    """``1h02m`` / ``3m40s`` / ``45s`` for progress ETAs."""

    total = max(0, int(round(seconds)))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def _artifact_is_fresh(artifact, sig: str, policies: Policies,
                       cover_sha256: str | None, *, metadata_sig: str | None = None,
                       file_size: int | None = None,
                       file_sha256: str | None = None) -> bool:
    """True when the existing M4B was built with exactly these options."""

    if artifact is None:
        return False
    try:
        opts = json.loads(artifact["build_opts"])
    except (json.JSONDecodeError, TypeError):
        return False
    if not isinstance(opts, dict):
        return False
    audio = policies.audio
    return (
        opts.get("content_sig") == sig
        and opts.get("bitrate") == audio.bitrate
        and opts.get("sample_rate") == audio.sample_rate
        and opts.get("channels") == audio.channels
        and opts.get("language") == audio.language
        and opts.get("faststart") == audio.faststart
        and opts.get("aac_profile") == audio.aac_profile
        and opts.get("loudnorm") == audio.loudnorm
        and opts.get("loudnorm_i") == audio.loudnorm_i
        and opts.get("loudnorm_tp") == audio.loudnorm_tp
        and opts.get("loudnorm_lra") == audio.loudnorm_lra
        and opts.get("cover_sha256") == cover_sha256
        and opts.get("output_size") is not None
        and opts.get("output_size") == file_size
        and opts.get("output_sha256") is not None
        and opts.get("output_sha256") == file_sha256
        and (metadata_sig is None or opts.get("metadata_digest") == metadata_sig)
    )


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, prog_name=DIST_NAME)
def cli() -> None:
    """Turn a Chinese EPUB into a chaptered M4B audiobook."""


# --------------------------------------------------------------------------
# doctor
# --------------------------------------------------------------------------


def _doctor_report() -> tuple[list[str], list[str], list[str]]:
    ok: list[str] = []
    warn: list[str] = []
    bad: list[str] = []
    for tool in ("ffmpeg", "ffprobe"):
        path = shutil.which(tool)
        if not path:
            bad.append(f"{tool}: not found on PATH")
            continue
        try:
            from soundbook.util.process import run

            version = run([tool, "-version"]).stdout_text.splitlines()[0]
            ok.append(f"{tool}: {version}")
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{tool}: found at {path} but not runnable ({exc})")

    home = config.home_dir()
    try:
        home.mkdir(parents=True, exist_ok=True)
        probe = home / ".write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        ok.append(f"home: {home} writable")
    except OSError as exc:
        bad.append(f"home: {home} not writable ({exc})")

    cache = config.cache_dir()
    try:
        cache.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(cache).free
        ok.append(f"cache: {cache} ({free / 1e9:.1f} GB free)")
        if free < 512 * 1024 * 1024:
            # Advisory only: the precise per-book preflight (exit code 5) is
            # the authority; a small book fits in far less than 512 MB.
            warn.append(f"cache: only {free / 1e6:.0f} MB free; large books may "
                        "not fit — the precise disk preflight decides before synthesis")
    except OSError as exc:
        bad.append(f"cache: {cache} unavailable ({exc})")

    try:
        import epubx  # noqa: F401
        import lxml  # noqa: F401

        ok.append(f"epubx: {epubx.__version__}")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"epubx: import failed ({exc})")
    return ok, warn, bad


@cli.command()
@click.option("--tts", type=click.Choice(["fake", "openai", "kokoro"]),
              help="Also check the selected TTS backend's local dependencies.")
def doctor(tts: str | None) -> None:
    """Check ffmpeg, writable home and free space. Never writes the database."""

    ok, warn, bad = _doctor_report()
    if tts == "kokoro":
        import importlib.util

        missing = [name for name in ("numpy", "kokoro")
                   if importlib.util.find_spec(name) is None]
        if missing:
            bad.append(f"kokoro: missing {', '.join(missing)}; "
                       f"install {DIST_NAME}[kokoro]")
        else:
            ok.append("kokoro: dependencies available (model is loaded on first synthesis)")
    elif tts == "openai":
        from soundbook.tts.openai_compat import OpenAICompatBackend

        backend = OpenAICompatBackend(config.tts_config("openai"))
        ok.append(f"openai_compat: configured for {backend._url} (not contacted)")
    elif tts == "fake":
        ok.append("fake: available")
    for line in ok:
        click.echo(f"  ok   {line}")
    for line in warn:
        click.echo(f"  WARN {line}")
    for line in bad:
        click.echo(f"  FAIL {line}", err=True)
    if bad:
        raise SystemExit(EXIT_ERROR)
    click.echo(f"{DIST_NAME} {__version__} (pipeline {PIPELINE_VERSION}) looks usable")


# --------------------------------------------------------------------------
# inspect
# --------------------------------------------------------------------------


@cli.command()
@click.argument("book", type=click.Path(dir_okay=False))
@click.option("--json", "as_json", is_flag=True, help="machine-readable output")
@click.option("--include-front-matter", is_flag=True,
              help="count skippable front/back matter as chapters")
def inspect(book: str, as_json: bool, include_front_matter: bool) -> None:
    """Parse a book, choose a chaptering strategy and record it. No synthesis."""

    config.ensure_dirs()
    policies = Policies()
    db = _open_db()
    lock = None
    try:
        lock = FileLock(str(config.locks_dir() / f"{book_id_from_path(book)}.lock"))
        _acquire_lock(lock, f"another {DIST_NAME} process is already working on this book")
        prepared = prepare(db, book, policies,
                           include_skippable=include_front_matter,
                           write_segments=False)
    except UnusableBook as exc:
        _fail(f"cannot use {book}: {exc}", EXIT_INPUT)
        return
    finally:
        if lock is not None and lock.is_locked:
            lock.release()
        db.close()

    info = prepared.book.info
    chapters = prepared.chapters
    skippable = sum(1 for c in chapters if c.draft.skippable)
    payload = {
        "book_id": info.book_id,
        "path": info.path,
        "title": info.title,
        "language": info.language,
        "author": info.author,
        "publisher": info.publisher,
        "date": info.date,
        "description": info.description,
        "n_spine": info.n_spine,
        "n_toc": info.n_toc,
        "strategy": prepared.strategy,
        "n_chapters": len(chapters),
        "skippable_chapters": skippable,
        "total_chars": sum(c.draft.char_count for c in chapters),
        "n_segments": prepared.n_segments,
        "text_fingerprint": text_fingerprint(policies),
        "obfuscated_fonts": list(info.obfuscated_fonts),
        "cover_sha256": info.cover_sha256,
        "warnings": list(prepared.book.warnings),
        "chapters": [
            {
                "idx": c.draft.idx,
                "title": c.draft.title,
                "chars": c.draft.char_count,
                "segments": len(c.segments),
                "skippable": c.draft.skippable,
                "start_key": c.draft.start_key,
                "end_key": c.draft.end_key,
                "rejected": [r.as_dict() for r in c.draft.rejected],
                "warnings": c.warnings,
            }
            for c in chapters
        ],
    }
    if as_json:
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    click.echo(f"{info.title}  ({info.language or 'unknown language'})")
    click.echo(f"  book_id     {info.book_id[:16]}…")
    click.echo(f"  spine       {info.n_spine} documents, {info.n_toc} toc entries")
    if info.author or info.publisher or info.date:
        bits = [b for b in (info.author, info.publisher, info.date) if b]
        click.echo(f"  metadata    {' · '.join(bits)}")
    click.echo(f"  strategy    {prepared.strategy}")
    click.echo(f"  chapters    {len(chapters)} ({skippable} skippable), "
               f"{payload['total_chars']} chars")
    click.echo(f"  segments    {payload['n_segments']} (estimated)")
    if info.obfuscated_fonts:
        click.echo(f"  note        {len(info.obfuscated_fonts)} obfuscated font(s); text readable")
    if info.cover_sha256:
        click.echo(f"  cover       {info.cover_sha256[:16]}…")
    # anchor_* records are degraded cuts, not a vetoed strategy: report separately.
    for warning in prepared.book.warnings:
        click.echo(f"  warning     {warning}", err=True)
    rejected = {r.reason for c in chapters for r in c.draft.rejected
                if not r.reason.startswith("anchor_")}
    if rejected:
        click.echo(f"  rejected    {', '.join(sorted(rejected))}")
    chapter_warnings = [(c.draft.idx, w) for c in chapters for w in c.warnings]
    if chapter_warnings:
        click.echo(f"  warnings    {len(chapter_warnings)}")
        for idx, text in chapter_warnings[:5]:
            click.echo(f"    [{idx:>3}] {text}")
        if len(chapter_warnings) > 5:
            click.echo(f"    … {len(chapter_warnings) - 5} more")
    for c in chapters[:5]:
        click.echo(f"    [{c.draft.idx:>3}] {c.draft.title[:40]:<40} "
                   f"{c.draft.char_count:>7} chars  {len(c.segments):>4} segs")
    if len(chapters) > 5:
        click.echo(f"    … {len(chapters) - 5} more")


# --------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------


def _open_db():
    try:
        return connect(config.db_path())
    except sqlite3.DatabaseError as exc:
        _fail(f"cannot read state database: {exc}", EXIT_ERROR)


def _path_missing(path: str | Path) -> bool:
    try:
        return not Path(path).is_file()
    except OSError:
        return True


@cli.command()
@click.argument("book", required=False, type=click.Path(dir_okay=False))
@click.option("--json", "as_json", is_flag=True, help="machine-readable output")
def status(book: str | None, as_json: bool) -> None:
    """Show the state of one book, or of the whole library."""

    config.ensure_dirs()
    db = _open_db()
    if as_json:
        try:
            payload = _status_payload(db, book)
        except UnusableBook as exc:
            _fail(f"cannot use {book}: {exc}", EXIT_INPUT)
            return
        except sqlite3.DatabaseError as exc:
            _fail(f"cannot read state database: {exc}", EXIT_ERROR)
            return
        finally:
            db.close()
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    try:
        if book:
            from soundbook.util.hashing import sha256_file

            try:
                book_id = sha256_file(Path(book).expanduser())
            except OSError as exc:
                _fail(f"cannot read {book}: {exc}", EXIT_INPUT)
            row = db.execute("SELECT * FROM books WHERE book_id=?", (book_id,)).fetchone()
            if row is None:
                _fail(f"not in the database yet: {book}", EXIT_ERROR)
            counts = segment_counts(db, book_id)
            click.echo(f"{row['title']}  [{row['status']}]  {row['n_chapters']} chapters  "
                       f"strategy={row['strategy']}")
            click.echo("  segments: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
            artifact = get_artifact(db, book_id)
            if artifact:
                click.echo(f"  output:   {artifact['output_path']} "
                           f"({artifact['duration_ms'] / 1000 / 60:.1f} min, "
                           f"{artifact['chapter_count']} chapters)")
                if _path_missing(artifact["output_path"]):
                    click.echo("  MISSING:  the output file was deleted; rerun to rebuild it",
                               err=True)
            chapters = get_chapters(db, book_id)
            if chapters:
                chars = sum(c["char_count"] for c in chapters)
                duration = (artifact["duration_ms"] / 1000) if artifact else 0
                click.echo(f"  chars:    {chars}")
                if duration > 0:
                    click.echo(f"  chars/s:  {chars / duration:.1f}")
            failed = failed_segments(db, book_id)
            for row_seg in failed[:10]:
                click.echo(f"  FAILED c{row_seg['chapter_idx']} #{row_seg['seg_idx']}: "
                           f"{row_seg['error']}", err=True)
            return

        rows = db.execute("SELECT * FROM books ORDER BY updated_at DESC").fetchall()
        if not rows:
            click.echo("no books yet — run `epub2m4b inspect <book.epub>`")
            return
        for row in rows:
            counts = segment_counts(db, row["book_id"])
            total = sum(counts.values())
            done = counts.get("done", 0)
            click.echo(f"{row['book_id'][:12]}  {row['status']:<8} {done}/{total:<6} "
                       f"{row['n_chapters']:>4} ch  {row['title'][:40]}")
    except sqlite3.DatabaseError as exc:
        _fail(f"cannot read state database: {exc}", EXIT_ERROR)
    finally:
        db.close()


def _status_payload(db, book: str | None) -> dict:
    """Structured status, shared by ``status --json`` and future callers."""

    def one(row) -> dict:
        book_id = row["book_id"]
        counts = segment_counts(db, book_id)
        artifact = get_artifact(db, book_id)
        chapters = get_chapters(db, book_id)
        chars = sum(c["char_count"] for c in chapters)
        payload: dict = {
            "book_id": book_id,
            "title": row["title"],
            "status": row["status"],
            "strategy": row["strategy"],
            "n_chapters": row["n_chapters"],
            "chars": chars,
            "segments": dict(sorted(counts.items())),
            "segments_total": sum(counts.values()),
            "output": None,
            "failed": [
                {"chapter_idx": seg["chapter_idx"], "seg_idx": seg["seg_idx"],
                 "error": seg["error"]}
                for seg in failed_segments(db, book_id)
            ],
        }
        if artifact is not None:
            payload["output"] = {
                "path": artifact["output_path"],
                "duration_ms": artifact["duration_ms"],
                "chapter_count": artifact["chapter_count"],
                "created_at": artifact["created_at"],
                "missing": _path_missing(artifact["output_path"]),
            }
        return payload

    if book:
        from soundbook.util.hashing import sha256_file

        try:
            book_id = sha256_file(Path(book).expanduser())
        except OSError as exc:
            _fail(f"cannot read {book}: {exc}", EXIT_INPUT)
        row = db.execute("SELECT * FROM books WHERE book_id=?", (book_id,)).fetchone()
        if row is None:
            _fail(f"not in the database yet: {book}", EXIT_ERROR)
        return one(row)
    rows = db.execute("SELECT * FROM books ORDER BY updated_at DESC").fetchall()
    return {"books": [one(row) for row in rows]}


# --------------------------------------------------------------------------
# cache
# --------------------------------------------------------------------------


def _cache_files() -> list[Path]:
    root = config.cache_dir()
    if not root.is_dir():
        return []
    files: list[Path] = []
    for path in root.glob("??/*.flac"):
        try:
            if path.is_file() and not path.is_symlink():
                files.append(path)
        except OSError:
            continue
    return sorted(files)


@cli.group()
def cache() -> None:
    """Inspect and prune the content-addressed audio cache."""


@cache.command("size")
def cache_size() -> None:
    """Show how much space the FLAC cache uses."""

    config.ensure_dirs()
    stats = []
    for path in _cache_files():
        try:
            stats.append(path.stat())
        except OSError:
            continue
    total = sum(stat.st_size for stat in stats)
    click.echo(f"{config.cache_dir()}")
    click.echo(f"  {len(stats)} files, {total / 1e9:.2f} GB")
    if stats:
        oldest = min(stat.st_mtime for stat in stats)
        click.echo(f"  oldest: {time.strftime('%Y-%m-%d', time.localtime(oldest))}")
    work_dirs, work_bytes = _work_leftovers()
    if work_dirs:
        click.echo(f"work leftovers: {len(work_dirs)} dir(s), {_human_size(work_bytes)} "
                   f"(`{DIST_NAME} cache prune-work` drops them)")


def _human_size(n: int) -> str:
    if n >= 1e9:
        return f"{n / 1e9:.2f} GB"
    if n >= 1e6:
        return f"{n / 1e6:.1f} MB"
    return f"{n / 1024:.0f} KB"


def _dir_size(path: Path) -> int:
    total = 0
    for child in path.rglob("*"):
        try:
            total += child.stat().st_size
        except OSError:
            continue
    return total


def _work_leftovers() -> tuple[list[Path], int]:
    root = config.work_dir()
    if not root.is_dir():
        return [], 0
    dirs = [path for path in root.iterdir() if path.is_dir() and not path.is_symlink()]
    return dirs, sum(_dir_size(path) for path in dirs)


@cache.command("prune")
@click.option("--older-than", "days", type=int, default=None,
              help="also remove files older than DAYS")
@click.option("--unused", is_flag=True,
              help="remove files no segment row in this home's database references")
@click.option("--allow-shared-cache-prune", is_flag=True,
              help="confirm that no other soundbook home references this cache")
@click.option("--dry-run", is_flag=True, help="report without deleting")
def cache_prune(days: int | None, unused: bool, dry_run: bool,
                allow_shared_cache_prune: bool) -> None:
    """Delete cached FLACs by age and/or because nothing references them."""

    config.ensure_dirs()
    if days is None and not unused:
        _fail("nothing to do: pass --older-than DAYS and/or --unused", EXIT_ERROR)
    if days is not None and days < 0:
        _fail(f"--older-than must be 0 or more, got {days}", EXIT_ERROR)
    if unused and not dry_run and not allow_shared_cache_prune:
        _fail("--unused can delete files used by another home sharing this cache; "
              "pass --allow-shared-cache-prune only if no other home uses it", EXIT_ERROR)
    if not dry_run:
        lock = _synthesis_lock()
        _acquire_lock(lock, "cannot prune the cache while synthesis is running")
    referenced: set[str] = set()
    try:
        if unused:
            db = _open_db()
            try:
                referenced = {
                    row["audio_path"]
                    for row in db.execute(
                        "SELECT audio_path FROM segments WHERE audio_path IS NOT NULL")
                }
            finally:
                db.close()
        cutoff = time.time() - days * 86400 if days is not None else None
        removed = 0
        freed = 0
        failed = 0
        for path in _cache_files():
            try:
                stat = path.stat()
            except OSError:
                continue
            if cutoff is not None and stat.st_mtime >= cutoff:
                continue
            if unused and str(path) in referenced:
                continue
            if dry_run:
                removed += 1
                freed += stat.st_size
                continue
            try:
                path.unlink()
            except OSError as exc:
                failed += 1
                click.echo(f"could not delete {path}: {exc}", err=True)
                continue
            removed += 1
            freed += stat.st_size
        if not dry_run:
            # Drop emptied two-char shard directories.
            for shard in config.cache_dir().glob("??"):
                try:
                    shard.rmdir()
                except OSError:
                    pass
        verb = "would remove" if dry_run else "removed"
        click.echo(f"{verb} {removed} file(s), freeing {freed / 1e6:.1f} MB")
        if unused:
            click.echo("note: --unused only knows this home's state.sqlite; a cache shared "
                       "with another SOUNDBOOK_HOME may still hold its references", err=True)
        if failed:
            _fail(f"could not delete {failed} cached file(s)", EXIT_ERROR)
    finally:
        if not dry_run:
            lock.release()


@cache.command("prune-work")
@click.option("--dry-run", is_flag=True, help="report without deleting")
def cache_prune_work(dry_run: bool) -> None:
    """Delete leftover per-book packaging directories under work/."""

    config.ensure_dirs()
    lock = None
    if not dry_run:
        lock = _synthesis_lock()
        _acquire_lock(lock, "cannot clean work dirs while synthesis is running")
    removed = 0
    freed = 0
    failed = 0
    try:
        dirs, _ = _work_leftovers()
        for path in dirs:
            size = _dir_size(path)
            if not dry_run:
                try:
                    shutil.rmtree(path)
                except OSError as exc:
                    failed += 1
                    click.echo(f"could not delete {path}: {exc}", err=True)
                    continue
            removed += 1
            freed += size
    finally:
        if lock is not None and lock.is_locked:
            lock.release()
    verb = "would remove" if dry_run else "removed"
    click.echo(f"{verb} {removed} work dir(s), freeing {_human_size(freed)}")
    if failed:
        _fail(f"could not delete {failed} work dir(s)", EXIT_ERROR)


@cache.command("verify")
@click.option("--prune", is_flag=True, help="delete corrupt/unreadable FLAC files")
def cache_verify(prune: bool) -> None:
    """Check cached FLACs; optionally delete corrupt or unreadable ones."""

    config.ensure_dirs()
    from soundbook.util.audio import AudioError, validate_flac

    files = _cache_files()
    if prune:
        lock = _synthesis_lock()
        _acquire_lock(lock, "cannot prune the cache while synthesis is running")
    try:
        corrupt: list[Path] = []
        unreadable: list[Path] = []
        for path in files:
            try:
                samples = validate_flac(path, sample_rate=24_000, channels=1)
            except OSError as exc:
                unreadable.append(path)
                click.echo(f"could not read {path}: {exc}", err=True)
                continue
            except AudioError:
                samples = None
            except RuntimeError as exc:
                _fail(f"cannot verify cache: {exc}", EXIT_ERROR)
            if not samples:
                corrupt.append(path)
        click.echo(f"{len(files)} file(s) scanned, {len(corrupt)} corrupt, "
                   f"{len(unreadable)} unreadable")
        for path in corrupt[:20]:
            click.echo(f"  {path}", err=True)
        if len(corrupt) > 20:
            click.echo(f"  … {len(corrupt) - 20} more", err=True)
        if prune:
            deleted = 0
            failed = 0
            for path in corrupt + unreadable:
                try:
                    path.unlink()
                    deleted += 1
                except OSError as exc:
                    failed += 1
                    click.echo(f"could not delete {path}: {exc}", err=True)
            click.echo(f"deleted {deleted} unreadable/corrupt file(s)")
            for shard in config.cache_dir().glob("??"):
                try:
                    shard.rmdir()
                except OSError:
                    pass
            if failed:
                _fail(f"could not delete {failed} corrupt file(s)", EXIT_ERROR)
    finally:
        if prune:
            lock.release()


# --------------------------------------------------------------------------
# voices
# --------------------------------------------------------------------------


@cli.command()
@click.option("--lang", "lang_code", default=None,
              help="filter by language code: z, a, b, j, e, f, h, i, p")
@click.option("--json", "as_json", is_flag=True, help="machine-readable output")
def voices(lang_code: str | None, as_json: bool) -> None:
    """List the known Kokoro voices (no model download required)."""

    from soundbook.tts.voices import ALL_VOICES, DEFAULT_ZH_VOICE, voices_for_lang

    selected = voices_for_lang(lang_code) if lang_code else ALL_VOICES
    if not selected:
        _fail(f"unknown language code: {lang_code}", EXIT_ERROR)
        return
    if as_json:
        click.echo(json.dumps(
            {
                "default_zh_voice": DEFAULT_ZH_VOICE,
                "voices": [
                    {"id": v.id, "lang_code": v.lang_code,
                     "language": v.language, "gender": v.gender}
                    for v in selected
                ],
            },
            ensure_ascii=False, indent=2,
        ))
        return
    click.echo(f"default Chinese voice: {DEFAULT_ZH_VOICE}")
    for v in selected:
        click.echo(f"  {v.id:<14} {v.lang_code}  {v.language}  {v.gender}")


# --------------------------------------------------------------------------
# run
# --------------------------------------------------------------------------


_LEGACY_WORK_PATTERNS = ("concat.txt", "chapters.ffmeta", "cover.*", "silence-*.flac")


def _cleanup_legacy_work_files() -> None:
    """Remove pre-0.3.2 scratch files from the shared work/ root (ADR-025/026)."""

    work = config.work_dir()
    for pattern in _LEGACY_WORK_PATTERNS:
        for path in work.glob(pattern):
            try:
                if path.is_file() or path.is_symlink():
                    path.unlink()
            except OSError:
                pass


def _validate_run_options(rate: float, jobs: int, max_retries: int,
                         bitrate: str | None = None) -> None:
    if not math.isfinite(rate) or rate <= 0:
        _fail(f"--rate must be positive, got {rate}", EXIT_ERROR)
    if jobs < 1 or jobs > 128:
        _fail(f"--jobs must be between 1 and 128, got {jobs}", EXIT_ERROR)
    if max_retries < 1 or max_retries > 1000:
        _fail(f"--max-retries must be between 1 and 1000, got {max_retries}", EXIT_ERROR)
    if bitrate is not None and not _valid_bitrate(bitrate):
        _fail(f"--bitrate must be a positive AAC bitrate such as 64k or 1.5M, "
              f"got {bitrate}", EXIT_ERROR)


def _valid_bitrate(value: str) -> bool:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([kKmM]?)", value.strip())
    if match is None:
        return False
    number = float(match.group(1))
    scale = {"": 1, "k": 1_000, "m": 1_000_000}[match.group(2).lower()]
    return 0 < number * scale <= 2**63 - 1


@cli.command()
@click.argument("book", type=click.Path(dir_okay=False))
@click.option("--out", "-o", type=click.Path(dir_okay=False), help="output .m4b path")
@click.option("--tts", "tts_name", default="fake",
              type=click.Choice(["fake", "kokoro", "openai_compat"]))
@click.option("--voice", default=None, help="voice id (engine specific)")
@click.option("--rate", default=1.0, type=float, help="speaking rate multiplier")
@click.option("--jobs", default=1, type=int, help="parallel synthesis workers")
@click.option("--max-retries", default=3, type=int)
@click.option("--endpoint", default=None, help="base URL for openai_compat")
@click.option("--bitrate", default=None, help="AAC bitrate, e.g. 64k")
@click.option("--no-loudnorm", is_flag=True, help="skip two-pass loudnorm")
@click.option("--no-speak-titles", is_flag=True, help="do not narrate chapter titles")
@click.option("--include-front-matter", is_flag=True,
              help="also narrate chapters classified as front/back matter")
@click.option("--allow-incomplete", is_flag=True,
              help="package what finished, still exit 2")
@click.option("--overwrite", is_flag=True,
              help="replace an output file that was built for another book")
def run(book: str, out: str | None, tts_name: str, voice: str | None, rate: float,
        jobs: int, max_retries: int, endpoint: str | None, bitrate: str | None,
        no_loudnorm: bool, no_speak_titles: bool, include_front_matter: bool,
        allow_incomplete: bool, overwrite: bool) -> None:
    """Synthesize and package a book. Resumable: rerunning does only new work."""

    config.ensure_dirs()
    ok, warn, bad = _doctor_report()
    if bad:
        for line in bad:
            click.echo(f"FAIL {line}", err=True)
        raise SystemExit(EXIT_ERROR)
    for line in warn:
        click.echo(f"WARN {line}", err=True)
    _validate_run_options(rate, jobs, max_retries, bitrate)

    policies = _policies(bitrate, not no_loudnorm, not no_speak_titles)
    tts_config = TTSConfig(backend=tts_name, voice=voice, rate=rate, jobs=jobs,
                           max_retries=max_retries, endpoint=endpoint)
    book_path = Path(book).expanduser()
    output = (Path(out).expanduser() if out
              else Path.cwd() / f"{book_path.stem}.m4b").resolve()
    if output == book_path.resolve():
        _fail("output path must not be the input EPUB", EXIT_INPUT)
    if output.suffix.lower() != ".m4b":
        _fail("output path must use the .m4b extension", EXIT_INPUT)
    book_id = None
    lock = None
    synthesis_lock = _synthesis_lock()
    db = _open_db()

    try:
        from soundbook.tts.base import make_backend

        try:
            backend = make_backend(tts_name, tts_config)
            info = backend.info()
        except Exception as exc:  # noqa: BLE001
            _fail(f"TTS backend {tts_name} unavailable: {exc}", EXIT_TTS)
            return
        synth_fp = synth_fingerprint_for(info, tts_config)

        # Take the book lock before touching the database: prepare() rewrites
        # chapters/segments, so two processes must never parse concurrently.
        book_id = book_id_from_path(book_path)
        lock = FileLock(str(config.locks_dir() / f"{book_id}.lock"))
        try:
            lock.acquire(timeout=0)
        except Timeout:
            _fail(f"another {DIST_NAME} process is already working on this book "
                  f"(lock: {lock.lock_file})", EXIT_ERROR)
            return
        _acquire_lock(synthesis_lock, "another synthesis or cache prune is already running")
        if output.exists() and not overwrite:
            known = db.execute("SELECT 1 FROM artifacts WHERE output_path=?",
                               (str(output),)).fetchone()
            if known is None:
                _fail(f"{output} already exists and is not recorded as built by "
                      f"{DIST_NAME}; pass --overwrite to replace it", EXIT_ERROR)
        _cleanup_legacy_work_files()

        prepared = prepare(db, book_path, policies,
                           include_skippable=include_front_matter,
                           write_segments=True, synth_fp=synth_fp)
        if book_id != prepared.book.info.book_id:
            _fail("the EPUB changed while it was being read; rerun", EXIT_ERROR)
            return
        for warning in prepared.book.warnings:
            click.echo(f"warning: {warning}", err=True)
        for plan in prepared.chapters:
            for text in plan.warnings:
                if text.startswith("anchor_"):
                    click.echo(f"warning: chapter {plan.draft.idx}: {text}", err=True)

        reset = verify_cached_segments(db, book_id)
        if reset:
            click.echo(f"cache: {reset} segment(s) lost their audio, resynthesizing")

        started = time.monotonic()

        def progress(done: int, total: int) -> None:
            if done == total or done % 25 == 0:
                elapsed = time.monotonic() - started
                line = f"  synth {done}/{total}"
                if done and elapsed > 0:
                    rate = done / elapsed
                    line += f"  {rate:.1f} seg/s"
                    if done < total:
                        remaining = (total - done) / rate
                        line += f"  eta {_format_duration(remaining)}"
                click.echo(line, err=True)

        report = synthesize(
            db, book_id,
            backend_factory=lambda: make_backend(tts_name, tts_config),
            synth_fp=synth_fp,
            jobs=jobs,
            max_retries=max_retries,
            progress=progress,
        )
        if report.total:
            click.echo(f"synth: {report.done - report.cached} new, "
                       f"{report.cached} cached, {len(report.failed)} failed",
                       err=True)
        if report.failed:
            click.echo(f"{len(report.failed)} segment(s) failed:", err=True)
            for chapter_idx, seg_idx, error in report.failed[:10]:
                click.echo(f"  c{chapter_idx} #{seg_idx}: {error}", err=True)
            if not allow_incomplete:
                set_book_meta(db, book_id, status="failed")
                db.commit()
                raise SystemExit(EXIT_SEGMENTS)

        incomplete = not all_done(db, book_id)
        if incomplete and not allow_incomplete:
            click.echo("book is incomplete; rerun to resume or pass --allow-incomplete",
                       err=True)
            raise SystemExit(EXIT_SEGMENTS)
        if incomplete and not done_segments(db, book_id):
            click.echo("nothing was synthesized; there is no audio to package", err=True)
            raise SystemExit(EXIT_SEGMENTS)

        owner = db.execute(
            "SELECT a.book_id, b.path AS owner_path FROM artifacts a "
            "LEFT JOIN books b ON b.book_id = a.book_id "
            "WHERE a.output_path=? AND a.book_id!=?",
            (str(output), book_id)).fetchone()
        replace_other = overwrite
        if owner is not None and not overwrite:
            # An edited EPUB has a new book_id but the same source path; that
            # is the normal "edit then rerun" flow and must keep working.
            same_source = (owner["owner_path"] is not None
                           and Path(owner["owner_path"]).resolve() == book_path.resolve())
            if not same_source:
                _fail(f"{output} was built for another book ({owner['book_id'][:12]}…); "
                      f"pass --overwrite to replace it", EXIT_ERROR)
            replace_other = True
        artifact = get_artifact(db, book_id)
        sig = content_signature(db, book_id)
        metadata_sig = metadata_digest(
            title=prepared.book.info.title, author=prepared.book.info.author,
            publisher=prepared.book.info.publisher, date=prepared.book.info.date,
            description=prepared.book.info.description, language=policies.audio.language,
        )
        if (artifact is not None and Path(artifact["output_path"]) == output
                and output.is_file()
                and _artifact_is_fresh(artifact, sig, policies,
                                       prepared.book.info.cover_sha256,
                                       metadata_sig=metadata_sig,
                                       file_size=output.stat().st_size,
                                       file_sha256=sha256_file(output))):
            click.echo(f"up to date: {output}")
        else:
            # Two processes may target the same output for different books;
            # hold a per-output lock while ffmpeg writes it.
            out_lock = FileLock(
                str(config.locks_dir() / f"out-{sha256_text(str(output))[:32]}.lock"))
            try:
                out_lock.acquire(timeout=0)
            except Timeout:
                _fail(f"another {DIST_NAME} process is already writing {output}",
                      EXIT_ERROR)
            try:
                try:
                    result = build_artifact(
                        db, prepared.book, policies=policies, output=output,
                        allow_loudnorm=tts_name != "fake" and policies.audio.loudnorm,
                        replace_other=replace_other,
                    )
                except InsufficientSpace as exc:
                    _fail(str(exc), EXIT_DISK)
                    return
            finally:
                if out_lock.is_locked:
                    out_lock.release()
            for warning in result.warnings:
                click.echo(f"warning: {warning}", err=True)
            click.echo(f"wrote {result.path} ({result.duration_ms / 1000 / 60:.1f} min, "
                       f"{result.chapter_count} chapters)")
        set_book_meta(db, book_id, status="done" if not incomplete else "partial")
        db.commit()
        if incomplete:
            click.echo("incomplete book was packaged; failed segments are still listed",
                       err=True)
            raise SystemExit(EXIT_SEGMENTS)
    except UnusableBook as exc:
        _fail(f"cannot use {book}: {exc}", EXIT_INPUT)
    except InsufficientSpace as exc:
        _fail(str(exc), EXIT_DISK)
    except KeyboardInterrupt:
        click.echo("interrupted", err=True)
        raise SystemExit(130) from None
    finally:
        if synthesis_lock.is_locked:
            synthesis_lock.release()
        if lock is not None and lock.is_locked:
            lock.release()
        db.close()


def main() -> None:
    try:
        cli(prog_name=DIST_NAME)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - last-resort exit code
        click.echo(f"{DIST_NAME}: unexpected error: {exc}", err=True)
        raise SystemExit(EXIT_ERROR) from None


if __name__ == "__main__":  # pragma: no cover
    main()
