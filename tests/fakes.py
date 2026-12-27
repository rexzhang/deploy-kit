"""Shared recording doubles for deploy-kit unit tests."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import BinaryIO

from deploy_kit.ssh import RunResult


class RecordingSession:
    def __init__(
        self,
        responses: Sequence[RunResult | BaseException] = (),
        *,
        get_files: Mapping[str, bytes] | None = None,
        batch_responses: Sequence[RunResult] | None = None,
    ) -> None:
        self.responses = list(responses)
        self.get_files = dict(get_files or {})
        self.batch_responses = list(batch_responses or ())
        self.runs: list[tuple[str, float | None, bool]] = []
        self.batches: list[tuple[list[str], float | None]] = []
        self.puts: list[tuple[Path, str, bool, float | None]] = []
        self.gets: list[tuple[str, Path, float | None]] = []
        self.closed = False

    def run(
        self,
        command: str,
        *,
        timeout: float | None = 30.0,
        input: str | None = None,
        sudo: bool = False,
    ) -> RunResult:
        del input
        self.runs.append((command, timeout, sudo))
        response = self.responses.pop(0) if self.responses else RunResult(0, "", "")
        if isinstance(response, BaseException):
            raise response
        return response

    def put(
        self,
        local_path: Path,
        remote_path: str,
        *,
        mkdir: bool = False,
        timeout: float | None = None,
    ) -> None:
        self.puts.append((local_path, remote_path, mkdir, timeout))

    def get(
        self,
        remote_path: str,
        local_path: Path,
        *,
        timeout: float | None = None,
    ) -> None:
        path = Path(local_path)
        self.gets.append((remote_path, path, timeout))
        path.write_bytes(self.get_files.get(remote_path, b""))

    def run_batch(
        self, commands: Sequence[str], *, timeout: float | None = 30.0
    ) -> list[RunResult]:
        self.batches.append((list(commands), timeout))
        if self.batch_responses:
            return list(self.batch_responses)
        return [RunResult(0, "", "") for _ in commands]

    def stream_to(
        self, command: str, source: BinaryIO, *, timeout: float | None = None
    ) -> RunResult:
        del command, source, timeout
        return RunResult(0, "", "")

    def close(self) -> None:
        self.closed = True
