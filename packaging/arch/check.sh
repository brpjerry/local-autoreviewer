#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# App-specific checks for an installed local-autoreviewer package.
# Executed by brpjerry/workflows/actions/arch-check as unprivileged tester from /tmp.
set -euo pipefail

expected=(
    /usr/bin/local-autoreviewer
    /usr/lib/local-autoreviewer/local_autoreviewer/__main__.py
    /usr/share/local-autoreviewer/prompts/review.md
    /usr/share/local-autoreviewer/prompts/review.schema.json
    /usr/share/local-autoreviewer/prompts/followup.md
    /usr/share/local-autoreviewer/prompts/duplicates.md
    /usr/share/local-autoreviewer/prompts/duplicates.schema.json
    /usr/share/local-autoreviewer/VERSION
    /usr/lib/systemd/user/autoreviewer.slice
    /usr/lib/systemd/user/local-autoreviewer-worker.service
    /usr/lib/systemd/user/local-autoreviewer-poll.service
    /usr/lib/systemd/user/local-autoreviewer-poll.timer
    /usr/share/doc/local-autoreviewer/config.example.toml
    /usr/share/doc/local-autoreviewer/README.md
)
for path in "${expected[@]}"; do
    test -f "$path" || { echo "missing installed file: $path" >&2; exit 1; }
done
test -x /usr/bin/local-autoreviewer

# Run outside any checkout so a missing packaged file cannot be masked by the source tree.
cd /tmp
python -I - <<'PY'
import ast
import sys
from pathlib import Path
root = Path('/usr/lib/local-autoreviewer')
for path in root.rglob('*.py'):
    ast.parse(path.read_text(), filename=str(path))
sys.path.insert(0, str(root))
from local_autoreviewer import __main__, paths, pipeline, worker  # noqa: F401
assert paths.share_dir() == Path('/usr/share/local-autoreviewer'), paths.share_dir()
assert (paths.prompts_dir() / 'review.md').is_file()
assert paths.read_version() != 'dev'
PY

local-autoreviewer --help >/dev/null
LOCAL_AUTOREVIEWER_CONFIG=/usr/share/doc/local-autoreviewer/config.example.toml \
    local-autoreviewer config-check

# Installing and config-check create no configuration, state or enabled units.
test ! -e "$HOME/.config/local-autoreviewer"
test ! -e "$HOME/.local/state/local-autoreviewer"
test ! -e /etc/systemd/user/default.target.wants/local-autoreviewer-worker.service
echo "package checks passed: $(cat /usr/share/local-autoreviewer/VERSION)"
