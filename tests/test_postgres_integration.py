"""Docker and temporary PostgreSQL integration tests for restore helpers."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from deploy_kit.config import DeploymentContext, PostgresConfigAbc
from deploy_kit.errors import (
    PostgresBackupError,
    RestoreOutcomeUnknownError,
    SshTimeoutError,
)
from deploy_kit.execution import CommandExecutor
from deploy_kit.postgres import (
    RestoreMode,
    _backup_dir_expr,
    perform_restore,
    preflight_restore,
    run_backup_container,
    run_restore_container,
)
from deploy_kit.ssh import RunResult

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("DEPLOY_KIT_POSTGRES_INTEGRATION") != "1",
        reason="set DEPLOY_KIT_POSTGRES_INTEGRATION=1 with Docker and PostgreSQL",
    ),
]

PG_IMAGE = "crp.rexzhang.com/library/postgres:latest-alpine"
NETWORK_PREFIX = "deploy-kit-it-net-"
CONTAINER_PREFIX = "deploy-kit-it-pg-"
APP_NAME = "demo"
ENV_NAME = "dev"
SOURCE_DB = "appdb"
RESTORE_DB = "restore_target"
LEGACY_DB = "legacy_restore"
INTERRUPT_DB = "interrupt_restore"
MUTATE_DB = "mutate_restore"
PREWRITE_DB = "prewrite_restore"
DB_USER = "postgres"
ADMIN_PASSWORD = "admin-secret"
WORKPATH_NAME = "work"
ENV_FILE_REL = "config/app.env"
BACKUPS_REL = "archive/pg"
ADMIN_CONTAINERS = ("missing-app-web", "missing-app-worker")
MIGRATION_TABLE = "django_migrations"
WIDGETS_TABLE = "widgets"
FUNCTION_NAME = "add_one"
VIEW_NAME = "widget_names"
MATVIEW_NAME = "widget_count"
SEQUENCE_NAME = "widget_seq"
ENUM_NAME = "widget_state"
DOMAIN_NAME = "positive_id"
SCHEMA_MUTATE_DB = "schema_mutate_restore"
BACKUP_PREFIX = f"{APP_NAME}-{ENV_NAME}-"
SCHEMA_DIGEST_PREFIX = "SCHEMA\t"
V2_HEADER = "ESI-DB-BACKUP-MANIFEST\tv2"
V1_HEADER = "ESI-DB-BACKUP-MANIFEST\tv1"
ARCHIVE_PREFIX = "ARCHIVE\t"
SECRET_PARAM_VALUE = "must-not-leak"
TIMEOUT_SECONDS = 180.0
BACKUP_TIMEOUT_SECONDS = 300.0
BACKUP_RETRY_COUNT = 30
BACKUP_RETRY_INTERVAL = 1.0


def _run_docker(
    *args: str,
    input_text: str | None = None,
    check: bool = True,
    timeout: float = TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args],
        input=input_text,
        check=check,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _sql(pg_container: str, dbname: str, sql: str) -> None:
    _run_docker(
        "exec",
        "-i",
        pg_container,
        "psql",
        "-U",
        DB_USER,
        "-d",
        dbname,
        "-v",
        "ON_ERROR_STOP=1",
        "-At",
        input_text=sql,
    )


@dataclass(frozen=True, slots=True)
class Cluster:
    container: str
    network: str
    host: str
    port: int


class LocalShellSession:
    def __init__(self) -> None:
        self.commands: list[str] = []
        self.attempts: list[str] = []

    def run(
        self,
        command: str,
        *,
        timeout: float | None = 30.0,
        input: str | None = None,
        sudo: bool = False,
    ) -> RunResult:
        assert not sudo
        self.commands.append(command)
        try:
            result = subprocess.run(
                ["bash", "-c", command],
                input=input,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise SshTimeoutError(timeout) from None
        return RunResult(result.returncode, result.stdout, result.stderr)

    def put(self, *args: object, **kwargs: object) -> None:
        raise NotImplementedError

    def get(self, *args: object, **kwargs: object) -> None:
        raise NotImplementedError

    def run_batch(self, *args: object, **kwargs: object) -> list[RunResult]:
        raise NotImplementedError

    def stream_to(self, *args: object, **kwargs: object) -> RunResult:
        raise NotImplementedError

    def close(self) -> None:
        return None


class InterruptingRestoreSession(LocalShellSession):
    def run(
        self,
        command: str,
        *,
        timeout: float | None = 30.0,
        input: str | None = None,
        sudo: bool = False,
    ) -> RunResult:
        result = super().run(command, timeout=timeout, input=input, sudo=sudo)
        if "pg_restore " in command and "--single-transaction" in command:
            self.attempts.append(command)
            raise SshTimeoutError(timeout)
        return result


class PostRestoreMutatingSession(LocalShellSession):
    def __init__(self, mutate: Callable[[], None]) -> None:
        super().__init__()
        self.mutate = mutate
        self.triggered = False

    def run(
        self,
        command: str,
        *,
        timeout: float | None = 30.0,
        input: str | None = None,
        sudo: bool = False,
    ) -> RunResult:
        result = super().run(command, timeout=timeout, input=input, sudo=sudo)
        if (
            "pg_restore " in command
            and "--single-transaction" in command
            and result.return_code == 0
            and not self.triggered
        ):
            self.triggered = True
            self.mutate()
        return result


@pytest.fixture(scope="module")
def cluster() -> Iterator[Cluster]:
    token = uuid.uuid4().hex[:10]
    network = f"{NETWORK_PREFIX}{token}"
    container = f"{CONTAINER_PREFIX}{token}"
    created_network = False
    created_container = False
    try:
        _run_docker("network", "create", network)
        created_network = True
        _run_docker(
            "run",
            "-d",
            "--name",
            container,
            "--network",
            network,
            "-e",
            f"POSTGRES_USER={DB_USER}",
            "-e",
            f"POSTGRES_PASSWORD={ADMIN_PASSWORD}",
            "-e",
            f"POSTGRES_DB={SOURCE_DB}",
            PG_IMAGE,
        )
        created_container = True
        for _ in range(BACKUP_RETRY_COUNT):
            probe = _run_docker(
                "exec",
                container,
                "pg_isready",
                "-U",
                DB_USER,
                "-d",
                SOURCE_DB,
                check=False,
            )
            if probe.returncode == 0:
                break
            time.sleep(BACKUP_RETRY_INTERVAL)
        else:
            raise AssertionError("temporary PostgreSQL did not become ready")
        yield Cluster(container, network, container, 5432)
    finally:
        if created_container:
            _run_docker("rm", "-f", container, check=False)
        if created_network:
            _run_docker("network", "rm", network, check=False)


@pytest.fixture(scope="module")
def workdir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    work = tmp_path_factory.mktemp(WORKPATH_NAME)
    (work / "config").mkdir(parents=True)
    (work / "archive" / "pg").mkdir(parents=True)
    return work


def _context(
    cluster: Cluster, workdir: Path, *, restore_db: str = RESTORE_DB
) -> tuple[PostgresConfigAbc, DeploymentContext]:
    return (
        PostgresConfigAbc(
            image=PG_IMAGE,
            admin_database_uri=(
                f"postgresql://{DB_USER}:{ADMIN_PASSWORD}"
                f"@{cluster.host}:{cluster.port}/{SOURCE_DB}?sslmode=disable"
            ),
            restore_target_db=restore_db,
        ),
        DeploymentContext(
            app_name=APP_NAME,
            env_name=ENV_NAME,
            workpath=str(workdir),
            network=cluster.network,
            env_file=ENV_FILE_REL,
            application_containers=ADMIN_CONTAINERS,
            backups_path=BACKUPS_REL,
        ),
    )


def _seed_database(pg_container: str, dbname: str = SOURCE_DB) -> None:
    _sql(
        pg_container,
        dbname,
        f"""
CREATE TABLE {MIGRATION_TABLE} (
  id serial PRIMARY KEY,
  app varchar(255) NOT NULL,
  name varchar(255) NOT NULL
);
INSERT INTO {MIGRATION_TABLE}(app, name) VALUES ('demo', '0001_initial');
CREATE TABLE {WIDGETS_TABLE} (
  id integer PRIMARY KEY,
  name text NOT NULL
);
INSERT INTO {WIDGETS_TABLE}(id, name) VALUES (1, 'one'), (2, 'two');
CREATE FUNCTION {FUNCTION_NAME}(x integer) RETURNS integer
  LANGUAGE sql IMMUTABLE AS 'SELECT x + 1';
CREATE VIEW {VIEW_NAME} AS SELECT name FROM {WIDGETS_TABLE};
CREATE MATERIALIZED VIEW {MATVIEW_NAME} AS
  SELECT count(*) AS n FROM {WIDGETS_TABLE};
CREATE SEQUENCE {SEQUENCE_NAME} START WITH 1 INCREMENT BY 1;
CREATE TYPE {ENUM_NAME} AS ENUM ('new', 'done');
CREATE DOMAIN {DOMAIN_NAME} AS integer CHECK (VALUE > 0);
""",
    )


def _create_empty_database(pg_container: str, dbname: str) -> None:
    _sql(
        pg_container,
        SOURCE_DB,
        f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE); '
        f'CREATE DATABASE "{dbname}" OWNER {DB_USER} TEMPLATE template0;',
    )


def _write_env_file(cluster: Cluster, workdir: Path) -> None:
    uri = (
        f"postgresql://{DB_USER}:{ADMIN_PASSWORD}"
        f"@{cluster.host}:{cluster.port}/{SOURCE_DB}"
        "?sslmode=disable&options=-c%20search_path%3Dpublic"
        "&conn_max_age=60&conn_health_checks=true&pool=true"
    )
    (workdir / ENV_FILE_REL).write_text(f"DATABASE_URI={uri}\n", encoding="utf-8")
    (workdir / ".env").write_text(
        "DATABASE_URI=postgresql://bogus:wrong@127.0.0.1:1/wrong\n",
        encoding="utf-8",
    )


def _backup_path(workdir: Path, filename: str) -> Path:
    return workdir / BACKUPS_REL / filename


def _table_rows(pg_container: str, dbname: str, table: str) -> int:
    result = _run_docker(
        "exec",
        pg_container,
        "psql",
        "-U",
        DB_USER,
        "-d",
        dbname,
        "-At",
        "-c",
        f"SELECT count(*) FROM {table}",
    )
    return int(result.stdout.strip())


def _widget_names(pg_container: str, dbname: str) -> list[str]:
    result = _run_docker(
        "exec",
        pg_container,
        "psql",
        "-U",
        DB_USER,
        "-d",
        dbname,
        "-At",
        "-c",
        f"SELECT name FROM {WIDGETS_TABLE} ORDER BY id",
    )
    return [line for line in result.stdout.splitlines() if line]


def _v1_copy(workdir: Path, v2_filename: str) -> str:
    source = _backup_path(workdir, v2_filename)
    filename = f"{BACKUP_PREFIX}legacy-v1.dump"
    shutil.copyfile(source, _backup_path(workdir, filename))
    manifest_text = _backup_path(workdir, f"{v2_filename}.manifest").read_text(
        encoding="utf-8"
    )
    lines: list[str] = []
    for line in manifest_text.splitlines():
        if line == V2_HEADER:
            lines.append(V1_HEADER)
        elif line.startswith(SCHEMA_DIGEST_PREFIX):
            continue
        elif line.startswith(ARCHIVE_PREFIX):
            parts = line.split("\t")
            parts[3] = filename
            lines.append("\t".join(parts))
        else:
            lines.append(line)
    _backup_path(workdir, f"{filename}.manifest").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    return filename


def test_postgres_restore_roundtrip_and_safety(
    cluster: Cluster,
    workdir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_database(cluster.container)
    _write_env_file(cluster, workdir)
    ctx = _context(cluster, workdir)
    session = LocalShellSession()
    executor = CommandExecutor(workdir)
    assert _backup_dir_expr(ctx[1]) == f'"$work"/{BACKUPS_REL}'

    filename = run_backup_container(
        session,
        *ctx,
        executor=executor,
    )
    assert filename.startswith(BACKUP_PREFIX)
    backup = _backup_path(workdir, filename)
    assert backup.is_file()
    manifest_text = _backup_path(workdir, f"{filename}.manifest").read_text(
        encoding="utf-8"
    )
    assert V2_HEADER in manifest_text
    assert SCHEMA_DIGEST_PREFIX in manifest_text
    assert (
        not (workdir / ".env")
        .read_text(encoding="utf-8")
        .startswith(f"DATABASE_URI=postgresql://{DB_USER}:{ADMIN_PASSWORD}")
    )

    preflight = preflight_restore(
        session,
        *ctx,
        filename,
        mode=RestoreMode.IN_PLACE,
        executor=executor,
    )
    assert preflight.mode == "in-place"
    assert preflight.manifest.tables == {
        MIGRATION_TABLE: 1,
        WIDGETS_TABLE: 2,
    }

    _sql(
        cluster.container,
        SOURCE_DB,
        f"ALTER TABLE {WIDGETS_TABLE} ADD COLUMN note text;",
    )
    with pytest.raises(PostgresBackupError, match="schema differs"):
        preflight_restore(
            session,
            *ctx,
            filename,
            mode=RestoreMode.IN_PLACE,
            executor=executor,
        )
    _sql(cluster.container, SOURCE_DB, f"ALTER TABLE {WIDGETS_TABLE} DROP COLUMN note;")

    def schema_mutation(mutation: str, restore: str) -> None:
        _sql(cluster.container, SOURCE_DB, mutation)
        try:
            with pytest.raises(PostgresBackupError, match="schema differs"):
                preflight_restore(
                    session,
                    *ctx,
                    filename,
                    mode=RestoreMode.IN_PLACE,
                    executor=executor,
                )
        finally:
            _sql(cluster.container, SOURCE_DB, restore)

    schema_mutation(
        f"CREATE OR REPLACE FUNCTION {FUNCTION_NAME}(x integer) "
        "RETURNS integer LANGUAGE sql IMMUTABLE AS 'SELECT x + 2';",
        f"CREATE OR REPLACE FUNCTION {FUNCTION_NAME}(x integer) "
        "RETURNS integer LANGUAGE sql IMMUTABLE AS 'SELECT x + 1';",
    )
    schema_mutation(
        f"CREATE OR REPLACE VIEW {VIEW_NAME} AS "
        f"SELECT name FROM {WIDGETS_TABLE} WHERE name <> '';",
        f"CREATE OR REPLACE VIEW {VIEW_NAME} AS SELECT name FROM {WIDGETS_TABLE};",
    )
    schema_mutation(
        f"DROP MATERIALIZED VIEW {MATVIEW_NAME}; "
        f"CREATE MATERIALIZED VIEW {MATVIEW_NAME} AS "
        f"SELECT count(*) AS n FROM {WIDGETS_TABLE} WHERE id > 0;",
        f"DROP MATERIALIZED VIEW {MATVIEW_NAME}; "
        f"CREATE MATERIALIZED VIEW {MATVIEW_NAME} AS "
        f"SELECT count(*) AS n FROM {WIDGETS_TABLE};",
    )
    schema_mutation(
        f"ALTER SEQUENCE {SEQUENCE_NAME} INCREMENT BY 2;",
        f"ALTER SEQUENCE {SEQUENCE_NAME} INCREMENT BY 1;",
    )
    schema_mutation(
        f"ALTER TYPE {ENUM_NAME} ADD VALUE 'archived';",
        f"DROP TYPE {ENUM_NAME}; CREATE TYPE {ENUM_NAME} AS ENUM ('new', 'done');",
    )

    _sql(
        cluster.container,
        SOURCE_DB,
        f"INSERT INTO {WIDGETS_TABLE}(id, name) VALUES (3, 'three');",
    )
    with pytest.raises(PostgresBackupError, match="row counts"):
        preflight_restore(
            session,
            *ctx,
            filename,
            mode=RestoreMode.IN_PLACE,
            executor=executor,
        )
    _sql(
        cluster.container,
        SOURCE_DB,
        f"DELETE FROM {WIDGETS_TABLE} WHERE id = 3;",
    )

    _sql(
        cluster.container,
        SOURCE_DB,
        f"UPDATE {WIDGETS_TABLE} SET name = 'changed' WHERE id = 2;",
    )
    assert _widget_names(cluster.container, SOURCE_DB) == ["one", "changed"]
    preflight = preflight_restore(
        session,
        *ctx,
        filename,
        mode=RestoreMode.IN_PLACE,
        executor=executor,
    )
    time.sleep(1.1)
    assert run_restore_container(
        session,
        *ctx,
        filename,
        apply=True,
        confirm=preflight.fingerprint,
        mode=RestoreMode.IN_PLACE,
        executor=executor,
    )
    capsys.readouterr()
    assert _widget_names(cluster.container, SOURCE_DB) == ["one", "two"]
    assert backup.is_file()

    _create_empty_database(cluster.container, RESTORE_DB)
    staged_ctx = _context(cluster, workdir, restore_db=RESTORE_DB)
    staged = preflight_restore(
        session,
        *staged_ctx,
        filename,
        mode=RestoreMode.STAGED,
        executor=executor,
    )
    assert run_restore_container(
        session,
        *staged_ctx,
        filename,
        apply=True,
        confirm=staged.fingerprint,
        mode=RestoreMode.STAGED,
        executor=executor,
    )
    capsys.readouterr()
    assert _table_rows(cluster.container, RESTORE_DB, WIDGETS_TABLE) == 2
    assert _widget_names(cluster.container, RESTORE_DB) == ["one", "two"]

    legacy_filename = _v1_copy(workdir, filename)
    with pytest.raises(
        PostgresBackupError, match="v1 backup has no schema fingerprint"
    ):
        preflight_restore(
            session,
            *ctx,
            legacy_filename,
            mode=RestoreMode.IN_PLACE,
            executor=executor,
        )
    _create_empty_database(cluster.container, LEGACY_DB)
    legacy_ctx = _context(cluster, workdir, restore_db=LEGACY_DB)
    legacy_preflight = preflight_restore(
        session,
        *legacy_ctx,
        legacy_filename,
        mode=RestoreMode.STAGED,
        executor=executor,
    )
    assert run_restore_container(
        session,
        *legacy_ctx,
        legacy_filename,
        apply=True,
        confirm=legacy_preflight.fingerprint,
        mode=RestoreMode.STAGED,
        executor=executor,
    )
    capsys.readouterr()
    assert _widget_names(cluster.container, LEGACY_DB) == ["one", "two"]

    _create_empty_database(cluster.container, PREWRITE_DB)
    prewrite_ctx = _context(cluster, workdir, restore_db=PREWRITE_DB)
    prewrite = preflight_restore(
        session,
        *prewrite_ctx,
        filename,
        mode=RestoreMode.STAGED,
        executor=executor,
    )
    _sql(
        cluster.container,
        PREWRITE_DB,
        "CREATE TABLE late_writer (id integer PRIMARY KEY);",
    )
    with pytest.raises(PostgresBackupError, match="not empty"):
        perform_restore(
            session,
            *prewrite_ctx,
            prewrite,
            executor=executor,
        )

    _create_empty_database(cluster.container, INTERRUPT_DB)
    interrupt_ctx = _context(cluster, workdir, restore_db=INTERRUPT_DB)
    interrupt_preflight = preflight_restore(
        session,
        *interrupt_ctx,
        filename,
        mode=RestoreMode.STAGED,
        executor=executor,
    )
    interrupted = InterruptingRestoreSession()
    with pytest.raises(RestoreOutcomeUnknownError) as caught:
        perform_restore(
            interrupted,
            *interrupt_ctx,
            interrupt_preflight,
            executor=executor,
        )
    assert caught.value.original_error_type is SshTimeoutError
    assert caught.value.archive == filename
    assert caught.value.protected_backup == filename
    assert len(interrupted.attempts) == 1
    assert SECRET_PARAM_VALUE not in str(caught.value)

    _create_empty_database(cluster.container, MUTATE_DB)
    mutate_ctx = _context(cluster, workdir, restore_db=MUTATE_DB)
    mutate_preflight = preflight_restore(
        session,
        *mutate_ctx,
        filename,
        mode=RestoreMode.STAGED,
        executor=executor,
    )

    def mutate() -> None:
        _sql(
            cluster.container,
            MUTATE_DB,
            f"INSERT INTO {WIDGETS_TABLE}(id, name) VALUES (99, 'late');",
        )

    mutating = PostRestoreMutatingSession(mutate)
    with pytest.raises(RestoreOutcomeUnknownError) as caught:
        perform_restore(
            mutating,
            *mutate_ctx,
            mutate_preflight,
            executor=executor,
        )
    assert mutating.triggered
    assert caught.value.original_error_type is RuntimeError
    assert "post-verification failed" in str(caught.value)

    _create_empty_database(cluster.container, SCHEMA_MUTATE_DB)
    schema_mutate_ctx = _context(cluster, workdir, restore_db=SCHEMA_MUTATE_DB)
    schema_mutate_preflight = preflight_restore(
        session,
        *schema_mutate_ctx,
        filename,
        mode=RestoreMode.STAGED,
        executor=executor,
    )

    def mutate_schema() -> None:
        _sql(
            cluster.container,
            SCHEMA_MUTATE_DB,
            f"CREATE OR REPLACE FUNCTION {FUNCTION_NAME}(x integer) "
            "RETURNS integer LANGUAGE sql IMMUTABLE AS 'SELECT x + 5';",
        )

    schema_mutating = PostRestoreMutatingSession(mutate_schema)
    with pytest.raises(RestoreOutcomeUnknownError) as schema_caught:
        perform_restore(
            schema_mutating,
            *schema_mutate_ctx,
            schema_mutate_preflight,
            executor=executor,
        )
    assert schema_mutating.triggered
    assert schema_caught.value.original_error_type is RuntimeError
    assert "post-verification failed" in str(schema_caught.value)
