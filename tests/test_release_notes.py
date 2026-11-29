"""The release body is built from CHANGELOG.md by scripts/release_notes.py."""
from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "release_notes", REPO_ROOT / "scripts" / "release_notes.py"
)
release_notes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release_notes)

CHANGELOG = """# Changelog

## [Unreleased]

## [1.2.0-beta] — 2026-02-02

### Added
- A new thing.

### Fixed
- An old thing.

---

## [1.1.0] — 2026-01-01

### Changed
- Something else.

## [1.0.0] — 2025-12-01

[1.2.0-beta]: https://example.invalid/compare/v1.1.0...v1.2.0-beta
[1.1.0]: https://example.invalid/compare/v1.0.0...v1.1.0
"""
TEMPLATE = "## Vibechek {{TAG}}\n\nInstall it.\n"


def test_version_from_tag():
    assert release_notes.version_from_tag("v0.9.2-beta") == "0.9.2-beta"
    assert release_notes.version_from_tag("refs/tags/v1.0.0") == "1.0.0"
    assert release_notes.version_from_tag("0.9.2-beta") == "0.9.2-beta"


def test_section_stops_at_the_next_version():
    section = release_notes.extract_section(CHANGELOG, "1.2.0-beta")
    assert section.startswith("### Added")
    assert "An old thing." in section
    assert "Something else." not in section
    assert not section.rstrip().endswith("---")


def test_last_section_stops_at_the_link_references():
    section = release_notes.extract_section(CHANGELOG, "1.1.0")
    assert "Something else." in section
    assert "example.invalid" not in section


def test_missing_section_is_an_error():
    with pytest.raises(release_notes.ReleaseNotesError, match=r"no '## \[9\.9\.9\]'"):
        release_notes.extract_section(CHANGELOG, "9.9.9")


def test_empty_section_is_an_error():
    with pytest.raises(release_notes.ReleaseNotesError, match="empty"):
        release_notes.extract_section(CHANGELOG, "1.0.0")


def test_unreleased_is_never_the_latest():
    assert release_notes.released_versions(CHANGELOG)[0] == "1.2.0-beta"


def test_body_has_install_text_then_the_notes():
    body = release_notes.build_body("v1.2.0-beta", CHANGELOG, TEMPLATE)
    assert body.startswith("## Vibechek v1.2.0-beta")
    assert "{{TAG}}" not in body
    assert body.index("Install it.") < body.index("### What's new") < body.index("A new thing.")
    assert "/blob/v1.2.0-beta/CHANGELOG.md" in body


def test_oversized_section_is_cut_at_a_heading_and_says_so():
    big = "## [2.0.0]\n\n" + "".join(
        f"### Part {i}\n" + ("- line\n" * 4000) + "\n" for i in range(8)
    )
    body = release_notes.build_body("v2.0.0", big, TEMPLATE)
    assert len(body) <= release_notes.MAX_BODY_CHARS
    assert "continues in the [changelog]" in body
    kept = body.split("### What's new", 1)[1]
    assert kept.count("### Part") >= 1
    # Cut on a section boundary: the text before the note ends a complete list.
    assert kept.split("\n\n_The full list")[0].rstrip().endswith("- line")


def test_cli_exits_nonzero_without_a_section(tmp_path):
    out = tmp_path / "body.md"
    assert release_notes.main(["v9.9.9", "-o", str(out)]) == 1
    assert not out.exists()


def test_every_git_tag_has_notes_in_the_real_changelog():
    """A tag without a changelog section would fail its own release run."""
    tags: list[str] = []
    try:
        tags = subprocess.run(
            ["git", "tag", "--list", "v*"], cwd=REPO_ROOT, capture_output=True,
            text=True, timeout=30, check=True,
        ).stdout.split()
    except (OSError, subprocess.SubprocessError):
        pytest.skip("git is not available")
    if not tags:
        pytest.skip("no release tags in this checkout")
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    template = (REPO_ROOT / ".github" / "release-body.md").read_text(encoding="utf-8")
    for tag in tags:
        body = release_notes.build_body(tag, changelog, template)
        assert len(body) <= release_notes.MAX_BODY_CHARS, tag
        assert re.search(r"### What's new\n\n\S", body), tag


def test_newest_released_section_builds():
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    template = (REPO_ROOT / ".github" / "release-body.md").read_text(encoding="utf-8")
    newest = release_notes.released_versions(changelog)[0]
    assert release_notes.build_body(f"v{newest}", changelog, template)
