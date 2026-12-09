"""Command-line interface for unscrambler."""

from __future__ import annotations

import argparse
import sys
import time

import yaml

from . import __version__
from .core import unscramble
from .detect import detect_pages_per_document

# Options accepted in a YAML config file, mapped to their argparse dest names.
CONFIG_KEYS = (
    "numpages",
    "booklet",
    "split",
    "rearrange",
    "double_page",
    "double_page_reversed",
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="unscrambler",
        description="Unscramble and rearrange PDF documents, including A3 booklets.",
        epilog="To unscramble scans dropped into a SharePoint folder: unscrambler watch --help",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("filename", help="Path to the input PDF.")
    parser.add_argument(
        "numpages",
        type=int,
        nargs="?",
        help="Number of pages per document. Detected from the scan if omitted.",
    )
    parser.add_argument(
        "-b",
        "--booklet",
        action="store_true",
        help="Treat the source as an A3 booklet (landscape, middle pages first).",
    )
    parser.add_argument(
        "-s",
        "--split",
        action="store_true",
        help="Write the output as multiple files.",
    )
    parser.add_argument(
        "-r",
        "--rearrange",
        action="store_true",
        help="Rearrange (collate) the pages.",
    )
    parser.add_argument(
        "-d",
        "--double-page",
        action="store_true",
        help="Keep double pages together (assumes a front and back cover).",
    )
    parser.add_argument(
        "-D",
        "--double-page-reversed",
        action="store_true",
        help="Reverse a document that was produced with --double-page.",
    )
    parser.add_argument(
        "-c",
        "--config",
        help="YAML file providing options. Command-line flags override the file.",
    )
    return parser


def _load_config(path: str) -> dict:
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ValueError("config file must contain a mapping of options.")
    unknown = set(data) - set(CONFIG_KEYS)
    if unknown:
        raise ValueError(f"unknown config keys: {', '.join(sorted(unknown))}.")
    return data


class _ProgressBar:
    """A one-line progress meter on stderr, redrawn in place.

    Only drawn on a terminal, so piped or logged output stays clean.
    """

    WIDTH = 30

    def __init__(self, label: str) -> None:
        self.label = label
        self.start = time.monotonic()
        self.enabled = sys.stderr.isatty()

    def __call__(self, done: int, total: int) -> None:
        if not self.enabled or not total:
            return
        filled = round(self.WIDTH * done / total)
        bar = "#" * filled + "-" * (self.WIDTH - filled)
        elapsed = time.monotonic() - self.start
        if done == total:
            tail = f"{elapsed:.0f}s"
        elif done * 10 >= total:  # earlier guesses are skewed by worker start-up
            tail = f"~{elapsed / done * (total - done):.0f}s left"
        else:
            tail = ""
        line = f"{self.label} [{bar}] {done}/{total} pages {tail}"
        end = "\n" if done == total else ""
        print(f"\r{line:<78}", end=end, file=sys.stderr, flush=True)


def _detect(filename: str) -> int:
    """Work out pages per document from the scan, reporting what was found."""
    progress = _ProgressBar("Reading pages")
    if not progress.enabled:
        print("Reading pages to detect pages per document...", flush=True)
    result = detect_pages_per_document(filename, progress)
    note = " -- please check the output" if result.confidence == "low" else ""
    print(
        f"Detected {result.pages_per_document} pages per document "
        f"(confidence: {result.confidence}){note}"
    )
    return result.pages_per_document


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv[:1] == ["watch"]:  # a file actually called "watch" can be given as ./watch
        from .watch import main as watch_main

        return watch_main(argv[1:])

    parser = build_parser()
    args = parser.parse_args(argv)

    # A config file supplies defaults; anything passed on the command line wins.
    if args.config:
        try:
            parser.set_defaults(**_load_config(args.config))
        except (OSError, ValueError, yaml.YAMLError) as exc:
            parser.error(str(exc))
        args = parser.parse_args(argv)

    if not (args.booklet or args.split or args.rearrange):
        parser.error("select at least one of --booklet, --split, --rearrange.")
    if args.double_page and args.double_page_reversed:
        parser.error("--double-page and --double-page-reversed cannot be used together.")
    if args.numpages is None and args.double_page_reversed:
        # Its input is already collated, so there is no repeating pattern to find.
        parser.error("numpages must be given with --double-page-reversed.")

    try:
        if args.numpages is None:
            args.numpages = _detect(args.filename)
        written = unscramble(
            args.filename,
            args.numpages,
            args.booklet,
            args.split,
            args.rearrange,
            args.double_page,
            args.double_page_reversed,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    for path in written:
        print(f"Wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
