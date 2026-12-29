# Changelog

## Next

- Breaking change:
  - refactor(config)!: promote container roles and role selection to kit
    - Add ContainerConfigAbc.roles, DeployConfigAbc.roles, and parse_roles(spec, allowed); declare roles at top-level container.roles instead of the TOML root
    - Move comma-separated role selection parsing and validation out of consumer tools.deploy
  - refactor(config)!: layer container delivery defaults and environment overrides
    - Move delivery defaults to container.delivery, add field-level env.<env>.container.delivery overrides resolved through DeployConfigAbc.delivery, and remove EnvContainerDeliveryConfigAbc and env.container_delivery
    - Change recreate_env_containers to accept DeployConfigAbc and resolve delivery from project.delivery
  - refactor(config)!: change default container network to bridge
    - Set DEFAULT_CONTAINER_NETWORK to Docker's built-in bridge network; configure custom container_network in deploy.toml
  - refactor(config)!: replace bind_mounts with structured ContainerMount config
    - Add ContainerMount(source, target, read_only=False) and mounts fields on EnvContainerConfigAbc and ContainerSpec, render :ro, and pass mounts through from_config; existing bind_mounts callers must use mounts=(ContainerMount(...),)
- Features:
  - feat(docker): support static container IP in ContainerSpec and container config
    - Add ContainerSpec.ip and EnvContainerConfigAbc.ip validated as IPv4 on a configured network and rendered as --ip
- Docs:
  - docs: require keeping mutable deployment values in deploy.toml
    - Add configuration ownership policy for deploy.toml values, empty sentinels and required validation, and code-owned behavior/contracts
    - Update config, scaffold, and Django integration guides and packaged conventions
  - docs: require updating tools.deploy to latest kit interfaces on upgrade
    - State the mandatory upgrade rule in AGENTS.md, CONVENTIONS.md, docs/index.md, and docs/scaffold.md

## 0.4.0 - 20261228

- Breaking change:
  - refactor(config)!: move systemd temporary directory out of wheel delivery
    - Remove WheelDeliveryConfigAbc.tmp_dir and add SystemdConfigAbc nested under EnvConfigAbc.systemd with unit_dir and tmp_dir defaults
  - refactor(registry)!: encode timezone in version tags
    - Format version tags with local minute and p/m/Z offset suffix; add VersionTag and VersionTagPolicy.parse, sort by instant, and stop recognizing old tags without offsets
- Features:
  - feat(config): support per-environment registry overrides
    - Resolve env.<env>.registry when set, falling back to container.registry, and merge env.base.registry into each env
  - feat(docker): add remote pull_image helper
    - Pull primary and extra image refs on the deploy host with platform, timeout and quiet options, and reuse it in the registry pipeline
  - feat(ssh): map sudo authentication failures to SshAuthError
    - Detect sudo authentication diagnostics on non-zero sudo commands and omit raw stderr from the raised error
  - feat(config): add use_sudo to environment SSH config
    - Add EnvSshConfigAbc.use_sudo boolean defaulting to False with strict bool validation for project-side sudo policy
  - feat(systemd): add unit validation, batch install and service pause helpers
    - Validate units before remote side effects, stage units in random private directories with cleanup, and expose pause_services, resume_services and services_paused with state verification and warning-only restoration failures
  - feat(wheel): add dependency wheels and local deployment planning
    - Add WheelConfigAbc.dependencies and plan_wheels to validate delivery settings and select ordered dependency and primary wheels before connecting
  - feat(registry): add version tag policy and registry retention pruning
    - Format env-prefixed commit/timestamp tags, select matching tags newest first, and prune expired version tags through prune_tags while protecting supplied tags
  - feat(docker): add local image tag helpers and concurrent container stop
    - Expose list_local_image_tags, remove_local_image_tags and stop_containers returning per-container stop results
  - feat(paths): add path validators and static backup prelude
    - Add validate_absolute_path, validate_path_segment and static_backup_prelude with symlink, root and workpath containment guards
  - feat(envfile): support custom remote env filenames
    - Accept env_file and timeout in read_remote_env_value and env_file in env_set_command with quoted paths, traversal checks and option terminators
  - feat(docker): add one-shot runner, bind mounts and logs builder
    - Add ContainerSpec.bind_mounts, run_one_shot, one_shot_command prelude support and logs_command with validated and quoted options
  - feat(clickhouse): format restore preflight output
    - Add format_restore_preflight returning the preflight report with table row totals excluding views
- Fixes:
  - fix(wheel): apply sudo to version queries and service verification
    - Pass sudo through remote_version and require_active in deploy_remote_wheel, including the uninstall_failure warn fallback; remote_version accepts an optional sudo flag
  - fix(execution): invoke macOS say without shell interpolation
    - Pass the redacted message as argv and ignore OSError when say is unavailable
- Docs:
  - docs: restructure repository documentation for AI agents
    - Add docs index, framework-agnostic scaffold using `python -m tools.deploy`, topic guides, and Django integration notes
    - Document public APIs in module docstrings with repository guide links and sync packaged conventions
  - docs: update repository URLs to GitHub
    - Point package metadata, documentation, conventions, and module docstring guide links at github.com/rexzhang/deploy-kit
- CI:
  - ci: fix GitHub Actions workflow for public runners
    - Use public Python Alpine images, remove LAN pip and Alpine mirrors, replace the Gitea-style clone with actions/checkout, and glob wheel artifacts
    - Register the mounted workspace in Git safe.directory for the pre-commit job so Git commands in the root container accept the runner-owned worktree

## 0.3.0 - 20261227

- Breaking change:
  - refactor(config)!: redesign deploy.toml configuration and runtime context
    - Replace concrete config classes with *ConfigAbc bases and a project DeployConfig root loaded through DeployConfigAbc.from_toml; select one environment (auto-selecting a lone env when env is omitted), remove the from_toml name override and module-level load_config, and rename DeployStage/StageConfig to DeployEnv/EnvConfig
    - Keep registry under top-level [container.registry], wheel config under [env.<env>.wheel.build]/[env.<env>.wheel.delivery] in the selected environment, and PostgreSQL/ClickHouse settings under env sections; derive DeployConfigAbc.wheel from EnvConfigAbc.wheel and remove environment-level registry and wheel overrides, compatibility aliases, extra_tables and load_target_config
    - Add PullPolicy, ReinstallMode and UninstallFailurePolicy enums, require non-Optional defaults for registry/build, SSH, backup path, wheel paths and container fields, and move ImageRef into deploy_kit.config while keeping docker and registry exports
    - Split database configuration from deployment context: PostgreSQL helpers accept PostgresConfigAbc plus DeploymentContext, which carries project/environment/container/backup context and env_name; move ssh_target, container_name and deployment_context_for onto DeployConfigAbc
  - refactor(api)!: unify public exceptions under deploy_kit.errors
    - Remove AuthFailure, ConnectError and CommandTimedOut aliases; add ValidationError, DockerError, EnvFileError, BackupError and PostgresBackupError, and make ClickHouseBackupError and RestoreOutcomeUnknownError inherit BackupError
    - Replace public RuntimeError and ValueError raises with DeployError subclasses, require Compressor for stream_image, raise ValidationError for ClickHouse argument validation, invalid restore modes and direct manifest parsing, map remote PostgreSQL manifest parse failures to PostgresBackupError, stop re-exporting exceptions from ssh and clickhouse, and drop the WheelConfigAbc re-export from wheel
  - refactor(postgres)!: structure backup models and restore modes
    - Add RestoreMode staged, in-place and fresh-target for preflight_restore and run_restore_container; RestorePreflight.mode uses RestoreMode and fields are renamed to target_credentials and target_database
    - Nest DatabaseIdentity and BackupArchive in BackupManifest, return BackupToc from parse_toc and LoadedBackup from load_remote_backup, rename public config and credentials parameters and declare postgres.__all__ explicitly
  - refactor(clickhouse)!: align env naming and restore mode
    - Rename ClickHouseBackupManifest.stage to env while keeping the stage wire key, add ClickHouseTableKind and ClickHouseRestoreMode, rename result rows to row_counts and validate_backup_name to validate_backup_filename
- Features:
  - feat(config): add shared configuration bases, defaults and DeployEnv
    - Add shared DeployEnv values for local, dev, test, uat and prd; export DEFAULT_CONTAINER_* defaults plus DEFAULT_BASE_IMAGE and DEFAULT_PG_IMAGE; add PostgresConfigAbc and ClickHouseConfigAbc nested env tables with shared defaults and positive timeout validation
  - feat(execution): add shared runner helpers and say_it
    - Add run_local, run_local_warn, run_checked, run_warn and remote_output accepting Executor and SshSession protocols with keyword-only executor; share redacted say_it milestone output with speech skipped under pytest
  - feat(ssh): add SFTP download to SshConnection
    - Expose SshSession.get with timeout and error mapping, reusing the jump-host tunnel connection
  - feat(postgres): promote fresh-target restore and backup file transfer helpers
    - Move fresh-target preflight and restore into deploy_kit.postgres with verified empty target checks and RestoreMode; add download_remote_backup, upload_remote_backup and backup_dir_prelude with validated filenames, atomic transfers and custom backup paths
  - feat(clickhouse): add ClickHouse backup and restore helpers
    - Move ClickHouse whole-database archive backup, manifest verification and restore preflight/apply helpers into deploy_kit.clickhouse with driver protocols
  - feat(docker): export shared Docker command and Watchtower label constants
    - Expose DOCKER_PULL_CMD, DOCKER_BUILD_CMD and WATCHTOWER_DISABLE_LABEL for cross-project use
  - feat(package): expose bundled cross-project conventions
    - Bundle CONVENTIONS.md in the package and read it through deploy_kit.read_conventions for consuming projects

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
