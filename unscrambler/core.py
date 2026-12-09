"""Core unscrambling logic, built on PyMuPDF.

The page-rearranging operations work purely on lightweight ``PageRef``
descriptors -- a source page number plus an optional half ("left"/"right")
for A3 booklet sheets. Only the final ``_build`` step touches actual PDF
content, so the ordering logic stays easy to read and test.

Booklet crops are set via the CropBox and then flattened to raster, and output
is optimised on save (``garbage=4, deflate=True``), so no external Ghostscript
step is required.
"""

from __future__ import annotations

import os
from concurrent.futures import ProcessPoolExecutor

import pymupdf

# Cropped booklet halves are flattened to raster so the discarded half is
# physically removed. To avoid bloating the file, each half is rendered at the
# source's native resolution (never upsampling), capped at FLATTEN_MAX_DPI, and
# stored as JPEG.
FLATTEN_MAX_DPI = 300
FLATTEN_JPEG_QUALITY = 85

# Rendering + JPEG-encoding each half is CPU-bound and dominates runtime, so it
# is spread across worker processes when there are enough halves to be worth the
# pool startup cost. (Threads do not help -- PyMuPDF holds the GIL while
# rendering.)
PARALLEL_THRESHOLD = 8
MAX_WORKERS = 8


class PageRef:
    """A reference to a source page, optionally just one half of it."""

    __slots__ = ("pno", "half")

    def __init__(self, pno: int, half: str | None = None) -> None:
        self.pno = pno
        self.half = half  # None, "left", or "right"


def _half_rect(rect: pymupdf.Rect, half: str) -> pymupdf.Rect:
    """Return the clip rectangle for the requested half of ``rect``.

    For landscape pages "left"/"right" are the left/right halves; for portrait
    pages they are the top/bottom halves (matching A3-booklet imposition).
    PyMuPDF uses a top-left origin, so the top half is the lower y range.
    """
    if rect.width > rect.height:
        mid = rect.x0 + rect.width / 2
        if half == "left":
            return pymupdf.Rect(rect.x0, rect.y0, mid, rect.y1)
        return pymupdf.Rect(mid, rect.y0, rect.x1, rect.y1)
    else:
        mid = rect.y0 + rect.height / 2
        if half == "left":  # top half
            return pymupdf.Rect(rect.x0, rect.y0, rect.x1, mid)
        return pymupdf.Rect(rect.x0, mid, rect.x1, rect.y1)  # bottom half


def _chunks(refs: list[PageRef], size: int) -> list[list[PageRef]]:
    """Split ``refs`` into consecutive lists of length ``size``."""
    return [refs[i : i + size] for i in range(0, len(refs), size)]


def _source_dpi(page: pymupdf.Page, cap: int) -> int:
    """Estimate the resolution of the densest raster image on ``page``.

    Returns an integer dpi, never above ``cap``. Pages with no images (vector
    content) fall back to ``cap``. The estimate is area-based, so it does not
    depend on the page's rotation.
    """
    area_in = (page.rect.width / 72.0) * (page.rect.height / 72.0)
    if area_in <= 0:
        return cap
    best = 0.0
    for img in page.get_images():
        width_px, height_px = img[2], img[3]
        if width_px and height_px:
            best = max(best, (width_px * height_px / area_in) ** 0.5)
    return min(int(round(best)), cap) if best else cap


def split_pages(num_pages: int, pages_per_document: int) -> list[list[PageRef]]:
    """Split a sequence of whole pages into documents of ``pages_per_document``."""
    if num_pages % pages_per_document != 0:
        raise ValueError(f"Number of pages in file not divisible by {pages_per_document}.")
    return _chunks([PageRef(i) for i in range(num_pages)], pages_per_document)


def booklet_pages(num_sheets: int, pages_per_document: int) -> list[PageRef]:
    """Unscramble an A3 booklet into a flat, correctly ordered page list.

    Each landscape sheet contributes two output pages (its left and right
    halves), reconstructing reading order from the booklet imposition. The
    result has ``num_sheets * 2`` pages.
    """
    if num_sheets % pages_per_document != 0:
        raise ValueError(f"Number of pages not divisible by {pages_per_document}.")

    flat: list[PageRef] = []
    for chunk in _chunks([PageRef(i) for i in range(num_sheets)], pages_per_document):
        ordered: list[PageRef] = []
        for j, ref in enumerate(chunk):
            left = PageRef(ref.pno, "left")
            right = PageRef(ref.pno, "right")
            if j % 2 == 0:
                ordered.insert(0, left)
                ordered.append(right)
            else:
                ordered.append(left)
                ordered.insert(0, right)
        flat.extend(ordered)
    return flat


def scramble(
    refs: list[PageRef],
    pages_per_document: int,
    split: bool = False,
    double_page: bool = False,
    double_page_reversed: bool = False,
) -> list[list[PageRef]]:
    """Collate ``refs`` into ``pages_per_document`` output documents.

    Returns a list of documents, each a list of ``PageRef``. When ``split`` is
    False the documents are concatenated into a single one.
    """
    if len(refs) % pages_per_document != 0:
        raise ValueError(f"Number of pages in file not divisible by {pages_per_document}.")

    if double_page_reversed:
        chunks = _chunks(refs, pages_per_document * 2)
    else:
        chunks = _chunks(refs, pages_per_document)

    if double_page:
        if pages_per_document % 2 != 0:
            raise ValueError("Number of pages per document must be even for --double-page.")

        outputs: list[list[PageRef]] = [[] for _ in range(pages_per_document // 2)]
        for w in chunks:
            outputs[0].append(w[0])
            outputs[0].append(w[-1])
            for i in range(1, pages_per_document // 2):
                outputs[i].append(w[2 * i - 1])
                outputs[i].append(w[2 * i])

    elif double_page_reversed:
        outputs = [[] for _ in range(pages_per_document)]
        first = chunks[0]
        for i in range(pages_per_document):
            outputs[i].append(first[2 * i])
        for w in chunks[1:]:
            for i in range(pages_per_document):
                outputs[i].append(w[2 * i])
                outputs[i].append(w[2 * i + 1])
        for i in range(pages_per_document):
            outputs[i].append(first[2 * i + 1])

    else:
        outputs = [[] for _ in range(pages_per_document)]
        for w in chunks:
            for i in range(pages_per_document):
                outputs[i].append(w[i])

    if split:
        return outputs
    return [[ref for out in outputs for ref in out]]


def _flatten_half(page: pymupdf.Page, half: str) -> tuple[bytes, float, float]:
    """Crop ``page`` to one visible half and flatten it to a JPEG.

    ``_half_rect`` works in the page's *visible* coordinate system, so the
    rectangle is mapped back through the page's de-rotation matrix into
    unrotated (MediaBox) coordinates -- this keeps cropping correct for pages
    that carry a ``/Rotate`` flag, as scanned booklets commonly do. The off-crop
    half is physically removed (not just hidden) because the result is raster.

    Returns the JPEG bytes and the target page size in points.
    """
    # A booklet sheet is used twice (left and right); reset to the full page
    # first so page.rect reflects the whole sheet, not a prior crop.
    page.set_cropbox(page.mediabox)
    dpi = _source_dpi(page, FLATTEN_MAX_DPI)  # measure before cropping
    box = _half_rect(page.rect, half)  # visible half
    box.transform(page.derotation_matrix)  # -> unrotated MediaBox coords
    box.normalize()
    box.intersect(page.mediabox)  # guard against float drift
    page.set_cropbox(box)
    pix = page.get_pixmap(dpi=dpi)
    return pix.tobytes("jpeg", jpg_quality=FLATTEN_JPEG_QUALITY), page.rect.width, page.rect.height


# --- worker-process state for parallel flattening -----------------------

_WORKER_DOC: pymupdf.Document | None = None


def _worker_init(path: str) -> None:
    global _WORKER_DOC
    _WORKER_DOC = pymupdf.open(path)


def _worker_flatten(task: tuple[int, str]) -> tuple[bytes, float, float]:
    pno, half = task
    return _flatten_half(_WORKER_DOC[pno], half)


def _render_halves(src: pymupdf.Document, refs: list[PageRef], filename: str | None) -> dict:
    """Pre-render every half-page reference, in parallel when worthwhile.

    Returns a mapping of ``refs`` index -> (jpeg_bytes, width, height).
    """
    positions = [i for i, r in enumerate(refs) if r.half is not None]
    if not positions:
        return {}

    if filename and len(positions) >= PARALLEL_THRESHOLD:
        tasks = [(refs[i].pno, refs[i].half) for i in positions]
        workers = min(len(tasks), os.cpu_count() or 1, MAX_WORKERS)
        try:
            with ProcessPoolExecutor(
                max_workers=workers, initializer=_worker_init, initargs=(filename,)
            ) as pool:
                results = pool.map(_worker_flatten, tasks, chunksize=2)
                return dict(zip(positions, results))
        except Exception:
            pass  # fall back to serial rendering below

    return {i: _flatten_half(src[refs[i].pno], refs[i].half) for i in positions}


def _build(
    src: pymupdf.Document, refs: list[PageRef], filename: str | None = None
) -> pymupdf.Document:
    """Build a new PyMuPDF document from a list of ``PageRef``.

    Whole pages are copied losslessly. Half-page references are cropped and
    flattened to raster (see ``_flatten_half``); that rendering is the slow part
    and is parallelised across processes via ``_render_halves``.
    """
    rendered = _render_halves(src, refs, filename)
    out = pymupdf.open()
    for i, ref in enumerate(refs):
        if ref.half is None:
            out.insert_pdf(src, from_page=ref.pno, to_page=ref.pno)
        else:
            data, width, height = rendered[i]
            new_page = out.new_page(width=width, height=height)
            new_page.insert_image(new_page.rect, stream=data)
    return out


def _save(out: pymupdf.Document, path: str) -> str:
    out.save(path, garbage=4, deflate=True)
    out.close()
    return path


def unscramble(
    filename: str,
    pages_per_document: int,
    is_booklet: bool,
    split: bool,
    rearrange: bool,
    double_page: bool,
    double_page_reversed: bool,
) -> list[str]:
    """Unscramble ``filename`` according to the selected options.

    Returns the list of paths written.
    """
    if not (rearrange or split or is_booklet):
        raise ValueError("You must select at least one option: -r, -s, or -b.")
    if double_page and double_page_reversed:
        raise ValueError(
            "The --double-page and --double-page-reversed options cannot both be selected."
        )

    src = pymupdf.open(filename)
    try:
        base = os.path.splitext(filename)[0]

        if is_booklet:
            refs = booklet_pages(src.page_count, pages_per_document)
            pages_per_document *= 2
        else:
            refs = [PageRef(i) for i in range(src.page_count)]

        if rearrange:
            if split:
                docs = scramble(
                    refs,
                    pages_per_document,
                    split=True,
                    double_page_reversed=double_page_reversed,
                )
            else:
                docs = scramble(
                    refs,
                    pages_per_document,
                    double_page=double_page,
                    double_page_reversed=double_page_reversed,
                )
        elif split:
            if len(refs) % pages_per_document != 0:
                raise ValueError(f"Number of pages in file not divisible by {pages_per_document}.")
            docs = _chunks(refs, pages_per_document)
        else:  # booklet only
            docs = [refs]

        written: list[str] = []
        if split:
            directory = base
            os.makedirs(directory, exist_ok=True)
            name = os.path.basename(directory)
            for i, doc_refs in enumerate(docs):
                written.append(
                    _save(
                        _build(src, doc_refs, filename),
                        os.path.join(directory, f"{name}_{i + 1}.pdf"),
                    )
                )
        else:
            written.append(_save(_build(src, docs[0], filename), f"{base}_output.pdf"))
        return written
    finally:
        src.close()
