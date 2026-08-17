from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import pytest


ROOT = Path(__file__).resolve().parents[1]
EXPORTER = ROOT / "scripts" / "build_standalone_release.py"


@pytest.fixture
def release_tmp_path() -> Path:
    # Keep nested self-export tests below Windows' legacy MAX_PATH limit even
    # when the release candidate itself is checked out under a deep path.
    with tempfile.TemporaryDirectory(prefix="mini-agent-release-") as directory:
        yield Path(directory)


def test_export_builds_a_standalone_allowlisted_tree(release_tmp_path: Path) -> None:
    destination = release_tmp_path / "mini-agent-runtime-0.1.0rc1"

    result = subprocess.run(
        [
            sys.executable,
            str(EXPORTER),
            "--source",
            str(ROOT),
            "--destination",
            str(destination),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert {path.name for path in destination.iterdir()} == {
        ".gitignore",
        "LICENSE",
        "README.md",
        "RELEASE_MANIFEST.json",
        "docs",
        "examples",
        "mini_agent",
        "pyproject.toml",
        "scripts",
        "tests",
    }
    source_readme = ROOT / "README.public.md"
    if not source_readme.is_file():
        source_readme = ROOT / "README.md"
    source_gitignore = ROOT / ".gitignore.public"
    if not source_gitignore.is_file():
        source_gitignore = ROOT / ".gitignore"
    assert (destination / "README.md").read_bytes() == (
        source_readme.read_bytes()
    )
    assert (destination / ".gitignore").read_bytes() == (
        source_gitignore.read_bytes()
    )
    assert not (destination / "README.public.md").exists()
    assert not (destination / "research_os").exists()
    assert not (destination / "LS_Agent").exists()
    assert (destination / "docs" / "release" / "github-publication-plan.md").is_file()
    assert (destination / "tests" / "test_w3_external_submission.py").is_file()
    license_text = (destination / "LICENSE").read_text(encoding="utf-8")
    assert "Apache License" in license_text
    assert "Version 2.0, January 2004" in license_text
    assert 'license = "Apache-2.0"' in (destination / "pyproject.toml").read_text(
        encoding="utf-8"
    )

    manifest = json.loads(
        (destination / "RELEASE_MANIFEST.json").read_text(encoding="utf-8")
    )
    assert manifest["schema_version"] == "mini-agent-release-manifest-v1"
    assert manifest["version"] == "0.1.0rc1"
    assert manifest["source_to_release_mapping"]["README.public.md"] == "README.md"
    assert all(
        set(entry) == {"path", "sha256", "size"} for entry in manifest["files"]
    )


def test_export_refuses_to_replace_an_existing_destination(
    release_tmp_path: Path,
) -> None:
    destination = release_tmp_path / "existing"
    destination.mkdir()
    sentinel = destination / "keep.txt"
    sentinel.write_text("preserve", encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            str(EXPORTER),
            "--source",
            str(ROOT),
            "--destination",
            str(destination),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert sentinel.read_text(encoding="utf-8") == "preserve"


def test_exported_tree_can_rebuild_itself(release_tmp_path: Path) -> None:
    first = release_tmp_path / "first"
    first_result = subprocess.run(
        [
            sys.executable,
            str(EXPORTER),
            "--source",
            str(ROOT),
            "--destination",
            str(first),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert first_result.returncode == 0, first_result.stderr

    second = release_tmp_path / "second"
    second_result = subprocess.run(
        [
            sys.executable,
            str(first / "scripts" / "build_standalone_release.py"),
            "--source",
            str(first),
            "--destination",
            str(second),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert second_result.returncode == 0, second_result.stderr
    assert (second / "README.md").read_bytes() == (first / "README.md").read_bytes()
    assert (second / ".gitignore").read_bytes() == (first / ".gitignore").read_bytes()


def test_export_rejects_secret_like_text(release_tmp_path: Path) -> None:
    clean_export = release_tmp_path / "clean"
    clean_result = subprocess.run(
        [
            sys.executable,
            str(EXPORTER),
            "--source",
            str(ROOT),
            "--destination",
            str(clean_export),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert clean_result.returncode == 0, clean_result.stderr

    source = release_tmp_path / "source"
    shutil.copytree(clean_export, source)
    (source / "RELEASE_MANIFEST.json").unlink()
    (source / ".gitignore").replace(source / ".gitignore.public")
    (source / "README.md").replace(source / "README.public.md")
    (source / "examples" / "public_smoke" / "fixed_prompt.txt").write_text(
        "credential=" + "sk-" + "abcdefghijklmnopqrstuvwxyz012345\n",
        encoding="utf-8",
    )
    destination = release_tmp_path / "rejected"

    result = subprocess.run(
        [
            sys.executable,
            str(source / "scripts" / "build_standalone_release.py"),
            "--source",
            str(source),
            "--destination",
            str(destination),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "sensitive content" in result.stderr
    assert not destination.exists()
