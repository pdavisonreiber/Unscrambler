"""Tests for automatic pages-per-document detection.

Most tests feed word sets straight into ``detect_from_words``, which is fast and
needs no OCR. The end-to-end tests use PDFs with a text layer; one test runs
real Tesseract OCR on image-only pages and is skipped if Tesseract is missing.
"""

import random
import shutil

import pymupdf
import pytest

from unscrambler.cli import main
from unscrambler.detect import (
    DetectionError,
    detect_from_words,
    detect_pages_per_document,
)

VOCAB = [
    "angle", "triangle", "circle", "radius", "volume", "prism", "cylinder", "sphere",
    "surface", "area", "length", "width", "height", "calculate", "explain", "show",
    "working", "answer", "marks", "total", "diagram", "accurately", "drawn", "write",
    "down", "value", "simplify", "expand", "factorise", "solve", "equation", "graph",
    "gradient", "straight", "line", "point", "coordinates", "probability", "frequency",
    "table", "chart", "mean", "median", "range", "ratio", "proportion", "percentage",
    "interest", "compound", "simple", "speed", "distance", "time", "density", "mass",
    "pressure", "force", "vector", "matrix", "sequence", "term", "nth", "prime",
    "factor", "multiple", "fraction", "decimal", "standard", "form", "bounds", "upper",
    "lower", "estimate", "round", "significant", "figures", "pythagoras", "theorem",
    "sine", "cosine", "tangent", "bearing", "scale", "drawing", "construct", "locus",
]  # fmt: skip


def _printed(position, seed=0):
    """The printed words on page ``position`` of the paper."""
    r = random.Random(f"{seed}-{position}")
    return set(r.sample(VOCAB, r.randint(8, 20)))


def _junk(r):
    """OCR'd handwriting: random letter strings that rarely repeat."""
    return {"".join(r.choices("abcdefghijklmnopqrstuvwxyz", k=r.randint(4, 8))) for _ in range(30)}


def _stack(layout, copies, seed=0):
    """Word sets for a scanned class set.

    ``layout`` lists each page of the paper: "q" (a question page, with its own
    printed words), "lined" (an answer sheet, identical on every lined page) or
    "blank". Every non-blank page also gets handwriting junk.
    """
    r = random.Random(seed)
    pages = []
    for _ in range(copies):
        for p, kind in enumerate(layout):
            if kind == "blank":
                pages.append(frozenset())
                continue
            printed = {"answer", "sheet", "continue"} if kind == "lined" else _printed(p, seed)
            # OCR misses some printed words on any given copy.
            seen = {w for w in sorted(printed) if r.random() > 0.15}
            pages.append(frozenset(seen | _junk(r)))
    return pages


# --- detection logic -----------------------------------------------------


@pytest.mark.parametrize(
    "layout, copies",
    [
        (["q", "q"], 15),
        (["q", "q", "q"], 10),
        (["q"] * 4, 12),
        (["q", "lined", "lined", "lined"], 12),
        (["q", "blank", "q", "blank"], 10),
        (["q", "q", "lined", "q", "q", "lined"], 8),
        (["q"] * 17 + ["blank"] * 3, 24),  # like a real 20-page paper
        (["q"] * 13, 20),
        (["q"] * 4, 2),  # just two copies
    ],
)
def test_detects_pages_per_document(layout, copies):
    result = detect_from_words(_stack(layout, copies))
    assert result.pages_per_document == len(layout)


def test_confident_on_a_clean_stack():
    result = detect_from_words(_stack(["q"] * 8, 20))
    assert result.confidence == "high"


def test_refuses_when_nothing_repeats():
    r = random.Random(1)
    pages = [frozenset(_printed(i, seed=99) | _junk(r)) for i in range(24)]
    with pytest.raises(DetectionError, match="Couldn't find a repeating"):
        detect_from_words(pages)


def test_missing_page_reports_period_and_location():
    pages = _stack(["q"] * 4, 12)
    del pages[21]  # a page from copy 6 (pages 21-24): 47 pages
    with pytest.raises(DetectionError) as err:
        detect_from_words(pages)
    message = str(err.value)
    assert "looks like 4 pages per document" in message
    assert "1 missing" in message
    # Locating the gap is best-effort; when given, it must be the right page.
    if "at page" in message:
        assert "at page 22" in message  # the page just after the gap


def test_two_missing_pages_do_not_produce_a_wrong_answer():
    # 46 = 2 x 23, so "23 pages per document" is a tempting wrong answer.
    pages = _stack(["q"] * 4, 12)
    del pages[30]
    del pages[9]
    with pytest.raises(DetectionError, match="looks like 4 pages per document"):
        detect_from_words(pages)


def test_missing_plus_extra_page_is_caught_even_when_count_divides():
    pages = _stack(["q"] * 4, 12)
    del pages[9]  # copy 3 loses a page...
    pages.insert(30, pages[30])  # ...and a later page is scanned twice: still 48
    assert len(pages) == 48
    with pytest.raises(DetectionError, match="stop lining up"):
        detect_from_words(pages)


def test_refuses_tiny_files():
    with pytest.raises(DetectionError, match="too few"):
        detect_from_words(_stack(["q", "q", "q"], 1))


# --- end to end ----------------------------------------------------------


def _pdf(path, layout, copies, seed=0, as_images=False):
    """Write a scan-like PDF; ``as_images`` drops the text layer, forcing OCR."""
    r = random.Random(seed)
    doc = pymupdf.open()
    for _ in range(copies):
        for p, kind in enumerate(layout):
            page = doc.new_page(width=595, height=842)
            if kind != "blank":
                words = sorted(_printed(p, seed))
                for line in range(0, len(words), 4):
                    page.insert_text((60, 80 + 18 * line), " ".join(words[line : line + 4]))
                for _ in range(12):  # pen strokes
                    x, y = r.uniform(60, 500), r.uniform(300, 780)
                    page.draw_polyline([(x, y), (x + 30, y + r.uniform(-8, 8))], width=1.5)
    if as_images:
        flat = pymupdf.open()
        for page in doc:
            pix = page.get_pixmap(dpi=150)
            new = flat.new_page(width=595, height=842)
            new.insert_image(new.rect, pixmap=pix)
        doc = flat
    doc.save(str(path))


def test_uses_text_layer_without_ocr(tmp_path, monkeypatch):
    def no_ocr(page):
        raise AssertionError("OCR should not run when pages have a text layer")

    monkeypatch.setattr("unscrambler.detect._ocr", no_ocr)
    path = tmp_path / "scan.pdf"
    _pdf(path, ["q"] * 4, 6)
    assert detect_pages_per_document(str(path)).pages_per_document == 4


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Tesseract not installed")
def test_ocr_on_image_only_pages(tmp_path):
    path = tmp_path / "scan.pdf"
    _pdf(path, ["q", "q", "blank"], 4, as_images=True)
    assert detect_pages_per_document(str(path)).pages_per_document == 3


def test_clear_error_when_tesseract_missing(tmp_path, monkeypatch):
    monkeypatch.setattr("unscrambler.detect.shutil.which", lambda name: None)
    path = tmp_path / "scan.pdf"
    _pdf(path, ["q", "q"], 4, as_images=True)
    with pytest.raises(DetectionError, match="needs Tesseract"):
        detect_pages_per_document(str(path))


def test_cli_detects_when_numpages_omitted(tmp_path, capsys):
    path = tmp_path / "scan.pdf"
    _pdf(path, ["q"] * 4, 6)
    assert main([str(path), "-s"]) == 0
    assert "Detected 4 pages per document" in capsys.readouterr().out
    assert len(list((tmp_path / "scan").glob("*.pdf"))) == 6


def test_cli_explicit_numpages_skips_detection(tmp_path, capsys):
    path = tmp_path / "scan.pdf"
    _pdf(path, ["q"] * 4, 6)
    assert main([str(path), "2", "-s"]) == 0
    assert "Detected" not in capsys.readouterr().out
    assert len(list((tmp_path / "scan").glob("*.pdf"))) == 12


def test_cli_reports_detection_failure(tmp_path, capsys):
    path = tmp_path / "scan.pdf"
    doc = pymupdf.open()
    for i in range(24):  # every page different: nothing repeats
        doc.new_page().insert_text((60, 80), " ".join(sorted(_printed(i, seed=7))))
    doc.save(str(path))
    assert main([str(path), "-s"]) == 1
    assert "repeating page pattern" in capsys.readouterr().err


def test_cli_double_page_reversed_requires_numpages(tmp_path):
    path = tmp_path / "scan.pdf"
    _pdf(path, ["q", "q"], 4)
    with pytest.raises(SystemExit):
        main([str(path), "-r", "-D"])
