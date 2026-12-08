from __future__ import annotations

import time
from hashlib import sha256

import pytest

from soundbook.db import connect, reconcile_segments, replace_chapters
from soundbook.models import ChapterDraft, SegmentDraft


def _draft(idx: int, title: str = "") -> ChapterDraft:
    return ChapterDraft(
        idx=idx,
        title=title or f"第{idx + 1}章",
        paragraphs=("正文。" * 20,),
        strategy="nav",
        start_key=f"OEBPS/Text/ch{idx + 1}.xhtml|0",
        end_key=None,
    )


def _insert_segment(db, book_id: str, chapter_idx: int, seg_idx: int,
                    status: str = "done") -> None:
    db.execute(
        """
        INSERT INTO segments (book_id, chapter_idx, seg_idx, text, text_sha256,
                              audio_key, synth_fp, audio_path, n_samples, status,
                              updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (book_id, chapter_idx, seg_idx, "正文。", "sha", f"key-{chapter_idx}-{seg_idx}",
         "fp", f"/cache/{chapter_idx}-{seg_idx}.flac", 100, status, time.time()),
    )


@pytest.fixture()
def db():
    connection = connect(":memory:")
    yield connection
    connection.close()


def test_replace_chapters_prunes_segments_of_removed_chapters(db):
    book_id = "book"
    replace_chapters(db, book_id, [_draft(0), _draft(1), _draft(2)])
    for idx in range(3):
        _insert_segment(db, book_id, idx, 0)
    db.commit()

    # A later chaptering run produced fewer chapters (e.g. dedupe/merge).
    replace_chapters(db, book_id, [_draft(0), _draft(1)])

    rows = db.execute(
        "SELECT chapter_idx FROM segments WHERE book_id=? ORDER BY chapter_idx",
        (book_id,)).fetchall()
    assert [r["chapter_idx"] for r in rows] == [0, 1]


def test_replace_chapters_keeps_segments_of_surviving_chapters(db):
    book_id = "book"
    replace_chapters(db, book_id, [_draft(0), _draft(1)])
    _insert_segment(db, book_id, 0, 0)
    _insert_segment(db, book_id, 1, 0)
    db.commit()

    replace_chapters(db, book_id, [_draft(0), _draft(1, "改了标题")])

    assert db.execute(
        "SELECT COUNT(*) AS n FROM segments WHERE book_id=?", (book_id,)
    ).fetchone()["n"] == 2


def test_pause_only_change_preserves_completed_audio(db):
    book_id = "book"
    replace_chapters(db, book_id, [_draft(0)])
    _insert_segment(db, book_id, 0, 0)
    db.execute("UPDATE segments SET text_sha256=?, audio_key=?, synth_fp=? "
               "WHERE book_id=?",
               (sha256("正文。".encode()).hexdigest(), "audio-key", "synth-fp", book_id))
    draft = SegmentDraft(chapter_idx=0, seg_idx=0, text="正文。", pause_after_ms=800)

    stats = reconcile_segments(db, book_id, 0, [draft], "synth-fp",
                               lambda text, fp: "audio-key")

    row = db.execute("SELECT * FROM segments WHERE book_id=?", (book_id,)).fetchone()
    assert stats["kept"] == 1
    assert row["status"] == "done"
    assert row["audio_path"] == "/cache/0-0.flac"
    assert row["n_samples"] == 100
    assert row["pause_after_ms"] == 800


def test_newer_schema_is_rejected(tmp_path):
    import sqlite3

    from soundbook.db import SCHEMA_VERSION

    path = tmp_path / "future.sqlite"
    connection = sqlite3.connect(path)
    connection.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    connection.close()
    with pytest.raises(RuntimeError, match="is newer than supported"):
        connect(path)


def test_connect_stamps_the_schema_version(db):
    from soundbook.db import SCHEMA_VERSION

    row = db.execute("PRAGMA user_version").fetchone()
    assert row[0] == SCHEMA_VERSION


def test_schema_version_survives_reconnect(tmp_path):
    from soundbook.db import SCHEMA_VERSION

    path = tmp_path / "state.sqlite"
    db = connect(path)
    replace_chapters(db, "book", [_draft(0)])
    db.commit()
    db.close()

    db = connect(path)
    try:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert db.execute("SELECT COUNT(*) FROM chapters").fetchone()[0] == 1
    finally:
        db.close()


def test_connect_closes_database_when_migration_fails(tmp_path, monkeypatch):
    import soundbook.db as db_module

    closed = []

    class TrackedConnection:
        def __init__(self, connection):
            self.connection = connection

        def close(self):
            closed.append(True)
            self.connection.close()

        def __getattr__(self, name):
            return getattr(self.connection, name)

    real_connect = db_module.sqlite3.connect

    def tracked(*args, **kwargs):
        return TrackedConnection(real_connect(*args, **kwargs))

    def fail(_):
        raise RuntimeError("migration failed")

    monkeypatch.setattr(db_module.sqlite3, "connect", tracked)
    monkeypatch.setattr(db_module, "MIGRATIONS", [(2, fail)])
    with pytest.raises(RuntimeError, match="migration failed"):
        connect(tmp_path / "state.sqlite")
    assert closed == [True]


def test_unversioned_database_with_data_is_stamped_and_kept(tmp_path):
    """A pre-0.3.3 database (user_version=0) must migrate, not be recreated."""

    import sqlite3

    from soundbook.db import SCHEMA, SCHEMA_VERSION

    path = tmp_path / "old.sqlite"
    raw = sqlite3.connect(str(path))
    raw.executescript(SCHEMA)
    raw.execute(
        "INSERT INTO books (book_id, path, title, status, created_at, updated_at) "
        "VALUES ('legacy', '/x.epub', '旧书', 'done', 0, 0)")
    raw.commit()
    raw.close()

    db = connect(path)
    try:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        row = db.execute("SELECT title, status FROM books WHERE book_id='legacy'").fetchone()
        assert row["title"] == "旧书" and row["status"] == "done"
    finally:
        db.close()
