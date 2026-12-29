# Containers, registry, and pipelines

This document covers `deploy_kit.docker`, `deploy_kit.registry`, and `deploy_kit.pipeline`: container specifications, Docker command construction, image delivery, registry tag lifecycle, and the ordered deployment pipeline. Exact parameter and exception contracts live in the public docstrings; the rules below cover cross-module behavior.

## Container specifications

`ContainerSpec` is the pure value object describing a container. Construct one directly, use `ContainerSpec.from_config(container, *, image, name, env_file, network, platform, restart_policy)` to map a role container config with explicitly resolved identity and environment defaults, or use `resolve_container_spec(project, role, *, image=None)` for the standard project role resolution.

`resolve_container_specs(project, role, *, image=None)` rejects missing project/environment names, roles outside the declared allowlist, missing configured roles, and empty commands with `ConfigError` key paths. It resolves `None` container fields from `project.env.container_env_file`, `container_network`, `container_platform`, and `container_restart_policy` while preserving explicit empty strings, defaults `image` to `project.image_full_name`, merges labels so `WATCHTOWER_DISABLE_LABEL` is first and duplicates are removed, and expands `replicas` into specs named by `project.container_names(role)` (which honors `name_template` or the default single/multi-replica templates and validates template syntax, Docker-safe characters, and uniqueness). `command` and `publish` tokens support `{project}`, `{env}`, `{role}`, `{instance}`, and `{host_port}` placeholders; `{host_port}` requires `publish_port_base` and derives `base + instance - 1`, and non-empty `publish` with multiple replicas must contain `{host_port}` or `{instance}`. `resolve_container_spec(project, role, *, image=None)` returns the single spec for a one-replica role and raises `ConfigError` when the role has multiple replicas.

Key fields:

- `image`: required image reference string.
- `name`, `command`, `network`, `platform`, `publish`.
- `env_file`: env file path; default `container.env`.
- `env_vars`: ordered `(key, value)` pairs.
- `labels`, `volumes`: Docker labels and named volume declarations.
- `mounts`: ordered `ContainerMount(source, target, read_only=False)` bind mounts.
- `healthcheck_cmd`, `healthcheck_options`, `restart_policy`.
- `ip`: optional static IPv4 address on the configured network.

`mounts` are validated before rendering: each entry must be a `ContainerMount`; host paths must be POSIX absolute or start with `~`/`~/`; container paths must be normalized absolute paths; controls, whitespace at edges, `..` segments, and `:` separators are rejected; `read_only` must be a strict boolean and adds `:ro`. Host paths use the kit's `~`-aware shell expression helper, while container paths are independently shell-quoted. Never build mount arguments by string concatenation in a consumer.

A non-empty `ip` must be a valid IPv4 address and requires a non-empty `network`; invalid values raise `ValidationError` before rendering.

`render_run_command(spec, workdir=None)` produces a detached long-running container command:

```text
[cd <workdir> && ]docker run --platform=<platform> -dit --restart <policy> \
  [--network <network>] [--ip <ip>] [-p <publish>] [--health-cmd <cmd> <options>] \
  [--env-file <file>] [-e KEY=VALUE ...] [--name <name>] [--label <label> ...] \
  [-v <volume> ...] [-v <host>:<target>[:ro] ...] <image> <command...>
```

Optional fields are omitted when empty. The command is quoted by the kit; callers must not pre-quote or manually shell-escape arguments.

`one_shot_command(spec, workdir, prelude="")` renders the corresponding short-lived command: `docker run --rm` with network, platform, env, name, labels, and mounts, but no `-dit`, restart policy, port publishing, or healthcheck. A trusted, already-generated shell prelude is placed before the change of directory. Use preludes produced by kit helpers or project-validated code only; never interpolate untrusted input into a prelude.

`run_one_shot(conn, spec, *, executor, workdir, prelude="", timeout=None, quiet=False, sudo=False)` runs the rendered command through `run_checked`, returns `RunResult` for stdout parsing, and raises `CommandError` on non-zero exit. It does not open or close SSH connections.

`logs_command(container, *, since="", grep="", tail=None)` builds a quoted `docker logs` pipeline with stderr merged (`2>&1`), optional `--since`, optional case-insensitive `grep -iE`, and optional `tail -n`. The container name must match Docker's safe container-name subset; filters reject control characters; `tail` must be a positive integer (booleans rejected). The caller owns connection handling, role-to-name resolution, and explicit redaction of any output not routed through `Executor`.

## Replacing and delivering images

`recreate_container(conn, spec, *, executor, workdir=None, timeout=30.0)` validates the name and rendered command before stopping the old container. It runs best-effort stop/remove commands, ignores their failures, and treats the subsequent run as checked. `conn=None` performs local operations and uses warning-only local helpers.

`build_image(build, image, *, executor, extra_build_args=None, extra_tags=())` validates build prerequisites before running commands:

1. Pull the base image according to `pull_base` (`skip`, `warn`, `check`), with quiet logging controlled independently by `pull_base_quiet`.
2. Optionally inspect the base image.
3. Run configured pre-build commands.
4. Invoke `docker buildx build` with the configured platform, build args, main tag, extra tags, and extra args.
5. Prune images according to `prune` and `prune_quiet`.

`extra_build_args` overrides default build arguments by key. `push_image` pushes the main image and extra tags in order.

`stream_image(conn, image, *, executor, compressor=Compressor.ZSTD, remote_load_command=None)` pipes local `docker save` output through `zstd -19 -c` or `gzip -c` and streams it through `SshSession.stream_to` to the remote load command. It validates the compressor before spawning, treats upstream `SIGPIPE`/broken-pipe as downstream closure, prioritizes remote failures, cleans up processes and pipes, and preserves `SshError`/`CommandError` failures.

`pull_image(conn, image, *, executor, extra_tags=(), platform=DEFAULT_CONTAINER_PLATFORM, timeout=None, quiet=True)` pulls the main reference and then extra tags with checked remote commands. An empty platform omits `--platform`; `quiet` controls successful-command logging.

Local image tag maintenance uses `list_local_image_tags(repo, *, executor)` and `remove_local_image_tags(repo, tags, *, executor, check=False)`. The latter validates all tags before removal and returns successfully removed tags; with `check=False`, it continues after individual failures. For parallel stop operations, `stop_containers(conn, names, *, timeout=30.0)` validates every name before calling `run_batch` and returns `ContainerStop` results in input order.

## Registry client and version tags

`ImageRef` is defined in `config` and re-exported from `registry` and `docker`. Use the same class everywhere; it validates host, namespace, image, and optional tag, and `for_env()` derives the tag from environment configuration.

`RegistryV2Client(host, repo, *, credentials_path=None, timeout=30.0)` talks to `https://<host>/v2/<repo>`. It loads Basic auth from Docker's `config.json` (or the given path), paginates tag listings with `Link: rel="next"`, validates response JSON, resolves manifest digests with `HEAD`, and maps auth/not-found/unsupported-method/transport errors to `RegistryError`. It performs no automatic retries.

`VersionTagPolicy(env, retain_count=10)` owns version tag syntax and selection:

- `format(commit, built_at)` requires a timezone-aware `built_at` and a lowercase hexadecimal commit. It encodes local wall-clock time plus offset: `<env>-<commit>-YYYYmmdd-HHMMZ` for UTC (for example `dev-abc123-20260101-1200Z`), `<env>-<commit>-YYYYmmdd-HHMMpHHMM` for positive offsets (for example `dev-abc123-20260101-1200p0800`), and `<env>-<commit>-YYYYmmdd-HHMMmHHMM` for negative offsets (for example `dev-abc123-20260101-1200m0500`). The offset is appended directly after the local `HHMM` time with no separator. Offsets must be whole minutes and within the valid timezone range. Seconds and microseconds are truncated by the minute-precision format.
- `parse(tag)` returns `VersionTag(env, commit, built_at)` with a fixed-offset aware datetime, or `None` for anything malformed or belonging to another environment. It does not guess missing timezones and does not recognize legacy tags without an offset.
- `select(tags)` returns matching tags newest first by absolute instant, with raw tag as the deterministic tie-breaker. `latest` returns the first or `None`; `expired` returns the portion beyond `retain_count`. Passing old-format tags therefore excludes them from selection and expiry.

`prune_tags(client, *, delete, protect=())` lists tags, verifies every requested delete/protect tag exists, resolves all delete digests before issuing the first deletion, and skips any digest still referenced by another existing tag. It returns deleted tag names. `prune_version_tags(client, policy, *, protect=())` combines the policy's expired tags with this shared-digest protection; pass rolling or current tags in `protect`.

## Pipeline behavior

`build_env(project, *, executor, extra_build_args=None, extra_tags=(), on_milestone=None)` derives the project image reference, builds it, optionally emits the `build` milestone, and returns the reference. It does not push or connect.

`recreate_env_containers(project, image, *, executor, conn=None, names=None)` resolves delivery from `project.delivery`. With `names=None`, it selects `default_deploy_roles(project)` (declared role order filtered by configured containers and `deploy_by_default`); explicit `names` are role keys and may select `deploy_by_default=false` roles but must exist in the selected environment. It expands every selected role through `resolve_container_specs` (deterministic replica names and Watchtower default label included), validates every selected spec and rendered command before stopping anything, requires a connection for non-local delivery modes, and recreates containers sequentially. Local-only delivery with `conn=None` uses local replacement.

`deploy_env(project, image, *, executor, connect=SshConnection, preflight_files=False, on_milestone=None)` is the composition entry point:

1. Build a plan and validate delivery mode, every container spec, and every command template before any push or connection.
2. Determine whether remote access is needed: stream delivery, remote pull, or non-local container recreation/restart/post-deploy commands.
3. For `registry` mode, push the main image; for `stream`, stream it; when configured, pull remote images in registry mode. Delivery options come from `project.delivery` (top-level `container.delivery` defaults with field-level `env.<env>.container.delivery` overrides).
4. Connect lazily only when remote work is required; close the connection in `finally`. When `preflight_files=True` and a connection exists, run `preflight_remote_files(connection, project, executor=executor)` before remote delivery or container changes; a failed preflight closes the connection and propagates `CommandError`.
5. If `restart_command` is set, run that template and do not recreate containers. Otherwise recreate default deploy roles and their replica specs in order.
6. Run post-deploy commands and emit milestones for completed phases.

`required_remote_files(project)` returns deduplicated first-seen paths required by default deploy role specs: each non-empty `env_file` (relative paths resolved under the validated environment `workpath`, requiring `workpath` when relative) followed by each mount source. `preflight_remote_files(conn, project, *, executor, timeout=30.0, quiet=True, sudo=False)` renders one quoted `test -f` chain with `path_expr` and runs it through checked remote execution; it skips the command when no files are required and never closes `conn`. Consumers should use these helpers instead of rebuilding preflight shell fragments.

Milestone callbacks report stage names but do not change failure semantics. Validation errors occur before side effects; command and SSH failures propagate as their domain exceptions.

## Related guides

- Remote execution, quoting, env files, and paths: [ssh.md](ssh.md)
- Configuration fields used by these APIs: [config.md](config.md)
- Mandatory cross-project conventions: [../src/deploy_kit/CONVENTIONS.md](../src/deploy_kit/CONVENTIONS.md)
