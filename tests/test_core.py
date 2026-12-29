"""Core configuration, execution, registry, pipeline and wheel tests."""

from __future__ import annotations

import inspect
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from deploy_kit.config import (
    DEFAULT_BASE_IMAGE,
    DEFAULT_CONTAINER_ENV_FILE,
    DEFAULT_CONTAINER_NAME_TEMPLATE,
    DEFAULT_CONTAINER_NETWORK,
    DEFAULT_CONTAINER_PLATFORM,
    DEFAULT_CONTAINER_RESTART_POLICY,
    DEFAULT_PG_IMAGE,
    DEFAULT_REPLICA_CONTAINER_NAME_TEMPLATE,
    BuildConfigAbc,
    ClickHouseConfigAbc,
    Compressor,
    ContainerConfigAbc,
    ContainerDeliveryConfigAbc,
    ContainerDeliveryOverrideConfigAbc,
    ContainerMount,
    DeliveryMode,
    DeployConfigAbc,
    DeployEnv,
    DeploymentContext,
    EnvConfigAbc,
    EnvContainerConfigAbc,
    EnvContainerOverridesConfigAbc,
    EnvSshConfigAbc,
    PostgresConfigAbc,
    PullPolicy,
    RegistryConfigAbc,
    ReinstallMode,
    SystemdConfigAbc,
    UninstallFailurePolicy,
    WheelBuildConfigAbc,
    WheelConfigAbc,
    WheelDeliveryConfigAbc,
    WheelDeliveryOverrideConfigAbc,
    WheelPackageConfigAbc,
    WheelPackagesConfigAbc,
    _load_config,
    default_deploy_roles,
    parse_roles,
    parse_wheel_packages,
    render_command_template,
    require_absolute_path,
    resolve_wheel_config,
    resolve_wheel_packages,
    select_deploy_roles,
    select_wheel_packages,
    validate_container_name,
    validate_container_roles,
)
from deploy_kit.docker import (
    WATCHTOWER_DISABLE_LABEL,
    ImageRef,
    resolve_container_spec,
    resolve_container_specs,
)
from deploy_kit.errors import (
    CommandError,
    ConfigError,
    RegistryError,
    SshError,
    ValidationError,
)
from deploy_kit.execution import (
    CommandExecutor,
    redact_secrets,
    remote_output,
    run_checked,
    run_local,
    run_local_warn,
    run_warn,
)
from deploy_kit.pipeline import (
    deploy_env,
    preflight_remote_files,
    recreate_env_containers,
    required_remote_files,
)
from deploy_kit.registry import (
    VersionTag,
    VersionTagPolicy,
    prune_tags,
    prune_version_tags,
)
from deploy_kit.ssh import RunResult
from deploy_kit.wheel import (
    UploadedWheel,
    WheelPlanItem,
    build_wheel,
    deploy_remote_wheel,
    deploy_wheel,
    find_wheel,
    plan_wheels,
    remote_version,
    upload_wheel,
)
from tests.fakes import RecordingSession

SECRET = "s3cr3t-value"
URI = f"postgresql://user:{SECRET}@db.example/app"
REGISTRY_HOST = "registry.example.com"
REGISTRY_NAMESPACE = "example"
IMAGE_NAME = "demo"
DELIVERY_TOP_LOAD_COMMAND = "gunzip -c | docker load"
DELIVERY_TOP_RESTART_COMMAND = "restart-top"
DELIVERY_OVERRIDE_LOAD_COMMAND = "custom-load"
DELIVERY_OVERRIDE_PLATFORM = "linux/arm64"
ENV_REGISTRY_HOST = "env-registry.example.com"
ENV_REGISTRY_NAMESPACE = "env-example"
ENV_REGISTRY_IMAGE = "env-demo"
BASE_REGISTRY_NAMESPACE = "base-example"
BASE_IMAGE = "python:3.15-alpine"
PG_IMAGE = "postgres:18-alpine"
SSH_HOST = "host.example.com"
SSH_USER = "deploy"
STATIC_IP = "172.20.0.122"
MOUNT_SOURCE = "/srv/app/config.toml"
MOUNT_TARGET = "/etc/app.toml"
WORKPATH = "~/app"
REMOTE_WORKPATH = "/srv/app"
VALIDATED_TOKEN = "ready"
INVALID_WORKPATHS = (
    "relative/path",
    "~/",
    "~/../escape",
    "~/apps//app",
    "~other/app",
)
VALID_WORKPATHS = (REMOTE_WORKPATH + "/", WORKPATH, "~")
NETWORK = "app-network"
REMOTE_DIR = "/tmp/deploy"
PIP_TIMEOUT = 35.0
VERSION_ENV = "dev"
VERSION_COMMIT = "abc1234"
VERSION_TZ = timezone(timedelta(hours=8))
VERSION_POSITIVE_TZ = timezone(timedelta(hours=8))
VERSION_NEGATIVE_TZ = timezone(timedelta(hours=-5))
VERSION_NEWEST = datetime(2026, 12, 27, 12, 30, 15, 999999, tzinfo=VERSION_TZ)
VERSION_MIDDLE = datetime(2026, 12, 27, 11, 15, tzinfo=VERSION_TZ)
VERSION_OLDEST = datetime(2026, 12, 26, 9, 0, tzinfo=VERSION_TZ)
VERSION_NEWEST_TEXT = "dev-abc1234-20261227-1230p0800"
VERSION_MIDDLE_TEXT = "dev-abc1234-20261227-1115p0800"
VERSION_OLDEST_TEXT = "dev-abc1234-20261226-0900p0800"
VERSION_UTC_TEXT = "dev-abc1234-20261227-0430Z"
VERSION_NEGATIVE_TEXT = "dev-abc1234-20261226-2330m0500"
INVALID_VERSION_TAGS = (
    "dev-abc1234-20261227-1230",
    "dev-abc1234-20261399-1230Z",
    "dev-abc1234-20261227-1230p0000",
    "dev-abc1234-20261227-1230p2400",
)
COMMAND_TIMEOUT = 45.0
DEFAULT_REMOTE_TIMEOUT = 30.0
DEFAULT_OUTPUT_TIMEOUT = 60.0
UPLOAD_TIMEOUT = 600.0
WHEEL_NAME = "demo-1.2.0-py3-none-any.whl"
WHEEL_VERSION = "1.2.0"
CONTAINER_KEY = "web"
CONTAINER_NAME = "demo-dev-web"
ROLE_WEB = "web"
ROLE_TASKS = "tasks"
ROLE_SCHEDULER = "scheduler"
UNKNOWN_ROLE = "worker"
CONFIGURED_ROLES = (ROLE_WEB, ROLE_TASKS, ROLE_SCHEDULER)
ROLE_SELECTION = f" {ROLE_WEB} , {ROLE_SCHEDULER} "
STAGING_ONE = "one"
STAGING_TWO = "two"
PRD_ENV = DeployEnv.PRD.value
DEV_ENV = DeployEnv.DEV.value
DEPLOY_CONFIG_NAME = "deploy.toml"
REGISTRY_PATH_PATTERN = r"container\.registry"
NON_DATACLASS_ERROR = "deploy: config class must be a dataclass"
OLD_WHEEL_VERSION = "0.9.0"
BUILD_ARGS_FILE = "pyproject.toml"
EXPECTED_DEPLOY_ENVS = ("local", "dev", "test", "uat", "prd")
REMOVED_NAME_OVERRIDE = "custom"
INVALID_SSH_JUMP = "invalid-jump"


@dataclass(frozen=True, slots=True)
class RegistryConfig(RegistryConfigAbc):
    pass


@dataclass(frozen=True, slots=True)
class BuildConfig(BuildConfigAbc):
    pass


@dataclass(frozen=True, slots=True)
class ContainerDeliveryConfig(ContainerDeliveryConfigAbc):
    pass


@dataclass(frozen=True, slots=True)
class ContainerConfig(ContainerConfigAbc):
    registry: RegistryConfig = field(default_factory=RegistryConfig)
    build: BuildConfig = field(default_factory=BuildConfig)
    delivery: ContainerDeliveryConfig = field(default_factory=ContainerDeliveryConfig)


@dataclass(frozen=True, slots=True)
class WheelBuildConfig(WheelBuildConfigAbc):
    pass


@dataclass(frozen=True, slots=True)
class WheelDeliveryConfig(WheelDeliveryConfigAbc):
    pass


@dataclass(frozen=True, slots=True)
class WheelPackagesConfig(WheelPackagesConfigAbc):
    pass


@dataclass(frozen=True, slots=True)
class EnvSshConfig(EnvSshConfigAbc):
    pass


@dataclass(frozen=True, slots=True)
class EnvContainerConfig(EnvContainerConfigAbc):
    pass


@dataclass(frozen=True, slots=True)
class EnvConfig(EnvConfigAbc[EnvContainerConfig]):
    ssh: EnvSshConfig = field(default_factory=EnvSshConfig)
    containers: dict[str, EnvContainerConfig] = field(default_factory=dict)
    wheel: WheelPackagesConfig = field(default_factory=WheelPackagesConfig)
    web_publish: str = ""
    secret_token: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class DeployConfig(DeployConfigAbc[EnvConfig]):
    container: ContainerConfig = field(default_factory=ContainerConfig)
    env: EnvConfig = field(default_factory=EnvConfig)


@dataclass(frozen=True, slots=True)
class ValidatedConfig(DeployConfigAbc[EnvConfig]):
    container: ContainerConfig = field(default_factory=ContainerConfig)
    env: EnvConfig = field(default_factory=EnvConfig)
    required_token: str = ""

    def validate(self) -> None:
        DeployConfigAbc.validate(self)
        if not self.required_token:
            raise ConfigError("required_token: required")


def _write_config(tmp_path: Path, content: str) -> Path:
    path = tmp_path / DEPLOY_CONFIG_NAME
    path.write_text(content, encoding="utf-8")
    return path


def test_deploy_env_enum_exposes_standard_env_values() -> None:
    assert tuple(env.value for env in DeployEnv) == EXPECTED_DEPLOY_ENVS
    assert DeployEnv.DEV == "dev"
    assert DeployEnv("prd") is DeployEnv.PRD


def test_config_loads_nested_tables_and_defaults(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f"""
name = "{IMAGE_NAME}"

[container]
roles = ["web", "tasks", "scheduler"]

[container.registry]
host = "{REGISTRY_HOST}"
namespace = "{REGISTRY_NAMESPACE}"
image = "{IMAGE_NAME}"

[container.build]
base_image = "{BASE_IMAGE}"
pull_base = "check"

[container.build.build_args]
FOO = "bar"

[container.delivery]
mode = "registry"
compressor = "zstd"

[env.base]
workpath = "{WORKPATH}"
container_env_file = "container.env"
container_network = "{NETWORK}"

[env.base.wheel.packages.demo.build]
dist_name = "{IMAGE_NAME}"
repo_dir = "pkg"
build_command = ["python", "-m", "build"]

[env.base.wheel.packages.demo.delivery]
verify_services = ["demo-service"]

[env.base.wheel.delivery]
remote_dir = "{REMOTE_DIR}"
remote_python = "python3"
pip_timeout = {PIP_TIMEOUT}

[env.base.ssh]
host = "{SSH_HOST}"
user = "{SSH_USER}"
port = 22

[env.base.containers.web]
command = ["web"]
publish = "127.0.0.1:8000:8000"

[env.dev]
web_publish = "0.0.0.0:20101"

[env.dev.ssh]
host = "dev.example.com"

[env.dev.containers.web]
env_vars = {{ FOO = "1" }}
ip = "{STATIC_IP}"

[[env.dev.containers.web.mounts]]
source = "{MOUNT_SOURCE}"
target = "{MOUNT_TARGET}"
read_only = true

[env.dev.wheel.delivery]
pip_timeout = {UPLOAD_TIMEOUT}
""",
    )
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    assert project.name == IMAGE_NAME
    assert project.container.registry is not None
    assert project.container.registry.host == REGISTRY_HOST
    assert project.container.build is not None
    assert project.container.build.build_args == (("FOO", "bar"),)
    assert project.container.roles == CONFIGURED_ROLES
    assert project.roles == CONFIGURED_ROLES
    package = project.wheel.packages["demo"]
    assert package.build.repo_dir == (tmp_path / "pkg").resolve()
    assert package.build.build_command == ("python", "-m", "build")
    assert package.delivery.verify_services == ("demo-service",)
    assert project.wheel.delivery.remote_dir == REMOTE_DIR
    env = project.env
    assert env.name == DEV_ENV
    assert env.workpath == WORKPATH
    assert env.ssh.host == "dev.example.com"
    assert env.ssh.user == SSH_USER
    assert env.web_publish == "0.0.0.0:20101"
    assert project.delivery.mode is DeliveryMode.REGISTRY
    assert env.containers[CONTAINER_KEY].env_file is None
    assert env.containers[CONTAINER_KEY].network is None
    assert env.containers[CONTAINER_KEY].platform is None
    assert env.containers[CONTAINER_KEY].restart_policy is None
    assert isinstance(env.containers[CONTAINER_KEY], EnvContainerConfig)
    assert env.containers[CONTAINER_KEY].env_vars == (("FOO", "1"),)
    assert env.containers[CONTAINER_KEY].ip == STATIC_IP
    assert env.containers[CONTAINER_KEY].mounts == (
        ContainerMount(MOUNT_SOURCE, MOUNT_TARGET, True),
    )
    assert project.container.build.pull_base is PullPolicy.CHECK
    assert env.wheel.packages["demo"].build.dist_name == IMAGE_NAME
    assert env.wheel.delivery.remote_dir == REMOTE_DIR
    assert env.wheel.delivery.pip_timeout == UPLOAD_TIMEOUT


def test_config_loads_postgres_and_clickhouse_sections(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f"""
[env.base]
backups_dir_name = "snapshots"

[env.base.postgres]
image = "{PG_IMAGE}"
keep_days = 7
admin_database_uri = "postgresql://postgres:secret@db.example/app"
restore_target_db = "app_restore"

[env.base.clickhouse]
backup_container_dir = "/data/backups"
schema_timeout = 30.0

[env.dev.postgres]
keep_days = 14

[env.dev.clickhouse]
backup_timeout = 120.0
""",
    )
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    env = project.env
    assert isinstance(env.postgres, PostgresConfigAbc)
    assert isinstance(env.clickhouse, ClickHouseConfigAbc)
    assert env.postgres.image == PG_IMAGE
    assert (
        env.postgres.admin_database_uri == "postgresql://postgres:secret@db.example/app"
    )
    assert env.postgres.restore_target_db == "app_restore"
    assert env.backups_dir_name == "snapshots"
    assert env.postgres.keep_days == 14
    assert env.postgres.migration_table == "django_migrations"
    assert env.clickhouse.backup_container_dir == "/data/backups"
    assert env.clickhouse.schema_timeout == 30.0
    assert env.clickhouse.backup_timeout == 120.0
    assert env.clickhouse.restore_timeout == 7200.0


def test_config_rejects_invalid_clickhouse_timeout(tmp_path: Path) -> None:
    clickhouse_path = _write_config(
        tmp_path,
        """
[env.dev.clickhouse]
schema_timeout = -1
""",
    )
    with pytest.raises(ConfigError, match=r"env\.dev\.clickhouse\.schema_timeout"):
        DeployConfig.from_toml(clickhouse_path, env=DEV_ENV)


def test_config_selected_env_skips_other_env_validation(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f"""
[env.dev.ssh]
host = "{SSH_HOST}"
user = "{SSH_USER}"

[env.prd]
secret_token = "bad"
[env.prd.ssh]
port = "broken"
""",
    )
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    assert project.env.name == DEV_ENV
    assert project.env.ssh.host == SSH_HOST
    with pytest.raises(ConfigError, match="env.prd"):
        DeployConfig.from_toml(path, env=PRD_ENV)
    with pytest.raises(ConfigError, match="expected a single environment"):
        DeployConfig.from_toml(path)


def test_config_strict_types_unknown_keys_and_no_compat_aliases(
    tmp_path: Path,
) -> None:
    snippets = (
        ("[container.build]\nbase_image = 123\n[env.dev]\n", "base_image"),
        ("[env.dev.ssh]\nload_ssh_config = 1\n", "load_ssh_config"),
        ("[env.dev]\nsecret_token = 1\n", "secret_token"),
        ('[env.dev.containers.web]\nlabels = "x"\n', "labels"),
        (
            "[env.dev.wheel.delivery]\npip_timeout = false\n",
            "pip_timeout",
        ),
        ('[wheel.build]\ndist_name = "x"\n[env.dev]\n', "deploy.wheel"),
        ('[registry]\nhost = "x"\n', "deploy.registry"),
        ('[env.dev]\nssh_host = "x"\n', "ssh_host"),
        ('[env.dev.delivery]\nmode = "registry"\n', "delivery"),
        ('[env.dev]\nwheel = "x"\n', "env.dev.wheel"),
    )
    for content, expected in snippets:
        path = _write_config(tmp_path, content)
        with pytest.raises(ConfigError, match=re.escape(expected)):
            DeployConfig.from_toml(path, env=DEV_ENV)


def test_config_secret_repr_and_error_do_not_leak_values(tmp_path: Path) -> None:
    path = _write_config(tmp_path, f'[env.dev]\nsecret_token = "{SECRET}"\n')
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    assert SECRET not in repr(project)
    path.write_text(f'[env.dev.ssh]\nport = "{SECRET}"\n', encoding="utf-8")
    with pytest.raises(ConfigError) as caught:
        DeployConfig.from_toml(path, env=DEV_ENV)
    assert SECRET not in str(caught.value)
    assert caught.value.__cause__ is None


def test_config_defaults_allow_missing_optional_sections(tmp_path: Path) -> None:
    path = _write_config(tmp_path, "[env.dev]\n")
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    env = project.env
    assert isinstance(project.container.registry, RegistryConfig)
    assert project.container.registry.host == ""
    assert isinstance(project.container.build, BuildConfig)
    assert project.container.build.base_image == ""
    assert env.ssh.host == ""
    assert env.ssh.known_hosts == ""
    assert env.ssh.client_keys == ()
    assert env.container_env_file == DEFAULT_CONTAINER_ENV_FILE
    assert env.container_network == DEFAULT_CONTAINER_NETWORK
    assert env.container_platform == DEFAULT_CONTAINER_PLATFORM
    assert env.container_restart_policy == DEFAULT_CONTAINER_RESTART_POLICY
    assert env.backups_path == ""
    assert env.backups_dir_name == "backups"
    assert project.container.delivery.mode is DeliveryMode.REGISTRY
    assert project.container.roles == ()
    assert project.delivery.mode is DeliveryMode.REGISTRY
    assert project.roles == ()
    assert env.container.delivery.mode is None
    assert env.wheel.packages == {}
    assert env.wheel.delivery.remote_dir == ""
    assert env.containers == {}
    with pytest.raises(ConfigError, match=REGISTRY_PATH_PATTERN):
        _ = project.registry
    with pytest.raises(ConfigError, match=REGISTRY_PATH_PATTERN):
        _ = project.image_ref
    with pytest.raises(ConfigError, match=REGISTRY_PATH_PATTERN):
        _ = project.image_full_name


def test_config_roles_reject_old_and_invalid_shapes(tmp_path: Path) -> None:
    cases = (
        ('roles = ["web"]\n[env.dev]\n', r"deploy\.roles"),
        ('[container]\nroles = "web"\n[env.dev]\n', r"container\.roles"),
        ("[container]\nroles = [1]\n[env.dev]\n", r"container\.roles"),
    )
    for content, pattern in cases:
        path = _write_config(tmp_path, content)
        with pytest.raises(ConfigError, match=pattern):
            DeployConfig.from_toml(path, env=DEV_ENV)


def test_parse_roles_selects_configured_roles() -> None:
    assert parse_roles("", CONFIGURED_ROLES) == CONFIGURED_ROLES
    assert parse_roles("  ,  ", CONFIGURED_ROLES) == CONFIGURED_ROLES
    assert parse_roles(ROLE_SELECTION, CONFIGURED_ROLES) == (
        ROLE_WEB,
        ROLE_SCHEDULER,
    )
    with pytest.raises(ConfigError, match=r"container\.roles: required"):
        parse_roles("", ())
    with pytest.raises(ConfigError, match=r"container\.roles: unknown roles"):
        parse_roles(UNKNOWN_ROLE, CONFIGURED_ROLES)


def test_config_roles_property_reads_programmatic_container_config() -> None:
    project = DeployConfig(
        container=ContainerConfig(roles=CONFIGURED_ROLES),
        env=EnvConfig(name=DEV_ENV),
    )
    assert project.roles == CONFIGURED_ROLES


def test_config_from_toml_defaults_to_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, f"[env.{DEV_ENV}]\n")
    monkeypatch.chdir(tmp_path)
    project = DeployConfig.from_toml(env=DEV_ENV)
    assert project.env.name == DEV_ENV


def test_config_load_rejects_non_dataclass_target(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=NON_DATACLASS_ERROR):
        _load_config(object, tmp_path / DEPLOY_CONFIG_NAME)


def test_config_allows_explicit_empty_strings(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        """
[container.registry]
host = ""
namespace = ""
image = ""

[container.build]
base_image = ""

[env.dev]
workpath = ""
web_publish = ""
secret_token = ""

[env.dev.wheel.delivery]
remote_dir = ""
venv_path = ""
""",
    )
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    env = project.env
    assert (
        project.container.registry is not None and project.container.registry.host == ""
    )
    assert (
        project.container.build is not None and project.container.build.base_image == ""
    )
    assert project.wheel.packages == {}
    assert project.wheel.delivery.remote_dir == ""
    assert env.workpath == ""
    assert env.web_publish == ""
    assert env.secret_token == ""


@pytest.mark.parametrize("port", [0, -1, 65536, 70000])
def test_config_rejects_ssh_port_out_of_range(tmp_path: Path, port: int) -> None:
    path = _write_config(tmp_path, f"[env.dev]\n[env.dev.ssh]\nport = {port}\n")
    with pytest.raises(ConfigError, match=r"env\.dev\.ssh\.port"):
        DeployConfig.from_toml(path, env=DEV_ENV)


@pytest.mark.parametrize("port", [1, 65535])
def test_config_accepts_ssh_port_boundaries(tmp_path: Path, port: int) -> None:
    path = _write_config(tmp_path, f"[env.dev]\n[env.dev.ssh]\nport = {port}\n")
    env = DeployConfig.from_toml(path, env=DEV_ENV).env
    assert env.ssh.port == port


def test_config_rejects_non_integer_ssh_port(tmp_path: Path) -> None:
    path = _write_config(tmp_path, '[env.dev]\n[env.dev.ssh]\nport = "22"\n')
    with pytest.raises(ConfigError, match=r"env\.dev\.ssh\.port"):
        DeployConfig.from_toml(path, env=DEV_ENV)


def test_config_policy_error_paths_use_nested_keys(tmp_path: Path) -> None:
    cases = (
        (
            '[container.build]\npull_base = "bad"\n[env.dev]\n',
            r"container\.build\.pull_base",
        ),
        ('[container.build]\nprune = "bad"\n[env.dev]\n', r"container\.build\.prune"),
        (
            '[container.delivery]\nmode = "bad"\n[env.dev]\n',
            r"container\.delivery\.mode",
        ),
        (
            '[env.dev.container.delivery]\ncompressor = "bad"\n',
            r"env\.dev\.container\.delivery\.compressor",
        ),
        (
            '[env.dev.wheel.delivery]\nreinstall = "bad"\n',
            r"env\.dev\.wheel\.delivery\.reinstall",
        ),
        (
            '[env.dev.wheel.delivery]\nuninstall_failure = "bad"\n',
            r"env\.dev\.wheel\.delivery\.uninstall_failure",
        ),
        (
            "[env.dev.wheel.delivery]\npip_timeout = 0\n",
            r"env\.dev\.wheel\.delivery\.pip_timeout",
        ),
    )
    for content, pattern in cases:
        path = _write_config(tmp_path, content)
        with pytest.raises(ConfigError, match=pattern):
            DeployConfig.from_toml(path, env=DEV_ENV)


def test_config_rejects_non_table_env_fields(tmp_path: Path) -> None:
    cases = (
        ("env = false\n", r"env"),
        ("[env.dev]\nwheel = []\n", r"env\.dev\.wheel"),
    )
    for content, pattern in cases:
        path = _write_config(tmp_path, content)
        with pytest.raises(ConfigError, match=pattern):
            DeployConfig.from_toml(path, env=DEV_ENV)


def test_config_programmatic_policy_errors_use_nested_paths() -> None:
    with pytest.raises(ConfigError, match=r"container\.build\.pull_base"):
        BuildConfig(pull_base="bad")  # type: ignore[arg-type]
    with pytest.raises(ConfigError, match=r"wheel\.delivery\.reinstall"):
        WheelDeliveryConfig(reinstall="bad")  # type: ignore[arg-type]
    with pytest.raises(ConfigError, match=r"container\.delivery\.compressor"):
        ContainerDeliveryConfig(compressor="bad")  # type: ignore[arg-type]
    with pytest.raises(ConfigError, match=r"env\.container\.delivery\.compressor"):
        ContainerDeliveryOverrideConfigAbc(compressor="bad")  # type: ignore[arg-type]


def test_config_policy_enums_coerce_strings_and_keep_defaults() -> None:
    build = BuildConfig(
        pull_base=PullPolicy.CHECK.value, prune=PullPolicy.WARN.value
    )  # type: ignore[arg-type]
    assert build.pull_base is PullPolicy.CHECK
    assert build.prune is PullPolicy.WARN
    wheel = WheelDeliveryConfig(
        reinstall=ReinstallMode.ALWAYS.value,
        uninstall_failure=UninstallFailurePolicy.WARN.value,
    )  # type: ignore[arg-type]
    assert wheel.reinstall is ReinstallMode.ALWAYS
    assert wheel.uninstall_failure is UninstallFailurePolicy.WARN
    assert BuildConfig().pull_base is PullPolicy.WARN
    assert BuildConfig().prune is PullPolicy.SKIP
    assert WheelDeliveryConfig().reinstall is ReinstallMode.SAME_VERSION
    assert WheelDeliveryConfig().uninstall_failure is UninstallFailurePolicy.ABORT
    delivery = ContainerDeliveryConfig(
        mode=DeliveryMode.STREAM.value,  # type: ignore[arg-type]
        compressor=Compressor.GZIP.value,  # type: ignore[arg-type]
    )
    assert delivery.mode is DeliveryMode.STREAM
    assert delivery.compressor is Compressor.GZIP
    override = ContainerDeliveryOverrideConfigAbc(
        mode=DeliveryMode.STREAM.value,  # type: ignore[arg-type]
        compressor=Compressor.GZIP.value,  # type: ignore[arg-type]
    )
    assert override.mode is DeliveryMode.STREAM
    assert override.compressor is Compressor.GZIP
    assert ContainerDeliveryOverrideConfigAbc().mode is None


def test_config_delivery_merges_top_level_and_env_override(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f"""
[container.delivery]
mode = "registry"
compressor = "{Compressor.GZIP.value}"
remote_load_command = "{DELIVERY_TOP_LOAD_COMMAND}"
remote_pull = true
remote_pull_platform = "{DEFAULT_CONTAINER_PLATFORM}"
restart_command = "{DELIVERY_TOP_RESTART_COMMAND}"

[env.dev]
[env.dev.container.delivery]
mode = "stream"
remote_load_command = ""
remote_pull = false
remote_pull_platform = "{DELIVERY_OVERRIDE_PLATFORM}"
restart_command = ""
""",
    )
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    delivery = project.delivery
    assert delivery.mode is DeliveryMode.STREAM
    assert delivery.compressor is Compressor.GZIP
    assert delivery.remote_load_command == ""
    assert delivery.remote_pull is False
    assert delivery.remote_pull_platform == DELIVERY_OVERRIDE_PLATFORM
    assert delivery.restart_command == ""
    assert project.container.delivery.remote_load_command == DELIVERY_TOP_LOAD_COMMAND
    assert project.env.container.delivery.compressor is None


def test_config_delivery_env_base_precedence(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f"""
[container.delivery]
mode = "registry"
compressor = "zstd"
remote_pull_platform = "{DEFAULT_CONTAINER_PLATFORM}"

[env.base.container.delivery]
compressor = "{Compressor.GZIP.value}"
remote_pull = false

[env.dev]
[env.dev.container.delivery]
mode = "stream"

[env.prd]
""",
    )
    dev = DeployConfig.from_toml(path, env=DEV_ENV).delivery
    assert dev.mode is DeliveryMode.STREAM
    assert dev.compressor is Compressor.GZIP
    assert dev.remote_pull is False
    assert dev.remote_pull_platform == DEFAULT_CONTAINER_PLATFORM
    prd = DeployConfig.from_toml(path, env=PRD_ENV).delivery
    assert prd.mode is DeliveryMode.REGISTRY
    assert prd.compressor is Compressor.GZIP
    assert prd.remote_pull is False


def test_config_delivery_rejects_old_and_invalid_shapes(tmp_path: Path) -> None:
    cases = (
        (
            '[env.dev.container_delivery]\nmode = "stream"\n',
            r"env\.dev\.container_delivery",
        ),
        ('[env.dev.container]\nunknown = "x"\n', r"env\.dev\.container\.unknown"),
        (
            '[env.dev.container]\ndelivery = "x"\n',
            r"env\.dev\.container\.delivery",
        ),
        (
            '[env.dev.container.delivery]\nunknown = "x"\n',
            r"env\.dev\.container\.delivery\.unknown",
        ),
        ("[env.dev]\ncontainer = []\n", r"env\.dev\.container"),
    )
    for content, pattern in cases:
        path = _write_config(tmp_path, content)
        with pytest.raises(ConfigError, match=pattern):
            DeployConfig.from_toml(path, env=DEV_ENV)


def test_config_delivery_property_merges_programmatic_config() -> None:
    project = DeployConfig(
        name=IMAGE_NAME,
        container=ContainerConfig(
            registry=RegistryConfig(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME),
            build=BuildConfig(base_image=BASE_IMAGE),
            delivery=ContainerDeliveryConfig(
                mode=DeliveryMode.REGISTRY,
                compressor=Compressor.GZIP,
                remote_load_command=DELIVERY_TOP_LOAD_COMMAND,
                remote_pull=True,
                remote_pull_platform=DEFAULT_CONTAINER_PLATFORM,
                restart_command=DELIVERY_TOP_RESTART_COMMAND,
            ),
        ),
        env=EnvConfig(
            name=DEV_ENV,
            container=EnvContainerOverridesConfigAbc(
                delivery=ContainerDeliveryOverrideConfigAbc(
                    mode=DeliveryMode.STREAM,
                    remote_pull=False,
                    remote_load_command="",
                )
            ),
        ),
    )
    delivery = project.delivery
    assert delivery.mode is DeliveryMode.STREAM
    assert delivery.compressor is Compressor.GZIP
    assert delivery.remote_load_command == ""
    assert delivery.remote_pull is False
    assert delivery.remote_pull_platform == DEFAULT_CONTAINER_PLATFORM
    assert delivery.restart_command == DELIVERY_TOP_RESTART_COMMAND


def test_config_registry_requires_top_level_components(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f"""
[container.registry]
host = "{REGISTRY_HOST}"

[env.dev]
[env.dev.container_registry]
host = "env-registry.example.com"
""",
    )
    with pytest.raises(ConfigError, match=r"env\.dev\.container_registry: unknown key"):
        DeployConfig.from_toml(path, env=DEV_ENV)

    partial = _write_config(
        tmp_path,
        f"""
[container.registry]
host = "{REGISTRY_HOST}"

[env.dev]
""",
    )
    project = DeployConfig.from_toml(partial, env=DEV_ENV)
    with pytest.raises(ConfigError, match=r"container\.registry\.namespace"):
        _ = project.registry

    complete = _write_config(
        tmp_path,
        f"""
[container.registry]
host = "{REGISTRY_HOST}"
namespace = "{REGISTRY_NAMESPACE}"
image = "{IMAGE_NAME}"

[env.dev]
""",
    )
    registry = DeployConfig.from_toml(complete, env=DEV_ENV).registry
    assert (registry.host, registry.namespace, registry.image) == (
        REGISTRY_HOST,
        REGISTRY_NAMESPACE,
        IMAGE_NAME,
    )


def test_config_env_registry_overrides_top_level(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f"""
[container.registry]
host = "{REGISTRY_HOST}"
namespace = "{REGISTRY_NAMESPACE}"
image = "{IMAGE_NAME}"

[env.dev.registry]
host = "{ENV_REGISTRY_HOST}"
namespace = "{ENV_REGISTRY_NAMESPACE}"
image = "{ENV_REGISTRY_IMAGE}"
""",
    )
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    registry = project.registry
    assert (registry.host, registry.namespace, registry.image) == (
        ENV_REGISTRY_HOST,
        ENV_REGISTRY_NAMESPACE,
        ENV_REGISTRY_IMAGE,
    )
    assert project.image_ref == ImageRef(
        ENV_REGISTRY_HOST, ENV_REGISTRY_NAMESPACE, ENV_REGISTRY_IMAGE, DEV_ENV
    )
    assert project.image_full_name == (
        f"{ENV_REGISTRY_HOST}/{ENV_REGISTRY_NAMESPACE}/{ENV_REGISTRY_IMAGE}:{DEV_ENV}"
    )


def test_config_env_registry_without_top_level(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f"""
[env.dev.registry]
host = "{ENV_REGISTRY_HOST}"
namespace = "{ENV_REGISTRY_NAMESPACE}"
image = "{ENV_REGISTRY_IMAGE}"
""",
    )
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    assert (
        project.registry.host,
        project.registry.namespace,
        project.registry.image,
    ) == (ENV_REGISTRY_HOST, ENV_REGISTRY_NAMESPACE, ENV_REGISTRY_IMAGE)


def test_config_env_base_registry_merges_with_env_override(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f"""
[container.registry]
host = "{REGISTRY_HOST}"
namespace = "{REGISTRY_NAMESPACE}"
image = "{IMAGE_NAME}"

[env.base.registry]
namespace = "{BASE_REGISTRY_NAMESPACE}"
image = "{IMAGE_NAME}"

[env.dev.registry]
host = "{ENV_REGISTRY_HOST}"
""",
    )
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    registry = project.registry
    assert (registry.host, registry.namespace, registry.image) == (
        ENV_REGISTRY_HOST,
        BASE_REGISTRY_NAMESPACE,
        IMAGE_NAME,
    )


def test_config_env_registry_required_and_typed(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f"""
[env.dev.registry]
host = "{ENV_REGISTRY_HOST}"
""",
    )
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    with pytest.raises(ConfigError, match=r"env\.dev\.registry\.namespace"):
        _ = project.registry

    invalid = _write_config(
        tmp_path,
        """
[env.dev.registry]
host = 123
""",
    )
    with pytest.raises(ConfigError, match=r"env\.dev\.registry\.host"):
        DeployConfig.from_toml(invalid, env=DEV_ENV)


def test_config_base_merge_and_env_override(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f"""
name = "{IMAGE_NAME}"

[container]
roles = ["web"]

[env.base.ssh]
host = "{SSH_HOST}"
user = "{SSH_USER}"

[env.base.containers.web]
command = ["base"]

[env.dev.ssh]
port = 2222

[env.dev.containers.web]
command = ["dev"]
""",
    )
    env = DeployConfig.from_toml(path, env=DEV_ENV).env
    assert env.ssh.host == SSH_HOST
    assert env.ssh.port == 2222
    assert env.ssh.user == SSH_USER
    assert env.containers[CONTAINER_KEY].command == ("dev",)
    target = env.to_ssh_target()
    assert target is not None
    assert (target.host, target.port, target.user) == (SSH_HOST, 2222, SSH_USER)


def test_config_ssh_use_sudo_defaults_and_base_merge(tmp_path: Path) -> None:
    assert EnvSshConfigAbc().use_sudo is False
    path = _write_config(
        tmp_path,
        f"""
[env.base.ssh]
host = "{SSH_HOST}"
user = "{SSH_USER}"
use_sudo = true

[env.dev.ssh]
port = 2222
""",
    )
    env = DeployConfig.from_toml(path, env=DEV_ENV).env
    assert env.ssh.use_sudo is True
    assert env.ssh.host == SSH_HOST
    assert env.ssh.port == 2222


def test_config_ssh_use_sudo_rejects_non_boolean(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f'[env.{DEV_ENV}.ssh]\nuse_sudo = "true"\n',
    )
    with pytest.raises(ConfigError, match=r"env\.dev\.ssh\.use_sudo"):
        DeployConfig.from_toml(path, env=DEV_ENV)


def test_config_empty_client_keys_uses_default_ssh_config(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f'[env.dev.ssh]\nhost = "{SSH_HOST}"\nuser = "{SSH_USER}"\nclient_keys = []\n',
    )
    env = DeployConfig.from_toml(path, env=DEV_ENV).env
    assert env.ssh.client_keys == ()
    target = env.to_ssh_target()
    assert target is not None and target.client_keys is None


def test_config_template_rendering_and_unknown_placeholder(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f'name = "{IMAGE_NAME}"\n[container]\nroles = ["web"]\n'
        '[env.dev.containers.web]\ncommand = ["web"]\n',
    )
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    env = project.env
    rendered = render_command_template(
        "cd {workpath} && ./run {image} {container:web} ${HOME}",
        project="demo",
        env=DEV_ENV,
        workpath=env.workpath,
        image="r/ns/img:dev",
        containers=env.containers,
    )
    assert rendered == "cd '' && ./run r/ns/img:dev demo-dev-web ${HOME}"
    with pytest.raises(ConfigError, match="unknown placeholder"):
        render_command_template(
            "{typo}",
            project="p",
            env=DEV_ENV,
            workpath="",
            image="i",
            containers={},
        )


def test_config_rejects_container_name_field(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        '[env.dev.containers.web]\nname = "custom"\ncommand = ["web"]\n',
    )
    with pytest.raises(ConfigError, match=r"env\.dev\.containers\.web\.name"):
        DeployConfig.from_toml(path, env=DEV_ENV)


def test_resolve_container_spec_inherits_env_defaults_and_merges_labels() -> None:
    env = EnvConfig(
        name=DEV_ENV,
        workpath=WORKPATH,
        container_env_file="custom.env",
        container_network=NETWORK,
        container_platform="linux/arm64",
        container_restart_policy="always",
        containers={
            "web": EnvContainerConfig(
                command=("web",),
                labels=("a=1", WATCHTOWER_DISABLE_LABEL, "a=1", "b=2"),
                mounts=(ContainerMount(MOUNT_SOURCE, MOUNT_TARGET, True),),
            )
        },
    )
    project = DeployConfig(
        name=IMAGE_NAME,
        container=ContainerConfig(
            registry=RegistryConfig(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME),
            build=BuildConfig(base_image=BASE_IMAGE),
            delivery=ContainerDeliveryConfig(),
        ),
        env=env,
    )
    spec = resolve_container_spec(project, "web")
    assert spec.image == project.image_full_name
    assert spec.name == project.container_names("web")[0]
    assert spec.env_file == "custom.env"
    assert spec.network == NETWORK
    assert spec.platform == "linux/arm64"
    assert spec.restart_policy == "always"
    assert spec.labels == (WATCHTOWER_DISABLE_LABEL, "a=1", "b=2")
    assert spec.mounts == (ContainerMount(MOUNT_SOURCE, MOUNT_TARGET, True),)


def test_resolve_container_spec_preserves_explicit_empty_fields() -> None:
    env = EnvConfig(
        name=DEV_ENV,
        container_env_file="custom.env",
        container_network=NETWORK,
        container_platform="linux/arm64",
        container_restart_policy="always",
        containers={
            "web": EnvContainerConfig(
                command=("web",),
                env_file="",
                network="",
                platform="",
                restart_policy="",
            )
        },
    )
    project = DeployConfig(
        name=IMAGE_NAME,
        container=ContainerConfig(
            registry=RegistryConfig(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME)
        ),
        env=env,
    )
    spec = resolve_container_spec(project, "web", image="custom/image:tag")
    assert spec.image == "custom/image:tag"
    assert spec.env_file == ""
    assert spec.network == ""
    assert spec.platform == ""
    assert spec.restart_policy == ""


def test_resolve_container_spec_rejects_missing_inputs() -> None:
    env = EnvConfig(
        name=DEV_ENV,
        containers={"web": EnvContainerConfig(command=("web",))},
    )
    project = DeployConfig(
        name=IMAGE_NAME,
        container=ContainerConfig(
            registry=RegistryConfig(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME)
        ),
        env=env,
    )
    with pytest.raises(ConfigError, match=r"env\.dev\.containers\.missing: required"):
        resolve_container_spec(project, "missing")
    unnamed = DeployConfig(container=project.container, env=env)
    with pytest.raises(ConfigError, match=r"^name: required$"):
        resolve_container_spec(unnamed, "web")
    unnamed_env = DeployConfig(
        name=IMAGE_NAME,
        container=project.container,
        env=EnvConfig(name="", containers=env.containers),
    )
    with pytest.raises(ConfigError, match=r"^env\.name: required$"):
        resolve_container_spec(unnamed_env, "web")


def test_deployment_context_backup_host_path() -> None:
    assert (
        DeploymentContext(
            app_name=IMAGE_NAME, env_name=DEV_ENV, workpath="/srv/app"
        ).backup_host_path
        == "/srv/app/backups"
    )
    assert (
        DeploymentContext(
            app_name=IMAGE_NAME,
            env_name=DEV_ENV,
            workpath="~/apps/app/",
            backups_path="snapshots/pg",
        ).backup_host_path
        == "~/apps/app/snapshots/pg"
    )
    assert (
        DeploymentContext(
            app_name=IMAGE_NAME,
            env_name=DEV_ENV,
            workpath="/srv/app",
            backups_path="/backup/dir",
        ).backup_host_path
        == "/backup/dir"
    )
    assert (
        DeploymentContext(
            app_name=IMAGE_NAME,
            env_name=DEV_ENV,
            workpath="/srv/app",
            backups_path="~/backup",
        ).backup_host_path
        == "~/backup"
    )
    assert (
        DeploymentContext(
            app_name=IMAGE_NAME,
            env_name=DEV_ENV,
            workpath="",
            backups_dir_name="",
        ).backup_host_path
        == "/backups"
    )


def test_config_loads_replica_and_default_deploy_fields(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f"""
name = "{IMAGE_NAME}"

[container]
roles = ["web", "ws"]

[env.dev.containers.web]
command = ["web"]
replicas = 2
deploy_by_default = false
name_template = "{{project}}-x-{{instance}}"

[env.dev.containers.ws]
command = ["ws", "{{role}}_{{instance}}"]
publish = "0.0.0.0:{{host_port}}:8080"
publish_port_base = 8100
""",
    )
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    web = project.env.containers["web"]
    assert web.replicas == 2
    assert web.deploy_by_default is False
    assert web.name_template == "{project}-x-{instance}"
    assert web.publish_port_base is None
    ws = project.env.containers["ws"]
    assert ws.replicas == 1
    assert ws.deploy_by_default is True
    assert ws.publish_port_base == 8100


def test_config_rejects_invalid_replica_fields(tmp_path: Path) -> None:
    cases = (
        ("replicas = 0", r"env\.dev\.containers\.web\.replicas"),
        (
            'deploy_by_default = "no"',
            r"env\.dev\.containers\.web\.deploy_by_default",
        ),
        (
            "publish_port_base = 70000",
            r"env\.dev\.containers\.web\.publish_port_base",
        ),
    )
    for extra, pattern in cases:
        path = _write_config(
            tmp_path,
            f'[env.dev.containers.web]\ncommand = ["web"]\n{extra}\n',
        )
        with pytest.raises(ConfigError, match=pattern):
            DeployConfig.from_toml(path, env=DEV_ENV)


def _role_project(
    containers: dict[str, EnvContainerConfig],
    *,
    roles: tuple[str, ...] = CONFIGURED_ROLES,
) -> DeployConfig:
    return DeployConfig(
        name=IMAGE_NAME,
        container=ContainerConfig(
            registry=RegistryConfig(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME),
            build=BuildConfig(base_image=BASE_IMAGE),
            delivery=ContainerDeliveryConfig(),
            roles=roles,
        ),
        env=EnvConfig(name=DEV_ENV, containers=containers),
    )


def test_default_and_explicit_deploy_roles_helpers() -> None:
    containers = {
        ROLE_WEB: EnvContainerConfig(command=("web",)),
        ROLE_TASKS: EnvContainerConfig(command=("tasks",), deploy_by_default=False),
        "extra": EnvContainerConfig(command=("extra",)),
    }
    project = _role_project(
        containers,
        roles=(ROLE_TASKS, ROLE_WEB, "missing"),
    )
    assert default_deploy_roles(project) == (ROLE_WEB,)
    assert select_deploy_roles(project, (ROLE_TASKS, ROLE_WEB)) == (
        ROLE_TASKS,
        ROLE_WEB,
    )
    with pytest.raises(ConfigError, match=r"container\.roles: unknown role: extra"):
        select_deploy_roles(project, ("extra",))
    with pytest.raises(ConfigError, match=r"env\.dev\.containers\.missing: required"):
        select_deploy_roles(project, ("missing",))
    with pytest.raises(ConfigError, match=r"container\.roles: duplicate role: web"):
        select_deploy_roles(project, (ROLE_WEB, ROLE_WEB))
    fallback = _role_project(containers, roles=())
    assert default_deploy_roles(fallback) == (ROLE_WEB, "extra")
    with pytest.raises(ConfigError, match=r"container\.roles: duplicate role: extra"):
        select_deploy_roles(fallback, ("extra", "extra"))


def test_validate_container_roles_checks_consistency() -> None:
    valid = _role_project(
        {
            ROLE_WEB: EnvContainerConfig(command=("web",)),
            ROLE_TASKS: EnvContainerConfig(command=("tasks",), deploy_by_default=False),
        },
        roles=(ROLE_WEB, ROLE_TASKS),
    )
    validate_container_roles(valid)
    with pytest.raises(ConfigError, match=r"^container\.roles: required$"):
        validate_container_roles(
            _role_project({ROLE_WEB: EnvContainerConfig(command=("web",))}, roles=())
        )
    with pytest.raises(ConfigError, match=r"container\.roles: duplicate role: web"):
        validate_container_roles(
            _role_project(valid.env.containers, roles=(ROLE_WEB, ROLE_WEB))
        )
    with pytest.raises(ConfigError, match=r"env\.dev\.containers\.extra: unknown role"):
        validate_container_roles(
            _role_project(
                {
                    ROLE_WEB: EnvContainerConfig(command=("web",)),
                    "extra": EnvContainerConfig(command=("extra",)),
                },
                roles=(ROLE_WEB,),
            )
        )
    with pytest.raises(
        ConfigError, match=r"env\.dev\.containers\.web\.command: required"
    ):
        validate_container_roles(
            _role_project({ROLE_WEB: EnvContainerConfig()}, roles=(ROLE_WEB,))
        )
    with pytest.raises(ConfigError, match=r"env\.dev\.containers: no deployable roles"):
        validate_container_roles(
            _role_project(
                {
                    ROLE_WEB: EnvContainerConfig(
                        command=("web",), deploy_by_default=False
                    )
                },
                roles=(ROLE_WEB,),
            )
        )


def test_resolve_container_specs_expands_replicas_and_templates() -> None:
    env = EnvConfig(
        name=DEV_ENV,
        container_env_file="custom.env",
        container_network=NETWORK,
        container_platform="linux/arm64",
        container_restart_policy="always",
        containers={
            "worker": EnvContainerConfig(
                command=("worker", "{role}_{instance}", "{project}", "{env}"),
                publish="0.0.0.0:{host_port}:8080",
                publish_port_base=8111,
                replicas=2,
                labels=("a=1", WATCHTOWER_DISABLE_LABEL, "a=1"),
            )
        },
    )
    project = DeployConfig(
        name=IMAGE_NAME,
        container=ContainerConfig(
            registry=RegistryConfig(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME),
            build=BuildConfig(base_image=BASE_IMAGE),
            delivery=ContainerDeliveryConfig(),
            roles=("worker",),
        ),
        env=env,
    )
    specs = resolve_container_specs(project, "worker")
    assert len(specs) == 2
    first, second = specs
    names = project.container_names("worker")
    assert names == (
        f"{IMAGE_NAME}-{DEV_ENV}-worker-1",
        f"{IMAGE_NAME}-{DEV_ENV}-worker-2",
    )
    assert first.name == names[0]
    assert second.name == names[1]
    assert first.command == ("worker", "worker_1", IMAGE_NAME, DEV_ENV)
    assert second.command == ("worker", "worker_2", IMAGE_NAME, DEV_ENV)
    assert first.publish == "0.0.0.0:8111:8080"
    assert second.publish == "0.0.0.0:8112:8080"
    assert first.env_file == "custom.env"
    assert first.network == NETWORK
    assert first.platform == "linux/arm64"
    assert first.restart_policy == "always"
    assert first.labels == (WATCHTOWER_DISABLE_LABEL, "a=1")
    with pytest.raises(ConfigError, match="multiple replicas"):
        resolve_container_spec(project, "worker")


def test_resolve_container_specs_single_replica_compatibility() -> None:
    project = _role_project(
        {
            ROLE_WEB: EnvContainerConfig(
                command=("web", "{role}_{instance}"),
                publish="0.0.0.0:{host_port}:8080",
                publish_port_base=8100,
                labels=("b=2",),
            )
        },
        roles=(ROLE_WEB,),
    )
    spec = resolve_container_spec(project, ROLE_WEB)
    assert project.container_names(ROLE_WEB) == (spec.name,)
    assert spec.name == f"{IMAGE_NAME}-{DEV_ENV}-{ROLE_WEB}"
    assert spec.command == ("web", "web_1")
    assert spec.publish == "0.0.0.0:8100:8080"
    assert spec.labels == (WATCHTOWER_DISABLE_LABEL, "b=2")


def test_resolve_container_specs_single_replica_instance_template() -> None:
    project = _role_project(
        {
            "worker": EnvContainerConfig(
                command=("worker", "worker_{instance}"),
                replicas=1,
                name_template="{project}-{env}-{role}-{instance}",
            )
        },
        roles=("worker",),
    )
    spec = resolve_container_spec(project, "worker")
    assert project.container_names("worker") == (f"{IMAGE_NAME}-{DEV_ENV}-worker-1",)
    assert spec.name == f"{IMAGE_NAME}-{DEV_ENV}-worker-1"
    assert spec.command == ("worker", "worker_1")


def test_resolve_container_specs_rejects_invalid_replica_settings() -> None:
    with pytest.raises(ConfigError, match=r"containers\.web\.command: required"):
        resolve_container_specs(
            _role_project({ROLE_WEB: EnvContainerConfig()}, roles=(ROLE_WEB,)),
            ROLE_WEB,
        )
    with pytest.raises(ConfigError, match=r"containers\.worker\.replicas"):
        resolve_container_specs(
            _role_project(
                {"worker": EnvContainerConfig(command=("worker",), replicas=0)},
                roles=("worker",),
            ),
            "worker",
        )
    with pytest.raises(
        ConfigError, match=r"containers\.worker\.publish_port_base: required"
    ):
        resolve_container_specs(
            _role_project(
                {
                    "worker": EnvContainerConfig(
                        command=("worker",),
                        publish="0.0.0.0:{host_port}:8080",
                    )
                },
                roles=("worker",),
            ),
            "worker",
        )
    with pytest.raises(ConfigError, match=r"containers\.worker\.publish: replicas"):
        resolve_container_specs(
            _role_project(
                {
                    "worker": EnvContainerConfig(
                        command=("worker",),
                        publish="0.0.0.0:8080:8080",
                        replicas=2,
                    )
                },
                roles=("worker",),
            ),
            "worker",
        )
    with pytest.raises(ConfigError, match=r"publish_port_base: replica host port"):
        resolve_container_specs(
            _role_project(
                {
                    "worker": EnvContainerConfig(
                        command=("worker",),
                        publish="0.0.0.0:{host_port}:8080",
                        publish_port_base=65535,
                        replicas=2,
                    )
                },
                roles=("worker",),
            ),
            "worker",
        )
    with pytest.raises(ConfigError, match=r"container\.roles: unknown role: worker"):
        resolve_container_specs(
            _role_project(
                {"worker": EnvContainerConfig(command=("worker",))},
                roles=(ROLE_WEB,),
            ),
            "worker",
        )


def test_config_display_rendering_and_unknown_env(tmp_path: Path) -> None:
    path = _write_config(tmp_path, "[env.base]\n[env.dev]\n")
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    assert project.env.name == DEV_ENV
    assert DeployConfig.from_toml(path).env.name == DEV_ENV
    with pytest.raises(ConfigError, match="env.missing: invalid env"):
        DeployConfig.from_toml(path, env="missing")
    with pytest.raises(
        ConfigError,
        match=f"env.{PRD_ENV}: unknown env; available: {DEV_ENV}",
    ):
        DeployConfig.from_toml(path, env=PRD_ENV)


def test_config_rejects_non_enum_environment_name(tmp_path: Path) -> None:
    path = _write_config(tmp_path, "[env.dev]\n[env.staging]\n")
    with pytest.raises(ConfigError, match="env.staging: invalid env"):
        DeployConfig.from_toml(path, env=DEV_ENV)


def test_config_accepts_deploy_env_enum_argument(tmp_path: Path) -> None:
    path = _write_config(tmp_path, "[env.dev]\n")
    project = DeployConfig.from_toml(path, env=DeployEnv.DEV)
    assert project.env.name == DEV_ENV


def test_config_registry_and_image_ref(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f"""
[container.registry]
host = "{REGISTRY_HOST}"
namespace = "{REGISTRY_NAMESPACE}"
image = "{IMAGE_NAME}"

[env.dev]
[env.prd]
""",
    )
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    assert project.env.name == DEV_ENV
    assert project.registry == project.container.registry
    with pytest.raises(ConfigError, match="expected a single environment"):
        DeployConfig.from_toml(path)
    assert project.image_ref == ImageRef(
        REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, DEV_ENV
    )
    assert project.image_full_name == (
        f"{REGISTRY_HOST}/{REGISTRY_NAMESPACE}/{IMAGE_NAME}:{DEV_ENV}"
    )

    prd = DeployConfig.from_toml(path, env=PRD_ENV)
    assert prd.image_ref == ImageRef(
        REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, None
    )
    assert prd.image_full_name == f"{REGISTRY_HOST}/{REGISTRY_NAMESPACE}/{IMAGE_NAME}"
    from deploy_kit.config import ImageRef as ConfigImageRef
    from deploy_kit.registry import ImageRef as RegistryImageRef

    assert ImageRef is ConfigImageRef is RegistryImageRef


class FakeSsh(RecordingSession):
    pass


def test_deployment_context_container_name() -> None:
    context = DeploymentContext(
        app_name=IMAGE_NAME, env_name=DEV_ENV, workpath=WORKPATH
    )
    assert context.container_name(CONTAINER_KEY) == (
        f"{IMAGE_NAME}-{DEV_ENV}-{CONTAINER_KEY}"
    )


def test_config_from_toml_rejects_removed_name_override(tmp_path: Path) -> None:
    path = _write_config(tmp_path, f"[env.{DEV_ENV}]\n")
    with pytest.raises(TypeError):
        DeployConfig.from_toml(path, env=DEV_ENV, name=REMOVED_NAME_OVERRIDE)  # type: ignore[call-arg]


def test_config_invalid_ssh_jump_wraps_config_error(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f"""
[env.{DEV_ENV}.ssh]
host = "{SSH_HOST}"
user = "{SSH_USER}"
jump = "{INVALID_SSH_JUMP}"
""",
    )
    with pytest.raises(ConfigError, match=r"env\.dev\.ssh\.jump"):
        _ = DeployConfig.from_toml(path, env=DEV_ENV).ssh_target


def test_config_derived_context_and_ssh_target(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f"""
name = "{IMAGE_NAME}"

[env.dev]
workpath = "{WORKPATH}"

[env.dev.ssh]
host = "{SSH_HOST}"
user = "{SSH_USER}"
""",
    )
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    assert project.ssh_target == project.env.to_ssh_target()
    context = project.deployment_context_for((CONTAINER_NAME,))
    assert context.app_name == IMAGE_NAME
    assert context.env_name == DEV_ENV
    assert context.workpath == WORKPATH
    assert context.application_containers == (CONTAINER_NAME,)
    assert context.container_name(CONTAINER_KEY) == CONTAINER_NAME

    missing_ssh = _write_config(tmp_path, "[env.dev]\n")
    with pytest.raises(ConfigError, match=r"env\.dev\.ssh\.host: required"):
        _ = DeployConfig.from_toml(missing_ssh, env=DEV_ENV).ssh_target


def test_config_exports_shared_image_defaults() -> None:
    assert DEFAULT_BASE_IMAGE == BASE_IMAGE
    assert DEFAULT_PG_IMAGE == PG_IMAGE


class RecordingExecutor:
    def __init__(self) -> None:
        self.cwd = Path(".")
        self.calls: list[tuple[object, ...]] = []

    def local(
        self,
        command: str | Sequence[str],
        *,
        check: bool = True,
        quiet: bool = False,
        cwd: Path | None = None,
    ) -> RunResult:
        self.calls.append(("local", command, check, quiet, cwd))
        return RunResult(0, "", "")

    def local_warn(
        self,
        command: str | Sequence[str],
        *,
        quiet: bool = False,
        cwd: Path | None = None,
    ) -> RunResult:
        self.calls.append(("local_warn", command, quiet, cwd))
        return RunResult(0, "", "")

    def remote(
        self,
        conn: object,
        command: str,
        *,
        timeout: float | None = 30.0,
        check: bool = True,
        quiet: bool = False,
        sudo: bool = False,
    ) -> RunResult:
        self.calls.append(("remote", conn, command, timeout, check, quiet, sudo))
        return RunResult(0, "", "")

    def remote_output(
        self,
        conn: object,
        command: str,
        *,
        timeout: float | None = 60.0,
        sudo: bool = False,
    ) -> str:
        self.calls.append(("remote_output", conn, command, timeout, sudo))
        return ""


def test_execution_keeps_raw_result_but_redacts_logs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    ssh = FakeSsh()
    raw = f"uri={URI}\n"
    ssh.responses = [RunResult(0, raw, ""), RunResult(1, raw, SECRET)]
    executor = CommandExecutor(Path("."), secrets=(SECRET,))
    result = executor.remote(ssh, f"echo {URI} {SECRET}", quiet=True)
    assert result.stdout == raw
    assert capsys.readouterr().out == ""
    with pytest.raises(CommandError) as caught:
        executor.remote(ssh, f"echo {SECRET}")
    output = capsys.readouterr().out
    assert SECRET not in output and SECRET not in str(caught.value)
    assert redact_secrets(URI) == "postgresql://user:***@db.example/app"


def test_execution_remote_output_failure_has_no_raw_output() -> None:
    ssh = FakeSsh()
    ssh.responses = [RunResult(2, SECRET, SECRET)]
    executor = CommandExecutor(Path("."))
    with pytest.raises(CommandError) as caught:
        executor.remote_output(ssh, f"cat {URI}")
    assert SECRET not in str(caught.value)
    assert caught.value.command == "[redacted command]"


def test_project_runner_helpers_delegate_to_executor() -> None:
    executor = RecordingExecutor()
    ssh = FakeSsh()
    workdir = Path(REMOTE_DIR)

    assert run_local(
        "echo local",
        executor=executor,
        check=False,
        quiet=True,
        cwd=workdir,
    ) == RunResult(0, "", "")
    assert executor.calls[-1] == ("local", "echo local", False, True, workdir)

    assert run_local_warn(
        ["echo", "warn"],
        executor=executor,
        quiet=True,
        cwd=workdir,
    ) == RunResult(0, "", "")
    assert executor.calls[-1] == (
        "local_warn",
        ["echo", "warn"],
        True,
        workdir,
    )

    assert run_checked(ssh, "echo checked", executor=executor) == RunResult(0, "", "")
    assert executor.calls[-1] == (
        "remote",
        ssh,
        "echo checked",
        DEFAULT_REMOTE_TIMEOUT,
        True,
        False,
        False,
    )

    run_warn(
        ssh,
        "echo warn",
        executor=executor,
        timeout=COMMAND_TIMEOUT,
        quiet=True,
        sudo=True,
    )
    assert executor.calls[-1] == (
        "remote",
        ssh,
        "echo warn",
        COMMAND_TIMEOUT,
        False,
        True,
        True,
    )

    assert remote_output(ssh, "echo output", executor=executor) == ""
    assert executor.calls[-1] == (
        "remote_output",
        ssh,
        "echo output",
        DEFAULT_OUTPUT_TIMEOUT,
        False,
    )

    remote_output(ssh, "echo custom", executor=executor, timeout=PIP_TIMEOUT, sudo=True)
    assert executor.calls[-1] == (
        "remote_output",
        ssh,
        "echo custom",
        PIP_TIMEOUT,
        True,
    )


def test_say_it_redacts_and_skips_voice_under_pytest(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import deploy_kit.execution as execution

    calls: list[object] = []
    monkeypatch.setattr(
        execution.subprocess,
        "run",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )
    execution.say_it(f"uri={URI}")
    assert capsys.readouterr().out == f"uri={redact_secrets(URI)}\n"
    assert calls == []


def test_say_it_speaks_outside_pytest(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import deploy_kit.execution as execution

    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    class FakeSys:
        modules: dict[str, object] = {}

    monkeypatch.setattr(execution, "sys", FakeSys())
    monkeypatch.setattr(
        execution.subprocess,
        "run",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )
    execution.say_it(f"uri={URI}")
    message = redact_secrets(URI)
    assert capsys.readouterr().out == f"uri={message}\n"
    assert calls == [((["say", f"uri={message}"],), {"check": False})]


class FakeRegistry:
    def __init__(self, tags: dict[str, str]) -> None:
        self.tags = tags
        self.deleted: list[str] = []

    def list_tags(self) -> list[str]:
        return list(self.tags)

    def get_digest(self, tag: str) -> str:
        return self.tags[tag]

    def delete_manifest(self, digest: str) -> None:
        self.deleted.append(digest)


def test_prune_tags_protects_shared_digests_and_aborts_before_delete() -> None:
    registry = FakeRegistry(
        {
            "rolling": "sha256:a",
            "old1": "sha256:a",
            "old2": "sha256:b",
            "keep": "sha256:c",
        }
    )
    deleted = prune_tags(
        registry,
        delete=("old1", "old2"),
        protect=("rolling", "keep"),
    )
    assert deleted == ("old2",)
    assert registry.deleted == ["sha256:b"]
    registry = FakeRegistry({"old": "sha256:a"})
    with pytest.raises(RegistryError, match="does not exist"):
        prune_tags(registry, delete=("old",), protect=("missing",))
    assert registry.deleted == []


def _version_policy(retain_count: int = 2) -> VersionTagPolicy:
    return VersionTagPolicy(env=VERSION_ENV, retain_count=retain_count)


def test_version_tag_policy_formats_and_selects_newest_first() -> None:
    policy = _version_policy()
    newest = policy.format(VERSION_COMMIT, VERSION_NEWEST)
    middle = policy.format(VERSION_COMMIT, VERSION_MIDDLE)
    oldest = policy.format(VERSION_COMMIT, VERSION_OLDEST)
    assert newest == VERSION_NEWEST_TEXT
    assert middle == VERSION_MIDDLE_TEXT
    assert oldest == VERSION_OLDEST_TEXT
    assert (
        policy.format(
            VERSION_COMMIT, datetime(2026, 12, 27, 4, 30, tzinfo=timezone.utc)
        )
        == VERSION_UTC_TEXT
    )
    assert (
        policy.format(
            VERSION_COMMIT, datetime(2026, 12, 26, 23, 30, tzinfo=VERSION_NEGATIVE_TZ)
        )
        == VERSION_NEGATIVE_TEXT
    )
    assert policy.select(
        [
            "other-abc1234-20261227-1300p0800",
            oldest,
            "dev-broken",
            middle,
            newest,
            "dev-abc1234-20261227-1230",
        ]
    ) == (newest, middle, oldest)
    assert policy.latest([oldest, newest]) == newest
    assert policy.latest(["dev-broken"]) is None
    assert policy.expired([oldest, newest, middle]) == (oldest,)
    assert _version_policy(0).expired([newest, oldest]) == (newest, oldest)


def test_version_tag_parse_round_trips_offset_and_ignores_old_format() -> None:
    policy = _version_policy()
    parsed = policy.parse(VERSION_NEWEST_TEXT)
    assert parsed == VersionTag(
        env=VERSION_ENV,
        commit=VERSION_COMMIT,
        built_at=datetime(2026, 12, 27, 12, 30, tzinfo=VERSION_POSITIVE_TZ),
    )
    assert parsed is not None
    assert parsed.built_at.utcoffset() == timedelta(hours=8)
    utc = policy.parse(VERSION_UTC_TEXT)
    assert utc is not None and utc.built_at.utcoffset() == timedelta(0)
    negative = policy.parse(VERSION_NEGATIVE_TEXT)
    assert negative is not None
    assert negative.built_at.utcoffset() == timedelta(hours=-5)
    for bad in INVALID_VERSION_TAGS:
        assert policy.parse(bad) is None
    across_offsets = policy.select(
        ["dev-abc1234-20261227-1100Z", "dev-abc1234-20261227-1400p0800"]
    )
    assert across_offsets == (
        "dev-abc1234-20261227-1100Z",
        "dev-abc1234-20261227-1400p0800",
    )


def test_version_tag_policy_validates_inputs() -> None:
    with pytest.raises(ValidationError, match="env"):
        VersionTagPolicy(env="")
    with pytest.raises(ValidationError, match="commit"):
        _version_policy().format("not-a-commit", VERSION_NEWEST)
    with pytest.raises(ValidationError, match="timezone-aware"):
        _version_policy().format(VERSION_COMMIT, datetime(2026, 12, 27, 12, 30))
    with pytest.raises(ValidationError, match="offset"):
        _version_policy().format(
            VERSION_COMMIT,
            datetime(2026, 12, 27, 12, 30, tzinfo=timezone(timedelta(seconds=30))),
        )
    with pytest.raises(ValidationError, match="retain_count"):
        VersionTagPolicy(env=VERSION_ENV, retain_count=-1)
    with pytest.raises(ValidationError, match="retain_count"):
        VersionTagPolicy(env=VERSION_ENV, retain_count=True)


def test_prune_version_tags_deletes_expired_and_protects_shared_digest() -> None:
    policy = _version_policy(retain_count=2)
    newest = policy.format(VERSION_COMMIT, VERSION_NEWEST)
    middle = policy.format(VERSION_COMMIT, VERSION_MIDDLE)
    oldest = policy.format(VERSION_COMMIT, VERSION_OLDEST)
    registry = FakeRegistry(
        {
            newest: "sha256:new",
            middle: "sha256:shared",
            oldest: "sha256:old",
            VERSION_ENV: "sha256:rolling",
        }
    )
    deleted = prune_version_tags(registry, policy, protect=(VERSION_ENV,))
    assert deleted == (oldest,)
    assert registry.deleted == ["sha256:old"]
    shared = FakeRegistry(
        {
            newest: "sha256:new",
            middle: "sha256:rolling",
            VERSION_ENV: "sha256:rolling",
        }
    )
    assert (
        prune_version_tags(
            shared,
            _version_policy(retain_count=1),
            protect=(VERSION_ENV,),
        )
        == ()
    )
    assert shared.deleted == []


def _wheel_config(
    *,
    reinstall: str = "same_version",
    uninstall_failure: str = "abort",
) -> WheelConfigAbc:
    return WheelConfigAbc(
        build=WheelBuildConfigAbc(dist_name=IMAGE_NAME),
        delivery=WheelDeliveryConfigAbc(
            remote_dir=REMOTE_DIR,
            reinstall=reinstall,
            uninstall_failure=uninstall_failure,
            pip_command=("python3", "-m", "pip"),
            pip_timeout=PIP_TIMEOUT,
        ),
    )


def _installed_show(version: str) -> RunResult:
    return RunResult(0, f"Name: {IMAGE_NAME}\nVersion: {version}\n", "")


def _missing_show() -> RunResult:
    return RunResult(1, "", f"WARNING: Package(s) not found: {IMAGE_NAME}\n")


def _uploaded() -> UploadedWheel:
    return UploadedWheel(f"{REMOTE_DIR}/{WHEEL_NAME}", IMAGE_NAME, WHEEL_VERSION)


def test_wheel_upload_uses_independent_staging_and_pip_policy(
    tmp_path: Path,
) -> None:
    wheel = tmp_path / WHEEL_NAME
    wheel.write_bytes(b"wheel")
    config = WheelConfigAbc(
        build=WheelBuildConfigAbc(dist_name=IMAGE_NAME),
        delivery=WheelDeliveryConfigAbc(
            remote_dir=REMOTE_DIR,
            reinstall="always",
            uninstall_failure="warn",
            pip_command=("python3", "-m", "pip"),
            pip_timeout=PIP_TIMEOUT,
            command_timeout=COMMAND_TIMEOUT,
            upload_timeout=UPLOAD_TIMEOUT,
            pre_install_commands=("prepare-hook",),
            post_install_commands=("post-hook",),
            restart_services=(IMAGE_NAME,),
            verify_services=(IMAGE_NAME,),
        ),
    )
    ssh = FakeSsh()
    ssh.responses = [
        RunResult(0, "", ""),
        _missing_show(),
        RunResult(0, "", ""),
        RunResult(0, "", ""),
        RunResult(0, "", ""),
        RunResult(0, "active\n", ""),
        _installed_show(WHEEL_VERSION),
    ]
    executor = CommandExecutor(tmp_path)
    first = upload_wheel(ssh, wheel, config, executor=executor, staging_id=STAGING_ONE)
    second = upload_wheel(ssh, wheel, config, executor=executor, staging_id=STAGING_TWO)
    assert first.remote_path != second.remote_path
    assert ssh.puts[0][2] is True
    assert ssh.puts[0][3] == UPLOAD_TIMEOUT
    assert deploy_remote_wheel(ssh, first, config, executor=executor) == WHEEL_VERSION
    assert ssh.runs[0][0] == "prepare-hook"
    assert ssh.runs[1][0] == f"python3 -m pip show {IMAGE_NAME}"
    assert ssh.runs[1][1] == PIP_TIMEOUT
    assert "uninstall" not in ssh.runs[2][0]
    assert f"install -U {REMOTE_DIR}/{STAGING_ONE}/{WHEEL_NAME}" in ssh.runs[2][0]
    assert ssh.runs[3][0] == "post-hook"
    assert ssh.runs[4][0] == f"systemctl restart {IMAGE_NAME}"
    assert ssh.runs[5][0] == f"systemctl is-active {IMAGE_NAME}"
    assert ssh.runs[5][1] == COMMAND_TIMEOUT
    assert ssh.runs[6][0] == f"python3 -m pip show {IMAGE_NAME}"


def test_remote_version_passes_sudo_to_executor(tmp_path: Path) -> None:
    config = _wheel_config()
    executor = CommandExecutor(tmp_path)
    for sudo, response, expected in (
        (True, _installed_show(WHEEL_VERSION), WHEEL_VERSION),
        (False, _installed_show(WHEEL_VERSION), WHEEL_VERSION),
        (True, _missing_show(), ""),
    ):
        ssh = FakeSsh()
        ssh.responses = [response]
        assert remote_version(ssh, config, executor=executor, sudo=sudo) == expected
        assert ssh.runs == [(f"python3 -m pip show {IMAGE_NAME}", PIP_TIMEOUT, sudo)]


def test_deploy_remote_wheel_applies_sudo_to_all_remote_commands(
    tmp_path: Path,
) -> None:
    executor = CommandExecutor(tmp_path)
    config = WheelConfigAbc(
        build=WheelBuildConfigAbc(dist_name=IMAGE_NAME),
        delivery=WheelDeliveryConfigAbc(
            remote_dir=REMOTE_DIR,
            reinstall="same_version",
            pip_command=("python3", "-m", "pip"),
            pip_timeout=PIP_TIMEOUT,
            command_timeout=COMMAND_TIMEOUT,
            pre_install_commands=("prepare-hook",),
            post_install_commands=("post-hook",),
            restart_services=(IMAGE_NAME,),
            verify_services=(IMAGE_NAME,),
        ),
    )
    for sudo in (True, False):
        ssh = FakeSsh()
        ssh.responses = [
            RunResult(0, "", ""),
            _installed_show(WHEEL_VERSION),
            RunResult(0, "", ""),
            RunResult(0, "", ""),
            RunResult(0, "", ""),
            RunResult(0, "", ""),
            RunResult(0, "active\n", ""),
            _installed_show(WHEEL_VERSION),
        ]
        assert (
            deploy_remote_wheel(
                ssh,
                _uploaded(),
                config,
                executor=executor,
                sudo=sudo,
            )
            == WHEEL_VERSION
        )
        assert len(ssh.runs) == 8
        assert all(call_sudo is sudo for _, _, call_sudo in ssh.runs)
        commands = [command for command, _, _ in ssh.runs]
        assert commands[0] == "prepare-hook"
        assert "show" in commands[1]
        assert "uninstall" in commands[2]
        assert "install -U" in commands[3]
        assert commands[4] == "post-hook"
        assert commands[5] == f"systemctl restart {IMAGE_NAME}"
        assert commands[6] == f"systemctl is-active {IMAGE_NAME}"
        assert "show" in commands[7]


def test_wheel_uninstall_warn_fallback_uses_sudo(tmp_path: Path) -> None:
    ssh = FakeSsh()
    ssh.responses = [
        _installed_show(WHEEL_VERSION),
        RunResult(1, "", "uninstall failed"),
        _missing_show(),
        RunResult(0, "", ""),
        _installed_show(WHEEL_VERSION),
    ]
    config = _wheel_config(reinstall="same_version", uninstall_failure="warn")
    assert (
        deploy_remote_wheel(
            ssh,
            _uploaded(),
            config,
            executor=CommandExecutor(tmp_path),
            sudo=True,
        )
        == WHEEL_VERSION
    )
    assert len(ssh.runs) == 5
    assert all(call_sudo is True for _, _, call_sudo in ssh.runs)
    assert "show" in ssh.runs[2][0]


def test_deploy_wheel_forwards_sudo_and_uploads(tmp_path: Path) -> None:
    wheel = tmp_path / WHEEL_NAME
    wheel.write_bytes(b"wheel")
    config = _wheel_config()
    ssh = FakeSsh()
    ssh.responses = [
        _missing_show(),
        RunResult(0, "", ""),
        _installed_show(WHEEL_VERSION),
    ]
    assert (
        deploy_wheel(
            ssh,
            wheel,
            config,
            executor=CommandExecutor(tmp_path),
            sudo=True,
        )
        == WHEEL_VERSION
    )
    assert len(ssh.puts) == 1
    assert len(ssh.runs) == 3
    assert all(call_sudo is True for _, _, call_sudo in ssh.runs)


def test_wheel_reinstall_modes_control_uninstall(tmp_path: Path) -> None:
    executor = CommandExecutor(tmp_path)
    cases = (
        ("same_version", WHEEL_VERSION, True),
        ("same_version", OLD_WHEEL_VERSION, False),
        ("always", OLD_WHEEL_VERSION, True),
        ("always", "", False),
        ("never", WHEEL_VERSION, False),
    )
    for reinstall, installed, expects_uninstall in cases:
        ssh = FakeSsh()
        show = _missing_show() if not installed else _installed_show(installed)
        responses = [show]
        if expects_uninstall:
            responses.append(RunResult(0, "", ""))
        responses.extend([RunResult(0, "", ""), _installed_show(WHEEL_VERSION)])
        ssh.responses = list(responses)
        config = _wheel_config(reinstall=reinstall)
        assert (
            deploy_remote_wheel(ssh, _uploaded(), config, executor=executor)
            == WHEEL_VERSION
        )
        commands = [command for command, _, _ in ssh.runs]
        assert ("uninstall" in " ".join(commands)) is expects_uninstall
        assert any("install -U" in command for command in commands)


def test_wheel_uninstall_abort_failure_stops_before_install(tmp_path: Path) -> None:
    ssh = FakeSsh()
    ssh.responses = [
        _installed_show(WHEEL_VERSION),
        RunResult(1, "", "permission denied"),
    ]
    config = _wheel_config(reinstall="same_version", uninstall_failure="abort")
    with pytest.raises(CommandError, match="uninstall failed"):
        deploy_remote_wheel(
            ssh, _uploaded(), config, executor=CommandExecutor(tmp_path)
        )
    commands = [command for command, _, _ in ssh.runs]
    assert len(commands) == 2
    assert "uninstall" in commands[1]
    assert all("install -U" not in command for command in commands)


def test_wheel_uninstall_warn_requires_confirmed_removal(tmp_path: Path) -> None:
    executor = CommandExecutor(tmp_path)
    ssh = FakeSsh()
    ssh.responses = [
        _installed_show(WHEEL_VERSION),
        RunResult(1, "", "uninstall failed"),
        _missing_show(),
        RunResult(0, "", ""),
        _installed_show(WHEEL_VERSION),
    ]
    config = _wheel_config(reinstall="same_version", uninstall_failure="warn")
    assert (
        deploy_remote_wheel(ssh, _uploaded(), config, executor=executor)
        == WHEEL_VERSION
    )
    commands = [command for command, _, _ in ssh.runs]
    assert [command.split(" ")[3] for command in commands] == [
        "show",
        "uninstall",
        "show",
        "install",
        "show",
    ]
    ssh = FakeSsh()
    ssh.responses = [
        _installed_show(WHEEL_VERSION),
        RunResult(1, "", "uninstall failed"),
        _installed_show(WHEEL_VERSION),
    ]
    with pytest.raises(CommandError, match="still installed"):
        deploy_remote_wheel(ssh, _uploaded(), config, executor=executor)
    assert all("install -U" not in command for command, _, _ in ssh.runs)
    ssh = FakeSsh()
    ssh.responses = [
        _installed_show(WHEEL_VERSION),
        RunResult(1, "", "uninstall failed"),
        SshError("connection lost"),
    ]
    with pytest.raises(SshError, match="connection lost"):
        deploy_remote_wheel(ssh, _uploaded(), config, executor=executor)
    assert all("install -U" not in command for command, _, _ in ssh.runs)


def test_find_wheel_filters_and_selects_latest(tmp_path: Path) -> None:
    older = tmp_path / f"{IMAGE_NAME}-1.0.0-py3-none-any.whl"
    newer = tmp_path / WHEEL_NAME
    other = tmp_path / "other-1.0.0-py3-none-any.whl"
    for path, stamp in ((older, 1000), (newer, 2000), (other, 3000)):
        path.write_bytes(b"wheel")
        os.utime(path, (stamp, stamp))
    assert find_wheel(tmp_path, "*.whl") == other
    assert find_wheel(tmp_path, "*.whl", dist_name=IMAGE_NAME) == newer
    assert find_wheel(tmp_path, f"{IMAGE_NAME}-1.0.0-*.whl") == older
    with pytest.raises(ConfigError, match="no wheel matches"):
        find_wheel(tmp_path, "missing-*.whl")


def test_build_wheel_cleans_and_validates_artifact(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "build").mkdir(parents=True)
    (repo / "build" / "stale").write_text("stale", encoding="utf-8")
    (repo / "dist").mkdir()
    (repo / "dist" / "stale.whl").write_text("stale", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    script = (
        "from pathlib import Path\n"
        "assert not Path('build').exists()\n"
        "assert not Path('dist').exists()\n"
        "Path('dist').mkdir()\n"
        f"Path('dist/{WHEEL_NAME}').write_bytes(b'wheel')\n"
    )
    wheel = build_wheel(repo, IMAGE_NAME, command=[sys.executable, "-c", script])
    assert wheel == repo / "dist" / WHEEL_NAME
    mismatch = (
        "from pathlib import Path\n"
        "Path('dist').mkdir()\n"
        "Path('dist/other-1.2.0-py3-none-any.whl').write_bytes(b'x')\n"
    )
    with pytest.raises(ConfigError, match="distribution name"):
        build_wheel(repo, IMAGE_NAME, command=[sys.executable, "-c", mismatch])
    multiple = (
        "from pathlib import Path\n"
        "Path('dist').mkdir()\n"
        f"Path('dist/{WHEEL_NAME}').write_bytes(b'x')\n"
        "Path('dist/demo-1.3.0-py3-none-any.whl').write_bytes(b'x')\n"
    )
    with pytest.raises(ConfigError, match="exactly one wheel"):
        build_wheel(repo, IMAGE_NAME, command=[sys.executable, "-c", multiple])
    with pytest.raises(CommandError, match="build command failed"):
        build_wheel(
            repo,
            IMAGE_NAME,
            command=[sys.executable, "-c", "raise SystemExit(1)"],
        )
    with pytest.raises(ConfigError, match="pyproject.toml"):
        build_wheel(tmp_path / "missing", IMAGE_NAME)


def test_wheel_public_signatures_follow_shared_primitives() -> None:
    upload_signature = inspect.signature(upload_wheel)
    deploy_signature = inspect.signature(deploy_wheel)
    assert "executor" in upload_signature.parameters
    assert "upload_timeout" not in upload_signature.parameters
    assert "executor" in deploy_signature.parameters
    assert "upload_timeout" not in deploy_signature.parameters


def test_build_wheel_requires_dist_name_before_cleaning(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "build").mkdir(parents=True)
    (repo / "dist").mkdir()
    with pytest.raises(ConfigError, match=r"wheel\.build\.dist_name"):
        build_wheel(repo, "")
    assert (repo / "build").exists()
    assert (repo / "dist").exists()


def test_upload_wheel_validates_config_before_upload(tmp_path: Path) -> None:
    wheel = tmp_path / WHEEL_NAME
    wheel.write_bytes(b"wheel")
    executor = CommandExecutor(tmp_path)
    cases = (
        (
            WheelConfigAbc(
                build=WheelBuildConfigAbc(dist_name=""),
                delivery=WheelDeliveryConfigAbc(remote_dir=REMOTE_DIR),
            ),
            r"wheel\.build\.dist_name",
        ),
        (
            WheelConfigAbc(
                build=WheelBuildConfigAbc(dist_name=IMAGE_NAME),
                delivery=WheelDeliveryConfigAbc(remote_dir=""),
            ),
            r"wheel\.delivery\.remote_dir",
        ),
    )
    for config, pattern in cases:
        ssh = FakeSsh()
        with pytest.raises(ConfigError, match=pattern):
            upload_wheel(ssh, wheel, config, executor=executor)
        assert ssh.puts == []


def test_remote_version_validates_config_before_remote_commands(
    tmp_path: Path,
) -> None:
    executor = CommandExecutor(tmp_path)
    cases = (
        (
            WheelConfigAbc(
                build=WheelBuildConfigAbc(dist_name=""),
                delivery=WheelDeliveryConfigAbc(remote_dir=REMOTE_DIR),
            ),
            r"wheel\.build\.dist_name",
        ),
        (
            WheelConfigAbc(
                build=WheelBuildConfigAbc(dist_name=IMAGE_NAME),
                delivery=WheelDeliveryConfigAbc(remote_dir=REMOTE_DIR, pip_command=()),
            ),
            r"wheel\.delivery\.pip_command",
        ),
        (
            WheelConfigAbc(
                build=WheelBuildConfigAbc(dist_name=IMAGE_NAME),
                delivery=WheelDeliveryConfigAbc(
                    remote_dir=REMOTE_DIR, pip_command=("", "-m", "pip")
                ),
            ),
            r"wheel\.delivery\.pip_command",
        ),
        (
            WheelConfigAbc(
                build=WheelBuildConfigAbc(dist_name=IMAGE_NAME),
                delivery=WheelDeliveryConfigAbc(
                    remote_dir=REMOTE_DIR, remote_python=""
                ),
            ),
            r"wheel\.delivery\.remote_python",
        ),
    )
    for config, pattern in cases:
        ssh = FakeSsh()
        with pytest.raises(ConfigError, match=pattern):
            remote_version(ssh, config, executor=executor)
        assert ssh.runs == []


def test_deploy_remote_wheel_validates_before_pre_install_commands(
    tmp_path: Path,
) -> None:
    executor = CommandExecutor(tmp_path)
    cases = (
        (
            WheelConfigAbc(
                build=WheelBuildConfigAbc(dist_name=""),
                delivery=WheelDeliveryConfigAbc(
                    remote_dir=REMOTE_DIR,
                    pre_install_commands=("prepare-hook",),
                ),
            ),
            r"wheel\.build\.dist_name",
        ),
        (
            WheelConfigAbc(
                build=WheelBuildConfigAbc(dist_name=IMAGE_NAME),
                delivery=WheelDeliveryConfigAbc(
                    remote_dir=REMOTE_DIR,
                    pre_install_commands=("prepare-hook",),
                    pip_command=(),
                ),
            ),
            r"wheel\.delivery\.pip_command",
        ),
    )
    for config, pattern in cases:
        ssh = FakeSsh()
        with pytest.raises(ConfigError, match=pattern):
            deploy_remote_wheel(ssh, _uploaded(), config, executor=executor)
        assert ssh.runs == []


def test_deploy_wheel_validates_install_config_before_upload(
    tmp_path: Path,
) -> None:
    wheel = tmp_path / WHEEL_NAME
    wheel.write_bytes(b"wheel")
    config = WheelConfigAbc(
        build=WheelBuildConfigAbc(dist_name=IMAGE_NAME),
        delivery=WheelDeliveryConfigAbc(remote_dir=REMOTE_DIR, pip_command=()),
    )
    ssh = FakeSsh()
    with pytest.raises(ConfigError, match=r"wheel\.delivery\.pip_command"):
        deploy_wheel(ssh, wheel, config, executor=CommandExecutor(tmp_path))
    assert ssh.puts == []
    assert ssh.runs == []


def test_remote_version_only_accepts_exact_not_installed_output(
    tmp_path: Path,
) -> None:
    config = _wheel_config()
    executor = CommandExecutor(tmp_path)
    for result in (
        RunResult(1, "", "Package(s) not found"),
        RunResult(1, "", "WARNING: Package(s) not found: other"),
        RunResult(1, f"WARNING: Package(s) not found: {IMAGE_NAME}", ""),
        RunResult(2, "", f"WARNING: Package(s) not found: {IMAGE_NAME}"),
    ):
        ssh = FakeSsh()
        ssh.responses = [result]
        with pytest.raises(CommandError, match="version query failed"):
            remote_version(ssh, config, executor=executor)
        assert len(ssh.runs) == 1
    missing = FakeSsh()
    missing.responses = [
        RunResult(1, "", f"WARNING: Package(s) not found: {IMAGE_NAME}\n")
    ]
    assert remote_version(missing, config, executor=executor) == ""


class FakeConnection:
    def __init__(self) -> None:
        self.closed = False
        self.runs: list[tuple[str, float | None, bool]] = []

    def close(self) -> None:
        self.closed = True

    def run(
        self,
        command: str,
        *,
        timeout: float | None = 30.0,
        input: str | None = None,
        sudo: bool = False,
    ) -> RunResult:
        del input
        self.runs.append((command, timeout, sudo))
        return RunResult(0, "", "")

    def put(self, *args: object, **kwargs: object) -> None:
        pass

    def get(self, *args: object, **kwargs: object) -> None:
        pass

    def run_batch(
        self, commands: Sequence[str], *, timeout: float | None = 30.0
    ) -> list[RunResult]:
        del commands, timeout
        return []

    def stream_to(
        self, command: str, source: object, *, timeout: float | None = None
    ) -> RunResult:
        del command, source, timeout
        return RunResult(0, "", "")

    def __enter__(self) -> FakeConnection:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class SilentExecutor:
    def __init__(self) -> None:
        self.calls: list[object] = []
        self.fail_push = False
        self.cwd = Path(".")

    def local(
        self,
        command: object,
        *,
        check: bool = True,
        quiet: bool = False,
        cwd: object = None,
    ) -> RunResult:
        del check, quiet, cwd
        self.calls.append(("local", command))
        if self.fail_push and "push" in str(command):
            raise CommandError("docker push", 1, detail="push failed")
        return RunResult(0, "", "")

    def local_warn(
        self,
        command: object,
        *,
        quiet: bool = False,
        cwd: object = None,
    ) -> RunResult:
        del quiet, cwd
        self.calls.append(("local_warn", command))
        return RunResult(0, "", "")

    def remote(
        self,
        conn: object,
        command: str,
        *,
        timeout: object = 30.0,
        check: bool = True,
        quiet: bool = False,
        sudo: bool = False,
    ) -> RunResult:
        del conn, timeout, check, quiet, sudo
        self.calls.append(("remote", command))
        return RunResult(0, "", "")

    def remote_output(
        self,
        conn: object,
        command: str,
        *,
        timeout: object = 60.0,
        sudo: bool = False,
    ) -> str:
        del conn, command, timeout, sudo
        return ""


def _project_with(
    env: EnvConfig, *, delivery: ContainerDeliveryConfig | None = None
) -> DeployConfig:
    return DeployConfig(
        name=IMAGE_NAME,
        container=ContainerConfig(
            registry=RegistryConfig(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME),
            build=BuildConfig(base_image=BASE_IMAGE),
            delivery=delivery or ContainerDeliveryConfig(),
        ),
        env=env,
    )


def test_pipeline_connects_lazily_only_after_successful_push() -> None:
    executor = SilentExecutor()
    env = EnvConfig(name=PRD_ENV)
    project = _project_with(
        env,
        delivery=ContainerDeliveryConfig(mode=DeliveryMode.REGISTRY, remote_pull=False),
    )
    image = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, None)
    created: list[FakeConnection] = []

    def connect(_target: object) -> FakeConnection:
        connection = FakeConnection()
        created.append(connection)
        return connection

    deploy_env(project, image, executor=executor, connect=connect)
    assert created == []
    env = EnvConfig(
        name=PRD_ENV,
        ssh=EnvSshConfig(host=SSH_HOST, user=SSH_USER),
    )
    project = _project_with(
        env,
        delivery=ContainerDeliveryConfig(mode=DeliveryMode.REGISTRY, remote_pull=True),
    )
    deploy_env(project, image, executor=executor, connect=connect)
    assert len(created) == 1 and created[0].closed
    assert (
        "remote",
        f"docker pull --platform={DEFAULT_CONTAINER_PLATFORM} "
        f"{REGISTRY_HOST}/{REGISTRY_NAMESPACE}/{IMAGE_NAME}",
    ) in executor.calls


def test_pipeline_validates_commands_before_push_or_connect() -> None:
    executor = SilentExecutor()
    env = EnvConfig(
        name=PRD_ENV,
        ssh=EnvSshConfig(host=SSH_HOST, user=SSH_USER),
        post_deploy_commands=("{missing}",),
    )
    image = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, None)
    created: list[FakeConnection] = []

    def connect(_target: object) -> FakeConnection:
        created.append(FakeConnection())
        return created[-1]

    with pytest.raises(ConfigError, match="unknown placeholder"):
        deploy_env(
            _project_with(
                env,
                delivery=ContainerDeliveryConfig(
                    mode=DeliveryMode.REGISTRY, remote_pull=True
                ),
            ),
            image,
            executor=executor,
            connect=connect,
        )
    assert executor.calls == []
    assert created == []


def test_pipeline_push_failure_never_connects() -> None:
    executor = SilentExecutor()
    executor.fail_push = True
    env = EnvConfig(
        name=PRD_ENV,
        ssh=EnvSshConfig(host=SSH_HOST, user=SSH_USER),
        post_deploy_commands=("echo done",),
    )
    image = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, None)
    created: list[FakeConnection] = []

    def connect(_target: object) -> FakeConnection:
        created.append(FakeConnection())
        return created[-1]

    with pytest.raises(CommandError, match="push failed"):
        deploy_env(
            _project_with(
                env,
                delivery=ContainerDeliveryConfig(
                    mode=DeliveryMode.REGISTRY, remote_pull=True
                ),
            ),
            image,
            executor=executor,
            connect=connect,
        )
    assert created == []


def test_recreate_env_containers_validates_all_before_stop() -> None:
    executor = SilentExecutor()
    connection = FakeConnection()
    env = EnvConfig(
        name=PRD_ENV,
        containers={"first": EnvContainerConfig(command=("web",))},
    )
    project = _project_with(
        env, delivery=ContainerDeliveryConfig(mode=DeliveryMode.REGISTRY)
    )
    image = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, None)
    with pytest.raises(ConfigError, match=r"env\.prd\.containers\.missing: required"):
        recreate_env_containers(
            project,
            image,
            executor=executor,
            conn=connection,
            names=("first", "missing"),
        )
    assert connection.runs == []


def test_pipeline_default_roles_replicas_and_explicit_selection() -> None:
    env = EnvConfig(
        name=DEV_ENV,
        containers={
            ROLE_WEB: EnvContainerConfig(
                command=("web",),
                publish="0.0.0.0:8100:8000",
            ),
            "worker": EnvContainerConfig(
                command=("worker", "worker_{instance}"),
                publish="0.0.0.0:{host_port}:8080",
                publish_port_base=8111,
                replicas=2,
            ),
            "manual": EnvContainerConfig(
                command=("manual",),
                deploy_by_default=False,
            ),
        },
    )
    project = DeployConfig(
        name=IMAGE_NAME,
        container=ContainerConfig(
            registry=RegistryConfig(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME),
            build=BuildConfig(base_image=BASE_IMAGE),
            delivery=ContainerDeliveryConfig(mode=DeliveryMode.LOCAL),
            roles=("worker", "manual", ROLE_WEB, "missing"),
        ),
        env=env,
    )
    image = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, None)
    executor = SilentExecutor()
    deploy_env(project, image, executor=executor)
    run_commands = [
        str(command)
        for kind, command in executor.calls
        if kind == "local" and "docker run" in str(command)
    ]
    assert len(run_commands) == 3
    worker_names = project.container_names("worker")
    assert f"--name {worker_names[0]}" in run_commands[0]
    assert f"--name {worker_names[1]}" in run_commands[1]
    assert f"--name {project.container_names('web')[0]}" in run_commands[2]
    assert "0.0.0.0:8111:8080" in run_commands[0]
    assert "0.0.0.0:8112:8080" in run_commands[1]
    assert "worker_1" in run_commands[0]
    assert "worker_2" in run_commands[1]
    explicit_executor = SilentExecutor()
    recreate_env_containers(
        project,
        image,
        executor=explicit_executor,
        names=("manual",),
    )
    explicit_runs = [
        str(command)
        for kind, command in explicit_executor.calls
        if kind == "local" and "docker run" in str(command)
    ]
    assert len(explicit_runs) == 1
    assert f"--name {project.container_names('manual')[0]}" in explicit_runs[0]


def test_pipeline_resolves_environment_delivery_override() -> None:
    env = EnvConfig(
        name=DEV_ENV,
        container=EnvContainerOverridesConfigAbc(
            delivery=ContainerDeliveryOverrideConfigAbc(mode=DeliveryMode.LOCAL)
        ),
        containers={"web": EnvContainerConfig(command=("web",))},
    )
    project = _project_with(
        env, delivery=ContainerDeliveryConfig(mode=DeliveryMode.REGISTRY)
    )
    image = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, None)
    executor = SilentExecutor()
    deploy_env(
        project,
        image,
        executor=executor,
        connect=lambda _target: (_ for _ in ()).throw(
            AssertionError("local delivery must not connect")
        ),
    )
    assert any(
        kind == "local" and "docker run" in str(command)
        for kind, command in executor.calls
    )
    recreate_executor = SilentExecutor()
    recreate_env_containers(project, image, executor=recreate_executor)
    assert any(
        kind == "local" and "docker run" in str(command)
        for kind, command in recreate_executor.calls
    )
    assert any(
        kind == "local"
        and f"--name {project.container_names('web')[0]}" in str(command)
        and f"--label {WATCHTOWER_DISABLE_LABEL}" in str(command)
        for kind, command in executor.calls
    )


def test_container_delivery_defaults_use_shared_values() -> None:
    delivery = ContainerDeliveryConfigAbc()
    assert delivery.remote_load_command == ""
    assert delivery.remote_pull_platform == DEFAULT_CONTAINER_PLATFORM


def test_registry_empty_untagged_env_tags_every_env() -> None:
    registry = RegistryConfigAbc(
        REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, untagged_env=""
    )
    assert ImageRef.for_env(registry, PRD_ENV).full_name() == (
        f"{REGISTRY_HOST}/{REGISTRY_NAMESPACE}/{IMAGE_NAME}:{PRD_ENV}"
    )


def test_pipeline_pull_platform_can_be_disabled() -> None:
    executor = SilentExecutor()
    env = EnvConfig(
        name=PRD_ENV,
        ssh=EnvSshConfig(host=SSH_HOST, user=SSH_USER),
    )
    project = _project_with(
        env,
        delivery=ContainerDeliveryConfig(
            mode=DeliveryMode.REGISTRY,
            remote_pull=True,
            remote_pull_platform="",
        ),
    )
    image = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, None)
    deploy_env(
        project,
        image,
        executor=executor,
        connect=lambda _target: FakeConnection(),
    )
    assert (
        "remote",
        f"docker pull {REGISTRY_HOST}/{REGISTRY_NAMESPACE}/{IMAGE_NAME}",
    ) in executor.calls


SYSTEMD_UNIT_DIR = "/srv/systemd/system"
SYSTEMD_TMP_DIR = "/var/tmp/systemd-units"
DEPENDENCY_DIST = "cryptoauthlib"
SECOND_DEPENDENCY_DIST = "helper"
DEPENDENCY_OLD_WHEEL = "cryptoauthlib-1.0.0-py3-none-any.whl"
DEPENDENCY_NEW_WHEEL = "cryptoauthlib-1.1.0-py3-none-any.whl"
DEPENDENCY_TIE_WHEEL = "cryptoauthlib-1.2.0-py3-none-any.whl"
SECOND_DEPENDENCY_WHEEL = "helper-1.0.0-py3-none-any.whl"


def _write_wheel_file(dist_dir: Path, name: str, stamp: float) -> Path:
    dist_dir.mkdir(parents=True, exist_ok=True)
    path = dist_dir / name
    path.write_bytes(b"wheel")
    os.utime(path, (stamp, stamp))
    return path


def test_config_loads_systemd_defaults_and_overrides(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f"""
[env.base.systemd]
unit_dir = "{SYSTEMD_UNIT_DIR}"

[env.dev.systemd]
tmp_dir = "{SYSTEMD_TMP_DIR}"
""",
    )
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    assert isinstance(project.env.systemd, SystemdConfigAbc)
    assert project.env.systemd.unit_dir == SYSTEMD_UNIT_DIR
    assert project.env.systemd.tmp_dir == SYSTEMD_TMP_DIR
    assert SystemdConfigAbc().unit_dir == "/etc/systemd/system"
    assert SystemdConfigAbc().tmp_dir == "/tmp"

    _write_config(tmp_path, "[env.dev]\n")
    defaults = DeployConfig.from_toml(path, env=DEV_ENV)
    assert defaults.env.systemd == SystemdConfigAbc()


def test_config_rejects_removed_wheel_tmp_dir_and_invalid_systemd_types(
    tmp_path: Path,
) -> None:
    path = _write_config(
        tmp_path,
        f'[env.dev.wheel.delivery]\ntmp_dir = "{SYSTEMD_TMP_DIR}"\n',
    )
    with pytest.raises(ConfigError, match=r"env\.dev\.wheel\.delivery\.tmp_dir"):
        DeployConfig.from_toml(path, env=DEV_ENV)

    _write_config(tmp_path, "[env.dev.systemd]\nunit_dir = 1\n")
    with pytest.raises(ConfigError, match=r"env\.dev\.systemd\.unit_dir"):
        DeployConfig.from_toml(path, env=DEV_ENV)


WHEEL_PACKAGE_MAIN = "main"
WHEEL_PACKAGE_HELPER = "helper-pkg"
WHEEL_PACKAGE_THIRD = "third"
WHEEL_PACKAGE_HIDDEN = "hidden"
WHEEL_PACKAGE_ALT = "alt"
WHEEL_ALT_DIST = "demo-alt"
WHEEL_DUPLICATE_DIST = "demo_pkg"
WHEEL_PACKAGE_DIST = "demo-pkg"
WHEEL_REMOTE_PYTHON = "python3"
WHEEL_OVERRIDE_PYTHON = "/opt/pkg/bin/python"
WHEEL_FLAG = "--flag"
WHEEL_POST_MAIN = "post-main"
WHEEL_SERVICE = "main-service"
WHEEL_VERIFY_ENV = "env-service"
WHEEL_PACKAGE_BAD_NAME = "bad,name"
WHEEL_BAD_DIST = "bad name"


def _wheel_package(
    dist_name: str,
    *,
    repo_dir: Path | None = None,
    dependencies: tuple[str, ...] = (),
    deploy_by_default: bool = True,
    delivery: WheelDeliveryOverrideConfigAbc | None = None,
) -> WheelPackageConfigAbc:
    return WheelPackageConfigAbc(
        build=WheelBuildConfigAbc(dist_name=dist_name, repo_dir=repo_dir),
        delivery=delivery or WheelDeliveryOverrideConfigAbc(),
        dependencies=dependencies,
        deploy_by_default=deploy_by_default,
    )


def test_config_loads_wheel_packages_and_base_overrides(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f"""
[env.base.wheel.delivery]
remote_dir = "{REMOTE_DIR}"
pip_args = ["{WHEEL_FLAG}"]
remote_python = "{WHEEL_REMOTE_PYTHON}"
verify_services = ["{WHEEL_VERIFY_ENV}"]

[env.base.wheel.packages.{WHEEL_PACKAGE_MAIN}]
dependencies = ["{WHEEL_PACKAGE_HELPER}"]

[env.base.wheel.packages.{WHEEL_PACKAGE_MAIN}.build]
dist_name = "{IMAGE_NAME}"
repo_dir = "pkg"

[env.base.wheel.packages.{WHEEL_PACKAGE_MAIN}.delivery]
post_install_commands = ["{WHEEL_POST_MAIN}"]

[env.base.wheel.packages.{WHEEL_PACKAGE_HELPER}.build]
dist_name = "{DEPENDENCY_DIST}"
repo_dir = "helper"

[env.dev.wheel.delivery]
pip_timeout = {UPLOAD_TIMEOUT}

[env.dev.wheel.packages.{WHEEL_PACKAGE_MAIN}.delivery]
verify_services = ["{WHEEL_SERVICE}"]

[env.dev]
""",
    )
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    assert list(project.wheel.packages) == [WHEEL_PACKAGE_MAIN, WHEEL_PACKAGE_HELPER]
    main_package = project.wheel.packages[WHEEL_PACKAGE_MAIN]
    assert main_package.dependencies == (WHEEL_PACKAGE_HELPER,)
    assert main_package.build.repo_dir == (tmp_path / "pkg").resolve()
    assert main_package.delivery.post_install_commands == (WHEEL_POST_MAIN,)
    assert main_package.delivery.verify_services == (WHEEL_SERVICE,)
    assert main_package.delivery.remote_python is None
    helper_package = project.wheel.packages[WHEEL_PACKAGE_HELPER]
    assert helper_package.dependencies == ()
    assert helper_package.build.repo_dir == (tmp_path / "helper").resolve()
    assert project.wheel.delivery.remote_dir == REMOTE_DIR
    assert project.wheel.delivery.pip_args == (WHEEL_FLAG,)
    assert project.wheel.delivery.pip_timeout == UPLOAD_TIMEOUT
    resolved = resolve_wheel_config(project.wheel, WHEEL_PACKAGE_MAIN)
    assert resolved.build.dist_name == IMAGE_NAME
    assert resolved.delivery.remote_dir == REMOTE_DIR
    assert resolved.delivery.remote_python == WHEEL_REMOTE_PYTHON
    assert resolved.delivery.post_install_commands == (WHEEL_POST_MAIN,)
    assert resolved.delivery.verify_services == (WHEEL_SERVICE,)
    assert resolved.delivery.pip_timeout == UPLOAD_TIMEOUT
    helper_resolved = resolve_wheel_config(project.wheel, WHEEL_PACKAGE_HELPER)
    assert helper_resolved.delivery.post_install_commands == ()
    assert helper_resolved.delivery.verify_services == (WHEEL_VERIFY_ENV,)
    with pytest.raises(ConfigError, match=r"wheel\.packages\.missing: unknown package"):
        resolve_wheel_config(project.wheel, "missing")


def test_wheel_delivery_override_preserves_explicit_empty_values(
    tmp_path: Path,
) -> None:
    path = _write_config(
        tmp_path,
        f"""
[env.dev.wheel.delivery]
remote_dir = "{REMOTE_DIR}"
remote_python = "{WHEEL_REMOTE_PYTHON}"
pip_args = ["{WHEEL_FLAG}"]
post_install_commands = ["{WHEEL_POST_MAIN}"]
verify_services = ["{WHEEL_SERVICE}"]

[env.dev.wheel.packages.{WHEEL_PACKAGE_MAIN}.build]
dist_name = "{IMAGE_NAME}"

[env.dev.wheel.packages.{WHEEL_PACKAGE_MAIN}.delivery]
remote_python = "{WHEEL_OVERRIDE_PYTHON}"
pip_args = []
post_install_commands = []
verify_services = []

[env.dev]
""",
    )
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    resolved = resolve_wheel_config(project.wheel, WHEEL_PACKAGE_MAIN)
    assert resolved.delivery.remote_dir == REMOTE_DIR
    assert resolved.delivery.remote_python == WHEEL_OVERRIDE_PYTHON
    assert resolved.delivery.pip_args == ()
    assert resolved.delivery.post_install_commands == ()
    assert resolved.delivery.verify_services == ()


def test_config_rejects_legacy_and_invalid_wheel_settings(tmp_path: Path) -> None:
    cases = (
        (
            f'[env.dev.wheel.build]\ndist_name = "{IMAGE_NAME}"\n',
            r"env\.dev\.wheel\.build",
        ),
        (
            f'[env.dev.wheel]\ndependencies = ["{DEPENDENCY_DIST}"]\n',
            r"env\.dev\.wheel\.dependencies",
        ),
        (
            f'[env.dev.wheel.packages."{WHEEL_PACKAGE_BAD_NAME}".build]\n'
            f'dist_name = "{IMAGE_NAME}"\n',
            r"env\.dev\.wheel\.packages\.",
        ),
        (
            f"[env.dev.wheel.packages.{WHEEL_PACKAGE_MAIN}.build]\n",
            r"env\.dev\.wheel\.packages\.main\.build\.dist_name",
        ),
        (
            f"[env.dev.wheel.packages.{WHEEL_PACKAGE_MAIN}.build]\n"
            f'dist_name = "{WHEEL_BAD_DIST}"\n',
            r"env\.dev\.wheel\.packages\.main\.build\.dist_name",
        ),
        (
            f'[env.dev.wheel.packages.{WHEEL_PACKAGE_MAIN}]\ndependencies = "x"\n'
            f"[env.dev.wheel.packages.{WHEEL_PACKAGE_MAIN}.build]\n"
            f'dist_name = "{IMAGE_NAME}"\n',
            r"env\.dev\.wheel\.packages\.main\.dependencies",
        ),
        (
            f'[env.dev.wheel.packages.{WHEEL_PACKAGE_MAIN}]\ndependencies = [""]\n'
            f"[env.dev.wheel.packages.{WHEEL_PACKAGE_MAIN}.build]\n"
            f'dist_name = "{IMAGE_NAME}"\n',
            r"env\.dev\.wheel\.packages\.main\.dependencies\[0\]",
        ),
        (
            f"[env.dev.wheel.packages.{WHEEL_PACKAGE_MAIN}]\n"
            f'dependencies = ["{WHEEL_PACKAGE_HELPER}", "{WHEEL_PACKAGE_HELPER}"]\n'
            f"[env.dev.wheel.packages.{WHEEL_PACKAGE_MAIN}.build]\n"
            f'dist_name = "{IMAGE_NAME}"\n',
            r"env\.dev\.wheel\.packages\.main\.dependencies\[1\]",
        ),
        (
            f"[env.dev.wheel.packages.{WHEEL_PACKAGE_MAIN}]\n"
            f'dependencies = ["{WHEEL_PACKAGE_MAIN}"]\n'
            f"[env.dev.wheel.packages.{WHEEL_PACKAGE_MAIN}.build]\n"
            f'dist_name = "{IMAGE_NAME}"\n',
            r"env\.dev\.wheel\.packages\.main\.dependencies\[0\]: self reference",
        ),
        (
            f"[env.dev.wheel.packages.{WHEEL_PACKAGE_MAIN}]\n"
            f'dependencies = ["missing"]\n'
            f"[env.dev.wheel.packages.{WHEEL_PACKAGE_MAIN}.build]\n"
            f'dist_name = "{IMAGE_NAME}"\n',
            r"env\.dev\.wheel\.packages\.main\.dependencies\[0\]: unknown package",
        ),
        (
            f"[env.dev.wheel.packages.{WHEEL_PACKAGE_MAIN}]\n"
            f'dependencies = ["{WHEEL_PACKAGE_HELPER}"]\n'
            f"[env.dev.wheel.packages.{WHEEL_PACKAGE_MAIN}.build]\n"
            f'dist_name = "{IMAGE_NAME}"\n'
            f"[env.dev.wheel.packages.{WHEEL_PACKAGE_HELPER}]\n"
            f'dependencies = ["{WHEEL_PACKAGE_MAIN}"]\n'
            f"[env.dev.wheel.packages.{WHEEL_PACKAGE_HELPER}.build]\n"
            f'dist_name = "{DEPENDENCY_DIST}"\n',
            r"dependency cycle",
        ),
    )
    for content, pattern in cases:
        path = _write_config(tmp_path, content)
        with pytest.raises(ConfigError, match=pattern):
            DeployConfig.from_toml(path, env=DEV_ENV)


def test_wheel_config_direct_construction_validates() -> None:
    WheelPackagesConfigAbc().validate()
    with pytest.raises(ConfigError, match=r"wheel\.packages\.delivery\.reinstall"):
        WheelDeliveryOverrideConfigAbc(reinstall="bad")  # type: ignore[arg-type]
    with pytest.raises(ConfigError, match=r"wheel\.packages\.delivery\.pip_timeout"):
        WheelDeliveryOverrideConfigAbc(pip_timeout=0)
    override = WheelDeliveryOverrideConfigAbc(
        reinstall=ReinstallMode.ALWAYS.value,  # type: ignore[arg-type]
        uninstall_failure=UninstallFailurePolicy.WARN.value,  # type: ignore[arg-type]
    )
    assert override.reinstall is ReinstallMode.ALWAYS
    assert override.uninstall_failure is UninstallFailurePolicy.WARN
    package = WheelPackageConfigAbc(dependencies=[DEPENDENCY_DIST])  # type: ignore[arg-type]
    assert package.dependencies == (DEPENDENCY_DIST,)
    bad_dependencies: tuple[object, ...] = (
        "",
        "bad name",
        "bad,name",
    )
    for dependency in bad_dependencies:
        with pytest.raises(ConfigError, match=r"wheel\.packages\.dependencies\[0\]"):
            WheelPackageConfigAbc(dependencies=(dependency,))  # type: ignore[arg-type]
    with pytest.raises(ConfigError, match=r"duplicate package name"):
        WheelPackageConfigAbc(dependencies=(DEPENDENCY_DIST, DEPENDENCY_DIST))
    with pytest.raises(ConfigError, match=r"build\.dist_name: required"):
        WheelPackagesConfigAbc(
            packages={WHEEL_PACKAGE_MAIN: WheelPackageConfigAbc()}
        ).validate()
    with pytest.raises(ConfigError, match=r"invalid package name"):
        WheelPackagesConfigAbc(
            packages={
                WHEEL_PACKAGE_BAD_NAME: _wheel_package(IMAGE_NAME),
            }
        ).validate()
    with pytest.raises(ConfigError, match=r"self reference"):
        WheelPackagesConfigAbc(
            packages={
                WHEEL_PACKAGE_MAIN: _wheel_package(
                    IMAGE_NAME, dependencies=(WHEEL_PACKAGE_MAIN,)
                )
            }
        ).validate()


def test_parse_wheel_packages() -> None:
    config = WheelPackagesConfigAbc(
        packages={
            WHEEL_PACKAGE_MAIN: _wheel_package(IMAGE_NAME),
            WHEEL_PACKAGE_HIDDEN: _wheel_package(
                DEPENDENCY_DIST, deploy_by_default=False
            ),
        }
    )
    assert parse_wheel_packages("", config) is None
    assert parse_wheel_packages("   ", config) is None
    assert parse_wheel_packages(
        f" {WHEEL_PACKAGE_MAIN} , , {WHEEL_PACKAGE_HIDDEN} ", config
    ) == (WHEEL_PACKAGE_MAIN, WHEEL_PACKAGE_HIDDEN)
    with pytest.raises(ConfigError) as unknown:
        parse_wheel_packages("missing", config)
    message = str(unknown.value)
    assert "missing" in message
    assert WHEEL_PACKAGE_MAIN in message and WHEEL_PACKAGE_HIDDEN in message


def test_select_wheel_packages_expands_dependencies_and_defaults() -> None:
    config = WheelPackagesConfigAbc(
        packages={
            WHEEL_PACKAGE_MAIN: _wheel_package(
                IMAGE_NAME, dependencies=(WHEEL_PACKAGE_HIDDEN,)
            ),
            WHEEL_PACKAGE_HIDDEN: _wheel_package(
                DEPENDENCY_DIST, deploy_by_default=False
            ),
            WHEEL_PACKAGE_THIRD: _wheel_package(WHEEL_PACKAGE_DIST),
        }
    )
    assert select_wheel_packages(config) == (
        WHEEL_PACKAGE_HIDDEN,
        WHEEL_PACKAGE_MAIN,
        WHEEL_PACKAGE_THIRD,
    )
    assert select_wheel_packages(config, []) == (
        WHEEL_PACKAGE_HIDDEN,
        WHEEL_PACKAGE_MAIN,
        WHEEL_PACKAGE_THIRD,
    )
    assert select_wheel_packages(config, [WHEEL_PACKAGE_MAIN]) == (
        WHEEL_PACKAGE_HIDDEN,
        WHEEL_PACKAGE_MAIN,
    )
    assert select_wheel_packages(config, [WHEEL_PACKAGE_HIDDEN]) == (
        WHEEL_PACKAGE_HIDDEN,
    )
    with pytest.raises(ConfigError, match=r"duplicate package"):
        select_wheel_packages(config, [WHEEL_PACKAGE_MAIN, WHEEL_PACKAGE_MAIN])
    with pytest.raises(ConfigError, match=r"unknown package.*available"):
        select_wheel_packages(config, ["missing"])
    assert resolve_wheel_packages(config, [WHEEL_PACKAGE_MAIN]) == (
        (WHEEL_PACKAGE_HIDDEN, resolve_wheel_config(config, WHEEL_PACKAGE_HIDDEN)),
        (WHEEL_PACKAGE_MAIN, resolve_wheel_config(config, WHEEL_PACKAGE_MAIN)),
    )
    empty = WheelPackagesConfigAbc()
    with pytest.raises(ConfigError, match=r"no deployable packages"):
        select_wheel_packages(empty)
    with pytest.raises(ConfigError, match=r"wheel\.packages\[0\]: unknown package"):
        select_wheel_packages(empty, ["missing"])
    hidden_only = WheelPackagesConfigAbc(
        packages={
            WHEEL_PACKAGE_HIDDEN: _wheel_package(
                DEPENDENCY_DIST, deploy_by_default=False
            )
        }
    )
    with pytest.raises(ConfigError, match=r"no deployable packages"):
        select_wheel_packages(hidden_only)
    assert select_wheel_packages(hidden_only, [WHEEL_PACKAGE_HIDDEN]) == (
        WHEEL_PACKAGE_HIDDEN,
    )


def test_select_wheel_packages_rejects_duplicate_dist_only_when_selected() -> None:
    config = WheelPackagesConfigAbc(
        packages={
            WHEEL_PACKAGE_MAIN: _wheel_package(WHEEL_PACKAGE_DIST),
            WHEEL_PACKAGE_ALT: _wheel_package(
                WHEEL_DUPLICATE_DIST, deploy_by_default=False
            ),
        }
    )
    assert select_wheel_packages(config) == (WHEEL_PACKAGE_MAIN,)
    assert select_wheel_packages(config, [WHEEL_PACKAGE_ALT]) == (WHEEL_PACKAGE_ALT,)
    with pytest.raises(
        ConfigError,
        match=r"wheel\.packages\.alt\.build\.dist_name: duplicate distribution name",
    ):
        select_wheel_packages(config, [WHEEL_PACKAGE_MAIN, WHEEL_PACKAGE_ALT])


def test_select_wheel_packages_rejects_direct_dependency_errors() -> None:
    unknown = WheelPackagesConfigAbc(
        packages={
            WHEEL_PACKAGE_MAIN: _wheel_package(IMAGE_NAME, dependencies=("missing",))
        }
    )
    with pytest.raises(
        ConfigError, match=r"wheel\.packages\.main\.dependencies\[0\]: unknown package"
    ):
        select_wheel_packages(unknown)
    cycle = WheelPackagesConfigAbc(
        packages={
            WHEEL_PACKAGE_MAIN: _wheel_package(
                IMAGE_NAME, dependencies=(WHEEL_PACKAGE_HELPER,)
            ),
            WHEEL_PACKAGE_HELPER: _wheel_package(
                DEPENDENCY_DIST, dependencies=(WHEEL_PACKAGE_MAIN,)
            ),
        }
    )
    with pytest.raises(
        ConfigError, match=r"wheel\.packages\..*\.dependencies: dependency cycle"
    ):
        select_wheel_packages(cycle)
    bad_dist = WheelPackagesConfigAbc(
        packages={WHEEL_PACKAGE_MAIN: _wheel_package(WHEEL_BAD_DIST)}
    )
    with pytest.raises(
        ConfigError,
        match=r"wheel\.packages\.main\.build\.dist_name: invalid distribution name",
    ):
        select_wheel_packages(bad_dist)


def _plan_wheel_packages(
    *,
    repo_dir: Path | None = None,
    delivery: WheelDeliveryConfigAbc | None = None,
) -> WheelPackagesConfigAbc:
    helper_repo = repo_dir / "helper" if repo_dir is not None else None
    return WheelPackagesConfigAbc(
        delivery=delivery
        or WheelDeliveryConfigAbc(
            remote_dir=REMOTE_DIR,
            pip_command=(WHEEL_REMOTE_PYTHON, "-m", "pip"),
        ),
        packages={
            WHEEL_PACKAGE_MAIN: _wheel_package(
                IMAGE_NAME,
                repo_dir=repo_dir,
                dependencies=(WHEEL_PACKAGE_HELPER,),
            ),
            WHEEL_PACKAGE_HELPER: _wheel_package(DEPENDENCY_DIST, repo_dir=helper_repo),
        },
    )


def test_plan_wheels_orders_packages_and_selects_latest(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    dist = repo / "dist"
    helper_repo = repo / "helper"
    helper_dist = helper_repo / "dist"
    dep_old = _write_wheel_file(helper_dist, DEPENDENCY_OLD_WHEEL, 1000)
    _write_wheel_file(helper_dist, DEPENDENCY_NEW_WHEEL, 2000)
    helper_tie = _write_wheel_file(helper_dist, DEPENDENCY_TIE_WHEEL, 2000)
    _write_wheel_file(dist, "demo-0.9.0-py3-none-any.whl", 1000)
    primary = _write_wheel_file(dist, WHEEL_NAME, 3000)
    _write_wheel_file(dist, "broken.whl", 9999)
    (dist / "helper-9.9.9-py3-none-any.whl").mkdir()
    (dist / "not-a-wheel.txt").write_text("ignored", encoding="utf-8")

    config = _plan_wheel_packages(repo_dir=repo)
    plan = plan_wheels(config, repo_root=tmp_path)
    assert [type(item) for item in plan] == [WheelPlanItem] * 2
    assert [item.package for item in plan] == [
        WHEEL_PACKAGE_HELPER,
        WHEEL_PACKAGE_MAIN,
    ]
    assert [item.config.build.dist_name for item in plan] == [
        DEPENDENCY_DIST,
        IMAGE_NAME,
    ]
    assert [item.wheel for item in plan] == [helper_tie, primary]
    assert all(item.wheel.is_file() for item in plan)
    assert all(isinstance(item.config, WheelConfigAbc) for item in plan)
    assert dep_old.exists()
    explicit = plan_wheels(config, repo_root=tmp_path, packages=[WHEEL_PACKAGE_MAIN])
    assert [item.package for item in explicit] == [
        WHEEL_PACKAGE_HELPER,
        WHEEL_PACKAGE_MAIN,
    ]
    helper_only = plan_wheels(
        config, repo_root=tmp_path, packages=[WHEEL_PACKAGE_HELPER]
    )
    assert [item.package for item in helper_only] == [WHEEL_PACKAGE_HELPER]


def test_plan_wheels_uses_repo_root_when_repo_dir_missing(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    helper = _write_wheel_file(dist, DEPENDENCY_NEW_WHEEL, 1000)
    primary = _write_wheel_file(dist, WHEEL_NAME, 2000)
    config = _plan_wheel_packages()
    plan = plan_wheels(config, repo_root=tmp_path)
    assert [item.wheel for item in plan] == [helper, primary]
    assert [item.package for item in plan] == [
        WHEEL_PACKAGE_HELPER,
        WHEEL_PACKAGE_MAIN,
    ]


def test_plan_wheels_missing_and_invalid_config_fail_locally(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    dist = repo / "dist"
    primary = _write_wheel_file(dist, WHEEL_NAME, 1000)
    config = _plan_wheel_packages(repo_dir=repo)
    with pytest.raises(ConfigError) as missing:
        plan_wheels(config, repo_root=tmp_path)
    message = str(missing.value)
    assert WHEEL_PACKAGE_HELPER in message and "no wheel matches" in message
    assert missing.value.__cause__ is None

    only_primary = WheelPackagesConfigAbc(
        delivery=WheelDeliveryConfigAbc(
            remote_dir=REMOTE_DIR, pip_command=(WHEEL_REMOTE_PYTHON, "-m", "pip")
        ),
        packages={
            WHEEL_PACKAGE_MAIN: _wheel_package(IMAGE_NAME, repo_dir=repo),
        },
    )
    assert plan_wheels(only_primary, repo_root=tmp_path)[0].wheel == primary

    invalid_delivery = _plan_wheel_packages(
        repo_dir=repo,
        delivery=WheelDeliveryConfigAbc(remote_dir=""),
    )
    with pytest.raises(ConfigError, match=rf"wheel package {DEPENDENCY_DIST}") as bad:
        plan_wheels(invalid_delivery, repo_root=tmp_path)
    assert "remote_dir" in str(bad.value)

    invalid_dist = WheelPackagesConfigAbc(
        delivery=WheelDeliveryConfigAbc(remote_dir=REMOTE_DIR),
        packages={WHEEL_PACKAGE_MAIN: _wheel_package(WHEEL_BAD_DIST, repo_dir=repo)},
    )
    with pytest.raises(ConfigError, match="invalid distribution name"):
        plan_wheels(invalid_dist, repo_root=tmp_path)


def test_config_from_toml_calls_validate_hook(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        f'name = "{IMAGE_NAME}"\nrequired_token = "{VALIDATED_TOKEN}"\n[env.dev]\n',
    )
    project = ValidatedConfig.from_toml(path, env=DEV_ENV)
    assert project.required_token == VALIDATED_TOKEN
    path.write_text("[env.dev]\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="required_token: required"):
        ValidatedConfig.from_toml(path, env=DEV_ENV)


@pytest.mark.parametrize(
    ("content", "pattern"),
    [
        (
            '[container]\nroles = ["web"]\n[env.dev.containers.web]\ncommand = ["web"]\n',
            r"^name: required$",
        ),
        (
            f'name = "{IMAGE_NAME}"\n[env.dev.containers.web]\ncommand = ["web"]\n',
            r"container\.roles: required",
        ),
        (
            f'name = "{IMAGE_NAME}"\n[container]\nroles = ["web"]\n'
            '[env.dev.containers.other]\ncommand = ["web"]\n',
            r"containers\.other: unknown role",
        ),
        (
            f'name = "{IMAGE_NAME}"\n[container]\nroles = ["web"]\n'
            "[env.dev.containers.web]\n",
            r"containers\.web\.command: required",
        ),
    ],
)
def test_config_from_toml_validates_container_projects(
    tmp_path: Path, content: str, pattern: str
) -> None:
    path = _write_config(tmp_path, content)
    with pytest.raises(ConfigError, match=pattern):
        DeployConfig.from_toml(path, env=DEV_ENV)


@pytest.mark.parametrize("workpath", VALID_WORKPATHS)
def test_config_accepts_absolute_and_home_relative_workpath(
    tmp_path: Path, workpath: str
) -> None:
    path = _write_config(tmp_path, f'[env.dev]\nworkpath = "{workpath}"\n')
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    assert project.env.workpath == workpath


@pytest.mark.parametrize("workpath", INVALID_WORKPATHS)
def test_config_rejects_invalid_workpath(tmp_path: Path, workpath: str) -> None:
    path = _write_config(tmp_path, f'[env.dev]\nworkpath = "{workpath}"\n')
    with pytest.raises(ConfigError, match=r"env\.dev\.workpath"):
        DeployConfig.from_toml(path, env=DEV_ENV)


def test_require_absolute_path_reports_field_path() -> None:
    assert require_absolute_path("/srv/app/", "env.dev.workpath") == REMOTE_WORKPATH
    with pytest.raises(
        ConfigError, match=r"env\.dev\.workpath: must be a POSIX absolute path"
    ) as caught:
        require_absolute_path("relative/path", "env.dev.workpath")
    assert caught.value.__cause__ is None


def test_required_remote_files_resolves_env_files_and_mount_sources() -> None:
    env = EnvConfig(
        name=PRD_ENV,
        workpath=REMOTE_WORKPATH,
        containers={
            "web": EnvContainerConfig(
                command=("web",),
                env_file=DEFAULT_CONTAINER_ENV_FILE,
                mounts=(ContainerMount(MOUNT_SOURCE, MOUNT_TARGET),),
            ),
            "worker": EnvContainerConfig(
                command=("worker",),
                env_file="/etc/worker.env",
                mounts=(ContainerMount(MOUNT_SOURCE, MOUNT_TARGET),),
            ),
        },
    )
    project = _project_with(env)
    assert required_remote_files(project) == (
        f"{REMOTE_WORKPATH}/{DEFAULT_CONTAINER_ENV_FILE}",
        MOUNT_SOURCE,
        "/etc/worker.env",
    )
    empty = _project_with(EnvConfig(name=PRD_ENV))
    assert required_remote_files(empty) == ()


def test_required_remote_files_rejects_relative_env_file_without_workpath() -> None:
    env = EnvConfig(
        name=PRD_ENV,
        containers={"app": EnvContainerConfig(command=("app",))},
    )
    with pytest.raises(
        ConfigError,
        match=r"env\.prd\.workpath: required for relative container env_file",
    ):
        required_remote_files(_project_with(env))


def test_required_remote_files_validates_mount_sources() -> None:
    env = EnvConfig(
        name=PRD_ENV,
        workpath=REMOTE_WORKPATH,
        containers={
            "app": EnvContainerConfig(
                command=("app",),
                mounts=(ContainerMount("relative/path", MOUNT_TARGET),),
            )
        },
    )
    with pytest.raises(ValidationError, match="invalid container mount source"):
        required_remote_files(_project_with(env))


def test_preflight_remote_files_runs_checked_test_chain() -> None:
    env = EnvConfig(
        name=PRD_ENV,
        workpath=REMOTE_WORKPATH,
        containers={
            "app": EnvContainerConfig(
                command=("app",),
                mounts=(ContainerMount(MOUNT_SOURCE, MOUNT_TARGET),),
            )
        },
    )
    executor = SilentExecutor()
    connection = FakeConnection()
    preflight_remote_files(connection, _project_with(env), executor=executor)
    assert executor.calls == [
        (
            "remote",
            f"test -f {REMOTE_WORKPATH}/{DEFAULT_CONTAINER_ENV_FILE} "
            f"&& test -f {MOUNT_SOURCE}",
        )
    ]
    empty_executor = SilentExecutor()
    preflight_remote_files(
        FakeConnection(),
        _project_with(EnvConfig(name=PRD_ENV)),
        executor=empty_executor,
    )
    assert empty_executor.calls == []


def test_pipeline_preflights_remote_files_before_pull() -> None:
    env = EnvConfig(
        name=PRD_ENV,
        ssh=EnvSshConfig(host=SSH_HOST, user=SSH_USER),
        workpath=REMOTE_WORKPATH,
        containers={
            "app": EnvContainerConfig(
                command=("app",),
                mounts=(ContainerMount(MOUNT_SOURCE, MOUNT_TARGET),),
            )
        },
    )
    project = _project_with(
        env,
        delivery=ContainerDeliveryConfig(mode=DeliveryMode.REGISTRY, remote_pull=True),
    )
    image = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, None)
    executor = SilentExecutor()
    created: list[FakeConnection] = []

    def connect(_target: object) -> FakeConnection:
        created.append(FakeConnection())
        return created[-1]

    deploy_env(
        project,
        image,
        executor=executor,
        connect=connect,
        preflight_files=True,
    )
    assert len(created) == 1 and created[0].closed
    assert executor.calls[0] == (
        "local",
        ("docker", "push", image.full_name()),
    )
    remote_commands = [
        str(command) for kind, command in executor.calls if kind == "remote"
    ]
    assert remote_commands[:2] == [
        f"test -f {REMOTE_WORKPATH}/{DEFAULT_CONTAINER_ENV_FILE} "
        f"&& test -f {MOUNT_SOURCE}",
        f"docker pull --platform={DEFAULT_CONTAINER_PLATFORM} {image.full_name()}",
    ]


def test_pipeline_skips_remote_file_preflight_by_default() -> None:
    env = EnvConfig(
        name=PRD_ENV,
        ssh=EnvSshConfig(host=SSH_HOST, user=SSH_USER),
        workpath=REMOTE_WORKPATH,
        containers={
            "app": EnvContainerConfig(
                command=("app",),
                mounts=(ContainerMount(MOUNT_SOURCE, MOUNT_TARGET),),
            )
        },
    )
    project = _project_with(
        env,
        delivery=ContainerDeliveryConfig(mode=DeliveryMode.REGISTRY, remote_pull=True),
    )
    image = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, None)
    executor = SilentExecutor()
    deploy_env(
        project,
        image,
        executor=executor,
        connect=lambda _target: FakeConnection(),
    )
    assert all("test -f" not in str(command) for kind, command in executor.calls)


def test_pipeline_preflight_failure_closes_connection_before_pull() -> None:
    class _FailingPreflightExecutor(SilentExecutor):
        def remote(
            self,
            conn: object,
            command: str,
            *,
            timeout: object = 30.0,
            check: bool = True,
            quiet: bool = False,
            sudo: bool = False,
        ) -> RunResult:
            del conn, timeout, check, quiet, sudo
            self.calls.append(("remote", command))
            raise CommandError(command, 1)

    env = EnvConfig(
        name=PRD_ENV,
        ssh=EnvSshConfig(host=SSH_HOST, user=SSH_USER),
        workpath=REMOTE_WORKPATH,
        containers={"app": EnvContainerConfig(command=("app",))},
    )
    project = _project_with(
        env,
        delivery=ContainerDeliveryConfig(mode=DeliveryMode.REGISTRY, remote_pull=True),
    )
    image = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, None)
    executor = _FailingPreflightExecutor()
    connection = FakeConnection()
    with pytest.raises(CommandError):
        deploy_env(
            project,
            image,
            executor=executor,
            connect=lambda _target: connection,
            preflight_files=True,
        )
    assert connection.closed
    remote_commands = [command for kind, command in executor.calls if kind == "remote"]
    assert len(remote_commands) == 1
    assert str(remote_commands[0]).startswith("test -f ")


def test_default_container_name_templates_and_names() -> None:
    assert DEFAULT_CONTAINER_NAME_TEMPLATE == "{project}-{env}-{role}"
    assert (
        DEFAULT_REPLICA_CONTAINER_NAME_TEMPLATE == "{project}-{env}-{role}-{instance}"
    )
    single = _role_project(
        {ROLE_WEB: EnvContainerConfig(command=("web",))}, roles=(ROLE_WEB,)
    )
    assert single.container_names(ROLE_WEB) == (f"{IMAGE_NAME}-{DEV_ENV}-{ROLE_WEB}",)
    multi = _role_project(
        {"worker": EnvContainerConfig(command=("worker",), replicas=2)},
        roles=("worker",),
    )
    assert multi.container_names("worker") == (
        f"{IMAGE_NAME}-{DEV_ENV}-worker-1",
        f"{IMAGE_NAME}-{DEV_ENV}-worker-2",
    )
    assert multi.env.containers["worker"].name_template == ""


def test_container_name_template_placeholders_and_literal() -> None:
    project = _role_project(
        {
            "worker": EnvContainerConfig(
                command=("worker",),
                replicas=2,
                name_template="{env}_{role}_{instance}_{project}",
            ),
            ROLE_WEB: EnvContainerConfig(
                command=("web",), name_template="literal-name"
            ),
        },
        roles=("worker", ROLE_WEB),
    )
    assert project.container_names("worker") == (
        f"{DEV_ENV}_worker_1_{IMAGE_NAME}",
        f"{DEV_ENV}_worker_2_{IMAGE_NAME}",
    )
    assert project.container_names(ROLE_WEB) == ("literal-name",)
    single = _role_project(
        {
            ROLE_WEB: EnvContainerConfig(
                command=("web",), name_template="{project}-{instance}"
            )
        },
        roles=(ROLE_WEB,),
    )
    assert single.container_names(ROLE_WEB) == (f"{IMAGE_NAME}-1",)


@pytest.mark.parametrize(
    ("template", "replicas", "pattern"),
    [
        (
            "{project}-{env}-{role}",
            2,
            r"name_template: replicas require \{instance\}",
        ),
        ("literal-name", 2, r"name_template: replicas require \{instance\}"),
        ("{host_port}", 1, r"name_template: unknown placeholder: \{host_port\}"),
        ("{typo}", 1, r"name_template: unknown placeholder: \{typo\}"),
        ("{project", 1, r"name_template: invalid placeholder syntax"),
        ("{project}}", 1, r"name_template: invalid placeholder syntax"),
        ("bad name", 1, r"name_template: invalid container name"),
        ("-bad", 1, r"name_template: invalid container name"),
    ],
)
def test_container_name_template_rejects_invalid_templates(
    template: str, replicas: int, pattern: str
) -> None:
    project = _role_project(
        {
            ROLE_WEB: EnvContainerConfig(
                command=("web",), replicas=replicas, name_template=template
            )
        },
        roles=(ROLE_WEB,),
    )
    with pytest.raises(ConfigError, match=pattern):
        project.container_names(ROLE_WEB)


def test_validate_container_name_rejects_empty_and_invalid() -> None:
    assert validate_container_name("ok-name_1.2") == "ok-name_1.2"
    for bad in ("", "bad name", "-bad", "bad/name", "bad:name"):
        with pytest.raises(ValidationError, match="invalid container name"):
            validate_container_name(bad)


def test_container_names_validates_project_env_role_and_replicas() -> None:
    project = _role_project(
        {ROLE_WEB: EnvContainerConfig(command=("web",))}, roles=(ROLE_WEB,)
    )
    with pytest.raises(ConfigError, match=r"^name: required$"):
        replace(project, name="").container_names(ROLE_WEB)
    no_env_name = replace(project, env=replace(project.env, name=""))
    with pytest.raises(ConfigError, match=r"^env\.name: required$"):
        no_env_name.container_names(ROLE_WEB)
    other_role = _role_project(
        {ROLE_WEB: EnvContainerConfig(command=("web",))}, roles=("other",)
    )
    with pytest.raises(ConfigError, match=r"container\.roles: unknown role: web"):
        other_role.container_names(ROLE_WEB)
    with pytest.raises(ConfigError, match=r"container\.roles: unknown role: missing"):
        project.container_names("missing")
    allowed_missing = _role_project(
        {ROLE_WEB: EnvContainerConfig(command=("web",))},
        roles=(ROLE_WEB, "missing"),
    )
    with pytest.raises(ConfigError, match=r"env\.dev\.containers\.missing: required"):
        allowed_missing.container_names("missing")
    for replicas in (0, -1, True):
        bad = _role_project(
            {
                ROLE_WEB: EnvContainerConfig(
                    command=("web",), replicas=replicas  # type: ignore[arg-type]
                )
            },
            roles=(ROLE_WEB,),
        )
        with pytest.raises(
            ConfigError, match=r"containers\.web\.replicas: must be a positive integer"
        ):
            bad.container_names(ROLE_WEB)


def test_validate_container_roles_rejects_duplicate_names(tmp_path: Path) -> None:
    duplicate = _role_project(
        {
            ROLE_WEB: EnvContainerConfig(command=("web",), name_template="same"),
            ROLE_TASKS: EnvContainerConfig(command=("tasks",), name_template="same"),
        },
        roles=(ROLE_WEB, ROLE_TASKS),
    )
    with pytest.raises(
        ConfigError,
        match=(
            r"env\.dev\.containers\.tasks\.name_template: duplicate container "
            r"name: same \(already used by role web\)"
        ),
    ):
        validate_container_roles(duplicate)
    path = _write_config(
        tmp_path,
        f"""
name = "{IMAGE_NAME}"

[container]
roles = ["web", "tasks"]

[env.dev.containers.web]
command = ["web"]
name_template = "same"

[env.dev.containers.tasks]
command = ["tasks"]
name_template = "same"
""",
    )
    with pytest.raises(ConfigError, match="duplicate container name"):
        DeployConfig.from_toml(path, env=DEV_ENV)


def test_config_loads_name_template_from_base_and_env_override(
    tmp_path: Path,
) -> None:
    path = _write_config(
        tmp_path,
        f"""
name = "{IMAGE_NAME}"

[container]
roles = ["web", "worker"]

[env.base.containers.web]
command = ["web"]
name_template = "{{project}}-base-{{role}}"

[env.base.containers.worker]
command = ["worker"]
replicas = 2

[env.dev.containers.web]
name_template = "{{project}}-dev-{{role}}"
""",
    )
    project = DeployConfig.from_toml(path, env=DEV_ENV)
    assert project.env.containers["web"].name_template == "{project}-dev-{role}"
    assert project.container_names(ROLE_WEB) == (f"{IMAGE_NAME}-dev-web",)
    assert project.env.containers["worker"].name_template == ""
    assert project.container_names("worker") == (
        f"{IMAGE_NAME}-{DEV_ENV}-worker-1",
        f"{IMAGE_NAME}-{DEV_ENV}-worker-2",
    )


@pytest.mark.parametrize(
    ("snippet", "pattern"),
    [
        (
            'replicas = 2\nname_template = "{project}-{role}"',
            r"name_template: replicas require \{instance\}",
        ),
        (
            'name_template = "{host_port}"',
            r"name_template: unknown placeholder: \{host_port\}",
        ),
        (
            'name_template = "{project"',
            r"name_template: invalid placeholder syntax",
        ),
        (
            'name_template = "bad name"',
            r"name_template: invalid container name",
        ),
    ],
)
def test_config_rejects_invalid_name_template(
    tmp_path: Path, snippet: str, pattern: str
) -> None:
    path = _write_config(
        tmp_path,
        f"""
name = "{IMAGE_NAME}"

[container]
roles = ["web"]

[env.dev.containers.web]
command = ["web"]
{snippet}
""",
    )
    with pytest.raises(ConfigError, match=pattern):
        DeployConfig.from_toml(path, env=DEV_ENV)


def test_render_command_template_uses_container_name_template() -> None:
    containers = {
        ROLE_WEB: EnvContainerConfig(
            command=("web",), name_template="{project}-x-{role}"
        ),
        "worker": EnvContainerConfig(command=("worker",), replicas=2),
    }
    rendered = render_command_template(
        "docker exec {container:web} true",
        project=IMAGE_NAME,
        env=DEV_ENV,
        workpath="",
        image="custom/image:tag",
        containers=containers,
    )
    assert rendered == f"docker exec {IMAGE_NAME}-x-{ROLE_WEB} true"
    with pytest.raises(
        ConfigError,
        match=r"template\.container:worker: role resolves to multiple containers",
    ):
        render_command_template(
            "{container:worker}",
            project=IMAGE_NAME,
            env=DEV_ENV,
            workpath="",
            image="custom/image:tag",
            containers=containers,
        )


def test_pipeline_rejects_duplicate_selected_spec_names_before_side_effects() -> None:
    project = _role_project(
        {
            ROLE_WEB: EnvContainerConfig(command=("web",), name_template="same"),
            "manual": EnvContainerConfig(
                command=("manual",),
                name_template="same",
                deploy_by_default=False,
            ),
        },
        roles=(ROLE_WEB, "manual"),
    )
    image = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, None)
    executor = SilentExecutor()
    with pytest.raises(ConfigError, match="duplicate container name: same"):
        recreate_env_containers(
            project,
            image,
            executor=executor,
            conn=FakeConnection(),
            names=(ROLE_WEB, "manual"),
        )
    assert executor.calls == []
