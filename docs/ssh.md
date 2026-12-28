# SSH and remote host primitives

This document covers `deploy_kit.ssh`, `deploy_kit.execution`, `deploy_kit.paths`, and `deploy_kit.envfile`. These modules form the remote execution layer used by the higher-level Docker, wheel, systemd, and database modules.

## Connections and targets

`SshTarget` describes a host, port, optional user, known-hosts setting, optional jump target, client keys, secret fields, connection timeout, and whether to load the user's SSH config. Secret fields are excluded from `repr` and equality. `known_hosts="ignore"` disables host-key verification; `None` uses AsyncSSH defaults; an explicit value selects the known-hosts file. Empty `client_keys=()` means no explicit keys. `parse_ssh_jump()` parses `user@host[:port]` and bracketed IPv6 forms and returns `None` for falsy input.

`SshConnection(target)` opens a synchronous connection on a dedicated event-loop thread. It supports context-manager use and an idempotent `close()`. Open/authentication failure raises `SshConnectError`/`SshAuthError`; using a closed session raises `SshConnectError`. A failed target connection also closes its jump connection. All operations are blocking from the caller's perspective; timeouts exclude scheduling overhead.

`SshSession` is the public protocol:

- `run(command, *, timeout=30.0, input=None, sudo=False) -> RunResult`
- `run_batch(commands, *, timeout=30.0) -> list[RunResult]`
- `put(local_path, remote_path, *, mkdir=False, timeout=None)`
- `get(remote_path, local_path, *, timeout=None)`
- `stream_to(command, source, *, timeout=None) -> RunResult`
- `close()`

`run` captures UTF-8 stdout/stderr with replacement decoding and returns `RunResult(return_code, stdout, stderr)`. `RunResult.ok` is `return_code == 0`; raw output is excluded from repr. With `sudo=True`, a configured sudo secret uses `sudo -S -p ''` and cannot be combined with `input`; without a secret, non-interactive `sudo -n` is used. Sudo authentication failures become `SshAuthError` without echoing diagnostics; other non-zero exits return a result for the caller to inspect.

`run_batch` starts commands concurrently and returns results in input order. It does not support stdin or sudo. If any command raises, remaining tasks are cancelled and awaited before propagating the first failure; partial results are never returned.

`put` requires an existing local regular file and can create remote parent directories. `get` does not create local parent directories. Both map transport failures to `SshError`/`SshTimeoutError`. `stream_to` sends binary input as raw channel stdin without text re-encoding and returns decoded captured output.

## Execution boundary and redaction

`Executor` is the protocol used by higher-level helpers. `CommandExecutor` is the default concrete implementation and owns:

- local execution (`local`, `local_warn`) and remote execution (`remote`, `remote_output`);
- a working directory for local commands;
- optional literal secrets for redaction;
- logging prefixes and quiet-success behavior.

`CommandExecutor.local` treats a string command as a shell command and a sequence as a direct argv. Launch failures raise `CommandError(command, -1, detail="launch failed")`. `local_warn` reports failures without raising. `remote` runs through an `SshSession`, echoes output with redaction, and raises `CommandError` on checked non-zero exit; `check=False` returns the `RunResult`. `remote_output` logs nothing, returns exact stdout, and raises `CommandError` on any failure, with a redacted command in the error.

The module-level helpers `run_local`, `run_local_warn`, `run_checked`, `run_warn`, and `remote_output` are the preferred call surface. They accept `executor` as a keyword argument. In consumer projects, bind the executor once in `tools/deploy/runtime.py` and call the bound helpers through that module rather than by-value imports.

`redact_secrets(text, *, secrets=())` replaces literal secrets longest-first, masks URI credentials, and masks `PGPASSWORD` values including quoted forms. Normal logs and exception text must use redacted content. Raw output is exposed only through the explicit `remote_output` boundary. `say_it(message)` prints the redacted message and speaks it on macOS when available, skipping speech under pytest and ignoring speech launch failures.

## Path validation and shell preludes

`paths` provides pure validators and shell prelude builders:

- `validate_absolute_path(raw)`: requires a non-empty single-line POSIX absolute path, rejects leading/trailing whitespace, control characters, duplicate separators, and `..` segments, and returns the normalized path (`/` allowed, trailing slash removed).
- `validate_path_segment(raw)`: requires a single segment and rejects `.`, `..`, `/`, `\`, controls, and surrounding whitespace.
- `path_expr(raw)`: renders a path as a shell expression; `~` becomes `$HOME`, `~/...` uses `$HOME` plus a quoted suffix, and other paths are shell-quoted. It performs no validation by itself; validate first.
- `work_prelude(workpath)`: emits `set -e`, resolves the physical working directory with `cd ... && pwd -P`, and changes into it.
- `validate_static_backup_host_dir(raw)`: applies the stricter host directory rules (no controls or surrounding whitespace, absolute, no `..`, normalized, not root, not a double-slash path).
- `static_backup_prelude(workpath, host_dir)`: validates both paths at build time and emits a shell guard that requires `work` not to be `/`, `host` to be an existing non-symlink directory whose `realpath -e` equals the literal configured value and is not `/`, and the host directory to be strictly under the resolved work directory. It then changes to the work directory. Use its validated/normalized host value as the bind-mount source so the guard and mount agree.

All validation failures raise `ValidationError`. Prelude helpers never create directories or interpolate unvalidated variables.

## Environment files

`envfile` handles remote env files and shell-safe updates:

- `DEFAULT_ENV_FILE = ".env"`.
- `validate_env_key(key)` requires `[A-Za-z_][A-Za-z0-9_]*`.
- `validate_env_value(value)` rejects CR, LF, and NUL; empty values and shell metacharacters are allowed because values are quoted at command construction.
- `redis_location_with_db(location, db)` accepts `redis`/`rediss` URLs, rejects negative database numbers, and sets the path to `/<db>` while preserving query and fragment.
- `read_remote_env_value(conn, workpath, key, *, env_file=".env", timeout=30.0)` validates the key and file path, runs a quoted `grep -m1` in the work directory, takes the text after the first `=`, and raises `EnvFileError` on a failed command or empty value.
- `env_set_command(workpath, key, value, *, env_file=".env")` returns a shell command (not executed) that requires the target file to exist, creates a same-directory temporary file, preserves mode, removes matching key lines, appends `KEY=VALUE`, atomically replaces the file, and cleans temporary files on failure. It does not create a missing file.

`env_file` may be a relative path under `workpath`, an absolute path, or a `~`/`~/...` path. Empty/control/whitespace-padded paths, trailing slashes, `..` segments, and malformed `~` forms are rejected before any remote command. File arguments and keys use `--` option terminators so values starting with `-` are not parsed as options.

## Recommended project pattern

```python
from deploy_kit.envfile import read_remote_env_value, env_set_command
from deploy_kit.ssh import SshConnection, SshSession
from deploy_kit.paths import validate_absolute_path, static_backup_prelude

with SshConnection(cfg.ssh_target) as conn:
    value = read_remote_env_value(
        conn,
        cfg.env.workpath,
        "DATABASE_URI",
        env_file=cfg.env.container_env_file,
    )
    command = env_set_command(
        cfg.env.workpath,
        "FEATURE_FLAG",
        "on",
        env_file=cfg.env.container_env_file,
    )
    conn.run(command)
```

Keep one connection per operation or per pipeline segment; do not share an `SshConnection` across threads. Prefer high-level kit helpers when one exists so validation, quoting, redaction, and timeout behavior stay consistent.
