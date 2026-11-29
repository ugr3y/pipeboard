#!/usr/bin/env python3
"""Validate a release tag and decide which floating Docker tags it may move.

Usage: check-release-tag.py <tag>   (e.g. v1.2.3 or v1.3.0-rc.1)

Fails unless the tag is strict SemVer with a leading "v" and matches the version in
both pyproject.toml and app/__init__.py. Pre-releases are limited to -alpha.N, -beta.N
and -rc.N, the SemVer labels that PEP 440 (pip/setuptools) also accepts. Compares
against the other v* tags in the local clone (fetch them first) and prints GitHub
Actions outputs:

  version         1.2.3
  prerelease      true | false
  latest          true when this is the highest stable release overall
  major_enabled   true when the X tag should move (highest stable X.*.*, and X >= 1)
  minor_enabled   true when the X.Y tag should move (highest stable X.Y.*)

Backport releases (e.g. v1.1.5 after v1.2.0) therefore never move `latest` or `1`, and
re-running an older patch (v1.2.0 after v1.2.1) never moves `1.2` back.
When GITHUB_OUTPUT is set, outputs are appended to it as well.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

SEMVER_TAG = re.compile(
    r"^v(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:-(?P<pre>(?:alpha|beta|rc)\.(?:0|[1-9]\d*)))?$"
)
ROOT = Path(__file__).resolve().parent.parent


def fail(message: str) -> None:
    print(f"::error::{message}", file=sys.stderr)
    sys.exit(1)


def stable_versions(tags: list[str]) -> list[tuple[int, int, int]]:
    versions = []
    for tag in tags:
        match = SEMVER_TAG.match(tag)
        if match and match.group("pre") is None:
            versions.append((int(match["major"]), int(match["minor"]), int(match["patch"])))
    return versions


def main() -> None:
    if len(sys.argv) != 2:
        fail("usage: check-release-tag.py <tag>")
    tag = sys.argv[1]

    match = SEMVER_TAG.match(tag)
    if not match:
        fail(
            f"Tag '{tag}' is not a release tag like v1.2.3, or a pre-release like "
            "v1.3.0-alpha.1, v1.3.0-beta.1 or v1.3.0-rc.1."
        )
    version = tag[1:]

    pyproject_version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    init_match = re.search(
        r'^__version__\s*=\s*["\']([^"\']+)["\']',
        (ROOT / "app" / "__init__.py").read_text(),
        re.MULTILINE,
    )
    app_version = init_match.group(1) if init_match else None
    if pyproject_version != version or app_version != version:
        fail(
            f"Tag {tag} does not match the package version "
            f"(pyproject.toml: {pyproject_version}, app/__init__.py: {app_version}). "
            "Bump both before tagging."
        )

    tags = subprocess.run(
        ["git", "tag", "--list", "v*"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()

    prerelease = match.group("pre") is not None
    current = (int(match["major"]), int(match["minor"]), int(match["patch"]))
    others = stable_versions(tags)
    latest = not prerelease and all(current >= v for v in others)
    same_major = [v for v in others if v[0] == current[0]]
    major_enabled = not prerelease and current[0] >= 1 and all(current >= v for v in same_major)
    same_minor = [v for v in same_major if v[1] == current[1]]
    minor_enabled = not prerelease and all(current >= v for v in same_minor)

    outputs = {
        "version": version,
        "prerelease": str(prerelease).lower(),
        "latest": str(latest).lower(),
        "major_enabled": str(major_enabled).lower(),
        "minor_enabled": str(minor_enabled).lower(),
    }
    lines = [f"{key}={value}" for key, value in outputs.items()]
    print("\n".join(lines))
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
