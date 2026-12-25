"""Tests for PostgreSQL backup/restore helpers."""

import pytest

from deploy_kit.postgres import (
    DatabaseCredentials,
    DatabaseIdentity,
    PostgresContext,
    backup_prune_cmd,
    parse_database_uri,
    parse_manifest,
    parse_toc,
    psql_query_command,
    require_admin_database_uri,
    validate_backup_filename,
)

APP_NAME = "demo"
STAGE = "dev"
WORKPATH = "/srv/demo"
PG_IMAGE = "postgres:18-alpine"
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


def _context(**overrides: object) -> PostgresContext:
    values: dict[str, object] = {
        "app_name": APP_NAME,
        "stage": STAGE,
        "workpath": WORKPATH,
        "pg_image": PG_IMAGE,
        "network": NETWORK,
        "admin_database_uri": ADMIN_DATABASE_URI,
        "restore_target_db": RESTORE_TARGET_DB,
        "application_containers": APPLICATION_CONTAINERS,
    }
    values.update(overrides)
    return PostgresContext(**values)  # type: ignore[arg-type]


def test_parse_database_uri() -> None:
    assert parse_database_uri(TARGET_URI) == DatabaseCredentials(
        TARGET_HOST, TARGET_PORT, TARGET_USER, TARGET_PASSWORD, TARGET_DB
    )
    with pytest.raises(RuntimeError, match="invalid DATABASE_URI"):
        parse_database_uri("sqlite://db.sqlite3")


def test_context_validation_and_container_name() -> None:
    ctx = _context()
    assert ctx.container_name("backup") == f"{APP_NAME}-{STAGE}-backup"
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
    assert f"--name {APP_NAME}-{STAGE}-psql" in command
    assert f"PGPASSWORD={DB_PASSWORD}" in command
    assert PG_IMAGE in command
    assert "SELECT 1" in command


def test_backup_prune_cmd_targets_stage_pattern() -> None:
    ctx = _context(keep_days=30)
    command = backup_prune_cmd(ctx)
    assert f"-name '{APP_NAME}-{STAGE}-*.dump'" in command
    assert "-mtime +30" in command
    assert "-maxdepth 1" in command
    assert '"$f.manifest"' in command
    assert f"-name '{APP_NAME}-{STAGE}-*.dump.manifest'" in command
    assert f"find {BACKUPS_DIR_NAME}" in command


def test_backup_prune_cmd_quotes_backups_dir_name() -> None:
    ctx = _context(backups_dir_name="db backups")
    command = backup_prune_cmd(ctx)
    assert "find 'db backups'" in command
    assert "find db backups" not in command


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
            f"STAGE\t{STAGE}",
            f"TARGET\t{CLUSTER_ID}\t{DATABASE_OID}\t{DB_NAME}\t{SCHEMA}\t{SERVER_ADDR}\t{SERVER_PORT}",
            f"ARCHIVE\t{'a' * 64}\t123\t{BACKUP_FILENAME}",
            "MIGRATION\tapp\t0001_initial",
            f"TABLE\t{MIGRATION_TABLE}\t1",
            "TABLE\tt1\t2",
        ]
    )
    manifest = parse_manifest(manifest_text, migration_table=MIGRATION_TABLE)
    assert manifest.stage == STAGE
    assert manifest.tables == {MIGRATION_TABLE: 1, "t1": 2}
    assert manifest.migrations == (("app", "0001_initial"),)
    toc = "\n".join(
        [
            "219; 1259 16384 TABLE public t1 postgres",
            "220; 1259 16387 VIEW public v1 postgres",
            "3484; 0 16384 TABLE DATA public t1 postgres",
            "221; 1259 16391 SEQUENCE public s1 postgres",
            "3495; 0 0 SEQUENCE SET public s1 postgres",
            "3496; 0 0 SEQUENCE OWNED BY public s1 postgres",
            "224; 1255 16398 FUNCTION public f1() postgres",
        ]
    )
    tables, schemas, objects, functions = parse_toc(toc)
    assert tables == {"t1"}
    assert schemas == {SCHEMA}
    assert objects == {("view", SCHEMA, "v1"), ("sequence", SCHEMA, "s1")}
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
