"""PostgreSQL whole-database backup, manifest and verified restore helpers."""

import hashlib
import json
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from urllib.parse import unquote, urlparse

from deploy_kit.paths import path_expr, work_prelude
from deploy_kit.runner import DEFAULT_RUNNER, Runner
from deploy_kit.ssh import SshConnection

MANIFEST_HEADER = "ESI-DB-BACKUP-MANIFEST\tv1"

_IDENTITY_SQL = (
    "SELECT pc.system_identifier::text, d.oid::text, current_database(), "
    "current_schema(), coalesce(inet_server_addr()::text, ''), "
    "coalesce(inet_server_port()::text, '') FROM pg_control_system() pc, "
    "pg_database d WHERE d.datname = current_database()"
)


@dataclass(frozen=True, slots=True)
class DatabaseCredentials:
    host: str
    port: int
    user: str
    password: str = field(repr=False)
    dbname: str


@dataclass(frozen=True, slots=True)
class DatabaseIdentity:
    cluster_id: str
    database_oid: str
    database: str
    schema: str
    server_addr: str
    server_port: str

    def as_tuple(self) -> tuple[str, str, str, str, str, str]:
        return (
            self.cluster_id,
            self.database_oid,
            self.database,
            self.schema,
            self.server_addr,
            self.server_port,
        )


@dataclass(frozen=True, slots=True)
class PostgresContext:
    """Project-specific values needed by the PostgreSQL backup/restore flow."""

    app_name: str
    stage: str
    workpath: str
    pg_image: str
    network: str
    admin_database_uri: str
    restore_target_db: str
    application_containers: tuple[str, ...]
    backups_dir_name: str = "backups"
    keep_days: int = 10
    migration_table: str = "django_migrations"

    def __post_init__(self) -> None:
        if not self.application_containers:
            raise RuntimeError(
                "PostgresContext.application_containers must not be empty"
            )

    def container_name(self, role: str) -> str:
        return f"{self.app_name}-{self.stage}-{role}"


@dataclass(frozen=True, slots=True)
class BackupManifest:
    stage: str
    cluster_id: str
    database_oid: str
    database: str
    schema: str
    server_addr: str
    server_port: str
    archive_sha256: str
    archive_bytes: int
    archive_filename: str
    tables: dict[str, int]
    migrations: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class RestorePreflight:
    mode: str
    filename: str
    manifest: BackupManifest
    manifest_sha256: str
    target_identity: DatabaseIdentity
    target_creds: DatabaseCredentials
    target_dbname: str
    live_tables: dict[str, int]
    live_migrations: tuple[tuple[str, str], ...]
    fingerprint: str


def parse_database_uri(uri: str) -> DatabaseCredentials:
    """Split a DATABASE_URI into connection credentials."""
    data = urlparse(uri)
    if not data.hostname or not data.path.lstrip("/"):
        raise RuntimeError(f"invalid DATABASE_URI: {uri!r}")
    return DatabaseCredentials(
        host=data.hostname,
        port=data.port or 5432,
        user=unquote(data.username or ""),
        password=unquote(data.password or ""),
        dbname=data.path.lstrip("/"),
    )


def require_admin_database_uri(ctx: PostgresContext) -> DatabaseCredentials:
    if not ctx.admin_database_uri:
        raise RuntimeError(
            "admin_database_uri is required in deploy.toml for whole-database backup/restore"
        )
    return parse_database_uri(ctx.admin_database_uri)


def _fetch_database_credentials(
    conn: SshConnection,
    ctx: PostgresContext,
    *,
    runner: Runner = DEFAULT_RUNNER,
) -> DatabaseCredentials:
    result = runner.run_checked(
        conn,
        f"cd {ctx.workpath} && grep '^DATABASE_URI=' .env | head -1 | cut -d= -f2-",
    )
    return parse_database_uri(result.stdout.strip())


def psql_query_command(
    ctx: PostgresContext,
    creds: DatabaseCredentials,
    sql: str,
) -> str:
    return shlex.join(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            ctx.network,
            "--name",
            ctx.container_name("psql"),
            "-e",
            f"PGPASSWORD={creds.password}",
            ctx.pg_image,
            "psql",
            "-w",
            "-h",
            creds.host,
            "-p",
            str(creds.port),
            "-U",
            creds.user,
            "-d",
            creds.dbname,
            "-X",
            "-q",
            "-At",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            sql,
        ]
    )


def _query_identity(
    conn: SshConnection,
    ctx: PostgresContext,
    creds: DatabaseCredentials,
    *,
    runner: Runner = DEFAULT_RUNNER,
) -> DatabaseIdentity:
    output = runner.remote_output(
        conn, psql_query_command(ctx, creds, _IDENTITY_SQL), timeout=60.0
    ).strip()
    lines = [line for line in output.splitlines() if line.strip()]
    if len(lines) != 1 or len(lines[0].split("|")) != 6:
        raise RuntimeError("could not read PostgreSQL target identity")
    parts = lines[0].split("|")
    return DatabaseIdentity(
        cluster_id=parts[0],
        database_oid=parts[1],
        database=parts[2],
        schema=parts[3],
        server_addr=parts[4],
        server_port=parts[5],
    )


def _verify_application_database_identity(
    conn: SshConnection,
    ctx: PostgresContext,
    app_creds: DatabaseCredentials,
    admin_creds: DatabaseCredentials,
    *,
    runner: Runner = DEFAULT_RUNNER,
) -> DatabaseIdentity:
    app_identity = _query_identity(conn, ctx, app_creds, runner=runner)
    admin_identity = _query_identity(conn, ctx, admin_creds, runner=runner)
    if (
        app_identity.cluster_id,
        app_identity.database_oid,
        app_identity.database,
        app_identity.schema,
    ) != (
        admin_identity.cluster_id,
        admin_identity.database_oid,
        admin_identity.database,
        admin_identity.schema,
    ):
        raise RuntimeError(
            "DATABASE_URI and admin_database_uri resolve to different PostgreSQL databases"
        )
    return admin_identity


def validate_backup_filename(filename: str) -> str:
    if not filename or "/" in filename or ".." in filename:
        raise RuntimeError(
            f"invalid backup filename: {filename!r}; pass a plain filename"
        )
    return filename


def backup_prune_cmd(ctx: PostgresContext) -> str:
    """Remove dump/manifest pairs older than keep_days."""
    pattern = f"{ctx.app_name}-{ctx.stage}-*.dump"
    manifest_pattern = f"{pattern}.manifest"
    backups_dir = shlex.quote(ctx.backups_dir_name)
    return (
        f"cd {path_expr(ctx.workpath)}"
        f" && find {backups_dir} -maxdepth 1 -type f"
        f" -name {shlex.quote(pattern)} -mtime +{ctx.keep_days} -print"
        ' | while IFS= read -r f; do rm -f -- "$f" "$f.manifest"; done'
        f" && find {backups_dir} -maxdepth 1 -type f"
        f" -name {shlex.quote(manifest_pattern)} -mtime +{ctx.keep_days} -print"
        ' | while IFS= read -r f; do d=${f%.manifest}; [ -e "$d" ] || rm -f -- "$f"; done'
    )


def parse_manifest(text: str, *, migration_table: str) -> BackupManifest:
    lines = text.splitlines()
    if not lines or lines[0] != MANIFEST_HEADER:
        raise RuntimeError("backup manifest header/version is invalid")
    values: dict[str, list[str]] = {}
    tables: dict[str, int] = {}
    migrations: list[tuple[str, str]] = []
    for line in lines[1:]:
        if not line:
            continue
        parts = line.split("\t")
        key = parts[0]
        match key:
            case "STAGE" | "TARGET" | "ARCHIVE":
                if key in values:
                    raise RuntimeError(f"backup manifest has duplicate {key}")
                values[key] = parts[1:]
            case "TABLE":
                if len(parts) != 3 or not parts[1]:
                    raise RuntimeError("backup manifest has invalid TABLE entry")
                name = parts[1]
                try:
                    count = int(parts[2])
                except ValueError as error:
                    raise RuntimeError(
                        "backup manifest has invalid table count"
                    ) from error
                if count < 0 or name in tables:
                    raise RuntimeError("backup manifest has duplicate/negative TABLE")
                tables[name] = count
            case "MIGRATION":
                if len(parts) != 3 or not parts[1] or not parts[2]:
                    raise RuntimeError("backup manifest has invalid MIGRATION entry")
                migrations.append((parts[1], parts[2]))
            case _:
                raise RuntimeError(f"backup manifest has unknown entry: {key}")
    if set(values) != {"STAGE", "TARGET", "ARCHIVE"}:
        raise RuntimeError("backup manifest is missing required entries")
    if len(values["STAGE"]) != 1:
        raise RuntimeError("backup manifest STAGE entry is invalid")
    if len(values["TARGET"]) != 6:
        raise RuntimeError("backup manifest TARGET entry is invalid")
    if len(values["ARCHIVE"]) != 3:
        raise RuntimeError("backup manifest ARCHIVE entry is invalid")
    if len(set(migrations)) != len(migrations):
        raise RuntimeError("backup manifest has duplicate MIGRATION entry")
    try:
        archive_bytes = int(values["ARCHIVE"][1])
    except ValueError as error:
        raise RuntimeError("backup manifest archive byte count is invalid") from error
    if archive_bytes < 0:
        raise RuntimeError("backup manifest archive byte count is invalid")
    archive_filename = values["ARCHIVE"][2]
    validate_backup_filename(archive_filename)
    if migration_table not in tables:
        raise RuntimeError(f"backup manifest does not include {migration_table}")
    return BackupManifest(
        stage=values["STAGE"][0],
        cluster_id=values["TARGET"][0],
        database_oid=values["TARGET"][1],
        database=values["TARGET"][2],
        schema=values["TARGET"][3],
        server_addr=values["TARGET"][4],
        server_port=values["TARGET"][5],
        archive_sha256=values["ARCHIVE"][0],
        archive_bytes=archive_bytes,
        archive_filename=archive_filename,
        tables=tables,
        migrations=tuple(migrations),
    )


def run_backup_container(
    conn: SshConnection,
    ctx: PostgresContext,
    *,
    runner: Runner = DEFAULT_RUNNER,
) -> str:
    """Dump the stage database and publish a manifest from the same snapshot."""
    admin_creds = require_admin_database_uri(ctx)
    app_creds = _fetch_database_credentials(conn, ctx, runner=runner)
    _verify_application_database_identity(
        conn, ctx, app_creds, admin_creds, runner=runner
    )
    host = admin_creds.host
    port = admin_creds.port
    user = admin_creds.user
    dbname = admin_creds.dbname
    filename = f"{ctx.app_name}-{ctx.stage}-{time.strftime('%Y%m%d-%H%M%S')}.dump"
    validate_backup_filename(filename)
    script = f"""set -eu
umask 077
dump=/backups/{filename}
manifest=$dump.manifest
test ! -e "$dump"
test ! -e "$manifest"
dtmp=$(mktemp /backups/.dump.XXXXXX)
mtmp=$(mktemp /backups/.manifest.XXXXXX)
snapfile=/tmp/esi-snapshot.$$.txt
holder_fifo=/tmp/esi-holder.$$.fifo
meta_sql=/tmp/esi-meta.$$.sql
meta_out=/tmp/esi-meta.$$.out
toc_out=/tmp/esi-toc.$$.out
holder=""
dump_ok=0
manifest_ok=0
cleanup() {{
  if [ -n "$holder" ]; then kill "$holder" 2>/dev/null || true; wait "$holder" 2>/dev/null || true; fi
  exec 3>&- 2>/dev/null || true
  rm -f -- "$dtmp" "$mtmp" "$snapfile" "$holder_fifo" "$meta_sql" "$meta_out" "$toc_out"
  if [ "$manifest_ok" != 1 ] && [ "$dump_ok" = 1 ]; then rm -f -- "$dump"; fi
}}
trap cleanup EXIT
psql_q() {{ psql -w -X -q -At -v ON_ERROR_STOP=1 -h {shlex.quote(host)} -p {port} -U {shlex.quote(user)} -d {shlex.quote(dbname)} "$@"; }}
mkfifo "$holder_fifo"
psql -w -X -q -At -v ON_ERROR_STOP=1 -h {shlex.quote(host)} -p {port} -U {shlex.quote(user)} -d {shlex.quote(dbname)} -f "$holder_fifo" >/dev/null 2>&1 &
holder=$!
exec 3>"$holder_fifo"
printf '%s\n' "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;" "\\copy (SELECT pg_export_snapshot()) TO '$snapfile'" >&3
i=0
while [ ! -s "$snapfile" ] && [ "$i" -lt 30 ]; do sleep 1; i=$((i + 1)); done
test -s "$snapfile"
snap=$(tr -d '\r\n' < "$snapfile")
case "$snap" in *[!0-9A-Fa-f-]*|"") echo "invalid snapshot id" >&2; exit 1;; esac
pg_dump -w -h {shlex.quote(host)} -p {port} -U {shlex.quote(user)} -d {shlex.quote(dbname)} --snapshot="$snap" -Fc -f "$dtmp"
printf '%s\n' \
  "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;" \
  "SET TRANSACTION SNAPSHOT '$snap';" \
  "SELECT 'MIGRATION' || chr(9) || app || chr(9) || name FROM {ctx.migration_table};" \
  "SELECT 'TABLE' || chr(9) || tablename || chr(9) || (xpath('/row/c/text()', query_to_xml(format('SELECT count(*) AS c FROM %I.%I', schemaname, tablename), false, true, '')))[1]::text::bigint FROM pg_tables WHERE schemaname = current_schema() ORDER BY tablename;" \
  "COMMIT;" > "$meta_sql"
psql_q -f "$meta_sql" > "$meta_out"
printf '%s\n' "COMMIT;" "\\q" >&3
exec 3>&-
wait "$holder" 2>/dev/null || true
holder=""
pg_restore --list "$dtmp" > "$toc_out"
meta_tables=$(awk -F '\t' '$1=="TABLE" {{print $2}}' "$meta_out" | sort)
toc_tables=$(awk '$4=="TABLE" && $5!="DATA" {{print $6}}' "$toc_out" | sort -u)
test "$meta_tables" = "$toc_tables"
printf '%s\n' "$meta_tables" | grep -Fx {shlex.quote(ctx.migration_table)} >/dev/null
sha=$(sha256sum "$dtmp" | awk '{{print $1}}')
bytes=$(wc -c < "$dtmp" | tr -d ' ')
printf 'ESI-DB-BACKUP-MANIFEST\tv1\n' > "$mtmp"
printf 'STAGE\t%s\n' {shlex.quote(ctx.stage)} >> "$mtmp"
psql_q -c "SELECT 'TARGET' || chr(9) || pc.system_identifier::text || chr(9) || d.oid::text || chr(9) || current_database() || chr(9) || current_schema() || chr(9) || coalesce(inet_server_addr()::text, '') || chr(9) || coalesce(inet_server_port()::text, '') FROM pg_control_system() pc, pg_database d WHERE d.datname = current_database()" >> "$mtmp"
printf 'ARCHIVE\t%s\t%s\t%s\n' "$sha" "$bytes" {shlex.quote(filename)} >> "$mtmp"
cat "$meta_out" >> "$mtmp"
sync
ln "$dtmp" "$dump"
dump_ok=1
ln "$mtmp" "$manifest"
manifest_ok=1
sync
rm -f -- "$dtmp" "$mtmp"
trap - EXIT
"""
    prelude = (
        f"set -e\nwork=$(cd {path_expr(ctx.workpath)} && pwd -P)\n"
        f"backup_dir={shlex.quote(ctx.backups_dir_name)}\n"
        'mkdir -p "$work/$backup_dir"\n'
    )
    pgpassword = shlex.quote(f"PGPASSWORD={admin_creds.password}")
    docker = (
        f"docker run --rm --network {ctx.network}"
        f" --name {ctx.container_name('backup')}"
        f' -v "$work/$backup_dir:/backups"'
        f" -e {pgpassword}"
        f" {shlex.quote(ctx.pg_image)} sh -c {shlex.quote(script)}"
    )
    runner.remote_output(conn, prelude + docker, timeout=1800.0)
    runner.remote_output(conn, backup_prune_cmd(ctx), timeout=60.0)
    return filename


def load_remote_backup(
    conn: SshConnection,
    ctx: PostgresContext,
    filename: str,
    *,
    runner: Runner = DEFAULT_RUNNER,
) -> tuple[
    BackupManifest, str, str, set[str], set[tuple[str, str, str]], set[tuple[str, str]]
]:
    validate_backup_filename(filename)
    if not filename.startswith(f"{ctx.app_name}-{ctx.stage}-"):
        raise RuntimeError(
            f"backup filename does not belong to stage {ctx.stage}: {filename!r}"
        )
    prelude = work_prelude(ctx.workpath)
    dump_rel = shlex.quote(f"{ctx.backups_dir_name}/{filename}")
    manifest_rel = shlex.quote(f"{ctx.backups_dir_name}/{filename}.manifest")
    manifest_text = runner.remote_output(
        conn,
        f'{prelude}test -f {dump_rel} || {{ echo "backup dump missing" >&2; exit 1; }}'
        f'\ntest ! -L {dump_rel} || {{ echo "backup dump is symlink" >&2; exit 1; }}'
        f'\ntest -f {manifest_rel} || {{ echo "backup manifest missing" >&2; exit 1; }}'
        f'\ntest ! -L {manifest_rel} || {{ echo "backup manifest is symlink" >&2; exit 1; }}'
        f"\ncat {manifest_rel}",
        timeout=60.0,
    )
    manifest = parse_manifest(manifest_text, migration_table=ctx.migration_table)
    if manifest.archive_filename != filename:
        raise RuntimeError("backup manifest archive filename mismatch")
    if manifest.stage != ctx.stage:
        raise RuntimeError(
            f"backup manifest stage {manifest.stage!r} does not match {ctx.stage!r}"
        )
    hash_out = runner.remote_output(
        conn,
        f"{prelude}sha256sum {dump_rel} | awk '{{print $1}}' && wc -c < {dump_rel} | tr -d ' '",
        timeout=60.0,
    ).split()
    if len(hash_out) != 2:
        raise RuntimeError("could not read backup archive hash/size")
    remote_sha, remote_size = hash_out
    if remote_sha != manifest.archive_sha256:
        raise RuntimeError("backup archive hash does not match manifest")
    try:
        remote_bytes = int(remote_size)
    except ValueError as error:
        raise RuntimeError("backup archive size is invalid") from error
    if remote_bytes != manifest.archive_bytes:
        raise RuntimeError("backup archive size does not match manifest")
    toc_text = runner.remote_output(
        conn,
        f"{prelude}backup_dir={shlex.quote(ctx.backups_dir_name)}\n"
        f"docker run --rm --network {ctx.network}"
        f" --name {ctx.container_name('backup-toc')}"
        f' -v "$work/$backup_dir:/backups:ro"'
        f" {shlex.quote(ctx.pg_image)} pg_restore --list {shlex.quote('/backups/' + filename)}",
        timeout=120.0,
    )
    toc_tables, toc_schemas, toc_objects, toc_functions = parse_toc(toc_text)
    if toc_schemas != {manifest.schema}:
        raise RuntimeError("backup archive contains tables outside the manifest schema")
    if toc_tables != set(manifest.tables):
        raise RuntimeError("backup archive table set does not match manifest")
    if ctx.migration_table not in toc_tables:
        raise RuntimeError(f"backup archive does not contain {ctx.migration_table}")
    manifest_sha = hashlib.sha256(manifest_text.encode("utf-8")).hexdigest()
    return manifest, manifest_sha, manifest_text, toc_tables, toc_objects, toc_functions


def parse_toc(
    text: str,
) -> tuple[set[str], set[str], set[tuple[str, str, str]], set[tuple[str, str]]]:
    tables: set[str] = set()
    schemas: set[str] = set()
    objects: set[tuple[str, str, str]] = set()
    functions: set[tuple[str, str]] = set()
    for line in text.splitlines():
        tokens = line.split()
        if len(tokens) < 6 or not tokens[0].endswith(";"):
            continue
        kind = tokens[3]
        if kind == "TABLE":
            if tokens[4] == "DATA":
                if len(tokens) < 7:
                    continue
                schema, name = tokens[5], tokens[6]
            else:
                schema, name = tokens[4], tokens[5]
            schemas.add(schema)
            tables.add(name)
        elif kind in ("SEQUENCE", "VIEW", "FOREIGN"):
            match kind:
                case "FOREIGN":
                    if tokens[4] != "TABLE" or len(tokens) < 7:
                        continue
                    schema, name = tokens[5], tokens[6]
                    object_kind = "foreign"
                case "SEQUENCE":
                    if tokens[4] in ("SET", "OWNED"):
                        continue
                    schema, name = tokens[4], tokens[5]
                    object_kind = "sequence"
                case _:
                    schema, name = tokens[4], tokens[5]
                    object_kind = "view"
            schemas.add(schema)
            objects.add((object_kind, schema, name))
        elif kind == "MATERIALIZED" and len(tokens) >= 7 and tokens[4] == "VIEW":
            schemas.add(tokens[5])
            objects.add(("matview", tokens[5], tokens[6]))
        elif kind == "FUNCTION" and len(tokens) >= 6:
            schemas.add(tokens[4])
            functions.add((tokens[4], tokens[5].split("(", 1)[0]))
    return tables, schemas, objects, functions


def _query_scalar(
    conn: SshConnection,
    ctx: PostgresContext,
    creds: DatabaseCredentials,
    sql: str,
    *,
    runner: Runner = DEFAULT_RUNNER,
) -> str:
    output = runner.remote_output(
        conn, psql_query_command(ctx, creds, sql), timeout=60.0
    ).strip()
    lines = [line for line in output.splitlines() if line.strip()]
    if len(lines) != 1:
        raise RuntimeError("PostgreSQL query did not return one scalar value")
    return lines[0]


def _fetch_database_metadata(
    conn: SshConnection,
    ctx: PostgresContext,
    creds: DatabaseCredentials,
    *,
    runner: Runner = DEFAULT_RUNNER,
) -> tuple[dict[str, int], tuple[tuple[str, str], ...]]:
    sql = (
        "SELECT 'MIGRATION' || chr(9) || app || chr(9) || name "
        f"FROM {ctx.migration_table} "
        "UNION ALL "
        "SELECT 'TABLE' || chr(9) || tablename || chr(9) || "
        "(xpath('/row/c/text()', query_to_xml(format("
        "'SELECT count(*) AS c FROM %I.%I', schemaname, tablename), false, true, '')))[1]::text::bigint "
        "FROM pg_tables WHERE schemaname = current_schema()"
    )
    output = runner.remote_output(
        conn,
        psql_query_command(ctx, creds, sql),
        timeout=120.0,
    )
    tables: dict[str, int] = {}
    migrations: list[tuple[str, str]] = []
    for line in output.splitlines():
        if not line:
            continue
        parts = line.split("\t")
        match parts:
            case "MIGRATION", _, _:
                migrations.append((parts[1], parts[2]))
            case "TABLE", _, _:
                tables[parts[1]] = int(parts[2])
    return tables, tuple(migrations)


def _fetch_live_objects(
    conn: SshConnection,
    ctx: PostgresContext,
    creds: DatabaseCredentials,
    *,
    runner: Runner = DEFAULT_RUNNER,
) -> tuple[set[tuple[str, str, str]], set[tuple[str, str]]]:
    sql = (
        "SELECT CASE c.relkind WHEN 'S' THEN 'sequence' WHEN 'v' THEN 'view' "
        "WHEN 'm' THEN 'matview' WHEN 'f' THEN 'foreign' END || chr(9) || n.nspname || chr(9) || c.relname "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = current_schema() AND c.relkind IN ('S','v','m','f') "
        "UNION ALL "
        "SELECT 'function' || chr(9) || n.nspname || chr(9) || p.proname "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "LEFT JOIN pg_depend dep ON dep.objid = p.oid AND dep.classid = 'pg_proc'::regclass AND dep.deptype = 'e' "
        "WHERE n.nspname = current_schema() AND dep.objid IS NULL"
    )
    output = runner.remote_output(
        conn, psql_query_command(ctx, creds, sql), timeout=60.0
    )
    objects: set[tuple[str, str, str]] = set()
    functions: set[tuple[str, str]] = set()
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        if parts[0] == "function":
            functions.add((parts[1], parts[2]))
        else:
            objects.add((parts[0], parts[1], parts[2]))
    return objects, functions


def _ensure_containers_stopped(
    conn: SshConnection,
    ctx: PostgresContext,
    *,
    runner: Runner = DEFAULT_RUNNER,
) -> None:
    names = list(ctx.application_containers)
    loop = (
        "for name in "
        + shlex.join(names)
        + "; do state=$(docker inspect -f '{{.State.Running}}' \"$name\" 2>/dev/null || true); "
        'if [ "$state" = "true" ]; then echo "$name"; fi; done'
    )
    running = [
        line.strip()
        for line in runner.remote_output(conn, loop, timeout=60.0).splitlines()
        if line.strip()
    ]
    if running:
        raise RuntimeError(
            "application containers still running; stop them before restore: "
            + ", ".join(running)
        )


def preflight_restore(
    conn: SshConnection,
    ctx: PostgresContext,
    filename: str,
    *,
    in_place: bool,
    runner: Runner = DEFAULT_RUNNER,
) -> RestorePreflight:
    manifest, manifest_sha, _manifest_text, _toc_tables, toc_objects, toc_functions = (
        load_remote_backup(conn, ctx, filename, runner=runner)
    )
    admin_creds = require_admin_database_uri(ctx)
    app_creds = _fetch_database_credentials(conn, ctx, runner=runner)
    admin_identity = _verify_application_database_identity(
        conn, ctx, app_creds, admin_creds, runner=runner
    )
    manifest_target = DatabaseIdentity(
        cluster_id=manifest.cluster_id,
        database_oid=manifest.database_oid,
        database=manifest.database,
        schema=manifest.schema,
        server_addr=manifest.server_addr,
        server_port=manifest.server_port,
    )
    if admin_identity != manifest_target:
        raise RuntimeError(
            "backup manifest target identity does not match current database"
        )
    if manifest.stage != ctx.stage:
        raise RuntimeError("backup manifest stage does not match current stage")
    _ensure_containers_stopped(conn, ctx, runner=runner)

    if in_place:
        target_creds = admin_creds
        target_identity = admin_identity
        target_dbname = manifest.database
        live_tables, live_migrations = _fetch_database_metadata(
            conn, ctx, target_creds, runner=runner
        )
        if set(live_tables) != set(manifest.tables):
            raise RuntimeError(
                "in-place restore refused: live table set differs from backup archive"
            )
        if tuple(sorted(live_migrations)) != tuple(sorted(manifest.migrations)):
            raise RuntimeError(
                f"in-place restore refused: live {ctx.migration_table} ledger differs from backup"
            )
        live_objects, live_functions = _fetch_live_objects(
            conn, ctx, target_creds, runner=runner
        )
        extra_objects = live_objects - toc_objects
        extra_functions = live_functions - toc_functions
        if extra_objects or extra_functions:
            raise RuntimeError(
                "in-place restore refused: archive-external objects exist in target schema"
            )
        live_tables_state = live_tables
        live_migrations_state = tuple(sorted(live_migrations))
    else:
        if not ctx.restore_target_db:
            raise RuntimeError(
                "staged restore requires restore_target_db in deploy.toml"
            )
        target_dbname = ctx.restore_target_db
        target_creds = replace(admin_creds, dbname=target_dbname)
        target_identity = _query_identity(conn, ctx, target_creds, runner=runner)
        if (
            target_identity.cluster_id != manifest.cluster_id
            or target_identity.schema != manifest.schema
            or (target_identity.server_addr, target_identity.server_port)
            != (admin_identity.server_addr, admin_identity.server_port)
            or target_identity.database != target_dbname
        ):
            raise RuntimeError(
                "staged restore target is not the configured empty database in the same cluster"
            )
        if (
            target_identity.database_oid == manifest.database_oid
            or target_dbname == manifest.database
        ):
            raise RuntimeError(
                "staged restore target must differ from the source database"
            )
        object_count = int(
            _query_scalar(
                conn,
                ctx,
                target_creds,
                "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = current_schema() AND c.relkind IN ('r','p','v','m','S','f')",
                runner=runner,
            )
        )
        if object_count != 0:
            raise RuntimeError("staged restore target database is not empty")
        live_tables_state = {}
        live_migrations_state = ()
    schema_ok = _query_scalar(
        conn,
        ctx,
        target_creds,
        "SELECT has_schema_privilege(current_user, current_schema(), 'CREATE')",
        runner=runner,
    )
    if schema_ok not in ("t", "true", "1"):
        raise RuntimeError("restore connection lacks CREATE privilege on target schema")
    session_count = int(
        _query_scalar(
            conn,
            ctx,
            target_creds,
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND pid <> pg_backend_pid() AND backend_type = 'client backend'",
            runner=runner,
        )
    )
    if session_count > 0:
        raise RuntimeError(
            "target database still has active client/PgBouncer sessions; drain them before restore"
        )
    payload = {
        "operation": "deploy-restore",
        "mode": "in-place" if in_place else "staged",
        "stage": ctx.stage,
        "filename": filename,
        "archive_sha256": manifest.archive_sha256,
        "archive_bytes": manifest.archive_bytes,
        "manifest_sha256": manifest_sha,
        "source_target": {
            "cluster_id": manifest.cluster_id,
            "database_oid": manifest.database_oid,
            "database": manifest.database,
            "schema": manifest.schema,
            "server_addr": manifest.server_addr,
            "server_port": manifest.server_port,
        },
        "target_identity": list(target_identity.as_tuple()),
        "target_database": target_dbname,
        "live_tables": live_tables_state,
        "live_migrations": [list(item) for item in live_migrations_state],
    }
    fingerprint = hashlib.sha256(
        json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()
    return RestorePreflight(
        mode="in-place" if in_place else "staged",
        filename=filename,
        manifest=manifest,
        manifest_sha256=manifest_sha,
        target_identity=target_identity,
        target_creds=target_creds,
        target_dbname=target_dbname,
        live_tables=live_tables_state,
        live_migrations=live_migrations_state,
        fingerprint=fingerprint,
    )


def print_restore_preflight(preflight: RestorePreflight) -> None:
    print(f"restore preflight: ok ({preflight.mode})")
    print(
        f"backup: {preflight.filename} sha256={preflight.manifest.archive_sha256} bytes={preflight.manifest.archive_bytes}"
    )
    print(f"target database: {preflight.target_dbname}")
    print(
        f"tables: {len(preflight.manifest.tables)} expected rows: {sum(preflight.manifest.tables.values())}"
    )
    if preflight.mode == "in-place":
        for table_name in sorted(
            set(preflight.live_tables) | set(preflight.manifest.tables)
        ):
            live = preflight.live_tables.get(table_name)
            expected = preflight.manifest.tables.get(table_name)
            print(f"  {table_name}: live={live} backup={expected}")
    print(f"confirm_fingerprint: {preflight.fingerprint}")


def perform_restore(
    conn: SshConnection,
    ctx: PostgresContext,
    preflight: RestorePreflight,
    *,
    runner: Runner = DEFAULT_RUNNER,
) -> None:
    creds = preflight.target_creds
    clean_option = "--clean --if-exists " if preflight.mode == "in-place" else ""
    pgpassword = shlex.quote(f"PGPASSWORD={creds.password}")
    script = f"""set -eu
umask 077
work=$(cd {path_expr(ctx.workpath)} && pwd -P)
backup_dir={shlex.quote(ctx.backups_dir_name)}
src="$work/$backup_dir"/{shlex.quote(preflight.filename)}
test -f "$src"
test ! -L "$src"
tmpdir=$(mktemp -d /tmp/esi-restore.XXXXXX)
trap 'rm -rf -- "$tmpdir"' EXIT
cp -- "$src" "$tmpdir/archive.dump"
chmod 400 "$tmpdir/archive.dump"
actual=$(sha256sum "$tmpdir/archive.dump" | awk '{{print $1}}')
test "$actual" = {shlex.quote(preflight.manifest.archive_sha256)}
docker run --rm --network {ctx.network} --name {ctx.container_name('restore')} -v "$tmpdir:/restore:ro" -e {pgpassword} {shlex.quote(ctx.pg_image)} pg_restore {clean_option}--single-transaction --exit-on-error -w -h {shlex.quote(creds.host)} -p {creds.port} -U {shlex.quote(creds.user)} -d {shlex.quote(preflight.target_dbname)} /restore/archive.dump
"""
    runner.remote_output(conn, script, timeout=1800.0)
    try:
        restored_tables, restored_migrations = _fetch_database_metadata(
            conn, ctx, preflight.target_creds, runner=runner
        )
    except RuntimeError as error:
        raise RuntimeError(
            "restore post-verification failed: could not read restored database metadata; "
            "database state is unknown, manual intervention required"
        ) from error
    if restored_tables != preflight.manifest.tables:
        raise RuntimeError(
            "restore post-verification failed: restored table row counts differ from backup; "
            "database state is unknown, manual intervention required"
        )
    if tuple(sorted(restored_migrations)) != tuple(
        sorted(preflight.manifest.migrations)
    ):
        raise RuntimeError(
            f"restore post-verification failed: restored {ctx.migration_table} differs from backup; "
            "database state is unknown, manual intervention required"
        )


def run_restore_container(
    conn: SshConnection,
    ctx: PostgresContext,
    filename: str,
    *,
    apply: bool = False,
    confirm: str = "",
    in_place: bool = False,
    on_backup: Callable[[], None] | None = None,
    on_applied: Callable[[], None] | None = None,
    runner: Runner = DEFAULT_RUNNER,
) -> bool:
    """Preflight (default) or apply a verified whole-database restore.

    Returns True when restore was applied, False for a preflight-only run.
    """
    preflight = preflight_restore(conn, ctx, filename, in_place=in_place, runner=runner)
    print_restore_preflight(preflight)
    if not apply:
        return False
    if not confirm:
        raise RuntimeError("restore --apply requires --confirm <fingerprint>")
    if confirm != preflight.fingerprint:
        raise RuntimeError("restore confirmation fingerprint mismatch; rerun preflight")
    rechecked = preflight_restore(conn, ctx, filename, in_place=in_place, runner=runner)
    if rechecked.fingerprint != confirm:
        raise RuntimeError(
            "restore target state changed after confirmation; rerun preflight"
        )
    if in_place:
        run_backup_container(conn, ctx, runner=runner)
        if on_backup is not None:
            on_backup()
    perform_restore(conn, ctx, rechecked, runner=runner)
    if on_applied is not None:
        on_applied()
    if in_place:
        print(
            "in-place restore applied; verify application state before resuming traffic"
        )
    else:
        print(
            "staged restore verified; switching the production database is a separate manual step"
        )
    return True
