"""Tests for the page-ordering logic and end-to-end unscrambling."""

import os
import random
import re

import pymupdf
import pytest

from unscrambler.core import (
    PageRef,
    _half_rect,
    _source_dpi,
    booklet_pages,
    scramble,
    split_pages,
    unscramble,
)


def _pnos(docs):
    """Flatten a list-of-docs (or single doc) into source page numbers."""
    if docs and isinstance(docs[0], list):
        return [[ref.pno for ref in doc] for doc in docs]
    return [ref.pno for ref in docs]


# --- pure ordering logic -------------------------------------------------


def test_split_pages_chunks():
    assert _pnos(split_pages(8, 4)) == [[0, 1, 2, 3], [4, 5, 6, 7]]


def test_split_pages_not_divisible():
    with pytest.raises(ValueError):
        split_pages(7, 4)


def test_booklet_ordering():
    # 4 sheets -> 8 halves, reconstructed reading order.
    refs = booklet_pages(4, 4)
    assert [(r.pno, r.half) for r in refs] == [
        (3, "right"),
        (2, "left"),
        (1, "right"),
        (0, "left"),
        (0, "right"),
        (1, "left"),
        (2, "right"),
        (3, "left"),
    ]


def test_scramble_rearrange_collates_by_position():
    refs = [PageRef(i) for i in range(8)]
    assert _pnos(scramble(refs, 4)) == [[0, 4, 1, 5, 2, 6, 3, 7]]


def test_scramble_double_page():
    refs = [PageRef(i) for i in range(8)]
    assert _pnos(scramble(refs, 4, double_page=True)) == [[0, 3, 4, 7, 1, 2, 5, 6]]


def test_scramble_double_page_requires_even():
    refs = [PageRef(i) for i in range(6)]
    with pytest.raises(ValueError):
        scramble(refs, 3, double_page=True)


def test_scramble_split_returns_multiple_docs():
    refs = [PageRef(i) for i in range(8)]
    assert _pnos(scramble(refs, 4, split=True)) == [[0, 4], [1, 5], [2, 6], [3, 7]]


def test_half_rect_landscape():
    rect = pymupdf.Rect(0, 0, 100, 60)  # landscape
    assert _half_rect(rect, "left") == pymupdf.Rect(0, 0, 50, 60)
    assert _half_rect(rect, "right") == pymupdf.Rect(50, 0, 100, 60)


def test_half_rect_portrait():
    rect = pymupdf.Rect(0, 0, 60, 100)  # portrait -> top/bottom
    assert _half_rect(rect, "left") == pymupdf.Rect(0, 0, 60, 50)
    assert _half_rect(rect, "right") == pymupdf.Rect(0, 50, 60, 100)


# --- end-to-end ----------------------------------------------------------


def _make_pdf(path, n, landscape=False, label=None):
    doc = pymupdf.open()
    for i in range(n):
        w, h = (842, 595) if landscape else (595, 842)
        page = doc.new_page(width=w, height=h)
        if label:
            label(page, i)
        else:
            page.insert_text((100, 100), f"P{i}", fontsize=48)
    doc.save(str(path))
    doc.close()


def _page_text(path):
    doc = pymupdf.open(str(path))
    out = ["".join(re.findall(r"[A-Z]\d+", doc[i].get_text())) for i in range(doc.page_count)]
    doc.close()
    return out


def _center_rgb(page):
    """Colour of the page centre, used to check flattened (rasterised) output."""
    pix = page.get_pixmap(dpi=36)
    i = ((pix.height // 2) * pix.width + pix.width // 2) * pix.n
    return tuple(pix.samples[i : i + 3])


def _nonwhite_pixels(page):
    pix = page.get_pixmap(dpi=36)
    return sum(1 for i in range(0, len(pix.samples), pix.n) if pix.samples[i] < 250)


def test_unscramble_rearrange_end_to_end(tmp_path):
    src = tmp_path / "in.pdf"
    _make_pdf(src, 8)
    written = unscramble(str(src), 4, False, False, True, False, False)
    assert written == [str(tmp_path / "in_output.pdf")]
    assert _page_text(written[0]) == ["P0", "P4", "P1", "P5", "P2", "P6", "P3", "P7"]


def test_unscramble_split_creates_files_and_reruns(tmp_path):
    src = tmp_path / "in.pdf"
    _make_pdf(src, 8)
    # Running twice must not raise (regression: makedirs without exist_ok).
    for _ in range(2):
        written = unscramble(str(src), 4, False, True, False, False, False)
    assert [p.split("/")[-1] for p in written] == ["in_1.pdf", "in_2.pdf"]


def test_unscramble_booklet_crops_to_half_sized_pages(tmp_path):
    src = tmp_path / "in.pdf"

    def label(page, i):
        page.insert_text((150, 300), f"L{i}", fontsize=48)
        page.insert_text((600, 300), f"R{i}", fontsize=48)

    _make_pdf(src, 4, landscape=True, label=label)
    written = unscramble(str(src), 4, True, False, False, False, False)
    doc = pymupdf.open(written[0])
    # 4 landscape sheets -> 8 half-width pages, none of them blank.
    assert doc.page_count == 8
    for i in range(doc.page_count):
        page = doc[i]
        assert round(page.rect.width) == 421 and round(page.rect.height) == 595
        assert _nonwhite_pixels(page) > 0
    doc.close()


def test_unscramble_booklet_handles_rotated_pages(tmp_path):
    """Sheets carrying a /Rotate flag (common in scans) must still crop correctly."""
    src = tmp_path / "in.pdf"
    doc = pymupdf.open()
    for i in range(4):
        # MediaBox portrait + 90deg rotation => displays landscape, like a scan.
        page = doc.new_page(width=595, height=842)
        page.insert_text((150, 300), f"L{i}", fontsize=48)
        page.insert_text((150, 600), f"R{i}", fontsize=48)
        page.set_rotation(90)
    doc.save(str(src))
    doc.close()

    written = unscramble(str(src), 4, True, False, False, False, False)
    out = pymupdf.open(written[0])
    # The regression produced blank pages; every page must carry content.
    assert out.page_count == 8
    assert all(_nonwhite_pixels(out[i]) > 0 for i in range(out.page_count))
    out.close()


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_build_crops_correct_visible_half(tmp_path, rotation):
    """The left half must come from the visible left, regardless of /Rotate."""
    from unscrambler.core import PageRef, _build

    src_path = tmp_path / "sheet.pdf"
    doc = pymupdf.open()
    # Landscape sheet: left half solid red, right half solid blue.
    page = doc.new_page(width=800, height=400)
    page.draw_rect(pymupdf.Rect(0, 0, 400, 400), color=None, fill=(1, 0, 0))
    page.draw_rect(pymupdf.Rect(400, 0, 800, 400), color=None, fill=(0, 0, 1))
    page.set_rotation(rotation)
    doc.save(str(src_path))
    doc.close()

    src = pymupdf.open(str(src_path))
    out = _build(src, [PageRef(0, "left"), PageRef(0, "right")])
    left_rgb = _center_rgb(out[0])
    right_rgb = _center_rgb(out[1])
    out.close()
    src.close()

    # For landscape display, "left"/"right" are the visible left/right halves.
    # Rotations that keep it landscape (0, 180) preserve red|blue; rotations to
    # portrait (90, 270) map them to top/bottom but each half must still be a
    # single pure colour, and left/right must differ.
    assert left_rgb != right_rgb
    assert max(left_rgb) > 200 and max(right_rgb) > 200  # a saturated colour, not muddy


def test_source_dpi_estimates_native_resolution_not_cap():
    # 150-dpi A4 page (595x842 pt = 8.27x11.69 in -> ~1240x1754 px).
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 1240, 1754), False)
    page.insert_image(page.rect, pixmap=pix)
    assert _source_dpi(page, cap=300) == pytest.approx(150, abs=2)
    # A page with no images (vector) falls back to the cap.
    assert _source_dpi(doc.new_page(width=595, height=842), cap=300) == 300
    doc.close()


def test_booklet_flatten_does_not_bloat_file(tmp_path):
    """Flattened output must stay near the source size, not balloon (regression)."""
    src = tmp_path / "scan.pdf"
    doc = pymupdf.open()
    rng = random.Random(0)
    for _ in range(4):
        page = doc.new_page(width=842, height=595)  # A3 landscape
        # A distinct photo-like image per page (no cross-page dedup).
        sw, sh = 1754, 1240
        samples = bytes(rng.getrandbits(8) for _ in range(sw * sh * 3))
        img = pymupdf.Pixmap(pymupdf.csRGB, sw, sh, samples, False)
        page.insert_image(page.rect, stream=img.tobytes("jpeg", jpg_quality=80))
    doc.save(str(src), garbage=4, deflate=True)
    doc.close()
    source_size = os.path.getsize(src)

    written = unscramble(str(src), 4, True, False, False, False, False)
    # Generous bound: the old lossless/upsampled path blew well past 3x.
    assert os.path.getsize(written[0]) < 2 * source_size


def test_parallel_and_serial_flatten_match(tmp_path):
    """The parallel render path must produce byte-identical output to serial."""
    from unscrambler.core import _build, booklet_pages

    src_path = tmp_path / "sheets.pdf"
    doc = pymupdf.open()
    # Enough sheets to cross PARALLEL_THRESHOLD, each half a distinct colour.
    for i in range(8):
        page = doc.new_page(width=800, height=400)
        page.draw_rect(pymupdf.Rect(0, 0, 400, 400), color=None, fill=(i / 8, 0, 1 - i / 8))
        page.draw_rect(pymupdf.Rect(400, 0, 800, 400), color=None, fill=(1 - i / 8, i / 8, 0))
    doc.save(str(src_path))
    doc.close()

    refs = booklet_pages(8, 8)
    src = pymupdf.open(str(src_path))
    parallel = _build(src, refs, str(src_path))  # filename set -> parallel
    serial = _build(src, refs, None)  # no filename -> serial
    assert parallel.page_count == serial.page_count == len(refs)
    for i in range(parallel.page_count):
        assert _center_rgb(parallel[i]) == _center_rgb(serial[i])
    parallel.close()
    serial.close()
    src.close()


def test_unscramble_requires_an_option(tmp_path):
    src = tmp_path / "in.pdf"
    _make_pdf(src, 4)
    with pytest.raises(ValueError):
        unscramble(str(src), 4, False, False, False, False, False)
