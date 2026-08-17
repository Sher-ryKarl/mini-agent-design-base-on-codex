"""Pure transition guards for Worker Runtime attempts."""

from __future__ import annotations

from dataclasses import replace
from enum import Enum
from typing import Mapping

from .contracts import Attempt, AttemptState, is_sha256


class TransitionError(ValueError):
    """Raised when an event violates the execution state machine."""


class EventType(str, Enum):
    ATTEMPT_CREATED = "attempt_created"
    DISPATCH_INTENT_RECORDED = "dispatch_intent_recorded"
    SUBMISSION_STARTED = "submission_started"
    SUBMISSION_ACCEPTED = "submission_accepted"
    RUNNING = "running"
    ARTIFACT_COMMITTED = "artifact_committed"
    ATTEMPT_COMPLETED = "attempt_completed"
    ATTEMPT_FAILED = "attempt_failed"
    ATTEMPT_UNKNOWN = "attempt_unknown"
    ATTEMPT_CANCELLED = "attempt_cancelled"
    OUTCOME_OBSERVED = "outcome_observed"
    RECEIPT_MATERIALIZATION_FAILURE = "receipt_materialization_failure"
    PROCESS_TERMINATION_RECORDED = "process_termination_recorded"
    WORKSPACE_CLEANUP_RECORDED = "workspace_cleanup_recorded"


_IDENTITY_FIELDS = (
    "job_id",
    "attempt_id",
    "contract_digest",
    "context_digest",
    "input_digest",
    "worker_class",
    "authority_class",
)


def validate_execution_identity(before: Attempt, after: Attempt) -> None:
    """Reject execution identity mutation after durable dispatch intent."""
    if not before.dispatch_intent_committed:
        return
    for field_name in _IDENTITY_FIELDS:
        if getattr(before, field_name) != getattr(after, field_name):
            raise TransitionError(
                f"{field_name} is immutable after dispatch intent is committed"
            )


def _terminal_guard(attempt: Attempt, event: EventType) -> None:
    if attempt.terminal_for_automation and event not in {
        EventType.OUTCOME_OBSERVED,
        EventType.RECEIPT_MATERIALIZATION_FAILURE,
    }:
        raise TransitionError(
            f"attempt state {attempt.state.value} is terminal-for-automation"
        )


def apply_event(
    attempt: Attempt,
    event: EventType,
    payload: Mapping[str, object] | None = None,
) -> Attempt:
    """Apply one validated event and return a new immutable Attempt snapshot."""
    if not isinstance(event, EventType):
        raise TransitionError("event must be an EventType")
    payload = payload or {}
    _terminal_guard(attempt, event)

    if event is EventType.ATTEMPT_CREATED:
        raise TransitionError("ATTEMPT_CREATED is emitted only by Ledger.create_attempt")
    if event is EventType.DISPATCH_INTENT_RECORDED:
        if attempt.state is not AttemptState.CREATED or attempt.dispatch_intent_committed:
            raise TransitionError("dispatch intent is only legal once from CREATED")
        updated = replace(attempt, dispatch_intent_committed=True)
    elif event is EventType.SUBMISSION_STARTED:
        if not attempt.dispatch_intent_committed:
            raise TransitionError("submission requires committed dispatch intent")
        if attempt.state is not AttemptState.CREATED:
            raise TransitionError("submission may start only from CREATED")
        updated = replace(attempt, state=AttemptState.SUBMITTING)
    elif event is EventType.SUBMISSION_ACCEPTED:
        if attempt.state is not AttemptState.SUBMITTING:
            raise TransitionError("submission acceptance requires SUBMITTING")
        updated = replace(attempt, state=AttemptState.SUBMITTED)
    elif event is EventType.RUNNING:
        if attempt.state not in {AttemptState.SUBMITTING, AttemptState.SUBMITTED}:
            raise TransitionError("running requires SUBMITTING or SUBMITTED")
        updated = replace(attempt, state=AttemptState.RUNNING)
    elif event is EventType.ARTIFACT_COMMITTED:
        artifact_digest = payload.get("artifact_digest")
        if not is_sha256(artifact_digest):
            raise TransitionError("artifact_digest must be a SHA-256 hex digest")
        if attempt.state not in {
            AttemptState.SUBMITTING,
            AttemptState.SUBMITTED,
            AttemptState.RUNNING,
        }:
            raise TransitionError("artifact commit requires an active attempt")
        updated = replace(attempt, artifact_digest=artifact_digest)
    elif event is EventType.ATTEMPT_COMPLETED:
        if attempt.artifact_digest is None:
            raise TransitionError("completed attempt requires a durable artifact")
        updated = replace(attempt, state=AttemptState.COMPLETED)
    elif event is EventType.ATTEMPT_FAILED:
        updated = replace(attempt, state=AttemptState.FAILED)
    elif event is EventType.ATTEMPT_UNKNOWN:
        if not attempt.dispatch_intent_committed:
            raise TransitionError("unknown requires committed dispatch intent")
        updated = replace(attempt, state=AttemptState.UNKNOWN)
    elif event is EventType.ATTEMPT_CANCELLED:
        updated = replace(attempt, state=AttemptState.CANCELLED)
    elif event is EventType.OUTCOME_OBSERVED:
        if attempt.state is not AttemptState.UNKNOWN:
            raise TransitionError("outcome observation requires UNKNOWN")
        outcome = payload.get("outcome")
        if outcome not in {"completed", "failed", "still_unknown"}:
            raise TransitionError("observed outcome must be completed, failed, or still_unknown")
        evidence_digest = payload.get("evidence_digest")
        if not is_sha256(evidence_digest):
            raise TransitionError("outcome observation requires evidence_digest")
        updated = replace(attempt, observed_outcome=str(outcome))
    elif event is EventType.RECEIPT_MATERIALIZATION_FAILURE:
        updated = attempt
    elif event in {
        EventType.PROCESS_TERMINATION_RECORDED,
        EventType.WORKSPACE_CLEANUP_RECORDED,
    }:
        if attempt.state not in {
            AttemptState.SUBMITTING,
            AttemptState.SUBMITTED,
            AttemptState.RUNNING,
        }:
            raise TransitionError("process evidence requires an active attempt")
        updated = attempt
    else:  # pragma: no cover - Enum exhaustiveness guard
        raise TransitionError(f"unsupported event {event.value}")

    validate_execution_identity(attempt, updated)
    return updated
