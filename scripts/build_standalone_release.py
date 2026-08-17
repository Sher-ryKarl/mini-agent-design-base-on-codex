from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
import uuid


VERSION = "0.1.0rc1"
SOURCE_TO_RELEASE = {
    ".gitignore.public": ".gitignore",
    "LICENSE": "LICENSE",
    "README.public.md": "README.md",
    "docs/migration/researchos-adapter.md": "docs/migration/researchos-adapter.md",
    "docs/release/github-publication-plan.md": "docs/release/github-publication-plan.md",
    "docs/release/v0.1.0-rc.md": "docs/release/v0.1.0-rc.md",
    "examples/public_smoke/fixed_prompt.txt": "examples/public_smoke/fixed_prompt.txt",
    "mini_agent/README.md": "mini_agent/README.md",
    "mini_agent/__init__.py": "mini_agent/__init__.py",
    "mini_agent/__main__.py": "mini_agent/__main__.py",
    "mini_agent/adapters/__init__.py": "mini_agent/adapters/__init__.py",
    "mini_agent/adapters/openai_compatible.py": "mini_agent/adapters/openai_compatible.py",
    "mini_agent/adapters/w1_api.py": "mini_agent/adapters/w1_api.py",
    "mini_agent/adapters/w2_group.py": "mini_agent/adapters/w2_group.py",
    "mini_agent/adapters/w3_cli.py": "mini_agent/adapters/w3_cli.py",
    "mini_agent/cli.py": "mini_agent/cli.py",
    "mini_agent/contracts.py": "mini_agent/contracts.py",
    "mini_agent/ledger.py": "mini_agent/ledger.py",
    "mini_agent/policy.py": "mini_agent/policy.py",
    "mini_agent/reconcile.py": "mini_agent/reconcile.py",
    "mini_agent/resolver.py": "mini_agent/resolver.py",
    "mini_agent/state.py": "mini_agent/state.py",
    "mini_agent/store.py": "mini_agent/store.py",
    "pyproject.toml": "pyproject.toml",
    "scripts/build_standalone_release.py": "scripts/build_standalone_release.py",
    "tests/test_cli.py": "tests/test_cli.py",
    "tests/test_public_runtime_smoke.py": "tests/test_public_runtime_smoke.py",
    "tests/test_release_export.py": "tests/test_release_export.py",
    "tests/test_w3_external_submission.py": "tests/test_w3_external_submission.py",
}
SENSITIVE_PATTERNS = (
    ("API credential", re.compile(rb"(?i)\bsk-[a-z0-9_-]{16,}\b")),
    ("bearer credential", re.compile(rb"(?i)\bbearer\s+[a-z0-9._-]{16,}")),
    (
        "private Windows path",
        re.compile(rb"(?i)\b[a-z]:[\\/]+(?:codefield|users[\\/]+niziy)[\\/]"),
    ),
    (
        "private WSL path",
        re.compile(rb"(?i)/mnt/[a-z]/(?:codefield|users/niziy)/"),
    ),
)
SOURCE_ALIASES = {
    ".gitignore.public": ".gitignore",
    "README.public.md": "README.md",
}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _assert_no_sensitive_content(staging: Path) -> None:
    for release_name in SOURCE_TO_RELEASE.values():
        release_path = staging / release_name
        content = release_path.read_bytes()
        for label, pattern in SENSITIVE_PATTERNS:
            if pattern.search(content):
                raise ValueError(
                    f"sensitive content ({label}) found in {release_name}"
                )


def _resolve_source_files(source: Path) -> dict[str, Path]:
    resolved: dict[str, Path] = {}
    missing: list[str] = []
    for source_name in SOURCE_TO_RELEASE:
        source_path = source / source_name
        if not source_path.is_file() and source_name in SOURCE_ALIASES:
            source_path = source / SOURCE_ALIASES[source_name]
        if not source_path.is_file():
            missing.append(source_name)
        else:
            resolved[source_name] = source_path
    if missing:
        raise FileNotFoundError(f"release source files are missing: {missing}")
    return resolved


def build_release(source: Path, destination: Path) -> None:
    source = source.resolve()
    destination = destination.resolve()
    if destination.exists():
        raise FileExistsError(f"destination already exists: {destination}")

    source_files = _resolve_source_files(source)

    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = destination.with_name(f".{destination.name}.partial-{uuid.uuid4().hex}")
    try:
        for source_name, release_name in SOURCE_TO_RELEASE.items():
            source_path = source_files[source_name]
            release_path = staging / release_name
            release_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_path, release_path)

        _assert_no_sensitive_content(staging)
        files = []
        for release_name in sorted(SOURCE_TO_RELEASE.values()):
            release_path = staging / release_name
            files.append(
                {
                    "path": release_name,
                    "sha256": _sha256(release_path),
                    "size": release_path.stat().st_size,
                }
            )
        manifest = {
            "schema_version": "mini-agent-release-manifest-v1",
            "version": VERSION,
            "source_to_release_mapping": dict(sorted(SOURCE_TO_RELEASE.items())),
            "files": files,
        }
        (staging / "RELEASE_MANIFEST.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        staging.replace(destination)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    try:
        build_release(args.source, args.destination)
    except (FileExistsError, FileNotFoundError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(args.destination.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
