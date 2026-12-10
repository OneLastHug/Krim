#!/usr/bin/env bash
set -euo pipefail

export PATH="${HOME}/.local/bin:${PATH}"

KRIM_HOME="$(python3 -c 'from pathlib import Path; print((Path.home().resolve() / ".krim"))')"
KRIM_CFG="${KRIM_HOME}/krim.yaml"
KRIM_DB="${KRIM_HOME}/.data/krim-agent.db"
VAULT_KEY="${KRIM_HOME}/vault.key"
LOGIN_KEY_FILE="${KRIM_HOME}/demo-login-key.txt"
LOG_FILE="${KRIM_HOME}/server.log"

mkdir -p "${KRIM_HOME}/.data"
chmod 700 "${KRIM_HOME}" "${KRIM_HOME}/.data"

# 1. Generate a per-codespace secret vault master key (0600, symlink-free) so
# visitors can save their own model gateway API keys in the web UI.
if [ ! -f "${VAULT_KEY}" ]; then
  uv run --locked python -c '
import os, sys
from pathlib import Path
from krim_agent.account_mcp.secrets import MasterKeyring

MasterKeyring.create(os.urandom(32)).save(Path(sys.argv[1]))
' "${VAULT_KEY}"
fi

# 2. Bootstrap a per-codespace managed admin account offline before starting the
# server. Codespaces forwards https://<name>-8765.app.github.dev with a non-local
# Host header, which requires managed auth (or api_key) to pass LocalBoundary.
if [ ! -f "${LOGIN_KEY_FILE}" ]; then
  BOOTSTRAP_JSON="$(
    uv run --locked python -m krim_agent account bootstrap \
      --database "${KRIM_DB}" \
      --display-name "Demo Admin" \
      --request-key "codespace-bootstrap-1"
  )"
  TOKEN="$(
    printf '%s' "${BOOTSTRAP_JSON}" | uv run --locked python -c '
import json, sys
data = json.load(sys.stdin)
token = data.get("token")
if not isinstance(token, str) or not token:
    raise SystemExit("bootstrap did not return a one-time login key")
print(token, end="")
'
  )"
  (
    umask 077
    printf '%s\n' "${TOKEN}" > "${LOGIN_KEY_FILE}"
  )
fi

# 3. Write a standalone config bound to 127.0.0.1:8765 (Codespaces proxies from
# loopback with X-Forwarded-Proto: https, which uvicorn trusts by default).
if [ ! -f "${KRIM_CFG}" ]; then
  cp deployment/krim.yaml.example "${KRIM_CFG}"
  uv run --locked python -c '
import sys, yaml
from pathlib import Path

cfg_path = Path(sys.argv[1])
vault_path = sys.argv[2]
cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
cfg["tools"]["personal_mcp_key_file"] = vault_path
cfg["access"]["identity_mode"] = "managed"
cfg["server"]["host"] = "127.0.0.1"
cfg["server"]["port"] = 8765
cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
' "${KRIM_CFG}" "${VAULT_KEY}"
  chmod 600 "${KRIM_CFG}"
fi

# 4. Start the Krim server in the background if not already running.
if ! pgrep -f "krim_agent serve --config ${KRIM_CFG}" >/dev/null 2>&1; then
  nohup uv run --locked python -m krim_agent serve --config "${KRIM_CFG}" >"${LOG_FILE}" 2>&1 &
  for _ in $(seq 1 30); do
    if python3 -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:8765/healthz", timeout=1)' >/dev/null 2>&1; then
      break
    fi
    sleep 1
  done
fi
