"""Core configuration, execution, registry, pipeline and wheel tests."""

from __future__ import annotations

import inspect
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from deploy_kit.config import (
    BuildConfig,
    ContainerConfig,
    DeliveryConfig,
    DeployEnv,
    EnvConfig,
    ProjectConfig,
    RegistryConfig,
    WheelConfig,
    load_config,
    load_target_config,
    render_command_template,
)
from deploy_kit.docker import ImageRef
from deploy_kit.errors import CommandError, ConfigError, SshError
from deploy_kit.execution import CommandExecutor, redact_secrets
from deploy_kit.pipeline import deploy_env, recreate_env_containers
from deploy_kit.registry import prune_tags
from deploy_kit.ssh import RunResult
from deploy_kit.wheel import (
    UploadedWheel,
    build_wheel,
    deploy_remote_wheel,
    deploy_wheel,
    find_wheel,
    remote_version,
    upload_wheel,
)
from tests.fakes import RecordingSession

SECRET = "s3cr3t-value"
URI = f"postgresql://user:{SECRET}@db.example/app"
REGISTRY_HOST = "registry.example.com"
REGISTRY_NAMESPACE = "example"
IMAGE_NAME = "demo"
BASE_IMAGE = "python:3.15-alpine"
SSH_HOST = "host.example.com"
SSH_USER = "deploy"
WORKPATH = "~/app"
REMOTE_DIR = "/tmp/deploy"
PIP_TIMEOUT = 35.0
COMMAND_TIMEOUT = 45.0
UPLOAD_TIMEOUT = 600.0
BASE_ALIAS_HOST = "base-alias.example.com"
BASE_CANONICAL_HOST = "base-canonical.example.com"
STAGE_ALIAS_HOST = "stage-alias.example.com"
STAGE_CANONICAL_HOST = "stage-canonical.example.com"
BASE_REGISTRY_HOST = "base-registry.example.com"
STAGE_REGISTRY_HOST = "stage-registry.example.com"
BASE_REGISTRY_NAMESPACE = "base-ns"
STAGE_REGISTRY_NAMESPACE = "stage-ns"
BASE_REGISTRY_IMAGE = "base-img"
BASE_VENV = "/base/venv"
STAGE_VENV = "/stage/venv"
BASE_TMP = "/base/tmp"
WHEEL_NAME = "demo-1.2.0-py3-none-any.whl"
WHEEL_VERSION = "1.2.0"
CONTAINER_KEY = "web"
CONTAINER_NAME = "demo-dev-web"
LEGACY_WHEEL_DIST = "pyrouter"
STAGING_ONE = "one"
STAGING_TWO = "two"
STAGE_NAME = "prd"
DEV_STAGE = "dev"
DEPLOY_CONFIG_NAME = "deploy.toml"
OLD_WHEEL_VERSION = "0.9.0"
BUILD_ARGS_FILE = "pyproject.toml"
EXPECTED_DEPLOY_ENVS = ("local", "dev", "test", "uat", "prd")


def test_deploy_env_enum_exposes_standard_env_values() -> None:
    assert tuple(env.value for env in DeployEnv) == EXPECTED_DEPLOY_ENVS
    assert DeployEnv.DEV == "dev"
    assert DeployEnv("prd") is DeployEnv.PRD


def test_config_loads_selected_env_without_validating_other_env() -> None:
    with TemporaryDirectory() as directory:
        path = Path(directory) / DEPLOY_CONFIG_NAME
        path.write_text(
            f"""
[registry]
host = "{REGISTRY_HOST}"
namespace = "{REGISTRY_NAMESPACE}"
image = "{IMAGE_NAME}"

[build]
base_image = "{BASE_IMAGE}"
pull_base = "check"
pull_base_quiet = true

[env.base]
ssh_host = "{SSH_HOST}"
ssh_user = "{SSH_USER}"
workpath = "{WORKPATH}"
env_file = ".env"

[env.dev]
ssh_port = 22

[env.dev.containers.web]
command = ["web", "instance"]
publish = "127.0.0.1:8000:8000"

[env.dev.delivery]
mode = "registry"

[env.prd]
ssh_port = "broken"
""",
            encoding="utf-8",
        )
        project = load_config(path, env=DEV_STAGE)
        stage = project.env(DEV_STAGE)
        assert project.name == Path(directory).resolve().name
        assert stage.workpath == WORKPATH
        assert stage.containers[CONTAINER_KEY].command == ("web", "instance")
        assert stage.containers[CONTAINER_KEY].env_file == ".env"
        assert project.resolve_registry(DEV_STAGE).host == REGISTRY_HOST
        with pytest.raises(ConfigError, match="unknown env"):
            project.env("missing")
        with pytest.raises(ConfigError, match="env.prd"):
            load_config(path)


def test_config_alias_precedence_is_per_layer_then_env_overrides() -> None:
    with TemporaryDirectory() as directory:
        path = Path(directory) / DEPLOY_CONFIG_NAME
        path.write_text(
            f"""
[env.base]
deploy_ssh_host = "{BASE_ALIAS_HOST}"
ssh_host = "{BASE_CANONICAL_HOST}"
deploy_ssh_port = "2200"
deploy_env_file = ".env.base"
deploy_venv_path = "{BASE_VENV}"
deploy_tmp_dir = "{BASE_TMP}"

[env.base.registry]
host = "{BASE_REGISTRY_HOST}"
namespace = "{BASE_REGISTRY_NAMESPACE}"
image = "{BASE_REGISTRY_IMAGE}"

[env.base.wheel]
dist_name = "{IMAGE_NAME}"
remote_dir = "{REMOTE_DIR}"

[env.base.containers.web]
env_file = ".env.base"
publish = "127.0.0.1:8001:8000"

[env.dev]
deploy_ssh_host = "{STAGE_ALIAS_HOST}"
ssh_host = "{STAGE_CANONICAL_HOST}"
deploy_ssh_port = "2222"
cr_host_name = "ignored.example.com"
cr_name_space = "{STAGE_REGISTRY_NAMESPACE}"
deploy_venv_path = "{STAGE_VENV}"

[env.dev.registry]
host = "{STAGE_REGISTRY_HOST}"

[env.dev.containers.web]
env_file = false
publish = "127.0.0.1:8002:8000"
""",
            encoding="utf-8",
        )
        stage = load_config(path, env=DEV_STAGE).env(DEV_STAGE)
        assert stage.ssh_host == STAGE_CANONICAL_HOST
        assert stage.ssh_port == 2222
        assert stage.registry == RegistryConfig(
            STAGE_REGISTRY_HOST,
            STAGE_REGISTRY_NAMESPACE,
            BASE_REGISTRY_IMAGE,
        )
        assert stage.wheel is not None
        assert stage.wheel.venv_path == STAGE_VENV
        assert stage.wheel.tmp_dir == BASE_TMP
        assert stage.wheel.remote_dir == REMOTE_DIR
        container = stage.containers[CONTAINER_KEY]
        assert container.env_file is None
        assert container.publish == "127.0.0.1:8002:8000"


def test_config_port_legacy_strings_and_strict_invalid_values() -> None:
    with TemporaryDirectory() as directory:
        path = Path(directory) / DEPLOY_CONFIG_NAME
        path.write_text('[env.dev]\nssh_port = "2222"\n', encoding="utf-8")
        assert load_config(path, env=DEV_STAGE).env(DEV_STAGE).ssh_port == 2222
        for bad in ("-1", "+22", " 22", "", "22.0", "70000"):
            path.write_text(f'[env.dev]\nssh_port = "{bad}"\n', encoding="utf-8")
            with pytest.raises(ConfigError, match="ssh_port"):
                load_config(path, env=DEV_STAGE)
        for literal in ("false", "22.5"):
            path.write_text(f"[env.dev]\nssh_port = {literal}\n", encoding="utf-8")
            with pytest.raises(ConfigError, match="ssh_port"):
                load_config(path, env=DEV_STAGE)


def test_config_wheel_upload_timeout_requires_positive_number() -> None:
    with TemporaryDirectory() as directory:
        path = Path(directory) / DEPLOY_CONFIG_NAME
        path.write_text(
            f"""
[env.dev.wheel]
dist_name = "{IMAGE_NAME}"
remote_dir = "{REMOTE_DIR}"
upload_timeout = {UPLOAD_TIMEOUT}
""",
            encoding="utf-8",
        )
        stage = load_config(path, env=DEV_STAGE).env(DEV_STAGE)
        assert stage.wheel is not None
        assert stage.wheel.upload_timeout == UPLOAD_TIMEOUT
        for literal in ("0", "-1", "false", f'"{UPLOAD_TIMEOUT}"'):
            path.write_text(
                f"""
[env.dev.wheel]
dist_name = "{IMAGE_NAME}"
remote_dir = "{REMOTE_DIR}"
upload_timeout = {literal}
""",
                encoding="utf-8",
            )
            with pytest.raises(ConfigError, match="upload_timeout"):
                load_config(path, env=DEV_STAGE)


def test_config_registry_untagged_env_rejects_boolean_sentinel() -> None:
    with TemporaryDirectory() as directory:
        path = Path(directory) / DEPLOY_CONFIG_NAME
        path.write_text(
            f"""
[registry]
host = "{REGISTRY_HOST}"
namespace = "{REGISTRY_NAMESPACE}"
image = "{IMAGE_NAME}"
untagged_env = false
""",
            encoding="utf-8",
        )
        with pytest.raises(ConfigError, match="untagged_env"):
            load_config(path)
    registry = RegistryConfig(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, None)
    assert ImageRef.for_env(registry, STAGE_NAME).full_name().endswith(f":{STAGE_NAME}")


def test_config_secret_repr_and_error_do_not_leak_values() -> None:
    with TemporaryDirectory() as directory:
        path = Path(directory) / DEPLOY_CONFIG_NAME
        path.write_text(
            f"""
[env.dev]
ssh_host = "{SSH_HOST}"
ssh_user = "{SSH_USER}"
ssh_password = "{SECRET}"
""",
            encoding="utf-8",
        )
        project = load_config(path, env=DEV_STAGE)
        assert SECRET not in repr(project)
        path.write_text(f'[env.dev]\nssh_port = "{SECRET}"\n', encoding="utf-8")
        with pytest.raises(ConfigError) as caught:
            load_config(path, env=DEV_STAGE)
        assert SECRET not in str(caught.value)
        assert caught.value.__cause__ is None


def test_config_extra_table_and_template_rendering() -> None:
    with TemporaryDirectory() as directory:
        path = Path(directory) / DEPLOY_CONFIG_NAME
        path.write_text(
            f"""
[env.dev]
workpath = "{WORKPATH}"
[env.dev.containers.web]
name = "{CONTAINER_NAME}"
[db.dev]
secret = "project-owned"
""",
            encoding="utf-8",
        )
        project = load_config(path, env=DEV_STAGE, extra_tables=("db",))
        stage = project.env(DEV_STAGE)
        rendered = render_command_template(
            "cd {workpath} && ./run {image} {container:web} ${HOME}",
            project=project.name,
            env=DEV_STAGE,
            workpath=stage.workpath,
            image="r/ns/img:dev",
            containers=stage.containers,
        )
        assert rendered == 'cd "$HOME"/app && ./run r/ns/img:dev demo-dev-web ${HOME}'
        with pytest.raises(ConfigError, match="unknown placeholder"):
            render_command_template(
                "{typo}",
                project="p",
                env=DEV_STAGE,
                workpath="",
                image="i",
                containers={},
            )


def test_config_shared_empty_client_keys_disables_defaults() -> None:
    with TemporaryDirectory() as directory:
        path = Path(directory) / DEPLOY_CONFIG_NAME
        path.write_text(
            f"""
[env.dev]
ssh_host = "{SSH_HOST}"
ssh_user = "{SSH_USER}"
client_keys = []
""",
            encoding="utf-8",
        )
        stage = load_config(path, env=DEV_STAGE).env(DEV_STAGE)
        assert stage.client_keys == ()
        target = stage.to_ssh_target()
        assert target is not None and target.client_keys == ()


def test_load_target_config_preserves_legacy_relative_repo_and_pip_args() -> None:
    with TemporaryDirectory() as directory:
        path = Path(directory) / DEPLOY_CONFIG_NAME
        path.write_text(
            f"""
[ssh]
host = "{SSH_HOST}"
username = "root"
use_sudo = true
[deploy.py-router]
repo_dir = "../py-router"
dist_name = "{LEGACY_WHEEL_DIST}"
post_install_commands = ["pyrouter-admin install"]
force_reinstall = true
""",
            encoding="utf-8",
        )
        project = load_target_config(path, project="router", target="py-router")
        stage = project.env("py-router")
        assert stage.use_sudo is True
        assert stage.wheel is not None
        assert stage.wheel.repo_dir == (Path.cwd() / "../py-router").resolve()
        assert stage.wheel.pip_args == ("--break-system-packages",)
        assert stage.wheel.reinstall == "always"


def test_load_target_config_legacy_empty_keys_string_port_and_pip_override() -> None:
    with TemporaryDirectory() as directory:
        path = Path(directory) / DEPLOY_CONFIG_NAME
        path.write_text(
            f"""
[ssh]
host = "{SSH_HOST}"
username = "root"
port = "2222"
client_keys = []
[deploy.py-router]
dist_name = "{LEGACY_WHEEL_DIST}"
pip_args = ["--no-deps"]
""",
            encoding="utf-8",
        )
        stage = load_target_config(path, project="router", target="py-router").env(
            "py-router"
        )
        assert stage.client_keys is None
        target = stage.to_ssh_target()
        assert target is not None and target.port == 2222
        assert target.client_keys is None
        assert stage.wheel is not None
        assert stage.wheel.pip_args == ("--no-deps",)


class FakeSsh(RecordingSession):
    pass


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
    with pytest.raises(RuntimeError, match="does not exist"):
        prune_tags(
            registry,
            delete=("old",),
            protect=("missing",),
        )
    assert registry.deleted == []


def _wheel_config(
    *,
    reinstall: str = "same_version",
    uninstall_failure: str = "abort",
) -> WheelConfig:
    return WheelConfig(
        dist_name=IMAGE_NAME,
        remote_dir=REMOTE_DIR,
        reinstall=reinstall,
        uninstall_failure=uninstall_failure,
        pip_command=("python3", "-m", "pip"),
        pip_timeout=PIP_TIMEOUT,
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
    config = WheelConfig(
        dist_name=IMAGE_NAME,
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


def test_config_strict_types_unknown_keys_and_defaults() -> None:
    with TemporaryDirectory() as directory:
        path = Path(directory) / DEPLOY_CONFIG_NAME
        snippets = (
            ("[build]\nbase_image = 123\n", "base_image"),
            ("[env.dev]\nload_ssh_config = 1\n", "load_ssh_config"),
            ('[env.dev]\nuse_sudo = "false"\n', "use_sudo"),
            ('[env.dev]\nclient_keys = "key"\n', "client_keys"),
            (
                '[env.dev]\npost_deploy_commands = ["ok", 1]\n',
                "post_deploy_commands[1]",
            ),
            ('[env.dev.containers.web]\nlabels = "x"\n', "labels"),
            (
                f'[env.dev.wheel]\ndist_name = "{IMAGE_NAME}"\n'
                f'remote_dir = "{REMOTE_DIR}"\npip_timeout = false\n',
                "pip_timeout",
            ),
        )
        for content, expected in snippets:
            path.write_text(content, encoding="utf-8")
            with pytest.raises(ConfigError, match=re.escape(expected)):
                load_config(path, env=DEV_STAGE)
        path.write_text(
            f'[env.dev.containers.web]\nunknown = "{SECRET}"\n', encoding="utf-8"
        )
        with pytest.raises(ConfigError) as caught:
            load_config(path, env=DEV_STAGE)
        assert "unknown" in str(caught.value)
        assert SECRET not in str(caught.value)
        path.write_text("[env.dev]\n", encoding="utf-8")
        stage = load_config(path, env=DEV_STAGE).env(DEV_STAGE)
        assert stage.delivery == DeliveryConfig()
        assert stage.containers == {}
        assert stage.load_ssh_config is True


def test_wheel_public_signatures_follow_shared_primitives() -> None:
    upload_signature = inspect.signature(upload_wheel)
    deploy_signature = inspect.signature(deploy_wheel)
    assert "executor" in upload_signature.parameters
    assert "upload_timeout" not in upload_signature.parameters
    assert "executor" in deploy_signature.parameters
    assert "upload_timeout" not in deploy_signature.parameters


def test_remote_version_only_accepts_exact_not_installed_output(
    tmp_path: Path,
) -> None:
    config = WheelConfig(
        dist_name=IMAGE_NAME,
        remote_dir=REMOTE_DIR,
        pip_timeout=PIP_TIMEOUT,
    )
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


def _project_with(stage: EnvConfig) -> ProjectConfig:
    return ProjectConfig(
        IMAGE_NAME,
        RegistryConfig(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME),
        BuildConfig(BASE_IMAGE),
        {STAGE_NAME: stage},
    )


def test_pipeline_connects_lazily_only_after_successful_push() -> None:
    executor = SilentExecutor()
    stage = EnvConfig(
        name=STAGE_NAME,
        delivery=DeliveryConfig(mode="registry", remote_pull=False),
    )
    project = _project_with(stage)
    image = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, None)
    created: list[FakeConnection] = []

    def connect(_target: object) -> FakeConnection:
        connection = FakeConnection()
        created.append(connection)
        return connection

    deploy_env(
        project,
        STAGE_NAME,
        image,
        executor=executor,
        connect=connect,
    )
    assert created == []

    stage = EnvConfig(
        name=STAGE_NAME,
        ssh_host=SSH_HOST,
        ssh_user=SSH_USER,
        delivery=DeliveryConfig(mode="registry", remote_pull=True),
    )
    project = _project_with(stage)
    deploy_env(
        project,
        STAGE_NAME,
        image,
        executor=executor,
        connect=connect,
    )
    assert len(created) == 1 and created[0].closed
    assert (
        "remote",
        f"docker pull {REGISTRY_HOST}/{REGISTRY_NAMESPACE}/{IMAGE_NAME}",
    ) in executor.calls


def test_pipeline_validates_commands_before_push_or_connect() -> None:
    executor = SilentExecutor()
    stage = EnvConfig(
        name=STAGE_NAME,
        ssh_host=SSH_HOST,
        ssh_user=SSH_USER,
        delivery=DeliveryConfig(mode="registry", remote_pull=True),
        post_deploy_commands=("{missing}",),
    )
    image = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, None)
    created: list[FakeConnection] = []

    def connect(_target: object) -> FakeConnection:
        created.append(FakeConnection())
        return created[-1]

    with pytest.raises(ConfigError, match="unknown placeholder"):
        deploy_env(
            _project_with(stage),
            STAGE_NAME,
            image,
            executor=executor,
            connect=connect,
        )
    assert executor.calls == []
    assert created == []


def test_pipeline_push_failure_never_connects() -> None:
    executor = SilentExecutor()
    executor.fail_push = True
    stage = EnvConfig(
        name=STAGE_NAME,
        ssh_host=SSH_HOST,
        ssh_user=SSH_USER,
        delivery=DeliveryConfig(mode="registry", remote_pull=True),
        post_deploy_commands=("echo done",),
    )
    image = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, None)
    created: list[FakeConnection] = []

    def connect(_target: object) -> FakeConnection:
        created.append(FakeConnection())
        return created[-1]

    with pytest.raises(CommandError, match="push failed"):
        deploy_env(
            _project_with(stage),
            STAGE_NAME,
            image,
            executor=executor,
            connect=connect,
        )
    assert created == []


def test_recreate_env_containers_validates_all_before_stop() -> None:
    executor = SilentExecutor()
    connection = FakeConnection()
    stage = EnvConfig(
        name=STAGE_NAME,
        delivery=DeliveryConfig(mode="registry"),
        containers={
            "first": ContainerConfig(name=CONTAINER_NAME),
            "second": ContainerConfig(name=""),
        },
    )
    image = ImageRef(REGISTRY_HOST, REGISTRY_NAMESPACE, IMAGE_NAME, None)
    with pytest.raises(ConfigError, match="container.name"):
        recreate_env_containers(
            stage,
            image,
            executor=executor,
            conn=connection,
        )
    assert connection.runs == []
