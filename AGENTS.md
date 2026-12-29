# AGENTS.md

This file is for AI coding agents maintaining the `deploy-kit` repository. Read [docs/index.md](docs/index.md) for the full documentation map and follow the relevant topic guide before changing public interfaces or workflows.

## Repository scope

`deploy-kit` is a Python 3.11+ shared library of deployment primitives. Published package name: `deploy-kit`. Import package: `deploy_kit`.

The fixed module set is:

```text
errors, config, clickhouse, execution, ssh, registry, docker, wheel,
systemd, pipeline, paths, envfile, postgres, cli
```

Runtime dependencies are fixed to `asyncssh~=2.24.2`, `click~=8.5.1`, `dataclass-click~=1.0.4`, and `dataclass-wizard~=1.0.0`. Only `cli.py` may import `click` and `dataclass-click`; other modules must not import CLI libraries, Django, or consumer project modules.

Keep project-specific behavior out of the kit: project commands, topology, migration state machines, application SQL, retry policies, prompts, service selection, and rollback instructions stay in consumer repositories. The shared CLI base in `deploy_kit.cli` owns the common group, `--env` option, config loading, and failure boundary. `tests/test_imports.py` enforces the module list, installed-package boundary, `py.typed`, version metadata, and forbidden imports.

## Design principle

Always optimize for the best design and make breaking updates by default. Do not preserve backward compatibility, compatibility aliases, legacy key mappings, or migration layers; update the code, docs, tests, and consumers to the new design directly.

Deployment values belong in `deploy.toml`. Any value that can vary by project, environment, or operator (names, roles, paths, default roles, timeouts, keys, ports, build/prune policies) must be declared on a `*ConfigAbc` model and supplied through `deploy.toml` and `deploy.toml.example`. Consumer `*ConfigAbc` subclasses must not carry project-specific defaults; use empty string, empty tuple, or `None` sentinels and validate required values with `ConfigError` key paths. Only cross-project kit defaults may live in kit base classes. Keep behavior, orchestration order, SQL, shell/argv quoting, validation and safety policies, application command interfaces, protocol markers, and application environment contracts in code.

## Documentation contract

Write for AI coding agents first:

- All Markdown except `README.md` is English. `README.md` is human-facing Chinese.
- Do not use bold emphasis (`**`) in Markdown and do not hard-wrap paragraphs unless a repository line-width rule exists.
- `docs/index.md` is the reading router. Add or update topic guides when behavior spans modules.
- Public modules expose behavior in English docstrings with complete parameter, return, exception, and ordering contracts. Module docstrings link to the relevant repository guide using the canonical URL prefix `https://github.com/rexzhang/deploy-kit/blob/main/`.
- Long-form guides stay in the repository; they are not shipped in the wheel. `src/deploy_kit/CONVENTIONS.md` is packaged and returned by `deploy_kit.read_conventions()`. Keep it limited to mandatory cross-project rules and update the copy when conventions change.
- When changing public APIs, update docstrings, the related guide, and `CHANGELOG.md` together. Do not write historical change narratives in code comments or guides.
- Consumer-facing agent guidance must require that every deploy-kit upgrade updates the consumer's `tools/deploy` to use the latest kit features and interfaces, not just the dependency pin. Keep `src/deploy_kit/CONVENTIONS.md`, `docs/index.md`, and `docs/scaffold.md` in sync when changing public APIs or upgrade rules.
- Consumer project layout requires `python -m tools.deploy` with `tools/deploy/__main__.py`; do not reintroduce a root `deploy.py` recommendation.

## Environment and verification

Use the project virtualenv or system Python. Do not run `uv run`, `uvx`, or `uv pip`.

Source uses `src` layout. The import-boundary test requires an installed package outside the source tree, so after source changes build a wheel and install it non-editably before testing and type checking:

```shell
python -m build --wheel --outdir /tmp/deploy-kit-dist
.venv/bin/python -m pip install -r requirements.d/mypy.txt
.venv/bin/python -m pip install /tmp/deploy-kit-dist/deploy_kit-0.4.0-*.whl
.venv/bin/python -m pytest -q
.venv/bin/python -m mypy
```

Run lint through the system `pre-commit`. For untracked additions:

```shell
git ls-files --cached --others --exclude-standard -z | xargs -0 pre-commit run --files
```

Rerun after hook rewrites until clean. PostgreSQL integration tests require Docker and a reachable temporary PostgreSQL cluster:

```shell
DEPLOY_KIT_POSTGRES_INTEGRATION=1 .venv/bin/python -m pytest -q -m integration tests/test_postgres_integration.py
```

CI is defined in `.github/workflows/check.yml` and covers Python 3.11–3.15, wheel-installed isolated tests and strict mypy, pre-commit, and the PostgreSQL integration job. Do not skip supported versions or fabricate an external integration pass.

## Implementation invariants

- Public signatures use `Executor` and `SshSession` protocols; only default constructors bind concrete `CommandExecutor` or `SshConnection`. Execution helpers accept `executor` as a keyword-only parameter. Higher-level workflows must expose injectable seams and avoid hidden connections.
- Validate all configuration and batch inputs before the first side effect. Preserve the explicit ordering rules for deployment planning, registry pruning, systemd installation/pause, wheel package selection/dependency expansion/planning/deployment, and database restore preflight. Remote deployment file checks use `required_remote_files`/`preflight_remote_files` and `deploy_env(..., preflight_files=True)` rather than project-side `test -f` fragments.
- `config.DeployConfigAbc.from_toml()` uses strict typed TOML validation, runtime `get_type_hints()` field annotations, secret-safe `ConfigError` messages, and calls `validate()` after mapping. Base validation enforces container project name and role topology, absolute or home-relative `workpath`, and environment wheel package declarations and dependency graph; consumer `validate()` overrides call the base explicitly (`DeployConfigAbc.validate(self)` or `EnvConfigAbc.validate(self)`, not zero-argument `super()` because `slots=True` dataclasses fail on Python 3.11/3.12). `*ConfigAbc` subclasses declare only new fields, generic concretizations, narrowed nested types, repeated metadata, or fields with changed inheritance semantics; project deployment values belong in `deploy.toml`, not subclass defaults. No compatibility aliases or legacy key mappings.
- Public exceptions are defined only in `deploy_kit.errors`, inherit `DeployError`, and are not re-exported by other modules. Every module declares `__all__`; do not add legacy names or compatibility aliases. Public functions must not raise bare `RuntimeError` or `ValueError` for validation.
- SSH failures map to `SshError` subclasses; missed status or timeout never becomes a fake exit code. Batch failure cancels and awaits siblings. Logs and exception text are redacted; raw output is exposed only through `remote_output`.
- Shared defaults, default container name templates, Docker constants, exception types, configuration bases, version tag rules, and project layout conventions live in the kit. Consumers import them rather than copying them. Cross-project conventions are documented in the packaged `CONVENTIONS.md`.
- Version tags use the local wall clock plus offset format (`Z`, `pHHMM`, `mHHMM`). `VersionTagPolicy.parse` returns a timezone-aware `VersionTag` or `None`; legacy offsetless tags are not recognized by selection or pruning. Do not add compatibility parsing.
- Restore workflows must preflight before write, bind confirmation to the reported fingerprint, and distinguish preparation failures from `RestoreOutcomeUnknownError`. Never auto-retry unknown restore outcomes.
- PostgreSQL and ClickHouse credential material must not enter repr or normal logs. Preserve atomic transfer/publish behavior and cleanup semantics.
- Tests use constants from the implementation or a test-local constant instead of unexplained string literals. Protocol fakes live in `tests/fakes.py` or local test modules and must satisfy the declared protocol. Do not hide failures with fuzzy assertions or skipped hooks. Tests must not connect to real hosts, production databases, private `deploy.toml`, `.env`, or registry credentials.

## Python style

Use f-strings, `@dataclass`, complete type annotations, `pathlib.Path`, and strict mypy. Do not use `os.path`, `%` formatting, or `.format()`. Put type tools in `requirements.d/mypy.txt` and keep test directories excluded from mypy scope.

## Changelog and commits

Append user-visible repository changes to `## Next` in `CHANGELOG.md` using English Conventional Commits-style entries; put breaking changes in a separate top group. Update or bump versions only when asked.

Commit only when the user explicitly asks for a commit. Follow the repository commit confirmation flow, keep commit messages free of attribution lines, and never commit private configuration, `.env` files, or credentials.
