#!/usr/bin/env bash
# Stop the FreeVC Colab session and the local port forward.
set -euo pipefail

BASE_DIR="${FREEVC_BASE_DIR:-/home/ubuntu/freevc-colab}"
COLAB_CFG="$BASE_DIR/sessions.json"
COLAB_BIN="${FREEVC_COLAB_BIN:-/home/ubuntu/.local/bin/colab}"

export XDG_DATA_HOME="$BASE_DIR/.colab-keyring"
# HOME propio: colab-cli resuelve su token.json heredado con ~, no con XDG.
HOME_COLAB="$BASE_DIR/.colab-home"
export HOME="$HOME_COLAB"
mkdir -p "$HOME_COLAB"
pkill -f "freevc_forward_loop $BASE_DIR/forward.sh" 2>/dev/null || true
timeout 30 "$COLAB_BIN" --config "$COLAB_CFG" stop -s freevc 2>/dev/null || true
: > "$BASE_DIR/url.txt"
echo down > "$BASE_DIR/state"
echo "FreeVC detenido"
