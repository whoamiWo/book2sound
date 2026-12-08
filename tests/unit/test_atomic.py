from __future__ import annotations

import pytest

from soundbook.util.atomic import atomic_write_bytes


def test_atomic_write_removes_temporary_file_after_failure(tmp_path, monkeypatch):
    target = tmp_path / "artifact"
    monkeypatch.setattr("soundbook.util.atomic.os.replace",
                        lambda source, target: (_ for _ in ()).throw(OSError("denied")))
    with pytest.raises(OSError, match="denied"):
        atomic_write_bytes(target, b"payload")
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []
