# Arch package

The `local-autoreviewer` package installs:
- the `local-autoreviewer` command;
- its prompts;
- four systemd **user** units: `autoreviewer.slice`, `local-autoreviewer-worker.service`, `local-autoreviewer-poll.service` and `local-autoreviewer-poll.timer`.

Installing enables nothing and creates no configuration. There is no install script. The code goes into a private directory, `/usr/lib/local-autoreviewer/`, not site-packages, so Python minor-version upgrades don't require a rebuild.

## How it is built

`prepare.py` stages a build from the checked-out source with no network access:
- a reproducible `local-autoreviewer.tar.gz` of the tracked files plus `.source-revision`;
- a `PKGBUILD` generated from `PKGBUILD.in`, with the version from `pyproject.toml`, `pkgrel=1`, and the archive's SHA-256.

With `--tag vX.Y.Z`, it refuses a tag that doesn't match `pyproject.toml`.

CI (`.github/workflows/ci.yml`) builds and verifies the package via the shared `brpjerry/workflows` `arch-package.yml` reusable workflow in clean Arch Linux containers:
1. `arch-build` (`source-mode: prepare`) runs `prepare.py`, stamps release `pkgver`/`pkgrel` onto `PKGBUILD` when supplied, and runs `makepkg` as an unprivileged user, whose `check()` runs the offline test suite (skipped with `--nocheck` on minor, patch, and Arch rebuild releases);
2. `arch-check` installs the built `.pkg.tar.zst` into a fresh Arch container, verifies `pacman -Qkk`, `.PKGINFO` license metadata, `/usr/share/doc/local-autoreviewer/source-revision`, `namcap` errors, `systemd-analyze --user verify`, and that no units were auto-enabled;
3. `check.sh` runs as an unprivileged `tester` user from `/tmp` to verify expected installed files, Python syntax/imports outside the source tree, `config.example.toml` via `local-autoreviewer config-check`, and that no user config or state was created.

For a quick build on an Arch machine without containers:

```sh
python packaging/arch/prepare.py /tmp/local-autoreviewer-pkg
cd /tmp/local-autoreviewer-pkg && makepkg -si
```

This always builds package release 1. To reproduce an Arch rebuild tag `vX.Y.Z-N` locally, set `pkgrel=N` in the staged `PKGBUILD` before `makepkg -si`, as the release workflow does; otherwise pacman and the worker see the same `X.Y.Z-1` as the original release.

## Releases

Pushing a tag `vX.Y.Z`, an Arch packaging rebuild `vX.Y.Z-N` (`N >= 2`), or a prerelease such as `vX.Y.Z-rc.1` that matches `version` in `pyproject.toml` runs `.github/workflows/release.yml`. It validates the tag and release notes via `release-preflight.yml`, runs the CI workflow, and publishes the GitHub release via `release-publish.yml`. Major releases (`vX.0.0`) and prereleases run the full CI (Python test matrix plus Arch package build with `check()` and package verification). Minor, patch, and Arch rebuild releases skip the Python test matrix and `makepkg check()`, building and verifying the package only after preflight confirms a green CI run for the tagged commit or its merged PR (pass `-f run-ci=true` on manual dispatch to force the full CI run):
- notes from `release-notes/<tag>.md`;
- `local-autoreviewer-<pkgver>-<pkgrel>-any.pkg.tar.zst`;
- unified `SHA256SUMS`.

To publish an existing or historical tag manually so the workflow definition and packaging scripts match that tag's revision, run:

```sh
gh workflow run release.yml --ref "$tag" -f tag="$tag"
```

## Upgrades and rollback

- **Upgrade:** install a newer package. The running worker notices that `/usr/share/local-autoreviewer/VERSION` changed, exits once it is idle, and `Restart=always` brings it back on the new code. The poller always runs the installed version.
- **Roll back:** `pacman -U` an older package. The database schema only grows. If a build finds a schema newer than it supports, it refuses to run and says why; it never rewrites the database.
