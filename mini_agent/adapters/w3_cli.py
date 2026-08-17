"""Bounded, provider-neutral CLI execution for Worker Runtime W3 jobs."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

from ..contracts import Attempt, WorkerClass
from ..ledger import Ledger
from ..state import EventType
from ..store import ArtifactRecord, ArtifactStore, materialize_receipt


class W3PolicyError(ValueError):
    """The command or workspace violates the W3 isolation contract."""


@dataclass(frozen=True)
class CommandSpec:
    argv: tuple[str, ...]
    executable_allowlist: tuple[str, ...]
    timeout_seconds: float
    artifact_paths: tuple[str, ...] = ()
    environment: Mapping[str, str] | None = None
    completion_semantics: str = "local_process"

    def __post_init__(self) -> None:
        if not self.argv or any(not isinstance(item, str) or not item for item in self.argv):
            raise W3PolicyError("argv must contain non-empty strings")
        if not self.executable_allowlist:
            raise W3PolicyError("executable_allowlist must not be empty")
        if self.timeout_seconds <= 0:
            raise W3PolicyError("timeout_seconds must be positive")
        if any(not isinstance(item, str) or not item for item in self.artifact_paths):
            raise W3PolicyError("artifact_paths must contain non-empty strings")
        if self.completion_semantics not in {"local_process", "external_submission"}:
            raise W3PolicyError("completion_semantics must be local_process or external_submission")
        lowered = " ".join(self.argv).lower()
        if any(marker in lowered for marker in ("sk-", "bearer ", "api_key", "access_token")):
            raise W3PolicyError("command spec cannot contain credential-bearing material")


@dataclass(frozen=True)
class W3Execution:
    status: str
    exit_code: int | None
    termination: str
    stdout_digest: str
    stderr_digest: str
    artifact_digests: Mapping[str, str]
    command_digest: str


@dataclass(frozen=True)
class W3Submission:
    execution: W3Execution
    artifact: ArtifactRecord
    receipt: Mapping[str, object]

    @property
    def status(self) -> str:
        return self.execution.status

    @property
    def termination(self) -> str:
        return self.execution.termination

    @property
    def artifact_digests(self) -> Mapping[str, str]:
        return self.execution.artifact_digests


def _digest_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _digest_command(argv: Sequence[str]) -> str:
    return _digest_bytes("\0".join(argv).encode("utf-8"))


def _contained(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


class W3Adapter:
    """Run one allowlisted command in one private workspace.

    This adapter intentionally has no polling, scheduler, retry, or recovery loop.
    A timeout produces one terminal failed receipt and never resubmits the command.
    """

    def __init__(self, *, shared_roots: Sequence[str | Path] = ()) -> None:
        self.shared_roots = tuple(Path(item).resolve() for item in shared_roots)

    def _validate_workspace(self, workspace: Path) -> None:
        if any(workspace == root or _contained(workspace, root) for root in self.shared_roots):
            raise W3PolicyError("shared workspace is denied")

    @staticmethod
    def _validate_artifacts(workspace: Path, artifact_paths: Sequence[str]) -> tuple[Path, ...]:
        paths: list[Path] = []
        for relative in artifact_paths:
            candidate = (workspace / relative).resolve()
            if not _contained(candidate, workspace):
                raise W3PolicyError("artifact path must remain contained in workspace")
            paths.append(candidate)
        return tuple(paths)

    def submit(
        self,
        *,
        ledger: Ledger,
        artifact_store: ArtifactStore,
        receipt_path: str | Path,
        attempt: Attempt,
        workspace: str | Path,
        command_spec: CommandSpec,
    ) -> W3Submission:
        if attempt.worker_class is not WorkerClass.W3:
            raise W3PolicyError("W3Adapter requires worker class W3")
        workdir = Path(workspace).resolve()
        if not workdir.is_dir():
            raise W3PolicyError("workspace must already exist and be a directory")
        self._validate_workspace(workdir)
        artifacts = self._validate_artifacts(workdir, command_spec.artifact_paths)

        executable = Path(command_spec.argv[0]).name
        if executable not in set(command_spec.executable_allowlist):
            raise W3PolicyError("executable is not in the W3 allowlist")

        environment = os.environ.copy()
        if command_spec.environment:
            for key, value in command_spec.environment.items():
                if not key or not isinstance(value, str):
                    raise W3PolicyError("environment overlay must contain string key/value pairs")
            environment.update(command_spec.environment)

        ledger.create_attempt(attempt)
        ledger.append_event(attempt.attempt_id, EventType.DISPATCH_INTENT_RECORDED)
        ledger.append_event(attempt.attempt_id, EventType.SUBMISSION_STARTED)
        try:
            process = subprocess.Popen(
                command_spec.argv,
                cwd=workdir,
                env=environment,
                shell=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError:
            ledger.append_event(attempt.attempt_id, EventType.ATTEMPT_FAILED)
            raise
        termination = "exited"
        try:
            stdout, stderr = process.communicate(timeout=command_spec.timeout_seconds)
        except subprocess.TimeoutExpired:
            termination = "timeout_kill"
            process.kill()
            stdout, stderr = process.communicate()

        ledger.append_event(
            attempt.attempt_id,
            EventType.PROCESS_TERMINATION_RECORDED,
            {"termination": termination, "exit_code": process.returncode},
        )

        artifact_digests: dict[str, str] = {}
        for relative, path in zip(command_spec.artifact_paths, artifacts):
            if path.is_file():
                artifact_digests[relative] = _digest_bytes(path.read_bytes())

        missing_artifacts = [
            relative
            for relative, path in zip(command_spec.artifact_paths, artifacts)
            if not path.is_file()
        ]
        locally_accepted = process.returncode == 0 and termination == "exited" and not missing_artifacts
        if command_spec.completion_semantics == "external_submission":
            status = "accepted_unknown" if locally_accepted else "submission_unknown"
        else:
            status = "completed" if locally_accepted else "failed"
        execution = W3Execution(
            status=status,
            exit_code=process.returncode,
            termination=termination,
            stdout_digest=_digest_bytes(stdout),
            stderr_digest=_digest_bytes(stderr),
            artifact_digests=artifact_digests,
            command_digest=_digest_command(command_spec.argv),
        )
        evidence = json.dumps(
            {
                "status": execution.status,
                "exit_code": execution.exit_code,
                "termination": execution.termination,
                "stdout_digest": execution.stdout_digest,
                "stderr_digest": execution.stderr_digest,
                "artifact_digests": dict(execution.artifact_digests),
                "missing_artifacts": missing_artifacts,
                "command_digest": execution.command_digest,
                "workspace_policy": "private_bounded_workspace",
                "completion_semantics": command_spec.completion_semantics,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        artifact = artifact_store.commit_bytes(evidence)
        if status == "accepted_unknown":
            ledger.append_event(attempt.attempt_id, EventType.SUBMISSION_ACCEPTED)
        ledger.append_event(
            attempt.attempt_id,
            EventType.ARTIFACT_COMMITTED,
            {"artifact_digest": artifact.digest},
        )
        ledger.append_event(
            attempt.attempt_id,
            EventType.WORKSPACE_CLEANUP_RECORDED,
            {"outcome": "retained_for_controller_review"},
        )
        terminal_event = (
            EventType.ATTEMPT_UNKNOWN
            if status in {"accepted_unknown", "submission_unknown"}
            else EventType.ATTEMPT_COMPLETED
            if status == "completed"
            else EventType.ATTEMPT_FAILED
        )
        ledger.append_event(attempt.attempt_id, terminal_event)
        try:
            receipt = materialize_receipt(
                ledger,
                attempt.attempt_id,
                receipt_path,
                metadata={
                    "execution_kind": "bounded_cli",
                    "validation": "unknown" if terminal_event is EventType.ATTEMPT_UNKNOWN else "passed" if status == "completed" else "failed",
                    "worker_class": WorkerClass.W3.value,
                    "termination": termination,
                    "workspace_cleanup": "retained_for_controller_review",
                },
            )
        except OSError as exc:
            ledger.append_event(
                attempt.attempt_id,
                EventType.RECEIPT_MATERIALIZATION_FAILURE,
                {"error_class": type(exc).__name__},
            )
            raise
        return W3Submission(execution=execution, artifact=artifact, receipt=receipt)
