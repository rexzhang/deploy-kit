"""Normalized deploy.toml configuration models and loaders.

Repository guide: https://github.com/rexzhang/deploy-kit/blob/main/docs/config.md
"""

import math
import re
import shlex
import tomllib
import types
from collections.abc import Mapping, Sequence
from dataclasses import (
    MISSING,
    Field,
    dataclass,
    field,
    fields,
    is_dataclass,
)
from enum import Enum, StrEnum
from pathlib import Path
from typing import (
    Any,
    Generic,
    Self,
    TypeVar,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)

from dataclass_wizard import fromdict

from deploy_kit.errors import ConfigError, ValidationError
from deploy_kit.paths import (
    path_expr,
    validate_absolute_path,
    validate_home_or_absolute_path,
)
from deploy_kit.ssh import SshTarget, parse_ssh_jump

__all__ = [
    "BuildConfigAbc",
    "ClickHouseConfigAbc",
    "Compressor",
    "DEFAULT_BASE_IMAGE",
    "DEFAULT_CONTAINER_ENV_FILE",
    "DEFAULT_CONTAINER_NAME_TEMPLATE",
    "DEFAULT_CONTAINER_NETWORK",
    "DEFAULT_CONTAINER_PLATFORM",
    "DEFAULT_CONTAINER_RESTART_POLICY",
    "DEFAULT_HEALTHCHECK_OPTIONS",
    "DEFAULT_PG_IMAGE",
    "DEFAULT_REPLICA_CONTAINER_NAME_TEMPLATE",
    "ContainerConfigAbc",
    "ContainerDeliveryConfigAbc",
    "ContainerDeliveryOverrideConfigAbc",
    "ContainerMount",
    "DeploymentContext",
    "DeliveryMode",
    "DeployConfigAbc",
    "DeployEnv",
    "EnvConfigAbc",
    "PullPolicy",
    "ReinstallMode",
    "UninstallFailurePolicy",
    "EnvContainerConfigAbc",
    "EnvContainerOverridesConfigAbc",
    "EnvSshConfigAbc",
    "ImageRef",
    "PostgresConfigAbc",
    "RegistryConfigAbc",
    "SystemdConfigAbc",
    "WheelBuildConfigAbc",
    "WheelConfigAbc",
    "WheelDeliveryConfigAbc",
    "WheelDeliveryOverrideConfigAbc",
    "WheelPackageConfigAbc",
    "WheelPackagesConfigAbc",
    "default_deploy_roles",
    "parse_roles",
    "parse_wheel_packages",
    "render_command_template",
    "require_absolute_path",
    "resolve_wheel_config",
    "resolve_wheel_packages",
    "select_deploy_roles",
    "select_wheel_packages",
    "validate_container_name",
    "validate_container_roles",
]

_T = TypeVar("_T")
_TConfig = TypeVar("_TConfig")
# Shared cross-project defaults; consumers import these values instead of copying them.
DEFAULT_BASE_IMAGE = "python:3.15-alpine"
DEFAULT_PG_IMAGE = "postgres:18-alpine"
DEFAULT_HEALTHCHECK_OPTIONS = " --health-interval 60s --health-timeout 10s --health-retries 3 --health-start-period 60s"
DEFAULT_CONTAINER_ENV_FILE = "container.env"
DEFAULT_CONTAINER_NETWORK = "bridge"
DEFAULT_CONTAINER_PLATFORM = "linux/amd64"
DEFAULT_CONTAINER_RESTART_POLICY = "unless-stopped"
DEFAULT_CONTAINER_NAME_TEMPLATE = "{project}-{env}-{role}"
DEFAULT_REPLICA_CONTAINER_NAME_TEMPLATE = "{project}-{env}-{role}-{instance}"
_CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_TEnum = TypeVar("_TEnum", bound=StrEnum)


def validate_container_name(name: str) -> str:
    """Validate one Docker container name against the kit's safe name subset.

    Requires a non-empty string matching ``^[A-Za-z0-9][A-Za-z0-9_.-]*$``.
    Returns the validated name or raises ``ValidationError``.
    """
    if not isinstance(name, str) or not _CONTAINER_NAME_RE.fullmatch(name):
        raise ValidationError("invalid container name")
    return name


def require_absolute_path(value: str, field_path: str) -> str:
    """Validate a normalized POSIX absolute path for one configuration field.

    Uses `validate_absolute_path` and converts `ValidationError` into
    `ConfigError` with `field_path` and a fixed reason. Returns the normalized
    path.
    """
    try:
        return validate_absolute_path(value)
    except ValidationError:
        raise ConfigError(f"{field_path}: must be a POSIX absolute path") from None


def _coerce_enum(value: object, enum_cls: type[_TEnum], path: str) -> _TEnum:
    if isinstance(value, enum_cls):
        return value
    if isinstance(value, str):
        try:
            return enum_cls(value)
        except ValueError:
            pass
    raise ConfigError(f"{path}: invalid value")


def _is_positive_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    number = float(value)
    return math.isfinite(number) and number > 0


_DIST_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")


def _normalize_dist_name(value: str) -> str:
    return value.lower().replace("-", "_").replace(".", "_")


def _require_wheel_package_name(name: object, path: str) -> str:
    if not isinstance(name, str) or not name:
        raise ConfigError(f"{path}: invalid package name")
    if any(character.isspace() or character == "," for character in name):
        raise ConfigError(f"{path}: invalid package name")
    return name


def _validate_wheel_dependencies(raw: object, path: str) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        raise ConfigError(f"{path}: must be an array")
    dependencies: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        item_path = f"{path}[{index}]"
        _require_wheel_package_name(item, item_path)
        if item in seen:
            raise ConfigError(f"{item_path}: duplicate package name")
        seen.add(item)
        dependencies.append(item)
    return tuple(dependencies)


def _require_wheel_dist_name(
    package: "WheelPackageConfigAbc",
    path: str,
) -> str:
    dist_name = package.build.dist_name
    if not dist_name:
        raise ConfigError(f"{path}.build.dist_name: required")
    if not _DIST_NAME_RE.fullmatch(dist_name):
        raise ConfigError(f"{path}.build.dist_name: invalid distribution name")
    return dist_name


def _validate_wheel_dependency_graph(
    packages: Mapping[str, "WheelPackageConfigAbc"],
    path: str,
) -> None:
    states: dict[str, int] = {}

    def visit(name: str) -> None:
        state = states.get(name, 0)
        if state == 1:
            raise ConfigError(f"{path}.{name}.dependencies: dependency cycle")
        if state == 2:
            return
        states[name] = 1
        package = packages[name]
        for index, dependency in enumerate(package.dependencies):
            item_path = f"{path}.{name}.dependencies[{index}]"
            if dependency == name:
                raise ConfigError(f"{item_path}: self reference")
            if dependency not in packages:
                raise ConfigError(f"{item_path}: unknown package")
            visit(dependency)
        states[name] = 2

    for package_name in packages:
        visit(package_name)


class DeliveryMode(StrEnum):
    """How built images are delivered to the target environment.

    ``registry`` pushes and pulls through a registry, ``stream`` pipes the image
    directly over SSH, and ``local`` keeps delivery on the local host.
    """

    REGISTRY = "registry"
    STREAM = "stream"
    LOCAL = "local"


class Compressor(StrEnum):
    """Compression codec used when streaming an image directly to a host."""

    ZSTD = "zstd"
    GZIP = "gzip"


class DeployEnv(StrEnum):
    """Conventional environment names for project CLI choices and TOML layouts."""

    LOCAL = "local"
    DEV = "dev"
    TEST = "test"
    UAT = "uat"
    PRD = "prd"


class PullPolicy(StrEnum):
    """Whether and how the shared base image is pulled before a Docker build."""

    SKIP = "skip"
    WARN = "warn"
    CHECK = "check"


class ReinstallMode(StrEnum):
    """When to uninstall an existing wheel before installing the new one."""

    SAME_VERSION = "same_version"
    ALWAYS = "always"
    NEVER = "never"


class UninstallFailurePolicy(StrEnum):
    """Whether an uninstall failure aborts or only warns during wheel deployment."""

    ABORT = "abort"
    WARN = "warn"


@dataclass(frozen=True, slots=True)
class RegistryConfigAbc:
    """Registry coordinates and tag selection for project images.

    ``host``, ``namespace``, and ``image`` are required when resolving an image
    reference. ``untagged_env`` names the environment whose image omits a tag
    (``prd`` by default).
    """

    host: str = ""
    namespace: str = ""
    image: str = ""
    untagged_env: str = "prd"

    def require_components(self, path: str = "container.registry") -> None:
        """Require host, namespace, and image, raising ConfigError at ``path``."""
        if not self.host:
            raise ConfigError(f"{path}.host: required")
        if not self.namespace:
            raise ConfigError(f"{path}.namespace: required")
        if not self.image:
            raise ConfigError(f"{path}.image: required")


@dataclass(frozen=True, slots=True)
class ImageRef:
    """Fully qualified image reference; an empty tag omits the colon.

    Host, namespace, image, and any tag must be non-empty and must not contain
    whitespace or the shell-sensitive characters NUL, quotes, semicolon, or
    dollar sign. Construction failures raise ``ValidationError``.
    """

    host: str
    namespace: str
    image: str
    tag: str | None = None

    def __post_init__(self) -> None:
        for value in (self.host, self.namespace, self.image):
            if not value or any(ch.isspace() or ch in "\x00'\";$`" for ch in value):
                raise ValidationError("invalid image reference component")
        if self.tag is not None and (
            not self.tag or any(ch.isspace() or ch in "\x00'\";$`" for ch in self.tag)
        ):
            raise ValidationError("invalid image tag")

    @classmethod
    def for_env(
        cls,
        registry: RegistryConfigAbc,
        env: str,
        *,
        tag: str | None = None,
    ) -> "ImageRef":
        """Build an image reference for ``env`` from validated registry settings.

        An explicit ``tag`` wins; otherwise ``env`` equals ``untagged_env``
        selects no tag and all other environments use the environment name.
        Invalid references are reported as ``ConfigError``.
        """
        registry.require_components()
        if tag is not None:
            selected_tag: str | None = tag
        elif env == registry.untagged_env:
            selected_tag = None
        else:
            selected_tag = env
        try:
            return cls(registry.host, registry.namespace, registry.image, selected_tag)
        except ValidationError:
            raise ConfigError("container.registry: invalid image reference") from None

    def full_name(self) -> str:
        """Return ``host/namespace/image[:tag]``, omitting the colon when untagged."""
        base = f"{self.host}/{self.namespace}/{self.image}"
        return base if self.tag is None else f"{base}:{self.tag}"


@dataclass(frozen=True, slots=True)
class BuildConfigAbc:
    """Settings for building an environment image from a shared base image.

    ``build_args`` contains ordered ``(key, value)`` pairs. ``pull_base`` and
    ``prune`` accept policy values or their matching TOML strings and are coerced
    during construction; invalid values raise ``ConfigError`` with their field
    paths. ``base_image`` is required when the build pulls or inspects a base.
    """

    base_image: str = ""
    platform: str = DEFAULT_CONTAINER_PLATFORM
    build_args: tuple[tuple[str, str], ...] = ()
    pull_base: PullPolicy = PullPolicy.WARN
    pull_base_quiet: bool = False
    inspect_base: bool = False
    prune: PullPolicy = PullPolicy.SKIP
    prune_quiet: bool = False
    pre_commands: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "pull_base",
            _coerce_enum(self.pull_base, PullPolicy, "container.build.pull_base"),
        )
        object.__setattr__(
            self,
            "prune",
            _coerce_enum(self.prune, PullPolicy, "container.build.prune"),
        )


@dataclass(frozen=True, slots=True)
class PostgresConfigAbc:
    """PostgreSQL deployment settings nested at ``env.<env>.postgres``.

    ``admin_database_uri`` is excluded from repr and required by admin backup
    and restore operations. ``restore_target_db`` selects the staging database;
    ``migration_table`` defaults to the Django migration ledger name.
    """

    image: str = DEFAULT_PG_IMAGE
    admin_database_uri: str = field(default="", repr=False)
    restore_target_db: str = ""
    keep_days: int = 10
    migration_table: str = "django_migrations"


@dataclass(frozen=True, slots=True)
class ClickHouseConfigAbc:
    """ClickHouse backup and restore settings nested at ``env.<env>.clickhouse``.

    ``backup_container_dir`` is the backup path visible inside the one-shot
    container. Timeout fields must be positive finite numbers.
    """

    backup_container_dir: str = "/backups"
    schema_timeout: float = field(default=600.0, metadata={"positive": True})
    backup_timeout: float = field(default=7200.0, metadata={"positive": True})
    restore_timeout: float = field(default=7200.0, metadata={"positive": True})


def _deployment_container_name(app_name: str, env: str, role: str) -> str:
    return f"{app_name}-{env}-{role}"


@dataclass(frozen=True, slots=True)
class DeploymentContext:
    """Runtime identity and backup context independent of database config fields.

    ``app_name``, ``env_name``, and ``workpath`` identify the deployment;
    ``application_containers`` names containers that must be stopped for restore
    checks; backup path fields resolve the shared backup directory.
    """

    app_name: str
    env_name: str
    workpath: str
    network: str = DEFAULT_CONTAINER_NETWORK
    env_file: str = DEFAULT_CONTAINER_ENV_FILE
    application_containers: tuple[str, ...] = ()
    backups_path: str = ""
    backups_dir_name: str = "backups"

    def container_name(self, role: str) -> str:
        """Return the deterministic container name ``{app_name}-{env_name}-{role}``."""
        return _deployment_container_name(self.app_name, self.env_name, role)

    @property
    def backup_host_path(self) -> str:
        """Return the backup directory host path for ``ContainerMount.source``.

        An absolute or ``~`` prefixed ``backups_path`` is returned as
        configured; otherwise ``backups_path or backups_dir_name or
        "backups"`` is joined under the deployment workpath, returning
        ``/{raw}`` when the workpath is empty.
        """
        raw = self.backups_path or self.backups_dir_name or "backups"
        if raw.startswith(("/", "~")):
            return raw
        work = self.workpath.rstrip("/")
        return f"{work}/{raw}" if work else f"/{raw}"


@dataclass(frozen=True, slots=True)
class EnvSshConfigAbc:
    """SSH connection settings for one environment at ``env.<env>.ssh``.

    Port must be in 1..65535. Credential fields are excluded from repr and
    equality; empty strings become ``None`` when building an ``SshTarget``.
    """

    host: str = ""
    port: int = field(default=22, metadata={"port": True})
    user: str = ""
    known_hosts: str = ""
    jump: str = ""
    client_keys: tuple[str, ...] = ()
    ssh_password: str = field(default="", repr=False, compare=False)
    key_passphrase: str = field(default="", repr=False, compare=False)
    sudo_password: str = field(default="", repr=False, compare=False)
    use_sudo: bool = False
    load_ssh_config: bool = True


@dataclass(frozen=True, slots=True)
class ContainerDeliveryConfigAbc:
    """Effective container delivery settings.

    Defaults come from top-level ``container.delivery``. ``mode`` and
    ``compressor`` accept enum values or matching TOML strings and are coerced
    during construction; invalid values raise ``ConfigError``.
    ``restart_command`` is an optional command template that replaces automatic
    container recreation.
    """

    mode: DeliveryMode = DeliveryMode.REGISTRY
    compressor: Compressor = Compressor.ZSTD
    remote_load_command: str = ""
    remote_pull: bool = True
    remote_pull_platform: str = DEFAULT_CONTAINER_PLATFORM
    restart_command: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "mode",
            _coerce_enum(self.mode, DeliveryMode, "container.delivery.mode"),
        )
        object.__setattr__(
            self,
            "compressor",
            _coerce_enum(self.compressor, Compressor, "container.delivery.compressor"),
        )


@dataclass(frozen=True, slots=True)
class ContainerDeliveryOverrideConfigAbc:
    """Field-level delivery overrides at ``env.<env>.container.delivery``.

    ``None`` means inherit the corresponding value from top-level
    ``container.delivery``. Non-None ``mode`` and ``compressor`` values accept
    enum values or matching TOML strings; invalid values raise ``ConfigError``.
    """

    mode: DeliveryMode | None = None
    compressor: Compressor | None = None
    remote_load_command: str | None = None
    remote_pull: bool | None = None
    remote_pull_platform: str | None = None
    restart_command: str | None = None

    def __post_init__(self) -> None:
        if self.mode is not None:
            object.__setattr__(
                self,
                "mode",
                _coerce_enum(self.mode, DeliveryMode, "env.container.delivery.mode"),
            )
        if self.compressor is not None:
            object.__setattr__(
                self,
                "compressor",
                _coerce_enum(
                    self.compressor,
                    Compressor,
                    "env.container.delivery.compressor",
                ),
            )


@dataclass(frozen=True, slots=True)
class EnvContainerOverridesConfigAbc:
    """Environment container overrides at ``env.<env>.container``.

    Currently holds field-level ``delivery`` overrides. This singular table is
    distinct from ``containers``, which maps role names to container specs.
    """

    delivery: ContainerDeliveryOverrideConfigAbc = field(
        default_factory=ContainerDeliveryOverrideConfigAbc
    )


@dataclass(frozen=True, slots=True)
class SystemdConfigAbc:
    """systemd unit destinations nested at ``env.<env>.systemd``.

    ``unit_dir`` is the final unit directory and ``tmp_dir`` is the remote
    staging parent; both require normalized absolute paths when used.
    """

    unit_dir: str = "/etc/systemd/system"
    tmp_dir: str = "/tmp"


@dataclass(frozen=True, slots=True)
class WheelDeliveryConfigAbc:
    """Effective wheel upload and installation settings.

    ``reinstall`` and ``uninstall_failure`` accept enum values or matching TOML
    strings. Timeout fields must be positive finite numbers when set. Command
    lists run around installation; restart/verify lists name systemd services.
    ``pip_command`` overrides the interpreter-derived pip invocation.
    """

    remote_dir: str = ""
    remote_python: str = "python3"
    venv_path: str = ""
    pip_command: tuple[str, ...] | None = None
    pip_args: tuple[str, ...] = ()
    reinstall: ReinstallMode = ReinstallMode.SAME_VERSION
    uninstall_failure: UninstallFailurePolicy = UninstallFailurePolicy.ABORT
    pip_timeout: float | None = field(default=None, metadata={"positive": True})
    command_timeout: float | None = field(default=None, metadata={"positive": True})
    upload_timeout: float | None = field(default=None, metadata={"positive": True})
    pre_install_commands: tuple[str, ...] = ()
    post_install_commands: tuple[str, ...] = ()
    restart_services: tuple[str, ...] = ()
    verify_services: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "reinstall",
            _coerce_enum(self.reinstall, ReinstallMode, "wheel.delivery.reinstall"),
        )
        object.__setattr__(
            self,
            "uninstall_failure",
            _coerce_enum(
                self.uninstall_failure,
                UninstallFailurePolicy,
                "wheel.delivery.uninstall_failure",
            ),
        )
        for name in ("pip_timeout", "command_timeout", "upload_timeout"):
            value: object = getattr(self, name)
            if value is not None and not _is_positive_number(value):
                raise ConfigError(f"wheel.delivery.{name}: must be a positive number")


@dataclass(frozen=True, slots=True)
class WheelDeliveryOverrideConfigAbc:
    """Field-level wheel delivery overrides at ``env.<env>.wheel.packages.<name>.delivery``.

    ``None`` inherits the environment-level ``env.<env>.wheel.delivery`` value.
    Non-None enum fields accept enum members or matching TOML strings. Explicit
    empty strings and empty tuples remain effective overrides.
    """

    remote_dir: str | None = None
    remote_python: str | None = None
    venv_path: str | None = None
    pip_command: tuple[str, ...] | None = None
    pip_args: tuple[str, ...] | None = None
    reinstall: ReinstallMode | None = None
    uninstall_failure: UninstallFailurePolicy | None = None
    pip_timeout: float | None = field(default=None, metadata={"positive": True})
    command_timeout: float | None = field(default=None, metadata={"positive": True})
    upload_timeout: float | None = field(default=None, metadata={"positive": True})
    pre_install_commands: tuple[str, ...] | None = None
    post_install_commands: tuple[str, ...] | None = None
    restart_services: tuple[str, ...] | None = None
    verify_services: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if self.reinstall is not None:
            object.__setattr__(
                self,
                "reinstall",
                _coerce_enum(
                    self.reinstall,
                    ReinstallMode,
                    "wheel.packages.delivery.reinstall",
                ),
            )
        if self.uninstall_failure is not None:
            object.__setattr__(
                self,
                "uninstall_failure",
                _coerce_enum(
                    self.uninstall_failure,
                    UninstallFailurePolicy,
                    "wheel.packages.delivery.uninstall_failure",
                ),
            )
        for name in ("pip_timeout", "command_timeout", "upload_timeout"):
            value: object = getattr(self, name)
            if value is not None and not _is_positive_number(value):
                raise ConfigError(
                    f"wheel.packages.delivery.{name}: must be a positive number"
                )


@dataclass(frozen=True, slots=True)
class WheelBuildConfigAbc:
    """Wheel build settings for one package.

    ``repo_dir`` may be omitted or empty; relative TOML paths are resolved
    against the configuration file directory. ``build_command`` overrides the
    default ``python -m build --wheel`` invocation.
    """

    dist_name: str = ""
    repo_dir: Path | None = None
    build_command: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class WheelPackageConfigAbc:
    """One wheel package declaration at ``env.<env>.wheel.packages.<name>``.

    ``dependencies`` lists sibling package keys in the same environment that
    are deployed first. Entries must be non-empty, unique package names;
    existence and cycles are validated by ``WheelPackagesConfigAbc.validate``.
    """

    build: WheelBuildConfigAbc = field(default_factory=WheelBuildConfigAbc)
    delivery: WheelDeliveryOverrideConfigAbc = field(
        default_factory=WheelDeliveryOverrideConfigAbc
    )
    dependencies: tuple[str, ...] = ()
    deploy_by_default: bool = True

    def __post_init__(self) -> None:
        dependencies = _validate_wheel_dependencies(
            self.dependencies,
            path="wheel.packages.dependencies",
        )
        object.__setattr__(self, "dependencies", dependencies)


@dataclass(frozen=True, slots=True)
class WheelConfigAbc:
    """Resolved single-package wheel configuration.

    Returned by ``resolve_wheel_config`` and ``resolve_wheel_packages`` and
    accepted by the wheel build, upload, install, and version helpers.
    """

    build: WheelBuildConfigAbc = field(default_factory=WheelBuildConfigAbc)
    delivery: WheelDeliveryConfigAbc = field(default_factory=WheelDeliveryConfigAbc)


@dataclass(frozen=True, slots=True)
class WheelPackagesConfigAbc:
    """Wheel deployment settings at ``env.<env>.wheel``.

    ``delivery`` holds environment-level delivery defaults; ``packages`` maps
    package keys to declarations in deployment order. Static package fields and
    the dependency graph are validated by ``validate(path)``.
    """

    delivery: WheelDeliveryConfigAbc = field(default_factory=WheelDeliveryConfigAbc)
    packages: dict[str, WheelPackageConfigAbc] = field(default_factory=dict)

    def validate(self, path: str = "wheel") -> None:
        packages_path = f"{path}.packages"
        for name, package in self.packages.items():
            package_path = f"{packages_path}.{name}"
            _require_wheel_package_name(name, package_path)
            _require_wheel_dist_name(package, package_path)
        _validate_wheel_dependency_graph(self.packages, packages_path)


def parse_wheel_packages(
    spec: str,
    config: WheelPackagesConfigAbc,
) -> tuple[str, ...] | None:
    """Parse a comma-separated package selection for CLI options.

    Empty segments and surrounding whitespace are ignored. A blank spec returns
    ``None`` to select the environment's default packages. Unknown names raise
    ``ConfigError`` listing the configured package keys.
    """
    selected = tuple(item.strip() for item in spec.split(",") if item.strip())
    if not selected:
        return None
    available = ", ".join(config.packages) or "(none)"
    unknown = [item for item in selected if item not in config.packages]
    if unknown:
        raise ConfigError(
            f"wheel.packages: unknown packages: {', '.join(unknown)}; "
            f"available: {available}"
        )
    return selected


def _validate_wheel_selection_config(
    config: WheelPackagesConfigAbc,
    requested: Sequence[str],
    *,
    path: str,
) -> None:
    for name in requested:
        _require_wheel_package_name(name, f"{path}.{name}")
    _validate_wheel_dependency_graph(config.packages, path)


def select_wheel_packages(
    config: WheelPackagesConfigAbc,
    packages: Sequence[str] | None = None,
) -> tuple[str, ...]:
    """Return dependency-ordered package keys for a selection.

    ``packages=None`` or an empty sequence selects every ``deploy_by_default``
    package in declaration order. Explicit selections must contain non-empty,
    unique configured package keys and may include ``deploy_by_default=False``
    packages. Sibling dependencies are expanded depth-first in declared order
    before their dependents. Duplicate normalized ``build.dist_name`` values
    within the expanded selection raise ``ConfigError``.
    """
    if packages is None or len(packages) == 0:
        requested = [
            name
            for name, package in config.packages.items()
            if package.deploy_by_default
        ]
        if not requested:
            raise ConfigError("wheel.packages: no deployable packages")
    else:
        available = ", ".join(config.packages) or "(none)"
        requested_list: list[str] = []
        seen_requested: set[str] = set()
        for index, item in enumerate(packages):
            item_path = f"wheel.packages[{index}]"
            _require_wheel_package_name(item, item_path)
            if item in seen_requested:
                raise ConfigError(f"{item_path}: duplicate package: {item}")
            if item not in config.packages:
                raise ConfigError(
                    f"{item_path}: unknown package: {item}; available: {available}"
                )
            seen_requested.add(item)
            requested_list.append(item)
        requested = requested_list
    _validate_wheel_selection_config(config, requested, path="wheel.packages")
    ordered: list[str] = []
    started: set[str] = set()

    def visit(name: str) -> None:
        if name in started:
            return
        started.add(name)
        for dependency in config.packages[name].dependencies:
            visit(dependency)
        ordered.append(name)

    for name in requested:
        visit(name)
    seen_dist: dict[str, str] = {}
    for name in ordered:
        package_path = f"wheel.packages.{name}"
        _require_wheel_package_name(name, package_path)
        dist_name = _require_wheel_dist_name(config.packages[name], package_path)
        normalized = _normalize_dist_name(dist_name)
        if normalized in seen_dist:
            raise ConfigError(
                f"{package_path}.build.dist_name: duplicate distribution name: "
                f"{dist_name}"
            )
        seen_dist[normalized] = name
    return tuple(ordered)


def _resolve_wheel_delivery(
    defaults: WheelDeliveryConfigAbc,
    override: WheelDeliveryOverrideConfigAbc,
) -> WheelDeliveryConfigAbc:
    return WheelDeliveryConfigAbc(
        remote_dir=(
            defaults.remote_dir if override.remote_dir is None else override.remote_dir
        ),
        remote_python=(
            defaults.remote_python
            if override.remote_python is None
            else override.remote_python
        ),
        venv_path=(
            defaults.venv_path if override.venv_path is None else override.venv_path
        ),
        pip_command=(
            defaults.pip_command
            if override.pip_command is None
            else override.pip_command
        ),
        pip_args=defaults.pip_args if override.pip_args is None else override.pip_args,
        reinstall=(
            defaults.reinstall if override.reinstall is None else override.reinstall
        ),
        uninstall_failure=(
            defaults.uninstall_failure
            if override.uninstall_failure is None
            else override.uninstall_failure
        ),
        pip_timeout=(
            defaults.pip_timeout
            if override.pip_timeout is None
            else override.pip_timeout
        ),
        command_timeout=(
            defaults.command_timeout
            if override.command_timeout is None
            else override.command_timeout
        ),
        upload_timeout=(
            defaults.upload_timeout
            if override.upload_timeout is None
            else override.upload_timeout
        ),
        pre_install_commands=(
            defaults.pre_install_commands
            if override.pre_install_commands is None
            else override.pre_install_commands
        ),
        post_install_commands=(
            defaults.post_install_commands
            if override.post_install_commands is None
            else override.post_install_commands
        ),
        restart_services=(
            defaults.restart_services
            if override.restart_services is None
            else override.restart_services
        ),
        verify_services=(
            defaults.verify_services
            if override.verify_services is None
            else override.verify_services
        ),
    )


def resolve_wheel_config(
    config: WheelPackagesConfigAbc,
    name: str,
) -> WheelConfigAbc:
    """Merge environment defaults and package overrides for one package key.

    Unknown packages raise ``ConfigError`` listing configured keys. The merged
    delivery tests ``is not None`` so explicit empty values override defaults.
    Raises ``ConfigError`` when the package distribution name is missing or
    invalid.
    """
    available = ", ".join(config.packages) or "(none)"
    if name not in config.packages:
        raise ConfigError(
            f"wheel.packages.{name}: unknown package; available: {available}"
        )
    package_path = f"wheel.packages.{name}"
    _require_wheel_package_name(name, package_path)
    package = config.packages[name]
    _require_wheel_dist_name(package, package_path)
    return WheelConfigAbc(
        build=package.build,
        delivery=_resolve_wheel_delivery(config.delivery, package.delivery),
    )


def resolve_wheel_packages(
    config: WheelPackagesConfigAbc,
    packages: Sequence[str] | None = None,
) -> tuple[tuple[str, WheelConfigAbc], ...]:
    """Resolve a dependency-ordered selection into effective package configs.

    Returns ``(package_name, resolved_config)`` pairs in installation order.
    Raises ``ConfigError`` for selection, dependency, duplicate distribution, or
    package configuration errors before any deployment side effect.
    """
    names = select_wheel_packages(config, packages)
    return tuple((name, resolve_wheel_config(config, name)) for name in names)


@dataclass(frozen=True, slots=True)
class ContainerMount:
    """Structured bind mount for one container.

    ``source`` is a POSIX absolute path or ``~``/``~/...``; ``target`` is a
    normalized POSIX absolute path; ``read_only`` adds the ``:ro`` mount
    option. Validation happens when a ``ContainerSpec`` is rendered.
    """

    source: str
    target: str
    read_only: bool = False


@dataclass(frozen=True, slots=True)
class EnvContainerConfigAbc:
    """One role container definition under ``env.<env>.containers.<role>``.

    The mapping key is the role and ``DeployConfigAbc.container_names(role)``
    supplies the deployment container names. Command is an argv tuple;
    environment variables are ordered key/value pairs; labels and volumes are
    Docker strings; ``mounts`` are structured ``ContainerMount`` entries.
    ``env_file``, ``network``, ``platform``, and ``restart_policy`` default to
    ``None`` meaning inherit the environment-level ``container_*`` default; an
    explicit empty string remains an explicit empty value. ``ip`` optionally
    pins a static IPv4 address on the configured network. ``replicas`` declares
    how many deterministic instances the role expands to. ``name_template``
    overrides the default container name templates
    (``DEFAULT_CONTAINER_NAME_TEMPLATE`` for one replica and
    ``DEFAULT_REPLICA_CONTAINER_NAME_TEMPLATE`` for multiple replicas); an
    empty string selects the matching default template. Templates accept only
    ``{project}``, ``{env}``, ``{role}``, and ``{instance}`` (1-based); multi
    replica templates must contain ``{instance}``. ``command`` and ``publish``
    may use ``{project}``, ``{env}``, ``{role}``, ``{instance}``, and
    ``{host_port}`` placeholders; ``{host_port}`` derives from
    ``publish_port_base + instance - 1``. ``deploy_by_default`` excludes roles
    that may only be deployed explicitly.
    """

    command: tuple[str, ...] = ()
    publish: str = ""
    env_file: str | None = None
    env_vars: tuple[tuple[str, str], ...] = ()
    labels: tuple[str, ...] = ()
    volumes: tuple[str, ...] = ()
    mounts: tuple[ContainerMount, ...] = ()
    network: str | None = None
    platform: str | None = None
    healthcheck_cmd: str = ""
    healthcheck_options: str = DEFAULT_HEALTHCHECK_OPTIONS
    restart_policy: str | None = None
    ip: str = ""
    replicas: int = field(default=1, metadata={"positive": True})
    deploy_by_default: bool = True
    publish_port_base: int | None = field(default=None, metadata={"port": True})
    name_template: str = ""


_TContainer = TypeVar("_TContainer", bound=EnvContainerConfigAbc)

_NAME_TEMPLATE_PLACEHOLDERS = frozenset({"project", "env", "role", "instance"})


def _parse_container_name_template(
    template: str, field_path: str
) -> tuple[tuple[bool, str], ...]:
    parts: list[tuple[bool, str]] = []
    literal: list[str] = []
    index = 0
    while index < len(template):
        char = template[index]
        if char == "}":
            raise ConfigError(f"{field_path}: invalid placeholder syntax")
        if char != "{":
            literal.append(char)
            index += 1
            continue
        end = template.find("}", index + 1)
        if end < 0:
            raise ConfigError(f"{field_path}: invalid placeholder syntax")
        token = template[index + 1 : end]
        if "{" in token:
            raise ConfigError(f"{field_path}: invalid placeholder syntax")
        if token not in _NAME_TEMPLATE_PLACEHOLDERS:
            raise ConfigError(f"{field_path}: unknown placeholder: {{{token}}}")
        if literal:
            parts.append((False, "".join(literal)))
            literal = []
        parts.append((True, token))
        index = end + 1
    if literal:
        parts.append((False, "".join(literal)))
    return tuple(parts)


def _render_container_name_template(
    parts: tuple[tuple[bool, str], ...],
    *,
    project: str,
    env: str,
    role: str,
    instance: int,
) -> str:
    values = {
        "project": project,
        "env": env,
        "role": role,
        "instance": str(instance),
    }
    return "".join(
        values[text] if is_placeholder else text for is_placeholder, text in parts
    )


def _resolve_container_names(
    container: EnvContainerConfigAbc,
    *,
    project: str,
    env: str,
    role: str,
    container_path: str,
) -> tuple[str, ...]:
    if not project:
        raise ConfigError("name: required")
    if not env:
        raise ConfigError("env.name: required")
    replicas = container.replicas
    if isinstance(replicas, bool) or not isinstance(replicas, int) or replicas < 1:
        raise ConfigError(f"{container_path}.replicas: must be a positive integer")
    template = container.name_template
    if not template:
        template = (
            DEFAULT_REPLICA_CONTAINER_NAME_TEMPLATE
            if replicas > 1
            else DEFAULT_CONTAINER_NAME_TEMPLATE
        )
    template_path = f"{container_path}.name_template"
    parts = _parse_container_name_template(template, template_path)
    has_instance = any(
        is_placeholder and text == "instance" for is_placeholder, text in parts
    )
    if replicas > 1 and not has_instance:
        raise ConfigError(f"{template_path}: replicas require {{instance}}")
    names: list[str] = []
    seen: set[str] = set()
    for instance in range(1, replicas + 1):
        name = _render_container_name_template(
            parts,
            project=project,
            env=env,
            role=role,
            instance=instance,
        )
        try:
            validate_container_name(name)
        except ValidationError:
            raise ConfigError(f"{template_path}: invalid container name") from None
        if name in seen:
            raise ConfigError(
                f"{template_path}: duplicate container name for instance {instance}"
            )
        seen.add(name)
        names.append(name)
    return tuple(names)


@dataclass(frozen=True, slots=True)
class EnvConfigAbc(Generic[_TContainer]):
    """Settings for one selected environment at ``env.<env>``.

    Includes SSH settings, work path and container defaults, container delivery
    overrides, backup paths, nested PostgreSQL/ClickHouse/systemd configuration,
    configured containers, wheel settings, post-deploy commands, and an optional
    complete registry override. Concrete projects should redeclare ``containers``
    with a concrete container type when the loader must map project-only fields.
    """

    name: str = ""
    ssh: EnvSshConfigAbc = field(default_factory=EnvSshConfigAbc)
    workpath: str = ""
    container_env_file: str = DEFAULT_CONTAINER_ENV_FILE
    container_network: str = DEFAULT_CONTAINER_NETWORK
    container_platform: str = DEFAULT_CONTAINER_PLATFORM
    container_restart_policy: str = DEFAULT_CONTAINER_RESTART_POLICY
    container: EnvContainerOverridesConfigAbc = field(
        default_factory=EnvContainerOverridesConfigAbc
    )
    backups_path: str = ""
    backups_dir_name: str = "backups"
    postgres: PostgresConfigAbc = field(default_factory=PostgresConfigAbc)
    clickhouse: ClickHouseConfigAbc = field(default_factory=ClickHouseConfigAbc)
    systemd: SystemdConfigAbc = field(default_factory=SystemdConfigAbc)
    containers: dict[str, _TContainer] = field(default_factory=dict)
    wheel: WheelPackagesConfigAbc = field(default_factory=WheelPackagesConfigAbc)
    post_deploy_commands: tuple[str, ...] = ()
    registry: RegistryConfigAbc | None = None

    def validate(self) -> None:
        """Validate configured environment-level paths and wheel packages.

        A non-empty ``workpath`` must be an absolute or home-relative
        (`~`, `~/...`) path. Wheel packages are validated through
        ``WheelPackagesConfigAbc.validate(path)`` with the environment path
        prefix. Subclasses with additional fields should override and call
        ``EnvConfigAbc.validate(self)`` explicitly (zero-argument ``super()``
        fails with ``slots=True`` dataclasses on Python 3.11/3.12).
        """
        if self.workpath:
            try:
                validate_home_or_absolute_path(self.workpath)
            except ValidationError:
                raise ConfigError(
                    f"env.{self.name}.workpath: "
                    "must be an absolute or home-relative path"
                ) from None
        self.wheel.validate(path=f"env.{self.name}.wheel")

    def to_ssh_target(self) -> SshTarget | None:
        """Build an ``SshTarget``, or return ``None`` when no SSH host is set.

        Requires ``ssh.user`` when a host is present; expands ``~`` in client
        keys, parses the optional jump expression, and converts empty secret
        strings to ``None``. Invalid jump values raise ``ConfigError``.
        """
        ssh = self.ssh
        if not ssh.host:
            return None
        if not ssh.user:
            raise ConfigError(f"env.{self.name}.ssh.user: required when host is set")
        keys = (
            tuple(Path(item).expanduser() for item in ssh.client_keys)
            if ssh.client_keys
            else None
        )
        known_hosts = ssh.known_hosts or None
        try:
            jump = parse_ssh_jump(ssh.jump or None, known_hosts=known_hosts)
        except ValidationError:
            raise ConfigError(f"env.{self.name}.ssh.jump: invalid value") from None
        return SshTarget(
            host=ssh.host,
            port=ssh.port,
            user=ssh.user,
            known_hosts=known_hosts,
            jump=jump,
            client_keys=keys,
            ssh_password=ssh.ssh_password or None,
            key_passphrase=ssh.key_passphrase or None,
            sudo_password=ssh.sudo_password or None,
            load_ssh_config=ssh.load_ssh_config,
        )


@dataclass(frozen=True, slots=True)
class ContainerConfigAbc:
    """Top-level container settings at ``container``.

    Nests the default registry configuration, image build settings, default
    container delivery settings, and the ordered container role allowlist.
    ``roles`` is project-wide and environment-independent; role container
    definitions live under ``env.<env>.containers.<role>``. An empty tuple
    means roles are not configured.
    """

    registry: RegistryConfigAbc = field(default_factory=RegistryConfigAbc)
    build: BuildConfigAbc = field(default_factory=BuildConfigAbc)
    delivery: ContainerDeliveryConfigAbc = field(
        default_factory=ContainerDeliveryConfigAbc
    )
    roles: tuple[str, ...] = ()


_TEnv = TypeVar("_TEnv", bound=EnvConfigAbc[Any])


@dataclass(frozen=True, slots=True)
class DeployConfigAbc(Generic[_TEnv]):
    """Base configuration for one selected deployment environment.

    ``env`` is the concrete environment configuration; ``name`` identifies the
    project for container naming. Derived properties validate lazily and cache
    nothing. Concrete classes must declare ``env`` with a concrete
    ``EnvConfigAbc`` subclass so runtime type hints can instantiate it.
    """

    env: _TEnv
    name: str = ""
    container: ContainerConfigAbc = field(default_factory=ContainerConfigAbc)

    @classmethod
    def from_toml(
        cls,
        path: Path | str = "deploy.toml",
        *,
        env: str | None = None,
    ) -> Self:
        """Load ``deploy.toml`` into this concrete configuration class.

        Selects ``env`` explicitly when provided; otherwise requires exactly one
        non-``base`` environment. ``[env.base]`` is deep-merged into the selected
        environment. Unknown keys, wrong types, and invalid values raise
        secret-safe ``ConfigError`` messages. After mapping, calls
        :meth:`validate` so subclasses can enforce required project values.
        ``env`` is keyword-only; ``name`` cannot override the environment
        selection.
        """
        config = _load_config(cls, path, env=env)
        config.validate()
        return config

    def validate(self) -> None:
        """Validate project and environment configuration after loading.

        Container configurations (declared roles or configured containers)
        require a non-empty project ``name`` and a valid role topology through
        :func:`validate_container_roles`. Then validates the selected
        environment through :meth:`EnvConfigAbc.validate`. Subclasses with
        additional fields should override and call
        ``DeployConfigAbc.validate(self)`` explicitly (zero-argument ``super()``
        fails with ``slots=True`` dataclasses on Python 3.11/3.12).
        """
        if self.container.roles or self.env.containers:
            if not self.name:
                raise ConfigError("name: required")
            validate_container_roles(self)
        self.env.validate()

    @property
    def wheel(self) -> WheelPackagesConfigAbc:
        """Return the selected environment's wheel packages configuration."""
        return self.env.wheel

    @property
    def registry(self) -> RegistryConfigAbc:
        """Return the validated registry for the selected environment.

        An environment registry is a complete replacement; otherwise the
        top-level ``container.registry`` is used.
        """
        env_registry = self.env.registry
        if env_registry is not None:
            env_registry.require_components(f"env.{self.env.name}.registry")
            return env_registry
        registry = self.container.registry
        registry.require_components()
        return registry

    @property
    def delivery(self) -> ContainerDeliveryConfigAbc:
        """Return effective delivery settings for the selected environment.

        Top-level ``container.delivery`` provides defaults. Non-None fields in
        ``env.<env>.container.delivery`` override matching top-level fields;
        None fields inherit. The result is validated and never cached.
        """
        return _resolve_delivery(
            self.container.delivery,
            self.env.container.delivery,
        )

    @property
    def roles(self) -> tuple[str, ...]:
        """Return the top-level container role allowlist in order."""
        return self.container.roles

    @property
    def image_ref(self) -> ImageRef:
        """Return the image reference derived from registry and environment."""
        return ImageRef.for_env(self.registry, self.env.name)

    @property
    def image_full_name(self) -> str:
        """Return the full image name, including tag when present."""
        return self.image_ref.full_name()

    @property
    def ssh_target(self) -> SshTarget:
        """Return the required SSH target, raising ConfigError when unset."""
        target = self.env.to_ssh_target()
        if target is None:
            raise ConfigError(f"env.{self.env.name}.ssh.host: required")
        return target

    def container_names(self, role: str) -> tuple[str, ...]:
        """Return resolved container names for all replicas of ``role``.

        Uses the role's ``name_template`` or the matching default template and
        returns names in replica order. Validates role selection, replica
        count, template syntax, and Docker name characters.
        """
        select_deploy_roles(self, (role,))
        container = self.env.containers[role]
        return _resolve_container_names(
            container,
            project=self.name,
            env=self.env.name,
            role=role,
            container_path=f"env.{self.env.name}.containers.{role}",
        )

    def deployment_context_for(
        self, application_containers: Sequence[str] = ()
    ) -> DeploymentContext:
        """Build a ``DeploymentContext`` from this config and container names.

        Copies the environment work path, network, env file, and backup path
        settings; the supplied application containers name the containers that
        restore safety checks must stop.
        """
        env = self.env
        return DeploymentContext(
            app_name=self.name,
            env_name=env.name,
            workpath=env.workpath,
            network=env.container_network,
            env_file=env.container_env_file,
            application_containers=tuple(application_containers),
            backups_path=env.backups_path,
            backups_dir_name=env.backups_dir_name,
        )


def _validate_role_list(roles: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    validated: list[str] = []
    for role in roles:
        if not role:
            raise ConfigError("container.roles: empty role")
        if role in seen:
            raise ConfigError(f"container.roles: duplicate role: {role}")
        seen.add(role)
        validated.append(role)
    return tuple(validated)


def default_deploy_roles(project: DeployConfigAbc[Any]) -> tuple[str, ...]:
    """Return ordered default role keys for the selected environment.

    Uses ``project.roles`` order when declared; otherwise falls back to the
    configured container mapping order. Roles missing from the selected
    environment and roles whose container has ``deploy_by_default=False`` are
    omitted. Rejects duplicate or empty declared role names.
    """
    roles = (
        _validate_role_list(project.roles)
        if project.roles
        else tuple(project.env.containers)
    )
    containers = project.env.containers
    return tuple(
        role
        for role in roles
        if (container := containers.get(role)) is not None
        and container.deploy_by_default
    )


def select_deploy_roles(
    project: DeployConfigAbc[Any],
    roles: Sequence[str] | None = None,
) -> tuple[str, ...]:
    """Select explicit roles or default deployment roles for the environment.

    ``roles=None`` returns :func:`default_deploy_roles`. Explicit roles keep
    their order, reject empty/duplicate/unknown roles, and must exist in the
    selected environment; roles with ``deploy_by_default=False`` remain
    selectable explicitly. When top-level roles are declared, explicit roles
    must belong to that allowlist.
    """
    if roles is None:
        return default_deploy_roles(project)
    declared = _validate_role_list(project.roles) if project.roles else ()
    env = project.env
    selected: list[str] = []
    seen: set[str] = set()
    for role in roles:
        if not role:
            raise ConfigError("container.roles: empty role")
        if role in seen:
            raise ConfigError(f"container.roles: duplicate role: {role}")
        seen.add(role)
        if declared and role not in declared:
            raise ConfigError(f"container.roles: unknown role: {role}")
        if role not in env.containers:
            raise ConfigError(f"env.{env.name}.containers.{role}: required")
        selected.append(role)
    return tuple(selected)


def validate_container_roles(project: DeployConfigAbc[Any]) -> None:
    """Validate role and container mapping consistency for the environment.

    Requires a non-empty unique top-level role list, requires every configured
    container key to belong to that list, requires a non-empty ``command`` for
    every configured container, requires at least one default deployable role,
    and validates resolved container name templates without cross-role
    duplicates. Declared roles absent from the selected environment are allowed.
    """
    if not project.roles:
        raise ConfigError("container.roles: required")
    declared = _validate_role_list(project.roles)
    env = project.env
    for role, container in env.containers.items():
        if role not in declared:
            raise ConfigError(f"env.{env.name}.containers.{role}: unknown role")
        if not container.command:
            raise ConfigError(f"env.{env.name}.containers.{role}.command: required")
    if not default_deploy_roles(project):
        raise ConfigError(f"env.{env.name}.containers: no deployable roles")
    used: dict[str, str] = {}
    for role, container in env.containers.items():
        names = _resolve_container_names(
            container,
            project=project.name,
            env=env.name,
            role=role,
            container_path=f"env.{env.name}.containers.{role}",
        )
        for name in names:
            existing_role = used.get(name)
            if existing_role is not None:
                raise ConfigError(
                    f"env.{env.name}.containers.{role}.name_template: "
                    f"duplicate container name: {name} "
                    f"(already used by role {existing_role})"
                )
            used[name] = role


def parse_roles(spec: str, allowed: Sequence[str]) -> tuple[str, ...]:
    """Parse a comma-separated role selection against configured roles.

    An empty or whitespace-only ``spec`` selects every allowed role in order.
    Otherwise entries are stripped, empty segments are ignored, and every
    selected role must appear in ``allowed``. Raises ``ConfigError`` when
    ``allowed`` is empty or a selected role is unknown.
    """
    roles = tuple(allowed)
    if not roles:
        raise ConfigError("container.roles: required")
    selected = tuple(item.strip() for item in spec.split(",") if item.strip())
    if not selected:
        return roles
    unknown = [item for item in selected if item not in roles]
    if unknown:
        raise ConfigError(
            f"container.roles: unknown roles: {', '.join(unknown)}; "
            f"valid: {', '.join(roles)}"
        )
    return selected


def _error(path: str, reason: str) -> ConfigError:
    return ConfigError(f"{path}: {reason}")


def _as_table(value: object, path: str) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise _error(path, "must be a table")
    return {str(key): item for key, item in value.items()}


def _reject_unknown(
    table: Mapping[str, object], allowed: frozenset[str], path: str
) -> None:
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise _error(f"{path}.{unknown[0]}", "unknown key")


def _require_string(value: object, path: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        reason = "must be a string" if allow_empty else "must be a non-empty string"
        raise _error(path, reason)
    return value


def _normalize_pairs(value: object, path: str) -> list[tuple[str, str]]:
    if isinstance(value, Mapping):
        pairs: list[tuple[str, str]] = []
        for raw_key, raw_value in value.items():
            if not isinstance(raw_key, str) or not raw_key:
                raise _error(f"{path}.{raw_key}", "must be a non-empty string")
            if not isinstance(raw_value, str) or not raw_value:
                raise _error(f"{path}.{raw_key}", "must be a non-empty string")
            pairs.append((raw_key, raw_value))
        return pairs
    if not isinstance(value, list):
        raise _error(path, "must be a table or array of KEY=VALUE strings")
    pairs = []
    for index, item in enumerate(value):
        text = _require_string(item, f"{path}[{index}]")
        key, separator, item_value = text.partition("=")
        if not separator or not key:
            raise _error(f"{path}[{index}]", "must be KEY=VALUE")
        pairs.append((key, item_value))
    return pairs


def _normalize_build(raw: object, path: str) -> dict[str, object]:
    data = _as_table(raw, path)
    if "build_args" in data:
        data["build_args"] = _normalize_pairs(data["build_args"], f"{path}.build_args")
    return data


def _normalize_container(raw: object, path: str) -> dict[str, object]:
    data = _as_table(raw, path)
    if "env_vars" in data:
        data["env_vars"] = _normalize_pairs(data["env_vars"], f"{path}.env_vars")
    return data


def _normalize_wheel_build(
    raw: object, *, base_dir: Path, path: str
) -> dict[str, object]:
    data = _as_table(raw, path)
    if "repo_dir" in data:
        raw_repo = data["repo_dir"]
        if raw_repo in (None, ""):
            data["repo_dir"] = None
        elif isinstance(raw_repo, str):
            repo = Path(raw_repo).expanduser()
            if not repo.is_absolute():
                repo = (base_dir / repo).resolve()
            data["repo_dir"] = repo
        else:
            data["repo_dir"] = raw_repo
    return data


@dataclass(frozen=True, slots=True)
class _ValueRules:
    allow_empty: bool = True
    positive: bool = False
    non_negative: bool = False
    port: bool = False
    choices: frozenset[str] | None = None


_DEFAULT_RULES = _ValueRules()
_ITEM_RULES = _ValueRules(allow_empty=False)


def _validate_union(
    value: object,
    args: tuple[object, ...],
    path: str,
    rules: _ValueRules,
) -> None:
    if value is None and type(None) in args:
        return
    errors: list[ConfigError] = []
    for arg in args:
        if arg is type(None):
            continue
        try:
            _validate_value(value, arg, path, rules)
            return
        except ConfigError as exc:
            errors.append(exc)
    if len(errors) == 1:
        raise errors[0] from None
    raise _error(path, "invalid field type")


def _validate_array(
    value: object,
    args: tuple[object, ...],
    path: str,
) -> None:
    if not isinstance(value, (list, tuple)):
        raise _error(path, "must be an array")
    if not args:
        return
    if len(args) == 2 and args[1] is Ellipsis:
        for index, item in enumerate(value):
            _validate_value(item, args[0], f"{path}[{index}]", _ITEM_RULES)
        return
    if len(value) != len(args):
        raise _error(path, "invalid array length")
    for index, (item, item_type) in enumerate(zip(value, args)):
        _validate_value(item, item_type, f"{path}[{index}]", _ITEM_RULES)


def _validate_mapping(
    value: object,
    args: tuple[object, ...],
    path: str,
) -> None:
    if not isinstance(value, Mapping):
        raise _error(path, "must be a table")
    key_type = args[0] if len(args) == 2 else str
    value_type = args[1] if len(args) == 2 else object
    for key, item in value.items():
        _validate_value(key, key_type, f"{path}.{key}", _ITEM_RULES)
        _validate_value(item, value_type, f"{path}.{key}", _DEFAULT_RULES)


def _validate_enum(value: object, annotation: type[Enum], path: str) -> None:
    if isinstance(value, annotation):
        return
    if isinstance(value, str):
        try:
            annotation(value)
            return
        except ValueError:
            pass
    raise _error(path, "invalid value")


def _validate_scalar(
    value: object,
    annotation: object,
    path: str,
    rules: _ValueRules,
) -> None:
    if annotation is bool:
        if type(value) is not bool:
            raise _error(path, "must be a boolean")
        return
    if annotation is int:
        if type(value) is not int:
            raise _error(path, "must be an integer")
        if rules.positive and value <= 0:
            raise _error(path, "must be a positive integer")
        if rules.non_negative and value < 0:
            raise _error(path, "must be >= 0")
        if rules.port and not (1 <= value <= 65535):
            raise _error(path, "must be a valid port")
        return
    if annotation is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _error(path, "must be a number")
        if rules.positive and not _is_positive_number(value):
            raise _error(path, "must be a positive number")
        return
    if annotation is str:
        if not isinstance(value, str):
            raise _error(path, "must be a string")
        if not rules.allow_empty and not value:
            raise _error(path, "must be a non-empty string")
        if rules.choices is not None and value not in rules.choices:
            raise _error(path, "invalid value")
        return
    if annotation is Path:
        if not isinstance(value, Path):
            raise _error(path, "must be a path")
        return
    if annotation is object or annotation is Any:
        return
    raise _error(path, "invalid field type")


def _validate_value(
    value: object,
    annotation: object,
    path: str,
    rules: _ValueRules = _DEFAULT_RULES,
) -> None:
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin in (Union, types.UnionType):
        _validate_union(value, args, path, rules)
        return
    if annotation is type(None):
        if value is not None:
            raise _error(path, "invalid field type")
        return
    if origin in (tuple, list):
        _validate_array(value, args, path)
        return
    if origin in (dict, Mapping):
        _validate_mapping(value, args, path)
        return
    if isinstance(annotation, type) and is_dataclass(annotation):
        _validate_dataclass(annotation, value, path)
        return
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        _validate_enum(value, annotation, path)
        return
    _validate_scalar(value, annotation, path, rules)


def _field_rules(item: Field[Any]) -> _ValueRules:
    choices_raw = item.metadata.get("choices")
    choices = (
        frozenset(str(choice) for choice in choices_raw)
        if isinstance(choices_raw, frozenset)
        else None
    )
    return _ValueRules(
        positive=bool(item.metadata.get("positive", False)),
        non_negative=bool(item.metadata.get("non_negative", False)),
        port=bool(item.metadata.get("port", False)),
        choices=choices,
    )


def _validate_dataclass(
    cls: type[Any],
    value: object,
    path: str,
    *,
    skip: frozenset[str] = frozenset(),
) -> None:
    if not isinstance(value, Mapping):
        raise _error(path, "must be a table")
    hints = get_type_hints(cls)
    known = set(hints)
    for raw_key in value:
        if not isinstance(raw_key, str) or raw_key not in known:
            raise _error(f"{path}.{raw_key}", "unknown key")
    mapping: Mapping[object, object] = value
    for item in fields(cls):
        if item.name in skip:
            continue
        if item.name in mapping:
            _validate_value(
                mapping[item.name],
                hints[item.name],
                f"{path}.{item.name}",
                _field_rules(item),
            )
        elif item.default is MISSING and item.default_factory is MISSING:
            raise _error(f"{path}.{item.name}", "required")


def _from_mapping(cls: type[_T], values: object, path: str) -> _T:
    _validate_dataclass(cls, values, path)
    if not isinstance(values, Mapping):
        raise _error(path, "must be a table")
    payload = {str(key): item for key, item in values.items()}
    try:
        return fromdict(cls, payload)
    except ConfigError as exc:
        raise _error(path, str(exc)) from None
    except Exception:
        raise _error(path, "invalid field type") from None


def _env_config_type(annotation: object) -> type[EnvConfigAbc[Any]]:
    if (
        isinstance(annotation, type)
        and is_dataclass(annotation)
        and issubclass(annotation, EnvConfigAbc)
    ):
        return annotation
    raise ConfigError("deploy.env: invalid environment config type")


def _deep_merge(base: dict[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = dict(value) if isinstance(value, dict) else value
    return result


def _resolve_delivery(
    defaults: ContainerDeliveryConfigAbc,
    override: ContainerDeliveryOverrideConfigAbc,
) -> ContainerDeliveryConfigAbc:
    return ContainerDeliveryConfigAbc(
        mode=defaults.mode if override.mode is None else override.mode,
        compressor=(
            defaults.compressor if override.compressor is None else override.compressor
        ),
        remote_load_command=(
            defaults.remote_load_command
            if override.remote_load_command is None
            else override.remote_load_command
        ),
        remote_pull=(
            defaults.remote_pull
            if override.remote_pull is None
            else override.remote_pull
        ),
        remote_pull_platform=(
            defaults.remote_pull_platform
            if override.remote_pull_platform is None
            else override.remote_pull_platform
        ),
        restart_command=(
            defaults.restart_command
            if override.restart_command is None
            else override.restart_command
        ),
    )


_TEMPLATE_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_-]*(?::[A-Za-z0-9_-]+)?)\}")


def render_command_template(
    template: str,
    *,
    project: str,
    env: str,
    workpath: str,
    image: str,
    containers: Mapping[str, EnvContainerConfigAbc],
) -> str:
    """Expand safe placeholders in a project command template.

    Supports ``{project}``, ``{env}``, ``{image}``, ``{workpath}``, and
    ``{container:<name>}``. Values are shell-quoted or path-expanded by
    deploy-kit; shell parameter expansions such as ``${HOME}`` are preserved
    verbatim. ``{container:<name>}`` resolves through the role's container
    name template and requires a role that resolves to exactly one container.
    Unknown placeholders, unknown container references, and multi-container
    roles raise ``ConfigError``.
    """
    result: list[str] = []
    index = 0
    while index < len(template):
        if template.startswith("${", index):
            end = template.find("}", index + 2)
            if end < 0:
                result.append(template[index:])
                break
            result.append(template[index : end + 1])
            index = end + 1
            continue
        match = _TEMPLATE_RE.match(template, index)
        if match is None:
            result.append(template[index])
            index += 1
            continue
        token = match.group(1)
        if token == "project":
            result.append(shlex.quote(project))
        elif token == "env":
            result.append(shlex.quote(env))
        elif token == "workpath":
            result.append(path_expr(workpath))
        elif token == "image":
            result.append(shlex.quote(image))
        elif token.startswith("container:"):
            name = token.split(":", 1)[1]
            if name not in containers:
                raise ConfigError(
                    f"template.container:{name}: unknown container reference"
                )
            names = _resolve_container_names(
                containers[name],
                project=project,
                env=env,
                role=name,
                container_path=f"env.{env}.containers.{name}",
            )
            if len(names) != 1:
                raise ConfigError(
                    f"template.container:{name}: role resolves to multiple containers"
                )
            result.append(shlex.quote(names[0]))
        else:
            raise ConfigError(f"template.{token}: unknown placeholder")
        index = match.end()
    return "".join(result)


def _read_toml(config_path: Path) -> dict[str, object]:
    if not config_path.is_file():
        raise ConfigError(
            f"{config_path}: configuration file not found; create it from deploy.toml.example"
        )
    try:
        raw_bytes = config_path.read_bytes()
    except OSError:
        raise ConfigError(f"{config_path}: cannot read configuration") from None
    try:
        decoded = tomllib.loads(raw_bytes.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        line = getattr(exc, "lineno", None)
        column = getattr(exc, "colno", None)
        location = (
            f" at line {line} column {column}"
            if line is not None and column is not None
            else ""
        )
        raise ConfigError(f"{config_path}: invalid TOML{location}") from None
    return {str(key): value for key, value in decoded.items()}


def _valid_env_values() -> str:
    return ", ".join(member.value for member in DeployEnv)


def _validate_env_names(env_table: Mapping[str, object]) -> None:
    allowed = {member.value for member in DeployEnv}
    for key in env_table:
        if key != "base" and key not in allowed:
            raise ConfigError(
                f"env.{key}: invalid env; expected one of: {_valid_env_values()}"
            )


def _select_env_name(env_table: Mapping[str, object], env: str | None) -> str:
    _validate_env_names(env_table)
    env_names = [key for key in env_table if key != "base"]
    available = ", ".join(sorted(env_names)) or "(none)"
    if env is not None:
        selected = str(env)
        if selected not in {member.value for member in DeployEnv}:
            raise ConfigError(
                f"env.{selected}: invalid env; expected one of: {_valid_env_values()}"
            )
        if selected == "base" or selected not in env_table:
            raise ConfigError(f"env.{selected}: unknown env; available: {available}")
        return selected
    if len(env_names) == 1:
        return env_names[0]
    raise ConfigError(
        "env: expected a single environment; "
        f"pass env explicitly; available: {available}"
    )


def _normalize_root_sections(payload: dict[str, object]) -> None:
    if "container" in payload:
        container_data = _as_table(payload["container"], "container")
        if "build" in container_data:
            container_data["build"] = _normalize_build(
                container_data["build"], "container.build"
            )
        if "delivery" in container_data:
            container_data["delivery"] = _as_table(
                container_data["delivery"], "container.delivery"
            )
        payload["container"] = container_data


def _normalize_env_section(
    merged: dict[str, object],
    *,
    selected_env: str,
    base_dir: Path,
) -> None:
    env_path = f"env.{selected_env}"
    merged["name"] = selected_env
    if "container" in merged:
        container_data = _as_table(merged["container"], f"{env_path}.container")
        if "delivery" in container_data:
            container_data["delivery"] = _as_table(
                container_data["delivery"], f"{env_path}.container.delivery"
            )
        merged["container"] = container_data
    if "containers" in merged:
        containers_raw = _as_table(merged["containers"], f"{env_path}.containers")
        merged["containers"] = {
            container_name: _normalize_container(
                raw_container,
                f"{env_path}.containers.{container_name}",
            )
            for container_name, raw_container in containers_raw.items()
        }
    if "ssh" in merged:
        merged["ssh"] = _as_table(merged["ssh"], f"{env_path}.ssh")
    if "systemd" in merged:
        merged["systemd"] = _as_table(merged["systemd"], f"{env_path}.systemd")
    if "wheel" in merged:
        wheel_data = _as_table(merged["wheel"], f"{env_path}.wheel")
        if "delivery" in wheel_data:
            wheel_data["delivery"] = _as_table(
                wheel_data["delivery"],
                f"{env_path}.wheel.delivery",
            )
        if "packages" in wheel_data:
            packages_raw = _as_table(
                wheel_data["packages"],
                f"{env_path}.wheel.packages",
            )
            packages: dict[str, object] = {}
            for package_name, raw_package in packages_raw.items():
                package_path = f"{env_path}.wheel.packages.{package_name}"
                package_data = _as_table(raw_package, package_path)
                if "build" in package_data:
                    package_data["build"] = _normalize_wheel_build(
                        package_data["build"],
                        base_dir=base_dir,
                        path=f"{package_path}.build",
                    )
                if "delivery" in package_data:
                    package_data["delivery"] = _as_table(
                        package_data["delivery"],
                        f"{package_path}.delivery",
                    )
                if "dependencies" in package_data:
                    package_data["dependencies"] = _validate_wheel_dependencies(
                        package_data["dependencies"],
                        path=f"{package_path}.dependencies",
                    )
                packages[package_name] = package_data
            wheel_data["packages"] = packages
        merged["wheel"] = wheel_data


def _load_config(
    config_cls: type[_TConfig],
    path: Path | str = "deploy.toml",
    *,
    env: str | None = None,
) -> _TConfig:
    if not is_dataclass(config_cls):
        raise ConfigError("deploy: config class must be a dataclass")
    config_path = Path(path)
    root = _read_toml(config_path)
    hints = get_type_hints(config_cls)
    if "env" not in hints:
        raise ConfigError("deploy.env: required environment config field")
    env_cls = _env_config_type(hints["env"])
    field_names = frozenset(item.name for item in fields(config_cls))
    _reject_unknown(root, field_names, "deploy")
    base_dir = config_path.resolve().parent
    payload = dict(root)
    _normalize_root_sections(payload)
    if "env" in payload:
        env_table = _as_table(payload.pop("env"), "env")
    else:
        env_table = {}
    base_table = _as_table(env_table["base"], "env.base") if "base" in env_table else {}
    selected_env = _select_env_name(env_table, env)
    section = _as_table(env_table[selected_env], f"env.{selected_env}")
    merged = _deep_merge(dict(base_table), section)
    _normalize_env_section(
        merged,
        selected_env=selected_env,
        base_dir=base_dir,
    )
    _validate_dataclass(config_cls, payload, "deploy", skip=frozenset({"env"}))
    _validate_dataclass(env_cls, merged, f"env.{selected_env}")
    payload["env"] = merged
    return _from_mapping(config_cls, payload, "deploy")
