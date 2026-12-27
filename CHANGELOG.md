# Changelog

## Next

- Breaking change:
    - refactor(config)!: rename deployment stage naming to env
        - Rename DeployStage to DeployEnv and StageConfig to EnvConfig, update ProjectConfig envs/env, load_config env keyword, pipeline env helpers, container for_env, template {env} placeholder and PostgreSQL env fields
        - Keep deploy.toml [env.*] tables, CLI --env, backup manifest STAGE wire key and staged restore terminology unchanged
    - refactor(config)!: redesign deploy.toml into nested config hierarchy
        - Replace shared concrete config classes with *ConfigAbc bases; projects define concrete *Config subclasses and a DeployConfig root passed as config_cls to load_config
        - Move container registry/build under [container.*], wheel settings under [wheel.*], and env SSH/container/delivery settings into nested tables with defaults on every field
        - Remove compatibility aliases, extra_tables and load_target_config
- Features:
    - feat(config): add shared DeployEnv enum
        - Define local, dev, test, uat and prd envs for shared CLI env selection
- Docs:
    - docs: add AGENTS.md repository conventions
        - Document module boundaries, verification commands, protocol contracts and implementation invariants for AI coding agents
- CI:
    - ci: temporarily disable PostgreSQL integration job
        - Skip the Docker-based integration job until a Docker-capable self-hosted runner is available

## 0.2.0 - 20261226

- Breaking change:
    - refactor(package)!: redesign shared deployment primitives for 0.2.0
        - Replace the 0.1.0 runner and concrete hooks with errors, config, execution, registry, pipeline, wheel, systemd and PostgreSQL recovery modules; CLI and project orchestration stay in consuming projects
        - Route shared primitives through Executor and SshSession protocols and export typed TOML configuration models
        - Require verified PostgreSQL restore preflight, full schema object definitions and post-restore validation, and expose explicit environment-file and backup paths
- Features:
    - feat(config): load staged TOML configuration with strict typed validation
        - Preserve per-layer alias precedence, legacy router layout and string ports, registry and wheel aliases, and container inheritance without leaking values
    - feat(docker): add bounded image streaming and container rendering primitives
        - Stream docker save, compression and remote load with cleanup and failure attribution, shared container specs and healthcheck defaults
    - feat(wheel): add wheel build, upload, install and systemd verification primitives
        - Support configurable upload and pip timeouts, independent staging paths, conditional uninstall policies and active service verification
    - feat(postgres): add verified whole-database backup and restore helpers
        - Generate v2 manifests with schema and table fingerprints, validate object definitions, preserve protected backups and classify unknown write outcomes
- CI:
    - ci: add five-version test matrix, pre-commit and PostgreSQL integration workflow
        - Verify exact commit checkout, installed-wheel import boundaries, strict mypy with runtime dependencies and Docker-based PostgreSQL integration
