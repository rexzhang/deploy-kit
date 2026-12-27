"""Container registry reference helpers and safe tag pruning."""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.request
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from deploy_kit.config import ImageRef
from deploy_kit.errors import RegistryError, ValidationError

__all__ = [
    "ImageRef",
    "RegistryV2Client",
    "VersionTagPolicy",
    "prune_tags",
    "prune_version_tags",
]

_MANIFEST_TYPES = ", ".join(
    [
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
    ]
)
_NEXT_LINK_RE = re.compile(r"<([^>]+)>;\s*rel=\"?next\"?")
_HTTP_ERROR_MESSAGES = {
    401: "registry authentication failed",
    404: "registry resource not found",
    405: "registry does not allow manifest deletion",
}


def _next_page_path(next_url: str, base: str) -> str:
    if next_url.startswith(base):
        return next_url[len(base) :]
    if next_url.startswith("https://"):
        return next_url[7:]
    return next_url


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
            message = _HTTP_ERROR_MESSAGES.get(exc.code)
            if message is not None:
                raise RegistryError(message) from None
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
                page = _next_page_path(match.group(1), self._base)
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


_ENV_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_COMMIT_RE = re.compile(r"^[0-9a-f]+$")
_VERSION_TIME_FORMAT = "%Y%m%d-%H%M"


@dataclass(frozen=True, slots=True)
class VersionTagPolicy:
    """Naming and retention policy for env-prefixed timestamped image tags."""

    env: str
    retain_count: int = 10

    def __post_init__(self) -> None:
        if not isinstance(self.env, str) or not _ENV_NAME_RE.fullmatch(self.env):
            raise ValidationError("invalid version tag env")
        if (
            isinstance(self.retain_count, bool)
            or not isinstance(self.retain_count, int)
            or self.retain_count < 0
        ):
            raise ValidationError("retain_count must be a non-negative integer")

    def format(self, commit: str, built_at: datetime) -> str:
        """Format ``<env>-<commit>-<YYYYmmdd-HHMM>`` from build identity."""
        if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
            raise ValidationError("invalid version tag commit")
        if built_at.tzinfo is None or built_at.utcoffset() is None:
            raise ValidationError("built_at must be timezone-aware")
        return f"{self.env}-{commit}-{built_at.strftime(_VERSION_TIME_FORMAT)}"

    def select(self, tags: Iterable[str]) -> tuple[str, ...]:
        """Select matching version tags, newest timestamp first."""
        pattern = re.compile(rf"^{re.escape(self.env)}-([0-9a-f]+)-(\d{{8}}-\d{{4}})$")
        matched = [
            (tag, match.group(2))
            for tag in tags
            if (match := pattern.fullmatch(tag)) is not None
        ]
        matched.sort(key=lambda item: item[1], reverse=True)
        return tuple(tag for tag, _ in matched)

    def latest(self, tags: Iterable[str]) -> str | None:
        """Return the newest matching version tag, if any."""
        selected = self.select(tags)
        return selected[0] if selected else None

    def expired(self, tags: Iterable[str]) -> tuple[str, ...]:
        """Return matching version tags outside the retained newest set."""
        return self.select(tags)[self.retain_count :]


def prune_version_tags(
    client: RegistryV2Client,
    policy: VersionTagPolicy,
    *,
    protect: Sequence[str] = (),
) -> tuple[str, ...]:
    """Delete expired version tags while protecting rolling/other tags."""
    expired = policy.expired(client.list_tags())
    return prune_tags(client, delete=expired, protect=protect)
