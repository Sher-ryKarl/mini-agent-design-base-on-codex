"""Retry and capability policy evaluated at attempt/operation scope."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Mapping

from .contracts import Attempt, TaskContract


class DataClass(str, Enum):
    PUBLIC = "PUBLIC"
    INTERNAL = "INTERNAL"
    SENSITIVE = "SENSITIVE"
    SEALED = "SEALED"


class RetryClassification(str, Enum):
    SAFE_TO_RETRY = "safe_to_retry"
    UNSAFE_TO_RETRY = "unsafe_to_retry"
    UNKNOWN_SIDE_EFFECT = "unknown_side_effect"


@dataclass(frozen=True)
class CapabilityDecision:
    allowed: bool
    reason: str


def evaluate_capability(
    data_class: DataClass,
    *,
    worker_capability: Mapping[str, object],
    provider_policy: Mapping[str, object],
) -> CapabilityDecision:
    allowed_values = provider_policy.get("allowed_data_classes", ())
    normalized = {
        item.value if isinstance(item, DataClass) else str(item)
        for item in allowed_values
    }
    if data_class.value not in normalized:
        return CapabilityDecision(False, "data_class_not_allowed")
    if worker_capability.get("external_transport") is True and data_class is DataClass.SEALED:
        return CapabilityDecision(False, "sealed_external_transport_denied")
    return CapabilityDecision(True, "capability_granted")


def classify_retry(
    attempt: Attempt,
    *,
    operation: str,
    contract: TaskContract,
    idempotency_metadata: Mapping[str, object],
    observation: Mapping[str, object],
) -> RetryClassification:
    """Classify one observed attempt; never infer safety from HTTP status alone."""
    if attempt.attempt_id != contract.attempt_id:
        raise ValueError("attempt and contract identity do not match")
    if attempt.contract_digest != contract.contract_digest:
        raise ValueError("attempt and contract_digest do not match")
    if not operation or not isinstance(operation, str):
        raise ValueError("operation must be a non-empty string")
    kind = observation.get("kind")
    if kind in {"authentication", "schema_validation", "invalid_request"}:
        return RetryClassification.UNSAFE_TO_RETRY
    if (
        kind == "rejected_before_execution"
        and observation.get("provider_proved_pre_execution") is True
        and isinstance(observation.get("proof_locator"), str)
        and bool(observation["proof_locator"].strip())
    ):
        return RetryClassification.SAFE_TO_RETRY
    # idempotency metadata is recorded for policy evidence, but it cannot turn
    # an ambiguous transport outcome into a safe retry without provider proof.
    _ = idempotency_metadata
    return RetryClassification.UNKNOWN_SIDE_EFFECT


def validate_fallback(
    primary: TaskContract,
    fallback: TaskContract,
    *,
    classification: RetryClassification,
    previous_fallbacks: int,
) -> None:
    if classification is not RetryClassification.SAFE_TO_RETRY:
        raise ValueError("fallback requires safe_to_retry classification")
    if previous_fallbacks >= 1:
        raise ValueError("at most one fallback is permitted")
    if primary.attempt_id == fallback.attempt_id:
        raise ValueError("fallback requires a new attempt_id")
    for field_name in (
        "job_id",
        "authority_class",
        "worker_class",
        "contract_digest",
        "context_digest",
        "input_digest",
        "permissions",
        "prohibited_scope",
        "stop_conditions",
        "output_schema_id",
    ):
        if getattr(primary, field_name) != getattr(fallback, field_name):
            raise ValueError(f"fallback changed immutable {field_name}")

