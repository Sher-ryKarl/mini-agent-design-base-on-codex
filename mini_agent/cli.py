"""Bounded controller-facing CLI for the independent Worker Runtime."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse

from .adapters.openai_compatible import OutputValidationError
from .adapters.w1_api import W1Adapter
from .adapters.w2_group import GroupExecution, W2GroupAdapter
from .adapters.w3_cli import CommandSpec, W3Adapter
from .contracts import (
    Attempt,
    AuthorityClass,
    ContextBundle,
    TaskContract,
    WorkerClass,
)
from .ledger import Ledger
from .reconcile import reconcile_once, status
from .state import EventType
from .store import ArtifactStore, materialize_receipt


TASK_BUNDLE_SCHEMA = "mini-agent-task-bundle-v1"
_ENV_NAME = re.compile(r"^(?:RESEARCHOS_WORKER|MINI_AGENT)_[A-Z0-9_]+$")
_SAFE_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CONTRACT_FIELDS = frozenset(
    {
        "schema_version",
        "job_id",
        "attempt_id",
        "authority_class",
        "worker_class",
        "task_class",
        "contract_digest",
        "context_digest",
        "input_digest",
        "output_schema_id",
        "permissions",
        "prohibited_scope",
        "stop_conditions",
    }
)
_CONTEXT_FIELDS = frozenset(
    {
        "schema_version",
        "context_digest",
        "accepted_facts",
        "source_locators",
        "memory_policy",
        "direct_memory_search",
    }
)
_W1_FIELDS = frozenset(
    {
        "kind",
        "provider_id",
        "endpoint_env",
        "model",
        "api_key_env",
        "api_style",
        "timeout_seconds",
        "prompt_file",
    }
)
_W2_FIELDS = frozenset({"kind", "group_id", "prompt_file", "members"})
_W2_MEMBER_FIELDS = frozenset(
    {
        "provider_id",
        "endpoint_env",
        "model",
        "api_key_env",
        "api_style",
        "timeout_seconds",
    }
)
_W3_FIELDS = frozenset(
    {
        "kind",
        "workspace",
        "argv",
        "executable_allowlist",
        "timeout_seconds",
        "artifact_paths",
        "environment_env",
    }
)
_W3_OPTIONAL_FIELDS = frozenset({"completion_semantics"})


class BundleValidationError(ValueError):
    """A Task Bundle violates the versioned controller contract."""


def _canonical_digest(value: Mapping[str, Any]) -> str:
    serialized = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def _require_object(value: object, field_name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise BundleValidationError(f"{field_name} must be an object")
    return value


def _require_exact_fields(
    value: Mapping[str, Any],
    expected: frozenset[str],
    field_name: str,
) -> None:
    actual = frozenset(value)
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    if missing:
        raise BundleValidationError(f"{field_name} missing fields: {', '.join(missing)}")
    if extra:
        raise BundleValidationError(f"{field_name} has unsupported fields: {', '.join(extra)}")


def _require_fields_with_optional(
    value: Mapping[str, Any],
    required: frozenset[str],
    optional: frozenset[str],
    field_name: str,
) -> None:
    actual = frozenset(value)
    missing = sorted(required - actual)
    extra = sorted(actual - required - optional)
    if missing:
        raise BundleValidationError(f"{field_name} missing fields: {', '.join(missing)}")
    if extra:
        raise BundleValidationError(f"{field_name} has unsupported fields: {', '.join(extra)}")


def _require_text(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BundleValidationError(f"{field_name} must be a non-empty string")
    return value


def _require_string_tuple(value: object, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise BundleValidationError(f"{field_name} must be a non-empty array")
    result = tuple(_require_text(item, field_name) for item in value)
    return result


def _require_env_name(value: object, field_name: str) -> str:
    name = _require_text(value, field_name)
    if not _ENV_NAME.fullmatch(name):
        raise BundleValidationError(
            f"{field_name} must name a project-scoped environment variable"
        )
    return name


def _require_safe_identifier(value: object, field_name: str) -> str:
    identifier = _require_text(value, field_name)
    if not _SAFE_IDENTIFIER.fullmatch(identifier):
        raise BundleValidationError(f"{field_name} must be a safe identifier")
    return identifier


def _contained_file(root: Path, value: object, field_name: str) -> Path:
    relative = _require_text(value, field_name)
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise BundleValidationError(f"{field_name} must remain contained") from exc
    if not candidate.is_file():
        raise BundleValidationError(f"{field_name} must identify an existing file")
    return candidate


def _contained_directory(root: Path, value: object, field_name: str) -> Path:
    relative = _require_text(value, field_name)
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise BundleValidationError(f"{field_name} must remain contained") from exc
    if not candidate.is_dir():
        raise BundleValidationError(f"{field_name} must identify an existing directory")
    return candidate


def _parse_contract(raw: object) -> TaskContract:
    value = _require_object(raw, "contract")
    _require_exact_fields(value, _CONTRACT_FIELDS, "contract")
    expected_digest = _canonical_digest(
        {
            key: item
            for key, item in value.items()
            if key not in {"contract_digest", "attempt_id"}
        }
    )
    if value["contract_digest"] != expected_digest:
        raise BundleValidationError("contract_digest mismatch")
    try:
        return TaskContract(
            schema_version=_require_text(value["schema_version"], "contract.schema_version"),
            job_id=_require_text(value["job_id"], "contract.job_id"),
            attempt_id=_require_safe_identifier(
                value["attempt_id"], "contract.attempt_id"
            ),
            authority_class=AuthorityClass(value["authority_class"]),
            worker_class=WorkerClass(value["worker_class"]),
            task_class=_require_text(value["task_class"], "contract.task_class"),
            contract_digest=str(value["contract_digest"]),
            context_digest=str(value["context_digest"]),
            input_digest=str(value["input_digest"]),
            output_schema_id=_require_text(
                value["output_schema_id"], "contract.output_schema_id"
            ),
            permissions=_require_string_tuple(
                value["permissions"], "contract.permissions"
            ),
            prohibited_scope=_require_string_tuple(
                value["prohibited_scope"], "contract.prohibited_scope"
            ),
            stop_conditions=_require_string_tuple(
                value["stop_conditions"], "contract.stop_conditions"
            ),
        )
    except (TypeError, ValueError) as exc:
        raise BundleValidationError(f"invalid contract: {exc}") from exc


def _parse_context(raw: object) -> ContextBundle:
    value = _require_object(raw, "context")
    _require_exact_fields(value, _CONTEXT_FIELDS, "context")
    expected_digest = _canonical_digest(
        {key: item for key, item in value.items() if key != "context_digest"}
    )
    if value["context_digest"] != expected_digest:
        raise BundleValidationError("context_digest mismatch")
    try:
        return ContextBundle(
            schema_version=_require_text(value["schema_version"], "context.schema_version"),
            context_digest=str(value["context_digest"]),
            accepted_facts=_require_string_tuple(
                value["accepted_facts"], "context.accepted_facts"
            ),
            source_locators=_require_string_tuple(
                value["source_locators"], "context.source_locators"
            ),
            memory_policy=_require_text(value["memory_policy"], "context.memory_policy"),
            direct_memory_search=value["direct_memory_search"],
        )
    except (TypeError, ValueError) as exc:
        raise BundleValidationError(f"invalid context: {exc}") from exc


def _read_bundle(path: str | Path) -> tuple[Path, dict[str, Any], TaskContract, ContextBundle]:
    bundle_path = Path(path).resolve()
    if not bundle_path.is_file():
        raise BundleValidationError("bundle must identify an existing file")
    try:
        raw = json.loads(bundle_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise BundleValidationError("bundle must be valid UTF-8 JSON") from exc
    value = _require_object(raw, "bundle")
    _require_exact_fields(
        value,
        frozenset({"schema_version", "contract", "context", "execution"}),
        "bundle",
    )
    if value["schema_version"] != TASK_BUNDLE_SCHEMA:
        raise BundleValidationError("unsupported bundle schema_version")
    contract = _parse_contract(value["contract"])
    context = _parse_context(value["context"])
    if contract.context_digest != context.context_digest:
        raise BundleValidationError("contract and context_digest mismatch")
    return bundle_path, value, contract, context


def _resolve_endpoint(environment_name: str) -> str:
    endpoint = os.environ.get(environment_name)
    if not endpoint:
        raise BundleValidationError(
            f"missing endpoint environment variable: {environment_name}"
        )
    parsed = urlparse(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise BundleValidationError("endpoint environment variable must contain an HTTP URL")
    return endpoint


def _require_environment_value(environment_name: str, field_name: str) -> str:
    value = os.environ.get(environment_name)
    if value is None or not value:
        raise BundleValidationError(
            f"missing {field_name} environment variable: {environment_name}"
        )
    return value


def _parse_timeout(value: object, field_name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise BundleValidationError(f"{field_name} must be an integer")
    if not 1 <= value <= 1800:
        raise BundleValidationError(f"{field_name} must be between 1 and 1800")
    return value


def _validate_independent_code_review(value: Mapping[str, Any]) -> None:
    expected = {"verdict", "findings", "contract_checks", "residual_risks"}
    if set(value) != expected:
        raise OutputValidationError("independent code review schema fields mismatch")
    if value["verdict"] not in {"approve", "approve_with_fixes", "reject"}:
        raise OutputValidationError("independent code review verdict is invalid")
    findings = value["findings"]
    if not isinstance(findings, list):
        raise OutputValidationError("independent code review findings must be an array")
    finding_fields = {"severity", "file", "symbol", "problem", "evidence", "fix"}
    for finding in findings:
        if not isinstance(finding, Mapping) or set(finding) != finding_fields:
            raise OutputValidationError("independent code review finding is invalid")
        if finding["severity"] not in {"P0", "P1", "P2", "P3"}:
            raise OutputValidationError("independent code review finding severity is invalid")
        if any(not isinstance(finding[field], str) or not finding[field].strip() for field in finding_fields - {"severity"}):
            raise OutputValidationError("independent code review finding text is invalid")
    checks = value["contract_checks"]
    if not isinstance(checks, Mapping):
        raise OutputValidationError("independent code review contract checks are invalid")
    expected_checks = {
        "dispatch_intent_before_side_effect",
        "unknown_never_auto_resubmits",
        "status_read_only",
        "reconcile_one_shot",
        "w2_exactly_two_fresh_contexts",
        "w3_containment",
        "credential_values_not_persisted",
        "researchos_authority_not_mutated",
    }
    if set(checks) != expected_checks or any(
        item not in {"pass", "fail", "unknown"} for item in checks.values()
    ):
        raise OutputValidationError("independent code review contract checks are invalid")
    risks = value["residual_risks"]
    if not isinstance(risks, list) or any(not isinstance(item, str) or not item.strip() for item in risks):
        raise OutputValidationError("independent code review residual risks are invalid")


def _result_validator(schema_id: str):
    if schema_id == "json-object-v1":
        return None
    if schema_id == "independent-code-review-v1":
        return _validate_independent_code_review
    raise BundleValidationError(f"unsupported output_schema_id: {schema_id}")


def _run_w1(
    *,
    bundle_path: Path,
    execution_raw: object,
    contract: TaskContract,
    context: ContextBundle,
    run_dir: Path,
) -> dict[str, object]:
    execution = _require_object(execution_raw, "execution")
    _require_exact_fields(execution, _W1_FIELDS, "execution")
    if execution["kind"] != "W1" or contract.worker_class is not WorkerClass.W1:
        raise BundleValidationError("execution kind and contract worker_class must both be W1")
    endpoint_env = _require_env_name(execution["endpoint_env"], "execution.endpoint_env")
    key_env = _require_env_name(execution["api_key_env"], "execution.api_key_env")
    prompt_path = _contained_file(
        bundle_path.parent,
        execution["prompt_file"],
        "prompt_file",
    )
    prompt_bytes = prompt_path.read_bytes()
    if hashlib.sha256(prompt_bytes).hexdigest() != contract.input_digest:
        raise BundleValidationError("input_digest mismatch")
    try:
        prompt = prompt_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BundleValidationError("prompt_file must be UTF-8") from exc
    timeout = _parse_timeout(execution["timeout_seconds"], "execution.timeout_seconds")
    result_validator = _result_validator(contract.output_schema_id)
    _require_environment_value(key_env, "API key")
    adapter = W1Adapter(
        provider_id=_require_text(execution["provider_id"], "execution.provider_id"),
        endpoint=_resolve_endpoint(endpoint_env),
        model=_require_text(execution["model"], "execution.model"),
        timeout_seconds=timeout,
        api_key_env=key_env,
        api_style=_require_text(execution["api_style"], "execution.api_style"),
    )
    with Ledger(run_dir / "ledger.sqlite3") as ledger:
        submission = adapter.submit(
            ledger=ledger,
            artifact_store=ArtifactStore(run_dir / "artifacts"),
            receipt_path=run_dir / "receipts" / f"{contract.attempt_id}.json",
            attempt=Attempt.from_contract(contract),
            context=context,
            prompt=prompt,
            result_validator=result_validator,
        )
    return {
        "schema_version": "mini-agent-run-summary-v1",
        "status": "completed",
        "job_id": contract.job_id,
        "attempt_id": contract.attempt_id,
        "worker_class": contract.worker_class.value,
        "provider_id": submission.execution.provider_id,
        "model": submission.execution.model,
        "artifact_digest": submission.artifact.digest,
        "receipt": f"receipts/{contract.attempt_id}.json",
    }


def _run_w2(
    *,
    bundle_path: Path,
    execution_raw: object,
    contract: TaskContract,
    context: ContextBundle,
    run_dir: Path,
) -> dict[str, object]:
    execution = _require_object(execution_raw, "execution")
    _require_exact_fields(execution, _W2_FIELDS, "execution")
    if execution["kind"] != "W2" or contract.worker_class is not WorkerClass.W2:
        raise BundleValidationError("execution kind and contract worker_class must both be W2")
    members_raw = execution["members"]
    if not isinstance(members_raw, list) or len(members_raw) != 2:
        raise BundleValidationError("W2 execution requires exactly two members")
    group_id = _require_safe_identifier(execution["group_id"], "execution.group_id")
    prompt_path = _contained_file(
        bundle_path.parent,
        execution["prompt_file"],
        "prompt_file",
    )
    prompt_bytes = prompt_path.read_bytes()
    if hashlib.sha256(prompt_bytes).hexdigest() != contract.input_digest:
        raise BundleValidationError("input_digest mismatch")
    try:
        prompt = prompt_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BundleValidationError("prompt_file must be UTF-8") from exc

    adapters: list[W1Adapter] = []
    result_validator = _result_validator(contract.output_schema_id)
    for index, member_raw in enumerate(members_raw):
        member = _require_object(member_raw, f"execution.members[{index}]")
        _require_exact_fields(member, _W2_MEMBER_FIELDS, f"execution.members[{index}]")
        endpoint_env = _require_env_name(
            member["endpoint_env"], f"execution.members[{index}].endpoint_env"
        )
        key_env = _require_env_name(
            member["api_key_env"], f"execution.members[{index}].api_key_env"
        )
        _require_environment_value(key_env, "API key")
        adapters.append(
            W1Adapter(
                provider_id=_require_text(
                    member["provider_id"], f"execution.members[{index}].provider_id"
                ),
                endpoint=_resolve_endpoint(endpoint_env),
                model=_require_text(member["model"], f"execution.members[{index}].model"),
                timeout_seconds=_parse_timeout(
                    member["timeout_seconds"],
                    f"execution.members[{index}].timeout_seconds",
                ),
                api_key_env=key_env,
                api_style=_require_text(
                    member["api_style"], f"execution.members[{index}].api_style"
                ),
                execution_worker_class=WorkerClass.W2,
            )
        )

    adapter_by_attempt = {
        f"{group_id}-{suffix}": adapter
        for suffix, adapter in zip(("a", "b"), adapters)
    }
    ledger_path = run_dir / "ledger.sqlite3"
    with Ledger(ledger_path) as ledger:
        ledger.create_attempt(Attempt.from_contract(contract))
        ledger.append_event(contract.attempt_id, EventType.DISPATCH_INTENT_RECORDED)
        ledger.append_event(contract.attempt_id, EventType.SUBMISSION_STARTED)
        ledger.append_event(contract.attempt_id, EventType.RUNNING)

    def execute_member(
        attempt: Attempt,
        member_context: ContextBundle,
        member_prompt: str,
    ) -> GroupExecution:
        adapter = adapter_by_attempt[attempt.attempt_id]
        with Ledger(ledger_path) as ledger:
            submission = adapter.submit(
                ledger=ledger,
                artifact_store=ArtifactStore(run_dir / "artifacts"),
                receipt_path=run_dir / "receipts" / f"{attempt.attempt_id}.json",
                attempt=attempt,
                context=member_context,
                prompt=member_prompt,
                result_validator=result_validator,
            )
        return GroupExecution(
            attempt_id=attempt.attempt_id,
            status="completed",
            result=submission.execution.structured_result,
        )

    group_adapter = W2GroupAdapter(max_workers=2)
    result = group_adapter.execute(
        group_id=group_id,
        contract=contract,
        context=context,
        prompt=prompt,
        executor=execute_member,
    )
    synthesis = group_adapter.synthesize(result)
    synthesis_artifact = ArtifactStore(run_dir / "artifacts").commit_bytes(
        json.dumps(
            synthesis,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    group_terminal = (
        EventType.ATTEMPT_COMPLETED
        if result.status == "completed"
        else EventType.ATTEMPT_UNKNOWN
    )
    with Ledger(ledger_path) as ledger:
        ledger.append_event(
            contract.attempt_id,
            EventType.ARTIFACT_COMMITTED,
            {"artifact_digest": synthesis_artifact.digest},
        )
        ledger.append_event(contract.attempt_id, group_terminal)
        materialize_receipt(
            ledger,
            contract.attempt_id,
            run_dir / "receipts" / f"{contract.attempt_id}.json",
            metadata={
                "execution_kind": "independent_w2_group",
                "validation": "passed" if result.status == "completed" else "unknown",
                "worker_class": WorkerClass.W2.value,
                "group_id": group_id,
                "member_statuses": [member.status for member in result.members],
            },
        )
    return {
        "schema_version": "mini-agent-run-summary-v1",
        "status": synthesis["status"],
        "job_id": contract.job_id,
        "attempt_id": contract.attempt_id,
        "group_id": group_id,
        "worker_class": WorkerClass.W2.value,
        "member_attempts": [member.attempt_id for member in result.members],
        "member_statuses": [member.status for member in result.members],
        "synthesis_artifact_digest": synthesis_artifact.digest,
        "receipt": f"receipts/{contract.attempt_id}.json",
    }


def _run_w3(
    *,
    execution_raw: object,
    contract: TaskContract,
    run_dir: Path,
) -> dict[str, object]:
    execution = _require_object(execution_raw, "execution")
    _require_fields_with_optional(
        execution, _W3_FIELDS, _W3_OPTIONAL_FIELDS, "execution"
    )
    if execution["kind"] != "W3" or contract.worker_class is not WorkerClass.W3:
        raise BundleValidationError("execution kind and contract worker_class must both be W3")
    if _canonical_digest(execution) != contract.input_digest:
        raise BundleValidationError("input_digest mismatch")
    workspace = _contained_directory(run_dir, execution["workspace"], "workspace")
    argv = _require_string_tuple(execution["argv"], "execution.argv")
    allowlist = _require_string_tuple(
        execution["executable_allowlist"], "execution.executable_allowlist"
    )
    artifact_paths_raw = execution["artifact_paths"]
    if not isinstance(artifact_paths_raw, list):
        raise BundleValidationError("execution.artifact_paths must be an array")
    artifact_paths = tuple(
        _require_text(item, "execution.artifact_paths") for item in artifact_paths_raw
    )
    environment_raw = execution["environment_env"]
    if not isinstance(environment_raw, dict):
        raise BundleValidationError("execution.environment_env must be an object")
    environment: dict[str, str] = {}
    for target_name, source_name_raw in environment_raw.items():
        if not isinstance(target_name, str) or not target_name:
            raise BundleValidationError("execution.environment_env keys must be non-empty")
        source_name = _require_env_name(
            source_name_raw, f"execution.environment_env.{target_name}"
        )
        environment[target_name] = _require_environment_value(source_name, "worker")
    adapter = W3Adapter()
    with Ledger(run_dir / "ledger.sqlite3") as ledger:
        submission = adapter.submit(
            ledger=ledger,
            artifact_store=ArtifactStore(run_dir / "artifacts"),
            receipt_path=run_dir / "receipts" / f"{contract.attempt_id}.json",
            attempt=Attempt.from_contract(contract),
            workspace=workspace,
            command_spec=CommandSpec(
                argv=argv,
                executable_allowlist=allowlist,
                timeout_seconds=_parse_timeout(
                    execution["timeout_seconds"], "execution.timeout_seconds"
                ),
                artifact_paths=artifact_paths,
                environment=environment,
                completion_semantics=_require_text(
                    execution.get("completion_semantics", "local_process"),
                    "execution.completion_semantics",
                ),
            ),
        )
    return {
        "schema_version": "mini-agent-run-summary-v1",
        "status": submission.status,
        "job_id": contract.job_id,
        "attempt_id": contract.attempt_id,
        "worker_class": WorkerClass.W3.value,
        "termination": submission.termination,
        "artifact_digest": submission.artifact.digest,
        "artifact_digests": dict(submission.artifact_digests),
        "receipt": f"receipts/{contract.attempt_id}.json",
    }


def _command_run(args: argparse.Namespace) -> dict[str, object]:
    bundle_path, raw, contract, context = _read_bundle(args.bundle)
    run_dir = Path(args.run_dir).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    execution = _require_object(raw["execution"], "execution")
    kind = execution.get("kind")
    if kind == "W1":
        return _run_w1(
            bundle_path=bundle_path,
            execution_raw=execution,
            contract=contract,
            context=context,
            run_dir=run_dir,
        )
    if kind == "W2":
        return _run_w2(
            bundle_path=bundle_path,
            execution_raw=execution,
            contract=contract,
            context=context,
            run_dir=run_dir,
        )
    if kind == "W3":
        return _run_w3(
            execution_raw=execution,
            contract=contract,
            run_dir=run_dir,
        )
    raise BundleValidationError(f"unsupported execution kind: {kind}")


def _command_status(args: argparse.Namespace) -> dict[str, object]:
    with Ledger(
        Path(args.run_dir).resolve() / "ledger.sqlite3",
        read_only=True,
    ) as ledger:
        attempt = status(ledger, args.attempt_id)
    payload = asdict(attempt)
    payload["authority_class"] = attempt.authority_class.value
    payload["worker_class"] = attempt.worker_class.value
    payload["state"] = attempt.state.value
    payload["schema_version"] = "mini-agent-status-v1"
    return payload


def _command_reconcile(args: argparse.Namespace) -> dict[str, object]:
    ledger_path = Path(args.run_dir).resolve() / "ledger.sqlite3"
    if not ledger_path.is_file():
        raise FileNotFoundError(ledger_path)
    with Ledger(ledger_path) as ledger:
        report = reconcile_once(ledger)
    return {
        "schema_version": "mini-agent-reconcile-v1",
        "reconciled_attempts": list(report.reconciled_attempts),
        "remote_observation_attempts": report.remote_observation_attempts,
        "observation_errors": list(report.observation_errors),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m mini_agent")
    subparsers = parser.add_subparsers(dest="command", required=True)
    run = subparsers.add_parser("run")
    run.add_argument("--bundle", required=True)
    run.add_argument("--run-dir", required=True)
    run.set_defaults(handler=_command_run)
    inspect = subparsers.add_parser("status")
    inspect.add_argument("--run-dir", required=True)
    inspect.add_argument("--attempt-id", required=True)
    inspect.set_defaults(handler=_command_status)
    reconcile = subparsers.add_parser("reconcile")
    reconcile.add_argument("--run-dir", required=True)
    reconcile.set_defaults(handler=_command_reconcile)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
        payload = args.handler(args)
    except BundleValidationError as exc:
        print(
            json.dumps({"status": "error", "error": str(exc)}, sort_keys=True),
            file=sys.stderr,
        )
        return 2
    except (KeyError, OSError, RuntimeError, ValueError) as exc:
        print(
            json.dumps(
                {
                    "status": "error",
                    "error": f"execution failed: {type(exc).__name__}",
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 1
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return 0
