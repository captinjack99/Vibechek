#!/usr/bin/env python3
"""Build a GitHub Release body from CHANGELOG.md.

The release page used to end in an empty "What's new" heading: the workflow
relied on GitHub's generated notes, which list merged pull requests only, and
most changes here land on main directly. This script takes the tag's own
section out of CHANGELOG.md and puts it under that heading, below the install
instructions in `.github/release-body.md`.

    python scripts/release_notes.py v0.9.2-beta -o body.md
    python scripts/release_notes.py --latest            # newest released section, to stdout

Fails (exit 1) when the tag has no section or the section is empty, so a
release can never publish without notes.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CHANGELOG = REPO_ROOT / "CHANGELOG.md"
DEFAULT_TEMPLATE = REPO_ROOT / ".github" / "release-body.md"
REPO_URL = "https://github.com/captinjack99/Vibechek"

# GitHub rejects a release body over 125,000 characters. Stay well under it.
MAX_BODY_CHARS = 120_000

_HEADING = re.compile(r"^## \[(?P<version>[^\]]+)\]")
_LINK_REFERENCE = re.compile(r"^\[[^\]]+\]:\s+\S+")


class ReleaseNotesError(Exception):
    """The changelog cannot supply notes for the requested version."""


def version_from_tag(tag: str) -> str:
    """`v0.9.2-beta` -> `0.9.2-beta`. A bare version passes through."""
    tag = tag.strip()
    if tag.startswith("refs/tags/"):
        tag = tag[len("refs/tags/"):]
    return tag[1:] if tag.startswith("v") else tag


def released_versions(changelog: str) -> list[str]:
    """Every `## [X]` heading in file order, without `Unreleased`."""
    out = []
    for line in changelog.splitlines():
        m = _HEADING.match(line)
        if m and m.group("version").lower() != "unreleased":
            out.append(m.group("version"))
    return out


def extract_section(changelog: str, version: str) -> str:
    """The body of `## [version]`, without its heading.

    Ends at the next `## [` heading, or at the block of link references that
    closes the file. Raises ReleaseNotesError when the section is missing or
    holds nothing but whitespace.
    """
    lines = changelog.splitlines()
    start = None
    for i, line in enumerate(lines):
        m = _HEADING.match(line)
        if m and m.group("version") == version:
            start = i + 1
            break
    if start is None:
        raise ReleaseNotesError(
            f"CHANGELOG.md has no '## [{version}]' section. Add one before tagging "
            f"(move the entries out of [Unreleased])."
        )
    end = len(lines)
    for j in range(start, len(lines)):
        if _HEADING.match(lines[j]) or _LINK_REFERENCE.match(lines[j]):
            end = j
            break
    section = "\n".join(lines[start:end]).strip()
    # A lone horizontal rule is the separator some sections end with.
    section = re.sub(r"\n+---\s*$", "", section).strip()
    if not section or section == "---":
        raise ReleaseNotesError(f"The '## [{version}]' section of CHANGELOG.md is empty.")
    return section


def _fit(section: str, room: int, changelog_url: str) -> str:
    """Trim `section` to `room` characters at a `### ` boundary, saying so."""
    if len(section) <= room:
        return section
    note = f"\n\n_The full list continues in the [changelog]({changelog_url})._"
    budget = room - len(note)
    cut = section.rfind("\n### ", 0, budget)
    if cut <= 0:
        cut = section.rfind("\n", 0, budget)
    return section[:max(cut, 0)].rstrip() + note


def build_body(tag: str, changelog: str, template: str) -> str:
    version = version_from_tag(tag)
    section = extract_section(changelog, version)
    git_tag = tag if tag.startswith("v") else f"v{version}"
    changelog_url = f"{REPO_URL}/blob/{git_tag}/CHANGELOG.md"
    head = template.replace("{{TAG}}", git_tag).rstrip()
    tail = f"\n\nFull history: [CHANGELOG.md]({changelog_url})\n"
    lead = f"{head}\n\n### What's new\n\n"
    room = MAX_BODY_CHARS - len(lead) - len(tail)
    return lead + _fit(section, room, changelog_url) + tail


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("tag", nargs="?", help="Git tag or version, e.g. v0.9.2-beta")
    ap.add_argument("--latest", action="store_true",
                    help="Use the newest released section of the changelog.")
    ap.add_argument("--changelog", type=Path, default=DEFAULT_CHANGELOG)
    ap.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE)
    ap.add_argument("-o", "--output", type=Path, default=None,
                    help="Write the body here instead of stdout.")
    args = ap.parse_args(argv)

    tag = args.tag or ""
    if not tag and not args.latest:
        ap.error("give a tag, or --latest")
        return 2

    try:
        changelog = args.changelog.read_text(encoding="utf-8")
        template = args.template.read_text(encoding="utf-8")
        if args.latest:
            versions = released_versions(changelog)
            if not versions:
                raise ReleaseNotesError("CHANGELOG.md has no released sections.")
            tag = f"v{versions[0]}"
        body = build_body(tag, changelog, template)
    except (ReleaseNotesError, OSError) as e:
        print(f"release notes: {e}", file=sys.stderr)
        return 1

    if args.output:
        args.output.write_text(body, encoding="utf-8", newline="\n")
        print(f"Wrote {args.output} ({len(body)} characters) for {tag}", file=sys.stderr)
    else:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdout.write(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
