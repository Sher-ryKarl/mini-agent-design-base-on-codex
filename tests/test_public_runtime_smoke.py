from __future__ import annotations

import hashlib
import json
from pathlib import Path

from mini_agent.adapters.w1_api import W1Adapter
from mini_agent.contracts import Attempt, AuthorityClass, ContextBundle, WorkerClass
from mini_agent.ledger import Ledger
from mini_agent.store import ArtifactStore


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def test_public_runtime_smoke_is_credential_free(tmp_path: Path) -> None:
    attempt = Attempt(
        job_id="public-smoke",
        attempt_id="public-smoke-attempt-1",
        contract_digest=_digest("contract"),
        context_digest=_digest("context"),
        input_digest=_digest("input"),
        authority_class=AuthorityClass.A0,
        worker_class=WorkerClass.W1,
    )
    context = ContextBundle(
        schema_version="worker-runtime-context-v1",
        context_digest=attempt.context_digest,
        accepted_facts=("fixed public smoke",),
        source_locators=("examples/public_smoke/fixed_prompt.txt",),
        memory_policy="injected_only_advisory",
        direct_memory_search=False,
    )

    def mock_transport(body: bytes, headers: dict[str, str], timeout_seconds: int):
        assert "Authorization" not in headers
        assert json.loads(body.decode("utf-8"))["model"] == "mock-model"
        return {"id": "public-1", "model": "mock-model", "output_text": '{"status":"ok"}'}

    adapter = W1Adapter(
        provider_id="mock-provider",
        endpoint="https://example.invalid/responses",
        model="mock-model",
        timeout_seconds=5,
    )
    with Ledger(tmp_path / "ledger.sqlite3") as ledger:
        result = adapter.submit(
            ledger=ledger,
            artifact_store=ArtifactStore(tmp_path / "artifacts"),
            receipt_path=tmp_path / "receipt.json",
            attempt=attempt,
            context=context,
            prompt='Return exactly one JSON object: {"status":"ok"}.',
            transport=mock_transport,
        )

        assert result.receipt["validation"] == "passed"
        assert ledger.get_attempt(attempt.attempt_id).state.value == "completed"
