from __future__ import annotations

import hashlib
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from mini_agent.cli import main
from mini_agent.contracts import Attempt, AuthorityClass, WorkerClass
from mini_agent.ledger import Ledger
from mini_agent.state import EventType


def _digest_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _digest_json(value: dict[str, Any]) -> str:
    return _digest_bytes(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    )


def _write_w1_bundle(
    root: Path,
    *,
    prompt_file: str = "prompt.txt",
    attempt_id: str = "cli-smoke-attempt-1",
    output_schema_id: str = "json-object-v1",
) -> Path:
    prompt = b'Return exactly {"status":"ok"}.'
    (root / "prompt.txt").write_bytes(prompt)
    context = {
        "schema_version": "worker-runtime-context-v1",
        "accepted_facts": ["fixed CLI smoke"],
        "source_locators": ["prompt.txt"],
        "memory_policy": "injected_only_advisory",
        "direct_memory_search": False,
    }
    context["context_digest"] = _digest_json(context)
    contract = {
        "schema_version": "worker-runtime-contract-v1",
        "job_id": "cli-smoke",
        "attempt_id": attempt_id,
        "authority_class": "A0",
        "worker_class": "W1",
        "task_class": "bounded_review",
        "context_digest": context["context_digest"],
        "input_digest": _digest_bytes(prompt),
        "output_schema_id": output_schema_id,
        "permissions": ["read_supplied_context", "write_run_artifacts"],
        "prohibited_scope": ["authority_mutation", "sealed_access"],
        "stop_conditions": ["one_provider_response"],
    }
    contract["contract_digest"] = _digest_json(
        {key: value for key, value in contract.items() if key != "attempt_id"}
    )
    bundle = {
        "schema_version": "mini-agent-task-bundle-v1",
        "contract": contract,
        "context": context,
        "execution": {
            "kind": "W1",
            "provider_id": "test-provider",
            "endpoint_env": "RESEARCHOS_WORKER_TEST_ENDPOINT",
            "model": "test-model",
            "api_key_env": "RESEARCHOS_WORKER_TEST_API_KEY",
            "api_style": "responses",
            "timeout_seconds": 5,
            "prompt_file": prompt_file,
        },
    }
    path = root / "bundle.json"
    path.write_text(json.dumps(bundle, indent=2), encoding="utf-8")
    return path


def _write_bundle(
    root: Path,
    *,
    worker_class: str,
    input_digest: str,
    execution: dict[str, Any],
    attempt_id: str,
) -> Path:
    context = {
        "schema_version": "worker-runtime-context-v1",
        "accepted_facts": ["fixed CLI smoke"],
        "source_locators": ["bundle.json"],
        "memory_policy": "injected_only_advisory",
        "direct_memory_search": False,
    }
    context["context_digest"] = _digest_json(context)
    contract = {
        "schema_version": "worker-runtime-contract-v1",
        "job_id": f"{worker_class.lower()}-cli-smoke",
        "attempt_id": attempt_id,
        "authority_class": "A0",
        "worker_class": worker_class,
        "task_class": "bounded_review",
        "context_digest": context["context_digest"],
        "input_digest": input_digest,
        "output_schema_id": "json-object-v1",
        "permissions": ["read_supplied_context", "write_run_artifacts"],
        "prohibited_scope": ["authority_mutation", "sealed_access"],
        "stop_conditions": ["one_bounded_execution"],
    }
    contract["contract_digest"] = _digest_json(
        {key: value for key, value in contract.items() if key != "attempt_id"}
    )
    bundle = {
        "schema_version": "mini-agent-task-bundle-v1",
        "contract": contract,
        "context": context,
        "execution": execution,
    }
    path = root / "bundle.json"
    path.write_text(json.dumps(bundle, indent=2), encoding="utf-8")
    return path


class _ProviderHandler(BaseHTTPRequestHandler):
    calls = 0
    authorization = ""

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler contract
        type(self).calls += 1
        type(self).authorization = self.headers.get("Authorization", "")
        content = json.dumps(
            {
                "id": "cli-response-1",
                "model": "test-model",
                "output_text": '{"status":"ok"}',
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.fixture
def provider_endpoint() -> str:
    _ProviderHandler.calls = 0
    _ProviderHandler.authorization = ""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProviderHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/responses"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_run_w1_owns_evidence_and_redacts_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    provider_endpoint: str,
) -> None:
    bundle = _write_w1_bundle(tmp_path)
    run_dir = tmp_path / "run"
    secret = "unit-test-provider-token"
    monkeypatch.setenv("RESEARCHOS_WORKER_TEST_ENDPOINT", provider_endpoint)
    monkeypatch.setenv("RESEARCHOS_WORKER_TEST_API_KEY", secret)

    assert main(["run", "--bundle", str(bundle), "--run-dir", str(run_dir)]) == 0

    output = capsys.readouterr().out
    summary = json.loads(output)
    assert summary["status"] == "completed"
    assert summary["attempt_id"] == "cli-smoke-attempt-1"
    assert (run_dir / "ledger.sqlite3").is_file()
    assert (run_dir / "receipts" / "cli-smoke-attempt-1.json").is_file()
    assert any((run_dir / "artifacts").glob("*/*"))
    assert _ProviderHandler.calls == 1
    assert _ProviderHandler.authorization == f"Bearer {secret}"
    retained = "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in run_dir.rglob("*")
        if path.is_file() and path.suffix != ".sqlite3"
    )
    assert secret not in output
    assert secret not in retained


def test_run_rejects_digest_mismatch_before_provider_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    provider_endpoint: str,
) -> None:
    bundle = _write_w1_bundle(tmp_path)
    payload = json.loads(bundle.read_text(encoding="utf-8"))
    payload["context"]["accepted_facts"] = ["tampered after digest"]
    bundle.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("RESEARCHOS_WORKER_TEST_ENDPOINT", provider_endpoint)
    monkeypatch.setenv("RESEARCHOS_WORKER_TEST_API_KEY", "unit-test-provider-token")

    assert main(["run", "--bundle", str(bundle), "--run-dir", str(tmp_path / "run")]) == 2

    assert "context_digest mismatch" in capsys.readouterr().err
    assert _ProviderHandler.calls == 0


def test_run_rejects_prompt_path_outside_bundle_directory(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bundle_root = tmp_path / "bundle"
    bundle_root.mkdir()
    bundle = _write_w1_bundle(bundle_root, prompt_file="../outside.txt")
    (tmp_path / "outside.txt").write_text("outside", encoding="utf-8")

    assert main(["run", "--bundle", str(bundle), "--run-dir", str(tmp_path / "run")]) == 2

    assert "prompt_file must remain contained" in capsys.readouterr().err


def test_run_rejects_attempt_id_that_can_escape_receipt_directory(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bundle = _write_w1_bundle(tmp_path, attempt_id="../../outside")

    assert main(["run", "--bundle", str(bundle), "--run-dir", str(tmp_path / "run")]) == 2

    assert "contract.attempt_id must be a safe identifier" in capsys.readouterr().err
    assert not (tmp_path / "outside.json").exists()


def test_run_rejects_w2_group_id_that_can_escape_receipt_directory(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prompt = b"review"
    (tmp_path / "prompt.txt").write_bytes(prompt)
    member = {
        "provider_id": "test-provider",
        "endpoint_env": "RESEARCHOS_WORKER_TEST_ENDPOINT",
        "model": "test-model",
        "api_key_env": "RESEARCHOS_WORKER_TEST_API_KEY",
        "api_style": "responses",
        "timeout_seconds": 5,
    }
    bundle = _write_bundle(
        tmp_path,
        worker_class="W2",
        input_digest=_digest_bytes(prompt),
        attempt_id="safe-base-attempt",
        execution={
            "kind": "W2",
            "group_id": "../../outside",
            "prompt_file": "prompt.txt",
            "members": [member, member],
        },
    )

    assert main(["run", "--bundle", str(bundle), "--run-dir", str(tmp_path / "run")]) == 2

    assert "execution.group_id must be a safe identifier" in capsys.readouterr().err
    assert not (tmp_path / "outside-a.json").exists()


def test_run_w1_unknown_materializes_receipt_and_cannot_resubmit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bundle = _write_w1_bundle(tmp_path)
    run_dir = tmp_path / "run"
    monkeypatch.setenv(
        "RESEARCHOS_WORKER_TEST_ENDPOINT",
        "http://127.0.0.1:1/responses",
    )
    monkeypatch.setenv("RESEARCHOS_WORKER_TEST_API_KEY", "unit-test-provider-token")

    assert main(["run", "--bundle", str(bundle), "--run-dir", str(run_dir)]) == 1
    capsys.readouterr()
    receipt = json.loads(
        (run_dir / "receipts" / "cli-smoke-attempt-1.json").read_text(encoding="utf-8")
    )
    assert receipt["terminal_state"] == "unknown"
    with Ledger(run_dir / "ledger.sqlite3") as ledger:
        before = tuple(ledger.events())

    assert main(["run", "--bundle", str(bundle), "--run-dir", str(run_dir)]) == 1
    capsys.readouterr()
    with Ledger(run_dir / "ledger.sqlite3") as ledger:
        after = tuple(ledger.events())
    assert after == before
    assert [event["event_type"] for event in after].count("submission_started") == 1


def test_run_enforces_independent_code_review_schema_before_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    provider_endpoint: str,
) -> None:
    bundle = _write_w1_bundle(
        tmp_path,
        output_schema_id="independent-code-review-v1",
    )
    run_dir = tmp_path / "run"
    monkeypatch.setenv("RESEARCHOS_WORKER_TEST_ENDPOINT", provider_endpoint)
    monkeypatch.setenv("RESEARCHOS_WORKER_TEST_API_KEY", "unit-test-provider-token")

    assert main(["run", "--bundle", str(bundle), "--run-dir", str(run_dir)]) == 1

    assert "OutputValidationError" in capsys.readouterr().err
    receipt = json.loads(
        (run_dir / "receipts" / "cli-smoke-attempt-1.json").read_text(encoding="utf-8")
    )
    assert receipt["terminal_state"] == "failed"
    assert receipt["validation"] == "failed"
    assert not list((run_dir / "artifacts").glob("*/*"))


def test_status_is_read_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run_dir = tmp_path / "run"
    digest = "a" * 64
    attempt = Attempt(
        job_id="status-job",
        attempt_id="status-attempt",
        contract_digest=digest,
        context_digest="b" * 64,
        input_digest="c" * 64,
        authority_class=AuthorityClass.A0,
        worker_class=WorkerClass.W1,
    )
    with Ledger(run_dir / "ledger.sqlite3") as ledger:
        ledger.create_attempt(attempt)
        before = len(ledger.events())

    assert main(["status", "--run-dir", str(run_dir), "--attempt-id", attempt.attempt_id]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["state"] == "created"
    with Ledger(run_dir / "ledger.sqlite3") as ledger:
        assert len(ledger.events()) == before


def test_status_does_not_create_a_missing_ledger(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir = tmp_path / "missing-run"

    assert main(["status", "--run-dir", str(run_dir), "--attempt-id", "absent"]) == 1

    capsys.readouterr()
    assert not (run_dir / "ledger.sqlite3").exists()


def test_reconcile_is_one_shot_and_never_resubmits(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir = tmp_path / "run"
    attempt = Attempt(
        job_id="reconcile-job",
        attempt_id="reconcile-attempt",
        contract_digest="a" * 64,
        context_digest="b" * 64,
        input_digest="c" * 64,
        authority_class=AuthorityClass.A0,
        worker_class=WorkerClass.W1,
    )
    with Ledger(run_dir / "ledger.sqlite3") as ledger:
        ledger.create_attempt(attempt)
        ledger.append_event(attempt.attempt_id, EventType.DISPATCH_INTENT_RECORDED)
        ledger.append_event(attempt.attempt_id, EventType.SUBMISSION_STARTED)

    assert main(["reconcile", "--run-dir", str(run_dir)]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["reconciled_attempts"] == [attempt.attempt_id]
    assert main(["reconcile", "--run-dir", str(run_dir)]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["reconciled_attempts"] == []
    with Ledger(run_dir / "ledger.sqlite3") as ledger:
        assert ledger.get_attempt(attempt.attempt_id).state.value == "unknown"
        event_types = [event["event_type"] for event in ledger.events()]
    assert event_types.count("dispatch_intent_recorded") == 1
    assert event_types.count("attempt_unknown") == 1


def test_reconcile_does_not_create_a_missing_ledger(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir = tmp_path / "missing-run"

    assert main(["reconcile", "--run-dir", str(run_dir)]) == 1

    capsys.readouterr()
    assert not (run_dir / "ledger.sqlite3").exists()


def test_run_w2_dispatches_exactly_two_independent_members(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    provider_endpoint: str,
) -> None:
    prompt = b"Return one independent JSON review."
    (tmp_path / "prompt.txt").write_bytes(prompt)
    members = [
        {
            "provider_id": f"test-provider-{suffix}",
            "endpoint_env": f"RESEARCHOS_WORKER_TEST_ENDPOINT_{suffix}",
            "model": f"test-model-{suffix}",
            "api_key_env": f"RESEARCHOS_WORKER_TEST_API_KEY_{suffix}",
            "api_style": "responses",
            "timeout_seconds": 5,
        }
        for suffix in ("A", "B")
    ]
    bundle = _write_bundle(
        tmp_path,
        worker_class="W2",
        input_digest=_digest_bytes(prompt),
        attempt_id="w2-base-attempt",
        execution={
            "kind": "W2",
            "group_id": "two-view-review",
            "prompt_file": "prompt.txt",
            "members": members,
        },
    )
    for suffix in ("A", "B"):
        monkeypatch.setenv(f"RESEARCHOS_WORKER_TEST_ENDPOINT_{suffix}", provider_endpoint)
        monkeypatch.setenv(
            f"RESEARCHOS_WORKER_TEST_API_KEY_{suffix}",
            f"unit-test-token-{suffix}",
        )
    run_dir = tmp_path / "run"

    assert main(["run", "--bundle", str(bundle), "--run-dir", str(run_dir)]) == 0

    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "complete_agreement"
    assert summary["worker_class"] == "W2"
    assert summary["member_attempts"] == ["two-view-review-a", "two-view-review-b"]
    assert _ProviderHandler.calls == 2
    assert len(list((run_dir / "receipts").glob("two-view-review-*.json"))) == 2
    with Ledger(run_dir / "ledger.sqlite3") as ledger:
        attempts = tuple(ledger.iter_attempts())
    assert {item.attempt_id for item in attempts} == {
        "w2-base-attempt",
        "two-view-review-a",
        "two-view-review-b",
    }
    assert all(item.state.value == "completed" for item in attempts)
    assert (run_dir / "receipts" / "w2-base-attempt.json").is_file()


def test_run_w2_rejects_any_member_count_other_than_two(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prompt = b"review"
    (tmp_path / "prompt.txt").write_bytes(prompt)
    bundle = _write_bundle(
        tmp_path,
        worker_class="W2",
        input_digest=_digest_bytes(prompt),
        attempt_id="w2-invalid-base",
        execution={
            "kind": "W2",
            "group_id": "invalid-group",
            "prompt_file": "prompt.txt",
            "members": [
                {
                    "provider_id": "only-one",
                    "endpoint_env": "RESEARCHOS_WORKER_ONLY_ENDPOINT",
                    "model": "one-model",
                    "api_key_env": "RESEARCHOS_WORKER_ONLY_API_KEY",
                    "api_style": "responses",
                    "timeout_seconds": 5,
                }
            ],
        },
    )

    assert main(["run", "--bundle", str(bundle), "--run-dir", str(tmp_path / "run")]) == 2
    assert "exactly two members" in capsys.readouterr().err


def test_run_w3_uses_contained_workspace_and_allowlisted_executable(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir = tmp_path / "run"
    workspace = run_dir / "workspaces" / "w3-review"
    workspace.mkdir(parents=True)
    execution = {
        "kind": "W3",
        "workspace": "workspaces/w3-review",
        "argv": [
            sys.executable,
            "-c",
            "from pathlib import Path; Path('result.json').write_text('{\"status\":\"ok\"}')",
        ],
        "executable_allowlist": [Path(sys.executable).name],
        "timeout_seconds": 10,
        "artifact_paths": ["result.json"],
        "environment_env": {},
    }
    bundle = _write_bundle(
        tmp_path,
        worker_class="W3",
        input_digest=_digest_json(execution),
        attempt_id="w3-attempt-1",
        execution=execution,
    )

    assert main(["run", "--bundle", str(bundle), "--run-dir", str(run_dir)]) == 0

    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "completed"
    assert summary["worker_class"] == "W3"
    assert summary["artifact_digests"]["result.json"] == _digest_bytes(
        b'{"status":"ok"}'
    )
    assert (run_dir / "receipts" / "w3-attempt-1.json").is_file()


def test_run_w3_rejects_workspace_escape(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run_dir = tmp_path / "run"
    outside = tmp_path / "outside"
    outside.mkdir()
    execution = {
        "kind": "W3",
        "workspace": "../outside",
        "argv": [sys.executable, "-c", "print('no')"],
        "executable_allowlist": [Path(sys.executable).name],
        "timeout_seconds": 10,
        "artifact_paths": [],
        "environment_env": {},
    }
    bundle = _write_bundle(
        tmp_path,
        worker_class="W3",
        input_digest=_digest_json(execution),
        attempt_id="w3-escape-attempt",
        execution=execution,
    )

    assert main(["run", "--bundle", str(bundle), "--run-dir", str(run_dir)]) == 2
    assert "workspace must remain contained" in capsys.readouterr().err
