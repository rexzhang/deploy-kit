# Django integration

`deploy-kit` has no Django dependency and never imports Django modules. This document describes the optional integration patterns for projects whose application runtime is Django. The generic scaffold remains in [../scaffold.md](../scaffold.md); keep framework-specific glue in the consumer project.

## Running management commands

Run Django management commands inside the environment's application image, not on the deploy host. Build a one-shot container specification with the checked-out project code and environment file visible through the container's image and work directory:

```python
from deploy_kit.docker import ContainerSpec, run_one_shot
from deploy_kit.execution import Executor
from deploy_kit.ssh import SshSession


def run_manage(
    cfg: AppConfig,
    conn: SshSession,
    argv: tuple[str, ...],
    *,
    executor: Executor,
):
    spec = ContainerSpec(
        image=cfg.image_ref.full_name(),
        command=("./manage.py", *argv),
        network=cfg.env.container_network,
        platform=cfg.env.container_platform,
        env_file=cfg.env.container_env_file,
    )
    return run_one_shot(
        conn,
        spec,
        executor=executor,
        workdir=cfg.env.workpath,
    )
```

Keep `argv` as argv tokens; do not flatten arguments into an unquoted shell string. `run_one_shot` returns `RunResult` for parsing command stdout and raises `CommandError` on non-zero exit. The container spec and its mounts must be passed through kit validation; do not inject paths as raw Docker `-v` strings.

`one_shot_command` also accepts a prelude produced by kit helpers when a command requires a prepared directory. Preludes are shell code, not data; never place user input in them.

## Database settings and `DATABASE_URI`

Django settings normally read a PostgreSQL URI from the environment file. Read it through `envfile` rather than sourcing the file as shell:

```python
from deploy_kit.envfile import read_remote_env_value

uri = read_remote_env_value(
    conn,
    cfg.env.workpath,
    "DATABASE_URI",
    env_file=cfg.env.container_env_file,
)
```

`deploy_kit.postgres.parse_database_uri` parses the URI for admin/backup workflows. It removes Django-only query parameters (`conn_max_age`, `conn_health_checks`, `pool`), preserves supported libpq parameters, and rejects unknown query keys. Password and libpq parameter values stay out of repr and normal logs. If the project uses `DATABASE_URL` or another key, pass that key consistently; the kit does not hard-code an environment variable name outside its own helpers.

Do not copy URIs or passwords into generated shell commands or log them. Use the checked command boundary and redact exact secrets through `Executor`.

## Migration and restore workflow

Management command entrypoints, option names, output markers, and environment variable contracts stay in project code. Deployment choices such as roles, paths, timeouts, and target keys belong in project `*ConfigAbc` fields supplied by `deploy.toml`. Migrate through the project's own command, for example one-shot `python manage.py migrate`, then let deploy-kit handle the generic file and database primitives. The safe sequence is:

1. Keep application containers in a safe state (use systemd/project controls and verify state; see [../systemd.md](../systemd.md)).
2. Create and verify a database backup (see [../postgres.md](../postgres.md); use [../clickhouse.md](../clickhouse.md) for ClickHouse data if applicable).
3. Run the Django migration command in a one-shot container.
4. If migration fails, restore from the verified backup through the project's restore command and stop for manual inspection.

Deploy-kit provides backup manifests, checksums, schema fingerprints, preflight, restore confirmations, and row/migration counts. The project owns the migration command invocation, orchestration, user prompts, and rollback policy. Do not hide a migration state machine inside deploy-kit helpers.

`PostgresConfigAbc.migration_table` defaults to `django_migrations`, which matches the Django migration ledger. If the project uses a different table or a legacy ledger, set it explicitly in configuration.

For ClickHouse restore management commands, keep Django output translation thin:

```python
from django.core.management.base import BaseCommand
from deploy_kit.clickhouse import format_restore_preflight

class Command(BaseCommand):
    def handle(self, *args, **options):
        plan = build_plan(...)
        self.stdout.write(format_restore_preflight(plan))
```

`format_restore_preflight` formats only; the project still handles argument validation, confirm fingerprints, connection lifecycle, and mapping deploy-kit exceptions to Django command messages.

## Restore confirmation and retries

A restore command that writes data must show the preflight fingerprint and require the operator to pass that fingerprint back as confirmation. On `RestoreOutcomeUnknownError`, do not retry automatically and do not claim the migration failed cleanly; stop and inspect the database. Preserve the protection backup referenced by the error.

## Deployment CLI placement

Keep the Django management command surface for application operations that naturally run inside Django. Keep deployment host orchestration in `python -m tools.deploy` and `tools/deploy/` so it remains testable without Django settings and without importing the application. Tests should use temporary configuration files, protocol fakes, and mocked remote connections rather than a real Django database.
