from __future__ import annotations

import pytest
from helpers import (
    CHINESE_PARAGRAPHS,
    FONT_ENCRYPTION,
    REAL_DRM,
    Chapter,
    make_epub,
    simple_book,
)

from soundbook.ingest.loader import UnusableBook, load_book


def test_zip_member_size_limit_is_rejected(tmp_path, monkeypatch):
    class FakeInfo:
        file_size = 300 * 1024 * 1024

    class FakeArchive:
        def __init__(self, path):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def infolist(self):
            return [FakeInfo()]

    monkeypatch.setattr("zipfile.ZipFile", FakeArchive)
    path = tmp_path / "b.epub"
    path.write_bytes(b"zip")
    with pytest.raises(UnusableBook, match="larger than 256 MiB"):
        load_book(path)


def test_zip_member_count_limit_is_rejected(tmp_path, monkeypatch):
    class FakeInfo:
        file_size = 0

    class FakeArchive:
        def __init__(self, path):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def infolist(self):
            return [FakeInfo()] * 10_001

    monkeypatch.setattr("zipfile.ZipFile", FakeArchive)
    path = tmp_path / "b.epub"
    path.write_bytes(b"zip")
    with pytest.raises(UnusableBook, match="10,000"):
        load_book(path)


def test_simple_book_loads(tmp_path):
    book = load_book(simple_book(tmp_path / "b.epub"))
    assert book.info.n_spine == 5
    assert len(book.documents) == 5
    assert len(book.nav) == 5
    assert book.info.title == "测试之书"
    assert book.info.language == "zh-CN"
    assert book.documents[0].blocks  # blocks are not empty
    assert book.info.author is None
    assert book.info.publisher is None
    assert book.info.date is None


def test_metadata_fields_are_loaded_from_epub(tmp_path):
    import zipfile

    path = make_epub(tmp_path / "metadata.epub", [Chapter("第一章", CHINESE_PARAGRAPHS[:2])])
    rewritten = tmp_path / "metadata-rewritten.epub"
    with zipfile.ZipFile(path) as zin, zipfile.ZipFile(rewritten, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "OEBPS/content.opf":
                text = data.decode()
                text = text.replace(
                    "<dc:title>测试之书</dc:title>",
                    "<dc:title>测试之书</dc:title><dc:creator>作者甲</dc:creator>"
                    "<dc:publisher>出版社乙</dc:publisher><dc:date>2024-03-04T00:00:00Z</dc:date>",
                )
                data = text.encode()
            zout.writestr(item, data)
    book = load_book(rewritten)
    assert book.info.author == "作者甲"
    assert book.info.publisher == "出版社乙"
    assert book.info.date == "2024-03-04"


def test_font_obfuscation_is_readable(tmp_path):
    book = load_book(make_epub(
        tmp_path / "font.epub",
        [Chapter(f"第{i}章", CHINESE_PARAGRAPHS[:3]) for i in range(3)],
        encryption_xml=FONT_ENCRYPTION,
    ))
    assert book.info.obfuscated_fonts


def test_real_drm_is_unusable(tmp_path):
    with pytest.raises(UnusableBook) as excinfo:
        load_book(make_epub(
            tmp_path / "drm.epub",
            [Chapter("第1章", CHINESE_PARAGRAPHS[:3])],
            encryption_xml=REAL_DRM,
        ))
    assert excinfo.value.exit_code == 3
    assert "drm" in str(excinfo.value).lower() or "DRM" in str(excinfo.value)


def test_image_only_book_is_unusable(tmp_path):
    with pytest.raises(UnusableBook):
        load_book(make_epub(
            tmp_path / "img.epub",
            [Chapter(f"第{i}章", ["x"]) for i in range(3)],
            image_only=True,
        ))


def test_nav_anchor_maps_to_block(tmp_path):
    chapters = [
        Chapter(f"第{i + 1}章", CHINESE_PARAGRAPHS[:6]) for i in range(4)
    ]
    chapters[2].anchor = "mid"
    chapters[2].anchor_paragraph = 3
    make_epub(tmp_path / "a.epub", chapters,
              nav_entries=[("第1章", "Text/ch1.xhtml"),
                           ("第2章", "Text/ch2.xhtml"),
                           ("第3章 中段", "Text/ch3.xhtml#mid"),
                           ("第4章", "Text/ch4.xhtml")])
    book = load_book(tmp_path / "a.epub")
    entry = [n for n in book.nav if n.anchor == "mid"][0]
    assert entry.label == "第3章 中段"
    from soundbook.ingest.chaptering import _resolve_entry

    resolved = _resolve_entry(book, entry)
    assert resolved is not None
    pos, reason, match = resolved
    assert pos.doc == 2
    assert pos.block >= 3
    assert reason is None  # resolved by path A, no degradation record
    assert match is None
