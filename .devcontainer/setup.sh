#!/usr/bin/env bash
set -euo pipefail

# Prebuild-safe setup: install uv and sync frozen Python dependencies only.
# Per-instance keys and demo accounts are generated later in start.sh so they
# are never baked into a shared Codespaces Prebuild snapshot.
if ! command -v uv >/dev/null 2>&1; then
  python3 -m pip install --user --no-cache-dir uv
  export PATH="${HOME}/.local/bin:${PATH}"
fi

uv sync --frozen --python 3.12 --extra personal-mcp

# Show preview URL and per-codespace login key automatically in interactive shells.
BASHRC="${HOME}/.bashrc"
MARKER="# krim-codespace-banner"
if [ -f "${BASHRC}" ] && ! grep -q "${MARKER}" "${BASHRC}"; then
  cat >> "${BASHRC}" <<'EOF'

# krim-codespace-banner
if [ -t 1 ] && [ -f "${HOME}/.krim/demo-login-key.txt" ]; then
  echo ""
  echo "================================================================"
  echo "  Krim Agent Codespace 已就绪"
  if [ -n "${CODESPACE_NAME:-}" ] && [ -n "${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN:-}" ]; then
    echo "  预览地址: https://${CODESPACE_NAME}-8765.${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN}/ui/"
  else
    echo "  预览地址: http://127.0.0.1:8765/ui/ （或在「端口」面板打开 8765）"
  fi
  echo "  本次专属登录密钥: $(cat "${HOME}/.krim/demo-login-key.txt")"
  echo "  登录后在「接入与模型」填写你自己的模型端点与 API Key 即可对话。"
  echo "================================================================"
  echo ""
fi
EOF
fi
