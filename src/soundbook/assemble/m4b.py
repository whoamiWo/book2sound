"""M4B packaging (spec §10).

``build_ffmpeg_argv`` is a pure function so the three states required by the
acceptance table — no cover, no loudnorm, cover + loudnorm — are unit-testable
without ffmpeg or an audio file.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from soundbook.assemble.concat import Timeline, build_concat_list, build_ffmeta, build_timeline
from soundbook.assemble.loudnorm import (
    loudnorm_filter,
    measure,
    validate_measurement,
)
from soundbook.config import AudioPolicy, artifact_fingerprint
from soundbook.db import done_segments
from soundbook.util.atomic import _fsync_dir, atomic_write_text
from soundbook.util.hashing import sha256_file
from soundbook.util.process import CommandError, run


def build_ffmpeg_argv(
    *,
    concat_list: str,
    output: str,
    audio: AudioPolicy,
    ffmeta: str | None = None,
    cover: str | None = None,
    loudnorm_params: dict[str, float] | None = None,
    title: str | None = None,
    audiobook_tags: bool = True,
) -> list[str]:
    """Compose the single ffmpeg invocation that writes the finished M4B."""

    argv = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "concat", "-safe", "0", "-i", concat_list]
    cover_index = None
    meta_index = None
    if cover:
        argv += ["-i", cover]
        cover_index = 1
    if ffmeta:
        argv += ["-f", "ffmetadata", "-i", ffmeta]
        meta_index = 2 if cover else 1

    argv += ["-map", "0:a:0"]
    if cover_index is not None:
        argv += ["-map", f"{cover_index}:v:0"]

    if loudnorm_params is not None:
        argv += ["-af", loudnorm_filter(loudnorm_params, audio)]
        argv += ["-ar", str(audio.sample_rate)]
    else:
        argv += ["-ar", str(audio.sample_rate)]

    argv += [
        "-c:a", "aac",
        "-b:a", audio.bitrate,
        "-profile:a", audio.aac_profile,
        "-ac", str(audio.channels),
    ]
    if cover_index is not None:
        # MP4 accepts JPEG/PNG attached pictures verbatim; other formats
        # (webp/gif/bmp) must be transcoded or the muxer rejects them.
        if Path(cover or "").suffix.lower() in {".jpg", ".jpeg", ".png"}:
            argv += ["-c:v", "copy"]
        else:
            argv += ["-c:v", "mjpeg", "-q:v", "2"]
        argv += ["-disposition:v:0", "attached_pic"]
    if meta_index is not None:
        argv += ["-map_metadata", str(meta_index)]
    elif title:
        argv += ["-metadata", f"title={title}"]
    if audiobook_tags:
        # Player-facing hints: one long track on a single disc, flagged as an
        # audiobook so players group it with spoken content, not music.
        argv += ["-metadata", "track=1/1", "-metadata", "disc=1/1",
                 "-metadata", "compilation=1"]
    argv += ["-metadata:s:a:0", f"language={audio.language}"]
    if audio.faststart:
        argv += ["-movflags", "+faststart"]
    argv += ["-f", "ipod", output]
    return argv


@dataclass
class AssembleResult:
    path: str
    output_sha256: str
    output_size: int
    duration_ms: int
    fingerprint: str
    chapter_count: int
    loudnorm_used: bool
    warnings: list[str] = field(default_factory=list)


def _timeline_fingerprint(db: sqlite3.Connection, book_id: str, audio: AudioPolicy,
                          params: dict[str, float] | None, cover_sha: str | None,
                          timeline: Timeline,
                          metadata_digest: str | None = None) -> str:
    keys = [row["audio_key"] for row in done_segments(db, book_id)]
    silences = tuple(e.n_samples for e in timeline.entries if e.kind == "silence")
    samples = [e.n_samples for e in timeline.entries]
    return artifact_fingerprint(
        audio_keys=keys,
        audio=audio,
        loudnorm_params=params,
        cover_sha256=cover_sha,
        silence_ms=silences,
        n_samples=samples,
        metadata_digest=metadata_digest,
        aac_profile=audio.aac_profile,
    )


def metadata_digest(*, title: str, author: str | None, publisher: str | None,
                    date: str | None, description: str | None,
                    language: str) -> str:
    """Hash of the tag payload, so a metadata edit forces a rebuild."""

    payload = "\x00".join(x or "" for x in (
        title, author, publisher, date, description, language))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def assemble_m4b(
    db: sqlite3.Connection,
    book_id: str,
    *,
    title: str,
    output: str | Path,
    work_dir: str | Path,
    audio: AudioPolicy,
    cover_path: str | Path | None,
    cover_sha256: str | None,
    author: str | None = None,
    publisher: str | None = None,
    date: str | None = None,
    description: str | None = None,
    allow_loudnorm: bool = True,
) -> AssembleResult:
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    # Segment FLACs are always 24 kHz mono (util.audio.SAMPLE_RATE); the timeline
    # must count *those* samples. ``audio.sample_rate`` only resamples the
    # finished M4B (``-ar`` / loudnorm aresample), never the timeline or the
    # generated silence files.
    timeline = build_timeline(db, book_id, str(work))
    if not timeline.entries:
        raise RuntimeError("nothing to assemble: no done segments")

    concat_path = work / "concat.txt"
    ffmeta_path = work / "chapters.ffmeta"
    atomic_write_text(concat_path, build_concat_list(timeline.entries))
    atomic_write_text(
        ffmeta_path,
        build_ffmeta(timeline.spans, title=title, artist=author or "epub2m4b",
                     language=audio.language, album=title, date=date,
                     publisher=publisher, comment=description),
    )

    warnings: list[str] = []
    params: dict[str, float] | None = None
    if audio.loudnorm and allow_loudnorm:
        measured = measure(concat_path, audio)
        ok, reason = validate_measurement(measured)
        if ok:
            params = measured
        else:
            warnings.append(f"loudnorm skipped: {reason}")

    out = Path(output)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=out.name + ".", suffix=".tmp.m4b", dir=out.parent)
    os.close(fd)
    result: AssembleResult
    try:
        argv = build_ffmpeg_argv(
            concat_list=str(concat_path),
            output=tmp_name,
            audio=audio,
            ffmeta=str(ffmeta_path),
            cover=str(cover_path) if cover_path else None,
            loudnorm_params=params,
            title=title,
        )
        run(argv)
        with open(tmp_name, "rb") as handle:
            os.fsync(handle.fileno())
        fingerprint = _timeline_fingerprint(
            db, book_id, audio, params, cover_sha256, timeline,
            metadata_digest(title=title, author=author, publisher=publisher, date=date,
                            description=description, language=audio.language),
        )
        result = AssembleResult(
            path=str(out),
            output_sha256=sha256_file(tmp_name),
            output_size=os.path.getsize(tmp_name),
            duration_ms=timeline.total_ms,
            fingerprint=fingerprint,
            chapter_count=len(timeline.spans),
            loudnorm_used=params is not None,
            warnings=warnings,
        )
        # Verify and hash the staged artifact before replacing a known-good file.
        try:
            result.warnings.extend(verify_output(tmp_name, timeline.spans))
        except RuntimeError as exc:
            result.warnings.append(f"could not verify chapter timeline: {exc}")
        os.replace(tmp_name, out)
        _fsync_dir(out.parent)
    except CommandError as exc:
        raise RuntimeError(f"ffmpeg failed: {exc}") from exc
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:  # pragma: no cover
                pass

    return result


def probe_chapters(path: str | Path) -> list[dict]:
    argv = ["ffprobe", "-v", "error", "-show_chapters", "-of", "json", str(path)]
    try:
        payload = json.loads(run(argv).stdout_text)
        chapters = payload["chapters"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise RuntimeError("ffprobe returned invalid chapter metadata") from exc
    if not isinstance(chapters, list):
        raise RuntimeError("ffprobe returned invalid chapter metadata")
    return chapters


def verify_output(path: str | Path, expected_spans, tolerance_ms: int = 150) -> list[str]:
    """Chapter count, START/END drift and zero-length spans (§5 acceptance table)."""

    problems: list[str] = []
    chapters = probe_chapters(path)
    if len(chapters) != len(expected_spans):
        problems.append(f"chapter count {len(chapters)} != expected {len(expected_spans)}")
    for span in expected_spans:
        if span.end_ms <= span.start_ms:
            problems.append(f"chapter {span.chapter_idx} has an empty span")
    for got, want in zip(chapters, expected_spans, strict=False):
        try:
            start_ms = int(round(float(got["start_time"]) * 1000))
            end_ms = int(round(float(got["end_time"]) * 1000))
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("ffprobe returned an invalid chapter timestamp") from exc
        if abs(start_ms - want.start_ms) > tolerance_ms:
            problems.append(
                f"chapter {want.chapter_idx} START {start_ms} ms, expected {want.start_ms} ms")
        # AAC adds codec delay/priming at the tail; allow a slightly wider
        # window for END than for START (the promise concerns chapter starts).
        if abs(end_ms - want.end_ms) > 2 * tolerance_ms:
            problems.append(
                f"chapter {want.chapter_idx} END {end_ms} ms, expected {want.end_ms} ms")
    return problems
