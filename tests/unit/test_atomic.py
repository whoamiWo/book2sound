from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from soundbook.util.atomic import atomic_write_bytes


def test_atomic_write_uses_distinct_temporary_files_for_threads(tmp_path, monkeypatch):
    import threading

    original = __import__("os").replace
    barrier = threading.Barrier(2)
    seen = []

    def synchronize(source, target):
        seen.append(source)
        barrier.wait(timeout=5)
        return original(source, target)

    monkeypatch.setattr("soundbook.util.atomic.os.replace", synchronize)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda n: atomic_write_bytes(tmp_path / f"file-{n}", b"payload"),
                      range(2)))
    assert len(set(seen)) == 2
    assert sorted(path.name for path in tmp_path.iterdir()) == ["file-0", "file-1"]


def test_atomic_write_removes_temporary_file_after_failure(tmp_path, monkeypatch):
    target = tmp_path / "artifact"
    monkeypatch.setattr("soundbook.util.atomic.os.replace",
                        lambda source, target: (_ for _ in ()).throw(OSError("denied")))
    with pytest.raises(OSError, match="denied"):
        atomic_write_bytes(target, b"payload")
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []
