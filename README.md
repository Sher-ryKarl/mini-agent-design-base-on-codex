# Mini Agent Runtime 0.1.0-rc1

This is a provider-neutral, local-first worker runtime extracted from the
ResearchOS independent runtime. It is a release candidate, not a production
scheduler and not an exactly-once execution system.

The runtime provides:

- an SQLite append-only event ledger as canonical execution state;
- immutable attempt identity and dispatch-intent transitions;
- W1 single API, W2 independent bounded group, and W3 bounded CLI semantics;
- explicit `UNKNOWN` outcomes that never trigger automatic resubmission;
- local artifact containment and regenerable receipts;
- OpenAI-compatible API and subprocess adapters without provider governance.
- a versioned Task Bundle entrypoint for W1, W2, and W3 controller calls;
- read-only status inspection and one-shot reconciliation.

It deliberately does not contain ResearchOS authority, Memory entries,
scientific contracts, sealed data, prompts, remote host identities, native
Codex `spawn_agent`/`wait`, polling loops, schedulers, watchdogs, or recovery
controllers.

## Credential handling

Pass credentials through a process-scoped environment variable named by the
caller. Do not put keys in source, prompts, receipts, artifacts, tests, or Git.
The runtime records provider and model labels, never credential values.

## Verification

```text
python -m pytest -q
python -m compileall -q mini_agent
```

The public smoke uses a fixed prompt and a mock transport, so it requires no
network access or credentials.

## Controller entrypoint

```text
python -m mini_agent run --bundle task-bundle.json --run-dir runs/review-001
python -m mini_agent status --run-dir runs/review-001 --attempt-id attempt-001
python -m mini_agent reconcile --run-dir runs/review-001
```

`run` accepts the versioned `mini-agent-task-bundle-v1` schema. Prompt files
must stay inside the bundle directory; W3 workspaces must stay inside the run
directory. Provider endpoints and keys are referenced by project-scoped
environment-variable names. `status` opens an existing ledger read-only.
`reconcile` performs one local pass and never submits, retries, polls, sleeps,
or starts a recovery controller.

## Status

This candidate is staged for local review only. It is licensed under the
Apache License 2.0. Public repository publication remains pending explicit
owner review.
