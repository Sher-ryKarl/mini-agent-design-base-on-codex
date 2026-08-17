"""One-shot bounded API execution for W1 workers."""

from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from ..contracts import Attempt, ContextBundle, WorkerClass
from ..ledger import Ledger
from ..state import EventType
from ..store import ArtifactRecord, ArtifactStore, materialize_receipt
from .openai_compatible import (
    OutputValidationError,
    extract_response_text,
    parse_structured_result,
)


Transport = Callable[[bytes, dict[str, str], int], Mapping[str, Any]]
ResultValidator = Callable[[Mapping[str, Any]], None]


@dataclass(frozen=True)
class W1Execution:
    structured_result: dict[str, Any]
    provider_id: str
    model: str
    provider_reported_model: str | None
    response_id: str | None
    provider_status: str | None


@dataclass(frozen=True)
class W1Submission:
    execution: W1Execution
    artifact: ArtifactRecord
    receipt: dict[str, object]


class W1Adapter:
    def __init__(
        self,
        *,
        provider_id: str,
        endpoint: str,
        model: str,
        timeout_seconds: int,
        api_key_env: str | None = None,
        api_style: str = "responses",
        adapter_version: str = "worker-runtime-w1-v1",
        execution_worker_class: WorkerClass = WorkerClass.W1,
    ) -> None:
        if not provider_id.strip() or not endpoint.strip() or not model.strip():
            raise ValueError("provider_id, endpoint, and model must be non-empty")
        if not 1 <= timeout_seconds <= 1800:
            raise ValueError("timeout_seconds must be between 1 and 1800")
        if api_style not in {"responses", "chat_completions"}:
            raise ValueError("api_style must be responses or chat_completions")
        self.provider_id = provider_id
        self.endpoint = endpoint
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.api_key_env = api_key_env
        self.api_style = api_style
        self.adapter_version = adapter_version
        self.execution_worker_class = execution_worker_class

    def _request(
        self,
        body: bytes,
        headers: dict[str, str],
        timeout_seconds: int,
    ) -> Mapping[str, Any]:
        request = urllib.request.Request(
            self.endpoint,
            data=body,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(f"provider HTTP {exc.code}: {detail}") from exc
        if not isinstance(payload, Mapping):
            raise ValueError("provider response must be an object")
        return payload

    def _validate_inputs(
        self,
        *,
        attempt: Attempt,
        context: ContextBundle,
        prompt: str,
    ) -> None:
        if attempt.worker_class is not self.execution_worker_class:
            raise ValueError(
                f"adapter requires worker class {self.execution_worker_class.value}"
            )
        if attempt.context_digest != context.context_digest:
            raise ValueError("attempt and context_digest do not match")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must be non-empty")

    def _request_parts(self, prompt: str) -> tuple[bytes, dict[str, str]]:

        payload = (
            {
                "model": self.model,
                "messages": [{"role": "user", "content": prompt}],
            }
            if self.api_style == "chat_completions"
            else {"model": self.model, "input": prompt}
        )
        body = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        # OpenCode's edge firewall may reject urllib's default Python user agent.
        # Scope this compatibility header to OpenCode so other providers retain
        # their existing request fingerprint.
        if self.provider_id.lower().startswith("opencode"):
            headers["User-Agent"] = (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            )
        if self.api_key_env:
            api_key = os.environ.get(self.api_key_env)
            if not api_key:
                raise ValueError(f"missing API key environment variable: {self.api_key_env}")
            headers["Authorization"] = f"Bearer {api_key}"
        return body, headers

    def _parse_execution(self, payload: Mapping[str, Any]) -> W1Execution:
        result = parse_structured_result(payload)
        reported_model = payload.get("model")
        return W1Execution(
            structured_result=result,
            provider_id=self.provider_id,
            model=self.model,
            provider_reported_model=reported_model if isinstance(reported_model, str) else None,
            response_id=payload.get("id") if isinstance(payload.get("id"), str) else None,
            provider_status=payload.get("status") if isinstance(payload.get("status"), str) else None,
        )

    def submit(
        self,
        *,
        ledger: Ledger,
        artifact_store: ArtifactStore,
        receipt_path: str | Path,
        attempt: Attempt,
        context: ContextBundle,
        prompt: str,
        transport: Transport | None = None,
        result_validator: ResultValidator | None = None,
    ) -> W1Submission:
        """Execute once behind the durable dispatch-intent barrier."""
        self._validate_inputs(attempt=attempt, context=context, prompt=prompt)
        ledger.create_attempt(attempt)
        ledger.append_event(attempt.attempt_id, EventType.DISPATCH_INTENT_RECORDED)
        ledger.append_event(attempt.attempt_id, EventType.SUBMISSION_STARTED)
        body, headers = self._request_parts(prompt)

        try:
            payload = (transport or self._request)(body, headers, self.timeout_seconds)
        except Exception:
            ledger.append_event(attempt.attempt_id, EventType.ATTEMPT_UNKNOWN)
            try:
                materialize_receipt(
                    ledger,
                    attempt.attempt_id,
                    receipt_path,
                    metadata={
                        "execution_kind": "external_api",
                        "validation": "unknown",
                        "provider_id": self.provider_id,
                        "requested_model": self.model,
                        "resolved_model": self.model,
                        "provider_reported_model": None,
                        "adapter_version": self.adapter_version,
                        "api_style": self.api_style,
                        "worker_class": attempt.worker_class.value,
                    },
                )
            except Exception:
                ledger.append_event(
                    attempt.attempt_id,
                    EventType.RECEIPT_MATERIALIZATION_FAILURE,
                )
            raise
        if not isinstance(payload, Mapping):
            ledger.append_event(attempt.attempt_id, EventType.ATTEMPT_FAILED)
            raise ValueError("provider response must be an object")
        try:
            execution = self._parse_execution(payload)
            if result_validator is not None:
                result_validator(execution.structured_result)
        except OutputValidationError as exc:
            ledger.append_event(attempt.attempt_id, EventType.ATTEMPT_FAILED)
            try:
                response_text = extract_response_text(payload)
            except OutputValidationError:
                response_text = None
            provider_reported_model = payload.get("model")
            materialize_receipt(
                ledger,
                attempt.attempt_id,
                receipt_path,
                metadata={
                    "execution_kind": "external_api",
                    "validation": "failed",
                    "validation_error": str(exc),
                    "response_text_length": len(response_text) if response_text is not None else None,
                    "response_text_sha256": (
                        hashlib.sha256(response_text.encode("utf-8")).hexdigest()
                        if response_text is not None
                        else None
                    ),
                    "provider_id": self.provider_id,
                    "requested_model": self.model,
                    "resolved_model": self.model,
                    "provider_reported_model": (
                        provider_reported_model
                        if isinstance(provider_reported_model, str)
                        else None
                    ),
                    "adapter_version": self.adapter_version,
                    "api_style": self.api_style,
                    "worker_class": attempt.worker_class.value,
                },
            )
            raise

        serialized = json.dumps(
            execution.structured_result,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        try:
            artifact = artifact_store.commit_bytes(serialized)
        except Exception:
            ledger.append_event(attempt.attempt_id, EventType.ATTEMPT_FAILED)
            raise
        ledger.append_event(
            attempt.attempt_id,
            EventType.ARTIFACT_COMMITTED,
            {"artifact_digest": artifact.digest},
        )
        ledger.append_event(attempt.attempt_id, EventType.ATTEMPT_COMPLETED)
        receipt = materialize_receipt(
            ledger,
            attempt.attempt_id,
            receipt_path,
            metadata={
                "execution_kind": "external_api",
                "validation": "passed",
                "provider_id": self.provider_id,
                "requested_model": self.model,
                "resolved_model": self.model,
                "provider_reported_model": execution.provider_reported_model,
                "adapter_version": self.adapter_version,
                "api_style": self.api_style,
                "worker_class": attempt.worker_class.value,
            },
        )
        return W1Submission(execution=execution, artifact=artifact, receipt=receipt)
