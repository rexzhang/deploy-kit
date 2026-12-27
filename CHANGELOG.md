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
    - refactor(config)!: align shared container defaults and remove unused optional config fields
        - Export DEFAULT_CONTAINER_* constants and use them in EnvConfigAbc, EnvContainerConfigAbc, ContainerSpec and PostgresConfig
        - Require non-Optional defaults for container registry/build, SSH settings, backup path, wheel paths and container fields
    - refactor(postgres)!: replace restore in_place flag with RestoreMode
        - Accept RestoreMode staged, in-place and fresh-target in preflight_restore and run_restore_container; RestorePreflight.mode uses RestoreMode
    - refactor(config)!: move TOML loading into DeployConfigAbc
        - Replace module-level load_config with DeployConfigAbc.from_toml and remove the old export without a compatibility wrapper
        - Add active environment, registry and image properties and move ImageRef into deploy_kit.config while keeping docker and registry exports
- Features:
    - feat(config): add shared DeployEnv enum
        - Define local, dev, test, uat and prd envs for shared CLI env selection
    - feat(docker): export shared Docker command and Watchtower label constants
        - Expose DOCKER_PULL_CMD, DOCKER_BUILD_CMD and WATCHTOWER_DISABLE_LABEL for cross-project use
    - feat(ssh): add SFTP download to SshConnection
        - Expose SshSession.get with timeout and error mapping, reusing the jump-host tunnel connection
    - feat(postgres): promote fresh-target restore and backup file transfer helpers
        - Move fresh-target preflight and restore flow into deploy_kit.postgres with verified empty target checks and RestoreMode
        - Add download_remote_backup, upload_remote_backup and backup_dir_prelude with validated filenames, atomic transfers and custom backup paths
    - feat(execution): add shared project runner helpers
        - Add run_local, run_local_warn, run_checked, run_warn and remote_output accepting Executor and SshSession protocols with keyword-only executor
    - feat(config): export shared base and PostgreSQL image defaults
        - Export DEFAULT_BASE_IMAGE and DEFAULT_PG_IMAGE from deploy_kit.config for consumer configuration defaults
- Docs:
    - docs: add AGENTS.md repository conventions
        - Document module boundaries, verification commands, protocol contracts and implementation invariants for AI coding agents
    - docs(config): document config inheritance and runtime mapping rules
        - Explain get_type_hints and fromdict field resolution, when concrete *Config subclasses and field redeclarations are required, and why env and containers must be redeclared at runtime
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
