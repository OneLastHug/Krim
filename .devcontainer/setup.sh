#!/usr/bin/env bash
set -euo pipefail

# Prebuild-safe setup: install uv and sync locked Python dependencies only.
# Per-instance keys and demo accounts are generated later in start.sh so they
# are never baked into a shared Codespaces Prebuild snapshot.
if ! command -v uv >/dev/null 2>&1; then
  python3 -m pip install --user --no-cache-dir uv
  export PATH="${HOME}/.local/bin:${PATH}"
fi

uv sync --locked --python 3.12 --extra personal-mcp
