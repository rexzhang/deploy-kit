"""Public exception hierarchy for deploy-kit."""

from __future__ import annotations

__all__ = [
    "AuthFailure",
    "ClickHouseBackupError",
    "CommandError",
    "CommandTimedOut",
    "ConfigError",
    "ConnectError",
    "DeployError",
    "RegistryError",
    "RestoreOutcomeUnknownError",
    "SshAuthError",
    "SshConnectError",
    "SshError",
    "SshTimeoutError",
]


class DeployError(RuntimeError):
    """Base class for deployment failures."""


class ConfigError(DeployError):
    """Configuration is missing, malformed or violates a constraint."""


class ClickHouseBackupError(DeployError):
    """ClickHouse backup or restore validation failed."""


class CommandError(DeployError):
    """A checked command failed or could not be started."""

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


class RestoreOutcomeUnknownError(DeployError):
    """A restore write was attempted and the database state cannot be trusted."""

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


class RegistryError(DeployError):
    """Registry API, authentication or transport failure."""


class SshError(DeployError):
    """SSH transport, authentication or timeout failure."""


class SshConnectError(SshError):
    """Could not establish or maintain the SSH connection."""


class SshAuthError(SshError):
    """SSH login or sudo authentication was rejected."""


class SshTimeoutError(SshError):
    """An SSH operation exceeded its timeout."""

    def __init__(self, timeout: float | None) -> None:
        self.timeout = timeout
        suffix = f" (> {timeout}s)" if timeout is not None else ""
        super().__init__(f"SSH operation timed out{suffix}")


# Compatibility aliases used by existing downstream deployment modules.
ConnectError = SshConnectError
AuthFailure = SshAuthError
CommandTimedOut = SshTimeoutError
