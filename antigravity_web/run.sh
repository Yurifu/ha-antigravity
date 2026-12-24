#!/usr/bin/env bash
set -euo pipefail

# Asegurar directorios persistentes en /data
export HOME="/data"
export PATH="/usr/local/bin:/data/.local/bin:${PATH}"
# Evitar bloqueos intentando conectar a un keyring gráfico inexistente
unset DBUS_SESSION_BUS_ADDRESS || true

mkdir -p /data/.gemini /data/uploads /data/state

# Verificar si agy está instalado; si por alguna razón falta en /usr/local/bin, intentar descargarlo
if ! command -v agy >/dev/null 2>&1; then
  echo "[Antigravity Web] agy no encontrado en PATH, intentando instalar..."
  curl -fsSL https://antigravity.google/cli/install.sh | bash || true
  if [ -x /data/.local/bin/agy ]; then
    ln -sf /data/.local/bin/agy /usr/local/bin/agy
  fi
fi

# Leer opciones del add-on si existen
OPTIONS_FILE="/data/options.json"
if [ -f "${OPTIONS_FILE}" ]; then
  export AGY_WORKSPACE_DIR="$(jq -r '.workspace_dir // "/config"' "${OPTIONS_FILE}")"
  export AGY_MODEL="$(jq -r '.model // ""' "${OPTIONS_FILE}")"
  export AGY_PERMISSION_MODE="$(jq -r '.permission_mode // "default"' "${OPTIONS_FILE}")"
  export AGY_MAX_UPLOAD_MB="$(jq -r '.max_upload_mb // 15' "${OPTIONS_FILE}")"
  export AGY_LOG_LEVEL="$(jq -r '.log_level // "info"' "${OPTIONS_FILE}")"
else
  export AGY_WORKSPACE_DIR="/config"
  export AGY_MODEL=""
  export AGY_PERMISSION_MODE="default"
  export AGY_MAX_UPLOAD_MB="15"
  export AGY_LOG_LEVEL="info"
fi

echo "[Antigravity Web] Iniciando servidor web en puerto 8099..."
echo "[Antigravity Web] Workspace: ${AGY_WORKSPACE_DIR}"
echo "[Antigravity Web] HOME persistente: ${HOME}"
if command -v agy >/dev/null 2>&1; then
  echo "[Antigravity Web] agy: $(command -v agy)"
  agy --version 2>/dev/null || true
else
  echo "[Antigravity Web] ADVERTENCIA: agy CLI no está disponible todavía."
fi

exec /opt/venv/bin/python /opt/antigravity/app/server.py
