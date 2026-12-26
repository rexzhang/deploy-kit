"""Container registry reference helpers and safe tag pruning."""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.request
from collections.abc import Sequence
from pathlib import Path

from deploy_kit.docker import ImageRef
from deploy_kit.errors import RegistryError

__all__ = [
    "ImageRef",
    "RegistryV2Client",
    "prune_tags",
]

_MANIFEST_TYPES = ", ".join(
    [
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
    ]
)
_NEXT_LINK_RE = re.compile(r"<([^>]+)>;\s*rel=\"?next\"?")


class RegistryV2Client:
    """Small synchronous Docker Registry v2 HTTP client."""

    def __init__(
        self,
        host: str,
        repo: str,
        *,
        credentials_path: Path | None = None,
        timeout: float = 30.0,
    ) -> None:
        if not host or not repo:
            raise RegistryError("registry host and repository are required")
        self._base = f"https://{host}/v2/{repo}"
        self._timeout = timeout
        self._auth = self._load_auth(
            host,
            (
                credentials_path
                if credentials_path is not None
                else Path.home() / ".docker" / "config.json"
            ),
        )

    @staticmethod
    def _load_auth(host: str, path: Path) -> str | None:
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            auths = payload.get("auths", {})
            if not isinstance(auths, dict):
                return None
            entry = auths.get(host)
            if not isinstance(entry, dict):
                return None
            auth = entry.get("auth")
            if not isinstance(auth, str) or not auth:
                return None
            decoded = base64.b64decode(auth, validate=True)
            if b":" not in decoded:
                raise ValueError
        except (OSError, ValueError, json.JSONDecodeError):
            raise RegistryError("docker registry credentials are malformed") from None
        return f"Basic {auth}"

    def _request(
        self, method: str, url: str, *, page_path: str | None = None
    ) -> tuple[bytes, dict[str, str]]:
        target = f"{self._base}{page_path}" if page_path is not None else url
        request = urllib.request.Request(target, method=method)
        request.add_header("Accept", _MANIFEST_TYPES)
        if self._auth:
            request.add_header("Authorization", self._auth)
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                body = response.read()
                headers = {
                    key.lower(): value for key, value in response.headers.items()
                }
                return body, headers
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise RegistryError("registry authentication failed") from None
            if exc.code == 404:
                raise RegistryError("registry resource not found") from None
            if exc.code == 405:
                raise RegistryError(
                    "registry does not allow manifest deletion"
                ) from None
            raise RegistryError(f"registry request failed (HTTP {exc.code})") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise RegistryError("registry transport failed") from None

    def list_tags(self) -> list[str]:
        tags: list[str] = []
        page: str | None = "/tags/list?n=1000"
        while page:
            body, headers = self._request("GET", "", page_path=page)
            try:
                payload = json.loads(body)
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise RegistryError("registry tags response is invalid") from None
            items = payload.get("tags", []) if isinstance(payload, dict) else None
            if not isinstance(items, list) or any(
                not isinstance(item, str) for item in items
            ):
                raise RegistryError("registry tags response is invalid")
            tags.extend(items)
            link = headers.get("link", "")
            match = _NEXT_LINK_RE.search(link)
            if match:
                next_url = match.group(1)
                prefix = self._base
                page = (
                    next_url[len(prefix) :]
                    if next_url.startswith(prefix)
                    else next_url[7:] if next_url.startswith("https://") else next_url
                )
            else:
                page = None
        return tags

    def get_digest(self, tag: str) -> str:
        if not tag or "/" in tag:
            raise RegistryError("invalid registry tag")
        _, headers = self._request("HEAD", f"{self._base}/manifests/{tag}")
        digest = headers.get("docker-content-digest")
        if not digest:
            raise RegistryError("registry did not return a manifest digest")
        return digest

    def delete_manifest(self, digest: str) -> None:
        if not digest.startswith("sha256:"):
            raise RegistryError("invalid manifest digest")
        self._request("DELETE", f"{self._base}/manifests/{digest}")


def prune_tags(
    client: RegistryV2Client,
    *,
    delete: Sequence[str],
    protect: Sequence[str] = (),
) -> tuple[str, ...]:
    """Delete manifests only when no retained/protected tag shares their digest."""
    delete_list = list(dict.fromkeys(delete))
    protect_list = list(dict.fromkeys(protect))
    if not delete_list:
        return ()
    existing = set(client.list_tags())
    requested = set(delete_list) | set(protect_list)
    missing = sorted(requested - existing)
    if missing:
        raise RegistryError("requested registry tag does not exist")
    protected_tags = (existing - set(delete_list)) | set(protect_list)
    protected_digests: set[str] = set()
    delete_digests: dict[str, list[str]] = {}
    # Resolve every tag before issuing the first DELETE.
    for tag in sorted(existing):
        digest = client.get_digest(tag)
        if tag in protected_tags:
            protected_digests.add(digest)
        if tag in delete_list:
            delete_digests.setdefault(digest, []).append(tag)
    deleted_tags: list[str] = []
    for digest, tags in delete_digests.items():
        if digest in protected_digests:
            continue
        client.delete_manifest(digest)
        deleted_tags.extend(sorted(tags))
    return tuple(sorted(deleted_tags))
