"""Deterministic logical-role/provider resolver."""

from __future__ import annotations

from dataclasses import dataclass
from typing import FrozenSet, Iterable

from .contracts import TaskContract
from .policy import DataClass


@dataclass(frozen=True)
class ProviderCandidate:
    provider_id: str
    model: str
    priority: int
    capabilities: FrozenSet[str]
    allowed_data_classes: FrozenSet[DataClass]
    adapter_version: str
    perspective_rank: int = 1
    requires_explicit_third_perspective: bool = False


@dataclass(frozen=True)
class ResolvedAttempt:
    provider_id: str
    requested_model: str | None
    resolved_model: str
    provider_reported_model: str | None
    adapter_version: str
    capability_receipt: dict[str, object]


def resolve_attempt(
    contract: TaskContract,
    candidates: Iterable[ProviderCandidate],
    *,
    required_capabilities: frozenset[str],
    data_class: DataClass,
    requested_model: str | None,
    perspective_index: int = 1,
) -> ResolvedAttempt:
    if perspective_index not in {1, 2, 3}:
        raise ValueError("perspective_index must be 1, 2, or 3")
    eligible = []
    for candidate in candidates:
        if requested_model is not None and candidate.model != requested_model:
            continue
        if not required_capabilities.issubset(candidate.capabilities):
            continue
        if data_class not in candidate.allowed_data_classes:
            continue
        if candidate.requires_explicit_third_perspective and perspective_index < 3:
            continue
        if candidate.perspective_rank > perspective_index:
            continue
        eligible.append(candidate)
    if not eligible:
        raise ValueError("no provider candidate satisfies capability/data policy")
    selected = min(
        eligible,
        key=lambda item: (
            0 if item.perspective_rank == perspective_index else 1,
            item.priority,
            item.provider_id,
            item.model,
            item.adapter_version,
        ),
    )
    return ResolvedAttempt(
        provider_id=selected.provider_id,
        requested_model=requested_model,
        resolved_model=selected.model,
        provider_reported_model=None,
        adapter_version=selected.adapter_version,
        capability_receipt={
            "status": "granted",
            "contract_digest": contract.contract_digest,
            "worker_class": contract.worker_class.value,
            "required_capabilities": sorted(required_capabilities),
            "data_class": data_class.value,
        },
    )
