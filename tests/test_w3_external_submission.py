import sys
from pathlib import Path

from mini_agent.adapters.w3_cli import CommandSpec, W3Adapter
from mini_agent.contracts import Attempt, AuthorityClass, TaskContract, WorkerClass
from mini_agent.ledger import Ledger
from mini_agent.store import ArtifactStore


def test_external_submission_timeout_is_unknown_without_retry(tmp_path: Path) -> None:
    workspace = tmp_path / "job"
    workspace.mkdir()
    spec = CommandSpec(
        argv=(
            sys.executable,
            "-c",
            "from pathlib import Path; import time; "
            "Path('invocations.txt').write_text('1'); time.sleep(5)",
        ),
        executable_allowlist=(Path(sys.executable).name,),
        timeout_seconds=0.05,
        artifact_paths=("job_id.txt", "submission.accepted.json"),
        completion_semantics="external_submission",
    )
    contract = TaskContract(
        schema_version="worker-runtime-contract-v1",
        job_id="job-w3",
        attempt_id="attempt-w3",
        authority_class=AuthorityClass.A0,
        worker_class=WorkerClass.W3,
        task_class="bounded_cli",
        contract_digest="a" * 64,
        context_digest="b" * 64,
        input_digest="c" * 64,
        output_schema_id="artifact-v1",
        permissions=("workspace:write",),
        prohibited_scope=("authority_mutation", "sealed_data"),
        stop_conditions=("bounded_timeout",),
    )
    ledger = Ledger(tmp_path / "ledger.sqlite")
    try:
        result = W3Adapter().submit(
            ledger=ledger,
            artifact_store=ArtifactStore(tmp_path / "artifacts"),
            receipt_path=tmp_path / "receipt.json",
            attempt=Attempt.from_contract(contract),
            workspace=workspace,
            command_spec=spec,
        )
        attempt = ledger.get_attempt("attempt-w3")
        event_types = [event["event_type"] for event in ledger.events()]
    finally:
        ledger.close()

    assert result.status == "submission_unknown"
    assert (workspace / "invocations.txt").read_text() == "1"
    assert attempt.state.value == "unknown"
    assert attempt.terminal_for_automation is True
    assert "submission_accepted" not in event_types
    assert event_types[-1] == "attempt_unknown"
