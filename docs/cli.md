# Shared deployment CLI base

`deploy_kit.cli` provides the shared Click CLI base for consumer `tools/deploy` packages. Only `cli.py` may import `click` and `dataclass-click`; the rest of the kit remains CLI-library-free.

## Environment choices

`DeployEnv` in `deploy_kit.config` is the fixed environment vocabulary (`local`, `dev`, `test`, `uat`, `prd`). Each consumer repository declares the subset it actually supports in `tools/deploy/cli_args.py`:

```python
from deploy_kit.config import DeployEnv

DEFAULT_ENV = DeployEnv.DEV
ENV_CHOICES: tuple[DeployEnv, ...] = (DeployEnv.DEV, DeployEnv.TEST)
```

`DeployEnvChoice` is the Click choice type used for `--env`. It validates values against the supplied `DeployEnv` subset, converts strings and enum members to `DeployEnv`, shows only the subset values in help (`[dev|test]`), and rejects values outside the subset with Click's standard invalid-value error.

## `DeployCli`

`DeployCli` subclasses `click.Group` and is directly usable with `CliRunner.invoke`. It accepts:

- `config_cls`: consumer `DeployConfigAbc` subclass
- `config_path`: `Path` to `deploy.toml`
- `env_choices`: non-empty `Sequence[DeployEnv]` subset
- `default_env`: `DeployEnv` member included in `env_choices`
- `help`: top-level help text
- `name`: optional command name, default `"deploy"`

Invalid environment choices or default raise `ValidationError` during construction. The instance keeps public `config_cls` and `config_path` attributes so tests can inject temporary configuration paths or fake config classes.

Behavior:

- Group options are fixed to `chain=True` and `invoke_without_command=True`.
- `--env` is generated with `show_default=True`, defaults to `default_env.value`, and converts to `DeployEnv`.
- No subcommand prints the group help without loading the configuration. Top-level `--help` also does not load configuration.
- Any invocation with a subcommand, including subcommand `--help`, loads `config_cls.from_toml(config_path, env=args.env.value)` and stores the result in `ctx.obj` for `@click.pass_obj` handlers.
- `.main(*args, **kwargs)` forwards all arguments to `click.Group.main` and supplies the shared error boundary: `DeployError`, `RuntimeError`, `OSError`, and `subprocess.CalledProcessError` are redacted with `redact_secrets`, printed as one stderr line `[fail] deploy aborted: <message>`, and exit with status 1. Click usage errors keep status 2 and Click `SystemExit` values pass through.

## Consumer CLI contract

Consumer deployment CLIs must use `DeployCli` instead of hand-writing the group callback, `--env` option, or exception boundary:

```python
# tools/deploy/cli.py
from deploy_kit.cli import DeployCli

from tools.deploy import runtime
from tools.deploy.cli_args import DEFAULT_ENV, ENV_CHOICES
from tools.deploy.config import AppConfig

cli = DeployCli(
    config_cls=AppConfig,
    config_path=runtime.REPO_ROOT / "deploy.toml",
    env_choices=ENV_CHOICES,
    default_env=DEFAULT_ENV,
    help="Project deployment tool.",
)
```

The consumer entry point is `tools/deploy/__main__.py` calling `main()` from `tools/deploy/cli.py`, invoked as `python -m tools.deploy`; do not add a root `deploy.py`. Subcommands without arguments do not define empty Args dataclasses; commands with arguments define dataclass-click `Args` adjacent to the handler and use `@cli.command` → `@click.pass_obj` → `@dataclass_click`.

Tests should cover at least:

- `--help` shows only the declared `env_choices` subset and excludes other `DeployEnv` values
- invalid environment values are rejected by Click before config loading
- no-command and top-level `--help` invocations do not load configuration
- commands load the selected environment into `ctx.obj`, including chained commands
- `main()` redacts failures and returns status 1 while Click usage errors keep status 2
- `deploy.toml.example` non-`base` environment names match the declared subset
