"""One-shot reconciliation and bounded waiting on known local processes."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import Callable, Mapping

from .contracts import Attempt
from .ledger import Ledger
from .state import EventType


Observer = Callable[[Attempt], Mapping[str, object]]


@dataclass(frozen=True)
class ReconcileReport:
    reconciled_attempts: tuple[str, ...]
    remote_observation_attempts: int
    observation_errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class LocalWaitResult:
    status: str
    returncode: int | None


def status(ledger: Ledger, attempt_id: str) -> Attempt:
    return ledger.get_attempt(attempt_id)


def reconcile_once(ledger: Ledger, *, observe: Observer | None = None) -> ReconcileReport:
    """Reconcile each interrupted attempt once; never poll or self-retry."""
    reconciled = ledger.reconcile_interrupted()
    observation_attempts = 0
    errors: list[str] = []
    if observe is not None:
        for attempt_id in reconciled:
            observation_attempts += 1
            try:
                observation = observe(ledger.get_attempt(attempt_id))
                if not isinstance(observation, Mapping):
                    raise ValueError("observer result must be a mapping")
                ledger.append_event(attempt_id, EventType.OUTCOME_OBSERVED, observation)
            except Exception as exc:
                errors.append(f"{attempt_id}:{type(exc).__name__}")
    return ReconcileReport(
        reconciled_attempts=reconciled,
        remote_observation_attempts=observation_attempts,
        observation_errors=tuple(errors),
    )


def wait_local(process: subprocess.Popen[bytes] | subprocess.Popen[str], *, timeout_seconds: float) -> LocalWaitResult:
    """Wait on a known child process once; timeout does not restart or poll it."""
    if timeout_seconds < 0:
        raise ValueError("timeout_seconds must be non-negative")
    try:
        return LocalWaitResult("completed", process.wait(timeout=timeout_seconds))
    except subprocess.TimeoutExpired:
        return LocalWaitResult("timeout_waiting_locally", None)

