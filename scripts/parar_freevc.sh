#!/usr/bin/env bash
# Stop the FreeVC Colab session and the local port forward.
set -euo pipefail

BASE_DIR="/home/ubuntu/freevc-colab"
COLAB_CFG="$BASE_DIR/sessions.json"
COLAB_BIN="/home/ubuntu/.local/bin/colab"

export XDG_DATA_HOME="$BASE_DIR/.colab-keyring"
pkill -f "freevc_forward_loop" 2>/dev/null || true
"$COLAB_BIN" --config "$COLAB_CFG" stop -s freevc 2>/dev/null || true
: > "$BASE_DIR/url.txt"
echo down > "$BASE_DIR/state"
echo "FreeVC detenido"
