# Changelog

## Next

- Breaking change:
    - refactor(config)!: collapse DeployConfig to a single selected environment
        - Replace the env mapping and active_env/get_env/resolve_registry accessors with a single selected env object, rename active_registry to registry, and select a lone environment automatically when from_toml env is omitted
        - Move ssh_target, container_name and deployment_context_for onto DeployConfigAbc; remove env string parameters from pipeline build_env and deploy_env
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
    - refactor(config)!: separate database config from deployment context
        - Remove DbConfigAbc, BuildConfigAbc.env and EnvConfigAbc.use_sudo/unit_dir; move backups_dir_name to EnvConfigAbc and command timeouts out of PostgresConfigAbc
        - Remove runtime PostgresConfig; PostgreSQL helpers accept PostgresConfigAbc plus DeploymentContext for project, environment, container and backup context
        - Add DeploymentContext with container_name and shared backup directory settings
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
    - feat(config): add PostgreSQL and ClickHouse config bases
        - Add PostgresConfigAbc and ClickHouseConfigAbc as nested env configuration tables with shared defaults and positive timeout validation
    - feat(package): expose bundled cross-project conventions
        - Bundle CONVENTIONS.md in the package and read it through deploy_kit.read_conventions for consuming projects
    - feat(execution): add say_it milestone helper
        - Move the redacted print and macOS say helper from eve-map-online into deploy_kit.execution, skipping speech under pytest
    - feat(clickhouse): add ClickHouse backup and restore helpers
        - Move ClickHouse whole-database archive backup, manifest verification and restore preflight/apply helpers into deploy_kit.clickhouse with driver protocols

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
