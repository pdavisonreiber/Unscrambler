"""A small Microsoft Graph client for one SharePoint document library.

App-only (client credentials) sign-in with a certificate, as PySAMS does.
Needs the ``watch`` extra: ``pip install "unscrambler[watch]"``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import ssl
import time
from base64 import b16encode
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import msal
import requests

GRAPH = "https://graph.microsoft.com/v1.0"
SIMPLE_UPLOAD_LIMIT = 4 * 1024 * 1024
CHUNK = 320 * 1024 * 32  # 10 MiB; upload-session chunks must be multiples of 320 KiB
ITEM_FIELDS = (
    "id,name,size,eTag,cTag,file,folder,webUrl,createdBy,lastModifiedBy,lastModifiedDateTime"
)

log = logging.getLogger(__name__)


class GraphError(RuntimeError):
    """A Graph request failed. ``status`` is the HTTP status, or None."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def cert_thumbprint(cert_pem: str) -> str:
    """SHA-1 thumbprint of a PEM certificate, as Entra shows it."""
    der = ssl.PEM_cert_to_DER_cert(cert_pem)
    return b16encode(hashlib.sha1(der).digest()).decode()


@dataclass
class Item:
    """The parts of a driveItem the watcher needs."""

    id: str
    name: str
    size: int
    ctag: str
    is_file: bool
    created_by_app: str | None
    modified: str  # ISO 8601, UTC
    web_url: str = ""
    modified_by_name: str = ""  # whoever uploaded this version
    modified_by_email: str = ""

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Item:
        app = (data.get("createdBy") or {}).get("application") or {}
        user = (data.get("lastModifiedBy") or {}).get("user") or {}
        return cls(
            id=data["id"],
            name=data["name"],
            size=data.get("size", 0),
            ctag=data.get("cTag") or data.get("eTag") or "",
            is_file="file" in data,
            created_by_app=app.get("id"),
            modified=data.get("lastModifiedDateTime", ""),
            web_url=data.get("webUrl", ""),
            modified_by_name=user.get("displayName", ""),
            modified_by_email=user.get("email", ""),
        )


class Graph:
    """Signed-in access to one drive (document library)."""

    def __init__(self, authority: str, client_id: str, cert_pem: str, key_pem: str) -> None:
        self.client_id = client_id
        self._app = msal.ConfidentialClientApplication(
            client_id,
            authority=authority,
            client_credential={
                "private_key": key_pem,
                "thumbprint": cert_thumbprint(cert_pem),
                "public_certificate": cert_pem,
            },
        )
        self._http = requests.Session()
        self.drive_id: str | None = None

    # --- plumbing --------------------------------------------------------

    def _token(self) -> str:
        result = self._app.acquire_token_for_client(scopes=["https://graph.microsoft.com/.default"])
        if "access_token" not in result:
            detail = result.get("error_description") or result.get("error") or "unknown error"
            raise GraphError(f"Sign-in failed: {detail.splitlines()[0]}")
        return result["access_token"]

    def request(self, method: str, url: str, *, auth: bool = True, **kwargs) -> requests.Response:
        """Send a request, retrying throttling and transient server errors."""
        if not url.startswith("https://"):
            url = GRAPH + url
        headers = kwargs.pop("headers", {})
        kwargs.setdefault("timeout", 120)
        for attempt in range(5):
            if auth:
                headers["Authorization"] = f"Bearer {self._token()}"
            try:
                response = self._http.request(method, url, headers=headers, **kwargs)
            except requests.RequestException as exc:
                if attempt == 4:
                    raise GraphError(f"{method} {url}: {exc}") from exc
                time.sleep(2**attempt)
                continue
            if response.status_code in (429, 503, 504) and attempt < 4:
                time.sleep(int(response.headers.get("Retry-After", 2**attempt)))
                continue
            if response.status_code >= 400:
                raise GraphError(_error_message(method, url, response), response.status_code)
            return response
        raise AssertionError("unreachable")

    def _json(self, method: str, url: str, **kwargs) -> dict[str, Any]:
        return self.request(method, url, **kwargs).json()

    def _drive(self, path: str = "") -> str:
        if not self.drive_id:
            raise RuntimeError("call open_library first")
        return f"/drives/{self.drive_id}{path}"

    # --- setup -----------------------------------------------------------

    def open_library(self, site_url: str, library: str) -> None:
        """Find the site and its document library (by display name or URL name)."""
        parts = urlsplit(site_url)
        site_path = parts.path.rstrip("/")
        site = self._json("GET", f"/sites/{parts.hostname}:{quote(site_path)}?$select=id")
        drives = self._json("GET", f"/sites/{site['id']}/drives?$select=id,name,webUrl")["value"]
        wanted = library.strip("/").lower()
        for drive in drives:
            url_name = unquote(drive.get("webUrl", "").rstrip("/").rsplit("/", 1)[-1])
            if wanted in (drive["name"].lower(), url_name.lower()):
                self.drive_id = drive["id"]
                return
        names = ", ".join(sorted(d["name"] for d in drives)) or "none visible"
        raise GraphError(f"No library called {library!r} on {site_url} (found: {names})")

    # --- items -----------------------------------------------------------

    def item_by_path(self, path: str) -> Item | None:
        """The item at ``path`` (relative to the library root), or None."""
        try:
            data = self._json(
                "GET", self._drive(f"/root:/{quote(path.strip('/'))}?$select={ITEM_FIELDS}")
            )
        except GraphError as exc:
            if exc.status == 404:
                return None
            raise
        return Item.from_json(data)

    def ensure_folder(self, path: str) -> Item:
        """The folder at ``path``, creating it (and its parents) if missing."""
        item = self.item_by_path(path)
        if item is not None:
            return item
        parent, _, name = path.strip("/").rpartition("/")
        parent_ref = f"/root:/{quote(parent)}:/children" if parent else "/root/children"
        data = self._json(
            "POST",
            self._drive(parent_ref),
            json={"name": name, "folder": {}, "@microsoft.graph.conflictBehavior": "fail"},
        )
        log.info("Created folder %s", path)
        return Item.from_json(data)

    def children(self, folder_id: str) -> list[Item]:
        url = self._drive(f"/items/{folder_id}/children?$select={ITEM_FIELDS}&$top=200")
        items: list[Item] = []
        while url:
            page = self._json("GET", url)
            items.extend(Item.from_json(v) for v in page.get("value", []))
            url = page.get("@odata.nextLink")
        return items

    def child(self, folder_id: str, name: str) -> Item | None:
        try:
            data = self._json(
                "GET",
                self._drive(f"/items/{folder_id}:/{quote(name)}?$select={ITEM_FIELDS}"),
            )
        except GraphError as exc:
            if exc.status == 404:
                return None
            raise
        return Item.from_json(data)

    def download(self, item_id: str, path: str, max_bytes: int) -> None:
        response = self.request("GET", self._drive(f"/items/{item_id}/content"), stream=True)
        received = 0
        with response, open(path, "wb") as f:
            for chunk in response.iter_content(1024 * 1024):
                received += len(chunk)
                if received > max_bytes:
                    raise GraphError(f"file is larger than {max_bytes // 1024**2} MB")
                f.write(chunk)

    def upload(self, folder_id: str, relpath: str, local_path: str) -> Item:
        """Upload ``local_path`` to ``relpath`` under the folder, replacing any file there.

        Missing folders in ``relpath`` are created. Returns the uploaded item.
        """
        target = self._drive(f"/items/{folder_id}:/{quote(relpath)}")
        size = os.path.getsize(local_path)
        if size <= SIMPLE_UPLOAD_LIMIT:
            with open(local_path, "rb") as f:
                response = self.request(
                    "PUT",
                    f"{target}:/content?@microsoft.graph.conflictBehavior=replace",
                    data=f.read(),
                )
            return Item.from_json(response.json())
        session = self._json(
            "POST",
            f"{target}:/createUploadSession",
            json={"item": {"@microsoft.graph.conflictBehavior": "replace"}},
        )
        upload_url = session["uploadUrl"]  # pre-authenticated: must not carry our token
        with open(local_path, "rb") as f:
            start = 0
            while start < size:
                chunk = f.read(CHUNK)
                end = start + len(chunk) - 1
                response = self.request(
                    "PUT",
                    upload_url,
                    auth=False,
                    data=chunk,
                    headers={"Content-Range": f"bytes {start}-{end}/{size}"},
                )
                start = end + 1
        return Item.from_json(response.json())  # the last chunk's reply is the item

    def upload_text(self, folder_id: str, name: str, text: str) -> Item:
        response = self.request(
            "PUT",
            self._drive(
                f"/items/{folder_id}:/{quote(name)}:/content"
                "?@microsoft.graph.conflictBehavior=replace"
            ),
            data=text.encode(),
            headers={"Content-Type": "text/plain; charset=utf-8"},
        )
        return Item.from_json(response.json())

    def send_mail(self, sender: str, to: str, subject: str, html: str) -> None:
        """Send an HTML email from ``sender``'s mailbox (needs Mail.Send)."""
        self.request(
            "POST",
            f"/users/{quote(sender)}/sendMail",
            json={
                "message": {
                    "subject": subject,
                    "body": {"contentType": "HTML", "content": html},
                    "toRecipients": [{"emailAddress": {"address": to}}],
                },
                "saveToSentItems": False,
            },
        )

    def delete(self, item_id: str) -> None:
        try:
            self.request("DELETE", self._drive(f"/items/{item_id}"))
        except GraphError as exc:
            if exc.status != 404:
                raise


def _error_message(method: str, url: str, response: requests.Response) -> str:
    try:
        error = response.json().get("error", {})
        detail = error.get("message") or error.get("code") or response.text[:200]
    except ValueError:
        detail = response.text[:200]
    path = urlsplit(url).path
    return f"{method} {path}: HTTP {response.status_code}: {detail}"
