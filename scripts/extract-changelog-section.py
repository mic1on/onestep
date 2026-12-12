#!/usr/bin/env python3
"""Write one CHANGELOG section to a file, for use as GitHub release notes.

The release workflow feeds the result to `softprops/action-gh-release` via
`body_path`, so the release body carries the hand-written notes instead of
whatever GitHub can reconstruct from commit subjects.

    python3 scripts/extract-changelog-section.py \
        --changelog CHANGELOG.md --version 1.16.0 --out release-notes.md
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys


HEADING = re.compile(r"^##\s+")


def extract_section(text: str, package: str, version: str) -> str | None:
    """Return the body of `## <package> <version>`, or None when absent."""
    wanted = re.compile(rf"^##\s+{re.escape(package)}\s+{re.escape(version)}\s*$")
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not wanted.match(line):
            continue
        body: list[str] = []
        for following in lines[index + 1 :]:
            if HEADING.match(following):
                break
            body.append(following)
        while body and not body[0].strip():
            body.pop(0)
        while body and not body[-1].strip():
            body.pop()
        return "\n".join(body) + "\n" if body else ""
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--changelog", default="CHANGELOG.md", type=Path)
    parser.add_argument("--package", default="onestep")
    parser.add_argument("--version", required=True, help="for example 1.16.0 or v1.16.0")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)

    version = args.version[1:] if args.version.startswith("v") else args.version
    text = args.changelog.read_text(encoding="utf-8")
    section = extract_section(text, args.package, version)

    if section is None:
        headings = [line for line in text.splitlines() if HEADING.match(line)][:5]
        print(
            f"error: {args.changelog} has no '## {args.package} {version}' section.",
            file=sys.stderr,
        )
        if headings:
            print("error: the file starts with:", file=sys.stderr)
            for heading in headings:
                print(f"error:   {heading}", file=sys.stderr)
        return 1

    if not section.strip():
        print(
            f"error: '## {args.package} {version}' in {args.changelog} is empty.",
            file=sys.stderr,
        )
        return 1

    args.out.write_text(section, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
