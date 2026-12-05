# Arch package

The `local-autoreviewer` package installs:
- the `local-autoreviewer` command;
- its prompts;
- four systemd **user** units: `autoreviewer.slice`, `local-autoreviewer-worker.service`, `local-autoreviewer-poll.service` and `local-autoreviewer-poll.timer`.

Installing enables nothing and creates no configuration. There is no install script. The code goes into a private directory, `/usr/lib/local-autoreviewer/`, not site-packages, so Python minor-version upgrades don't require a rebuild.

## How it is built

`prepare.py` stages a build from the checked-out source with no network access:
- a reproducible `local-autoreviewer.tar.gz` of the tracked files plus `.source-revision`;
- a `PKGBUILD` generated from `PKGBUILD.in`, with the version from `pyproject.toml`, the package release (`--pkgrel` / `PKGBUILD_PKGREL`, defaulting to `1`), and the archive's SHA-256.

With `--tag`, it accepts release tags `vX.Y.Z`, Arch rebuilds `vX.Y.Z-N` starting at `N=2`, and prereleases such as `vX.Y.Z-rc.1`, refusing any tag that doesn't match the version.

CI (`.github/workflows/ci.yml`) builds and verifies the package using the shared `brpjerry/workflows` `arch-build` and `arch-check` composite actions in clean Arch Linux containers:
1. `arch-build` (`source-mode: prepare`) runs `prepare.py` and `makepkg` as an unprivileged user, whose `check()` runs the offline test suite;
2. `arch-check` installs the built `.pkg.tar.zst` into a fresh Arch container, verifies `pacman -Qkk`, `.PKGINFO` license metadata, `/usr/share/doc/local-autoreviewer/source-revision`, `namcap` errors, `systemd-analyze --user verify`, and that no units were auto-enabled;
3. `check.sh` runs as an unprivileged `tester` user from `/tmp` to verify expected installed files, Python syntax/imports outside the source tree, `config.example.toml` via `local-autoreviewer config-check`, and that no user config or state was created.

For a quick build on an Arch machine without containers:

```sh
python packaging/arch/prepare.py /tmp/local-autoreviewer-pkg
cd /tmp/local-autoreviewer-pkg && makepkg -si
```

## Releases

Pushing a tag `vX.Y.Z`, an Arch packaging rebuild `vX.Y.Z-N` (`N >= 2`), or a prerelease such as `vX.Y.Z-rc.1` that matches `version` in `pyproject.toml` runs `.github/workflows/release.yml`. It validates the tag and release notes via `preflight`, runs the full CI workflow (Python test matrix plus Arch package build and verification), and publishes the GitHub release via `publish-release`:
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
