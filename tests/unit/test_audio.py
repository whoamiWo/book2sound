from __future__ import annotations

import shutil

import pytest

from soundbook.assemble.silence import ensure_silence
from soundbook.util.audio import (
    AudioError,
    flac_total_samples,
    pcm_to_flac,
    silence_pcm,
    write_silence_flac,
)

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def test_silence_flac_sample_count_roundtrip(tmp_path):
    path = write_silence_flac(tmp_path / "sil.flac", 12000, sample_rate=24000)
    assert flac_total_samples(path) == 12000


def test_zero_silence_does_not_create_an_empty_flac(tmp_path):
    path, samples = ensure_silence(tmp_path, 0)
    assert samples == 0
    assert not path.exists()


def test_invalid_silence_parameters_are_rejected(tmp_path):
    import pytest

    with pytest.raises(ValueError, match="nonnegative"):
        ensure_silence(tmp_path, -1)
    with pytest.raises(ValueError, match="positive"):
        ensure_silence(tmp_path, 1, sample_rate=0)


def test_ensure_silence_rewrites_truncated_or_wrong_duration_file(tmp_path):
    path = write_silence_flac(tmp_path / "silence-24000-100ms.flac", 1200)
    path.write_bytes(path.read_bytes()[:30])
    ensured, samples = ensure_silence(tmp_path, 100)
    assert samples == 2400
    assert flac_total_samples(ensured) == 2400

    write_silence_flac(path, 1200)
    ensure_silence(tmp_path, 100)
    assert flac_total_samples(path) == 2400


def test_pcm_to_flac_verifies_frame_count(tmp_path):
    pcm = silence_pcm(6000)
    path = pcm_to_flac(pcm, tmp_path / "tone.flac", sample_rate=24000, channels=1,
                       expected_samples=6000)
    assert flac_total_samples(path) == 6000


def test_pcm_to_flac_replaces_corrupt_read_only_cache(tmp_path):
    target = tmp_path / "audio.flac"
    target.write_bytes(b"corrupt")
    target.chmod(0o444)
    try:
        pcm_to_flac(silence_pcm(240), target, expected_samples=240)
        assert flac_total_samples(target) == 240
    finally:
        target.chmod(0o644)


def test_validate_flac_rejects_truncated_audio(tmp_path):
    from soundbook.util.audio import validate_flac

    target = tmp_path / "truncated.flac"
    write_silence_flac(target, 24000)
    target.write_bytes(target.read_bytes()[:len(target.read_bytes()) // 2])
    with pytest.raises(AudioError):
        validate_flac(target)


def test_validate_flac_rejects_wrong_format(tmp_path):
    from soundbook.util.audio import validate_flac

    target = write_silence_flac(tmp_path / "wrong-rate.flac", 24000, sample_rate=12000)
    with pytest.raises(AudioError, match="sample rate 12000, expected 24000"):
        validate_flac(target, sample_rate=24000, channels=1)


def test_pcm_to_flac_preserves_valid_cache_when_encoding_fails(tmp_path, monkeypatch):
    target = tmp_path / "audio.flac"
    pcm_to_flac(silence_pcm(240), target)
    original = target.read_bytes()

    def fail(*args, **kwargs):
        raise RuntimeError("encoder unavailable")

    monkeypatch.setattr("soundbook.util.audio.run", fail)
    with pytest.raises(RuntimeError, match="encoder unavailable"):
        pcm_to_flac(silence_pcm(480), target)
    assert target.read_bytes() == original
    assert flac_total_samples(target) == 240


def test_pcm_to_flac_durably_publishes_file(tmp_path, monkeypatch):
    syncs = []
    dirs = []
    monkeypatch.setattr("soundbook.util.audio.os.fsync", lambda fd: syncs.append(fd))
    monkeypatch.setattr("soundbook.util.audio._fsync_dir", lambda path: dirs.append(path))
    path = pcm_to_flac(silence_pcm(2400), tmp_path / "durable.flac")
    assert len(syncs) == 1
    assert dirs == [tmp_path]
    assert flac_total_samples(path) == 2400


def test_pcm_to_flac_rejects_wrong_sample_count(tmp_path):
    with pytest.raises(AudioError):
        pcm_to_flac(silence_pcm(2400), tmp_path / "bad.flac", sample_rate=24000,
                    channels=1, expected_samples=9999)
    assert not (tmp_path / "bad.flac").exists()


def test_pcm_must_be_whole_frames(tmp_path):
    with pytest.raises(AudioError):
        pcm_to_flac(b"\x00", tmp_path / "odd.flac")
