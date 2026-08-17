"""Durable content-addressed artifacts and receipt materialization."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Mapping

from .contracts import AttemptState

if TYPE_CHECKING:
    from .ledger import Ledger


@dataclass(frozen=True)
class ArtifactRecord:
    digest: str
    path: Path
    size_bytes: int


def _write_bytes_atomic(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
        temporary = Path(handle.name)
    os.replace(temporary, path)


class ArtifactStore:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def commit_bytes(self, content: bytes) -> ArtifactRecord:
        digest = hashlib.sha256(content).hexdigest()
        destination = self.root / digest[:2] / digest
        if not destination.exists():
            _write_bytes_atomic(destination, content)
        if hashlib.sha256(destination.read_bytes()).hexdigest() != digest:
            raise OSError("durable artifact digest verification failed")
        return ArtifactRecord(digest=digest, path=destination, size_bytes=len(content))


def materialize_receipt(
    ledger: "Ledger",
    attempt_id: str,
    path: str | Path,
    metadata: Mapping[str, object] | None = None,
) -> dict[str, object]:
    attempt = ledger.get_attempt(attempt_id)
    if attempt.state not in {
        AttemptState.COMPLETED,
        AttemptState.FAILED,
        AttemptState.UNKNOWN,
        AttemptState.CANCELLED,
    }:
        raise ValueError("receipt requires a terminal-for-automation attempt")
    first, last = ledger.event_sequence_range(attempt_id)
    payload: dict[str, object] = {
        "schema_version": "worker-runtime-receipt-v1",
        "job_id": attempt.job_id,
        "attempt_id": attempt.attempt_id,
        "terminal_state": attempt.state.value,
        "event_sequence_start": first,
        "event_sequence_end": last,
        "artifact_digest": attempt.artifact_digest,
        "execution_kind": "independent_worker_runtime",
        "validation": "not_applicable",
    }
    for key, value in (metadata or {}).items():
        if key in {"authorization", "api_key", "access_token", "secret"}:
            raise ValueError("receipt metadata cannot contain credentials")
        payload[key] = value
    serialized_text = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)
    lowered = serialized_text.lower()
    if "authorization:" in lowered or "bearer " in lowered or "sk-" in lowered:
        raise ValueError("receipt metadata cannot contain credential-bearing material")
    serialized = (
        serialized_text + "\n"
    ).encode("utf-8")
    _write_bytes_atomic(Path(path), serialized)
    return payload
