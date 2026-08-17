"""Independent fresh-context W2 JobGroup execution primitive."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import json
from typing import Callable, Mapping

from ..contracts import Attempt, ContextBundle, JobGroup, TaskContract, WorkerClass


@dataclass(frozen=True)
class GroupExecution:
    attempt_id: str
    status: str
    result: Mapping[str, object] | None


@dataclass(frozen=True)
class GroupMember:
    attempt_id: str
    status: str
    result: Mapping[str, object] | None
    error_class: str | None = None


@dataclass(frozen=True)
class W2GroupResult:
    group: JobGroup
    members: tuple[GroupMember, ...]
    status: str


Executor = Callable[[Attempt, ContextBundle, str], GroupExecution]


class W2GroupAdapter:
    def __init__(self, *, max_workers: int = 2) -> None:
        if max_workers != 2:
            raise ValueError("W2 requires exactly two bounded workers")
        self.max_workers = max_workers

    def execute(
        self,
        *,
        group_id: str,
        contract: TaskContract,
        context: ContextBundle,
        prompt: str,
        executor: Executor,
    ) -> W2GroupResult:
        if contract.worker_class is not WorkerClass.W2:
            raise ValueError("W2GroupAdapter requires worker class W2")
        if contract.context_digest != context.context_digest:
            raise ValueError("contract and context_digest do not match")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must be non-empty")

        attempts = tuple(
            Attempt.from_contract(
                replace(contract, attempt_id=f"{group_id}-{suffix}")
            )
            for suffix in ("a", "b")
        )
        group = JobGroup(
            group_id=group_id,
            attempts=attempts,
            independence_policy="fresh_context_no_peer_visibility",
            synthesis_policy="controller_synthesis_no_vote",
        )

        def run(attempt: Attempt) -> GroupMember:
            try:
                outcome = executor(attempt, replace(context), prompt)
                if outcome.attempt_id != attempt.attempt_id:
                    return GroupMember(
                        attempt_id=attempt.attempt_id,
                        status="unknown",
                        result=None,
                        error_class="attempt_identity_mismatch",
                    )
                return GroupMember(
                    attempt_id=attempt.attempt_id,
                    status=outcome.status,
                    result=outcome.result,
                )
            except Exception as exc:
                return GroupMember(
                    attempt_id=attempt.attempt_id,
                    status="unknown",
                    result=None,
                    error_class=type(exc).__name__,
                )

        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            futures = [pool.submit(run, item) for item in attempts]
            members = tuple(future.result() for future in futures)

        statuses = [member.status for member in members]
        if all(item == "completed" for item in statuses):
            group_status = "completed"
        elif all(item == "unknown" for item in statuses):
            group_status = "unknown"
        else:
            group_status = "partial_degraded"
        return W2GroupResult(group=group, members=members, status=group_status)

    def synthesize(self, result: W2GroupResult) -> dict[str, object]:
        """Build a controller-facing evidence projection without majority voting."""
        completed = [
            member
            for member in result.members
            if member.status == "completed" and member.result is not None
        ]
        missing = tuple(
            member.attempt_id
            for member in result.members
            if member.status != "completed" or member.result is None
        )
        canonical = tuple(
            json.dumps(member.result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            for member in completed
        )
        distinct = tuple(dict.fromkeys(canonical))

        uncertainty: list[str] = []
        for member in completed:
            values = member.result.get("uncertainty", ()) if member.result else ()
            if isinstance(values, (tuple, list)):
                uncertainty.extend(str(item) for item in values if str(item).strip())
        if missing:
            uncertainty.append("unknown_member_outcome")

        if missing:
            status = "incomplete"
        elif len(distinct) == 1:
            status = "complete_agreement"
        else:
            status = "complete_disagreement"
        return {
            "schema_version": "worker-runtime-w2-synthesis-v1",
            "group_id": result.group.group_id,
            "status": status,
            "agreement": distinct if status == "complete_agreement" else (),
            "disagreement": distinct if status == "complete_disagreement" else (),
            "alternatives": distinct,
            "uncertainty": tuple(dict.fromkeys(uncertainty)),
            "missing_evidence": missing,
            "synthesis_policy": "controller_synthesis_no_vote",
        }
