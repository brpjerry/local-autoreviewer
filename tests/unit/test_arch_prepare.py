# SPDX-License-Identifier: GPL-3.0-or-later
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import ROOT

PREPARE_PY = ROOT / "packaging/arch/prepare.py"


# The package's source archive leaves packaging/ out, so check() skips these.
@unittest.skipUnless(PREPARE_PY.is_file(), "packaging/arch/prepare.py is only in a checkout")
class ArchPrepareTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("arch_prepare", PREPARE_PY)
        cls.prepare = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.prepare)

    # Bugs caught: 0, False positives: 0
    def test_pacman_version(self):
        for version, pkgver in (("0.14.1", "0.14.1"), ("0.15.0-rc.2", "0.15.0rc2"), ("0.15.0-rc2", "0.15.0rc2"),
                                ("0.15.0-rc", "0.15.0rc"), ("0.15.0-alpha.1", "0.15.0alpha1"),
                                ("0.15.0rc1", "0.15.0rc1")):
            with self.subTest(version=version):
                self.assertEqual(self.prepare.pacman_version(version), pkgver)
        for version in ("0.15.0rc1-rc.2", "0.15.0-foo", "0.15.0-rc.x", "v0.15.0", "0.15.0-1"):
            with self.subTest(version=version):
                with self.assertRaisesRegex(ValueError, "Unsupported pacman version"):
                    self.prepare.pacman_version(version)

    # Bugs caught: 0, False positives: 0
    def test_revision_prefers_the_environment_then_git_then_the_marker(self):
        env_sha, marker_sha, git_sha = "a" * 40, "b" * 40, "c" * 40
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".source-revision").write_text(marker_sha + "\n")
            (root / ".git").mkdir()
            with mock.patch.object(self.prepare, "ROOT", root), \
                    mock.patch.object(self.prepare, "_git",
                                      side_effect=lambda *args: git_sha + "\n" if args[0] == "rev-parse" else ""):
                with mock.patch.dict(os.environ, {"SOURCE_REVISION": env_sha}, clear=True):
                    self.assertEqual(self.prepare.revision(), env_sha)
                with mock.patch.dict(os.environ, {}, clear=True):  # a stale marker in a checkout loses to HEAD
                    self.assertEqual(self.prepare.revision(), git_sha)
            (root / ".git").rmdir()  # an exported tree, as the shared build stages it
            with mock.patch.object(self.prepare, "ROOT", root), \
                    mock.patch.object(self.prepare, "_git", return_value=None), \
                    mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(self.prepare.revision(), marker_sha)


if __name__ == "__main__":
    unittest.main()
