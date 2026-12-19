#!/usr/bin/env bash
# Start the self-hosted FreeVC 24k server on a Colab T4 and expose it through
# Tailscale (primary, private + MagicDNS) or a Cloudflare quick tunnel
# (fallback when there is no Tailscale auth key). The free Colab plan rejects
# the SSH endpoint, so the old local forward is no longer used.
#
#   scripts/arrancar_freevc.sh              # arranca o reinicia el servidor
#   scripts/arrancar_freevc.sh login        # cambia la cuenta de Google del clonador
#   scripts/arrancar_freevc.sh whoami       # muestra la cuenta activa del clonador
#   scripts/arrancar_freevc.sh status       # cuenta, sesión y salud del servidor
#
# La cuenta del clonador es independiente de la de ComfyUI: colab-cli guarda
# su OAuth en $BASE_DIR/.colab-keyring (XDG_DATA_HOME) y usa un HOME propio,
# así que no lee ni borra el token.json heredado de ComfyUI.
set -euo pipefail

BASE_DIR="${FREEVC_BASE_DIR:-/home/ubuntu/freevc-colab}"
COLAB_CFG="$BASE_DIR/sessions.json"
COLAB_BIN="${FREEVC_COLAB_BIN:-/home/ubuntu/.local/bin/colab}"
COLAB_PY="${FREEVC_COLAB_PY:-/home/ubuntu/.local/share/uv/tools/google-colab-cli/bin/python}"
KEY_FILE="$BASE_DIR/api_key"
URL_FILE="$BASE_DIR/url.txt"
STATE_FILE="$BASE_DIR/state"
KEYRING_DIR="$BASE_DIR/.colab-keyring"
# colab-cli resuelve su token.json heredado con ~, no con XDG_DATA_HOME; sin un
# HOME propio, cualquier comando de FreeVC podría leerlo o borrarlo.
HOME_COLAB="$BASE_DIR/.colab-home"
SETTINGS_COLAB="$HOME_COLAB/.config/colab-cli/settings.json"
SCRIPT_PATH="$(readlink -f "$0")"
REPO_DIR="$(cd "$(dirname "$SCRIPT_PATH")/.." && pwd)"
SES="freevc"
# T4 es la GPU del plan gratuito; L4/G4/A100 consumen unidades de cómputo.
# Por defecto se pide T4. FREEVC_GPU permite pedir otra primero y
# FREEVC_GPU_FALLBACK (T4) se intenta UNA vez si la primera falla:
#   FREEVC_GPU=L4 ./scripts/arrancar_freevc.sh   # L4 una vez, luego T4
GPU_PRIMARY="${FREEVC_GPU:-T4}"
GPU_FALLBACK="${FREEVC_GPU_FALLBACK:-T4}"

export XDG_DATA_HOME="$KEYRING_DIR"
mkdir -p "$BASE_DIR" "$(dirname "$SETTINGS_COLAB")"
if [ ! -f "$SETTINGS_COLAB" ]; then
  # Evita el chequeo de actualizaciones de colab-cli en cada invocación.
  cat > "$SETTINGS_COLAB" <<'JSON'
{
  "update_url": "https://pypi.org/pypi/google-colab-cli/json",
  "enable_update_check": false
}
JSON
fi
C() { HOME="$HOME_COLAB" "$COLAB_BIN" --config "$COLAB_CFG" "$@"; }

usage() {
  cat <<EOF
Uso:
  $(basename "$0")             Arranca (o reinicia) FreeVC en una sesión T4.
                                 FREEVC_GPU=L4 → pide L4 una vez y si falla
                                 reintenta en T4 (FREEVC_GPU_FALLBACK).
  $(basename "$0") login       Cambia la cuenta de Google del clonador de voz.
  $(basename "$0") whoami      Muestra la cuenta activa del clonador de voz.
  $(basename "$0") status      Muestra cuenta, sesión, túnel y salud del servidor.

La cuenta del clonador es independiente de la de ComfyUI: el OAuth se guarda
en $KEYRING_DIR y colab-cli usa $HOME_COLAB como HOME.

Al arrancar, el bot lee la URL y la clave de:
  $URL_FILE
  $KEY_FILE
EOF
}

# Borra solo el token OAuth del llavero aislado de FreeVC. No toca el llavero
# global ni la cuenta de ComfyUI.
limpiar_credenciales() {
  timeout 15 env HOME="$HOME_COLAB" "$COLAB_PY" - <<'PY' 2>/dev/null || true
try:
    import keyring
    keyring.delete_password("google-colab-cli", "oauth_token")
except Exception:
    pass
PY
}

# Un token presente pero corrupto también es un problema: colab-cli no podría
# usarlo y, sin este chequeo, el arranque seguiría adelante. Comprobamos que
# tenga los campos que exige Credentials.from_authorized_user_info.
tiene_cuenta() {
  timeout 15 env HOME="$HOME_COLAB" "$COLAB_PY" - <<'PY' >/dev/null 2>&1
import json
import sys

REQUIRED = ("refresh_token", "client_id", "client_secret")

try:
    import keyring
    raw = keyring.get_password("google-colab-cli", "oauth_token")
    data = json.loads(raw) if raw else None
except Exception:
    sys.exit(1)

sys.exit(0 if isinstance(data, dict) and all(data.get(k) for k in REQUIRED) else 1)
PY
}

exigir_cuenta() {
  if tiene_cuenta; then
    return 0
  fi
  echo "❌ El clonador de voz no tiene una cuenta de Google iniciada."
  echo "   Ejecuta: $(basename "$0") login"
  echo "   La cuenta es independiente de la de ComfyUI."
  return 1
}

# Cambia la cuenta del clonador sin tocar la de ComfyUI. Antes de pedir el
# OAuth, apaga la sesión vieja (seguiría gastando cuota bajo la cuenta
# anterior) y borra el token del llavero aislado.
login_freevc() {
  echo ">> Deteniendo la sesión FreeVC de la cuenta actual (si existe)"
  if tiene_cuenta; then
    timeout 30 env HOME="$HOME_COLAB" "$COLAB_BIN" --config "$COLAB_CFG" \
      stop -s "$SES" >/dev/null 2>&1 || true
  fi
  : > "$URL_FILE"
  echo down > "$STATE_FILE"

  limpiar_credenciales
  if tiene_cuenta; then
    echo "❌ No se pudo borrar el token del llavero aislado de FreeVC."
    echo "   Revisa $KEYRING_DIR o la ruta de FREEVC_COLAB_PY."
    return 1
  fi

  echo ">> Iniciando sesión con la cuenta del clonador de voz"
  echo "   (ComfyUI conserva la suya: HOME y llavero separados)"
  C --auth oauth2 sessions
}

whoami_freevc() {
  if ! exigir_cuenta; then
    return 1
  fi
  echo "Cuenta del clonador de voz (FreeVC)"
  echo "Llavero aislado: $KEYRING_DIR"
  C whoami
}

status_freevc() {
  echo "=== Cuenta del clonador de voz (FreeVC) ==="
  if tiene_cuenta; then
    C whoami 2>/dev/null | grep -E "^(Email|Expires in):" || true
    echo
    echo "=== Sesión en Colab ==="
    C sessions || true
  else
    echo "Sin cuenta iniciada. Ejecuta: $(basename "$0") login"
  fi
  echo
  echo "=== Servidor local ==="
  local estado="down"
  if [ -f "$STATE_FILE" ]; then
    estado="$(cat "$STATE_FILE")"
  fi
  echo "Estado: $estado"
  if [ -s "$URL_FILE" ] && [ -s "$KEY_FILE" ]; then
    local url
    url="$(cat "$URL_FILE")"
    echo "URL: $url"
    if curl -fsS --max-time 5 -H "X-API-Key: $(cat "$KEY_FILE")" "$url/health" >/dev/null 2>&1; then
      echo "Salud: ✅ responde"
    else
      echo "Salud: ⚠️ sin respuesta"
    fi
  else
    echo "URL: (sin publicar)"
  fi
}

if [ "$#" -gt 0 ]; then
  case "$1" in
    -h|--help|help)
      usage
      exit 0
      ;;
    login|auth|cambiar-cuenta|cambiar)
      login_freevc
      exit $?
      ;;
    whoami|account|cuenta)
      whoami_freevc
      exit $?
      ;;
    status|estado)
      status_freevc
      exit $?
      ;;
    *)
      echo "❌ Opción desconocida: $1"
      echo
      usage
      exit 2
      ;;
  esac
fi

# Nunca heredar la cuenta de ComfyUI: si el llavero aislado no tiene un token
# válido, se pide iniciar sesión en vez de arrancar.
exigir_cuenta || exit 1

LOCK_FILE="${COLAB_GPU_LOCK:-$BASE_DIR/colab_gpu.lock}"
LOCK_WAIT="${COLAB_LOCK_WAIT:-120}"
WHISPER_DIR="${WHISPER_BASE_DIR:-/home/ubuntu/whisper-colab}"
WHISPER_BUSY_WAIT="${WHISPER_BUSY_WAIT:-60}"

whisper_busy() {
  local peer_url_file="$WHISPER_DIR/url.txt"
  local peer_key_file="$WHISPER_DIR/api_key"
  [ -s "$peer_url_file" ] && [ -s "$peer_key_file" ] || return 1
  local peer_url peer_key body
  peer_url="$(cat "$peer_url_file")"
  peer_key="$(cat "$peer_key_file")"
  body="$(curl -fsS --max-time 5 -H "X-API-Key: $peer_key" "$peer_url/health" 2>/dev/null)" || return 1
  printf '%s' "$body" | grep -Eq '"busy":[[:space:]]*true'
}

mkdir -p "$(dirname "$LOCK_FILE")"
exec 9>"$LOCK_FILE"
if ! flock -w "$LOCK_WAIT" 9; then
  echo "❌ No se pudo adquirir el lock de GPU ($LOCK_FILE) en ${LOCK_WAIT}s."
  exit 1
fi

# Esperar si Whisper está transcribiendo antes de tomar la GPU compartida.
waited=0
while whisper_busy; do
  if [ "$waited" -ge "$WHISPER_BUSY_WAIT" ]; then
    echo "⚠️ Whisper sigue ocupado tras ${WHISPER_BUSY_WAIT}s; abortando arranque de FreeVC."
    exit 1
  fi
  echo ">> Whisper ocupado; esperando 5s (${waited}/${WHISPER_BUSY_WAIT}s)"
  sleep 5
  waited=$((waited + 5))
done

[ -s "$KEY_FILE" ] || (umask 077; openssl rand -hex 24 > "$KEY_FILE")
chmod 600 "$KEY_FILE"
KEY="$(cat "$KEY_FILE")"
: > "$URL_FILE"
echo down > "$STATE_FILE"
# Limpia un forward SSH de instalaciones anteriores (el plan gratuito lo
# rechaza con 403; ahora el túnel lo pone cloudflared dentro de Colab).
pkill -f "freevc_forward_loop $BASE_DIR/forward.sh" 2>/dev/null || true

# Stop the old Seed-VC session: the free Colab account only allows one GPU.
if C sessions 2>/dev/null | grep -qF "[seedvc]"; then
  echo ">> Deteniendo la sesión Seed-VC anterior"
  C stop -s seedvc 2>/dev/null || true
fi

# Stop Whisper if running: the shared Colab account only allows one GPU.
if C sessions 2>/dev/null | grep -qF "[whisper]"; then
  echo ">> Deteniendo la sesión Whisper (GPU compartida)"
  C stop -s whisper 2>/dev/null || true
  if [ -d "$WHISPER_DIR" ]; then
    : > "$WHISPER_DIR/url.txt"
    echo down > "$WHISPER_DIR/state"
  fi
fi

if C sessions 2>/dev/null | grep -qF "[$SES]"; then
  echo ">> Reiniciando la sesión FreeVC existente"
  C stop -s "$SES" 2>/dev/null || true
fi
crear_sesion() {
  local gpu="$1"
  echo ">> Creando sesión '$SES' ($gpu)"
  timeout 300 env HOME="$HOME_COLAB" "$COLAB_BIN" --config "$COLAB_CFG" \
    new -s "$SES" --gpu "$gpu"
}

if ! crear_sesion "$GPU_PRIMARY"; then
  # Colab puede rechazar la asignación por capacidad o cuota. Un solo
  # reintento: limpiar la sesión a medias y pedir el fallback (T4 por
  # defecto). No se insiste más para no dejar el bot esperando en vano.
  echo ">> $GPU_PRIMARY no disponible; reintentando una vez en $GPU_FALLBACK"
  C stop -s "$SES" >/dev/null 2>&1 || true
  sleep 5
  if ! crear_sesion "$GPU_FALLBACK"; then
    echo "❌ Colab no creó la sesión ($GPU_PRIMARY y $GPU_FALLBACK) en 5 min cada intento."
    echo "   Suele ser capacidad temporal o una sesión vieja: prueba 'colab stop'"
    echo "   y vuelve a intentar en unos minutos."
    exit 1
  fi
fi

echo ">> Subiendo servidor"
C upload -s "$SES" "$REPO_DIR/scripts/freevc_server.py" /content/freevc_server.py
if [ -s "$BASE_DIR/ts_authkey" ]; then
  echo ">> Subiendo auth key de Tailscale"
  C upload -s "$SES" "$BASE_DIR/ts_authkey" /content/ts_authkey
fi

echo ">> Instalando y arrancando FreeVC (puede tardar varios minutos)"
# ``exec -f`` lee el archivo en ESTA máquina y manda su código al kernel
# remoto; pasarle la ruta /content/... fallaba con FileNotFoundError local.
timeout 1500 env HOME="$HOME_COLAB" "$COLAB_BIN" --config "$COLAB_CFG" exec -s "$SES" \
  -f "$REPO_DIR/scripts/freevc_colab_start.py" --timeout 1200 \
  --env "FREEVC_API_KEY=$KEY" > "$BASE_DIR/ultimo_arranque.log" 2>&1 \
  || { echo "❌ Falló el arranque; ver $BASE_DIR/ultimo_arranque.log"; tail -n 40 "$BASE_DIR/ultimo_arranque.log"; exit 1; }

# La URL la publica freevc_colab_start.py dentro de Colab: Tailscale (SERVE_URL)
# o, si no hay auth key, el quick tunnel de Cloudflare (TUNNEL_URL).
SERVE_URL="$(grep -oE 'SERVE_URL=https?://[^[:space:]]+' "$BASE_DIR/ultimo_arranque.log" | tail -n 1 | cut -d= -f2- || true)"
TUNNEL_URL="$(grep -oE 'TUNNEL_URL=https?://[^[:space:]]+' "$BASE_DIR/ultimo_arranque.log" | tail -n 1 | cut -d= -f2- || true)"
PUBLIC_URL="${SERVE_URL:-$TUNNEL_URL}"
if [ -z "$PUBLIC_URL" ]; then
  echo "❌ El servidor arrancó pero no publicó Tailscale ni Cloudflare."
  tail -n 40 "$BASE_DIR/ultimo_arranque.log"
  exit 1
fi

# MagicDNS suele resolver de inmediato; el quick tunnel puede tardar ~90 s.
echo -n ">> Verificando $PUBLIC_URL/health"
for _ in $(seq 1 90); do
  if curl -fsS --max-time 10 "$PUBLIC_URL/health" 2>/dev/null | grep -q '"model_loaded": *true'; then
    echo " ✅"
    echo "$PUBLIC_URL" > "$URL_FILE"
    echo up > "$STATE_FILE"
    echo "URL: $PUBLIC_URL | Clave: $KEY_FILE"
    exit 0
  fi
  echo -n "."
  sleep 2
done
echo; echo "⚠️ La URL no responde. Revisa $BASE_DIR/ultimo_arranque.log"
exit 1
