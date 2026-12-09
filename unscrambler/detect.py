"""Detect how many pages each document in a scanned stack has.

A scan of a class set is the same printed document repeated: copy 1's pages
1..k, then copy 2's pages 1..k, and so on. Page *p* of every copy carries the
same printed text, so the scan is periodic with period *k* -- which is exactly
the ``numpages`` value the rest of the tool needs.

How it works:

1. **Read each page's words** with Tesseract OCR (or the page's own text layer,
   if it has one), spread across all CPU cores. Printed question text reads
   the same on every copy; handwriting comes out as junk that almost never
   repeats between pupils, so it barely affects the comparison.

2. **Compare pages by shared words** (Jaccard overlap), then turn that into
   *ranks*: for every page, all other pages are ranked from most to least
   similar. A page's true counterpart in the next copy should be near the top
   of its list. Ranks put every page on the same 0 (best match) .. 1 (worst)
   scale, where 0.5 is chance, whether a page is wordy or sparse. Two pages with
   no words at all (blank pages) count as identical.

3. **Score each candidate k** (a divisor of the page count): the mean rank of
   page *p* of each copy against page *p* of the next. The smallest *k* close to
   the best score wins, since multiples (2k, 3k) score well too. It must beat
   every unrelated candidate clearly.

4. **Cross-checks** that catch a missing or extra page:

   * *Local dip*: matching at offset *k* must be clearly better than at offsets
     k-1 and k+1. A *k* that only fits by accident (e.g. half the scan, when
     pages are missing) is not a sharp dip.
   * *Small-offset agreement*: the smallest offset with a sharp dip must divide
     *k*, so a long accidental period can't override the real, short one.
   * *Alignment*: each pair of neighbouring copies must line up best with no
     shift. A pair that lines up better shifted by a page means a page is
     missing or extra there, even if the total still divides evenly.

When detection fails, the error says what it could tell -- e.g. that the scan
looks like 20 pages per document but stops lining up at page 138.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass

import numpy as np
import pymupdf

OCR_DPI = 120  # enough for printed question text; 200 read the same words, slower
MIN_TEXT_LAYER_WORDS = 3  # a page with fewer words in its text layer is OCR'd
WORD_PATTERN = re.compile(r"[a-z]{4,}")  # short tokens are mostly OCR noise

ACCEPT_SCORE = 0.35  # mean rank (0.5 = chance) a period must reach
MULTIPLE_SLACK = 1.3  # prefer a divisor of the best scoring within this factor
AMBIGUOUS_SLACK = 1.8  # a divisor between the two slacks makes it ambiguous
TWO_COPY_ACCEPT_SCORE = 0.08  # stricter bar when the answer means only two copies
SHORT_SLACK = 2.0  # a short repeat must score within this factor of the best
RIVAL_RATIO = 1.5  # unrelated candidates must score at least this much worse
DIP_RATIO = 0.7  # offset k must beat offsets k-1 and k+1 by this factor
SHIFT_RATIO = 1.5  # a copy pair fitting this much better shifted is misaligned


class DetectionError(ValueError):
    """Raised when the pages per document cannot be determined confidently."""


class NoRepeatError(DetectionError):
    """Raised when nothing in the scan repeats at all, as with a single copy."""


@dataclass
class Detection:
    pages_per_document: int
    score: float  # mean rank of matching pages (0 = perfect, 0.5 = chance)
    margin: float  # nearest unrelated candidate's score / ``score``
    scores: dict[int, float]  # every candidate's score, for diagnostics

    @property
    def confidence(self) -> str:
        """A rough, human-readable confidence label."""
        if self.score <= 0.15 and self.margin >= 2.5:
            return "high"
        if self.score <= 0.25 and self.margin >= 1.8:
            return "medium"
        return "low"


# --- reading words -------------------------------------------------------


def _words(text: str) -> frozenset[str]:
    return frozenset(WORD_PATTERN.findall(text.lower()))


def _ocr(page: pymupdf.Page) -> str:
    """OCR ``page`` with Tesseract (one thread; parallelism is across pages)."""
    png = page.get_pixmap(dpi=OCR_DPI, colorspace=pymupdf.csGRAY).tobytes("png")
    result = subprocess.run(
        ["tesseract", "stdin", "stdout", "--psm", "3"],
        input=png,
        capture_output=True,
        env={**os.environ, "OMP_THREAD_LIMIT": "1"},
        check=True,
    )
    return result.stdout.decode("utf-8", errors="replace")


def _page_words(page: pymupdf.Page) -> frozenset[str]:
    """Words on ``page``: from its text layer if it has one, otherwise OCR."""
    words = _words(page.get_text())
    if len(words) >= MIN_TEXT_LAYER_WORDS:
        return words
    return _words(_ocr(page))


_WORKER_DOC: pymupdf.Document | None = None


def _worker_init(path: str) -> None:
    global _WORKER_DOC
    _WORKER_DOC = pymupdf.open(path)


def _worker_words(pno: int) -> frozenset[str]:
    return _page_words(_WORKER_DOC[pno])


def _needs_ocr(doc: pymupdf.Document) -> bool:
    return any(len(_words(page.get_text())) < MIN_TEXT_LAYER_WORDS for page in doc)


def read_words(
    path: str, progress: Callable[[int, int], None] | None = None
) -> list[frozenset[str]]:
    """The words on every page of the PDF at ``path``, in page order.

    ``progress``, if given, is called as ``progress(pages_done, total)`` after
    each page is read.
    """
    report = progress or (lambda done, total: None)
    with pymupdf.open(path) as doc:
        n = doc.page_count
        if _needs_ocr(doc) and shutil.which("tesseract") is None:
            raise DetectionError(
                "Detecting pages per document needs Tesseract OCR to read scanned pages. "
                "Install it (macOS: brew install tesseract; Debian/Raspberry Pi: "
                "sudo apt install tesseract-ocr), or give the number explicitly."
            )
        workers = min(n, os.cpu_count() or 1)
        if workers > 1:
            try:
                with ProcessPoolExecutor(
                    max_workers=workers, initializer=_worker_init, initargs=(path,)
                ) as pool:
                    return _collect(pool.map(_worker_words, range(n)), n, report)
            except (OSError, RuntimeError):
                pass  # fall back to reading serially below
        return _collect((_page_words(page) for page in doc), n, report)


def _collect(results, total: int, report: Callable[[int, int], None]) -> list:
    pages = []
    report(0, total)
    for words in results:
        pages.append(words)
        report(len(pages), total)
    return pages


# --- comparing pages -----------------------------------------------------


def _jaccard_distance(pages: list[frozenset[str]]) -> np.ndarray:
    """1 - shared words / all words, for every pair of pages."""
    vocab = {w: i for i, w in enumerate(sorted(set().union(*pages)))}
    bag = np.zeros((len(pages), max(len(vocab), 1)), dtype=np.float32)
    for row, words in enumerate(pages):
        bag[row, [vocab[w] for w in words]] = 1.0
    shared = bag @ bag.T
    sizes = bag.sum(axis=1)
    union = sizes[:, None] + sizes[None, :] - shared
    with np.errstate(invalid="ignore", divide="ignore"):
        dist = 1.0 - shared / union
    return np.where(union == 0, 0.0, dist)  # two blank pages: identical


def _ranks(dist: np.ndarray) -> np.ndarray:
    """Row-wise rank of each distance: 0 = page's nearest neighbour, 1 = farthest.

    Ties share their average rank. Ties are common -- every page that shares no
    words with this one is equally far -- and breaking them by page order would
    make earlier pages look closer, biasing the offset comparisons.
    """
    n = dist.shape[0]
    dist = dist + np.diag(np.full(n, np.inf))  # a page is not its own neighbour
    ranks = np.empty_like(dist, dtype=float)
    for row in range(n):
        _, inverse, counts = np.unique(dist[row], return_inverse=True, return_counts=True)
        ends = np.cumsum(counts) - 1  # rank of the last member of each tie group
        ranks[row] = (ends - (counts - 1) / 2)[inverse]
    return ranks / max(n - 2, 1)


def _similarity(pages: list[frozenset[str]]) -> np.ndarray:
    """Symmetric rank matrix: 0 = mutually most similar, 0.5 = chance."""
    ranks = _ranks(_jaccard_distance(pages))
    return (ranks + ranks.T) / 2


# --- finding the period --------------------------------------------------


def _period_score(sim: np.ndarray, k: int) -> float:
    """Mean rank between page *p* of each copy and page *p* of the next."""
    n = sim.shape[0]
    idx = np.arange(n).reshape(n // k, k)  # row = copy, column = position
    return float(sim[idx[:-1], idx[1:]].mean())


def _offset_score(sim: np.ndarray, offset: int) -> float:
    """Mean rank between every page and the page ``offset`` places later."""
    return float(np.diagonal(sim, offset).mean())


def _dip(sim: np.ndarray, k: int) -> float:
    """How much better offset ``k`` matches than its neighbours (lower = sharper)."""
    neighbours = [_offset_score(sim, o) for o in (k - 1, k + 1) if 1 <= o < sim.shape[0]]
    return _offset_score(sim, k) / max(min(neighbours), 1e-9)


def _short_period(sim: np.ndarray) -> int | None:
    """The smallest offset with a sharp dip nearly as strong as the best one.

    Divisibility is ignored, so this still finds the period when a page is
    missing. "Nearly as strong" stops a weak repeat inside one document (say, a
    lined answer sheet every fourth page) from passing for the period.
    """
    n = sim.shape[0]
    offsets = range(2, n // 3 + 1)
    scores = {o: _offset_score(sim, o) for o in offsets}
    if not scores:
        return None
    strongest = min(scores.values())
    for offset in offsets:
        if (
            scores[offset] <= ACCEPT_SCORE
            and scores[offset] <= strongest * SHORT_SLACK
            and _dip(sim, offset) <= DIP_RATIO
        ):
            return offset
    return None


def _misaligned_pages(sim: np.ndarray, k: int) -> list[int]:
    """1-based page numbers just after a missing or extra page.

    A missing (or extra) page at position *i* leaves exactly the *k* pages
    before it out of line with their partners *k* pages later: those partners
    are one page off. So slide a window of *k* pages along the scan and, at
    each position, ask whether the window matches its partners better when
    they are shifted by a page or two. The window that fits the shifted run
    exactly shows the clearest mismatch, and its end marks the gap.
    """
    n = sim.shape[0]
    max_shift = min(2, k - 1)
    offsets = np.arange(k)
    ratios = np.zeros(n)
    for start in range(0, n - k):
        pages = start + offsets
        fits = {}
        for shift in range(-max_shift, max_shift + 1):
            partner = pages + k + shift
            ok = (partner >= 0) & (partner < n)
            if ok.sum() * 2 >= k:  # need most of the window to have partners
                fits[shift] = sim[pages[ok], partner[ok]].mean()
        if 0 not in fits:
            continue
        best = min(fits, key=fits.get)
        if best != 0:
            ratios[start] = fits[0] / max(fits[best], 1e-9)

    # Each fault flags a run of neighbouring windows; report the strongest of each.
    faults = []
    flagged = np.flatnonzero(ratios >= SHIFT_RATIO)
    while flagged.size:
        run = flagged[flagged < flagged[0] + k]
        peak = int(run[np.argmax(ratios[run])])
        faults.append(peak + k + 1)  # the page just after the gap (1-based)
        flagged = flagged[flagged >= flagged[0] + k]
    return faults


def _describe_faults(pages: list[int]) -> str:
    where = ", ".join(str(p) for p in pages[:3]) + (" ..." if len(pages) > 3 else "")
    return f"the copies stop lining up at page {where}"


def detect_from_words(pages: list[frozenset[str]]) -> Detection:
    """Detect the period of a stack of pages, given each page's set of words."""
    n = len(pages)
    if n < 4:
        raise NoRepeatError(
            f"Can't detect pages per document: {n} page(s) is too few to find a "
            "repeating pattern. Give the number explicitly."
        )

    sim = _similarity(pages)
    short = _short_period(sim)
    candidates = [k for k in range(2, n // 2 + 1) if n % k == 0]
    scores = {k: _period_score(sim, k) for k in candidates}

    chosen, unsure = None, []
    if candidates and min(scores.values()) <= ACCEPT_SCORE:
        best = min(scores.values())
        best_k = min(k for k in candidates if scores[k] == best)
        # Multiples of the true period score well too, so step down to the
        # smallest divisor of the best that scores nearly as well. A divisor in
        # the grey zone -- not clearly as good, not clearly worse -- could be
        # the period or could pair up different pages that merely look alike,
        # so that is reported as ambiguous rather than guessed.
        divisors = [k for k in candidates if best_k % k == 0]
        chosen = min(k for k in divisors if scores[k] <= best * MULTIPLE_SLACK)
        unsure = [
            k
            for k in divisors
            if k < chosen
            and best * MULTIPLE_SLACK < scores[k] <= best * AMBIGUOUS_SLACK
            and scores[k] <= ACCEPT_SCORE
            and _dip(sim, k) <= DIP_RATIO
        ]
        unrelated = [k for k in candidates if k % chosen and chosen % k]
        nearest = min((scores[k] for k in unrelated), default=0.5)  # chance if none
        margin = nearest / max(scores[chosen], 1e-9)
        if (
            margin < RIVAL_RATIO
            or _dip(sim, chosen) > DIP_RATIO
            or (short is not None and chosen % short)
            # Only two copies is thin evidence, and "half the scan" is what a
            # stack with missing pages tends to fit by accident.
            or (chosen * 2 == n and scores[chosen] > TWO_COPY_ACCEPT_SCORE)
        ):
            chosen = None

    if chosen is not None:
        # A missing or extra page also blurs the scores, so look for faults
        # under every plausible period before calling the result ambiguous.
        for k in [*unsure, chosen]:
            faults = _misaligned_pages(sim, k)
            if faults:
                raise DetectionError(
                    f"The scan looks like {k} pages per document, but "
                    f"{_describe_faults(faults)}: a page may be missing, extra or out of "
                    "order. Check the scan, or give the number explicitly."
                )
        if unsure:
            options = " or ".join(str(k) for k in [*unsure, chosen])
            raise DetectionError(
                f"Pages per document is ambiguous: it could be {options}. "
                "Give the number explicitly."
            )
        return Detection(chosen, scores[chosen], margin, scores)

    # Detection failed; say as much as the short-offset pattern can tell us.
    if short is not None:
        detail = f"The scan looks like {short} pages per document, but "
        if n % short:
            detail += (
                f"{n} pages isn't a multiple of {short} ({n % short} extra or "
                f"{short - n % short} missing)"
            )
            faults = _misaligned_pages(sim, short)
            if faults:
                detail += f", and {_describe_faults(faults)}"
        else:
            detail += "the pattern isn't consistent enough to be sure"
        raise DetectionError(f"{detail}. Check the scan, or give the number explicitly.")

    raise NoRepeatError(
        "Couldn't find a repeating page pattern in the scan. "
        "Give the number of pages per document explicitly."
    )


def detect_pages_per_document(
    path: str, progress: Callable[[int, int], None] | None = None
) -> Detection:
    """Detect how many source pages make up one document in the PDF at ``path``."""
    return detect_from_words(read_words(path, progress))
