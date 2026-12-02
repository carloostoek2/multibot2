#!/usr/bin/env bash
# Start the self-hosted FreeVC 24k server on a Colab T4 and expose it locally.
#
#   scripts/arrancar_freevc.sh
#
# The bot reads the URL and key from:
#   /home/ubuntu/freevc-colab/url.txt
#   /home/ubuntu/freevc-colab/api_key
set -euo pipefail

BASE_DIR="/home/ubuntu/freevc-colab"
COLAB_CFG="$BASE_DIR/sessions.json"
COLAB_BIN="/home/ubuntu/.local/bin/colab"
KEY_FILE="$BASE_DIR/api_key"
URL_FILE="$BASE_DIR/url.txt"
STATE_FILE="$BASE_DIR/state"
LOCAL_PORT=8766
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SES="freevc"

export XDG_DATA_HOME="$BASE_DIR/.colab-keyring"
mkdir -p "$BASE_DIR"
C() { "$COLAB_BIN" --config "$COLAB_CFG" "$@"; }

[ -s "$KEY_FILE" ] || (umask 077; openssl rand -hex 24 > "$KEY_FILE")
chmod 600 "$KEY_FILE"
KEY="$(cat "$KEY_FILE")"
: > "$URL_FILE"
echo down > "$STATE_FILE"

# Stop the old Seed-VC session: the free Colab account only allows one GPU.
if C sessions 2>/dev/null | grep -qF "[seedvc]"; then
  echo ">> Deteniendo la sesión Seed-VC anterior"
  C stop -s seedvc 2>/dev/null || true
fi

if C sessions 2>/dev/null | grep -qF "[$SES]"; then
  echo ">> Reiniciando la sesión FreeVC existente"
  C stop -s "$SES" 2>/dev/null || true
fi
echo ">> Creando sesión '$SES' (T4)"
timeout 300 "$COLAB_BIN" --config "$COLAB_CFG" new -s "$SES" --gpu T4 \
  || { echo "❌ Colab no creó la sesión T4 en 5 min"; exit 1; }

echo ">> Subiendo servidor y lanzador"
C upload -s "$SES" "$REPO_DIR/scripts/freevc_server.py" /content/freevc_server.py
C upload -s "$SES" "$REPO_DIR/scripts/freevc_colab_start.py" /content/freevc_colab_start.py

echo ">> Instalando y arrancando FreeVC (puede tardar varios minutos)"
timeout 1500 "$COLAB_BIN" --config "$COLAB_CFG" exec -s "$SES" \
  -f /content/freevc_colab_start.py --timeout 1200 \
  --env "FREEVC_API_KEY=$KEY" > "$BASE_DIR/ultimo_arranque.log" 2>&1 \
  || { echo "❌ Falló el arranque; ver $BASE_DIR/ultimo_arranque.log"; tail -n 40 "$BASE_DIR/ultimo_arranque.log"; exit 1; }

# SSH proxy with the same token refresh as the old Colab setup.
cat > "$BASE_DIR/freevc_ssh_proxy.sh" <<'PROXY'
#!/usr/bin/env bash
set -euo pipefail
export XDG_DATA_HOME="/home/ubuntu/freevc-colab/.colab-keyring"
CFG="/home/ubuntu/freevc-colab/sessions.json"
SES="freevc"
COLAB_BIN="/home/ubuntu/.local/bin/colab"
COLAB_PY="/home/ubuntu/.local/share/uv/tools/google-colab-cli/bin/python"
"$COLAB_BIN" --config "$CFG" sessions 2>/dev/null | grep -qF "[$SES]" || { echo "[proxy] sesión $SES no existe" >&2; exit 1; }
"$COLAB_PY" /home/ubuntu/freevc-colab/refresh_runtime_token.py --config "$CFG" --session "$SES" >&2 || true
exec "$COLAB_BIN" --config "$CFG" ssh --proxy-mode -s "$SES" -i /home/ubuntu/.ssh/id_ed25519 "$@"
PROXY
chmod 700 "$BASE_DIR/freevc_ssh_proxy.sh"

cat > "$BASE_DIR/forward.sh" <<FWD
#!/usr/bin/env bash
export XDG_DATA_HOME="$BASE_DIR/.colab-keyring"
while true; do
  if ! "$COLAB_BIN" --config "$COLAB_CFG" sessions 2>/dev/null | grep -qF "[$SES]"; then
    echo "\$(date -Is) sesión $SES ya no existe; termina el forward"; exit 0
  fi
  rm -f "$BASE_DIR/ssh_freevc.sock"
  ssh -N -M -S "$BASE_DIR/ssh_freevc.sock" -L 127.0.0.1:$LOCAL_PORT:127.0.0.1:8000 \\
    -o "ProxyCommand=$BASE_DIR/freevc_ssh_proxy.sh" \\
    -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR \\
    -o ServerAliveInterval=25 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes \\
    -i /home/ubuntu/.ssh/id_ed25519 root@colab-runtime
  echo "\$(date -Is) forward caído (código \$?), reconectando en 5 s"
  sleep 5
done
FWD
chmod 700 "$BASE_DIR/forward.sh"
pkill -f "freevc_forward_loop" 2>/dev/null || true
nohup bash -c "exec -a freevc_forward_loop $BASE_DIR/forward.sh" >> "$BASE_DIR/forward.log" 2>&1 &
echo $! > "$BASE_DIR/forward.pid"

URL="http://127.0.0.1:$LOCAL_PORT"
echo -n ">> Verificando $URL/health"
for _ in $(seq 1 30); do
  if curl -fsS --max-time 5 -H "X-API-Key: $KEY" "$URL/health" 2>/dev/null | grep -q '"model_loaded": *true'; then
    echo " ✅"
    echo "$URL" > "$URL_FILE"
    echo up > "$STATE_FILE"
    echo "URL: $URL | Clave: $KEY_FILE"
    exit 0
  fi
  echo -n "."
  sleep 2
done
echo; echo "⚠️ /health no responde. Revisa $BASE_DIR/forward.log o $BASE_DIR/ultimo_arranque.log"
exit 1
