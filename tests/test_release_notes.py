from __future__ import annotations

from importlib import util
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "extract-changelog-section.py"
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"

_spec = util.spec_from_file_location("extract_changelog_section", SCRIPT)
assert _spec and _spec.loader
extract = util.module_from_spec(_spec)
_spec.loader.exec_module(extract)


CHANGELOG = """# Changelog

## onestep 1.16.0

主题一句话。

- **一条改动。**

## onestep-sql 0.7.2

插件小节。

## onestep 1.15.0

旧版本。
"""


def test_extract_stops_at_next_heading() -> None:
    section = extract.extract_section(CHANGELOG, "onestep", "1.16.0")
    assert section == "主题一句话。\n\n- **一条改动。**\n"


def test_extract_does_not_confuse_other_packages() -> None:
    assert extract.extract_section(CHANGELOG, "onestep", "0.7.2") is None
    assert extract.extract_section(CHANGELOG, "onestep-sql", "0.7.2") == "插件小节。\n"


def test_extract_returns_none_for_unknown_version() -> None:
    assert extract.extract_section(CHANGELOG, "onestep", "9.9.9") is None


def test_extract_last_section_without_trailing_heading() -> None:
    assert extract.extract_section(CHANGELOG, "onestep", "1.15.0") == "旧版本。\n"


def test_cli_writes_section_and_strips_v_prefix(tmp_path: Path) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(CHANGELOG, encoding="utf-8")
    out = tmp_path / "notes.md"

    subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--changelog",
            str(changelog),
            "--version",
            "v1.16.0",
            "--out",
            str(out),
        ],
        check=True,
    )

    assert out.read_text(encoding="utf-8") == "主题一句话。\n\n- **一条改动。**\n"


@pytest.mark.parametrize(("version", "expected"), [("9.9.9", "no '## onestep 9.9.9' section")])
def test_cli_fails_loudly_for_missing_section(
    tmp_path: Path, version: str, expected: str
) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(CHANGELOG, encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--changelog",
            str(changelog),
            "--version",
            version,
            "--out",
            str(tmp_path / "notes.md"),
        ],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert expected in result.stderr
    assert not (tmp_path / "notes.md").exists()


def test_release_workflow_publishes_the_changelog_section_as_body() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "body_path: release-notes.md" in text
    assert "scripts/extract-changelog-section.py" in text
    # The section must be extracted before PyPI publishes, so a version with no
    # CHANGELOG entry fails the release instead of shipping without notes.
    assert text.index("scripts/extract-changelog-section.py") < text.index("\n  pypi:\n")


def test_current_changelog_has_a_section_for_the_package_version() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    version = next(
        line.split("=", 1)[1].strip().strip('"')
        for line in pyproject.splitlines()
        if line.startswith("version =")
    )
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")

    section = extract.extract_section(changelog, "onestep", version)

    assert section and section.strip(), f"CHANGELOG.md has no notes for onestep {version}"
