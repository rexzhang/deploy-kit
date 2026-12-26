"""Normalized deploy.toml configuration models and loaders."""

from __future__ import annotations

import math
import re
import shlex
import tomllib
import types
from collections.abc import Mapping, Sequence
from dataclasses import MISSING, dataclass, field, fields, is_dataclass
from enum import Enum, StrEnum
from pathlib import Path
from typing import Any, TypeVar, Union, get_args, get_origin, get_type_hints

from dataclass_wizard import LoadMeta, fromdict

from deploy_kit.errors import ConfigError
from deploy_kit.paths import path_expr
from deploy_kit.ssh import SshTarget, parse_ssh_jump

__all__ = [
    "BuildConfig",
    "Compressor",
    "DEFAULT_HEALTHCHECK_OPTIONS",
    "ContainerConfig",
    "DeliveryConfig",
    "DeliveryMode",
    "DeployEnv",
    "EnvConfig",
    "ProjectConfig",
    "RegistryConfig",
    "WheelConfig",
    "load_config",
    "load_target_config",
    "render_command_template",
]

_T = TypeVar("_T")
DEFAULT_HEALTHCHECK_OPTIONS = " --health-interval 60s --health-timeout 10s --health-retries 3 --health-start-period 60s"
_PULL_POLICIES = frozenset({"skip", "warn", "check"})
_REINSTALL_MODES = frozenset({"same_version", "always", "never"})
_UNINSTALL_FAILURE = frozenset({"abort", "warn"})
_IDENTIFIER = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.:-")


class DeliveryMode(StrEnum):
    REGISTRY = "registry"
    STREAM = "stream"
    LOCAL = "local"


class Compressor(StrEnum):
    ZSTD = "zstd"
    GZIP = "gzip"


class DeployEnv(StrEnum):
    LOCAL = "local"
    DEV = "dev"
    TEST = "test"
    UAT = "uat"
    PRD = "prd"


@dataclass(frozen=True, slots=True)
class RegistryConfig:
    host: str
    namespace: str
    image: str
    untagged_env: str | None = "prd"

    def __post_init__(self) -> None:
        for name in ("host", "namespace", "image"):
            value = getattr(self, name)
            if not value or not set(value) <= _IDENTIFIER or ".." in value:
                raise ConfigError(f"registry.{name}: invalid value")


@dataclass(frozen=True, slots=True)
class BuildConfig:
    base_image: str
    platform: str = "linux/amd64"
    build_args: tuple[tuple[str, str], ...] = field(
        default=(), metadata={"allow_empty": True}
    )
    pull_base: str = "warn"
    pull_base_quiet: bool = False
    inspect_base: bool = False
    prune: str = "skip"
    prune_quiet: bool = False
    pre_commands: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.pull_base not in _PULL_POLICIES:
            raise ConfigError("build.pull_base: invalid policy")
        if self.prune not in _PULL_POLICIES:
            raise ConfigError("build.prune: invalid policy")


@dataclass(frozen=True, slots=True)
class DeliveryConfig:
    mode: DeliveryMode = DeliveryMode.REGISTRY
    compressor: Compressor = Compressor.ZSTD
    remote_load_command: str | None = field(
        default=None, metadata={"allow_empty": True}
    )
    remote_pull: bool = True
    remote_pull_platform: str | None = field(
        default=None, metadata={"allow_empty": True}
    )
    restart_command: str = field(default="", metadata={"allow_empty": True})

    def __post_init__(self) -> None:
        try:
            mode = DeliveryMode(self.mode)
        except ValueError:
            raise ConfigError("delivery.mode: invalid value") from None
        try:
            compressor = Compressor(self.compressor)
        except ValueError:
            raise ConfigError("delivery.compressor: invalid value") from None
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "compressor", compressor)


@dataclass(frozen=True, slots=True)
class ContainerConfig:
    name: str
    command: tuple[str, ...] | None = None
    publish: str | None = None
    env_file: str | None = ".env"
    env_vars: tuple[tuple[str, str], ...] = field(
        default=(), metadata={"allow_empty": True}
    )
    labels: tuple[str, ...] = ()
    volumes: tuple[str, ...] = ()
    network: str | None = None
    platform: str | None = None
    healthcheck_cmd: str | None = None
    healthcheck_options: str = DEFAULT_HEALTHCHECK_OPTIONS
    restart_policy: str = "unless-stopped"


@dataclass(frozen=True, slots=True)
class WheelConfig:
    dist_name: str
    remote_dir: str
    repo_dir: Path | None = None
    remote_python: str = "python3"
    venv_path: str | None = None
    pip_command: tuple[str, ...] | None = None
    tmp_dir: str | None = None
    build_command: tuple[str, ...] | None = None
    pip_args: tuple[str, ...] = ()
    reinstall: str = "same_version"
    uninstall_failure: str = "abort"
    pip_timeout: float | None = field(default=None, metadata={"positive": True})
    command_timeout: float | None = field(default=None, metadata={"positive": True})
    upload_timeout: float | None = field(default=None, metadata={"positive": True})
    pre_install_commands: tuple[str, ...] = ()
    post_install_commands: tuple[str, ...] = ()
    restart_services: tuple[str, ...] = ()
    verify_services: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.reinstall not in _REINSTALL_MODES:
            raise ConfigError("wheel.reinstall: invalid value")
        if self.uninstall_failure not in _UNINSTALL_FAILURE:
            raise ConfigError("wheel.uninstall_failure: invalid value")
        for name in ("pip_timeout", "command_timeout", "upload_timeout"):
            value: object = getattr(self, name)
            if value is None:
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or float(value) <= 0
            ):
                raise ConfigError(f"wheel.{name}: must be a positive number")


@dataclass(frozen=True, slots=True)
class EnvConfig:
    name: str
    ssh_host: str | None = None
    ssh_port: int = 22
    ssh_user: str | None = None
    workpath: str = field(default="", metadata={"allow_empty": True})
    known_hosts: str | None = None
    jump: str | None = None
    client_keys: tuple[str, ...] | None = None
    ssh_password: str | None = field(default=None, repr=False, compare=False)
    key_passphrase: str | None = field(default=None, repr=False, compare=False)
    sudo_password: str | None = field(default=None, repr=False, compare=False)
    load_ssh_config: bool = True
    registry: RegistryConfig | None = None
    env_file: str | None = None
    backups_path: str | None = None
    delivery: DeliveryConfig = field(default_factory=DeliveryConfig)
    containers: dict[str, ContainerConfig] = field(default_factory=dict)
    post_deploy_commands: tuple[str, ...] = ()
    use_sudo: bool = False
    unit_dir: str | None = None
    wheel: WheelConfig | None = None

    def to_ssh_target(self) -> SshTarget | None:
        if self.ssh_host is None:
            return None
        if not self.ssh_user:
            raise ConfigError(
                f"env.{self.name}.ssh_user: required when ssh_host is set"
            )
        keys = None
        if self.client_keys is not None:
            keys = tuple(Path(item).expanduser() for item in self.client_keys)
        return SshTarget(
            host=self.ssh_host,
            port=self.ssh_port,
            user=self.ssh_user,
            known_hosts=self.known_hosts,
            jump=parse_ssh_jump(self.jump, known_hosts=self.known_hosts),
            client_keys=keys,
            ssh_password=self.ssh_password,
            key_passphrase=self.key_passphrase,
            sudo_password=self.sudo_password,
            load_ssh_config=self.load_ssh_config,
        )


@dataclass(frozen=True, slots=True)
class ProjectConfig:
    name: str
    registry: RegistryConfig | None
    build: BuildConfig | None
    envs: Mapping[str, EnvConfig]

    def env(self, name: str) -> EnvConfig:
        try:
            return self.envs[name]
        except KeyError:
            available = ", ".join(sorted(self.envs)) or "(none)"
            raise ConfigError(
                f"env.{name}: unknown env; available: {available}"
            ) from None

    def resolve_registry(self, env: str) -> RegistryConfig:
        selected = self.env(env)
        registry = selected.registry or self.registry
        if registry is None:
            raise ConfigError(f"env.{env}.registry: registry is not configured")
        return registry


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


def _normalize_str_list(value: object, path: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise _error(path, "must be an array of strings")
    return tuple(
        _require_string(item, f"{path}[{index}]") for index, item in enumerate(value)
    )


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


def _normalize_port(value: object, path: str) -> int:
    if isinstance(value, bool):
        raise _error(path, "must be a decimal port number")
    match value:
        case int():
            port = value
        case str() if value.isascii() and value.isdigit():
            port = int(value)
        case _:
            raise _error(path, "must be a decimal port number")
    if not 0 < port < 65536:
        raise _error(path, "out of range")
    return port


def _normalize_build(raw: object) -> dict[str, object]:
    data = _as_table(raw, "build")
    if "build_args" in data:
        data["build_args"] = _normalize_pairs(data["build_args"], "build.build_args")
    return data


def _normalize_container(name: str, raw: object, path: str) -> dict[str, object]:
    data = _as_table(raw, path)
    if "name" not in data:
        data["name"] = name
    raw_command = data.get("command")
    if isinstance(raw_command, str):
        data["command"] = shlex.split(raw_command)
    if data.get("env_file") is False:
        data["env_file"] = None
    if "env_vars" in data:
        data["env_vars"] = _normalize_pairs(data["env_vars"], f"{path}.env_vars")
    return data


def _normalize_wheel(raw: object, path: str, *, base_dir: Path) -> dict[str, object]:
    data = _as_table(raw, path)
    if "force_reinstall" in data:
        force = data.pop("force_reinstall")
        if not isinstance(force, bool):
            raise _error(f"{path}.force_reinstall", "must be a boolean")
        if force:
            data["reinstall"] = "always"
    if "repo_dir" in data:
        raw_repo = data["repo_dir"]
        match raw_repo:
            case Path():
                repo = raw_repo
            case str() if raw_repo:
                repo = Path(raw_repo).expanduser()
                if not repo.is_absolute():
                    repo = (base_dir / repo).resolve()
            case _:
                raise _error(f"{path}.repo_dir", "must be a non-empty string")
        data["repo_dir"] = repo
    return data


def _normalize_env(
    raw: Mapping[str, object],
    *,
    name: str,
    base_dir: Path,
    path_prefix: str | None = None,
) -> dict[str, object]:
    path = path_prefix or f"env.{name}"
    data = dict(raw)
    if "ssh_port" in data:
        data["ssh_port"] = _normalize_port(data["ssh_port"], f"{path}.ssh_port")
    raw_containers = data.get("containers")
    layer_env_file = data.get("env_file")
    inherited_env_file = layer_env_file if isinstance(layer_env_file, str) else None
    if isinstance(raw_containers, Mapping):
        normalized_containers: dict[str, object] = {}
        for raw_name, raw_container in raw_containers.items():
            cname = str(raw_name)
            entry = _normalize_container(
                cname, raw_container, f"{path}.containers.{cname}"
            )
            if "env_file" not in entry:
                entry["env_file"] = inherited_env_file
            normalized_containers[cname] = entry
        data["containers"] = normalized_containers
    if "wheel" in data:
        wheel_raw = data["wheel"]
        match wheel_raw:
            case Mapping():
                data["wheel"] = (
                    _normalize_wheel(wheel_raw, f"{path}.wheel", base_dir=base_dir)
                    if wheel_raw
                    else None
                )
            case None:
                data["wheel"] = None
    data["name"] = name
    return data


def _validate_value(
    value: object,
    annotation: object,
    path: str,
    *,
    allow_empty: bool,
    positive: bool = False,
) -> None:
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin in (Union, types.UnionType):
        if value is None and type(None) in args:
            return
        errors: list[ConfigError] = []
        for arg in args:
            if arg is type(None):
                continue
            try:
                _validate_value(
                    value,
                    arg,
                    path,
                    allow_empty=allow_empty,
                    positive=positive,
                )
                return
            except ConfigError as exc:
                errors.append(exc)
        if errors:
            raise errors[0] from None
        raise _error(path, "invalid field type")
    if annotation is type(None):
        if value is not None:
            raise _error(path, "invalid field type")
        return
    if origin in (tuple, list):
        if not isinstance(value, (list, tuple)):
            raise _error(path, "must be an array")
        if not args:
            return
        if len(args) == 2 and args[1] is Ellipsis:
            for index, item in enumerate(value):
                _validate_value(
                    item, args[0], f"{path}[{index}]", allow_empty=allow_empty
                )
            return
        if len(value) != len(args):
            raise _error(path, "invalid array length")
        for index, (item, item_type) in enumerate(zip(value, args)):
            _validate_value(
                item, item_type, f"{path}[{index}]", allow_empty=allow_empty
            )
        return
    if origin in (dict, Mapping):
        if not isinstance(value, Mapping):
            raise _error(path, "must be a table")
        key_type = args[0] if len(args) == 2 else str
        value_type = args[1] if len(args) == 2 else object
        for key, item in value.items():
            _validate_value(key, key_type, f"{path}.{key}", allow_empty=False)
            _validate_value(item, value_type, f"{path}.{key}", allow_empty=allow_empty)
        return
    if isinstance(annotation, type) and is_dataclass(annotation):
        _validate_dataclass(annotation, value, path)
        return
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        if isinstance(value, annotation):
            return
        if isinstance(value, str):
            try:
                annotation(value)
                return
            except ValueError:
                pass
        raise _error(path, "invalid value")
    if annotation is bool:
        if type(value) is not bool:
            raise _error(path, "must be a boolean")
        return
    if annotation is int:
        if type(value) is not int:
            raise _error(path, "must be an integer")
        return
    if annotation is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _error(path, "must be a number")
        if positive and (not math.isfinite(float(value)) or float(value) <= 0):
            raise _error(path, "must be a positive number")
        return
    if annotation is str:
        if not isinstance(value, str):
            raise _error(path, "must be a string")
        if not allow_empty and not value:
            raise _error(path, "must be a non-empty string")
        return
    if annotation is Path:
        if not isinstance(value, Path):
            raise _error(path, "must be a path")
        return
    raise _error(path, "invalid field type")


def _validate_dataclass(cls: type[Any], value: object, path: str) -> None:
    if not isinstance(value, Mapping):
        raise _error(path, "must be a table")
    hints = get_type_hints(cls)
    known = set(hints)
    for raw_key in value:
        if not isinstance(raw_key, str) or raw_key not in known:
            raise _error(f"{path}.{raw_key}", "unknown key")
    mapping: Mapping[object, object] = value
    for item in fields(cls):
        if item.name in mapping:
            _validate_value(
                mapping[item.name],
                hints[item.name],
                f"{path}.{item.name}",
                allow_empty=bool(item.metadata.get("allow_empty", False)),
                positive=bool(item.metadata.get("positive", False)),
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


_SCALAR_FIELD_ALIASES = {
    "deploy_ssh_host": "ssh_host",
    "deploy_ssh_port": "ssh_port",
    "deploy_ssh_user": "ssh_user",
    "deploy_ssh_password": "ssh_password",
    "deploy_work_path": "workpath",
    "deploy_env_file": "env_file",
    "deploy_backups_path": "backups_path",
    "deploy_unit_dir": "unit_dir",
}
_REGISTRY_FIELD_ALIASES = {
    "cr_host_name": "host",
    "cr_name_space": "namespace",
    "image_name": "image",
}
_WHEEL_FIELD_ALIASES = {
    "deploy_venv_path": "venv_path",
    "deploy_tmp_dir": "tmp_dir",
}


def _canonicalize_layer(raw: Mapping[str, object], *, path: str) -> dict[str, object]:
    data = dict(raw)
    for old, new in _SCALAR_FIELD_ALIASES.items():
        if old in data:
            value = data.pop(old)
            if new not in data:
                data[new] = value
    registry_aliases: dict[str, object] = {}
    for old, new in _REGISTRY_FIELD_ALIASES.items():
        if old in data:
            registry_aliases[new] = data.pop(old)
    if registry_aliases:
        registry = (
            _as_table(data["registry"], f"{path}.registry")
            if "registry" in data
            else {}
        )
        for key, value in registry_aliases.items():
            registry.setdefault(key, value)
        data["registry"] = registry
    wheel_aliases: dict[str, object] = {}
    for old, new in _WHEEL_FIELD_ALIASES.items():
        if old in data:
            wheel_aliases[new] = data.pop(old)
    if wheel_aliases:
        wheel = _as_table(data["wheel"], f"{path}.wheel") if "wheel" in data else {}
        for key, value in wheel_aliases.items():
            wheel.setdefault(key, value)
        data["wheel"] = wheel
    return data


def _deep_merge(base: dict[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = dict(value) if isinstance(value, dict) else value
    return result


_TEMPLATE_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_-]*(?::[A-Za-z0-9_-]+)?)\}")


def render_command_template(
    template: str,
    *,
    project: str,
    env: str,
    workpath: str,
    image: str,
    containers: Mapping[str, ContainerConfig],
) -> str:
    """Render documented bare placeholders; leave shell/awk braces untouched."""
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
            result.append(shlex.quote(containers[name].name))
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


def load_config(
    path: Path | str = "deploy.toml",
    *,
    name: str | None = None,
    env: str | None = None,
    extra_tables: Sequence[str] = (),
) -> ProjectConfig:
    """Load, normalize and map deploy.toml without echoing private values."""
    config_path = Path(path)
    root = _read_toml(config_path)
    allowed_top = {"registry", "build", "env", *extra_tables}
    _reject_unknown(root, frozenset(allowed_top), "deploy")
    project_registry = (
        _from_mapping(RegistryConfig, root["registry"], "registry")
        if "registry" in root
        else None
    )
    build = (
        _from_mapping(BuildConfig, _normalize_build(root["build"]), "build")
        if "build" in root
        else None
    )
    env_table = _as_table(root.get("env", {}), "env")
    base_table = (
        _canonicalize_layer(_as_table(env_table["base"], "env.base"), path="env.base")
        if "base" in env_table
        else {}
    )
    env_names = [key for key in env_table if key != "base"]
    if env is not None:
        if env == "base" or env not in env_table:
            available = ", ".join(sorted(env_names)) or "(none)"
            raise ConfigError(f"env.{env}: unknown env; available: {available}")
        env_names = [env]
    envs: dict[str, EnvConfig] = {}
    base_dir = config_path.resolve().parent
    for env_name in env_names:
        env_raw = _as_table(env_table[env_name], f"env.{env_name}")
        env_layer = _canonicalize_layer(env_raw, path=f"env.{env_name}")
        merged = _deep_merge(dict(base_table), env_layer)
        env_data = _normalize_env(
            merged,
            name=env_name,
            base_dir=base_dir,
        )
        envs[env_name] = _from_mapping(EnvConfig, env_data, f"env.{env_name}")
    return ProjectConfig(
        name=name if name is not None else config_path.resolve().parent.name,
        registry=project_registry,
        build=build,
        envs=envs,
    )


def load_target_config(path: Path | str, *, project: str, target: str) -> ProjectConfig:
    """Normalize the legacy router ``[ssh]`` + ``[deploy.<target>]`` layout."""
    config_path = Path(path)
    root = _read_toml(config_path)
    _reject_unknown(root, frozenset({"ssh", "deploy"}), "deploy")
    ssh_table = _as_table(root.get("ssh"), "ssh")
    deploy_table = _as_table(root.get("deploy"), "deploy")
    if target not in deploy_table:
        available = ", ".join(sorted(deploy_table)) or "(none)"
        raise ConfigError(f"deploy.{target}: unknown target; available: {available}")
    _reject_unknown(
        ssh_table,
        frozenset(
            {"host", "port", "username", "use_sudo", "known_hosts", "client_keys"}
        ),
        "ssh",
    )
    section = _as_table(deploy_table[target], f"deploy.{target}")
    allowed_section = {
        "repo_dir",
        "dist_name",
        "remote_dir",
        "remote_python",
        "pre_install_commands",
        "post_install_commands",
        "restart_services",
        "verify_services",
        "force_reinstall",
        "pip_args",
    }
    _reject_unknown(section, frozenset(allowed_section), f"deploy.{target}")
    host = _require_string(ssh_table.get("host"), "ssh.host")
    user = _require_string(ssh_table.get("username"), "ssh.username")
    port = _normalize_port(ssh_table.get("port", 22), "ssh.port")
    if "client_keys" in ssh_table:
        raw_keys = ssh_table["client_keys"]
        if not isinstance(raw_keys, list):
            raise _error("ssh.client_keys", "must be an array of strings")
        client_keys: tuple[str, ...] | None = (
            _normalize_str_list(raw_keys, "ssh.client_keys") if raw_keys else None
        )
    else:
        client_keys = None
    known_hosts = ssh_table.get("known_hosts", "~/.ssh/known_hosts")
    if not isinstance(known_hosts, str):
        raise _error("ssh.known_hosts", "must be a string")
    use_sudo = ssh_table.get("use_sudo", False)
    if not isinstance(use_sudo, bool):
        raise _error("ssh.use_sudo", "must be a boolean")
    repo_dir_raw = _require_string(
        section.get("repo_dir", "."), f"deploy.{target}.repo_dir"
    )
    repo_dir = Path(repo_dir_raw).expanduser().resolve()
    if "pip_args" in section:
        pip_args = list(
            _normalize_str_list(section["pip_args"], f"deploy.{target}.pip_args")
        )
    else:
        pip_args = ["--break-system-packages"]
    wheel_raw: dict[str, object] = {
        "dist_name": _require_string(
            section.get("dist_name"), f"deploy.{target}.dist_name"
        ),
        "remote_dir": section.get("remote_dir", "/tmp/deploy"),
        "repo_dir": repo_dir,
        "remote_python": section.get("remote_python", "python3"),
        "pip_args": pip_args,
        "force_reinstall": section.get("force_reinstall", False),
        "pre_install_commands": section.get("pre_install_commands", []),
        "post_install_commands": section.get("post_install_commands", []),
        "restart_services": section.get("restart_services", []),
        "verify_services": section.get("verify_services", []),
    }
    env_raw: dict[str, object] = {
        "ssh_host": host,
        "ssh_port": port,
        "ssh_user": user,
        "known_hosts": known_hosts,
        "client_keys": client_keys,
        "use_sudo": use_sudo,
        "wheel": wheel_raw,
    }
    env_data = _normalize_env(
        env_raw,
        name=target,
        base_dir=config_path.resolve().parent,
        path_prefix=f"deploy.{target}",
    )
    env = _from_mapping(EnvConfig, env_data, f"deploy.{target}")
    return ProjectConfig(
        name=project,
        registry=None,
        build=None,
        envs={target: env},
    )


for _config_cls in (
    RegistryConfig,
    BuildConfig,
    DeliveryConfig,
    ContainerConfig,
    WheelConfig,
    EnvConfig,
):
    LoadMeta(on_unknown_key="RAISE").bind_to(_config_cls)
