"""Tests for the folder watcher, against an in-memory stand-in for Graph."""

import itertools
import os
import textwrap
from datetime import datetime, timedelta, timezone

import pymupdf
import pytest
from test_detect import _pdf

from unscrambler import watch
from unscrambler.graph import Item, cert_thumbprint

APP = "app-id"
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
OLD = (NOW - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
FRESH = (NOW - timedelta(seconds=5)).isoformat().replace("+00:00", "Z")


class FakeGraph:
    """Folders and files keyed by path, with Graph-like items."""

    client_id = APP

    def __init__(self):
        self.ids = itertools.count(1)
        self.items = {}  # path -> (Item, bytes | None)
        self.downloads = 0

    def _add(self, path, data, by, modified=OLD, folder=False):
        old = self.items.get(path)
        item_id = old[0].id if old else f"id{next(self.ids)}"
        ctag = f"c{next(self.ids)}"
        name = path.rsplit("/", 1)[-1]
        item = Item(item_id, name, len(data or b""), ctag, not folder, by, modified)
        self.items[path] = (item, data)
        return item

    def _path(self, item_id):
        return next(p for p, (i, _) in self.items.items() if i.id == item_id)

    # what a teacher does
    def drop(self, path, data, modified=OLD):
        return self._add(path, data, by=None, modified=modified)

    def files_under(self, folder):
        return sorted(
            p[len(folder) + 1 :]
            for p, (i, _) in self.items.items()
            if p.startswith(folder + "/") and i.is_file
        )

    # the Graph interface the watcher uses
    def ensure_folder(self, path):
        if path in self.items:
            return self.items[path][0]
        return self._add(path, None, by=None, folder=True)

    def item_by_path(self, path):
        return self.items.get(path, (None,))[0]

    def children(self, folder_id):
        base = self._path(folder_id)
        return [i for p, (i, _) in self.items.items() if p.rsplit("/", 1)[0] == base]

    def child(self, folder_id, name):
        return self.item_by_path(f"{self._path(folder_id)}/{name}")

    def download(self, item_id, path, max_bytes):
        self.downloads += 1
        with open(path, "wb") as f:
            f.write(self.items[self._path(item_id)][1])

    def upload(self, folder_id, relpath, local_path):
        base = self._path(folder_id)
        parts = relpath.split("/")
        for depth in range(1, len(parts)):
            sub = f"{base}/{'/'.join(parts[:depth])}"
            if sub not in self.items:
                self._add(sub, None, by=APP, folder=True)
        with open(local_path, "rb") as f:
            self._add(f"{base}/{relpath}", f.read(), by=APP)

    def upload_text(self, folder_id, name, text):
        self._add(f"{self._path(folder_id)}/{name}", text.encode(), by=APP)

    def delete(self, item_id):
        doomed = self._path(item_id)
        for p in [p for p in self.items if p == doomed or p.startswith(doomed + "/")]:
            del self.items[p]


@pytest.fixture
def setup(tmp_path):
    graph = FakeGraph()
    folders = watch.open_folders(graph, "Unscrambler")
    state = watch.State(str(tmp_path / "state.db"))
    watcher = watch.Watcher(graph, folders, state, settle_seconds=30, max_mb=10)
    return graph, watcher


def _scan(tmp_path, pages=4, copies=3, seed=0):
    path = tmp_path / f"scan-{pages}-{copies}-{seed}.pdf"
    _pdf(str(path), ["q"] * pages, copies, seed=seed)
    return path.read_bytes()


def test_split_uploads_folder_of_copies(setup, tmp_path):
    graph, watcher = setup
    graph.drop("Unscrambler/split/Year 9.pdf", _scan(tmp_path))
    assert watcher.poll(NOW) == 1
    assert graph.files_under("Unscrambler/split") == [
        "Year 9.pdf",
        "Year 9/Year 9_1.pdf",
        "Year 9/Year 9_2.pdf",
        "Year 9/Year 9_3.pdf",
    ]
    data = graph.items["Unscrambler/split/Year 9/Year 9_2.pdf"][1]
    assert pymupdf.open(stream=data).page_count == 4


def test_rearrange_uploads_output_beside_scan(setup, tmp_path):
    graph, watcher = setup
    graph.drop("Unscrambler/rearrange/mock.pdf", _scan(tmp_path))
    watcher.poll(NOW)
    assert graph.files_under("Unscrambler/rearrange") == ["mock.pdf", "mock_output.pdf"]


def test_each_version_is_handled_once(setup, tmp_path):
    graph, watcher = setup
    graph.drop("Unscrambler/rearrange/mock.pdf", _scan(tmp_path))
    assert watcher.poll(NOW) == 1
    assert watcher.poll(NOW) == 0  # its own output is not picked up either
    assert graph.downloads == 1


def test_waits_for_upload_to_settle(setup, tmp_path):
    graph, watcher = setup
    graph.drop("Unscrambler/split/new.pdf", _scan(tmp_path), modified=FRESH)
    assert watcher.poll(NOW) == 0
    assert watcher.poll(NOW + timedelta(minutes=1)) == 1


def test_ignores_non_pdfs_and_output_names(setup, tmp_path):
    graph, watcher = setup
    graph.drop("Unscrambler/split/notes.docx", b"x")
    graph.drop("Unscrambler/split/old_output.pdf", b"x")
    graph.drop("Unscrambler/stray.pdf", b"x")  # not in a mode folder
    assert watcher.poll(NOW) == 0


def test_bad_scan_gets_error_file_then_recovers(setup, tmp_path):
    graph, watcher = setup
    graph.drop("Unscrambler/split/exam.pdf", b"not a pdf")
    assert watcher.poll(NOW) == 1
    error = graph.items["Unscrambler/split/exam_error.txt"][1].decode()
    assert "upload it again" in error
    assert watcher.poll(NOW) == 0  # not retried until the file changes

    graph.drop("Unscrambler/split/exam.pdf", _scan(tmp_path))  # same item, new cTag
    assert watcher.poll(NOW) == 1
    assert "exam_error.txt" not in graph.files_under("Unscrambler/split")
    assert "exam/exam_1.pdf" in graph.files_under("Unscrambler/split")


def test_new_version_replaces_old_split_outputs(setup, tmp_path):
    graph, watcher = setup
    graph.drop("Unscrambler/split/set.pdf", _scan(tmp_path, copies=3))
    watcher.poll(NOW)
    graph.drop("Unscrambler/split/set.pdf", _scan(tmp_path, copies=2))
    watcher.poll(NOW)
    assert graph.files_under("Unscrambler/split") == ["set.pdf", "set/set_1.pdf", "set/set_2.pdf"]


def test_moving_to_another_mode_reprocesses(setup, tmp_path):
    graph, watcher = setup
    item = graph.drop("Unscrambler/split/move.pdf", _scan(tmp_path))
    watcher.poll(NOW)
    graph.items["Unscrambler/rearrange/move.pdf"] = graph.items.pop("Unscrambler/split/move.pdf")
    assert graph.items["Unscrambler/rearrange/move.pdf"][0] is item
    assert watcher.poll(NOW) == 1
    assert "move_output.pdf" in graph.files_under("Unscrambler/rearrange")


def test_graph_failure_during_upload_is_retried(setup, tmp_path, monkeypatch):
    from unscrambler.graph import GraphError

    graph, watcher = setup
    graph.drop("Unscrambler/rearrange/flaky.pdf", _scan(tmp_path))

    def broken(*args):
        raise GraphError("HTTP 503", 503)

    monkeypatch.setattr(graph, "upload", broken)
    with pytest.raises(GraphError):
        watcher.poll(NOW)
    monkeypatch.undo()
    assert watcher.poll(NOW) == 1


# --- config --------------------------------------------------------------


def _config(tmp_path, body):
    path = tmp_path / "config.toml"
    path.write_text(textwrap.dedent(body))
    return str(path)


def test_config_from_tenant_id(tmp_path, monkeypatch):
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    config = watch.load_config(
        _config(
            tmp_path,
            """
            [azure]
            tenant_id = "tenant"
            client_id = "client"
            [sharepoint]
            site_url = "https://school.sharepoint.com/sites/Staff"
            folder = "/Unscrambler/"
            """,
        )
    )
    assert config.authority == "https://login.microsoftonline.com/tenant"
    assert config.folder == "Unscrambler"
    assert config.library == "Documents"
    assert config.key_path == "/etc/unscrambler/graph.key.pem"


def test_config_key_from_systemd_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", "/run/credentials/unscrambler.service")
    config = watch.load_config(
        _config(
            tmp_path,
            """
            [azure]
            authority = "https://login.microsoftonline.com/tenant"
            client_id = "client"
            [sharepoint]
            site_url = "https://school.sharepoint.com/sites/Staff"
            folder = "Unscrambler"
            """,
        )
    )
    assert config.key_path == "/run/credentials/unscrambler.service/graph.key"


def test_config_reports_missing_values(tmp_path):
    with pytest.raises(watch.ConfigError, match="azure.client_id.*sharepoint.site_url"):
        watch.load_config(_config(tmp_path, "[azure]\ntenant_id = 't'\n[sharepoint]\nfolder='x'\n"))


def test_main_exits_78_on_bad_config(tmp_path):
    assert watch.main(["--config", str(tmp_path / "missing.toml"), "--check"]) == 78


def test_cert_thumbprint(tmp_path):
    import subprocess

    key, cert = tmp_path / "k.pem", tmp_path / "c.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-subj",
            "/CN=t",
            "-keyout",
            key,
            "-out",
            cert,
            "-days",
            "1",
        ],
        check=True,
        capture_output=True,
    )
    expected = (
        subprocess.run(
            ["openssl", "x509", "-in", cert, "-noout", "-fingerprint", "-sha1"],
            check=True,
            capture_output=True,
            text=True,
        )
        .stdout.split("=", 1)[1]
        .strip()
        .replace(":", "")
    )
    assert cert_thumbprint(cert.read_text()) == expected
    assert os.path.exists(key)


def test_cli_dispatches_watch_subcommand(tmp_path):
    from unscrambler.cli import main

    assert main(["watch", "--config", str(tmp_path / "missing.toml"), "--check"]) == 78
