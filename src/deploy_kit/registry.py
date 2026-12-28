"""Container registry reference helpers and safe tag pruning.

``ImageRef`` is re-exported from ``deploy_kit.config`` for convenience and is
the same class used by the registry and Docker modules.

Repository guide: https://gitea.h.rexzhang.com:55555/rex/deploy-kit/src/branch/main/docs/containers.md
"""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.request
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from deploy_kit.config import ImageRef
from deploy_kit.errors import RegistryError, ValidationError

__all__ = [
    "ImageRef",
    "RegistryV2Client",
    "VersionTag",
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
    """Small synchronous Docker Registry v2 HTTP client.

    Requests target ``https://<host>/v2/<repo>``. If Docker credentials exist
    for ``host`` in ``~/.docker/config.json`` (or ``credentials_path``), their
    Basic auth value is loaded once and sent with requests. Missing or
    non-string credential entries mean unauthenticated requests; unreadable
    files, malformed JSON, invalid base64, or auth values without a colon
    raise ``RegistryError``.
    """

    def __init__(
        self,
        host: str,
        repo: str,
        *,
        credentials_path: Path | None = None,
        timeout: float = 30.0,
    ) -> None:
        """Create a client for ``host`` and repository ``repo``.

        ``credentials_path`` defaults to ``~/.docker/config.json`` and
        ``timeout`` is applied to each HTTP request. Raises ``RegistryError``
        for empty host/repository or malformed registry credentials.
        """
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
        """Return all repository tag names by paginating the tags endpoint.

        Requests use ``n=1000`` pages and follow ``Link: rel="next"`` headers.
        The response must be a JSON object whose ``tags`` value is a list of
        strings; otherwise ``RegistryError`` is raised. Transport and HTTP
        failures propagate as ``RegistryError`` without automatic retries.
        """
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
        """Return the manifest digest for a tag using a ``HEAD`` request.

        Rejects an empty tag or a tag containing ``/``. Requires the
        ``docker-content-digest`` response header and raises ``RegistryError``
        when it is missing or the request fails.
        """
        if not tag or "/" in tag:
            raise RegistryError("invalid registry tag")
        _, headers = self._request("HEAD", f"{self._base}/manifests/{tag}")
        digest = headers.get("docker-content-digest")
        if not digest:
            raise RegistryError("registry did not return a manifest digest")
        return digest

    def delete_manifest(self, digest: str) -> None:
        """Delete the manifest identified by a ``sha256:`` digest.

        Raises ``RegistryError`` for an invalid digest, authentication or
        unsupported-method HTTP failures, other HTTP errors, and transport
        failures. It never retries automatically.
        """
        if not digest.startswith("sha256:"):
            raise RegistryError("invalid manifest digest")
        self._request("DELETE", f"{self._base}/manifests/{digest}")


def prune_tags(
    client: RegistryV2Client,
    *,
    delete: Sequence[str],
    protect: Sequence[str] = (),
) -> tuple[str, ...]:
    """Delete tag manifests only when no retained or protected tag shares a digest.

    With an empty ``delete`` sequence this returns ``()`` without making
    registry calls. Otherwise it lists all tags and requires every requested
    delete/protect tag to exist before any deletion. It resolves digests for
    every existing tag before the first ``DELETE``; any digest still used by a
    non-delete tag or a ``protect`` tag is skipped. ``delete`` and ``protect``
    inputs are deduplicated while preserving order.

    Returns sorted unique names of tags whose manifest was actually deleted.
    Raises ``RegistryError`` for missing requested tags or registry client
    failures.
    """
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
class VersionTag:
    """Parsed env-prefixed timestamped image tag.

    ``env`` is the policy environment name, ``commit`` is a lowercase
    hexadecimal commit prefix, and ``built_at`` is timezone-aware with the
    encoded fixed UTC offset.
    """

    env: str
    commit: str
    built_at: datetime


def _format_offset(offset: timedelta) -> str:
    total_seconds = int(offset.total_seconds())
    if offset.microseconds or total_seconds % 60:
        raise ValidationError("built_at offset must be whole minutes")
    if abs(total_seconds) >= 24 * 60 * 60:
        raise ValidationError("built_at offset is out of range")
    if total_seconds == 0:
        return "Z"
    minutes = abs(total_seconds) // 60
    sign = "p" if total_seconds > 0 else "m"
    return f"{sign}{minutes // 60:02d}{minutes % 60:02d}"


@dataclass(frozen=True, slots=True)
class VersionTagPolicy:
    """Naming and retention policy for env-prefixed timestamped image tags.

    ``env`` must match ``^[A-Za-z0-9][A-Za-z0-9_.-]*$`` and ``retain_count``
    must be a non-negative integer (booleans are rejected). Tags encode local
    wall-clock minute time plus a UTC offset suffix.
    """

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
        """Format an env-prefixed tag with local minute and encoded offset.

        ``commit`` must be lowercase hexadecimal. ``built_at`` must be
        timezone-aware with a whole-minute offset whose magnitude is less than
        24 hours. The local wall-clock ``YYYYmmdd-HHMM`` is preserved at
        minute precision, followed by ``Z`` for UTC, ``pHHMM`` for positive
        offsets, or ``mHHMM`` for negative offsets. Seconds and microseconds
        are dropped. Raises ``ValidationError`` for invalid inputs.
        """
        if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
            raise ValidationError("invalid version tag commit")
        offset = built_at.utcoffset()
        if built_at.tzinfo is None or offset is None:
            raise ValidationError("built_at must be timezone-aware")
        return (
            f"{self.env}-{commit}-"
            f"{built_at.strftime(_VERSION_TIME_FORMAT)}{_format_offset(offset)}"
        )

    def parse(self, tag: str) -> VersionTag | None:
        """Parse a matching version tag, or return ``None`` for unrelated input.

        Only the current format ``<env>-<commit>-YYYYmmdd-HHMM<offset>`` with
        this policy's environment is recognized. Legacy offsetless tags,
        malformed calendar dates/times, and non-canonical zero offsets are
        ignored by returning ``None``; the method does not raise for malformed
        input. The returned datetime has a fixed-offset timezone.
        """
        if not isinstance(tag, str):
            return None
        pattern = re.compile(
            rf"^{re.escape(self.env)}-([0-9a-f]+)-" r"(\d{8})-(\d{4})(Z|[pm]\d{4})$"
        )
        match = pattern.fullmatch(tag)
        if match is None:
            return None
        date_text, time_text, suffix = match.groups()[1:]
        try:
            naive = datetime.strptime(f"{date_text}{time_text}", "%Y%m%d%H%M")
        except ValueError:
            return None
        if suffix == "Z":
            offset = timedelta(0)
        else:
            hours = int(suffix[1:3])
            minutes = int(suffix[3:5])
            if hours > 23 or minutes > 59:
                return None
            total_minutes = hours * 60 + minutes
            if total_minutes == 0:
                return None
            if suffix[0] == "p":
                offset = timedelta(minutes=total_minutes)
            else:
                offset = -timedelta(minutes=total_minutes)
        try:
            built_at = naive.replace(tzinfo=timezone(offset))
        except ValueError:
            return None
        return VersionTag(env=self.env, commit=match.group(1), built_at=built_at)

    def select(self, tags: Iterable[str]) -> tuple[str, ...]:
        """Select matching version tags ordered by newest absolute instant first.

        Tags that do not parse under this policy are excluded. Equal instants
        are ordered deterministically by reverse raw tag string. Returns an
        immutable tuple of original tag strings.
        """
        matched: list[tuple[str, VersionTag]] = []
        for tag in tags:
            parsed = self.parse(tag)
            if parsed is not None:
                matched.append((tag, parsed))
        matched.sort(key=lambda item: (item[1].built_at, item[0]), reverse=True)
        return tuple(tag for tag, _ in matched)

    def latest(self, tags: Iterable[str]) -> str | None:
        """Return the newest matching version tag, or ``None`` when none match."""
        selected = self.select(tags)
        return selected[0] if selected else None

    def expired(self, tags: Iterable[str]) -> tuple[str, ...]:
        """Return matching version tags outside the retained newest set.

        Uses the ``select`` ordering and slices from ``retain_count`` onward;
        a retain count of zero expires all matching tags.
        """
        return self.select(tags)[self.retain_count :]


def prune_version_tags(
    client: RegistryV2Client,
    policy: VersionTagPolicy,
    *,
    protect: Sequence[str] = (),
) -> tuple[str, ...]:
    """Delete expired version tags while protecting rolling and other tags.

    Lists tags, computes expansion via ``VersionTagPolicy.expired``, and
    delegates to ``prune_tags``. Every tag in ``protect`` must exist, and all
    tags outside the expired set are also protected from digest deletion.
    Legacy or non-matching tags are never selected for deletion. Returns the
    sorted deleted tag names.
    """
    expired = policy.expired(client.list_tags())
    return prune_tags(client, delete=expired, protect=protect)
