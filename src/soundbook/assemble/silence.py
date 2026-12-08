"""Silence files are ordinary FLACs in the concat list (spec §10).

One 24 kHz mono FLAC per distinct pause duration; writing them lazily keeps a
three-pause book with 3000 segments from creating 3000 files.
"""

from __future__ import annotations

from pathlib import Path

from soundbook.util.audio import SAMPLE_RATE, write_silence_flac


def samples_for_ms(ms: int, sample_rate: int = SAMPLE_RATE) -> int:
    return int(round(sample_rate * ms / 1000))


def ensure_silence(work_dir: str | Path, ms: int, *,
                   sample_rate: int = SAMPLE_RATE) -> tuple[Path, int]:
    if ms < 0 or sample_rate <= 0:
        raise ValueError("silence duration must be nonnegative and sample rate positive")
    path = Path(work_dir) / f"silence-{sample_rate}-{ms}ms.flac"
    n_samples = samples_for_ms(ms, sample_rate)
    if n_samples == 0:
        return path, 0
    if not path.is_file():
        write_silence_flac(path, n_samples, sample_rate=sample_rate)
    else:
        from soundbook.util.audio import AudioError, flac_total_samples

        try:
            existing = flac_total_samples(path)
        except (OSError, AudioError):
            existing = None
        if existing != n_samples:
            write_silence_flac(path, n_samples, sample_rate=sample_rate)
    return path, n_samples
