# ClickHouse backups and restores

`deploy_kit.clickhouse` implements whole-database ClickHouse backup, archive verification, restore planning, and explicit restore. Database connections are injected through protocols, so the kit does not require a ClickHouse driver dependency.

## Configuration and protocols

`ClickHouseConfigAbc` lives at `env.clickhouse`:

- `backup_container_dir`: container-visible backup directory, default `/backups`.
- `schema_timeout`, `backup_timeout`, `restore_timeout`: positive timeouts used by container commands.

The module defines two protocols:

- `ClickHouseSession`: query, command, and raw-client access. `query(sql, parameters=None)` returns rows; `command(sql, parameters=None)` executes non-query SQL; `raw_client()` exposes raw streaming/insert operations.
- `RawClickHouseClient`: `raw_stream(query, *, fmt=None)` for exported streams and `raw_insert(table, *, insert_block=None, fmt=None)` for Native insertion.

`ClickHouseTableKind` is `table` or `view`. Views include ClickHouse view-like and schema-only engines; tables carry row data. `ClickHouseRestoreMode` is `empty-target` (refuse to overwrite existing tables) or `in-place` (requires identical table set and allows replacing existing objects). `BACKUP_FORMAT = 1`; archives with another format are rejected.

## Models

- `ClickHouseBackupTable`: name, engine, kind, source row count, SQL/data member paths, SQL/data SHA-256 values, and data byte count. Views have no data fields; tables require them.
- `ClickHouseBackupManifest`: format version, application/environment, source database, ClickHouse version, creation timestamp, tables, archive name/SHA-256/bytes.
- `ClickHouseRestorePlan`: loaded manifest, target database, mode, whether the target exists, existing `(table, engine)` pairs, and a confirmation fingerprint.
- `ClickHouseRestoreResult`: target database and sorted `(table, actual_rows)` pairs for data tables only.

Archive names are validated with `validate_backup_filename` and must end in `.tar.gz`. Target database names are validated with `validate_target_database` and must be simple identifiers.

## Creating and verifying a backup

`create_clickhouse_backup(conn, *, app, env, output_dir, database)`:

1. Validates app, env, and database before I/O.
2. Creates `output_dir` and refuses to overwrite an existing archive or sidecar manifest.
3. Queries the server version and current database tables in deterministic name order.
4. Writes schema SQL and a gzip-compressed Native data stream for each data table. Views get schema SQL only; engine families considered views are marked schema-only.
5. Stages files and atomically publishes `{app}-{env}-clickhouse-{UTC timestamp}.tar.gz` plus its `.manifest` sidecar.
6. Cleans staging artifacts on failure.

`load_backup_manifest(backup_dir, archive_name)` validates the sidecar JSON schema, format version, names, regexes, checksums, file paths, kinds, view/table field rules, and archive-name agreement. It raises `ClickHouseBackupError` for invalid manifests.

`verify_backup_archive(backup_dir, manifest)` checks the archive on disk: existence, exact size and SHA-256, tar member safety (regular files only, no duplicates, no undeclared members), completeness against the manifest, per-file checksums, and equality of embedded `manifest.json` with the manifest payload (excluding archive metadata fields). It does not extract files. Failures are `ClickHouseBackupError`.

## Planning a restore

`plan_clickhouse_restore(conn, backup_dir, archive_name, *, target_database, mode)` is read-only. It validates target and mode before inspecting the target, loads the manifest, verifies the archive, then inspects target databases, tables, and active parts.

Mode rules:

- `empty-target`: target must not contain tables. Existing tables are a `ClickHouseBackupError`.
- `in-place`: existing target table names must exactly equal the backup table names; table engines participate in the fingerprint.

The plan fingerprint is a SHA-256 of canonical JSON covering format, archive name/checksum, target database, mode, target existence, existing table/engine pairs, and existing part counts/bytes. Any change to target state between preflight and apply invalidates the fingerprint.

`format_restore_preflight(plan)` returns the newline-terminated preflight report: archive filename, source database, target database, table count with data-table row total (views excluded), target existence and existing table count, mode, and fingerprint. It only formats; callers print or log the result.

## Applying a restore

`apply_clickhouse_restore(conn, *, backup_dir, plan, confirm)` requires a non-empty confirmation equal to the plan fingerprint. It recomputes target state and fails with `ClickHouseBackupError` if the state changed. It then:

1. Re-verifies and extracts the archive to a temporary directory.
2. Creates the target database when absent.
3. Removes existing views/schema-only objects before base tables in in-place mode.
4. Applies base table DDL in manifest order, rewriting source database identifiers to the quoted target database. Missing replacement targets are errors.
5. Streams gzip Native data into each non-empty table through `raw_insert`; empty tables receive no data stream.
6. Applies view DDL after table data.
7. Re-counts each base table and fails if actual rows exceed the backup row count (fewer rows can be legitimate, for example due to merges), and verifies the final table-name set equals the manifest.
8. Returns `ClickHouseRestoreResult` with actual row counts for data tables only.

Restore is not transactional across objects. A failure can leave a partially modified ClickHouse database; the exception identifies the failure, but the caller must inspect state manually. Cleanup of extracted temporary files is best-effort on failure.

## Caller responsibilities

The kit formats and validates backup/restore operations but does not run application migrations or decide when traffic can resume. A project should:

- Run a fresh backup before migrations, verify it, run migrations through its own tooling, and restore from the verified backup on failure.
- Print a preflight report and require an explicit `--confirm <fingerprint>` before applying restore.
- Keep ClickHouse credentials outside archive metadata and normal logs.
- Treat a failed apply as a manual-intervention point; do not automatically retry.
