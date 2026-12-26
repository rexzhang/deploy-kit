"""Tests for PostgreSQL backup/restore helpers."""

import shlex
from dataclasses import replace
from urllib.parse import urlencode

import pytest

from deploy_kit import postgres as postgres_module
from deploy_kit.errors import CommandError, RestoreOutcomeUnknownError, SshTimeoutError
from deploy_kit.postgres import (
    DatabaseCredentials,
    DatabaseIdentity,
    PostgresConfig,
    RestorePreflight,
    _backup_dir_expr,
    _env_file_expr,
    _verify_restored_database,
    backup_prune_cmd,
    load_remote_backup,
    parse_database_uri,
    parse_manifest,
    parse_toc,
    perform_restore,
    preflight_restore,
    psql_query_command,
    require_admin_database_uri,
    run_backup_container,
    schema_fingerprint,
    validate_backup_filename,
)

APP_NAME = "demo"
ENV_NAME = "dev"
WORKPATH = "/srv/demo"
PG_IMAGE = "crp.rexzhang.com/library/postgres:latest-alpine"
NETWORK = "server"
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


def _context(**overrides: object) -> PostgresConfig:
    values: dict[str, object] = {
        "app_name": APP_NAME,
        "env": ENV_NAME,
        "workpath": WORKPATH,
        "pg_image": PG_IMAGE,
        "network": NETWORK,
        "admin_database_uri": ADMIN_DATABASE_URI,
        "restore_target_db": RESTORE_TARGET_DB,
        "application_containers": APPLICATION_CONTAINERS,
    }
    values.update(overrides)
    return PostgresConfig(**values)  # type: ignore[arg-type]


def test_parse_database_uri() -> None:
    assert parse_database_uri(TARGET_URI) == DatabaseCredentials(
        TARGET_HOST, TARGET_PORT, TARGET_USER, TARGET_PASSWORD, TARGET_DB
    )
    with pytest.raises(RuntimeError, match="invalid DATABASE_URI"):
        parse_database_uri("sqlite://db.sqlite3")


def test_context_validation_and_container_name() -> None:
    ctx = _context()
    assert ctx.container_name("backup") == f"{APP_NAME}-{ENV_NAME}-backup"
    assert ctx.migration_table == MIGRATION_TABLE
    assert ctx.backups_dir_name == BACKUPS_DIR_NAME
    with pytest.raises(RuntimeError, match="application_containers"):
        _context(application_containers=())
    with pytest.raises(RuntimeError, match="admin_database_uri"):
        require_admin_database_uri(_context(admin_database_uri=""))


def test_psql_query_command_uses_context() -> None:
    ctx = _context()
    creds = DatabaseCredentials(DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME)
    command = psql_query_command(ctx, creds, "SELECT 1")
    assert f"--name {APP_NAME}-{ENV_NAME}-psql" in command
    assert f"PGPASSWORD={DB_PASSWORD}" in command
    assert PG_IMAGE in command
    assert "SELECT 1" in command


def test_backup_prune_cmd_targets_env_pattern() -> None:
    ctx = _context(keep_days=30)
    command = backup_prune_cmd(ctx)
    assert f"-name '{APP_NAME}-{ENV_NAME}-*.dump'" in command
    assert "-mtime +30" in command
    assert "-maxdepth 1" in command
    assert '"$f.manifest"' in command
    assert f"-name '{APP_NAME}-{ENV_NAME}-*.dump.manifest'" in command
    assert f'backup_dir="$work"/{BACKUPS_DIR_NAME}' in command
    assert 'find "$backup_dir"' in command


def test_backup_prune_cmd_quotes_backups_dir_name() -> None:
    ctx = _context(backups_dir_name="db backups")
    command = backup_prune_cmd(ctx)
    assert "backup_dir=\"$work\"/'db backups'" in command
    assert 'find "$backup_dir"' in command


def test_validate_backup_filename() -> None:
    assert validate_backup_filename(BACKUP_FILENAME) == BACKUP_FILENAME
    for bad in ("", "../x", "a/b"):
        with pytest.raises(RuntimeError, match="invalid backup filename"):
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
    tables, schemas, objects, functions = parse_toc(toc)
    assert tables == {"t1"}
    assert schemas == {SCHEMA}
    assert objects == {
        ("view", SCHEMA, "v1"),
        ("sequence", SCHEMA, "s1"),
        ("matview", SCHEMA, "mv1"),
    }
    assert functions == {(SCHEMA, "f1")}
    with pytest.raises(RuntimeError, match="duplicate"):
        parse_manifest(
            manifest_text + "\nTABLE\tt1\t2", migration_table=MIGRATION_TABLE
        )
    with pytest.raises(RuntimeError, match=MIGRATION_TABLE):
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
    with pytest.raises(RuntimeError, match="missing required"):
        parse_manifest(
            v2.replace(f"SCHEMA\t{'b' * 64}\n", ""), migration_table=MIGRATION_TABLE
        )


def test_context_supports_explicit_env_and_backup_paths() -> None:
    ctx = _context(env_file="/etc/bmp/app.env", backups_path="/srv/backups/pg")
    assert _env_file_expr(ctx) == "/etc/bmp/app.env"
    assert _backup_dir_expr(ctx) == "/srv/backups/pg"
    relative = _context(env_file="config/app.env", backups_path="snapshots/pg")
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
        mode="staged",
        filename=BACKUP_FILENAME,
        manifest=manifest,  # type: ignore[arg-type]
        manifest_sha256="c" * 64,
        target_identity=identity,
        target_creds=replace(admin, dbname=RESTORE_TARGET_DB),
        target_dbname=RESTORE_TARGET_DB,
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
    command = psql_query_command(_context(), creds, "SELECT 1")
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
    command = psql_query_command(_context(), creds, "SELECT 1")
    tokens = shlex.split(command)
    conninfo = tokens[tokens.index("-d") + 1]
    assert "ssl_min_protocol_version='TLSv1.2'" in conninfo
    assert "ssl_max_protocol_version='TLSv1.3'" in conninfo


def test_parse_database_uri_rejects_unknown_query_parameter_without_value() -> None:
    with pytest.raises(RuntimeError) as caught:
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
    ctx = _context(backups_path=CUSTOM_BACKUP_PATH)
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
        BACKUP_FILENAME,
        executor=executor,  # type: ignore[arg-type]
    )
    assert loaded[0] == manifest
    assert len(executor.commands) == 3
    toc_command = executor.commands[2]
    assert f"backup_dir={CUSTOM_BACKUP_PATH}" in toc_command
    assert '-v "$backup_dir:/backups:ro"' in toc_command
    assert f"{BACKUPS_DIR_NAME}:/backups" not in toc_command


def test_preflight_rejects_live_row_count_difference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _context(backups_path=CUSTOM_BACKUP_PATH)
    manifest, text = _v2_manifest()
    admin = DatabaseCredentials(DB_HOST, DB_PORT, ADMIN_USER, ADMIN_PASSWORD, DB_NAME)
    app = DatabaseCredentials(DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME)
    identity = DatabaseIdentity(
        CLUSTER_ID, DATABASE_OID, DB_NAME, SCHEMA, SERVER_ADDR, SERVER_PORT
    )
    monkeypatch.setattr(
        postgres_module,
        "load_remote_backup",
        lambda *_args, **_kwargs: (
            manifest,
            "m" * 64,
            text,
            set(manifest.tables),  # type: ignore[attr-defined]
            set(),
            set(),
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
    with pytest.raises(RuntimeError, match="row counts"):
        preflight_restore(
            object(),  # type: ignore[arg-type]
            ctx,
            BACKUP_FILENAME,
            in_place=True,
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
    with pytest.raises(RuntimeError, match="before write"):
        perform_restore(
            object(),  # type: ignore[arg-type]
            ctx,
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
    with pytest.raises(RuntimeError, match="preparation failed"):
        perform_restore(
            object(),  # type: ignore[arg-type]
            ctx,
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
    with pytest.raises(RuntimeError, match="identity"):
        _verify_restored_database(
            object(),  # type: ignore[arg-type]
            ctx,
            preflight,
            executor=object(),  # type: ignore[arg-type]
        )
    assert calls == []

    matching = replace(preflight, target_identity=identity)
    _verify_restored_database(
        object(),  # type: ignore[arg-type]
        ctx,
        matching,
        executor=object(),  # type: ignore[arg-type]
    )
    assert calls == ["stopped"]


def test_backup_protection_can_skip_retention_pruning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _context(backups_path=CUSTOM_BACKUP_PATH)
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
        executor=protected,  # type: ignore[arg-type]
        prune=False,
    )
    assert len(protected.commands) == 1
    pruned = RecordingRemoteExecutor()
    run_backup_container(
        object(),  # type: ignore[arg-type]
        ctx,
        executor=pruned,  # type: ignore[arg-type]
        prune=True,
    )
    assert len(pruned.commands) == 2
    assert pruned.commands[1] == backup_prune_cmd(ctx)


def test_schema_fingerprint_hashes_canonical_object_definitions() -> None:
    creds = DatabaseCredentials(DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME)
    executor = RecordingRemoteExecutor([SCHEMA_PAYLOAD_A, SCHEMA_PAYLOAD_B])
    first = schema_fingerprint(
        object(),
        _context(),
        creds,
        executor=executor,
    )
    second = schema_fingerprint(
        object(),
        _context(),
        creds,
        executor=executor,
    )
    assert first == second
    assert len(first) == 64
    for section in ("relations", "sequences", "functions", "types"):
        assert f"'{section}'" in postgres_module._SCHEMA_SQL
