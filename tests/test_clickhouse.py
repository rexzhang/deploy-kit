"""ClickHouse 全库备份与恢复纯逻辑测试 (fake client, 不连真实 ClickHouse)."""

import gzip
import io
import json
import re
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

import pytest

from deploy_kit.clickhouse import (
    BACKUP_FORMAT,
    ClickHouseRestoreMode,
    ClickHouseTableKind,
    apply_clickhouse_restore,
    create_clickhouse_backup,
    format_restore_preflight,
    load_backup_manifest,
    plan_clickhouse_restore,
    validate_backup_filename,
    validate_target_database,
    verify_backup_archive,
)
from deploy_kit.errors import ClickHouseBackupError, ValidationError

CH_VERSION = "26.12.7.8"
SOURCE_DB = "emo"
TARGET_DB = "emo_restore"
SOLAR_TABLE = "statistics_history_solar_system"
ALLIANCE_TABLE = "statistics_history_alliance"
VIEW_NAME = "stats_view"
SOLAR_ROWS = 2
ALLIANCE_ROWS = 1
SOLAR_DATA = b"native-solar"
ALLIANCE_DATA = b"native-alliance"
TABLE_REF_RE = re.compile(r"`([^`]+)`\.`([^`]+)`")
ENV_NAME = "dev"
INVALID_RESTORE_MODE = "invalid"
INVALID_APP = "bad app"
INVALID_ENV = "bad env"
INVALID_TARGET_DATABASE = "bad-name"
INVALID_ARCHIVE_NAME = "bad name.tar.gz"
EMPTY_DATABASE = ""
WRONG_CONFIRM = "wrong"
NO_CONFIRM = ""


@dataclass
class FakeResult:
    rows: list[tuple[Any, ...]]


class FakeConnection:
    def __init__(self) -> None:
        self.databases: set[str] = set()
        self.db_tables: dict[str, dict[str, str]] = {}
        self.ddl: dict[tuple[str, str], str] = {}
        self.raw_data: dict[tuple[str, str], bytes] = {}
        self.row_counts: dict[tuple[str, str], int] = {}
        self.insert_rows: dict[tuple[str, str], int] = {}
        self.parts: dict[str, list[tuple[str, int, int, int]]] = {}
        self.commands: list[str] = []
        self.queries: list[str] = []
        self.inserts: list[tuple[str, bytes]] = []
        self.stream_queries: list[str] = []
        self.insert_fmt: list[str | None] = []

    def _table_ref(self, text: str, *, required: bool = True) -> tuple[str, str] | None:
        match = TABLE_REF_RE.search(text)
        if match is None:
            if required:
                raise AssertionError(f"no table ref in: {text}")
            return None
        return match.group(1), match.group(2)

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> FakeResult:
        self.queries.append(sql)
        params = parameters or {}
        if sql == "SELECT version()":
            return FakeResult([(CH_VERSION,)])
        if "FROM system.tables" in sql:
            db = str(params["database"])
            rows = [
                (name, engine)
                for name, engine in sorted(self.db_tables.get(db, {}).items())
            ]
            return FakeResult(rows)
        if sql.startswith("SHOW CREATE TABLE"):
            db, table = self._table_ref(sql)
            return FakeResult([(self.ddl[(db, table)],)])
        if sql.startswith("SELECT count() FROM"):
            db, table = self._table_ref(sql)
            return FakeResult([(self.row_counts.get((db, table), 0),)])
        if "FROM system.databases" in sql:
            db = str(params["database"])
            return FakeResult([(db,)] if db in self.databases else [])
        if "FROM system.parts" in sql:
            db = str(params["database"])
            return FakeResult(self.parts.get(db, []))
        raise AssertionError(f"unexpected query: {sql}")

    def command(self, sql: str, parameters: dict[str, Any] | None = None) -> str:
        del parameters
        self.commands.append(sql)
        if sql.startswith("CREATE DATABASE"):
            match = re.search(r"`([^`]+)`", sql)
            assert match is not None
            self.databases.add(match.group(1))
            return ""
        if sql.startswith("DROP TABLE"):
            ref = self._table_ref(sql)
            assert ref is not None
            db, table = ref
            self.db_tables.setdefault(db, {}).pop(table, None)
            self.row_counts.pop((db, table), None)
            return ""
        if sql.startswith("CREATE"):
            ref = self._table_ref(sql)
            assert ref is not None
            db, table = ref
            engine = (
                "View"
                if sql.upper().startswith("CREATE VIEW")
                else "ReplacingMergeTree"
            )
            self.db_tables.setdefault(db, {})[table] = engine
            return ""
        raise AssertionError(f"unexpected command: {sql}")

    def raw_client(self) -> "FakeConnection":
        return self

    def raw_stream(self, query: str, *, fmt: str | None = None) -> BinaryIO:
        assert fmt == "Native"
        self.stream_queries.append(query)
        ref = self._table_ref(query)
        assert ref is not None
        return io.BytesIO(self.raw_data[ref])

    def raw_insert(
        self,
        table: str,
        *,
        insert_block: BinaryIO | None = None,
        fmt: str | None = None,
    ) -> object:
        assert fmt == "Native"
        assert insert_block is not None
        ref = self._table_ref(table)
        assert ref is not None
        self.insert_fmt.append(fmt)
        self.inserts.append((table, insert_block.read()))
        self.row_counts[ref] = self.insert_rows.get(ref, 0)
        return None


def _source_connection() -> FakeConnection:
    conn = FakeConnection()
    conn.databases = {SOURCE_DB}
    conn.db_tables = {
        SOURCE_DB: {
            SOLAR_TABLE: "ReplacingMergeTree",
            ALLIANCE_TABLE: "ReplacingMergeTree",
            VIEW_NAME: "View",
        }
    }
    conn.ddl = {
        (SOURCE_DB, SOLAR_TABLE): (
            f"CREATE TABLE `{SOURCE_DB}`.`{SOLAR_TABLE}` (ts DateTime) "
            "ENGINE = ReplacingMergeTree(ver, is_deleted)"
        ),
        (SOURCE_DB, ALLIANCE_TABLE): (
            f"CREATE TABLE `{SOURCE_DB}`.`{ALLIANCE_TABLE}` (ts DateTime) "
            "ENGINE = ReplacingMergeTree(ver, is_deleted)"
        ),
        (SOURCE_DB, VIEW_NAME): (
            f"CREATE VIEW `{SOURCE_DB}`.`{VIEW_NAME}` AS SELECT 1"
        ),
    }
    conn.raw_data = {
        (SOURCE_DB, SOLAR_TABLE): SOLAR_DATA,
        (SOURCE_DB, ALLIANCE_TABLE): ALLIANCE_DATA,
    }
    conn.row_counts = {
        (SOURCE_DB, SOLAR_TABLE): SOLAR_ROWS,
        (SOURCE_DB, ALLIANCE_TABLE): ALLIANCE_ROWS,
    }
    return conn


def test_backup_creates_full_archive_and_manifest(tmp_path: Path) -> None:
    source = _source_connection()
    manifest = create_clickhouse_backup(
        source,
        app="emo",
        env="dev",
        output_dir=tmp_path,
        database=SOURCE_DB,
    )

    assert manifest.format_version == BACKUP_FORMAT
    assert manifest.archive_name.startswith("emo-dev-clickhouse-")
    assert manifest.archive_name.endswith(".tar.gz")
    archive = tmp_path / manifest.archive_name
    sidecar = tmp_path / f"{manifest.archive_name}.manifest"
    assert archive.is_file() and sidecar.is_file()
    assert manifest.archive_bytes == archive.stat().st_size
    assert json.loads(sidecar.read_text(encoding="utf-8"))["stage"] == "dev"
    tables = {table.name: table for table in manifest.tables}
    assert set(tables) == {SOLAR_TABLE, ALLIANCE_TABLE, VIEW_NAME}
    assert tables[SOLAR_TABLE].kind is ClickHouseTableKind.TABLE
    assert tables[SOLAR_TABLE].rows == SOLAR_ROWS
    assert tables[VIEW_NAME].kind is ClickHouseTableKind.VIEW
    assert tables[VIEW_NAME].data_file is None
    assert tables[SOLAR_TABLE].data_sha256 is not None
    assert source.stream_queries
    assert all("FORMAT" not in query for query in source.stream_queries)

    with tarfile.open(archive, "r:gz") as tar:
        names = set(tar.getnames())
        assert "manifest.json" in names
        manifest_member = tar.extractfile("manifest.json")
        assert manifest_member is not None
        inner = json.loads(manifest_member.read().decode("utf-8"))
        assert inner["stage"] == "dev"
        for table in manifest.tables:
            assert table.sql_file in names
            if table.data_file is not None:
                assert table.data_file in names
        data_file = tables[SOLAR_TABLE].data_file
        assert data_file is not None
        extracted = tar.extractfile(data_file)
        assert extracted is not None
        with gzip.GzipFile(fileobj=extracted) as stream:
            assert stream.read() == SOLAR_DATA

    loaded = load_backup_manifest(tmp_path, manifest.archive_name)
    assert loaded == manifest
    verify_backup_archive(tmp_path, manifest)


def test_verify_backup_rejects_missing_manifest_and_tampered_archive(
    tmp_path: Path,
) -> None:
    source = _source_connection()
    manifest = create_clickhouse_backup(
        source,
        app="emo",
        env="dev",
        output_dir=tmp_path,
        database=SOURCE_DB,
    )
    archive = tmp_path / manifest.archive_name
    archive.write_bytes(archive.read_bytes() + b"x")
    with pytest.raises(ClickHouseBackupError):
        verify_backup_archive(tmp_path, manifest)

    (tmp_path / f"{manifest.archive_name}.manifest").unlink()
    with pytest.raises(ClickHouseBackupError):
        load_backup_manifest(tmp_path, manifest.archive_name)


def test_restore_plan_and_apply_to_empty_target(tmp_path: Path) -> None:
    source = _source_connection()
    manifest = create_clickhouse_backup(
        source,
        app="emo",
        env="dev",
        output_dir=tmp_path,
        database=SOURCE_DB,
    )
    target = FakeConnection()
    target.insert_rows = {
        (TARGET_DB, SOLAR_TABLE): SOLAR_ROWS,
        (TARGET_DB, ALLIANCE_TABLE): ALLIANCE_ROWS,
    }
    plan = plan_clickhouse_restore(
        target,
        tmp_path,
        manifest.archive_name,
        target_database=TARGET_DB,
        mode=ClickHouseRestoreMode.EMPTY_TARGET,
    )
    assert plan.target_exists is False
    assert plan.existing_tables == ()
    assert len(plan.fingerprint) == 64

    before = list(target.commands)
    queries_before = list(target.queries)
    with pytest.raises(ValidationError, match="--confirm"):
        apply_clickhouse_restore(
            target, backup_dir=tmp_path, plan=plan, confirm=NO_CONFIRM
        )
    with pytest.raises(ValidationError, match="指纹不匹配"):
        apply_clickhouse_restore(
            target, backup_dir=tmp_path, plan=plan, confirm=WRONG_CONFIRM
        )
    assert target.commands == before
    assert target.queries == queries_before

    result = apply_clickhouse_restore(
        target, backup_dir=tmp_path, plan=plan, confirm=plan.fingerprint
    )
    assert result.target_database == TARGET_DB
    assert result.row_counts == (
        (ALLIANCE_TABLE, ALLIANCE_ROWS),
        (SOLAR_TABLE, SOLAR_ROWS),
    )
    assert any("CREATE DATABASE" in command for command in target.commands)
    assert all("DROP TABLE" not in command for command in target.commands)
    inserted = {ref: data for ref, data in target.inserts}
    assert inserted[f"`{TARGET_DB}`.`{SOLAR_TABLE}`"] == SOLAR_DATA
    assert inserted[f"`{TARGET_DB}`.`{ALLIANCE_TABLE}`"] == ALLIANCE_DATA
    create_commands = [c for c in target.commands if c.startswith("CREATE TABLE")]
    view_commands = [c for c in target.commands if c.startswith("CREATE VIEW")]
    assert len(create_commands) == 2
    assert len(view_commands) == 1
    assert f"`{TARGET_DB}`" in create_commands[0]
    assert f"`{TARGET_DB}`" in view_commands[0]


def test_restore_in_place_requires_matching_table_set_and_drops_views_first(
    tmp_path: Path,
) -> None:
    source = _source_connection()
    manifest = create_clickhouse_backup(
        source,
        app="emo",
        env="dev",
        output_dir=tmp_path,
        database=SOURCE_DB,
    )
    target = FakeConnection()
    target.databases = {SOURCE_DB}
    target.db_tables = {
        SOURCE_DB: {
            SOLAR_TABLE: "ReplacingMergeTree",
            ALLIANCE_TABLE: "ReplacingMergeTree",
            VIEW_NAME: "View",
        }
    }
    target.row_counts = {
        (SOURCE_DB, SOLAR_TABLE): SOLAR_ROWS,
        (SOURCE_DB, ALLIANCE_TABLE): ALLIANCE_ROWS,
    }
    target.insert_rows = dict(target.row_counts)
    with pytest.raises(ClickHouseBackupError):
        plan_clickhouse_restore(
            target,
            tmp_path,
            manifest.archive_name,
            target_database=SOURCE_DB,
            mode=ClickHouseRestoreMode.EMPTY_TARGET,
        )
    plan = plan_clickhouse_restore(
        target,
        tmp_path,
        manifest.archive_name,
        target_database=SOURCE_DB,
        mode=ClickHouseRestoreMode.IN_PLACE,
    )
    assert plan.target_exists is True
    result = apply_clickhouse_restore(
        target, backup_dir=tmp_path, plan=plan, confirm=plan.fingerprint
    )
    assert result.row_counts == (
        (ALLIANCE_TABLE, ALLIANCE_ROWS),
        (SOLAR_TABLE, SOLAR_ROWS),
    )
    drop_indexes = [
        index
        for index, command in enumerate(target.commands)
        if command.startswith("DROP TABLE")
    ]
    assert len(drop_indexes) == 3
    assert "stats_view" in target.commands[drop_indexes[0]]


def test_backup_rejects_missing_database_tables(tmp_path: Path) -> None:
    conn = FakeConnection()
    conn.databases = {SOURCE_DB}
    with pytest.raises(ClickHouseBackupError):
        create_clickhouse_backup(
            conn,
            app="emo",
            env="dev",
            output_dir=tmp_path,
            database=SOURCE_DB,
        )


def test_plan_restore_rejects_invalid_mode(tmp_path: Path) -> None:
    source = _source_connection()
    manifest = create_clickhouse_backup(
        source,
        app="emo",
        env="dev",
        output_dir=tmp_path,
        database=SOURCE_DB,
    )
    target = FakeConnection()
    with pytest.raises(ValidationError, match="invalid restore mode"):
        plan_clickhouse_restore(
            target,
            tmp_path,
            manifest.archive_name,
            target_database=TARGET_DB,
            mode=INVALID_RESTORE_MODE,  # type: ignore[arg-type]
        )
    assert target.queries == []


def test_public_validators_raise_validation_error() -> None:
    with pytest.raises(ValidationError, match="备份归档文件名非法"):
        validate_backup_filename(INVALID_ARCHIVE_NAME)
    with pytest.raises(ValidationError, match="目标数据库名非法"):
        validate_target_database(INVALID_TARGET_DATABASE)


def test_backup_validation_errors_fail_before_io(tmp_path: Path) -> None:
    source = _source_connection()
    for app, env, database in (
        (INVALID_APP, SOURCE_DB, SOURCE_DB),
        (SOURCE_DB, INVALID_ENV, SOURCE_DB),
        (SOURCE_DB, SOURCE_DB, EMPTY_DATABASE),
    ):
        with pytest.raises(ValidationError):
            create_clickhouse_backup(
                source,
                app=app,
                env=env,
                output_dir=tmp_path,
                database=database,
            )
    assert source.queries == []
    assert source.commands == []
    assert list(tmp_path.iterdir()) == []


def test_format_restore_preflight_reports_table_rows_and_mode(tmp_path: Path) -> None:
    source = _source_connection()
    manifest = create_clickhouse_backup(
        source,
        app="emo",
        env="dev",
        output_dir=tmp_path,
        database=SOURCE_DB,
    )
    target = FakeConnection()
    target.databases = {TARGET_DB}
    target.db_tables = {
        TARGET_DB: {
            SOLAR_TABLE: "ReplacingMergeTree",
            ALLIANCE_TABLE: "ReplacingMergeTree",
            VIEW_NAME: "View",
        }
    }
    target.row_counts = {
        (TARGET_DB, SOLAR_TABLE): SOLAR_ROWS,
        (TARGET_DB, ALLIANCE_TABLE): ALLIANCE_ROWS,
    }
    plan = plan_clickhouse_restore(
        target,
        tmp_path,
        manifest.archive_name,
        target_database=TARGET_DB,
        mode=ClickHouseRestoreMode.IN_PLACE,
    )
    text = format_restore_preflight(plan)
    assert text == (
        f"ClickHouse restore preflight: {manifest.archive_name}\n"
        f"source database: {SOURCE_DB}\n"
        f"target database: {TARGET_DB}\n"
        f"tables: {len(manifest.tables)} "
        f"(data tables rows: {SOLAR_ROWS + ALLIANCE_ROWS})\n"
        "target exists: True; existing tables: 3\n"
        "mode: in-place\n"
        f"fingerprint: {plan.fingerprint}\n"
    )


def test_plan_restore_rejects_target_database_before_io(tmp_path: Path) -> None:
    source = _source_connection()
    manifest = create_clickhouse_backup(
        source,
        app=SOURCE_DB,
        env=ENV_NAME,
        output_dir=tmp_path,
        database=SOURCE_DB,
    )
    target = FakeConnection()
    with pytest.raises(ValidationError, match="目标数据库名非法"):
        plan_clickhouse_restore(
            target,
            tmp_path,
            manifest.archive_name,
            target_database=INVALID_TARGET_DATABASE,
            mode=ClickHouseRestoreMode.EMPTY_TARGET,
        )
    assert target.queries == []
    with pytest.raises(ValidationError, match="备份归档文件名非法"):
        load_backup_manifest(tmp_path, INVALID_ARCHIVE_NAME)
