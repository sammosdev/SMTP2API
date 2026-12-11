"""Compute the next SemVer release from Conventional Commits since the latest vX.Y.Z tag."""

import os
import re
import subprocess
import sys
from collections.abc import Iterable

_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
_SUBJECT_RE = re.compile(r"^(?P<type>[a-zA-Z]+)(?:\([^)]+\))?(?P<breaking>!)?: ")
_BREAKING_BODY_RE = re.compile(r"(?m)^BREAKING[ -]CHANGE:")

_BUMP_RANK = {None: 0, "patch": 1, "minor": 2, "major": 3}
_DEFAULT_VERSION = (0, 1, 1)


def parse_tag(tag: str) -> tuple[int, int, int] | None:
    """Parse a ``vX.Y.Z`` tag into a numeric tuple, or return ``None``."""
    match = _TAG_RE.match(tag.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def latest_version_tag(tags: Iterable[str]) -> tuple[str | None, tuple[int, int, int]]:
    """Return ``(tag_name, version_tuple)`` for the highest SemVer tag, or fallback ``(None, (0, 1, 1))``."""
    best_tag: str | None = None
    best_ver: tuple[int, int, int] | None = None
    for raw in tags:
        parsed = parse_tag(raw)
        if parsed is None:
            continue
        if best_ver is None or parsed > best_ver:
            best_tag = raw.strip()
            best_ver = parsed
    return best_tag, (best_ver if best_ver is not None else _DEFAULT_VERSION)


def classify_commit(subject: str, body: str = "") -> str | None:
    """Classify a single Conventional Commit into ``major``, ``minor``, ``patch``, or ``None``."""
    if _BREAKING_BODY_RE.search(body):
        return "major"
    match = _SUBJECT_RE.match(subject.strip())
    if not match:
        return None
    if match.group("breaking"):
        return "major"
    commit_type = match.group("type").lower()
    if commit_type == "feat":
        return "minor"
    if commit_type in ("fix", "perf"):
        return "patch"
    return None


def compute_next_version(
    current: tuple[int, int, int],
    commits: Iterable[tuple[str, str]],
) -> str | None:
    """Compute the next ``X.Y.Z`` string from commits, or ``None`` if no release is warranted."""
    best: str | None = None
    for subject, body in commits:
        bump = classify_commit(subject, body)
        if _BUMP_RANK[bump] > _BUMP_RANK[best]:
            best = bump
            if best == "major":
                break

    if best is None:
        return None
    major, minor, patch = current
    if best == "major":
        return f"{major + 1}.0.0"
    if best == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def _read_commits(since_tag: str | None) -> list[tuple[str, str]]:
    rev_range = f"{since_tag}..HEAD" if since_tag else "HEAD"
    out = subprocess.check_output(
        ["git", "log", rev_range, "--format=%s%x1f%b%x1e"],
        text=True,
    )
    commits: list[tuple[str, str]] = []
    for record in out.split("\x1e"):
        record = record.strip("\n\r")
        if not record:
            continue
        subject, _, body = record.partition("\x1f")
        commits.append((subject, body))
    return commits


def format_outputs(
    current: tuple[int, int, int],
    next_ver: str | None,
    *,
    allow_release: bool = True,
) -> list[str]:
    """Format GitHub Actions outputs including ``build_version`` for non-release builds."""
    current_ver = f"{current[0]}.{current[1]}.{current[2]}"
    build_ver = next_ver or current_ver
    if allow_release and next_ver:
        major_minor = ".".join(next_ver.split(".")[:2])
        return [
            "released=true",
            f"version={next_ver}",
            f"major_minor={major_minor}",
            f"build_version={build_ver}",
        ]
    return [
        "released=false",
        "version=",
        "major_minor=",
        f"build_version={build_ver}",
    ]


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    allow_release = "--no-release" not in args

    raw_tags = subprocess.check_output(["git", "tag", "--list"], text=True).splitlines()
    last_tag, current = latest_version_tag(raw_tags)
    commits = _read_commits(last_tag)
    next_ver = compute_next_version(current, commits)
    lines = format_outputs(current, next_ver, allow_release=allow_release)

    for line in lines:
        print(line)

    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
