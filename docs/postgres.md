# PostgreSQL backups and restores

`deploy_kit.postgres` implements the framework-independent parts of whole-database PostgreSQL backup, verification, preflight, and restore. Application migration commands, schema changes, migration ordering, prompts, and rollback policy remain in the consuming project.

## Configuration and connection context

PostgreSQL settings live under the selected environment at `env.postgres` (`PostgresConfigAbc`) with defaults including `image`, `keep_days`, and `migration_table` (`django_migrations` by default). `admin_database_uri` is required by operations that need admin credentials and is hidden from repr. `restore_target_db` selects the staging database for staged restores.

`DeploymentContext` carries application/runtime identity separately: application name, environment name, workpath, network, env file, application container names, and backup path settings. `deployment.backup_host_path` returns the concrete host path for `ContainerMount.source`: an absolute or `~`-prefixed `backups_path` is returned as configured, otherwise `backups_path or backups_dir_name or "backups"` is joined under `workpath`. `backup_dir_prelude(deployment)` resolves the remote backup directory from `backups_path`/`backups_dir_name`/`workpath` and emits only the shell variable setup; `backup_dir_setup_prelude(deployment)` additionally runs `mkdir -p "$backup_dir"` and changes to the resolved `$work` directory.

`parse_database_uri(uri)` parses PostgreSQL URIs into `DatabaseCredentials(host, port, user, password, dbname, libpq_params)`. Password and libpq parameters are excluded from repr. Django-only query parameters (`conn_max_age`, `conn_health_checks`, `pool`) are dropped; a query-string `password=` overrides the user-info password; only known libpq parameters are retained and unknown query keys are rejected with `ValidationError`.

## Models and manifest format

- `DatabaseIdentity` identifies a live database by cluster identifier, database OID, database name, schema, server address, and server port. `as_tuple()` returns those six strings in fixed order.
- `BackupArchive` records backup filename, SHA-256, and byte size.
- `BackupManifest` records environment (`STAGE`), target `DatabaseIdentity`, archive metadata, table row counts, migration ledger entries, and an optional schema SHA-256. Version 2 manifests require the schema fingerprint; v1 manifests omit it and are restricted to empty/new targets.
- `BackupToc` contains table, schema, object, and function sets parsed from `pg_restore --list`.
- `LoadedBackup` bundles a parsed manifest, its raw-text SHA-256, manifest text, and verified TOC.
- `RestorePreflight` is the snapshot of all checks made before write: mode, filename, manifest, target identity/credentials/database, live tables, live migrations, and the confirmation fingerprint.
- `RestoreMode` is `staged`, `in-place`, or `fresh-target`.

`parse_manifest(text, *, migration_table)` validates tab-separated manifest records, duplicate keys/tables/migrations, archive filename syntax, required `STAGE`, `TARGET`, `ARCHIVE`, optional `SCHEMA`, and presence of the migration table in the table map. `parse_toc(text)` tolerantly extracts objects from `pg_restore --list`. `validate_backup_filename` enforces a single safe filename with no traversal.

## Backup flow

`run_backup_container(conn, config, deployment, *, executor, prune=True)` performs a consistent backup:

1. Requires an admin database URI and reads the application's `DATABASE_URI` from the remote env file.
2. Verifies the application and admin credentials identify the same cluster/database/schema.
3. Computes a schema fingerprint before the dump.
4. Starts a `REPEATABLE READ` read-only transaction, exports a snapshot, runs `pg_dump -Fc --snapshot`, queries migration ledger and per-table row counts from the same snapshot, and cross-checks the dump TOC against queried tables.
5. Writes a v2 manifest with environment, schema, target identity, archive checksum/size, table counts, and migrations, publishing the archive and manifest atomically.
6. Recomputes the schema fingerprint and fails if it changed during backup.
7. Optionally prunes old files according to configuration.

The result is the backup filename. Any identity, integrity, or schema-drift failure raises `PostgresBackupError`. `backup_prune_cmd(config, deployment)` builds the prune shell command; `keep_days` controls retention.

`schema_fingerprint(conn, config, deployment, credentials, *, executor)` hashes a canonical JSON view of the current schema: columns, constraints, indexes, triggers, views/materialized views, sequences, functions/procedures, domains, enums, and composite types. Volatile cluster/OID fields are excluded. Malformed catalog output is a backup error.

`psql_query_command(config, deployment, credentials, sql)` builds a one-off psql Docker command with connection parameters, `PGPASSWORD`, `-X`, `-q`, `-At`, and `ON_ERROR_STOP=1`. The SQL is caller-supplied and executed inside that checked command.

## Loading and transferring backups

`load_remote_backup(conn, config, deployment, filename, *, executor)` validates the filename and prefix, verifies that the archive and manifest exist as regular non-symlinks, parses the manifest, verifies filename/environment agreement, checks SHA-256 and byte size, reads the dump TOC, and requires the TOC schema/tables to match the manifest. Failures are `PostgresBackupError`.

`download_remote_backup(conn, deployment, filename, dest_dir, *, overwrite=False, executor)` verifies the remote archive is a regular non-symlink file, downloads it to a temporary local file with `fsync` and atomic rename, optionally downloads its `.manifest` sidecar when present, refuses existing destinations unless `overwrite`, and returns paths in archive-then-manifest order.

`upload_remote_backup(conn, deployment, local_path, *, overwrite=False, executor)` validates the filename, requires a sibling `.manifest` for non-manifest archives, refuses existing remote files unless `overwrite`, uploads via temporary files followed by atomic `mv`, verifies remote sizes, and returns uploaded filenames.

## Restore preflight

`preflight_restore(conn, config, deployment, filename, *, mode, executor)` is read-only and must run before any restore write. Mode is parsed before reading the backup; invalid mode is `ValidationError`. App containers must be stopped for all modes; the helper requires explicit application container names and rejects an empty or running/unknown set.

Mode rules:

- `staged`: requires `restore_target_db`; target must be on the same cluster, same schema/address/port, have the configured database name, differ in database OID/name from the source, have no existing relations/views/materialized views/sequences/foreign tables, and have CREATE privilege with no other client sessions on the target.
- `in-place`: requires matching application/admin identity, manifest environment, stopped application containers, live schema matching the backup schema, exact live table/row counts, and exact migration ledger equality.
- `fresh-target`: requires schema fingerprint, admin URI, matching database name, manifest identity/schema match, stopped containers, empty target schema objects, CREATE privilege, and no other sessions on the target. It targets a new database on a potentially different cluster identity.

`print_restore_preflight(preflight)` prints the human-readable report: mode, backup checksum/size, target database, table counts and expected rows, per-table live vs backup counts for in-place mode, and the confirmation fingerprint.

## Applying a restore

`perform_restore(conn, config, deployment, preflight, *, executor)` re-runs preflight for the same mode and refuses to write if the fingerprint changed. It copies and verifies the archive, then runs `pg_restore --single-transaction --exit-on-error` in a one-off container. In-place mode adds `--clean --if-exists`; staged and fresh-target modes restore into the target database without cleaning existing objects.

Failure mapping is deliberate:

- Preparation failures before any database write raise `PostgresBackupError("restore preparation failed...")`.
- A failure during or after the write, including post-verification failures, raises `RestoreOutcomeUnknownError`. The database state is unknown; do not automatically retry. Preserve the backup and require manual inspection.
- Successful restore verifies target identity, stopped application containers, schema fingerprint when present, table row counts, and migration ledger equality.

`run_restore_container(conn, config, deployment, filename, *, apply=False, confirm="", mode=RestoreMode.STAGED, on_backup=None, on_applied=None, executor)` is the CLI-friendly wrapper. Preflight-only calls never write and reject confirmation values. Apply requires a non-empty confirmation equal to the current fingerprint. For in-place restores, it first creates a fresh protection backup with pruning disabled; if that backup fails, restore does not start. Callbacks run after a successful protection backup and after restore completion. Mode-specific output reminds the operator about application verification or manual database switching.

## Safe migration boundary

The kit provides backup, verification, preflight, restore, schema identity, and row/migration comparison primitives. The project must still implement its migration sequence: back up to file, run the project migration command, and restore from that backup if the migration fails. Do not put application SQL transformations or retry loops in `deploy-kit`.
