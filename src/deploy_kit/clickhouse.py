"""ClickHouse whole-database backup, archive verification and restore."""

import gzip
import hashlib
import json
import os
import re
import shutil
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, BinaryIO, Protocol, cast

from deploy_kit.errors import ClickHouseBackupError, ValidationError

__all__ = [
    "BACKUP_FORMAT",
    "CHUNK_SIZE",
    "ClickHouseBackupManifest",
    "ClickHouseBackupTable",
    "ClickHouseQueryResult",
    "ClickHouseRestoreMode",
    "ClickHouseRestorePlan",
    "ClickHouseRestoreResult",
    "ClickHouseSession",
    "ClickHouseTableKind",
    "RawClickHouseClient",
    "apply_clickhouse_restore",
    "create_clickhouse_backup",
    "format_restore_preflight",
    "load_backup_manifest",
    "plan_clickhouse_restore",
    "validate_backup_filename",
    "validate_target_database",
    "verify_backup_archive",
]

BACKUP_FORMAT = 1
CHUNK_SIZE = 1024 * 1024

_ARCHIVE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.tar\.gz$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_TARGET_DATABASE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_TABLE_SQL_RE = re.compile(r"^tables/\d{4}\.sql$")
_TABLE_DATA_RE = re.compile(r"^tables/\d{4}\.native\.gz$")
_SCHEMA_ONLY_ENGINES = frozenset(
    {"View", "MaterializedView", "LiveView", "WindowView", "Dictionary"}
)


class ClickHouseTableKind(StrEnum):
    TABLE = "table"
    VIEW = "view"


class ClickHouseRestoreMode(StrEnum):
    EMPTY_TARGET = "empty-target"
    IN_PLACE = "in-place"


class ClickHouseQueryResult(Protocol):
    """Minimal result surface returned by ClickHouseSession.query."""

    @property
    def rows(self) -> Sequence[Sequence[Any]]: ...


class RawClickHouseClient(Protocol):
    """Raw streaming interface used for Native format transfer."""

    def raw_stream(self, query: str, *, fmt: str | None = None) -> BinaryIO: ...

    def raw_insert(
        self,
        table: str,
        *,
        insert_block: BinaryIO | None = None,
        fmt: str | None = None,
    ) -> object: ...


class ClickHouseSession(Protocol):
    """ClickHouse query, command and raw-streaming interface."""

    def query(
        self,
        sql: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> ClickHouseQueryResult: ...

    def command(
        self,
        sql: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> object: ...

    def raw_client(self) -> RawClickHouseClient: ...


@dataclass(frozen=True, slots=True)
class ClickHouseBackupTable:
    name: str
    engine: str
    kind: ClickHouseTableKind
    rows: int
    sql_file: str
    data_file: str | None
    sql_sha256: str
    data_sha256: str | None
    data_bytes: int | None


@dataclass(frozen=True, slots=True)
class ClickHouseBackupManifest:
    format_version: int
    app: str
    env: str
    source_database: str
    clickhouse_version: str
    created_at: str
    tables: tuple[ClickHouseBackupTable, ...]
    archive_name: str
    archive_sha256: str
    archive_bytes: int


@dataclass(frozen=True, slots=True)
class ClickHouseRestorePlan:
    manifest: ClickHouseBackupManifest
    target_database: str
    mode: ClickHouseRestoreMode
    target_exists: bool
    existing_tables: tuple[tuple[str, str], ...]
    fingerprint: str


@dataclass(frozen=True, slots=True)
class ClickHouseRestoreResult:
    target_database: str
    row_counts: tuple[tuple[str, int], ...]


def _quote_identifier(name: str) -> str:
    if not name or "\x00" in name:
        raise ClickHouseBackupError("非法 ClickHouse 标识符")
    return "`" + name.replace("`", "``") + "`"


def validate_target_database(name: str) -> str:
    if not _TARGET_DATABASE_RE.fullmatch(name):
        raise ValidationError(f"目标数据库名非法: {name!r}")
    return name


def validate_backup_filename(name: str) -> str:
    if not _ARCHIVE_NAME_RE.fullmatch(name):
        raise ValidationError(f"备份归档文件名非法: {name!r}")
    return name


def _require_str(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise ClickHouseBackupError(f"备份清单字段无效: {key}")
    return value


def _require_int(data: dict[str, Any], key: str) -> int:
    value = data.get(key)
    if type(value) is not int or value < 0:
        raise ClickHouseBackupError(f"备份清单字段无效: {key}")
    return value


def _require_sha(data: dict[str, Any], key: str) -> str:
    value = _require_str(data, key)
    if not _SHA256_RE.fullmatch(value):
        raise ClickHouseBackupError(f"备份清单校验和无效: {key}")
    return value


def _text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8")
    return str(value)


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_file(path: Path) -> None:
    with path.open("rb") as stream:
        os.fsync(stream.fileno())


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        try:
            os.fsync(fd)
        except OSError:
            pass
    finally:
        os.close(fd)


def _base_payload(
    *,
    app: str,
    env: str,
    source_database: str,
    clickhouse_version: str,
    created_at: str,
    tables: tuple[ClickHouseBackupTable, ...],
) -> dict[str, Any]:
    return {
        "format": BACKUP_FORMAT,
        "app": app,
        "stage": env,
        "source_database": source_database,
        "clickhouse_version": clickhouse_version,
        "created_at": created_at,
        "tables": [
            {
                "name": table.name,
                "engine": table.engine,
                "kind": table.kind.value,
                "rows": table.rows,
                "sql_file": table.sql_file,
                "data_file": table.data_file,
                "sql_sha256": table.sql_sha256,
                "data_sha256": table.data_sha256,
                "data_bytes": table.data_bytes,
            }
            for table in tables
        ],
    }


def _manifest_base_from_object(
    manifest: ClickHouseBackupManifest,
) -> dict[str, Any]:
    return _base_payload(
        app=manifest.app,
        env=manifest.env,
        source_database=manifest.source_database,
        clickhouse_version=manifest.clickhouse_version,
        created_at=manifest.created_at,
        tables=manifest.tables,
    )


def _dump_manifest(payload: Mapping[str, object]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _parse_table(raw: object) -> ClickHouseBackupTable:
    if not isinstance(raw, dict):
        raise ClickHouseBackupError("备份清单表条目格式无效")
    name = _require_str(raw, "name")
    engine = _require_str(raw, "engine")
    raw_kind = _require_str(raw, "kind")
    try:
        kind = ClickHouseTableKind(raw_kind)
    except ValueError:
        raise ClickHouseBackupError(f"备份清单表类型无效: {raw_kind!r}") from None
    rows = _require_int(raw, "rows")
    sql_file = _require_str(raw, "sql_file")
    if not _TABLE_SQL_RE.fullmatch(sql_file):
        raise ClickHouseBackupError(f"备份清单 SQL 文件路径非法: {sql_file!r}")
    sql_sha = _require_sha(raw, "sql_sha256")
    if kind is ClickHouseTableKind.VIEW:
        if (
            raw.get("data_file") is not None
            or raw.get("data_sha256") is not None
            or raw.get("data_bytes") is not None
        ):
            raise ClickHouseBackupError(f"视图 {name} 不应包含数据文件")
        data_file: str | None = None
        data_sha: str | None = None
        data_bytes: int | None = None
    else:
        data_file = _require_str(raw, "data_file")
        if not _TABLE_DATA_RE.fullmatch(data_file):
            raise ClickHouseBackupError(f"备份清单数据文件路径非法: {data_file!r}")
        data_sha = _require_sha(raw, "data_sha256")
        data_bytes = _require_int(raw, "data_bytes")
    return ClickHouseBackupTable(
        name=name,
        engine=engine,
        kind=kind,
        rows=rows,
        sql_file=sql_file,
        data_file=data_file,
        sql_sha256=sql_sha,
        data_sha256=data_sha,
        data_bytes=data_bytes,
    )


def load_backup_manifest(
    backup_dir: Path, archive_name: str
) -> ClickHouseBackupManifest:
    archive_name = validate_backup_filename(archive_name)
    manifest_path = backup_dir / f"{archive_name}.manifest"
    try:
        raw_text = manifest_path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ClickHouseBackupError(f"备份清单不存在: {manifest_path.name}") from exc
    except OSError as exc:
        raise ClickHouseBackupError(f"读取备份清单失败: {type(exc).__name__}") from exc
    try:
        raw = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ClickHouseBackupError("备份清单不是有效 JSON") from exc
    if not isinstance(raw, dict):
        raise ClickHouseBackupError("备份清单顶层必须是对象")
    if _require_int(raw, "format") != BACKUP_FORMAT:
        raise ClickHouseBackupError("不支持的备份格式版本")
    app = _require_str(raw, "app")
    env = _require_str(raw, "stage")
    if not _NAME_RE.fullmatch(app) or not _NAME_RE.fullmatch(env):
        raise ClickHouseBackupError("备份清单 app/stage 非法")
    source_database = _require_str(raw, "source_database")
    clickhouse_version = _require_str(raw, "clickhouse_version")
    created_at = _require_str(raw, "created_at")
    tables_raw = raw.get("tables")
    if not isinstance(tables_raw, list) or not tables_raw:
        raise ClickHouseBackupError("备份清单缺少表列表")
    tables = tuple(_parse_table(entry) for entry in tables_raw)
    names = [table.name for table in tables]
    if len(set(names)) != len(names):
        raise ClickHouseBackupError("备份清单存在重复表名")
    files = [table.sql_file for table in tables]
    files.extend(table.data_file for table in tables if table.data_file is not None)
    if len(set(files)) != len(files):
        raise ClickHouseBackupError("备份清单存在重复文件路径")
    archive_in_manifest = _require_str(raw, "archive_name")
    if archive_in_manifest != archive_name:
        raise ClickHouseBackupError("备份清单归档文件名不匹配")
    return ClickHouseBackupManifest(
        format_version=BACKUP_FORMAT,
        app=app,
        env=env,
        source_database=source_database,
        clickhouse_version=clickhouse_version,
        created_at=created_at,
        tables=tables,
        archive_name=archive_name,
        archive_sha256=_require_sha(raw, "archive_sha256"),
        archive_bytes=_require_int(raw, "archive_bytes"),
    )


def _expected_members(manifest: ClickHouseBackupManifest) -> dict[str, str | None]:
    expected: dict[str, str | None] = {"manifest.json": None}
    for table in manifest.tables:
        expected[table.sql_file] = table.sql_sha256
        if table.data_file is not None:
            if table.data_sha256 is None:
                raise ClickHouseBackupError(f"表 {table.name} 缺少数据校验和")
            expected[table.data_file] = table.data_sha256
    return expected


def _process_archive(
    backup_dir: Path,
    manifest: ClickHouseBackupManifest,
    *,
    extract_to: Path | None = None,
) -> None:
    archive_path = backup_dir / manifest.archive_name
    if not archive_path.is_file():
        raise ClickHouseBackupError(f"备份归档不存在: {manifest.archive_name}")
    if archive_path.stat().st_size != manifest.archive_bytes:
        raise ClickHouseBackupError("备份归档大小与清单不一致")
    if _sha256_path(archive_path) != manifest.archive_sha256:
        raise ClickHouseBackupError("备份归档 SHA-256 与清单不一致")
    expected = _expected_members(manifest)
    base_payload = _manifest_base_from_object(manifest)
    seen: set[str] = set()
    try:
        with tarfile.open(archive_path, "r:gz") as archive:
            for member in archive:
                if not member.isfile():
                    raise ClickHouseBackupError(
                        f"备份归档包含非普通文件: {member.name}"
                    )
                name = member.name
                if name not in expected:
                    raise ClickHouseBackupError(f"备份归档包含未声明文件: {name}")
                if name in seen:
                    raise ClickHouseBackupError(f"备份归档包含重复文件: {name}")
                stream = archive.extractfile(member)
                if stream is None:
                    raise ClickHouseBackupError(f"无法读取归档文件: {name}")
                if name == "manifest.json":
                    try:
                        inner = json.loads(stream.read().decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise ClickHouseBackupError(
                            "归档内嵌清单不是有效 JSON"
                        ) from exc
                    if inner != base_payload:
                        raise ClickHouseBackupError("归档内嵌清单与侧车清单不一致")
                    seen.add(name)
                    continue
                target = extract_to / name if extract_to is not None else None
                target_stream: BinaryIO | None = None
                if target is not None:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target_stream = target.open("wb")
                digest = hashlib.sha256()
                try:
                    while chunk := stream.read(CHUNK_SIZE):
                        digest.update(chunk)
                        if target_stream is not None:
                            target_stream.write(chunk)
                finally:
                    if target_stream is not None:
                        target_stream.close()
                if digest.hexdigest() != expected[name]:
                    raise ClickHouseBackupError(f"备份归档文件校验失败: {name}")
                seen.add(name)
    except (tarfile.TarError, OSError) as exc:
        raise ClickHouseBackupError(f"读取备份归档失败: {type(exc).__name__}") from exc
    missing = set(expected) - seen
    if missing:
        raise ClickHouseBackupError(f"备份归档缺少文件: {', '.join(sorted(missing))}")


def verify_backup_archive(backup_dir: Path, manifest: ClickHouseBackupManifest) -> None:
    _process_archive(backup_dir, manifest)


def _table_rows(conn: ClickHouseSession, database: str, table_name: str) -> int:
    qdb = _quote_identifier(database)
    qtable = _quote_identifier(table_name)
    result = conn.query(f"SELECT count() FROM {qdb}.{qtable}")
    rows = result.rows
    if not rows:
        raise ClickHouseBackupError(f"无法统计表行数: {table_name}")
    return int(rows[0][0])


def _show_create(conn: ClickHouseSession, database: str, table_name: str) -> str:
    qdb = _quote_identifier(database)
    qtable = _quote_identifier(table_name)
    result = conn.query(f"SHOW CREATE TABLE {qdb}.{qtable}")
    rows = result.rows
    if not rows:
        raise ClickHouseBackupError(f"无法读取建表语句: {table_name}")
    ddl = _text(rows[0][0]).strip()
    if ddl.endswith(";"):
        ddl = ddl[:-1].rstrip()
    return ddl


def _write_table_data(
    raw_client: RawClickHouseClient,
    database: str,
    table_name: str,
    data_path: Path,
) -> None:
    qdb = _quote_identifier(database)
    qtable = _quote_identifier(table_name)
    stream = raw_client.raw_stream(f"SELECT * FROM {qdb}.{qtable}", fmt="Native")
    try:
        with gzip.open(data_path, "wb", compresslevel=6) as gz:
            while chunk := stream.read(CHUNK_SIZE):
                gz.write(chunk)
    finally:
        stream.close()
    _fsync_file(data_path)


def _write_archive(
    staging: Path,
    archive_path: Path,
    manifest_path: Path,
) -> tuple[str, int]:
    archive_name = archive_path.name
    temp_archive = archive_path.with_name(f".{archive_name}.tmp-{os.getpid()}")
    try:
        with tarfile.open(temp_archive, "w:gz", compresslevel=6) as archive:
            for path in sorted(staging.rglob("*")):
                if path.is_file():
                    archive.add(
                        path,
                        arcname=path.relative_to(staging).as_posix(),
                        recursive=False,
                    )
        _fsync_file(temp_archive)
        archive_sha = _sha256_path(temp_archive)
        archive_bytes = temp_archive.stat().st_size
        if archive_path.exists() or manifest_path.exists():
            raise ClickHouseBackupError(f"备份文件已存在: {archive_name}")
        os.replace(temp_archive, archive_path)
        return archive_sha, archive_bytes
    except BaseException:
        temp_archive.unlink(missing_ok=True)
        raise


def create_clickhouse_backup(
    conn: ClickHouseSession,
    *,
    app: str,
    env: str,
    output_dir: Path,
    database: str,
) -> ClickHouseBackupManifest:
    if not _NAME_RE.fullmatch(app) or not _NAME_RE.fullmatch(env):
        raise ValidationError("app/stage 名称非法")
    if not database:
        raise ValidationError("ClickHouse 数据库名不能为空")
    output_dir.mkdir(parents=True, exist_ok=True)
    if not output_dir.is_dir():
        raise ClickHouseBackupError("备份输出路径不是目录")
    archive_name = (
        f"{app}-{env}-clickhouse-"
        f"{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}.tar.gz"
    )
    archive_path = output_dir / archive_name
    manifest_path = output_dir / f"{archive_name}.manifest"
    if archive_path.exists() or manifest_path.exists():
        raise ClickHouseBackupError(f"备份文件已存在: {archive_name}")
    version_rows = conn.query("SELECT version()").rows
    if not version_rows:
        raise ClickHouseBackupError("无法读取 ClickHouse 版本")
    version = _text(version_rows[0][0])
    table_rows = conn.query(
        "SELECT name, engine FROM system.tables "
        "WHERE database = {database:String} ORDER BY name",
        {"database": database},
    ).rows
    if not table_rows:
        raise ClickHouseBackupError(f"ClickHouse 数据库没有表: {database}")
    schema_entries = [(_text(row[0]), _text(row[1])) for row in table_rows]
    raw_client = conn.raw_client()
    staging = Path(tempfile.mkdtemp(prefix=".clickhouse-backup-", dir=output_dir))
    try:
        tables_dir = staging / "tables"
        tables_dir.mkdir()
        tables: list[ClickHouseBackupTable] = []
        for index, (table_name, engine) in enumerate(schema_entries):
            kind = (
                ClickHouseTableKind.VIEW
                if engine in _SCHEMA_ONLY_ENGINES
                else ClickHouseTableKind.TABLE
            )
            sql_file = f"tables/{index:04d}.sql"
            sql_bytes = _show_create(conn, database, table_name).encode("utf-8")
            sql_path = staging / sql_file
            sql_path.write_bytes(sql_bytes)
            _fsync_file(sql_path)
            sql_sha = hashlib.sha256(sql_bytes).hexdigest()
            rows = 0
            data_file: str | None = None
            data_sha: str | None = None
            data_bytes: int | None = None
            if kind is ClickHouseTableKind.TABLE:
                rows = _table_rows(conn, database, table_name)
                data_file = f"tables/{index:04d}.native.gz"
                data_path = staging / data_file
                _write_table_data(raw_client, database, table_name, data_path)
                data_sha = _sha256_path(data_path)
                data_bytes = data_path.stat().st_size
            tables.append(
                ClickHouseBackupTable(
                    name=table_name,
                    engine=engine,
                    kind=kind,
                    rows=rows,
                    sql_file=sql_file,
                    data_file=data_file,
                    sql_sha256=sql_sha,
                    data_sha256=data_sha,
                    data_bytes=data_bytes,
                )
            )
        table_tuple = tuple(tables)
        created_at = datetime.now(UTC).isoformat()
        base_payload = _base_payload(
            app=app,
            env=env,
            source_database=database,
            clickhouse_version=version,
            created_at=created_at,
            tables=table_tuple,
        )
        inner_manifest = staging / "manifest.json"
        inner_manifest.write_text(_dump_manifest(base_payload), encoding="utf-8")
        _fsync_file(inner_manifest)
        archive_sha, archive_bytes = _write_archive(
            staging, archive_path, manifest_path
        )
        sidecar_payload = {
            **base_payload,
            "archive_name": archive_name,
            "archive_sha256": archive_sha,
            "archive_bytes": archive_bytes,
        }
        temp_manifest = output_dir / f".{archive_name}.manifest.tmp-{os.getpid()}"
        try:
            temp_manifest.write_text(_dump_manifest(sidecar_payload), encoding="utf-8")
            _fsync_file(temp_manifest)
            os.replace(temp_manifest, manifest_path)
        except BaseException:
            temp_manifest.unlink(missing_ok=True)
            archive_path.unlink(missing_ok=True)
            raise
        _fsync_dir(output_dir)
        return ClickHouseBackupManifest(
            format_version=BACKUP_FORMAT,
            app=app,
            env=env,
            source_database=database,
            clickhouse_version=version,
            created_at=created_at,
            tables=table_tuple,
            archive_name=archive_name,
            archive_sha256=archive_sha,
            archive_bytes=archive_bytes,
        )
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _target_state(
    conn: ClickHouseSession, target_database: str
) -> tuple[bool, tuple[tuple[str, str], ...], tuple[tuple[str, int, int, int], ...]]:
    exists_rows = conn.query(
        "SELECT name FROM system.databases " "WHERE name = {database:String}",
        {"database": target_database},
    ).rows
    exists = bool(exists_rows)
    table_rows = conn.query(
        "SELECT name, engine FROM system.tables "
        "WHERE database = {database:String} ORDER BY name",
        {"database": target_database},
    ).rows
    tables = tuple((_text(row[0]), _text(row[1])) for row in table_rows)
    part_rows = conn.query(
        "SELECT table, sum(rows), sum(bytes_on_disk), count() "
        "FROM system.parts WHERE database = {database:String} AND active "
        "GROUP BY table ORDER BY table",
        {"database": target_database},
    ).rows
    parts = tuple(
        (
            _text(row[0]),
            int(row[1] or 0),
            int(row[2] or 0),
            int(row[3] or 0),
        )
        for row in part_rows
    )
    return exists, tables, parts


def _restore_fingerprint(
    manifest: ClickHouseBackupManifest,
    target_database: str,
    mode: ClickHouseRestoreMode,
    state: tuple[
        bool, tuple[tuple[str, str], ...], tuple[tuple[str, int, int, int], ...]
    ],
) -> str:
    exists, tables, parts = state
    payload = {
        "format": BACKUP_FORMAT,
        "archive_name": manifest.archive_name,
        "archive_sha256": manifest.archive_sha256,
        "target_database": target_database,
        "in_place": mode is ClickHouseRestoreMode.IN_PLACE,
        "target_exists": exists,
        "existing_tables": [[name, engine] for name, engine in tables],
        "existing_parts": [
            [name, rows, bytes_on_disk, part_count]
            for name, rows, bytes_on_disk, part_count in parts
        ],
    }
    raw = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def plan_clickhouse_restore(
    conn: ClickHouseSession,
    backup_dir: Path,
    archive_name: str,
    *,
    target_database: str,
    mode: ClickHouseRestoreMode,
) -> ClickHouseRestorePlan:
    try:
        selected_mode = ClickHouseRestoreMode(mode)
    except ValueError:
        raise ValidationError("invalid restore mode") from None
    target_database = validate_target_database(target_database)
    manifest = load_backup_manifest(backup_dir, archive_name)
    verify_backup_archive(backup_dir, manifest)
    state = _target_state(conn, target_database)
    existing_tables = state[1]
    existing_names = {name for name, _engine in existing_tables}
    backup_names = {table.name for table in manifest.tables}
    if existing_names:
        if selected_mode is not ClickHouseRestoreMode.IN_PLACE:
            raise ClickHouseBackupError(
                f"目标数据库 {target_database} 已有表，拒绝覆盖；"
                "请使用空库或显式 --in-place"
            )
        if existing_names != backup_names:
            raise ClickHouseBackupError(
                f"目标数据库 {target_database} 表集合与备份不一致，拒绝覆盖"
            )
    fingerprint = _restore_fingerprint(manifest, target_database, selected_mode, state)
    return ClickHouseRestorePlan(
        manifest=manifest,
        target_database=target_database,
        mode=selected_mode,
        target_exists=state[0],
        existing_tables=existing_tables,
        fingerprint=fingerprint,
    )


def _retarget_ddl(ddl: str, source_database: str, target_database: str) -> str:
    ddl = ddl.strip()
    if ddl.endswith(";"):
        ddl = ddl[:-1].rstrip()
    if source_database == target_database:
        return ddl
    source_pattern = re.compile(
        rf"(?<![A-Za-z0-9_$])(?:`{re.escape(source_database)}`|{re.escape(source_database)})\."
    )
    replacement = f"{_quote_identifier(target_database)}."
    result, count = source_pattern.subn(replacement, ddl)
    if count == 0:
        raise ClickHouseBackupError("无法将建表语句重定向到目标数据库")
    return result


def _read_ddl(path: Path, source_database: str, target_database: str) -> str:
    try:
        ddl = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ClickHouseBackupError(f"读取建表语句失败: {type(exc).__name__}") from exc
    return _retarget_ddl(ddl, source_database, target_database)


def _apply_table_ddl(
    conn: ClickHouseSession,
    extracted: Path,
    manifest: ClickHouseBackupManifest,
    tables: Sequence[ClickHouseBackupTable],
    target_database: str,
) -> None:
    for table in tables:
        ddl = _read_ddl(
            extracted / table.sql_file,
            manifest.source_database,
            target_database,
        )
        conn.command(ddl)


def format_restore_preflight(plan: ClickHouseRestorePlan) -> str:
    """Format a read-only ClickHouse restore preflight report."""
    manifest = plan.manifest
    total_rows = sum(
        table.rows
        for table in manifest.tables
        if table.kind is ClickHouseTableKind.TABLE
    )
    lines = [
        f"ClickHouse restore preflight: {manifest.archive_name}",
        f"source database: {manifest.source_database}",
        f"target database: {plan.target_database}",
        f"tables: {len(manifest.tables)} (data tables rows: {total_rows})",
        (
            f"target exists: {plan.target_exists}; "
            f"existing tables: {len(plan.existing_tables)}"
        ),
        f"mode: {plan.mode.value}",
        f"fingerprint: {plan.fingerprint}",
    ]
    return "\n".join(lines) + "\n"


def apply_clickhouse_restore(
    conn: ClickHouseSession,
    *,
    backup_dir: Path,
    plan: ClickHouseRestorePlan,
    confirm: str,
) -> ClickHouseRestoreResult:
    if not confirm:
        raise ValidationError("restore --apply 需要 --confirm <指纹>")
    if confirm != plan.fingerprint:
        raise ValidationError("恢复确认指纹不匹配；请重新运行预检")
    state = _target_state(conn, plan.target_database)
    current_fingerprint = _restore_fingerprint(
        plan.manifest, plan.target_database, plan.mode, state
    )
    if current_fingerprint != plan.fingerprint:
        raise ClickHouseBackupError("恢复目标状态在确认后发生变化；请重新运行预检")
    manifest = plan.manifest
    target_q = _quote_identifier(plan.target_database)
    with tempfile.TemporaryDirectory(prefix="clickhouse-restore-") as temp_name:
        extracted = Path(temp_name)
        _process_archive(backup_dir, manifest, extract_to=extracted)
        if not plan.target_exists:
            conn.command(f"CREATE DATABASE IF NOT EXISTS {target_q}")
        views = [name for name, engine in state[1] if engine in _SCHEMA_ONLY_ENGINES]
        base_tables = [
            name for name, engine in state[1] if engine not in _SCHEMA_ONLY_ENGINES
        ]
        for name in [*views, *base_tables]:
            conn.command(f"DROP TABLE IF EXISTS {target_q}.{_quote_identifier(name)}")
        base_backup = [
            table
            for table in manifest.tables
            if table.kind is ClickHouseTableKind.TABLE
        ]
        view_backup = [
            table for table in manifest.tables if table.kind is ClickHouseTableKind.VIEW
        ]
        _apply_table_ddl(conn, extracted, manifest, base_backup, plan.target_database)
        raw_client = conn.raw_client()
        for table in base_backup:
            if table.data_file is None:
                raise ClickHouseBackupError(f"表 {table.name} 缺少数据文件")
            if table.rows == 0:
                continue
            data_path = extracted / table.data_file
            table_ref = f"{target_q}.{_quote_identifier(table.name)}"
            try:
                with gzip.open(data_path, "rb") as data_stream:
                    raw_client.raw_insert(
                        table=table_ref,
                        insert_block=cast(BinaryIO, data_stream),
                        fmt="Native",
                    )
            except ClickHouseBackupError:
                raise
            except Exception as exc:
                raise ClickHouseBackupError(
                    f"写入表 {table.name} 失败: {type(exc).__name__}"
                ) from exc
        _apply_table_ddl(conn, extracted, manifest, view_backup, plan.target_database)
        restored_rows: list[tuple[str, int]] = []
        for table in base_backup:
            actual = _table_rows(conn, plan.target_database, table.name)
            # 合并可能去除历史版本行，物理行数允许低于备份行数，但不能异常增多。
            if actual > table.rows:
                raise ClickHouseBackupError(
                    f"恢复后行数超过备份记录: {table.name} "
                    f"备份 {table.rows} 实际 {actual}"
                )
            restored_rows.append((table.name, actual))
        final_state = _target_state(conn, plan.target_database)
        final_names = {name for name, _engine in final_state[1]}
        expected_names = {table.name for table in manifest.tables}
        if final_names != expected_names:
            raise ClickHouseBackupError("恢复后目标数据库表集合与备份不一致")
        return ClickHouseRestoreResult(
            target_database=plan.target_database,
            row_counts=tuple(restored_rows),
        )
