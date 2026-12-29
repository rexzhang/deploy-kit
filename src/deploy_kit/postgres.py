"""PostgreSQL whole-database backup, manifest and verified restore helpers.

Repository guide: https://github.com/rexzhang/deploy-kit/blob/main/docs/postgres.md
"""

import hashlib
import json
import os
import re
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlparse

from deploy_kit.config import (
    DEFAULT_CONTAINER_ENV_FILE,
    DeploymentContext,
    PostgresConfigAbc,
)
from deploy_kit.errors import (
    CommandError,
    ConfigError,
    PostgresBackupError,
    RestoreOutcomeUnknownError,
    SshError,
    ValidationError,
)
from deploy_kit.execution import Executor
from deploy_kit.paths import path_expr, work_prelude
from deploy_kit.ssh import SshSession

__all__ = [
    "BackupArchive",
    "BackupManifest",
    "BackupToc",
    "DatabaseCredentials",
    "DatabaseIdentity",
    "LoadedBackup",
    "RestoreMode",
    "RestorePreflight",
    "backup_dir_prelude",
    "backup_dir_setup_prelude",
    "backup_prune_cmd",
    "download_remote_backup",
    "load_remote_backup",
    "parse_database_uri",
    "parse_manifest",
    "parse_toc",
    "perform_restore",
    "preflight_restore",
    "print_restore_preflight",
    "psql_query_command",
    "require_admin_database_uri",
    "run_backup_container",
    "run_restore_container",
    "schema_fingerprint",
    "upload_remote_backup",
    "validate_backup_filename",
]

MANIFEST_HEADER = "ESI-DB-BACKUP-MANIFEST\tv2"
_LEGACY_MANIFEST_HEADER = "ESI-DB-BACKUP-MANIFEST\tv1"
_BACKUP_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

_DJANGO_ONLY_QUERY_PARAMS = frozenset({"conn_max_age", "conn_health_checks", "pool"})
_LIBPQ_QUERY_PARAMS = frozenset(
    {
        "application_name",
        "channel_binding",
        "client_encoding",
        "connect_timeout",
        "dbname",
        "fallback_application_name",
        "gssdelegation",
        "gssencmode",
        "gsslib",
        "host",
        "hostaddr",
        "keepalives",
        "keepalives_count",
        "keepalives_idle",
        "keepalives_interval",
        "krbsrvname",
        "load_balance_hosts",
        "max_protocol_version",
        "min_protocol_version",
        "oauth_client_id",
        "oauth_client_secret",
        "oauth_issuer",
        "oauth_scope",
        "options",
        "passfile",
        "port",
        "replication",
        "require_auth",
        "requirepeer",
        "requiressl",
        "scram_client_key",
        "scram_server_key",
        "service",
        "ssl_max_protocol_version",
        "ssl_min_protocol_version",
        "sslcert",
        "sslcertmode",
        "sslcompression",
        "sslcrl",
        "sslcrldir",
        "sslkey",
        "sslkeylogfile",
        "sslmode",
        "sslnegotiation",
        "sslpassword",
        "sslrootcert",
        "sslsni",
        "target_session_attrs",
        "tcp_user_timeout",
        "user",
    }
)

_IDENTITY_SQL = (
    "SELECT pc.system_identifier::text, d.oid::text, current_database(), "
    "current_schema(), coalesce(inet_server_addr()::text, ''), "
    "coalesce(inet_server_port()::text, '') FROM pg_control_system() pc, "
    "pg_database d WHERE d.datname = current_database()"
)


@dataclass(frozen=True, slots=True)
class DatabaseCredentials:
    """Connection settings parsed from a PostgreSQL database URI.

    Password and libpq parameters are excluded from repr. A query-string password
    override takes precedence over the URI user-info password.
    """

    host: str
    port: int
    user: str
    password: str = field(repr=False)
    dbname: str
    libpq_params: tuple[tuple[str, str], ...] = field(default=(), repr=False)


class RestoreMode(StrEnum):
    """Supported PostgreSQL restore target strategies.

    STAGED restores into a clean configured target database; IN_PLACE rewrites the
    current environment database; FRESH_TARGET requires a new or empty target
    database and may use a distinct cluster identity.
    """

    STAGED = "staged"
    IN_PLACE = "in-place"
    FRESH_TARGET = "fresh-target"


@dataclass(frozen=True, slots=True)
class DatabaseIdentity:
    """Identity of a live PostgreSQL database target.

    Combines cluster identifier, database OID and name, schema, and server address
    and port. `as_tuple()` returns those six fields in declaration order.
    """

    cluster_id: str
    database_oid: str
    database: str
    schema: str
    server_addr: str
    server_port: str

    def as_tuple(self) -> tuple[str, str, str, str, str, str]:
        """Return identity fields in fixed order for manifest and target comparisons."""
        return (
            self.cluster_id,
            self.database_oid,
            self.database,
            self.schema,
            self.server_addr,
            self.server_port,
        )


@dataclass(frozen=True, slots=True)
class BackupArchive:
    """Metadata and integrity values for a backup archive file."""

    filename: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class BackupManifest:
    """Parsed PostgreSQL backup manifest.

    `env` is the manifest STAGE value; `target` identifies the source database;
    `archive` records filename, checksum, and size; `tables` maps table names to
    row counts; `migrations` holds (app, name) pairs; `schema_sha256` is present for
    v2 manifests and absent for legacy v1 manifests.
    """

    env: str
    target: DatabaseIdentity
    archive: BackupArchive
    tables: dict[str, int]
    migrations: tuple[tuple[str, str], ...]
    schema_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class BackupToc:
    """Objects parsed from `pg_restore --list` output.

    `objects` entries are (kind, schema, name) for sequence, view, foreign-table,
    and materialized-view objects. `functions` entries are (schema, name) without
    argument lists.
    """

    tables: frozenset[str]
    schemas: frozenset[str]
    objects: frozenset[tuple[str, str, str]]
    functions: frozenset[tuple[str, str]]


@dataclass(frozen=True, slots=True)
class LoadedBackup:
    """A verified backup loaded for restore.

    Bundles the parsed manifest, the SHA-256 of the raw manifest text, the manifest
    text itself, and the archive TOC verified against the manifest.
    """

    manifest: BackupManifest
    manifest_sha256: str
    manifest_text: str
    toc: BackupToc


@dataclass(frozen=True, slots=True)
class RestorePreflight:
    """Read-only restore checks and confirmation fingerprint.

    The fingerprint binds mode, backup and manifest digests, and target state.
    Apply operations must pass this fingerprint as confirmation and fail if the
    target state changes before writing.
    """

    mode: RestoreMode
    filename: str
    manifest: BackupManifest
    manifest_sha256: str
    target_identity: DatabaseIdentity
    target_credentials: DatabaseCredentials
    target_database: str
    live_tables: dict[str, int]
    live_migrations: tuple[tuple[str, str], ...]
    fingerprint: str
    live_schema_sha256: str | None = None


def parse_database_uri(uri: str) -> DatabaseCredentials:
    """Parse a PostgreSQL DATABASE_URI into connection credentials.

    The default port is 5432; host and database name are required. Django-only
    query parameters (conn_max_age, conn_health_checks, pool) are ignored; a
    query-string password override takes precedence; only known libpq parameters
    are retained and unknown query keys are rejected. Raises ValidationError for
    malformed URIs or unsupported query parameters.
    """
    try:
        data = urlparse(uri)
        port = data.port or 5432
        hostname = data.hostname
        path = data.path.lstrip("/")
    except ValueError:
        raise ValidationError("invalid DATABASE_URI") from None
    if not hostname or not path:
        raise ValidationError("invalid DATABASE_URI")
    try:
        query_items = parse_qsl(data.query, keep_blank_values=True)
    except ValueError:
        raise ValidationError("invalid DATABASE_URI query") from None
    libpq_params: list[tuple[str, str]] = []
    password_override: str | None = None
    for key, value in query_items:
        if key in _DJANGO_ONLY_QUERY_PARAMS:
            continue
        if key == "password":
            password_override = value
            continue
        if key not in _LIBPQ_QUERY_PARAMS:
            raise ValidationError(f"unsupported DATABASE_URI query parameter: {key}")
        libpq_params.append((key, value))
    return DatabaseCredentials(
        host=hostname,
        port=port,
        user=unquote(data.username or ""),
        password=(
            password_override
            if password_override is not None
            else unquote(data.password or "")
        ),
        dbname=path,
        libpq_params=tuple(libpq_params),
    )


def _remote_work_path(raw: str, *, default: str) -> str:
    value = raw or default
    if value.startswith(("/", "~")):
        return path_expr(value)
    return f'"$work"/{shlex.quote(value)}'


def _env_file_expr(deployment: DeploymentContext) -> str:
    return _remote_work_path(deployment.env_file, default=DEFAULT_CONTAINER_ENV_FILE)


def _backup_dir_expr(deployment: DeploymentContext) -> str:
    raw = deployment.backups_path or deployment.backups_dir_name or "backups"
    if raw.startswith(("/", "~")):
        return path_expr(deployment.backup_host_path)
    return f'"$work"/{shlex.quote(raw)}'


def backup_dir_prelude(deployment: DeploymentContext) -> str:
    """Return shell setup defining `work` and `backup_dir`.

    `work` is the physical working directory under the deployment workpath and
    `backup_dir` is the configured absolute, `~`, or workpath-relative backup
    directory. The returned script starts with `set -e` and can be followed by
    remote commands that rely on these variables.
    """
    return (
        "set -e\n"
        f"work=$(cd {path_expr(deployment.workpath)} && pwd -P)\n"
        f"backup_dir={_backup_dir_expr(deployment)}\n"
    )


def backup_dir_setup_prelude(deployment: DeploymentContext) -> str:
    """Return backup_dir_prelude plus directory creation and workdir change.

    Defines ``work`` and ``backup_dir``, runs ``mkdir -p "$backup_dir"``, and
    changes to the resolved ``$work`` directory. Use when a one-shot operation
    needs an existing backup directory and workpath-relative commands.
    """
    return backup_dir_prelude(deployment) + 'mkdir -p "$backup_dir"\n' + 'cd "$work"\n'


def require_admin_database_uri(config: PostgresConfigAbc) -> DatabaseCredentials:
    """Parse `config.admin_database_uri`, raising ConfigError when unset."""
    if not config.admin_database_uri:
        raise ConfigError("postgres.admin_database_uri: required")
    return parse_database_uri(config.admin_database_uri)


def _fetch_database_credentials(
    conn: SshSession,
    deployment: DeploymentContext,
    *,
    executor: Executor,
) -> DatabaseCredentials:
    env_expr = _env_file_expr(deployment)
    command = (
        f"work=$(cd {path_expr(deployment.workpath)} && pwd -P) && "
        f"grep '^DATABASE_URI=' {env_expr} | head -1 | cut -d= -f2-"
    )
    result = executor.remote_output(conn, command, timeout=30.0)
    value = result.strip()
    if not value:
        raise PostgresBackupError("DATABASE_URI is missing from remote env file")
    return parse_database_uri(value)


def _conninfo_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _connection_info(credentials: DatabaseCredentials) -> str:
    items: list[tuple[str, str]] = [
        ("host", credentials.host),
        ("port", str(credentials.port)),
        ("user", credentials.user),
        ("dbname", credentials.dbname),
        *credentials.libpq_params,
    ]
    return " ".join(f"{key}={_conninfo_quote(value)}" for key, value in items)


def psql_query_command(
    config: PostgresConfigAbc,
    deployment: DeploymentContext,
    credentials: DatabaseCredentials,
    sql: str,
) -> str:
    """Build a checked one-off Docker `psql` command for `sql`.

    The command uses the deployment network, a deterministic psql container name,
    connection details including libpq parameters, and the supplied password via
    PGPASSWORD. SQL is passed to `psql -c` with ON_ERROR_STOP enabled; this helper
    only constructs the shell command and does not execute it.
    """
    return shlex.join(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            deployment.network,
            "--name",
            deployment.container_name("psql"),
            "-e",
            f"PGPASSWORD={credentials.password}",
            config.image,
            "psql",
            "-w",
            "-d",
            _connection_info(credentials),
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
    conn: SshSession,
    config: PostgresConfigAbc,
    deployment: DeploymentContext,
    credentials: DatabaseCredentials,
    *,
    executor: Executor,
) -> DatabaseIdentity:
    output = executor.remote_output(
        conn,
        psql_query_command(config, deployment, credentials, _IDENTITY_SQL),
        timeout=60.0,
    ).strip()
    lines = [line for line in output.splitlines() if line.strip()]
    if len(lines) != 1 or len(lines[0].split("|")) != 6:
        raise PostgresBackupError("could not read PostgreSQL target identity")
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
    conn: SshSession,
    config: PostgresConfigAbc,
    deployment: DeploymentContext,
    app_creds: DatabaseCredentials,
    admin_creds: DatabaseCredentials,
    *,
    executor: Executor,
) -> DatabaseIdentity:
    app_identity = _query_identity(
        conn, config, deployment, app_creds, executor=executor
    )
    admin_identity = _query_identity(
        conn, config, deployment, admin_creds, executor=executor
    )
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
        raise PostgresBackupError(
            "DATABASE_URI and admin_database_uri resolve to different PostgreSQL databases"
        )
    return admin_identity


_SCHEMA_SQL = """
SELECT jsonb_build_object(
  'columns', (SELECT coalesce(jsonb_agg(jsonb_build_object(
      'table', table_name, 'column', column_name, 'ordinal', ordinal_position,
      'type', data_type, 'udt', udt_name, 'nullable', is_nullable,
      'default', column_default, 'identity', is_identity,
      'identity_generation', identity_generation
    ) ORDER BY table_name, ordinal_position, column_name), '[]'::jsonb)
    FROM information_schema.columns WHERE table_schema = current_schema()),
  'constraints', (SELECT coalesce(jsonb_agg(jsonb_build_object(
      'table', r.relname, 'name', c.conname, 'type', c.contype,
      'definition', pg_get_constraintdef(c.oid, true)
    ) ORDER BY r.relname, c.conname), '[]'::jsonb)
    FROM pg_constraint c JOIN pg_class r ON r.oid = c.conrelid
    JOIN pg_namespace n ON n.oid = r.relnamespace
    WHERE n.nspname = current_schema()),
  'indexes', (SELECT coalesce(jsonb_agg(jsonb_build_object(
      'table', tablename, 'name', indexname, 'definition', indexdef
    ) ORDER BY tablename, indexname), '[]'::jsonb)
    FROM pg_indexes WHERE schemaname = current_schema()),
  'triggers', (SELECT coalesce(jsonb_agg(jsonb_build_object(
      'table', r.relname, 'name', t.tgname,
      'definition', pg_get_triggerdef(t.oid, true)
    ) ORDER BY r.relname, t.tgname), '[]'::jsonb)
    FROM pg_trigger t JOIN pg_class r ON r.oid = t.tgrelid
    JOIN pg_namespace n ON n.oid = r.relnamespace
    WHERE n.nspname = current_schema() AND NOT t.tgisinternal),
  'relations', (SELECT coalesce(jsonb_agg(jsonb_build_object(
      'name', c.relname, 'kind', c.relkind,
      'definition', CASE WHEN c.relkind IN ('v', 'm') THEN pg_get_viewdef(c.oid, true) END
    ) ORDER BY c.relname), '[]'::jsonb)
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = current_schema() AND c.relkind IN ('v', 'm')),
  'sequences', (SELECT coalesce(jsonb_agg(jsonb_build_object(
      'name', c.relname, 'type', format_type(s.seqtypid, NULL),
      'start', s.seqstart, 'min', s.seqmin, 'max', s.seqmax,
      'increment', s.seqincrement, 'cycle', s.seqcycle, 'cache', s.seqcache,
      'owned_by', coalesce((
        SELECT t.relname || '.' || a.attname
        FROM pg_depend d
        JOIN pg_class t ON t.oid = d.refobjid
        JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = d.refobjsubid
        WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid
          AND d.refclassid = 'pg_class'::regclass AND d.deptype IN ('a', 'i')
        LIMIT 1
      ), '')
    ) ORDER BY c.relname), '[]'::jsonb)
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_sequence s ON s.seqrelid = c.oid
    WHERE n.nspname = current_schema()),
  'functions', (SELECT coalesce(jsonb_agg(jsonb_build_object(
      'name', p.proname,
      'arguments', pg_get_function_identity_arguments(p.oid),
      'kind', p.prokind::text,
      'language', l.lanname,
      'result', pg_get_function_result(p.oid),
      'definition', CASE WHEN p.prokind IN ('f', 'p') THEN pg_get_functiondef(p.oid) END,
      'source', p.prosrc, 'binary', p.probin, 'config', p.proconfig,
      'volatile', p.provolatile::text, 'strict', p.proisstrict,
      'security_definer', p.prosecdef, 'leakproof', p.proleakproof,
      'parallel', p.proparallel::text, 'cost', p.procost, 'rows', p.prorows,
      'support', CASE WHEN p.prosupport = 0 THEN NULL ELSE p.prosupport::regproc::text END,
      'aggregate', CASE WHEN a.aggfnoid IS NULL THEN NULL ELSE jsonb_build_object(
        'kind', a.aggkind::text, 'direct_args', a.aggnumdirectargs,
        'transfn', CASE WHEN a.aggtransfn = 0 THEN NULL ELSE a.aggtransfn::regprocedure::text END,
        'finalfn', CASE WHEN a.aggfinalfn = 0 THEN NULL ELSE a.aggfinalfn::regprocedure::text END,
        'combinefn', CASE WHEN a.aggcombinefn = 0 THEN NULL ELSE a.aggcombinefn::regprocedure::text END,
        'serialfn', CASE WHEN a.aggserialfn = 0 THEN NULL ELSE a.aggserialfn::regprocedure::text END,
        'deserialfn', CASE WHEN a.aggdeserialfn = 0 THEN NULL ELSE a.aggdeserialfn::regprocedure::text END,
        'mtransfn', CASE WHEN a.aggmtransfn = 0 THEN NULL ELSE a.aggmtransfn::regprocedure::text END,
        'minvtransfn', CASE WHEN a.aggminvtransfn = 0 THEN NULL ELSE a.aggminvtransfn::regprocedure::text END,
        'mfinalfn', CASE WHEN a.aggmfinalfn = 0 THEN NULL ELSE a.aggmfinalfn::regprocedure::text END,
        'finalextra', a.aggfinalextra, 'mfinalextra', a.aggmfinalextra,
        'finalmodify', a.aggfinalmodify::text, 'mfinalmodify', a.aggmfinalmodify::text,
        'sortop', CASE WHEN a.aggsortop = 0 THEN NULL ELSE a.aggsortop::regoperator::text END,
        'transtype', CASE WHEN a.aggtranstype = 0 THEN NULL ELSE a.aggtranstype::regtype::text END,
        'transspace', a.aggtransspace,
        'mtranstype', CASE WHEN a.aggmtranstype = 0 THEN NULL ELSE a.aggmtranstype::regtype::text END,
        'mtransspace', a.aggmtransspace, 'initval', a.agginitval, 'minitval', a.aggminitval
      ) END
    ) ORDER BY p.proname, pg_get_function_identity_arguments(p.oid), p.prokind), '[]'::jsonb)
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    JOIN pg_language l ON l.oid = p.prolang
    LEFT JOIN pg_aggregate a ON a.aggfnoid = p.oid
    LEFT JOIN pg_depend dep ON dep.objid = p.oid
      AND dep.classid = 'pg_proc'::regclass AND dep.deptype = 'e'
    WHERE n.nspname = current_schema() AND dep.objid IS NULL),
  'types', (SELECT coalesce(jsonb_agg(jsonb_build_object(
      'name', t.typname, 'kind', t.typtype::text,
      'base', CASE WHEN t.typbasetype <> 0 THEN format_type(t.typbasetype, t.typtypmod) END,
      'not_null', t.typnotnull, 'default', t.typdefault,
      'labels', CASE WHEN t.typtype = 'e' THEN (
        SELECT jsonb_agg(e.enumlabel ORDER BY e.enumsortorder)
        FROM pg_enum e WHERE e.enumtypid = t.oid
      ) END,
      'constraints', CASE WHEN t.typtype = 'd' THEN (
        SELECT coalesce(jsonb_agg(jsonb_build_object(
          'name', c.conname, 'type', c.contype::text,
          'definition', pg_get_constraintdef(c.oid, true)
        ) ORDER BY c.conname), '[]'::jsonb)
        FROM pg_constraint c WHERE c.contypid = t.oid
      ) END,
      'attributes', CASE WHEN t.typtype = 'c' THEN (
        SELECT coalesce(jsonb_agg(jsonb_build_object(
          'name', a.attname, 'ordinal', a.attnum,
          'type', format_type(a.atttypid, a.atttypmod),
          'not_null', a.attnotnull
        ) ORDER BY a.attnum), '[]'::jsonb)
        FROM pg_attribute a
        WHERE a.attrelid = t.typrelid AND a.attnum > 0 AND NOT a.attisdropped
      ) END
    ) ORDER BY t.typname), '[]'::jsonb)
    FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
    WHERE n.nspname = current_schema() AND (
      t.typtype IN ('d', 'e') OR (
        t.typtype = 'c' AND EXISTS (
          SELECT 1 FROM pg_class c WHERE c.oid = t.typrelid AND c.relkind = 'c'
        )
      )
    ))
)::text
"""


def _identity_payload(identity: DatabaseIdentity) -> dict[str, str]:
    return {
        "cluster_id": identity.cluster_id,
        "database_oid": identity.database_oid,
        "database": identity.database,
        "schema": identity.schema,
        "server_addr": identity.server_addr,
        "server_port": identity.server_port,
    }


def _fingerprint(payload: object) -> str:
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def schema_fingerprint(
    conn: SshSession,
    config: PostgresConfigAbc,
    deployment: DeploymentContext,
    credentials: DatabaseCredentials,
    *,
    executor: Executor,
) -> str:
    """Return a SHA-256 fingerprint of the current PostgreSQL schema.

    Runs a catalog query through a one-off psql container, parses its JSON output,
    and hashes the canonical JSON representation. The query covers columns,
    constraints, indexes, triggers, views, materialized views, sequences,
    functions, types, domains, enums, and composite types for the current schema.
    Raises PostgresBackupError when command output is not valid catalog JSON.
    """
    output = executor.remote_output(
        conn,
        psql_query_command(config, deployment, credentials, _SCHEMA_SQL),
        timeout=120.0,
    ).strip()
    try:
        return _fingerprint(json.loads(output))
    except (json.JSONDecodeError, TypeError, ValueError):
        raise PostgresBackupError(
            "could not read PostgreSQL schema fingerprint"
        ) from None


def validate_backup_filename(filename: str) -> str:
    """Validate and return a plain backup filename.

    Accepts names beginning with an ASCII letter or digit and containing only ASCII
    letters, digits, `.`, `_`, and `-`; rejects empty names and names containing
    `..`. Raises ValidationError for invalid names.
    """
    if (
        not filename
        or ".." in filename
        or _BACKUP_FILENAME_RE.fullmatch(filename) is None
    ):
        raise ValidationError(
            f"invalid backup filename: {filename!r}; pass a plain filename"
        )
    return filename


def backup_prune_cmd(config: PostgresConfigAbc, deployment: DeploymentContext) -> str:
    """Return a shell command that prunes expired backups.

    Removes old `<app>-<env>-*.dump` archives together with matching `.manifest`
    files and removes orphaned manifests whose archive no longer exists. Age is
    determined by `find -mtime +<keep_days>`; the helper only constructs the command.
    """
    pattern = f"{deployment.app_name}-{deployment.env_name}-*.dump"
    manifest_pattern = f"{pattern}.manifest"
    return (
        f"work=$(cd {path_expr(deployment.workpath)} && pwd -P)\n"
        f"backup_dir={_backup_dir_expr(deployment)}\n"
        'find "$backup_dir" -maxdepth 1 -type f'
        f" -name {shlex.quote(pattern)} -mtime +{config.keep_days} -print"
        ' | while IFS= read -r f; do rm -f -- "$f" "$f.manifest"; done\n'
        'find "$backup_dir" -maxdepth 1 -type f'
        f" -name {shlex.quote(manifest_pattern)} -mtime +{config.keep_days} -print"
        ' | while IFS= read -r f; do d=${f%.manifest}; [ -e "$d" ] || rm -f -- "$f"; done'
    )


def parse_manifest(text: str, *, migration_table: str) -> BackupManifest:
    """Parse a v2 (or legacy v1) tab-separated backup manifest.

    Validates the header, required STAGE/TARGET/ARCHIVE(/SCHEMA) records, table and
    migration uniqueness, row counts, and presence of `migration_table`. v2
    manifests carry a schema SHA-256; v1 manifests omit it. Raises ValidationError
    for malformed or inconsistent manifests.
    """
    lines = text.splitlines()
    if not lines or lines[0] not in (MANIFEST_HEADER, _LEGACY_MANIFEST_HEADER):
        raise ValidationError("backup manifest header/version is invalid")
    version = 2 if lines[0] == MANIFEST_HEADER else 1
    values: dict[str, list[str]] = {}
    tables: dict[str, int] = {}
    migrations: list[tuple[str, str]] = []
    for line in lines[1:]:
        if not line:
            continue
        parts = line.split("\t")
        key = parts[0]
        match key:
            case "STAGE" | "TARGET" | "ARCHIVE" | "SCHEMA":
                if key in values:
                    raise ValidationError(f"backup manifest has duplicate {key}")
                values[key] = parts[1:]
            case "TABLE":
                if len(parts) != 3 or not parts[1]:
                    raise ValidationError("backup manifest has invalid TABLE entry")
                name = parts[1]
                try:
                    count = int(parts[2])
                except ValueError as error:
                    raise ValidationError(
                        "backup manifest has invalid table count"
                    ) from error
                if count < 0 or name in tables:
                    raise ValidationError(
                        "backup manifest has duplicate/negative TABLE"
                    )
                tables[name] = count
            case "MIGRATION":
                if len(parts) != 3 or not parts[1] or not parts[2]:
                    raise ValidationError("backup manifest has invalid MIGRATION entry")
                migrations.append((parts[1], parts[2]))
            case _:
                raise ValidationError(f"backup manifest has unknown entry: {key}")
    required = {"STAGE", "TARGET", "ARCHIVE"}
    if version == 2:
        required.add("SCHEMA")
    if set(values) != required:
        raise ValidationError("backup manifest is missing required entries")
    if len(values["STAGE"]) != 1:
        raise ValidationError("backup manifest STAGE entry is invalid")
    if len(values["TARGET"]) != 6:
        raise ValidationError("backup manifest TARGET entry is invalid")
    if len(values["ARCHIVE"]) != 3:
        raise ValidationError("backup manifest ARCHIVE entry is invalid")
    schema_sha: str | None = None
    if version == 2:
        if len(values["SCHEMA"]) != 1 or len(values["SCHEMA"][0]) != 64:
            raise ValidationError("backup manifest SCHEMA entry is invalid")
        schema_sha = values["SCHEMA"][0]
    if len(set(migrations)) != len(migrations):
        raise ValidationError("backup manifest has duplicate MIGRATION entry")
    try:
        archive_bytes = int(values["ARCHIVE"][1])
    except ValueError as error:
        raise ValidationError(
            "backup manifest archive byte count is invalid"
        ) from error
    if archive_bytes < 0:
        raise ValidationError("backup manifest archive byte count is invalid")
    archive_filename = values["ARCHIVE"][2]
    validate_backup_filename(archive_filename)
    if migration_table not in tables:
        raise ValidationError(f"backup manifest does not include {migration_table}")
    return BackupManifest(
        env=values["STAGE"][0],
        target=DatabaseIdentity(
            cluster_id=values["TARGET"][0],
            database_oid=values["TARGET"][1],
            database=values["TARGET"][2],
            schema=values["TARGET"][3],
            server_addr=values["TARGET"][4],
            server_port=values["TARGET"][5],
        ),
        archive=BackupArchive(
            filename=archive_filename,
            sha256=values["ARCHIVE"][0],
            size_bytes=archive_bytes,
        ),
        tables=tables,
        migrations=tuple(migrations),
        schema_sha256=schema_sha,
    )


def run_backup_container(
    conn: SshSession,
    config: PostgresConfigAbc,
    deployment: DeploymentContext,
    *,
    executor: Executor,
    prune: bool = True,
) -> str:
    """Create, verify, and publish a consistent PostgreSQL backup.

    Requires `postgres.admin_database_uri`, reads the application's DATABASE_URI
    from the remote env file, verifies that both credentials identify the same
    cluster/database/schema, and fingerprints the schema. Inside one transaction it
    exports a snapshot, runs `pg_dump -Fc`, queries migration rows and table counts
    from the same snapshot, cross-checks the dump TOC, and atomically publishes the
    archive and v2 manifest. Rechecks the schema fingerprint afterward and fails with
    PostgresBackupError on identity, integrity, or schema drift. Returns the backup
    filename; optionally prunes expired backups.
    """
    admin_creds = require_admin_database_uri(config)
    app_creds = _fetch_database_credentials(conn, deployment, executor=executor)
    _verify_application_database_identity(
        conn, config, deployment, app_creds, admin_creds, executor=executor
    )
    host = admin_creds.host
    port = admin_creds.port
    user = admin_creds.user
    dbname = admin_creds.dbname
    schema_sha = schema_fingerprint(
        conn, config, deployment, admin_creds, executor=executor
    )
    filename = (
        f"{deployment.app_name}-{deployment.env_name}-"
        f"{time.strftime('%Y%m%d-%H%M%S')}.dump"
    )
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
  "SELECT 'MIGRATION' || chr(9) || app || chr(9) || name FROM {config.migration_table};" \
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
printf '%s\n' "$meta_tables" | grep -Fx {shlex.quote(config.migration_table)} >/dev/null
sha=$(sha256sum "$dtmp" | awk '{{print $1}}')
bytes=$(wc -c < "$dtmp" | tr -d ' ')
printf 'ESI-DB-BACKUP-MANIFEST\tv2\n' > "$mtmp"
printf 'STAGE\t%s\n' {shlex.quote(deployment.env_name)} >> "$mtmp"
printf 'SCHEMA\t%s\n' {shlex.quote(schema_sha)} >> "$mtmp"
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
    prelude = backup_dir_setup_prelude(deployment)
    pgpassword = shlex.quote(f"PGPASSWORD={admin_creds.password}")
    docker = (
        f"docker run --rm --network {deployment.network}"
        f" --name {deployment.container_name('backup')}"
        f' -v "$backup_dir:/backups"'
        f" -e {pgpassword}"
        f" {shlex.quote(config.image)} sh -c {shlex.quote(script)}"
    )
    executor.remote_output(conn, prelude + docker, timeout=1800.0)
    if (
        schema_fingerprint(conn, config, deployment, admin_creds, executor=executor)
        != schema_sha
    ):
        raise PostgresBackupError("schema changed during PostgreSQL backup")
    if prune:
        executor.remote_output(conn, backup_prune_cmd(config, deployment), timeout=60.0)
    return filename


def load_remote_backup(
    conn: SshSession,
    config: PostgresConfigAbc,
    deployment: DeploymentContext,
    filename: str,
    *,
    executor: Executor,
) -> LoadedBackup:
    """Load and verify a remote backup by filename.

    Checks that the archive and manifest are regular non-symlink files, parses the
    manifest, validates filename/environment agreement, verifies remote archive
    SHA-256 and byte size, reads the dump TOC through `pg_restore --list`, and
    requires TOC schemas/tables and the migration table to match the manifest.
    Returns LoadedBackup; raises PostgresBackupError on validation or integrity
    failure.
    """
    validate_backup_filename(filename)
    if not filename.startswith(f"{deployment.app_name}-{deployment.env_name}-"):
        raise PostgresBackupError(
            f"backup filename does not belong to env {deployment.env_name}: {filename!r}"
        )
    prelude = work_prelude(deployment.workpath)
    backup_root = _backup_dir_expr(deployment)
    dump_rel = f'"$backup_dir"/{shlex.quote(filename)}'
    manifest_rel = f'"$backup_dir"/{shlex.quote(filename + ".manifest")}'
    prelude = prelude + f"backup_dir={backup_root}\n"
    manifest_text = executor.remote_output(
        conn,
        f'{prelude}test -f {dump_rel} || {{ echo "backup dump missing" >&2; exit 1; }}'
        f'\ntest ! -L {dump_rel} || {{ echo "backup dump is symlink" >&2; exit 1; }}'
        f'\ntest -f {manifest_rel} || {{ echo "backup manifest missing" >&2; exit 1; }}'
        f'\ntest ! -L {manifest_rel} || {{ echo "backup manifest is symlink" >&2; exit 1; }}'
        f"\ncat {manifest_rel}",
        timeout=60.0,
    )
    try:
        manifest = parse_manifest(manifest_text, migration_table=config.migration_table)
    except ValidationError:
        raise PostgresBackupError("backup manifest is invalid") from None
    if manifest.archive.filename != filename:
        raise PostgresBackupError("backup manifest archive filename mismatch")
    if manifest.env != deployment.env_name:
        raise PostgresBackupError(
            f"backup manifest env {manifest.env!r} does not match {deployment.env_name!r}"
        )
    hash_out = executor.remote_output(
        conn,
        f"{prelude}sha256sum {dump_rel} | awk '{{print $1}}' && wc -c < {dump_rel} | tr -d ' '",
        timeout=60.0,
    ).split()
    if len(hash_out) != 2:
        raise PostgresBackupError("could not read backup archive hash/size")
    remote_sha, remote_size = hash_out
    if remote_sha != manifest.archive.sha256:
        raise PostgresBackupError("backup archive hash does not match manifest")
    try:
        remote_bytes = int(remote_size)
    except ValueError as error:
        raise PostgresBackupError("backup archive size is invalid") from error
    if remote_bytes != manifest.archive.size_bytes:
        raise PostgresBackupError("backup archive size does not match manifest")
    toc_text = executor.remote_output(
        conn,
        f"{prelude}docker run --rm --network {deployment.network}"
        f" --name {deployment.container_name('backup-toc')}"
        ' -v "$backup_dir:/backups:ro"'
        f" {shlex.quote(config.image)} pg_restore --list {shlex.quote('/backups/' + filename)}",
        timeout=120.0,
    )
    toc = parse_toc(toc_text)
    if toc.schemas != {manifest.target.schema}:
        raise PostgresBackupError(
            "backup archive contains tables outside the manifest schema"
        )
    if toc.tables != set(manifest.tables):
        raise PostgresBackupError("backup archive table set does not match manifest")
    if config.migration_table not in toc.tables:
        raise PostgresBackupError(
            f"backup archive does not contain {config.migration_table}"
        )
    manifest_sha = hashlib.sha256(manifest_text.encode("utf-8")).hexdigest()
    return LoadedBackup(
        manifest=manifest,
        manifest_sha256=manifest_sha,
        manifest_text=manifest_text,
        toc=toc,
    )


def parse_toc(text: str) -> BackupToc:
    """Parse `pg_restore --list` output into a BackupToc.

    Collects table names and schemas, and records sequence, view, foreign-table, and
    materialized-view objects as (kind, schema, name) plus functions as
    (schema, name). Malformed or unrecognized lines are skipped.
    """
    tables: set[str] = set()
    schemas: set[str] = set()
    objects: set[tuple[str, str, str]] = set()
    functions: set[tuple[str, str]] = set()
    for line in text.splitlines():
        tokens = line.split()
        if len(tokens) < 6 or not tokens[0].endswith(";"):
            continue
        kind = tokens[3]
        match kind:
            case "TABLE":
                if tokens[4] == "DATA":
                    if len(tokens) < 7:
                        continue
                    schema, name = tokens[5], tokens[6]
                else:
                    schema, name = tokens[4], tokens[5]
                schemas.add(schema)
                tables.add(name)
            case "SEQUENCE" | "VIEW" | "FOREIGN":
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
            case "MATERIALIZED" if tokens[4] == "VIEW":
                if tokens[5] == "DATA":
                    if len(tokens) < 9:
                        continue
                    schema, name = tokens[6], tokens[7]
                else:
                    if len(tokens) < 8:
                        continue
                    schema, name = tokens[5], tokens[6]
                schemas.add(schema)
                objects.add(("matview", schema, name))
            case "FUNCTION" if len(tokens) >= 6:
                schemas.add(tokens[4])
                functions.add((tokens[4], tokens[5].split("(", 1)[0]))
    return BackupToc(
        tables=frozenset(tables),
        schemas=frozenset(schemas),
        objects=frozenset(objects),
        functions=frozenset(functions),
    )


def _query_scalar(
    conn: SshSession,
    config: PostgresConfigAbc,
    deployment: DeploymentContext,
    credentials: DatabaseCredentials,
    sql: str,
    *,
    executor: Executor,
) -> str:
    output = executor.remote_output(
        conn, psql_query_command(config, deployment, credentials, sql), timeout=60.0
    ).strip()
    lines = [line for line in output.splitlines() if line.strip()]
    if len(lines) != 1:
        raise PostgresBackupError("PostgreSQL query did not return one scalar value")
    return lines[0]


def _query_int(
    conn: SshSession,
    config: PostgresConfigAbc,
    deployment: DeploymentContext,
    credentials: DatabaseCredentials,
    sql: str,
    *,
    executor: Executor,
) -> int:
    raw = _query_scalar(conn, config, deployment, credentials, sql, executor=executor)
    try:
        return int(raw)
    except ValueError:
        raise PostgresBackupError(
            "PostgreSQL query did not return an integer value"
        ) from None


def _fetch_database_metadata(
    conn: SshSession,
    config: PostgresConfigAbc,
    deployment: DeploymentContext,
    credentials: DatabaseCredentials,
    *,
    executor: Executor,
) -> tuple[dict[str, int], tuple[tuple[str, str], ...]]:
    sql = (
        "SELECT 'MIGRATION' || chr(9) || app || chr(9) || name "
        f"FROM {config.migration_table} "
        "UNION ALL "
        "SELECT 'TABLE' || chr(9) || tablename || chr(9) || "
        "(xpath('/row/c/text()', query_to_xml(format("
        "'SELECT count(*) AS c FROM %I.%I', schemaname, tablename), false, true, '')))[1]::text::bigint "
        "FROM pg_tables WHERE schemaname = current_schema()"
    )
    output = executor.remote_output(
        conn,
        psql_query_command(config, deployment, credentials, sql),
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
                try:
                    tables[parts[1]] = int(parts[2])
                except ValueError:
                    raise PostgresBackupError(
                        "PostgreSQL metadata table count is invalid"
                    ) from None
    return tables, tuple(migrations)


def _require_restore_target_ready(
    conn: SshSession,
    config: PostgresConfigAbc,
    deployment: DeploymentContext,
    credentials: DatabaseCredentials,
    *,
    executor: Executor,
) -> None:
    schema_ok = _query_scalar(
        conn,
        config,
        deployment,
        credentials,
        "SELECT has_schema_privilege(current_user, current_schema(), 'CREATE')",
        executor=executor,
    )
    if schema_ok not in ("t", "true", "1"):
        raise PostgresBackupError(
            "restore connection lacks CREATE privilege on target schema"
        )
    session_count = _query_int(
        conn,
        config,
        deployment,
        credentials,
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
        "AND pid <> pg_backend_pid() AND backend_type = 'client backend'",
        executor=executor,
    )
    if session_count > 0:
        raise PostgresBackupError(
            "target database still has active client/PgBouncer sessions; "
            "drain them before restore"
        )


@dataclass(frozen=True, slots=True)
class _RestoreTargetState:
    target_identity: DatabaseIdentity
    target_credentials: DatabaseCredentials
    target_database: str
    live_tables: dict[str, int]
    live_migrations: tuple[tuple[str, str], ...]
    live_schema_sha256: str | None


def _preflight_in_place_target(
    conn: SshSession,
    config: PostgresConfigAbc,
    deployment: DeploymentContext,
    manifest: BackupManifest,
    admin_creds: DatabaseCredentials,
    admin_identity: DatabaseIdentity,
    *,
    executor: Executor,
) -> _RestoreTargetState:
    if manifest.schema_sha256 is None:
        raise PostgresBackupError(
            "in-place restore refused: v1 backup has no schema fingerprint; restore to a new database"
        )
    live_schema_state = schema_fingerprint(
        conn, config, deployment, admin_creds, executor=executor
    )
    if live_schema_state != manifest.schema_sha256:
        raise PostgresBackupError(
            "in-place restore refused: live database schema differs from backup"
        )
    live_tables, live_migrations = _fetch_database_metadata(
        conn, config, deployment, admin_creds, executor=executor
    )
    if live_tables != manifest.tables:
        raise PostgresBackupError(
            "in-place restore refused: live table row counts differ from backup archive"
        )
    if tuple(sorted(live_migrations)) != tuple(sorted(manifest.migrations)):
        raise PostgresBackupError(
            f"in-place restore refused: live {config.migration_table} ledger differs from backup"
        )
    return _RestoreTargetState(
        target_identity=admin_identity,
        target_credentials=admin_creds,
        target_database=manifest.target.database,
        live_tables=live_tables,
        live_migrations=tuple(sorted(live_migrations)),
        live_schema_sha256=live_schema_state,
    )


def _preflight_staged_target(
    conn: SshSession,
    config: PostgresConfigAbc,
    deployment: DeploymentContext,
    manifest: BackupManifest,
    admin_creds: DatabaseCredentials,
    admin_identity: DatabaseIdentity,
    *,
    executor: Executor,
) -> _RestoreTargetState:
    if not config.restore_target_db:
        raise ConfigError("postgres.restore_target_db: required")
    target_database = config.restore_target_db
    target_credentials = replace(admin_creds, dbname=target_database)
    target_identity = _query_identity(
        conn, config, deployment, target_credentials, executor=executor
    )
    if (
        target_identity.cluster_id != manifest.target.cluster_id
        or target_identity.schema != manifest.target.schema
        or (target_identity.server_addr, target_identity.server_port)
        != (admin_identity.server_addr, admin_identity.server_port)
        or target_identity.database != target_database
    ):
        raise PostgresBackupError(
            "staged restore target is not the configured empty database in the same cluster"
        )
    if (
        target_identity.database_oid == manifest.target.database_oid
        or target_database == manifest.target.database
    ):
        raise PostgresBackupError(
            "staged restore target must differ from the source database"
        )
    object_count = _query_int(
        conn,
        config,
        deployment,
        target_credentials,
        "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = current_schema() AND c.relkind IN ('r','p','v','m','S','f')",
        executor=executor,
    )
    if object_count != 0:
        raise PostgresBackupError("staged restore target database is not empty")
    return _RestoreTargetState(
        target_identity=target_identity,
        target_credentials=target_credentials,
        target_database=target_database,
        live_tables={},
        live_migrations=(),
        live_schema_sha256=None,
    )


def _ensure_containers_stopped(
    conn: SshSession,
    deployment: DeploymentContext,
    *,
    executor: Executor,
) -> None:
    if not deployment.application_containers:
        raise PostgresBackupError(
            "DeploymentContext.application_containers must not be empty"
        )
    names = list(deployment.application_containers)
    loop = (
        "for name in " + shlex.join(names) + "; do err=$(mktemp); "
        'state=$(docker inspect -f \'{{.State.Running}}\' "$name" 2>"$err"); rc=$?; '
        'if [ "$rc" -eq 0 ]; then printf "STATE\t%s\t%s\n" "$name" "$state"; '
        'elif grep -qi "no such" "$err"; then printf "MISSING\t%s\n" "$name"; '
        'else printf "ERROR\t%s\t%s\n" "$name" "$rc"; fi; rm -f "$err"; done'
    )
    output = executor.remote_output(conn, loop, timeout=60.0)
    running: list[str] = []
    unknown: list[str] = []
    for line in output.splitlines():
        parts = line.split("\t")
        if parts[0] == "STATE" and len(parts) == 3 and parts[2] == "true":
            running.append(parts[1])
        elif parts[0] == "ERROR" or (parts[0] == "STATE" and len(parts) != 3):
            unknown.append(parts[1] if len(parts) > 1 else "unknown")
    if unknown:
        raise PostgresBackupError(
            "could not determine application container state; refusing restore: "
            + ", ".join(unknown)
        )
    if running:
        raise PostgresBackupError(
            "application containers still running; stop them before restore: "
            + ", ".join(running)
        )


_FRESH_TARGET_OBJECTS_SQL = """
SELECT coalesce(jsonb_agg(entry ORDER BY entry), '[]'::jsonb)::text
FROM (
  SELECT 'relation:' || n.nspname || '.' || c.relname AS entry
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = current_schema()
    AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
  UNION ALL
  SELECT 'function:' || n.nspname || '.' || p.proname
  FROM pg_proc p
  JOIN pg_namespace n ON n.oid = p.pronamespace
  LEFT JOIN pg_depend dep
    ON dep.objid = p.oid
    AND dep.classid = 'pg_proc'::regclass
    AND dep.deptype = 'e'
  WHERE n.nspname = current_schema() AND dep.objid IS NULL
  UNION ALL
  SELECT 'type:' || n.nspname || '.' || t.typname
  FROM pg_type t
  JOIN pg_namespace n ON n.oid = t.typnamespace
  WHERE n.nspname = current_schema() AND (
    t.typtype IN ('d', 'e') OR (
      t.typtype = 'c' AND EXISTS (
        SELECT 1 FROM pg_class c
        WHERE c.oid = t.typrelid AND c.relkind = 'c'
      )
    )
  )
) AS objects
"""


def _fetch_fresh_target_objects(
    conn: SshSession,
    config: PostgresConfigAbc,
    deployment: DeploymentContext,
    credentials: DatabaseCredentials,
    *,
    executor: Executor,
) -> list[str]:
    output = executor.remote_output(
        conn,
        psql_query_command(config, deployment, credentials, _FRESH_TARGET_OBJECTS_SQL),
        timeout=60.0,
    )
    raw = output.strip()
    if not raw:
        raise PostgresBackupError("could not read fresh-target schema objects")
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        raise PostgresBackupError(
            "could not parse fresh-target schema objects"
        ) from None
    if not isinstance(parsed, list) or not all(
        isinstance(item, str) for item in parsed
    ):
        raise PostgresBackupError("invalid fresh-target schema object list")
    return sorted(parsed)


def _preflight_fresh_restore(
    conn: SshSession,
    config: PostgresConfigAbc,
    deployment: DeploymentContext,
    filename: str,
    manifest: BackupManifest,
    manifest_sha: str,
    *,
    executor: Executor,
) -> RestorePreflight:
    if manifest.schema_sha256 is None:
        raise PostgresBackupError(
            "fresh-target restore refused: backup has no schema fingerprint"
        )
    admin_creds = require_admin_database_uri(config)
    app_creds = _fetch_database_credentials(conn, deployment, executor=executor)
    if app_creds.dbname != admin_creds.dbname:
        raise PostgresBackupError(
            "fresh-target restore refused: DATABASE_URI and admin_database_uri "
            "target different databases"
        )
    target_identity = _query_identity(
        conn, config, deployment, admin_creds, executor=executor
    )
    if manifest.env != deployment.env_name:
        raise PostgresBackupError("backup manifest env does not match current env")
    if target_identity.database != manifest.target.database:
        raise PostgresBackupError(
            "fresh-target restore refused: target database name differs from backup"
        )
    if target_identity.schema != manifest.target.schema:
        raise PostgresBackupError(
            "fresh-target restore refused: target schema differs from backup"
        )
    _ensure_containers_stopped(conn, deployment, executor=executor)
    target_objects = _fetch_fresh_target_objects(
        conn, config, deployment, admin_creds, executor=executor
    )
    if target_objects:
        raise PostgresBackupError(
            "fresh-target restore refused: target schema is not empty"
        )
    _require_restore_target_ready(
        conn, config, deployment, admin_creds, executor=executor
    )
    payload = {
        "operation": "deploy-restore-fresh-target",
        "env": deployment.env_name,
        "filename": filename,
        "archive_sha256": manifest.archive.sha256,
        "archive_bytes": manifest.archive.size_bytes,
        "manifest_sha256": manifest_sha,
        "backup_schema_sha256": manifest.schema_sha256,
        "manifest_target": _identity_payload(manifest.target),
        "target_identity": list(target_identity.as_tuple()),
        "target_schema_objects": target_objects,
    }
    fingerprint = _fingerprint(payload)
    return RestorePreflight(
        mode=RestoreMode.FRESH_TARGET,
        filename=filename,
        manifest=manifest,
        manifest_sha256=manifest_sha,
        target_identity=target_identity,
        target_credentials=admin_creds,
        target_database=target_identity.database,
        live_tables={},
        live_migrations=(),
        fingerprint=fingerprint,
        live_schema_sha256=None,
    )


def preflight_restore(
    conn: SshSession,
    config: PostgresConfigAbc,
    deployment: DeploymentContext,
    filename: str,
    *,
    mode: RestoreMode,
    executor: Executor,
) -> RestorePreflight:
    """Run read-only restore checks and compute a confirmation fingerprint.

    Parses and validates `mode`, loads and verifies the remote backup, requires
    application containers to be stopped, and checks target identity, database
    configuration, schema and row-count agreement, migration ledger equality,
    privileges, and absence of competing sessions as required by each mode. STAGED
    targets `restore_target_db`; IN_PLACE validates the live database; FRESH_TARGET
    requires an empty target database. Returns RestorePreflight; performs no writes.
    Raises ValidationError for an invalid mode, ConfigError or PostgresBackupError
    for configuration, verification, or target-state failures.
    """
    try:
        mode = RestoreMode(mode)
    except ValueError:
        raise ValidationError("invalid restore mode") from None
    loaded = load_remote_backup(conn, config, deployment, filename, executor=executor)
    manifest = loaded.manifest
    manifest_sha = loaded.manifest_sha256
    if mode is RestoreMode.FRESH_TARGET:
        return _preflight_fresh_restore(
            conn,
            config,
            deployment,
            filename,
            manifest,
            manifest_sha,
            executor=executor,
        )
    admin_creds = require_admin_database_uri(config)
    app_creds = _fetch_database_credentials(conn, deployment, executor=executor)
    admin_identity = _verify_application_database_identity(
        conn, config, deployment, app_creds, admin_creds, executor=executor
    )
    if admin_identity != manifest.target:
        raise PostgresBackupError(
            "backup manifest target identity does not match current database"
        )
    if manifest.env != deployment.env_name:
        raise PostgresBackupError("backup manifest env does not match current env")
    _ensure_containers_stopped(conn, deployment, executor=executor)
    if mode is RestoreMode.IN_PLACE:
        target = _preflight_in_place_target(
            conn,
            config,
            deployment,
            manifest,
            admin_creds,
            admin_identity,
            executor=executor,
        )
    else:
        target = _preflight_staged_target(
            conn,
            config,
            deployment,
            manifest,
            admin_creds,
            admin_identity,
            executor=executor,
        )
    _require_restore_target_ready(
        conn, config, deployment, target.target_credentials, executor=executor
    )
    payload = {
        "operation": "deploy-restore",
        "mode": mode.value,
        "env": deployment.env_name,
        "filename": filename,
        "archive_sha256": manifest.archive.sha256,
        "archive_bytes": manifest.archive.size_bytes,
        "manifest_sha256": manifest_sha,
        "backup_schema_sha256": manifest.schema_sha256,
        "live_schema_sha256": target.live_schema_sha256,
        "source_target": _identity_payload(manifest.target),
        "target_identity": list(target.target_identity.as_tuple()),
        "target_database": target.target_database,
        "live_tables": target.live_tables,
        "live_migrations": [list(item) for item in target.live_migrations],
    }
    return RestorePreflight(
        mode=mode,
        filename=filename,
        manifest=manifest,
        manifest_sha256=manifest_sha,
        target_identity=target.target_identity,
        target_credentials=target.target_credentials,
        target_database=target.target_database,
        live_tables=target.live_tables,
        live_migrations=target.live_migrations,
        fingerprint=_fingerprint(payload),
        live_schema_sha256=target.live_schema_sha256,
    )


def print_restore_preflight(preflight: RestorePreflight) -> None:
    """Print a human-readable restore preflight report.

    Reports the mode, backup filename/checksum/size, target database, table count and
    expected row total, live-versus-backup counts in IN_PLACE mode, and the
    confirmation fingerprint required for apply.
    """
    print(f"restore preflight: ok ({preflight.mode})")
    print(
        f"backup: {preflight.filename} sha256={preflight.manifest.archive.sha256} bytes={preflight.manifest.archive.size_bytes}"
    )
    print(f"target database: {preflight.target_database}")
    print(
        f"tables: {len(preflight.manifest.tables)} expected rows: {sum(preflight.manifest.tables.values())}"
    )
    if preflight.mode is RestoreMode.IN_PLACE:
        for table_name in sorted(
            set(preflight.live_tables) | set(preflight.manifest.tables)
        ):
            live = preflight.live_tables.get(table_name)
            expected = preflight.manifest.tables.get(table_name)
            print(f"  {table_name}: live={live} backup={expected}")
    print(f"confirm_fingerprint: {preflight.fingerprint}")


def _verify_restored_database(
    conn: SshSession,
    config: PostgresConfigAbc,
    deployment: DeploymentContext,
    preflight: RestorePreflight,
    *,
    executor: Executor,
) -> None:
    restored_identity = _query_identity(
        conn, config, deployment, preflight.target_credentials, executor=executor
    )
    if restored_identity != preflight.target_identity:
        raise PostgresBackupError("restored database identity differs from preflight")
    _ensure_containers_stopped(conn, deployment, executor=executor)
    if preflight.manifest.schema_sha256 is not None:
        restored_schema = schema_fingerprint(
            conn, config, deployment, preflight.target_credentials, executor=executor
        )
        if restored_schema != preflight.manifest.schema_sha256:
            raise PostgresBackupError("restored schema differs from backup")
    restored_tables, restored_migrations = _fetch_database_metadata(
        conn, config, deployment, preflight.target_credentials, executor=executor
    )
    if restored_tables != preflight.manifest.tables:
        raise PostgresBackupError("restored table row counts differ from backup")
    if tuple(sorted(restored_migrations)) != tuple(
        sorted(preflight.manifest.migrations)
    ):
        raise PostgresBackupError(
            f"restored {config.migration_table} differs from backup"
        )


def perform_restore(
    conn: SshSession,
    config: PostgresConfigAbc,
    deployment: DeploymentContext,
    preflight: RestorePreflight,
    *,
    executor: Executor,
) -> None:
    """Apply a previously confirmed PostgreSQL restore.

    Re-runs preflight for the same mode and refuses to write if the fingerprint
    changed. Copies the archive to a temporary directory, verifies its SHA-256, and
    runs `pg_restore --single-transaction --exit-on-error` in a one-off container;
    IN_PLACE adds `--clean --if-exists`. Preparation failures before database write
    raise PostgresBackupError. Failures during/after write or post-verification raise
    RestoreOutcomeUnknownError; do not retry automatically.
    """
    current = preflight_restore(
        conn,
        config,
        deployment,
        preflight.filename,
        mode=preflight.mode,
        executor=executor,
    )
    if current.fingerprint != preflight.fingerprint:
        raise PostgresBackupError(
            "restore target state changed before write; rerun preflight"
        )
    credentials = preflight.target_credentials
    clean_option = (
        "--clean --if-exists " if preflight.mode is RestoreMode.IN_PLACE else ""
    )
    pgpassword = shlex.quote(f"PGPASSWORD={credentials.password}")
    script = f"""set -eu
umask 077
if ! work=$(cd {path_expr(deployment.workpath)} && pwd -P); then exit 21; fi
backup_dir={_backup_dir_expr(deployment)}
src="$backup_dir"/{shlex.quote(preflight.filename)}
if ! test -f "$src" || test -L "$src"; then echo "restore archive is missing or invalid" >&2; exit 21; fi
if ! tmpdir=$(mktemp -d /tmp/esi-restore.XXXXXX); then exit 21; fi
trap 'rm -rf -- "$tmpdir"' EXIT
if ! cp -- "$src" "$tmpdir/archive.dump"; then exit 21; fi
if ! chmod 400 "$tmpdir/archive.dump"; then exit 21; fi
if ! actual=$(sha256sum "$tmpdir/archive.dump" | awk '{{print $1}}'); then exit 21; fi
if test "$actual" != {shlex.quote(preflight.manifest.archive.sha256)}; then echo "restore archive checksum mismatch" >&2; exit 21; fi
docker_rc=0
docker run --rm --network {deployment.network} --name {deployment.container_name('restore')} -v "$tmpdir:/restore:ro" -e {pgpassword} {shlex.quote(config.image)} pg_restore {clean_option}--single-transaction --exit-on-error -w -d {shlex.quote(_connection_info(credentials))} /restore/archive.dump || docker_rc=$?
if test "$docker_rc" -ne 0; then exit 20; fi
"""
    try:
        executor.remote_output(conn, script, timeout=1800.0)
    except CommandError as exc:
        if exc.return_code == 21:
            raise PostgresBackupError(
                "restore preparation failed before database write; nothing was applied"
            ) from None
        raise RestoreOutcomeUnknownError(
            "restore",
            preflight.filename,
            CommandError,
            preflight.filename,
            detail="restore command did not return a trustworthy success status",
        ) from None
    except SshError as exc:
        raise RestoreOutcomeUnknownError(
            "restore",
            preflight.filename,
            type(exc),
            preflight.filename,
            detail="SSH connection was interrupted after the restore command was issued",
        ) from None
    try:
        _verify_restored_database(
            conn, config, deployment, preflight, executor=executor
        )
    except Exception as exc:
        raise RestoreOutcomeUnknownError(
            "restore",
            preflight.filename,
            type(exc),
            preflight.filename,
            detail="restore post-verification failed",
        ) from None


def run_restore_container(
    conn: SshSession,
    config: PostgresConfigAbc,
    deployment: DeploymentContext,
    filename: str,
    *,
    apply: bool = False,
    confirm: str = "",
    mode: RestoreMode = RestoreMode.STAGED,
    on_backup: Callable[[], None] | None = None,
    on_applied: Callable[[], None] | None = None,
    executor: Executor,
) -> bool:
    """Preflight (default) or apply a verified whole-database restore.

    Always prints the preflight report. Without `apply`, returns False and performs
    no write. Apply requires a non-empty `confirm` matching the printed fingerprint,
    rechecks that target state is unchanged, creates a protection backup with
    pruning disabled for IN_PLACE mode, invokes `on_backup` after that backup and
    `on_applied` after restore, and returns True.
    """
    preflight = preflight_restore(
        conn, config, deployment, filename, mode=mode, executor=executor
    )
    print_restore_preflight(preflight)
    if not apply:
        return False
    if not confirm:
        raise ValidationError("restore --apply requires --confirm <fingerprint>")
    if confirm != preflight.fingerprint:
        raise ValidationError(
            "restore confirmation fingerprint mismatch; rerun preflight"
        )
    rechecked = preflight_restore(
        conn, config, deployment, filename, mode=preflight.mode, executor=executor
    )
    if rechecked.fingerprint != confirm:
        raise PostgresBackupError(
            "restore target state changed after confirmation; rerun preflight"
        )
    if preflight.mode is RestoreMode.IN_PLACE:
        run_backup_container(conn, config, deployment, executor=executor, prune=False)
        if on_backup is not None:
            on_backup()
    perform_restore(conn, config, deployment, rechecked, executor=executor)
    if on_applied is not None:
        on_applied()
    if preflight.mode is RestoreMode.IN_PLACE:
        print(
            "in-place restore applied; verify application state before resuming traffic"
        )
    elif preflight.mode is RestoreMode.FRESH_TARGET:
        print(
            "fresh-target restore applied; verify application state before resuming traffic"
        )
    else:
        print(
            "staged restore verified; switching the production database is a separate manual step"
        )
    return True


def _join_remote(directory: str, name: str) -> str:
    return f"{directory.rstrip('/')}/{name}" if directory != "/" else f"/{name}"


def _resolve_remote_backup_dir(
    conn: SshSession,
    deployment: DeploymentContext,
    *,
    executor: Executor,
) -> str:
    result = executor.remote(
        conn,
        backup_dir_prelude(deployment) + 'printf "%s\\n" "$backup_dir"',
        timeout=60.0,
        check=True,
        quiet=True,
    )
    lines = result.stdout.splitlines()
    if len(lines) != 1 or not lines[0].startswith("/"):
        raise PostgresBackupError("remote backup directory path is invalid")
    return lines[0]


def _remote_backup_file_exists(
    conn: SshSession,
    deployment: DeploymentContext,
    filename: str,
    *,
    executor: Executor,
) -> bool:
    file_expr = f'"$backup_dir"/{shlex.quote(filename)}'
    command = (
        backup_dir_prelude(deployment)
        + f"if test -e {file_expr} || test -L {file_expr}; then exit 0; fi\n"
        "exit 1\n"
    )
    result = executor.remote(conn, command, timeout=60.0, check=False, quiet=True)
    return result.return_code == 0


def _remote_regular_file_size(
    conn: SshSession,
    deployment: DeploymentContext,
    filename: str,
    *,
    executor: Executor,
) -> int | None:
    file_expr = f'"$backup_dir"/{shlex.quote(filename)}'
    command = (
        backup_dir_prelude(deployment)
        + f"if ! test -f {file_expr} || test -L {file_expr}; then exit 1; fi\n"
        + f"stat -c %s -- {file_expr}\n"
    )
    result = executor.remote(conn, command, timeout=60.0, check=False, quiet=True)
    if result.return_code != 0:
        return None
    size_text = result.stdout.strip()
    try:
        total = int(size_text)
    except ValueError as exc:
        raise PostgresBackupError(f"remote backup size is invalid: {filename}") from exc
    if total < 0:
        raise PostgresBackupError(f"remote backup size is invalid: {filename}")
    return total


def download_remote_backup(
    conn: SshSession,
    deployment: DeploymentContext,
    filename: str,
    dest_dir: Path,
    *,
    overwrite: bool = False,
    executor: Executor,
) -> tuple[Path, ...]:
    """Download a remote backup archive and optional manifest locally.

    Validates the filename, requires the remote archive to be a regular non-symlink
    file, and downloads its `.manifest` sidecar when present and not already named.
    Refuses existing local targets unless `overwrite` is True. Writes to a temporary
    file in `dest_dir`, verifies size, fsyncs, and atomically replaces the target.
    Returns paths in archive-then-manifest order; raises PostgresBackupError on
    validation, size, or filesystem failures.
    """
    validated = validate_backup_filename(filename)
    archive_size = _remote_regular_file_size(
        conn, deployment, validated, executor=executor
    )
    if archive_size is None:
        raise PostgresBackupError(
            f"remote backup file is missing or invalid: {validated}"
        )
    files: list[tuple[str, int]] = [(validated, archive_size)]
    if not validated.endswith(".manifest"):
        manifest_name = f"{validated}.manifest"
        manifest_size = _remote_regular_file_size(
            conn, deployment, manifest_name, executor=executor
        )
        if manifest_size is not None:
            files.append((manifest_name, manifest_size))
    destination_dir = Path(dest_dir).expanduser()
    destination_dir.mkdir(parents=True, exist_ok=True)
    targets = [(name, destination_dir / name, size) for name, size in files]
    if not overwrite:
        for _, target, _ in targets:
            if target.exists():
                raise PostgresBackupError(
                    f"local backup already exists: {target}; pass --overwrite to replace"
                )
    remote_dir = _resolve_remote_backup_dir(conn, deployment, executor=executor)
    downloaded: list[Path] = []
    for name, target, expected_size in targets:
        temp_path = target.with_name(f".{name}.part-{os.getpid()}")
        try:
            conn.get(_join_remote(remote_dir, name), temp_path)
            if temp_path.stat().st_size != expected_size:
                raise PostgresBackupError(f"downloaded backup size mismatch: {name}")
            with temp_path.open("r+b") as handle:
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, target)
        finally:
            temp_path.unlink(missing_ok=True)
        downloaded.append(target)
    return tuple(downloaded)


def upload_remote_backup(
    conn: SshSession,
    deployment: DeploymentContext,
    local_path: Path,
    *,
    overwrite: bool = False,
    executor: Executor,
) -> tuple[str, ...]:
    """Upload a local backup archive and manifest to the remote backup dir.

    Validates the local file and filename, requires a sibling `.manifest` for
    archives, and refuses existing remote files unless `overwrite` is True. Uploads
    to temporary remote names, verifies byte size, and moves into place; cleans
    temporary files on failure. Returns uploaded names in archive-then-manifest
    order; raises PostgresBackupError for missing files, conflicts, or transfer
    errors.
    """
    path = Path(local_path).expanduser()
    if not path.is_file():
        raise PostgresBackupError(f"local backup file does not exist: {path}")
    filename = validate_backup_filename(path.name)
    files = [path]
    if not filename.endswith(".manifest"):
        manifest = path.with_name(f"{filename}.manifest")
        if not manifest.is_file():
            raise PostgresBackupError(
                f"local backup manifest does not exist: {manifest}"
            )
        files.append(manifest)
    if not overwrite:
        for file_path in files:
            if _remote_backup_file_exists(
                conn, deployment, file_path.name, executor=executor
            ):
                raise PostgresBackupError(
                    f"remote backup already exists: {file_path.name}; "
                    "pass --overwrite to replace"
                )
    remote_dir = _resolve_remote_backup_dir(conn, deployment, executor=executor)
    uploaded: list[str] = []
    for file_path in files:
        name = file_path.name
        size = file_path.stat().st_size
        temp_remote = _join_remote(remote_dir, f".{name}.part-{os.getpid()}")
        final_remote = _join_remote(remote_dir, name)
        try:
            conn.put(file_path, temp_remote, mkdir=True)
            executor.remote(
                conn,
                "set -e\n"
                f"size=$(stat -c %s -- {shlex.quote(temp_remote)})\n"
                f'test "$size" = {size}\n'
                f"mv -f -- {shlex.quote(temp_remote)} {shlex.quote(final_remote)}\n",
                timeout=60.0,
                check=True,
                quiet=True,
            )
        finally:
            try:
                executor.remote(
                    conn,
                    f"rm -f -- {shlex.quote(temp_remote)}",
                    timeout=30.0,
                    check=False,
                    quiet=True,
                )
            except Exception:
                pass
        uploaded.append(name)
    return tuple(uploaded)
