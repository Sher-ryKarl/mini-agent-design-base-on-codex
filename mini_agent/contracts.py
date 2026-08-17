"""Provider-neutral contracts for the independent Worker Runtime."""

from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
from enum import Enum
from typing import Any, Mapping


class AuthorityClass(str, Enum):
    A0 = "A0"
    A1 = "A1"


class WorkerClass(str, Enum):
    W1 = "W1"
    W2 = "W2"
    W3 = "W3"


class AttemptState(str, Enum):
    CREATED = "created"
    SUBMITTING = "submitting"
    SUBMITTED = "submitted"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    UNKNOWN = "unknown"
    CANCELLED = "cancelled"


_TERMINAL_STATES = frozenset(
    {
        AttemptState.COMPLETED,
        AttemptState.FAILED,
        AttemptState.UNKNOWN,
        AttemptState.CANCELLED,
    }
)


def is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdefABCDEF" for character in value)
    )


def _require_text(value: object, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")


def _contains_credential(value: object) -> bool:
    if isinstance(value, str):
        lowered = value.lower()
        markers = (
            "authorization:",
            "bearer ",
            "api_key",
            "api-key",
            "access_token",
            "secret_key",
            "sk-",
        )
        return any(marker in lowered for marker in markers)
    if isinstance(value, Mapping):
        return any(_contains_credential(key) or _contains_credential(item) for key, item in value.items())
    if isinstance(value, (tuple, list, set, frozenset)):
        return any(_contains_credential(item) for item in value)
    if is_dataclass(value) and not isinstance(value, type):
        return any(_contains_credential(getattr(value, item.name)) for item in fields(value))
    return False


def _reject_credentials(value: object) -> None:
    if _contains_credential(value):
        raise ValueError("contract/context contains credential-bearing material")


@dataclass(frozen=True)
class TaskContract:
    schema_version: str
    job_id: str
    attempt_id: str
    authority_class: AuthorityClass
    worker_class: WorkerClass
    task_class: str
    contract_digest: str
    context_digest: str
    input_digest: str
    output_schema_id: str
    permissions: tuple[str, ...]
    prohibited_scope: tuple[str, ...]
    stop_conditions: tuple[str, ...]

    def __post_init__(self) -> None:
        for field_name in (
            "schema_version",
            "job_id",
            "attempt_id",
            "task_class",
            "output_schema_id",
        ):
            _require_text(getattr(self, field_name), field_name)
        for field_name in ("contract_digest", "context_digest", "input_digest"):
            if not is_sha256(getattr(self, field_name)):
                raise ValueError(f"{field_name} must be a SHA-256 hex digest")
        for field_name in ("permissions", "prohibited_scope", "stop_conditions"):
            values = getattr(self, field_name)
            if not isinstance(values, tuple) or not values:
                raise ValueError(f"{field_name} must be a non-empty tuple")
            for item in values:
                _require_text(item, field_name)
        _reject_credentials(self)


@dataclass(frozen=True)
class ContextBundle:
    schema_version: str
    context_digest: str
    accepted_facts: tuple[str, ...]
    source_locators: tuple[str, ...]
    memory_policy: str
    direct_memory_search: bool

    def __post_init__(self) -> None:
        _require_text(self.schema_version, "schema_version")
        if not is_sha256(self.context_digest):
            raise ValueError("context_digest must be a SHA-256 hex digest")
        _require_text(self.memory_policy, "memory_policy")
        if type(self.direct_memory_search) is not bool:
            raise ValueError("direct_memory_search must be a boolean")
        for field_name in ("accepted_facts", "source_locators"):
            values = getattr(self, field_name)
            if not isinstance(values, tuple) or not values:
                raise ValueError(f"{field_name} must be a non-empty tuple")
            for item in values:
                _require_text(item, field_name)
        _reject_credentials(self)


@dataclass(frozen=True)
class Job:
    job_id: str
    task_class: str
    contract_digest: str
    authority_class: AuthorityClass

    def __post_init__(self) -> None:
        _require_text(self.job_id, "job_id")
        _require_text(self.task_class, "task_class")
        if not is_sha256(self.contract_digest):
            raise ValueError("contract_digest must be a SHA-256 hex digest")


@dataclass(frozen=True)
class Attempt:
    job_id: str
    attempt_id: str
    contract_digest: str
    context_digest: str
    input_digest: str
    authority_class: AuthorityClass
    worker_class: WorkerClass
    state: AttemptState = AttemptState.CREATED
    dispatch_intent_committed: bool = False
    artifact_digest: str | None = None
    observed_outcome: str | None = None

    def __post_init__(self) -> None:
        _require_text(self.job_id, "job_id")
        _require_text(self.attempt_id, "attempt_id")
        for field_name in ("contract_digest", "context_digest", "input_digest"):
            if not is_sha256(getattr(self, field_name)):
                raise ValueError(f"{field_name} must be a SHA-256 hex digest")
        if type(self.dispatch_intent_committed) is not bool:
            raise ValueError("dispatch_intent_committed must be a boolean")
        if self.artifact_digest is not None and not is_sha256(self.artifact_digest):
            raise ValueError("artifact_digest must be a SHA-256 hex digest")

    @property
    def terminal_for_automation(self) -> bool:
        return self.state in _TERMINAL_STATES

    @classmethod
    def from_contract(cls, contract: TaskContract) -> "Attempt":
        return cls(
            job_id=contract.job_id,
            attempt_id=contract.attempt_id,
            contract_digest=contract.contract_digest,
            context_digest=contract.context_digest,
            input_digest=contract.input_digest,
            authority_class=contract.authority_class,
            worker_class=contract.worker_class,
        )


@dataclass(frozen=True)
class JobGroup:
    group_id: str
    attempts: tuple[Attempt, ...]
    independence_policy: str
    synthesis_policy: str
    contract_digest: str = field(init=False)
    context_digest: str = field(init=False)
    input_digest: str = field(init=False)

    def __post_init__(self) -> None:
        _require_text(self.group_id, "group_id")
        _require_text(self.independence_policy, "independence_policy")
        _require_text(self.synthesis_policy, "synthesis_policy")
        if len(self.attempts) < 2:
            raise ValueError("W2 JobGroup requires at least two attempts")
        if len({attempt.attempt_id for attempt in self.attempts}) != len(self.attempts):
            raise ValueError("JobGroup attempt_id values must be unique")
        first = self.attempts[0]
        for attempt in self.attempts:
            if attempt.worker_class is not WorkerClass.W2:
                raise ValueError("JobGroup attempts must use worker_class W2")
            for field_name in ("contract_digest", "context_digest", "input_digest"):
                if getattr(attempt, field_name) != getattr(first, field_name):
                    raise ValueError(f"JobGroup attempts must share {field_name}")
        object.__setattr__(self, "contract_digest", first.contract_digest)
        object.__setattr__(self, "context_digest", first.context_digest)
        object.__setattr__(self, "input_digest", first.input_digest)


@dataclass(frozen=True)
class WorkerResult:
    attempt_id: str
    status: str
    result_digest: str
    evidence_locators: tuple[str, ...]
    uncertainty: tuple[str, ...] = ()
    alternatives: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorkerReceipt:
    job_id: str
    attempt_id: str
    event_sequence_start: int
    event_sequence_end: int
    execution_kind: str
    validation: str
    artifact_digest: str | None = None
