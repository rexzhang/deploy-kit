"""Public exception hierarchy for deploy-kit.

Repository guide: https://gitea.h.rexzhang.com:55555/rex/deploy-kit/src/branch/main/docs/architecture.md
"""

from __future__ import annotations

__all__ = [
    "BackupError",
    "ClickHouseBackupError",
    "CommandError",
    "ConfigError",
    "DeployError",
    "DockerError",
    "EnvFileError",
    "PostgresBackupError",
    "RegistryError",
    "RestoreOutcomeUnknownError",
    "SshAuthError",
    "SshConnectError",
    "SshError",
    "SshTimeoutError",
    "ValidationError",
]


class DeployError(RuntimeError):
    """Base class for deployment failures."""


class ConfigError(DeployError):
    """Configuration is missing, malformed or violates a constraint."""


class ValidationError(DeployError):
    """A public value object or argument failed validation."""


class CommandError(DeployError):
    """A checked command failed or could not be started.

    ``command`` and ``return_code`` retain the attempted command and exit
    code (or ``-1`` for launch failures). An optional ``detail`` is appended
    to the exception message.
    """

    def __init__(
        self,
        command: str,
        return_code: int,
        *,
        detail: str = "",
    ) -> None:
        self.command = command
        self.return_code = return_code
        message = f"command failed (rc={return_code})"
        if detail:
            message = f"{message}: {detail}"
        super().__init__(message)


class SshError(DeployError):
    """SSH transport, authentication or timeout failure."""


class SshConnectError(SshError):
    """Could not establish or maintain the SSH connection."""


class SshAuthError(SshError):
    """SSH login or sudo authentication was rejected."""


class SshTimeoutError(SshError):
    """An SSH operation exceeded its timeout.

    ``timeout`` records the configured timeout in seconds, or ``None`` when
    no finite timeout was supplied.
    """

    def __init__(self, timeout: float | None) -> None:
        self.timeout = timeout
        suffix = f" (> {timeout}s)" if timeout is not None else ""
        super().__init__(f"SSH operation timed out{suffix}")


class RegistryError(DeployError):
    """Registry API, authentication or transport failure."""


class DockerError(DeployError):
    """Docker command output or runtime response was invalid."""


class EnvFileError(DeployError):
    """Remote environment file lookup or update failed."""


class BackupError(DeployError):
    """Whole-database backup or restore failed."""


class PostgresBackupError(BackupError):
    """PostgreSQL backup, preflight or restore operation failed."""


class ClickHouseBackupError(BackupError):
    """ClickHouse backup or restore validation failed."""


class RestoreOutcomeUnknownError(BackupError):
    """A restore write was attempted and the database state cannot be trusted.

    Error instances retain the operation name, archive filename, original
    exception type, and optional protected-backup path for operator follow-up.
    Do not automatically retry an operation that raises this error; inspect
    the target database and preserved backup manually.
    """

    def __init__(
        self,
        operation: str,
        archive: str,
        original_error_type: type[BaseException],
        protected_backup: str | None = None,
        *,
        detail: str = "",
    ) -> None:
        self.operation = operation
        self.archive = archive
        self.original_error_type = original_error_type
        self.protected_backup = protected_backup
        parts = [
            f"{operation} outcome unknown (archive={archive}, original={original_error_type.__name__})"
        ]
        if detail:
            parts.append(detail)
        if protected_backup:
            parts.append(f"protected backup kept: {protected_backup}")
        parts.append("database state is unknown; manual intervention required")
        super().__init__("; ".join(parts))
