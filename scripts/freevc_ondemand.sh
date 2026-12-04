#!/usr/bin/env bash
# On-demand starter for the self-hosted FreeVC Colab session.
#
# The bot touches $FREEVC_START_REQUEST_FILE when it needs the motor; this
# daemon notices it, launches scripts/arrancar_freevc.sh (which writes the
# down/starting/up state the bot polls) and keeps serving. A failed start does
# not retry for FREEVC_ONDEMAND_COOLDOWN seconds, so a capacity refusal does
# not hammer Colab.
set -uo pipefail

BASE_DIR="${FREEVC_BASE_DIR:-/home/ubuntu/freevc-colab}"
START_REQUEST="${FREEVC_START_REQUEST_FILE:-$BASE_DIR/start_request}"
STATE_FILE="${FREEVC_STATE_FILE:-$BASE_DIR/state}"
URL_FILE="$BASE_DIR/url.txt"
KEY_FILE="$BASE_DIR/api_key"
LOG="${FREEVC_ONDEMAND_LOG:-$BASE_DIR/ondemand.log}"
POLL="${FREEVC_ONDEMAND_POLL:-2}"
COOLDOWN="${FREEVC_ONDEMAND_COOLDOWN:-300}"
SCRIPT="$(dirname "$(readlink -f "$0")")/arrancar_freevc.sh"

mkdir -p "$BASE_DIR"

log() { printf '%s %s\n' "$(date -Is)" "$*" >> "$LOG"; }

# The state file can say "up" after Colab killed the session, so the daemon
# trusts /health (through the local SSH forward), not the word alone.
healthy() {
  [ -s "$URL_FILE" ] && [ -s "$KEY_FILE" ] || return 1
  curl -fsS --max-time 5 -H "X-API-Key: $(cat "$KEY_FILE")" \
    "$(cat "$URL_FILE")/health" 2>/dev/null | grep -q '"model_loaded": *true'
}

run_start() {
  log "start_request recibido: arrancando FreeVC"
  echo starting > "$STATE_FILE"
  if "$SCRIPT" >> "$LOG" 2>&1; then
    log "FreeVC arriba"
    return 0
  fi
  log "arranque falló; cooldown ${COOLDOWN}s"
  echo down > "$STATE_FILE"
  return 1
}

log "daemon iniciado (poll=${POLL}s, cooldown=${COOLDOWN}s)"
last_failure=0
while true; do
  if [ ! -e "$START_REQUEST" ]; then
    sleep "$POLL"
    continue
  fi
  rm -f "$START_REQUEST"
  if healthy; then
    log "ya está sano; nada que hacer"
    continue
  fi
  now=$(date +%s)
  if [ $((now - last_failure)) -lt "$COOLDOWN" ]; then
    log "en cooldown tras un fallo; ignoro la solicitud"
    continue
  fi
  if ! run_start; then
    last_failure=$(date +%s)
  fi
done
