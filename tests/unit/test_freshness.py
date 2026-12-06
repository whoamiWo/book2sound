from __future__ import annotations

import json

from soundbook.cli import _artifact_is_fresh
from soundbook.config import AudioPolicy, Policies, SegmentPolicy


def _policies(**audio_overrides) -> Policies:
    return Policies(audio=AudioPolicy(**audio_overrides), segment=SegmentPolicy())


def _artifact(**build_opts_overrides):
    opts = {
        "bitrate": "64k",
        "sample_rate": 24_000,
        "channels": 1,
        "aac_profile": "aac_low",
        "language": "zho",
        "faststart": True,
        "loudnorm": True,
        "loudnorm_i": -18.0,
        "loudnorm_tp": -1.5,
        "loudnorm_lra": 11.0,
        "cover_sha256": None,
        "content_sig": "sig",
        "metadata_digest": "meta",
        "output_size": 4096,
        "output_sha256": "output-digest",
    }
    opts.update(build_opts_overrides)
    return {"output_path": "/x/b.m4b", "build_opts": json.dumps(opts)}


def _fresh(artifact=None, *, file_sha256="output-digest", **kwargs):
    return _artifact_is_fresh(artifact or _artifact(), "sig", _policies(), None,
                              file_size=4096, file_sha256=file_sha256, **kwargs)


def test_fresh_when_everything_matches():
    assert _fresh() is True


def test_malformed_build_opts_force_rebuild():
    artifact = _artifact()
    artifact["build_opts"] = "not json"
    assert _fresh(artifact) is False
    artifact["build_opts"] = "null"
    assert _fresh(artifact) is False


def test_stale_when_loudnorm_i_changes():
    policies = _policies(loudnorm_i=-14.0)
    assert _artifact_is_fresh(_artifact(), "sig", policies, None, file_size=4096) is False


def test_stale_when_loudnorm_tp_changes():
    policies = _policies(loudnorm_tp=-1.0)
    assert _artifact_is_fresh(_artifact(), "sig", policies, None, file_size=4096) is False


def test_stale_when_loudnorm_lra_changes():
    policies = _policies(loudnorm_lra=7.0)
    assert _artifact_is_fresh(_artifact(), "sig", policies, None, file_size=4096) is False


def test_stale_when_loudnorm_disabled():
    policies = _policies(loudnorm=False)
    assert _artifact_is_fresh(_artifact(), "sig", policies, None, file_size=4096) is False


def test_stale_when_sample_rate_or_channels_change():
    assert _artifact_is_fresh(_artifact(), "sig",
                              _policies(sample_rate=48000), None, file_size=4096) is False
    assert _artifact_is_fresh(_artifact(), "sig",
                              _policies(channels=2), None, file_size=4096) is False


def test_stale_when_language_or_faststart_or_profile_changes():
    policies = _policies()
    assert _artifact_is_fresh(_artifact(language="eng"), "sig", policies, None,
                              file_size=4096) is False
    assert _artifact_is_fresh(_artifact(faststart=False), "sig", policies, None,
                              file_size=4096) is False
    assert _artifact_is_fresh(_artifact(aac_profile="aac_he"), "sig",
                              policies, None, file_size=4096) is False


def test_stale_when_build_opts_predate_a_field():
    # Artifacts built before a field was recorded must be rebuilt once.
    assert _artifact_is_fresh(_artifact(aac_profile=None), "sig",
                              _policies(), None, file_size=4096) is False


def test_stale_when_cover_changes():
    policies = _policies()
    assert _artifact_is_fresh(_artifact(cover_sha256="old"), "sig",
                              policies, "new", file_size=4096) is False
    assert _artifact_is_fresh(_artifact(), "sig", policies, "new", file_size=4096) is False


def test_stale_when_content_changes():
    assert _artifact_is_fresh(_artifact(), "other", _policies(), None, file_size=4096) is False


def test_stale_when_metadata_changes():
    assert _artifact_is_fresh(_artifact(), "sig", _policies(), None,
                              metadata_sig="other", file_size=4096) is False
    assert _artifact_is_fresh(_artifact(), "sig", _policies(), None,
                              metadata_sig="meta", file_size=4096,
                              file_sha256="output-digest") is True


def test_no_artifact_is_stale():
    assert _artifact_is_fresh(None, "sig", _policies(), None, file_size=4096) is False


def test_stale_when_file_size_changes():
    assert _artifact_is_fresh(_artifact(), "sig", _policies(), None,
                              file_size=4095) is False


def test_stale_when_size_was_never_recorded():
    # Artifacts written before the size was recorded cannot be trusted.
    assert _fresh(_artifact(output_size=None)) is False


def test_stale_when_same_size_content_changes():
    assert _fresh(file_sha256="different-digest") is False


def test_stale_when_sha256_was_never_recorded():
    assert _fresh(_artifact(output_sha256=None)) is False
