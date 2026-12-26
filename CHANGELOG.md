# Changelog

## Next

- Docs:
    - docs: add AGENTS.md repository conventions
        - Document module boundaries, verification commands, protocol contracts and implementation invariants for AI coding agents
- CI:
    - ci: drop postgres18 label requirement for PostgreSQL integration runner
        - Schedule the Docker-based integration job on available self-hosted Linux runners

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
