# SPDX-License-Identifier: GPL-3.0-or-later
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import ROOT

PREPARE_PY = ROOT / "packaging/arch/prepare.py"


def _load_prepare():
    spec = importlib.util.spec_from_file_location("arch_prepare", PREPARE_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(PREPARE_PY.is_file(), "packaging/arch/prepare.py is not shipped in source tarballs")
class ArchPrepareTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.prepare = _load_prepare()

    # Bugs caught: 0, False positives: 0
    def test_resolve_pkgver_pkgrel_valid_cases(self):
        cases = [
            ("ordinary_no_tag", "0.14.1", None, None, {}, ("0.14.1", "1")),
            ("explicit_pkgrel_no_tag", "0.14.1", None, "3", {}, ("0.14.1", "3")),
            ("env_pkgrel_no_tag", "0.14.1", None, None, {"PKGBUILD_PKGREL": "2"}, ("0.14.1", "2")),
            (
                "ordinary_tag",
                "0.14.1",
                "v0.14.1",
                None,
                {"PKGBUILD_PKGREL": "1", "PKGBUILD_PKGVER": "0.14.1"},
                ("0.14.1", "1"),
            ),
            (
                "rebuild_tag_with_matching_env",
                "0.14.1",
                "v0.14.1-2",
                None,
                {"PKGBUILD_PKGREL": "2", "PKGBUILD_PKGVER": "0.14.1"},
                ("0.14.1", "2"),
            ),
            ("rebuild_tag_default_pkgrel", "0.14.1", "v0.14.1-3", None, {}, ("0.14.1", "3")),
            ("hyphenated_prerelease_no_tag", "0.15.0-rc.1", None, None, {}, ("0.15.0rc1", "1")),
            (
                "hyphenated_prerelease_with_tag",
                "0.15.0-rc.1",
                "v0.15.0-rc.1",
                None,
                {"PKGBUILD_PKGVER": "0.15.0rc1"},
                ("0.15.0rc1", "1"),
            ),
            ("pep440_compact_prerelease_with_tag", "0.15.0rc1", "v0.15.0-rc.1", None, {}, ("0.15.0rc1", "1")),
            (
                "pep440_short_prerelease_with_tag",
                "0.15.0a1",
                "v0.15.0-alpha.1",
                None,
                {"PKGBUILD_PKGVER": "0.15.0alpha1"},
                ("0.15.0alpha1", "1"),
            ),
        ]
        for label, version, tag, pkgrel, env, expected in cases:
            with self.subTest(label):
                with mock.patch.dict(os.environ, env, clear=True):
                    self.assertEqual(
                        self.prepare.resolve_pkgver_pkgrel(version, tag=tag, pkgrel=pkgrel),
                        expected,
                    )

    # Bugs caught: 0, False positives: 0
    def test_resolve_pkgver_pkgrel_rejects_invalid_and_conflicting_inputs(self):
        cases = [
            ("unsupported_hyphenated_version", "0.15.0-foo", None, None, {}, "Unsupported pacman version"),
            ("rebuild_tag_pkgrel_1", "0.14.1", "v0.14.1-1", None, {}, "Unsupported release tag"),
            ("rebuild_tag_pkgrel_0", "0.14.1", "v0.14.1-0", None, {}, "Unsupported release tag"),
            ("ordinary_tag_mismatch", "0.14.1", "v0.14.2", None, {}, "does not match project version"),
            (
                "hyphenated_prerelease_tag_mismatch_preserves_version",
                "0.15.0-alpha.1",
                "v0.15.0-beta.1",
                None,
                {},
                "0.15.0-alpha.1",
            ),
            ("conflicting_cli_pkgrel", "0.14.1", "v0.14.1-2", "3", {}, "Explicit pkgrel"),
            ("conflicting_env_pkgrel", "0.14.1", "v0.14.1", None, {"PKGBUILD_PKGREL": "2"}, "Explicit pkgrel"),
            ("conflicting_env_pkgver", "0.14.1", "v0.14.1", None, {"PKGBUILD_PKGVER": "0.14.2"}, "PKGBUILD_PKGVER"),
            ("invalid_env_pkgrel", "0.14.1", None, None, {"PKGBUILD_PKGREL": "0"}, "Unsupported pkgrel"),
        ]
        for label, version, tag, pkgrel, env, pattern in cases:
            with self.subTest(label):
                with mock.patch.dict(os.environ, env, clear=True):
                    with self.assertRaisesRegex(ValueError, pattern):
                        self.prepare.resolve_pkgver_pkgrel(version, tag=tag, pkgrel=pkgrel)

    # Bugs caught: 0, False positives: 0
    def test_revision_precedence_with_git_and_source_revision_file(self):
        env_sha = "a" * 40
        stale_sha = "b" * 40
        git_sha = "c" * 40
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".source-revision").write_text(stale_sha + "\n")
            (root / ".git").mkdir()

            with mock.patch.object(self.prepare, "ROOT", root), \
                    mock.patch.object(self.prepare, "_git", side_effect=lambda *a: (git_sha + "\n") if a[0] == "rev-parse" else ""):
                with mock.patch.dict(os.environ, {"SOURCE_REVISION": env_sha}, clear=True):
                    self.assertEqual(self.prepare.revision(), env_sha)

                # Inside a Git checkout, a stale .source-revision file must not override git HEAD.
                with mock.patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(self.prepare.revision(), git_sha)

            # Outside a Git checkout (e.g., arch-build prepare export), fall back to .source-revision.
            (root / ".git").rmdir()
            with mock.patch.object(self.prepare, "ROOT", root), \
                    mock.patch.object(self.prepare, "_git", return_value=None), \
                    mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(self.prepare.revision(), stale_sha)
