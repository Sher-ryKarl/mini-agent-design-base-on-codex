"""SQLite-backed canonical event ledger for Worker Runtime execution state."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping

from .contracts import Attempt, AttemptState, AuthorityClass, WorkerClass
from .state import EventType, apply_event


SCHEMA_VERSION = "worker-runtime-ledger-v1"


def _canonical_json(payload: Mapping[str, object]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _attempt_payload(attempt: Attempt) -> dict[str, object]:
    return {
        "job_id": attempt.job_id,
        "attempt_id": attempt.attempt_id,
        "contract_digest": attempt.contract_digest,
        "context_digest": attempt.context_digest,
        "input_digest": attempt.input_digest,
        "authority_class": attempt.authority_class.value,
        "worker_class": attempt.worker_class.value,
        "state": attempt.state.value,
        "dispatch_intent_committed": attempt.dispatch_intent_committed,
        "artifact_digest": attempt.artifact_digest,
        "observed_outcome": attempt.observed_outcome,
    }


def _attempt_from_payload(payload: Mapping[str, object]) -> Attempt:
    return Attempt(
        job_id=str(payload["job_id"]),
        attempt_id=str(payload["attempt_id"]),
        contract_digest=str(payload["contract_digest"]),
        context_digest=str(payload["context_digest"]),
        input_digest=str(payload["input_digest"]),
        authority_class=AuthorityClass(str(payload["authority_class"])),
        worker_class=WorkerClass(str(payload["worker_class"])),
        state=AttemptState(str(payload.get("state", AttemptState.CREATED.value))),
        dispatch_intent_committed=bool(payload.get("dispatch_intent_committed", False)),
        artifact_digest=(
            str(payload["artifact_digest"])
            if payload.get("artifact_digest") is not None
            else None
        ),
        observed_outcome=(
            str(payload["observed_outcome"])
            if payload.get("observed_outcome") is not None
            else None
        ),
    )


class Ledger:
    """Canonical append-only event ledger with a transactional projection."""

    def __init__(self, path: str | Path, *, read_only: bool = False):
        self.path = Path(path)
        if read_only:
            if not self.path.is_file():
                raise FileNotFoundError(self.path)
            uri = self.path.resolve().as_uri() + "?mode=ro"
            self._connection = sqlite3.connect(uri, uri=True)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._connection = sqlite3.connect(self.path)
        self._connection.row_factory = sqlite3.Row
        if not read_only:
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._connection.execute("PRAGMA synchronous=FULL")
            self._connection.execute("PRAGMA foreign_keys=ON")
            self._create_schema()

    def __enter__(self) -> "Ledger":
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def close(self) -> None:
        self._connection.close()

    def _create_schema(self) -> None:
        with self._connection:
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS ledger_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    job_id TEXT NOT NULL,
                    attempt_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    payload_digest TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS attempts (
                    attempt_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    last_sequence INTEGER NOT NULL
                );
                """
            )
            self._connection.execute(
                "INSERT OR REPLACE INTO ledger_meta(key, value) VALUES('schema_version', ?)",
                (SCHEMA_VERSION,),
            )

    def _insert_event(
        self,
        *,
        job_id: str,
        attempt_id: str,
        event_type: EventType,
        payload: Mapping[str, object],
    ) -> int:
        payload_json = _canonical_json(payload)
        cursor = self._connection.execute(
            """
            INSERT INTO events(
                event_id, job_id, attempt_id, event_type,
                payload_json, payload_digest, recorded_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid.uuid4()),
                job_id,
                attempt_id,
                event_type.value,
                payload_json,
                _sha256_text(payload_json),
                _utc_now(),
            ),
        )
        return int(cursor.lastrowid)

    def create_attempt(self, attempt: Attempt) -> int:
        payload = _attempt_payload(attempt)
        with self._connection:
            if self._connection.execute(
                "SELECT 1 FROM attempts WHERE attempt_id = ?", (attempt.attempt_id,)
            ).fetchone():
                raise ValueError(f"attempt_id already exists: {attempt.attempt_id}")
            sequence = self._insert_event(
                job_id=attempt.job_id,
                attempt_id=attempt.attempt_id,
                event_type=EventType.ATTEMPT_CREATED,
                payload=payload,
            )
            self._connection.execute(
                "INSERT INTO attempts(attempt_id, job_id, payload_json, last_sequence) VALUES(?, ?, ?, ?)",
                (attempt.attempt_id, attempt.job_id, _canonical_json(payload), sequence),
            )
        return sequence

    def get_attempt(self, attempt_id: str) -> Attempt:
        row = self._connection.execute(
            "SELECT payload_json FROM attempts WHERE attempt_id = ?", (attempt_id,)
        ).fetchone()
        if row is None:
            raise KeyError(attempt_id)
        return _attempt_from_payload(json.loads(row["payload_json"]))

    def append_event(
        self,
        attempt_id: str,
        event_type: EventType,
        payload: Mapping[str, object] | None = None,
    ) -> int:
        payload = dict(payload or {})
        with self._connection:
            current = self.get_attempt(attempt_id)
            updated = apply_event(current, event_type, payload)
            sequence = self._insert_event(
                job_id=current.job_id,
                attempt_id=attempt_id,
                event_type=event_type,
                payload=payload,
            )
            self._connection.execute(
                "UPDATE attempts SET payload_json = ?, last_sequence = ? WHERE attempt_id = ?",
                (_canonical_json(_attempt_payload(updated)), sequence, attempt_id),
            )
        return sequence

    def events(self) -> tuple[dict[str, object], ...]:
        rows = self._connection.execute(
            """
            SELECT sequence, event_id, job_id, attempt_id, event_type,
                   payload_json, payload_digest, recorded_at
            FROM events ORDER BY sequence
            """
        ).fetchall()
        return tuple(
            {
                "sequence": int(row["sequence"]),
                "event_id": row["event_id"],
                "job_id": row["job_id"],
                "attempt_id": row["attempt_id"],
                "event_type": row["event_type"],
                "payload": json.loads(row["payload_json"]),
                "payload_digest": row["payload_digest"],
                "recorded_at": row["recorded_at"],
            }
            for row in rows
        )

    def export_jsonl(self, path: str | Path) -> Path:
        destination = Path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        content = "".join(
            json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
            for event in self.events()
        )
        destination.write_text(content, encoding="utf-8", newline="\n")
        return destination

    def rebuild_projection(self) -> dict[str, Attempt]:
        projected: dict[str, Attempt] = {}
        last_sequence: dict[str, int] = {}
        for event in self.events():
            attempt_id = str(event["attempt_id"])
            event_type = EventType(str(event["event_type"]))
            payload = event["payload"]
            if not isinstance(payload, Mapping):
                raise ValueError("event payload must be a mapping")
            if event_type is EventType.ATTEMPT_CREATED:
                if attempt_id in projected:
                    raise ValueError(f"duplicate ATTEMPT_CREATED for {attempt_id}")
                projected[attempt_id] = _attempt_from_payload(payload)
            else:
                if attempt_id not in projected:
                    raise ValueError(f"event precedes ATTEMPT_CREATED for {attempt_id}")
                projected[attempt_id] = apply_event(projected[attempt_id], event_type, payload)
            last_sequence[attempt_id] = int(event["sequence"])

        with self._connection:
            self._connection.execute("DELETE FROM attempts")
            for attempt_id, item in projected.items():
                self._connection.execute(
                    "INSERT INTO attempts(attempt_id, job_id, payload_json, last_sequence) VALUES(?, ?, ?, ?)",
                    (
                        attempt_id,
                        item.job_id,
                        _canonical_json(_attempt_payload(item)),
                        last_sequence[attempt_id],
                    ),
                )
        return projected

    def reconcile_interrupted(self) -> tuple[str, ...]:
        rows = self._connection.execute(
            "SELECT attempt_id, payload_json FROM attempts ORDER BY attempt_id"
        ).fetchall()
        reconciled: list[str] = []
        for row in rows:
            current = _attempt_from_payload(json.loads(row["payload_json"]))
            if current.dispatch_intent_committed and current.state in {
                AttemptState.CREATED,
                AttemptState.SUBMITTING,
                AttemptState.SUBMITTED,
                AttemptState.RUNNING,
            }:
                self.append_event(current.attempt_id, EventType.ATTEMPT_UNKNOWN)
                reconciled.append(current.attempt_id)
        return tuple(reconciled)

    def event_sequence_range(self, attempt_id: str) -> tuple[int, int]:
        row = self._connection.execute(
            "SELECT MIN(sequence) AS first, MAX(sequence) AS last FROM events WHERE attempt_id = ?",
            (attempt_id,),
        ).fetchone()
        if row is None or row["first"] is None or row["last"] is None:
            raise KeyError(attempt_id)
        return int(row["first"]), int(row["last"])

    def iter_attempts(self) -> Iterable[Attempt]:
        rows = self._connection.execute(
            "SELECT payload_json FROM attempts ORDER BY attempt_id"
        ).fetchall()
        return tuple(_attempt_from_payload(json.loads(row["payload_json"])) for row in rows)
