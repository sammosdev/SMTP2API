"""Tests for .github/scripts/next_version.py Conventional Commits SemVer logic."""

import importlib.util
import unittest
from pathlib import Path

_SCRIPT_PATH = Path(__file__).resolve().parent.parent / ".github" / "scripts" / "next_version.py"


def _load_next_version():
    spec = importlib.util.spec_from_file_location("next_version", _SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise FileNotFoundError(f"Cannot load {_SCRIPT_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestNextVersion(unittest.TestCase):
    def test_parse_tag_and_numeric_sorting(self) -> None:
        nv = _load_next_version()
        self.assertEqual(
            nv.latest_version_tag(["latest", "v0.9.0", "v0.10.0", "v0.2.1"]),
            ("v0.10.0", (0, 10, 0)),
        )
        self.assertEqual(nv.latest_version_tag([]), (None, (0, 1, 1)))
        self.assertIsNone(nv.parse_tag("0.1.1"))
        self.assertEqual(nv.parse_tag("v1.2.3"), (1, 2, 3))

    def test_breaking_change_in_subject_or_body_bumps_major(self) -> None:
        nv = _load_next_version()
        self.assertEqual(
            nv.compute_next_version((0, 1, 1), [("feat!: drop old api", "")]),
            "1.0.0",
        )
        self.assertEqual(
            nv.compute_next_version((0, 1, 1), [("fix(smtp)!: auth", "")]),
            "1.0.0",
        )
        self.assertEqual(
            nv.compute_next_version(
                (0, 1, 1),
                [("fix: change", "details\n\nBREAKING CHANGE: removed flag")],
            ),
            "1.0.0",
        )
        self.assertEqual(
            nv.compute_next_version(
                (0, 1, 1),
                [("feat: change", "BREAKING-CHANGE: removed flag")],
            ),
            "1.0.0",
        )

    def test_feat_beats_fix_and_resets_patch(self) -> None:
        nv = _load_next_version()
        commits = [("fix: a", ""), ("feat(cli): b", ""), ("chore: c", "")]
        self.assertEqual(nv.compute_next_version((0, 1, 1), commits), "0.2.0")

    def test_fix_and_perf_with_scope_bump_patch(self) -> None:
        nv = _load_next_version()
        self.assertEqual(
            nv.compute_next_version((0, 1, 1), [("fix(gmail): retry", "")]),
            "0.1.2",
        )
        self.assertEqual(
            nv.compute_next_version((0, 1, 1), [("perf(worker): pool", "")]),
            "0.1.2",
        )

    def test_non_release_commits_return_none(self) -> None:
        nv = _load_next_version()
        commits = [
            ("chore: deps", ""),
            ("docs: readme", ""),
            ("ci: workflow", ""),
            ("test: unit", ""),
            ("refactor: cleanup", ""),
            ("Merge pull request #17 from sammosdev/aidev", ""),
        ]
        self.assertIsNone(nv.compute_next_version((0, 1, 1), commits))

    def test_format_outputs_includes_real_build_version(self) -> None:
        nv = _load_next_version()
        self.assertEqual(
            nv.format_outputs((0, 3, 1), "0.3.2", allow_release=True),
            ["released=true", "version=0.3.2", "major_minor=0.3", "build_version=0.3.2"],
        )
        self.assertEqual(
            nv.format_outputs((0, 3, 1), None, allow_release=True),
            ["released=false", "version=", "major_minor=", "build_version=0.3.1"],
        )
        self.assertEqual(
            nv.format_outputs((0, 3, 1), "0.3.2", allow_release=False),
            ["released=false", "version=", "major_minor=", "build_version=0.3.2"],
        )
        self.assertEqual(
            nv.format_outputs((0, 3, 1), None, allow_release=False),
            ["released=false", "version=", "major_minor=", "build_version=0.3.1"],
        )


if __name__ == "__main__":
    unittest.main()
