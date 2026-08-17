# GitHub Publication Plan

Status: prepared, not executed.

Target repository:
`git@github.com:Sher-ryKarl/mini-agent-design-base-on-codex.git`

## Hard Boundary

Publish only the tree produced by `scripts/build_standalone_release.py`.
Never initialize, tag, or push from the AgentLS repository root. The AgentLS
tree contains ResearchOS authority, Memory, scientific artifacts, private
paths, and other materials outside the public Runtime contract.

The exporter uses an exact source-file allowlist, maps `README.public.md` to
the public `README.md`, rejects an existing destination, rejects private
absolute paths and common credential forms, and writes
`RELEASE_MANIFEST.json` with SHA-256 and size for every payload file.

## License And Owner Gate

The project owner selected Apache License 2.0 on 2026-08-15. The Runtime has no
required third-party Python dependencies; Apache-2.0 remains permissive while
providing an explicit patent grant useful for reusable infrastructure.
Publication and tag creation still require an explicit owner gate after the
final export evidence is reviewed.

## Local Release Build

From the AgentLS root, after the license gate is closed:

```powershell
python scripts\build_standalone_release.py `
  --source . `
  --destination .tmp\mini-agent-runtime-0.1.0rc1-release
```

Then run verification from the generated tree:

```powershell
Set-Location .tmp\mini-agent-runtime-0.1.0rc1-release
python -m pytest -q
python -m compileall -q mini_agent
python -m pip wheel . --no-deps --no-build-isolation --no-cache-dir --wheel-dir dist
```

Confirm that the wheel hash, manifest, tests, secret/private-path scan, and
isolated import are reflected in the release report before tagging.

## Prepared Git Operations

The following commands are a reviewed handoff, not authorization to execute:

```powershell
Set-Location .tmp\mini-agent-runtime-0.1.0rc1-release
git init -b codex/v0.1.0-rc1
git add --all
git commit -m "Release mini-agent-runtime v0.1.0-rc1"
git tag -a v0.1.0-rc1 -m "mini-agent-runtime v0.1.0-rc1"
git remote add origin git@github.com:Sher-ryKarl/mini-agent-design-base-on-codex.git
git push -u origin codex/v0.1.0-rc1
git push origin v0.1.0-rc1
```

Do not run the final two commands until the owner approves publication and the
target repository state has been checked. If the target already has history,
fetch and prepare a normal review branch rather than force-pushing or replacing
its default branch.
