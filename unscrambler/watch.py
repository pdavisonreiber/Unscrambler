"""Watch a SharePoint folder and unscramble the scans dropped into it.

The folder has three subfolders, one per mode::

    Unscrambler/
      booklet/     -> scan_output.pdf beside the scan
      rearrange/   -> scan_output.pdf beside the scan
      split/       -> scan/scan_1.pdf ... beside the scan

The page count is always detected. If a scan can't be unscrambled, the reason
is written to ``scan_error.txt`` beside it. Uploading a corrected scan under
the same name processes it again and replaces the earlier outputs.

Run ``unscrambler watch --check`` to test the configuration, and
``unscrambler watch`` (normally as a systemd service) to watch.
"""

from __future__ import annotations

import argparse
import logging
import os
import sqlite3
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .core import unscramble
from .detect import detect_pages_per_document

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib

log = logging.getLogger("unscrambler.watch")

# Mode (subfolder) name -> (booklet, split, rearrange)
MODES = {
    "booklet": (True, False, False),
    "rearrange": (False, False, True),
    "split": (False, True, False),
}

EX_CONFIG = 78  # sysexits.h; the service unit doesn't restart on this
DEFAULT_CONFIG = "/etc/unscrambler/config.toml"
RETRY_HINT = "Fix the scan and upload it again with the same name to try again."


class ConfigError(Exception):
    pass


# --- configuration -------------------------------------------------------


@dataclass
class Config:
    authority: str
    client_id: str
    cert_path: str
    key_path: str
    site_url: str
    library: str
    folder: str
    poll_seconds: int = 60
    settle_seconds: int = 30
    max_mb: int = 1024


def load_config(path: str) -> Config:
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError as exc:
        raise ConfigError(f"No config file at {path}") from exc
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Can't read {path}: {exc}") from exc

    azure = data.get("azure", {})
    sharepoint = data.get("sharepoint", {})
    watch = data.get("watch", {})

    authority = azure.get("authority")
    if not authority and azure.get("tenant_id"):
        authority = f"https://login.microsoftonline.com/{azure['tenant_id']}"
    required = {
        "azure.tenant_id (or azure.authority)": authority,
        "azure.client_id": azure.get("client_id"),
        "sharepoint.site_url": sharepoint.get("site_url"),
        "sharepoint.folder": sharepoint.get("folder"),
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise ConfigError(f"{path} is missing {', '.join(missing)}")
    if authority.rstrip("/").lower().endswith(("/common", "/organizations", "/consumers")):
        raise ConfigError("azure.authority must name the school's tenant")

    # Under systemd the key arrives via LoadCredential=, readable only by the service.
    credentials = os.environ.get("CREDENTIALS_DIRECTORY")
    default_key = (
        os.path.join(credentials, "graph.key") if credentials else "/etc/unscrambler/graph.key.pem"
    )
    return Config(
        authority=authority,
        client_id=azure["client_id"],
        cert_path=azure.get("cert_path", "/etc/unscrambler/graph.cert.pem"),
        key_path=azure.get("key_path", default_key),
        site_url=sharepoint["site_url"],
        library=sharepoint.get("library", "Documents"),
        folder=sharepoint["folder"].strip("/"),
        poll_seconds=int(watch.get("poll_seconds", 60)),
        settle_seconds=int(watch.get("settle_seconds", 30)),
        max_mb=int(watch.get("max_mb", 1024)),
    )


def connect(config: Config):
    from .graph import Graph  # needs the [watch] extra

    try:
        cert = Path(config.cert_path).read_text()
        key = Path(config.key_path).read_text()
    except OSError as exc:
        raise ConfigError(f"Can't read the certificate or key: {exc}") from exc
    graph = Graph(config.authority, config.client_id, cert, key)
    graph.open_library(config.site_url, config.library)
    return graph


# --- state ---------------------------------------------------------------


class State:
    """Which version of which scan has been handled, in which mode."""

    def __init__(self, path: str) -> None:
        self.db = sqlite3.connect(path)
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS processed (
                item_id TEXT PRIMARY KEY,
                ctag TEXT NOT NULL,
                mode TEXT NOT NULL,
                name TEXT NOT NULL,
                outcome TEXT NOT NULL,
                detail TEXT,
                at TEXT NOT NULL
            )"""
        )
        self.db.commit()

    def handled(self, item_id: str, ctag: str, mode: str) -> bool:
        row = self.db.execute(
            "SELECT 1 FROM processed WHERE item_id = ? AND ctag = ? AND mode = ?",
            (item_id, ctag, mode),
        ).fetchone()
        return row is not None

    def record(self, item, mode: str, outcome: str, detail: str = "") -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO processed VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                item.id,
                item.ctag,
                mode,
                item.name,
                outcome,
                detail,
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
            ),
        )
        self.db.commit()


# --- watching ------------------------------------------------------------


def _age_seconds(modified: str, now: datetime) -> float:
    try:
        stamp = datetime.fromisoformat(modified.replace("Z", "+00:00"))
    except ValueError:
        return float("inf")
    return (now - stamp).total_seconds()


class Watcher:
    def __init__(self, graph, folders: dict, state: State, settle_seconds: int, max_mb: int):
        self.graph = graph
        self.folders = folders  # mode -> folder Item
        self.state = state
        self.settle_seconds = settle_seconds
        self.max_bytes = max_mb * 1024 * 1024

    def is_scan(self, item) -> bool:
        return (
            item.is_file
            and item.name.lower().endswith(".pdf")
            and not item.name.lower().endswith("_output.pdf")
            and item.created_by_app != self.graph.client_id  # our own uploads
        )

    def poll(self, now: datetime | None = None) -> int:
        """Handle every settled, unhandled scan. Returns how many were handled."""
        now = now or datetime.now(timezone.utc)
        handled = 0
        for mode, folder in self.folders.items():
            for item in self.graph.children(folder.id):
                if not self.is_scan(item) or self.state.handled(item.id, item.ctag, mode):
                    continue
                if _age_seconds(item.modified, now) < self.settle_seconds:
                    continue  # may still be uploading; look again next time
                self.process(mode, folder, item)
                handled += 1
        return handled

    def process(self, mode: str, folder, item) -> None:
        stem = item.name[:-4]
        booklet, split, rearrange = MODES[mode]
        log.info("Processing %s/%s", mode, item.name)
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="unscrambler-") as workdir:
            path = os.path.join(workdir, item.name)
            self.graph.download(item.id, path, self.max_bytes)  # Graph errors: retry later

            try:
                detection = detect_pages_per_document(path)
                written = unscramble(
                    path, detection.pages_per_document, booklet, split, rearrange, False, False
                )
            except (ValueError, RuntimeError) as exc:
                log.info("Could not unscramble %s/%s: %s", mode, item.name, exc)
                self._fail(folder, item, mode, f"{exc}\n\n{RETRY_HINT}\n")
                return
            except Exception:
                log.exception("Unexpected error on %s/%s", mode, item.name)
                self._fail(
                    folder,
                    item,
                    mode,
                    f"Unscrambler hit an unexpected error with this scan.\n\n{RETRY_HINT}\n",
                )
                return

            if split:
                # Replace, rather than add to, the outputs of an earlier version.
                old = self.graph.child(folder.id, stem)
                if old and not old.is_file and old.created_by_app == self.graph.client_id:
                    self.graph.delete(old.id)
            for out in written:
                self.graph.upload(folder.id, os.path.relpath(out, workdir), out)

        self._remove_error_file(folder, stem)
        self.state.record(item, mode, "done", f"{detection.pages_per_document} pages")
        log.info(
            "Done %s/%s: %d pages per document (%s confidence), %d file%s, %.0fs",
            mode,
            item.name,
            detection.pages_per_document,
            detection.confidence,
            len(written),
            "" if len(written) == 1 else "s",
            time.monotonic() - started,
        )

    def _fail(self, folder, item, mode: str, message: str) -> None:
        self.graph.upload_text(folder.id, f"{item.name[:-4]}_error.txt", message)
        self.state.record(item, mode, "error", message.splitlines()[0])

    def _remove_error_file(self, folder, stem: str) -> None:
        old = self.graph.child(folder.id, f"{stem}_error.txt")
        if old and old.created_by_app == self.graph.client_id:
            self.graph.delete(old.id)


def open_folders(graph, base: str) -> dict:
    graph.ensure_folder(base)
    return {mode: graph.ensure_folder(f"{base}/{mode}") for mode in MODES}


# --- entry points --------------------------------------------------------


def check(config: Config) -> None:
    """Exercise every permission the watcher needs, reporting each step."""

    def ok(message: str) -> None:
        print(f"ok  {message}", flush=True)

    graph = connect(config)
    ok(f"signed in as app {config.client_id} and found library {config.library!r}")
    folders = open_folders(graph, config.folder)
    ok(f"found {config.folder}/ with {', '.join(f + '/' for f in folders)}")
    base = graph.item_by_path(config.folder)
    graph.upload_text(base.id, ".unscrambler-check.txt", "Write test; safe to delete.\n")
    test_file = graph.child(base.id, ".unscrambler-check.txt")
    graph.delete(test_file.id)
    ok("can write and delete files")
    waiting = sum(
        1
        for folder in folders.values()
        for item in graph.children(folder.id)
        if item.is_file and item.name.lower().endswith(".pdf")
    )
    ok(f"{waiting} PDF(s) in the mode folders")


def watch(config: Config, state_path: str, once: bool) -> None:
    graph = connect(config)
    folders = open_folders(graph, config.folder)
    watcher = Watcher(graph, folders, State(state_path), config.settle_seconds, config.max_mb)
    log.info("Watching %s/{%s} every %ds", config.folder, ",".join(MODES), config.poll_seconds)
    from .graph import GraphError

    while True:
        try:
            watcher.poll()
        except GraphError as exc:
            log.warning("%s; trying again in %ds", exc, config.poll_seconds)
        if once:
            return
        time.sleep(config.poll_seconds)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="unscrambler watch",
        description="Unscramble scans dropped into a SharePoint folder.",
    )
    parser.add_argument("-c", "--config", default=DEFAULT_CONFIG, help="Path to config.toml.")
    parser.add_argument(
        "--state",
        default=os.path.join(os.environ.get("STATE_DIRECTORY", "/var/lib/unscrambler"), "state.db"),
        help="Path to the state database.",
    )
    parser.add_argument("--check", action="store_true", help="Test the configuration and exit.")
    parser.add_argument("--once", action="store_true", help="Check the folders once and exit.")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("msal").setLevel(logging.WARNING)

    try:
        config = load_config(args.config)
        if args.check:
            check(config)
        else:
            watch(config, args.state, args.once)
    except ConfigError as exc:
        log.error("%s", exc)
        return EX_CONFIG
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        from .graph import GraphError

        if isinstance(exc, GraphError):
            log.error("%s", exc)
            return 1
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
