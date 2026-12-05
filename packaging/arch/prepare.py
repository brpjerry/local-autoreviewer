# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage a makepkg build of this checkout, without fetching anything."""

import argparse
import gzip
import hashlib
import io
import os
import re
import subprocess
import tarfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Everything the package or its check() needs; nothing else is shipped in the source archive. tools/replay is
# only for check(): its tests load it. The package doesn't install it.
INCLUDE = ("bin/", "src/", "prompts/", "systemd/", "tests/", "docs/", "config.example.toml",
           "README.md", "LICENSE", "tools/replay")

NORMAL_TAG_RE = re.compile(r"^v(?P<ver>[0-9]+(?:\.[0-9]+)*)\Z")
ARCH_REBUILD_TAG_RE = re.compile(r"^v(?P<ver>[0-9]+(?:\.[0-9]+)*)-(?P<pkgrel>[2-9]|[1-9][0-9]+)\Z")
PRERELEASE_TAG_RE = re.compile(r"^v(?P<ver>[0-9]+(?:\.[0-9]+)*)-(?P<pre>(?:alpha|beta|rc)(?:\.[0-9]+|[0-9]+)?)\Z")
PKGREL_RE = re.compile(r"^[1-9][0-9]*(?:\.[0-9]+)?\Z")


def _git(*args):
    proc = subprocess.run(["git", "-c", "safe.directory=*", "-C", str(ROOT), *args],
                          capture_output=True, text=True)
    return proc.stdout if proc.returncode == 0 else None


def source_files():
    """Tracked and new-but-not-ignored files; falls back to a walk outside a Git checkout."""
    listing = _git("ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if listing is not None:
        names = [name for name in listing.split("\0") if name]
    else:
        names = [str(path.relative_to(ROOT)) for path in ROOT.rglob("*")
                 if path.is_file() and ".git" not in path.parts and "__pycache__" not in path.parts]
    return sorted(name for name in names
                  if name.startswith(INCLUDE) and (ROOT / name).is_file() and "__pycache__" not in name)


def revision():
    env_rev = os.environ.get("SOURCE_REVISION", "").strip()
    if env_rev:
        return env_rev
    rev_file = ROOT / ".source-revision"
    if not (ROOT / ".git").exists() and rev_file.is_file():
        file_rev = rev_file.read_text().strip()
        if file_rev:
            return file_rev
    head = _git("rev-parse", "HEAD")
    if not head:
        return "unknown"
    dirty = _git("status", "--porcelain", "--untracked-files=no")
    return head.strip() + ("-dirty" if dirty else "")


def _pep440_variants(ver, pre):
    compact = pre.replace(".", "")
    variants = {f"{ver}-{pre}", f"{ver}{compact}"}
    for prefix, short in (("alpha", "a"), ("beta", "b"), ("rc", "rc")):
        if compact.startswith(prefix):
            suffix = compact[len(prefix):]
            variants.add(f"{ver}{short}{suffix}" if suffix else f"{ver}{short}0")
    return variants


def resolve_pkgver_pkgrel(version, tag=None, pkgrel=None):
    if pre_match := PRERELEASE_TAG_RE.fullmatch(f"v{version}"):
        pkgver = f"{pre_match.group('ver')}{pre_match.group('pre').replace('.', '')}"
    else:
        pkgver = version

    if not re.fullmatch(r"[0-9][A-Za-z0-9.]*", pkgver):
        raise ValueError(f"Unsupported pacman version: {version!r}")

    explicit_pkgrel = pkgrel if pkgrel is not None else (os.environ.get("PKGBUILD_PKGREL", "").strip() or None)
    if explicit_pkgrel is not None and not PKGREL_RE.match(explicit_pkgrel):
        raise ValueError(f"Unsupported pkgrel: {explicit_pkgrel!r}")

    resolved_pkgrel = explicit_pkgrel or "1"

    if tag is not None:
        match = NORMAL_TAG_RE.match(tag)
        if match:
            if match.group("ver") != version:
                raise ValueError(f"Release tag {tag!r} does not match project version {version!r}")
            expected_pkgrel = "1"
        elif match := ARCH_REBUILD_TAG_RE.match(tag):
            if match.group("ver") != version:
                raise ValueError(f"Release tag {tag!r} does not match project version {version!r}")
            expected_pkgrel = match.group("pkgrel")
        elif match := PRERELEASE_TAG_RE.match(tag):
            ver, pre = match.group("ver"), match.group("pre")
            if version not in _pep440_variants(ver, pre):
                raise ValueError(f"Release tag {tag!r} does not match project version {version!r}")
            pkgver = f"{ver}{pre.replace('.', '')}"
            expected_pkgrel = "1"
        else:
            raise ValueError(f"Unsupported release tag {tag!r} for project version {version!r}")

        if explicit_pkgrel is not None and explicit_pkgrel != expected_pkgrel:
            raise ValueError(f"Explicit pkgrel {explicit_pkgrel!r} does not match tag {tag!r} (expected {expected_pkgrel!r})")
        resolved_pkgrel = expected_pkgrel

    env_pkgver = os.environ.get("PKGBUILD_PKGVER", "").strip()
    if env_pkgver and env_pkgver != pkgver:
        raise ValueError(f"PKGBUILD_PKGVER {env_pkgver!r} does not match resolved pkgver {pkgver!r}")

    return pkgver, resolved_pkgrel


def prepare(destination, tag=None, pkgrel=None):
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    pkgver, resolved_pkgrel = resolve_pkgver_pkgrel(version, tag=tag, pkgrel=pkgrel)
    mtime = int(os.environ.get("SOURCE_DATE_EPOCH") or _git("log", "-1", "--format=%ct") or 0)

    def add(archive, name, data, mode):
        info = tarfile.TarInfo(f"local-autoreviewer/{name}")
        info.size, info.mode, info.mtime = len(data), mode, mtime
        info.uid = info.gid = 0
        info.uname = info.gname = "root"
        archive.addfile(info, io.BytesIO(data))

    destination.mkdir(parents=True, exist_ok=True)
    archive_path = destination / "local-autoreviewer.tar.gz"
    with open(archive_path, "wb") as raw:
        # mtime=0 in the gzip header keeps the archive reproducible.
        with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz, tarfile.open(fileobj=gz, mode="w") as archive:
            for name in source_files():
                path = ROOT / name
                add(archive, name, path.read_bytes(), 0o755 if os.access(path, os.X_OK) else 0o644)
            add(archive, ".source-revision", (revision() + "\n").encode(), 0o644)

    recipe = (ROOT / "packaging/arch/PKGBUILD.in").read_text()
    for key, value in {"VERSION": pkgver,
                       "PKGREL": resolved_pkgrel,
                       "SHA256": hashlib.sha256(archive_path.read_bytes()).hexdigest()}.items():
        recipe = recipe.replace(f"@{key}@", value)
    (destination / "PKGBUILD").write_text(recipe)
    return f"{pkgver}-{resolved_pkgrel}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--tag", help="require an exact match with the release version (supports vX.Y.Z, vX.Y.Z-N, vX.Y.Z-rc.N)")
    parser.add_argument("--pkgrel", help="Arch package release number (defaults to PKGBUILD_PKGREL or 1)")
    args = parser.parse_args()
    print(f"Staged local-autoreviewer {prepare(args.destination, args.tag, args.pkgrel)} in {args.destination}")
