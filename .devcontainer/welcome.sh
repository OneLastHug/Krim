#!/usr/bin/env bash
set -euo pipefail

KRIM_HOME="$(python3 -c 'from pathlib import Path; print((Path.home().resolve() / ".krim"))')"
LOGIN_KEY_FILE="${KRIM_HOME}/demo-login-key.txt"
LOG_FILE="${KRIM_HOME}/server.log"

bash .devcontainer/start.sh

echo ""
echo "================================================================"
echo "  Krim Agent Codespace 已就绪"
echo "================================================================"
if [ -n "${CODESPACE_NAME:-}" ] && [ -n "${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN:-}" ]; then
  echo "  预览地址: https://${CODESPACE_NAME}-8765.${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN}/ui/"
else
  echo "  预览地址: http://127.0.0.1:8765/ui/ （或在 Ports 面板打开 8765 端口）"
fi
if [ -f "${LOGIN_KEY_FILE}" ]; then
  echo "  本次专属登录密钥: $(cat "${LOGIN_KEY_FILE}")"
fi
echo "  服务日志: ${LOG_FILE}"
echo "  提示: 登录后在「接入与模型」填写你自己的模型端点与 API Key 即可对话。"
echo "================================================================"
echo ""
