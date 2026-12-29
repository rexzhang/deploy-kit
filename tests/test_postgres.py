"""Tests for PostgreSQL backup/restore helpers."""

import hashlib
import json
import re
import shlex
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlencode

import pytest

from deploy_kit import postgres as postgres_module
from deploy_kit.config import (
    DEFAULT_CONTAINER_ENV_FILE,
    DEFAULT_CONTAINER_NETWORK,
    DeploymentContext,
    PostgresConfigAbc,
)
from deploy_kit.errors import (
    CommandError,
    ConfigError,
    PostgresBackupError,
    RestoreOutcomeUnknownError,
    SshTimeoutError,
    ValidationError,
)
from deploy_kit.postgres import (
    BackupArchive,
    BackupToc,
    DatabaseCredentials,
    DatabaseIdentity,
    LoadedBackup,
    RestoreMode,
    RestorePreflight,
    _backup_dir_expr,
    _ensure_containers_stopped,
    _env_file_expr,
    _verify_restored_database,
    backup_dir_prelude,
    backup_dir_setup_prelude,
    backup_prune_cmd,
    download_remote_backup,
    load_remote_backup,
    parse_database_uri,
    parse_manifest,
    parse_toc,
    perform_restore,
    preflight_restore,
    psql_query_command,
    require_admin_database_uri,
    run_backup_container,
    run_restore_container,
    schema_fingerprint,
    upload_remote_backup,
    validate_backup_filename,
)
from deploy_kit.ssh import RunResult

APP_NAME = "demo"
ENV_NAME = "dev"
WORKPATH = "/srv/demo"
PG_IMAGE = "crp.rexzhang.com/library/postgres:latest-alpine"
NETWORK = "app-network"
DB_HOST = "db.example.com"
DB_PORT = 5432
DB_USER = "app"
DB_PASSWORD = "pw"
DB_NAME = "appdb"
RESTORE_TARGET_DB = "appdb_restore"
APPLICATION_CONTAINERS = ("demo-dev-web", "demo-dev-tasks")
MIGRATION_TABLE = "django_migrations"
BACKUP_FILENAME = "demo-dev-20261205-120000.dump"
ADMIN_DATABASE_URI = (
    f"postgresql://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
)
TARGET_HOST = "db.example.com"
TARGET_PORT = 5433
TARGET_USER = "u"
TARGET_PASSWORD = "p@x"
TARGET_PASSWORD_ENCODED = "p%40x"
TARGET_DB = "dbname"
TARGET_URI = (
    f"postgresql://{TARGET_USER}:{TARGET_PASSWORD_ENCODED}"
    f"@{TARGET_HOST}:{TARGET_PORT}/{TARGET_DB}?pool=true"
)
CLUSTER_ID = "1234"
DATABASE_OID = "16384"
SCHEMA = "public"
SERVER_ADDR = "10.0.0.1"
SERVER_PORT = "5432"
BACKUPS_DIR_NAME = "backups"
SCHEMA_HASH = "b" * 64
ARCHIVE_HASH = "a" * 64
ARCHIVE_BYTES = 321
ADMIN_USER = "admin"
ADMIN_PASSWORD = "admin-secret"
APP_PASSWORD = "app-secret"
SECRET_PARAM_VALUE = "hidden-query-value"
UNKNOWN_QUERY_PARAM = "statement_timeout"
PARAM_OPTIONS = "-c search_path=demo"
QUERY_URI = (
    f"postgresql://{TARGET_USER}:{TARGET_PASSWORD_ENCODED}"
    f"@{TARGET_HOST}:{TARGET_PORT}/{TARGET_DB}"
    "?sslmode=require&options=-c%20search_path%3Ddemo"
    "&conn_max_age=60&conn_health_checks=true&pool=true"
)
UNKNOWN_QUERY_URI = (
    f"postgresql://{TARGET_USER}:{TARGET_PASSWORD_ENCODED}"
    f"@{TARGET_HOST}:{TARGET_PORT}/{TARGET_DB}"
    f"?{UNKNOWN_QUERY_PARAM}={SECRET_PARAM_VALUE}"
)
CUSTOM_BACKUP_PATH = "/srv/custom-backups/pg"
SCHEMA_PAYLOAD_A = '{"relations":[],"functions":[{"body":"x"}]}'
SCHEMA_PAYLOAD_B = '{"functions":[{"body":"x"}],"relations":[]}'
RESTORE_DATABASE_OID = "16385"
MANIFEST_SHA256 = "m" * 64
INVALID_RESTORE_MODE = "invalid"
BAD_MANIFEST_TEXT = "not-a-backup-manifest"
SSH_TIMEOUT_SECONDS = 30.0
PREFLIGHT_STAGED_FINGERPRINT = (
    "b750b7badbe04bcbbcbc8bc5fc3f1ef706f9b1c0e25eab7148ba3813d8d4db3e"
)
PREFLIGHT_IN_PLACE_FINGERPRINT = (
    "7bce643b5d70f461987f637850f55cb2a0f214bb4860db9d028aae87e1951510"
)
PREFLIGHT_FRESH_TARGET_FINGERPRINT = (
    "dea906154045880139cf23c84a5865bcb3b5dff6f020ae0aa7136a4c2309aa35"
)
EXTRA_LIBPQ_PARAMS = {
    "ssl_min_protocol_version": "TLSv1.2",
    "ssl_max_protocol_version": "TLSv1.3",
    "sslsni": "1",
    "sslcertmode": "require",
    "requirepeer": "postgres",
    "min_protocol_version": "3.0",
    "max_protocol_version": "3.2",
    "sslpassword": SECRET_PARAM_VALUE,
}


def _context(**overrides: object) -> PostgresConfigAbc:
    values: dict[str, object] = {
        "image": PG_IMAGE,
        "admin_database_uri": ADMIN_DATABASE_URI,
        "restore_target_db": RESTORE_TARGET_DB,
    }
    values.update(overrides)
    return PostgresConfigAbc(**values)  # type: ignore[arg-type]


def _deployment(**overrides: object) -> DeploymentContext:
    values: dict[str, object] = {
        "app_name": APP_NAME,
        "env_name": ENV_NAME,
        "workpath": WORKPATH,
        "network": NETWORK,
        "env_file": DEFAULT_CONTAINER_ENV_FILE,
        "application_containers": APPLICATION_CONTAINERS,
    }
    values.update(overrides)
    return DeploymentContext(**values)  # type: ignore[arg-type]


DEFAULT_DEPLOYMENT = _deployment()


def test_parse_database_uri() -> None:
    assert parse_database_uri(TARGET_URI) == DatabaseCredentials(
        TARGET_HOST, TARGET_PORT, TARGET_USER, TARGET_PASSWORD, TARGET_DB
    )
    with pytest.raises(ValidationError, match="invalid DATABASE_URI"):
        parse_database_uri("sqlite://db.sqlite3")


def test_deployment_context_and_container_name() -> None:
    deployment = _deployment()
    assert deployment.container_name("backup") == f"{APP_NAME}-{ENV_NAME}-backup"
    with pytest.raises(PostgresBackupError, match="application_containers"):
        _ensure_containers_stopped(
            object(), _deployment(application_containers=()), executor=object()
        )
    with pytest.raises(ConfigError, match=r"postgres\.admin_database_uri"):
        require_admin_database_uri(_context(admin_database_uri=""))


def test_postgres_and_deployment_config_use_shared_defaults() -> None:
    config = PostgresConfigAbc(
        image=PG_IMAGE,
        admin_database_uri=ADMIN_DATABASE_URI,
    )
    deployment = DeploymentContext(
        app_name=APP_NAME,
        env_name=ENV_NAME,
        workpath=WORKPATH,
    )
    assert config.migration_table == MIGRATION_TABLE
    assert config.keep_days == 10
    assert config.restore_target_db == ""
    assert deployment.network == DEFAULT_CONTAINER_NETWORK
    assert deployment.env_file == DEFAULT_CONTAINER_ENV_FILE
    assert deployment.backups_path == ""
    assert deployment.backups_dir_name == BACKUPS_DIR_NAME


def test_backup_dir_prelude_uses_configured_path() -> None:
    custom = _deployment(backups_path=CUSTOM_BACKUP_PATH)
    assert f"backup_dir={CUSTOM_BACKUP_PATH}" in backup_dir_prelude(custom)
    relative = _deployment(backups_path="snapshots/pg")
    assert 'backup_dir="$work"/snapshots/pg' in backup_dir_prelude(relative)
    default = _deployment()
    assert f'backup_dir="$work"/{BACKUPS_DIR_NAME}' in backup_dir_prelude(default)
    assert 'mkdir -p "$backup_dir"' not in backup_dir_prelude(default)
    assert 'cd "$work"' not in backup_dir_prelude(default)


def test_backup_dir_setup_prelude_creates_directory_and_chdirs() -> None:
    deployment = _deployment(backups_path=CUSTOM_BACKUP_PATH)
    prelude = backup_dir_setup_prelude(deployment)
    assert prelude.startswith(backup_dir_prelude(deployment))
    assert prelude.endswith('mkdir -p "$backup_dir"\ncd "$work"\n')
    assert deployment.backup_host_path == CUSTOM_BACKUP_PATH


def test_psql_query_command_uses_context() -> None:
    ctx = _context()
    deployment = _deployment()
    creds = DatabaseCredentials(DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME)
    command = psql_query_command(ctx, deployment, creds, "SELECT 1")
    assert f"--name {APP_NAME}-{ENV_NAME}-psql" in command
    assert f"PGPASSWORD={DB_PASSWORD}" in command
    assert PG_IMAGE in command
    assert "SELECT 1" in command


def test_psql_query_command_uses_explicit_empty_deployment() -> None:
    ctx = _context()
    deployment = _deployment(
        application_containers=(),
        env_file="",
        network="",
    )
    creds = DatabaseCredentials(DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME)
    command = psql_query_command(ctx, deployment, creds, "SELECT 1")
    assert f"--name {APP_NAME}-{ENV_NAME}-psql" in command
    tokens = shlex.split(command)
    assert tokens[tokens.index("--network") + 1] == ""


def test_backup_prune_cmd_targets_env_pattern() -> None:
    ctx = _context(keep_days=30)
    deployment = _deployment()
    command = backup_prune_cmd(ctx, deployment)
    assert f"-name '{APP_NAME}-{ENV_NAME}-*.dump'" in command
    assert "-mtime +30" in command
    assert "-maxdepth 1" in command
    assert '"$f.manifest"' in command
    assert f"-name '{APP_NAME}-{ENV_NAME}-*.dump.manifest'" in command
    assert f'backup_dir="$work"/{BACKUPS_DIR_NAME}' in command
    assert 'find "$backup_dir"' in command


def test_backup_prune_cmd_quotes_backups_dir_name() -> None:
    ctx = _context()
    deployment = _deployment(backups_dir_name="db backups")
    command = backup_prune_cmd(ctx, deployment)
    assert "backup_dir=\"$work\"/'db backups'" in command
    assert 'find "$backup_dir"' in command


def test_validate_backup_filename() -> None:
    assert validate_backup_filename(BACKUP_FILENAME) == BACKUP_FILENAME
    for bad in ("", "../x", "a/b", ".hidden", "bad name", "a;b", "-lead"):
        with pytest.raises(ValidationError, match="invalid backup filename"):
            validate_backup_filename(bad)


def test_database_identity_tuple_order() -> None:
    identity = DatabaseIdentity(
        CLUSTER_ID, DATABASE_OID, DB_NAME, SCHEMA, SERVER_ADDR, SERVER_PORT
    )
    assert identity.as_tuple() == (
        CLUSTER_ID,
        DATABASE_OID,
        DB_NAME,
        SCHEMA,
        SERVER_ADDR,
        SERVER_PORT,
    )


def test_parse_manifest_and_toc() -> None:
    manifest_text = "\n".join(
        [
            "ESI-DB-BACKUP-MANIFEST\tv1",
            f"STAGE\t{ENV_NAME}",
            f"TARGET\t{CLUSTER_ID}\t{DATABASE_OID}\t{DB_NAME}\t{SCHEMA}\t{SERVER_ADDR}\t{SERVER_PORT}",
            f"ARCHIVE\t{'a' * 64}\t123\t{BACKUP_FILENAME}",
            "MIGRATION\tapp\t0001_initial",
            f"TABLE\t{MIGRATION_TABLE}\t1",
            "TABLE\tt1\t2",
        ]
    )
    manifest = parse_manifest(manifest_text, migration_table=MIGRATION_TABLE)
    assert manifest.env == ENV_NAME
    assert manifest.target == DatabaseIdentity(
        CLUSTER_ID, DATABASE_OID, DB_NAME, SCHEMA, SERVER_ADDR, SERVER_PORT
    )
    assert manifest.archive == BackupArchive(BACKUP_FILENAME, "a" * 64, 123)
    assert manifest.tables == {MIGRATION_TABLE: 1, "t1": 2}
    assert manifest.migrations == (("app", "0001_initial"),)
    toc = "\n".join(
        [
            "219; 1259 16384 TABLE public t1 postgres",
            "220; 1259 16387 VIEW public v1 postgres",
            "3484; 0 16384 TABLE DATA public t1 postgres",
            "221; 1259 16391 SEQUENCE public s1 postgres",
            "222; 1259 16392 MATERIALIZED VIEW public mv1 postgres",
            "3494; 0 0 MATERIALIZED VIEW DATA public mv1 postgres",
            "3495; 0 0 SEQUENCE SET public s1 postgres",
            "3496; 0 0 SEQUENCE OWNED BY public s1 postgres",
            "224; 1255 16398 FUNCTION public f1() postgres",
        ]
    )
    parsed_toc = parse_toc(toc)
    assert isinstance(parsed_toc, BackupToc)
    assert parsed_toc.tables == {"t1"}
    assert parsed_toc.schemas == {SCHEMA}
    assert parsed_toc.objects == {
        ("view", SCHEMA, "v1"),
        ("sequence", SCHEMA, "s1"),
        ("matview", SCHEMA, "mv1"),
    }
    assert parsed_toc.functions == {(SCHEMA, "f1")}
    with pytest.raises(ValidationError, match="duplicate"):
        parse_manifest(
            manifest_text + "\nTABLE\tt1\t2", migration_table=MIGRATION_TABLE
        )
    with pytest.raises(ValidationError, match=MIGRATION_TABLE):
        parse_manifest(
            "\n".join(manifest_text.splitlines()[:5]),
            migration_table=MIGRATION_TABLE,
        )


def test_parse_v2_manifest_requires_schema_digest() -> None:
    v2 = "\n".join(
        [
            "ESI-DB-BACKUP-MANIFEST\tv2",
            f"STAGE\t{ENV_NAME}",
            f"SCHEMA\t{'b' * 64}",
            f"TARGET\t{CLUSTER_ID}\t{DATABASE_OID}\t{DB_NAME}\t{SCHEMA}\t{SERVER_ADDR}\t{SERVER_PORT}",
            f"ARCHIVE\t{'a' * 64}\t123\t{BACKUP_FILENAME}",
            "MIGRATION\tapp\t0001_initial",
            f"TABLE\t{MIGRATION_TABLE}\t1",
        ]
    )
    parsed = parse_manifest(v2, migration_table=MIGRATION_TABLE)
    assert parsed.schema_sha256 == "b" * 64
    with pytest.raises(ValidationError, match="missing required"):
        parse_manifest(
            v2.replace(f"SCHEMA\t{'b' * 64}\n", ""), migration_table=MIGRATION_TABLE
        )


def test_context_supports_explicit_env_and_backup_paths() -> None:
    deployment = _deployment(
        env_file="/etc/bmp/app.env", backups_path="/srv/backups/pg"
    )
    assert _env_file_expr(deployment) == "/etc/bmp/app.env"
    assert _backup_dir_expr(deployment) == "/srv/backups/pg"
    relative = _deployment(env_file="config/app.env", backups_path="snapshots/pg")
    assert _env_file_expr(relative) == '"$work"/config/app.env'
    assert _backup_dir_expr(relative) == '"$work"/snapshots/pg'


class RecordingRemoteExecutor:
    def __init__(self, outcomes: list[object] | None = None) -> None:
        self.commands: list[str] = []
        self.outcomes = list(outcomes or [])

    def remote_output(
        self,
        conn: object,
        command: str,
        *,
        timeout: float | None = 60.0,
        sudo: bool = False,
    ) -> str:
        del conn, timeout, sudo
        self.commands.append(command)
        outcome = self.outcomes.pop(0) if self.outcomes else ""
        if isinstance(outcome, BaseException):
            raise outcome
        return str(outcome)


def _v2_manifest() -> tuple[object, str]:
    text = "\n".join(
        [
            "ESI-DB-BACKUP-MANIFEST\tv2",
            f"STAGE\t{ENV_NAME}",
            f"SCHEMA\t{SCHEMA_HASH}",
            f"TARGET\t{CLUSTER_ID}\t{DATABASE_OID}\t{DB_NAME}\t{SCHEMA}\t{SERVER_ADDR}\t{SERVER_PORT}",
            f"ARCHIVE\t{ARCHIVE_HASH}\t{ARCHIVE_BYTES}\t{BACKUP_FILENAME}",
            "MIGRATION\tapp\t0001_initial",
            f"TABLE\t{MIGRATION_TABLE}\t1",
            "TABLE\tt1\t2",
        ]
    )
    return parse_manifest(text, migration_table=MIGRATION_TABLE), text


def _preflight(manifest: object) -> RestorePreflight:
    admin = DatabaseCredentials(DB_HOST, DB_PORT, ADMIN_USER, ADMIN_PASSWORD, DB_NAME)
    identity = DatabaseIdentity(
        CLUSTER_ID, DATABASE_OID, DB_NAME, SCHEMA, SERVER_ADDR, SERVER_PORT
    )
    return RestorePreflight(
        mode=RestoreMode.STAGED,
        filename=BACKUP_FILENAME,
        manifest=manifest,  # type: ignore[arg-type]
        manifest_sha256="c" * 64,
        target_identity=identity,
        target_credentials=replace(admin, dbname=RESTORE_TARGET_DB),
        target_database=RESTORE_TARGET_DB,
        live_tables={},
        live_migrations=(),
        fingerprint="f" * 64,
        live_schema_sha256=None,
    )


def test_parse_database_uri_preserves_libpq_and_ignores_django_options() -> None:
    creds = parse_database_uri(QUERY_URI)
    assert creds.host == TARGET_HOST
    assert creds.port == TARGET_PORT
    assert creds.user == TARGET_USER
    assert creds.password == TARGET_PASSWORD
    assert creds.dbname == TARGET_DB
    assert creds.libpq_params == (
        ("sslmode", "require"),
        ("options", PARAM_OPTIONS),
    )
    rendered = repr(creds)
    assert TARGET_PASSWORD not in rendered
    assert ADMIN_PASSWORD not in rendered
    assert PARAM_OPTIONS not in rendered
    command = psql_query_command(_context(), DEFAULT_DEPLOYMENT, creds, "SELECT 1")
    tokens = shlex.split(command)
    conninfo = tokens[tokens.index("-d") + 1]
    assert "sslmode='require'" in conninfo
    assert f"options='{PARAM_OPTIONS}'" in conninfo
    assert "conn_max_age" not in conninfo
    assert "pool=true" not in conninfo


def test_parse_database_uri_accepts_current_libpq_parameter_names() -> None:
    uri = (
        f"postgresql://{TARGET_USER}:{TARGET_PASSWORD_ENCODED}"
        f"@{TARGET_HOST}:{TARGET_PORT}/{TARGET_DB}?{urlencode(EXTRA_LIBPQ_PARAMS)}"
    )
    creds = parse_database_uri(uri)
    assert creds.libpq_params == tuple(EXTRA_LIBPQ_PARAMS.items())
    assert SECRET_PARAM_VALUE not in repr(creds)
    command = psql_query_command(_context(), DEFAULT_DEPLOYMENT, creds, "SELECT 1")
    tokens = shlex.split(command)
    conninfo = tokens[tokens.index("-d") + 1]
    assert "ssl_min_protocol_version='TLSv1.2'" in conninfo
    assert "ssl_max_protocol_version='TLSv1.3'" in conninfo


def test_parse_database_uri_rejects_unknown_query_parameter_without_value() -> None:
    with pytest.raises(ValidationError) as caught:
        parse_database_uri(UNKNOWN_QUERY_URI)
    message = str(caught.value)
    assert UNKNOWN_QUERY_PARAM in message
    assert SECRET_PARAM_VALUE not in message


def test_postgres_config_hides_admin_uri_from_repr() -> None:
    rendered = repr(_context())
    assert ADMIN_DATABASE_URI not in rendered
    assert DB_PASSWORD not in rendered


def test_load_remote_backup_mounts_configured_backup_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _context()
    deployment = _deployment(backups_path=CUSTOM_BACKUP_PATH)
    manifest, manifest_text = _v2_manifest()
    toc = "\n".join(
        [
            f"1; 1259 1 TABLE {SCHEMA} t1 postgres",
            f"2; 0 0 TABLE DATA {SCHEMA} t1 postgres",
            f"3; 1259 2 TABLE {SCHEMA} {MIGRATION_TABLE} postgres",
            f"4; 0 0 TABLE DATA {SCHEMA} {MIGRATION_TABLE} postgres",
        ]
    )
    executor = RecordingRemoteExecutor(
        [manifest_text, f"{ARCHIVE_HASH} {ARCHIVE_BYTES}", toc]
    )
    loaded = load_remote_backup(
        object(),  # type: ignore[arg-type]
        ctx,
        deployment,
        BACKUP_FILENAME,
        executor=executor,  # type: ignore[arg-type]
    )
    assert loaded.manifest == manifest
    assert (
        loaded.manifest_sha256
        == hashlib.sha256(manifest_text.encode("utf-8")).hexdigest()
    )
    assert loaded.manifest_text == manifest_text
    assert loaded.toc == BackupToc(
        frozenset({"t1", MIGRATION_TABLE}),
        frozenset({SCHEMA}),
        frozenset(),
        frozenset(),
    )
    assert len(executor.commands) == 3
    toc_command = executor.commands[2]
    assert f"backup_dir={CUSTOM_BACKUP_PATH}" in toc_command
    assert '-v "$backup_dir:/backups:ro"' in toc_command
    assert f"{BACKUPS_DIR_NAME}:/backups" not in toc_command


def test_preflight_rejects_live_row_count_difference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _context()
    deployment = _deployment(backups_path=CUSTOM_BACKUP_PATH)
    manifest, text = _v2_manifest()
    admin = DatabaseCredentials(DB_HOST, DB_PORT, ADMIN_USER, ADMIN_PASSWORD, DB_NAME)
    app = DatabaseCredentials(DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME)
    identity = DatabaseIdentity(
        CLUSTER_ID, DATABASE_OID, DB_NAME, SCHEMA, SERVER_ADDR, SERVER_PORT
    )
    monkeypatch.setattr(
        postgres_module,
        "load_remote_backup",
        lambda *_args, **_kwargs: LoadedBackup(
            manifest=manifest,  # type: ignore[arg-type]
            manifest_sha256="m" * 64,
            manifest_text=text,
            toc=BackupToc(
                tables=frozenset(manifest.tables),  # type: ignore[attr-defined]
                schemas=frozenset(),
                objects=frozenset(),
                functions=frozenset(),
            ),
        ),
    )
    monkeypatch.setattr(
        postgres_module, "require_admin_database_uri", lambda _ctx: admin
    )
    monkeypatch.setattr(
        postgres_module,
        "_fetch_database_credentials",
        lambda *_args, **_kwargs: app,
    )
    monkeypatch.setattr(
        postgres_module,
        "_verify_application_database_identity",
        lambda *_args, **_kwargs: identity,
    )
    monkeypatch.setattr(
        postgres_module, "_ensure_containers_stopped", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        postgres_module, "schema_fingerprint", lambda *_args, **_kwargs: SCHEMA_HASH
    )
    monkeypatch.setattr(
        postgres_module,
        "_fetch_database_metadata",
        lambda *_args, **_kwargs: (
            {MIGRATION_TABLE: 1, "t1": 99},
            (("app", "0001_initial"),),
        ),
    )
    with pytest.raises(PostgresBackupError, match="row counts"):
        preflight_restore(
            object(),  # type: ignore[arg-type]
            ctx,
            deployment,
            BACKUP_FILENAME,
            mode=RestoreMode.IN_PLACE,
            executor=object(),  # type: ignore[arg-type]
        )


def test_perform_restore_rejects_state_change_before_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _context()
    manifest, _ = _v2_manifest()
    preflight = _preflight(manifest)
    changed = replace(preflight, fingerprint="e" * 64)
    monkeypatch.setattr(
        postgres_module, "preflight_restore", lambda *_args, **_kwargs: changed
    )
    executor = RecordingRemoteExecutor()
    with pytest.raises(PostgresBackupError, match="before write"):
        perform_restore(
            object(),  # type: ignore[arg-type]
            ctx,
            DEFAULT_DEPLOYMENT,
            preflight,
            executor=executor,  # type: ignore[arg-type]
        )
    assert executor.commands == []


def test_perform_restore_preparation_failure_is_not_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _context()
    manifest, _ = _v2_manifest()
    preflight = _preflight(manifest)
    monkeypatch.setattr(
        postgres_module, "preflight_restore", lambda *_args, **_kwargs: preflight
    )
    executor = RecordingRemoteExecutor([CommandError("restore", 21, detail="prep")])
    with pytest.raises(PostgresBackupError, match="preparation failed"):
        perform_restore(
            object(),  # type: ignore[arg-type]
            ctx,
            DEFAULT_DEPLOYMENT,
            preflight,
            executor=executor,  # type: ignore[arg-type]
        )
    assert len(executor.commands) == 1


def test_perform_restore_unknown_result_preserves_safe_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _context()
    manifest, _ = _v2_manifest()
    preflight = _preflight(manifest)
    monkeypatch.setattr(
        postgres_module, "preflight_restore", lambda *_args, **_kwargs: preflight
    )
    for error, error_type in (
        (CommandError("restore", 20, detail=SECRET_PARAM_VALUE), CommandError),
        (SshTimeoutError(30.0), SshTimeoutError),
    ):
        executor = RecordingRemoteExecutor([error])
        with pytest.raises(RestoreOutcomeUnknownError) as caught:
            perform_restore(
                object(),  # type: ignore[arg-type]
                ctx,
                DEFAULT_DEPLOYMENT,
                preflight,
                executor=executor,  # type: ignore[arg-type]
            )
        assert caught.value.operation == "restore"
        assert caught.value.archive == BACKUP_FILENAME
        assert caught.value.original_error_type is error_type
        assert caught.value.protected_backup == BACKUP_FILENAME
        message = str(caught.value)
        assert BACKUP_FILENAME in message and "protected backup kept" in message
        assert SECRET_PARAM_VALUE not in message
        assert ADMIN_PASSWORD not in message
        assert len(executor.commands) == 1


def test_perform_restore_post_verification_failure_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _context()
    manifest, _ = _v2_manifest()
    preflight = _preflight(manifest)
    monkeypatch.setattr(
        postgres_module, "preflight_restore", lambda *_args, **_kwargs: preflight
    )

    def fail_verification(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError(SECRET_PARAM_VALUE)

    monkeypatch.setattr(postgres_module, "_verify_restored_database", fail_verification)
    executor = RecordingRemoteExecutor([""])
    with pytest.raises(RestoreOutcomeUnknownError) as caught:
        perform_restore(
            object(),  # type: ignore[arg-type]
            ctx,
            DEFAULT_DEPLOYMENT,
            preflight,
            executor=executor,  # type: ignore[arg-type]
        )
    assert caught.value.original_error_type is RuntimeError
    assert "post-verification failed" in str(caught.value)
    assert SECRET_PARAM_VALUE not in str(caught.value)
    assert len(executor.commands) == 1


def test_restored_database_verification_checks_full_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _context()
    manifest, _ = _v2_manifest()
    preflight = _preflight(manifest)
    calls: list[str] = []
    identity = DatabaseIdentity(
        CLUSTER_ID, DATABASE_OID, RESTORE_TARGET_DB, SCHEMA, SERVER_ADDR, SERVER_PORT
    )
    monkeypatch.setattr(
        postgres_module, "_query_identity", lambda *_args, **_kwargs: identity
    )
    monkeypatch.setattr(
        postgres_module,
        "_ensure_containers_stopped",
        lambda *_args, **_kwargs: calls.append("stopped"),
    )
    monkeypatch.setattr(
        postgres_module, "schema_fingerprint", lambda *_args, **_kwargs: SCHEMA_HASH
    )
    monkeypatch.setattr(
        postgres_module,
        "_fetch_database_metadata",
        lambda *_args, **_kwargs: (
            {MIGRATION_TABLE: 1, "t1": 2},
            (("app", "0001_initial"),),
        ),
    )
    with pytest.raises(PostgresBackupError, match="identity"):
        _verify_restored_database(
            object(),  # type: ignore[arg-type]
            ctx,
            DEFAULT_DEPLOYMENT,
            preflight,
            executor=object(),  # type: ignore[arg-type]
        )
    assert calls == []

    matching = replace(preflight, target_identity=identity)
    _verify_restored_database(
        object(),  # type: ignore[arg-type]
        ctx,
        DEFAULT_DEPLOYMENT,
        matching,
        executor=object(),  # type: ignore[arg-type]
    )
    assert calls == ["stopped"]


def test_backup_protection_can_skip_retention_pruning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _context()
    deployment = _deployment(backups_path=CUSTOM_BACKUP_PATH)
    admin = DatabaseCredentials(DB_HOST, DB_PORT, ADMIN_USER, ADMIN_PASSWORD, DB_NAME)
    app = DatabaseCredentials(DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME)
    identity = DatabaseIdentity(
        CLUSTER_ID, DATABASE_OID, DB_NAME, SCHEMA, SERVER_ADDR, SERVER_PORT
    )
    monkeypatch.setattr(
        postgres_module, "require_admin_database_uri", lambda _ctx: admin
    )
    monkeypatch.setattr(
        postgres_module,
        "_fetch_database_credentials",
        lambda *_args, **_kwargs: app,
    )
    monkeypatch.setattr(
        postgres_module,
        "_verify_application_database_identity",
        lambda *_args, **_kwargs: identity,
    )
    monkeypatch.setattr(
        postgres_module, "schema_fingerprint", lambda *_args, **_kwargs: SCHEMA_HASH
    )
    protected = RecordingRemoteExecutor()
    run_backup_container(
        object(),  # type: ignore[arg-type]
        ctx,
        deployment,
        executor=protected,  # type: ignore[arg-type]
        prune=False,
    )
    assert len(protected.commands) == 1
    pruned = RecordingRemoteExecutor()
    run_backup_container(
        object(),  # type: ignore[arg-type]
        ctx,
        deployment,
        executor=pruned,  # type: ignore[arg-type]
        prune=True,
    )
    assert len(pruned.commands) == 2
    assert pruned.commands[1] == backup_prune_cmd(ctx, deployment)


def test_schema_fingerprint_hashes_canonical_object_definitions() -> None:
    creds = DatabaseCredentials(DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME)
    executor = RecordingRemoteExecutor([SCHEMA_PAYLOAD_A, SCHEMA_PAYLOAD_B])
    first = schema_fingerprint(
        object(),
        _context(),
        DEFAULT_DEPLOYMENT,
        creds,
        executor=executor,
    )
    second = schema_fingerprint(
        object(),
        _context(),
        DEFAULT_DEPLOYMENT,
        creds,
        executor=executor,
    )
    assert first == second
    assert len(first) == 64
    for section in ("relations", "sequences", "functions", "types"):
        assert f"'{section}'" in postgres_module._SCHEMA_SQL


def test_fetch_fresh_target_objects_parses_and_rejects_invalid_output() -> None:
    object_rows = ["relation:public.widgets", "function:public.add_one"]
    valid_output = json.dumps(list(reversed(object_rows)))

    class FakeExecutor:
        def __init__(self, output: str) -> None:
            self.output = output
            self.commands: list[str] = []

        def remote_output(self, _conn: object, command: str, *, timeout: float) -> str:
            del timeout
            self.commands.append(command)
            return self.output

    creds = DatabaseCredentials(DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME)
    executor = FakeExecutor(valid_output)
    assert postgres_module._fetch_fresh_target_objects(
        object(),  # type: ignore[arg-type]
        _context(),
        DEFAULT_DEPLOYMENT,
        creds,
        executor=executor,  # type: ignore[arg-type]
    ) == sorted(object_rows)
    assert len(executor.commands) == 1
    for bad_output in ("", "not json", "{}", "[1]"):
        with pytest.raises(PostgresBackupError, match="fresh-target schema object"):
            postgres_module._fetch_fresh_target_objects(
                object(),  # type: ignore[arg-type]
                _context(),
                DEFAULT_DEPLOYMENT,
                creds,
                executor=FakeExecutor(bad_output),  # type: ignore[arg-type]
            )


def test_perform_restore_rejects_changed_fresh_target_before_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _context()
    manifest, _ = _v2_manifest()
    preflight = replace(
        _preflight(manifest),
        mode=RestoreMode.FRESH_TARGET,
        fingerprint="a" * 64,
    )
    changed = replace(preflight, fingerprint="b" * 64)
    monkeypatch.setattr(
        postgres_module, "preflight_restore", lambda *_args, **_kwargs: changed
    )
    executor = RecordingRemoteExecutor()
    with pytest.raises(PostgresBackupError, match="before write"):
        perform_restore(
            object(),  # type: ignore[arg-type]
            ctx,
            DEFAULT_DEPLOYMENT,
            preflight,
            executor=executor,  # type: ignore[arg-type]
        )
    assert executor.commands == []


def test_run_restore_container_fresh_target_confirm_and_callbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _context()
    manifest, _ = _v2_manifest()
    preflight = replace(
        _preflight(manifest),
        mode=RestoreMode.FRESH_TARGET,
        fingerprint="a" * 64,
    )
    applied: list[str] = []
    backup_calls: list[str] = []
    monkeypatch.setattr(
        postgres_module, "preflight_restore", lambda *_args, **_kwargs: preflight
    )
    monkeypatch.setattr(
        postgres_module,
        "perform_restore",
        lambda *_args, **_kwargs: applied.append("applied"),
    )
    monkeypatch.setattr(
        postgres_module,
        "run_backup_container",
        lambda *_args, **_kwargs: backup_calls.append("backup"),
    )
    with pytest.raises(ValidationError, match="requires --confirm"):
        run_restore_container(
            object(),  # type: ignore[arg-type]
            ctx,
            DEFAULT_DEPLOYMENT,
            BACKUP_FILENAME,
            apply=True,
            mode=RestoreMode.FRESH_TARGET,
            executor=object(),  # type: ignore[arg-type]
        )
    with pytest.raises(ValidationError, match="fingerprint mismatch"):
        run_restore_container(
            object(),  # type: ignore[arg-type]
            ctx,
            DEFAULT_DEPLOYMENT,
            BACKUP_FILENAME,
            apply=True,
            confirm="b" * 64,
            mode=RestoreMode.FRESH_TARGET,
            executor=object(),  # type: ignore[arg-type]
        )
    assert run_restore_container(
        object(),  # type: ignore[arg-type]
        ctx,
        DEFAULT_DEPLOYMENT,
        BACKUP_FILENAME,
        apply=True,
        confirm="a" * 64,
        mode=RestoreMode.FRESH_TARGET,
        on_backup=lambda: backup_calls.append("backup"),
        on_applied=lambda: applied.append("applied"),
        executor=object(),  # type: ignore[arg-type]
    )
    assert applied == ["applied", "applied"]
    assert backup_calls == []


class TransferSession:
    def __init__(self) -> None:
        self.gets: list[tuple[str, Path, float | None]] = []
        self.puts: list[tuple[Path, str, bool, float | None]] = []
        self.closed = False

    def get(
        self,
        remote_path: str,
        local_path: Path,
        *,
        timeout: float | None = None,
    ) -> None:
        self.gets.append((remote_path, Path(local_path), timeout))
        Path(local_path).write_bytes(Path(remote_path).read_bytes())

    def put(
        self,
        local_path: Path,
        remote_path: str,
        *,
        mkdir: bool = False,
        timeout: float | None = None,
    ) -> None:
        self.puts.append((Path(local_path), remote_path, mkdir, timeout))
        target = Path(remote_path)
        if mkdir:
            target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(Path(local_path).read_bytes())

    def run(
        self,
        command: str,
        *,
        timeout: float | None = 30.0,
        input: str | None = None,
        sudo: bool = False,
    ) -> RunResult:
        del command, timeout, input, sudo
        raise NotImplementedError

    def run_batch(
        self, commands: list[str], *, timeout: float | None = 30.0
    ) -> list[RunResult]:
        del commands, timeout
        raise NotImplementedError

    def stream_to(
        self,
        command: str,
        source: object,
        *,
        timeout: float | None = None,
    ) -> RunResult:
        del command, source, timeout
        raise NotImplementedError

    def close(self) -> None:
        self.closed = True


class TransferExecutor:
    def __init__(self, remote_dir: Path) -> None:
        self.remote_dir = remote_dir
        self.commands: list[str] = []

    def remote(
        self,
        _conn: object,
        command: str,
        *,
        timeout: float | None = 30.0,
        check: bool = True,
        quiet: bool = False,
        sudo: bool = False,
    ) -> RunResult:
        del timeout, check, quiet, sudo
        self.commands.append(command)
        if 'printf "%s\\n" "$backup_dir"' in command:
            return RunResult(0, f"{self.remote_dir}\n", "")
        if "if test -e " in command:
            match = re.search(r'"\$backup_dir"/([A-Za-z0-9._-]+)', command)
            assert match is not None
            path = self.remote_dir / match.group(1)
            return RunResult(0 if path.exists() or path.is_symlink() else 1, "", "")
        if "if ! test -f " in command:
            match = re.search(r'"\$backup_dir"/([A-Za-z0-9._-]+)', command)
            assert match is not None
            path = self.remote_dir / match.group(1)
            if not path.is_file() or path.is_symlink():
                return RunResult(1, "", "")
            return RunResult(0, f"{path.stat().st_size}\n", "")
        if "size=$(stat -c %s -- " in command:
            size_match = re.search(r"size=\$\(stat -c %s -- (.+?)\)", command)
            expected_match = re.search(r'test "\$size" = (\d+)', command)
            mv_line = next(
                line for line in command.splitlines() if line.startswith("mv -f -- ")
            )
            assert size_match is not None and expected_match is not None
            temp = Path(shlex.split(size_match.group(1))[0])
            final = Path(shlex.split(mv_line)[-1])
            if not temp.is_file() or temp.stat().st_size != int(
                expected_match.group(1)
            ):
                return RunResult(1, "", "")
            temp.replace(final)
            return RunResult(0, "", "")
        if command.startswith("rm -f -- "):
            parts = shlex.split(command)
            Path(parts[3]).unlink(missing_ok=True)
            return RunResult(0, "", "")
        raise AssertionError(command)


def _remote_backup_setup(tmp_path: Path) -> tuple[Path, DeploymentContext]:
    remote_dir = tmp_path / "remote"
    remote_dir.mkdir()
    return remote_dir, _deployment(backups_path=str(remote_dir))


def test_download_remote_backup_saves_archive_and_manifest(
    tmp_path: Path,
) -> None:
    remote_dir, ctx = _remote_backup_setup(tmp_path)
    archive_data = b"archive-bytes-" * 20
    manifest_data = b'{"version": 1}'
    (remote_dir / BACKUP_FILENAME).write_bytes(archive_data)
    (remote_dir / f"{BACKUP_FILENAME}.manifest").write_bytes(manifest_data)
    session = TransferSession()
    executor = TransferExecutor(remote_dir)
    dest = tmp_path / "local"
    paths = download_remote_backup(
        session,
        ctx,
        BACKUP_FILENAME,
        dest,
        executor=executor,
    )
    assert [path.name for path in paths] == [
        BACKUP_FILENAME,
        f"{BACKUP_FILENAME}.manifest",
    ]
    assert paths[0].read_bytes() == archive_data
    assert paths[1].read_bytes() == manifest_data
    assert [item[0] for item in session.gets] == [
        str(remote_dir / BACKUP_FILENAME),
        str(remote_dir / f"{BACKUP_FILENAME}.manifest"),
    ]
    assert not list(dest.glob(".*.part-*"))


def test_download_remote_backup_rejects_conflicts_and_traversal(
    tmp_path: Path,
) -> None:
    remote_dir, ctx = _remote_backup_setup(tmp_path)
    (remote_dir / BACKUP_FILENAME).write_bytes(b"data")
    dest = tmp_path / "local"
    dest.mkdir()
    existing = dest / BACKUP_FILENAME
    existing.write_bytes(b"old")
    session = TransferSession()
    executor = TransferExecutor(remote_dir)
    with pytest.raises(PostgresBackupError, match="local backup already exists"):
        download_remote_backup(session, ctx, BACKUP_FILENAME, dest, executor=executor)
    assert existing.read_bytes() == b"old"
    assert session.gets == []
    with pytest.raises(ValidationError, match="invalid backup filename"):
        download_remote_backup(session, ctx, "../escape", dest, executor=executor)
    assert session.gets == []


def test_download_remote_backup_rejects_missing_and_size_mismatch(
    tmp_path: Path,
) -> None:
    remote_dir, ctx = _remote_backup_setup(tmp_path)
    session = TransferSession()
    executor = TransferExecutor(remote_dir)
    with pytest.raises(PostgresBackupError, match="missing or invalid"):
        download_remote_backup(
            session, ctx, BACKUP_FILENAME, tmp_path / "local", executor=executor
        )
    (remote_dir / BACKUP_FILENAME).write_bytes(b"good-data")
    (remote_dir / BACKUP_FILENAME).with_name(f"{BACKUP_FILENAME}.manifest").write_bytes(
        b"manifest"
    )

    class ShortSession(TransferSession):
        def get(
            self,
            remote_path: str,
            local_path: Path,
            *,
            timeout: float | None = None,
        ) -> None:
            self.gets.append((remote_path, Path(local_path), timeout))
            Path(local_path).write_bytes(b"short")

    short = ShortSession()
    dest = tmp_path / "short-local"
    with pytest.raises(PostgresBackupError, match="size mismatch"):
        download_remote_backup(short, ctx, BACKUP_FILENAME, dest, executor=executor)
    assert not (dest / BACKUP_FILENAME).exists()
    assert not list(dest.glob(".*.part-*"))


def test_upload_remote_backup_uploads_archive_and_manifest(
    tmp_path: Path,
) -> None:
    remote_dir, ctx = _remote_backup_setup(tmp_path)
    local_dir = tmp_path / "local"
    local_dir.mkdir()
    archive = local_dir / BACKUP_FILENAME
    archive.write_bytes(b"dump-bytes")
    manifest = local_dir / f"{BACKUP_FILENAME}.manifest"
    manifest.write_bytes(b"manifest")
    session = TransferSession()
    executor = TransferExecutor(remote_dir)
    names = upload_remote_backup(
        session,
        ctx,
        archive,
        executor=executor,
    )
    assert list(names) == [BACKUP_FILENAME, f"{BACKUP_FILENAME}.manifest"]
    assert (remote_dir / BACKUP_FILENAME).read_bytes() == b"dump-bytes"
    assert (remote_dir / f"{BACKUP_FILENAME}.manifest").read_bytes() == b"manifest"
    assert sorted(path.name for path in remote_dir.iterdir()) == sorted(names)


def test_upload_remote_backup_rejects_conflicts_and_missing_manifest(
    tmp_path: Path,
) -> None:
    remote_dir, ctx = _remote_backup_setup(tmp_path)
    local_dir = tmp_path / "local"
    local_dir.mkdir()
    archive = local_dir / BACKUP_FILENAME
    archive.write_bytes(b"new")
    (local_dir / f"{BACKUP_FILENAME}.manifest").write_bytes(b"manifest")
    (remote_dir / BACKUP_FILENAME).write_bytes(b"existing")
    session = TransferSession()
    executor = TransferExecutor(remote_dir)
    with pytest.raises(PostgresBackupError, match="remote backup already exists"):
        upload_remote_backup(session, ctx, archive, executor=executor)
    assert session.puts == []
    assert (remote_dir / BACKUP_FILENAME).read_bytes() == b"existing"
    archive.unlink()
    archive.write_bytes(b"new")
    (local_dir / f"{BACKUP_FILENAME}.manifest").unlink()
    with pytest.raises(
        PostgresBackupError, match="local backup manifest does not exist"
    ):
        upload_remote_backup(session, ctx, archive, executor=executor)
    assert session.puts == []


def test_upload_remote_backup_cleans_temp_file_on_put_failure(tmp_path: Path) -> None:
    remote_dir, ctx = _remote_backup_setup(tmp_path)
    local_dir = tmp_path / "local"
    local_dir.mkdir()
    archive = local_dir / BACKUP_FILENAME
    archive.write_bytes(b"dump")
    (local_dir / f"{BACKUP_FILENAME}.manifest").write_bytes(b"manifest")

    class FailingPutSession(TransferSession):
        def put(
            self,
            local_path: Path,
            remote_path: str,
            *,
            mkdir: bool = False,
            timeout: float | None = None,
        ) -> None:
            self.puts.append((Path(local_path), remote_path, mkdir, timeout))
            target = Path(remote_path)
            if mkdir:
                target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"partial")
            raise SshTimeoutError(SSH_TIMEOUT_SECONDS)

    session = FailingPutSession()
    executor = TransferExecutor(remote_dir)
    with pytest.raises(SshTimeoutError):
        upload_remote_backup(session, ctx, archive, executor=executor)
    assert list(remote_dir.iterdir()) == []


def test_load_remote_backup_wraps_invalid_manifest_as_backup_error() -> None:
    executor = RecordingRemoteExecutor([BAD_MANIFEST_TEXT])
    with pytest.raises(
        PostgresBackupError, match="backup manifest is invalid"
    ) as caught:
        load_remote_backup(
            object(),  # type: ignore[arg-type]
            _context(),
            _deployment(backups_path=CUSTOM_BACKUP_PATH),
            BACKUP_FILENAME,
            executor=executor,  # type: ignore[arg-type]
        )
    assert len(executor.commands) == 1
    assert BAD_MANIFEST_TEXT not in str(caught.value)
    with pytest.raises(ValidationError, match="header/version"):
        parse_manifest(BAD_MANIFEST_TEXT, migration_table=MIGRATION_TABLE)


def test_preflight_restore_rejects_invalid_mode_before_reading_backup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        postgres_module,
        "load_remote_backup",
        lambda *_args, **_kwargs: calls.append("loaded"),
    )
    with pytest.raises(ValidationError, match="invalid restore mode"):
        preflight_restore(
            object(),  # type: ignore[arg-type]
            _context(),
            _deployment(),
            BACKUP_FILENAME,
            mode=INVALID_RESTORE_MODE,  # type: ignore[arg-type]
            executor=object(),  # type: ignore[arg-type]
        )
    assert calls == []


def test_preflight_fingerprints_preserve_identity_payload_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _context()
    deployment = _deployment()
    manifest, text = _v2_manifest()
    admin = parse_database_uri(ADMIN_DATABASE_URI)
    app = DatabaseCredentials(DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME)
    loaded = LoadedBackup(
        manifest=manifest,  # type: ignore[arg-type]
        manifest_sha256=MANIFEST_SHA256,
        manifest_text=text,
        toc=BackupToc(
            tables=frozenset(manifest.tables),  # type: ignore[attr-defined]
            schemas=frozenset({SCHEMA}),
            objects=frozenset(),
            functions=frozenset(),
        ),
    )
    stage_state = postgres_module._RestoreTargetState(
        target_identity=DatabaseIdentity(
            CLUSTER_ID,
            RESTORE_DATABASE_OID,
            RESTORE_TARGET_DB,
            SCHEMA,
            SERVER_ADDR,
            SERVER_PORT,
        ),
        target_credentials=replace(admin, dbname=RESTORE_TARGET_DB),
        target_database=RESTORE_TARGET_DB,
        live_tables={},
        live_migrations=(),
        live_schema_sha256=None,
    )
    in_place_state = postgres_module._RestoreTargetState(
        target_identity=manifest.target,  # type: ignore[attr-defined]
        target_credentials=admin,
        target_database=DB_NAME,
        live_tables=dict(manifest.tables),  # type: ignore[attr-defined]
        live_migrations=tuple(sorted(manifest.migrations)),  # type: ignore[attr-defined]
        live_schema_sha256=manifest.schema_sha256,  # type: ignore[attr-defined]
    )
    monkeypatch.setattr(
        postgres_module, "load_remote_backup", lambda *_args, **_kwargs: loaded
    )
    monkeypatch.setattr(
        postgres_module,
        "_fetch_database_credentials",
        lambda *_args, **_kwargs: app,
    )
    monkeypatch.setattr(
        postgres_module,
        "_verify_application_database_identity",
        lambda *_args, **_kwargs: manifest.target,  # type: ignore[attr-defined]
    )
    monkeypatch.setattr(
        postgres_module, "_ensure_containers_stopped", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        postgres_module,
        "_preflight_staged_target",
        lambda *_args, **_kwargs: stage_state,
    )
    monkeypatch.setattr(
        postgres_module,
        "_preflight_in_place_target",
        lambda *_args, **_kwargs: in_place_state,
    )
    monkeypatch.setattr(
        postgres_module,
        "_require_restore_target_ready",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        postgres_module,
        "_query_identity",
        lambda *_args, **_kwargs: manifest.target,  # type: ignore[attr-defined]
    )
    monkeypatch.setattr(
        postgres_module,
        "_fetch_fresh_target_objects",
        lambda *_args, **_kwargs: [],
    )
    staged = preflight_restore(
        object(),  # type: ignore[arg-type]
        ctx,
        deployment,
        BACKUP_FILENAME,
        mode=RestoreMode.STAGED,
        executor=object(),  # type: ignore[arg-type]
    )
    in_place = preflight_restore(
        object(),  # type: ignore[arg-type]
        ctx,
        deployment,
        BACKUP_FILENAME,
        mode=RestoreMode.IN_PLACE,
        executor=object(),  # type: ignore[arg-type]
    )
    fresh_target = preflight_restore(
        object(),  # type: ignore[arg-type]
        ctx,
        deployment,
        BACKUP_FILENAME,
        mode=RestoreMode.FRESH_TARGET,
        executor=object(),  # type: ignore[arg-type]
    )
    assert staged.fingerprint == PREFLIGHT_STAGED_FINGERPRINT
    assert in_place.fingerprint == PREFLIGHT_IN_PLACE_FINGERPRINT
    assert fresh_target.fingerprint == PREFLIGHT_FRESH_TARGET_FINGERPRINT
    staged_from_string = preflight_restore(
        object(),  # type: ignore[arg-type]
        ctx,
        deployment,
        BACKUP_FILENAME,
        mode=RestoreMode.STAGED.value,  # type: ignore[arg-type]
        executor=object(),  # type: ignore[arg-type]
    )
    assert staged_from_string.mode is RestoreMode.STAGED
    assert staged_from_string.fingerprint == PREFLIGHT_STAGED_FINGERPRINT
