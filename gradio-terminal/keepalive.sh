#!/bin/bash
# keepalive.sh — external keep-alive for ModelScope studio terminals.
#
# Runs from OUTSIDE the containers (this machine). Each loop:
#   for every studio in studios.json:
#     mshell --studio <name> --exec '$KEEPALIVE_CMD'   (real command on the machine)
#     -> this generates gateway HTTPS traffic per container, which is the only
#        thing that can stop ModelScope idle scale-down between sessions.
#   sleep $KEEPALIVE_INTERVAL
#
# Pure bash orchestration; the only python invoked is the existing mshell client
# (or curl if KEEPALIVE_MODE=curl, then NO python / NO session at all).
#
# Private studios need the ModelScope web session of the studio's OWNER; that
# map lives in .sessions (owner|m_session_id), gitignored.
#
# Usage:
#   bash keepalive.sh              # loop forever
#   bash keepalive.sh --once       # one pass, then exit (testing)
# env: KEEPALIVE_DIR STUDIOS_JSON SESSIONS INTERVAL CMD MODE LOG MSHELL
set -uo pipefail

HERE="${KEEPALIVE_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
STUDIOS_JSON="${KEEPALIVE_JSON:-$HERE/studios.json}"
SESSIONS="${KEEPALIVE_SESSIONS:-$HERE/.sessions}"
INTERVAL="${KEEPALIVE_INTERVAL:-120}"
CMD="${KEEPALIVE_CMD:-echo keepalive}"
MODE="${KEEPALIVE_MODE:-mshell}"          # mshell | curl
LOG="${KEEPALIVE_LOG:-$HERE/keepalive.log}"
MSHELL="${KEEPALIVE_MSHELL:-$HERE/mshell.py}"
ONCE=0
[ "${1:-}" = "--once" ] && ONCE=1

log(){ printf '%s %s\n' "$(date -Is)" "$*" >> "$LOG"; }
stopping=0
trap 'stopping=1; log "SIGTERM received"' TERM INT

owner_sid(){ awk -F'|' -v o="$1" '$1==o{print $2; exit}' "$SESSIONS" 2>/dev/null; }

keepalive_owner(){
  local owner="$1"
  local sid; sid=$(owner_sid "$owner")
  if [ -z "$sid" ]; then
    log "SKIP owner=$owner no m_session_id (add to $SESSIONS)"
    return 0
  fi
  export MS_M_SESSION_ID="$sid"
  return 1
}

run_one(){ # name studio base_url
  local name="$1" studio="$2" base="$3"
  local owner="${studio%%/*}"
  local sid; sid=$(owner_sid "$owner")
  if [ -z "$sid" ]; then
    log "WARN $name ($studio): no m_session_id for owner=$owner"
    return 0
  fi
  local t0 rc
  t0=$(date +%s)
  # (optional) ensure tailscaled is up inside the target before running CMD.
  #   KEEPALIVE_TS_RESTART=1  -> re-run ts_bootstrap.sh-equivalent restart.
  if [ "${KEEPALIVE_TS_RESTART:-0}" = "1" ] && [ "$MODE" = "mshell" ]; then
    MS_M_SESSION_ID="$sid" python3 "$MSHELL" --config "$STUDIOS_JSON" --studio "$name"       --exec 'set +e; TS=/mnt/workspace/.tailscale; [ -x "$TS/tailscaled" ] || TS=/tmp/tailscale; S=$TS/tailscaled.sock; "$TS/tailscale" --socket="$S" status >/dev/null 2>&1 || { setsid nohup "$TS/tailscaled" --tun=userspace-networking --state="$TS/tailscaled.state" --socket="$S" >/dev/null 2>&1 </dev/null & sleep 4; }' >>"$LOG" 2>&1
  fi
  if [ "$MODE" = "curl" ]; then
    curl -s -o /dev/null -m 20 -A 'Mozilla/5.0' \
      -H "Cookie: m_session_id=$sid" "$base/terminal/login"
    rc=$?
  else
    MS_M_SESSION_ID="$sid" python3 "$MSHELL" --config "$STUDIOS_JSON" \
      --studio "$name" --exec "$CMD" >> "$LOG" 2>&1
    rc=$?
  fi
  log "RUN $name ($studio) rc=$rc wall=$(( $(date +%s) - t0 ))s mode=$MODE"
}

pass(){
  log "PASS start $(date -Is)"
  local n=0
  while IFS=$'\t' read -r name studio base; do
    [ -z "$name" ] && continue
    run_one "$name" "$studio" "$base"
    n=$((n+1))
  done < <(jq -r '.studios[] | [.name, .studio, .base_url] | @tsv' "$STUDIOS_JSON" 2>>"$LOG")
  log "PASS done n=$n"
}

[ ! -f "$STUDIOS_JSON" ] && { echo "no studios.json at $STUDIOS_JSON" >&2; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "jq required" >&2; exit 1; }
[ "$MODE" = "mshell" ] && [ ! -f "$MSHELL" ] && { echo "no mshell.py" >&2; exit 1; }
[ "$MODE" = "curl" ] && [ ! -f "$SESSIONS" ] && { echo "no .sessions" >&2; exit 1; }

log "keepalive started dir=$HERE interval=${INTERVAL}s mode=$MODE cmd='$CMD'"
while [ "$stopping" -eq 0 ]; do
  pass
  [ "$ONCE" -eq 1 ] && break
  for _ in $(seq 1 "$INTERVAL"); do
    [ "$stopping" -eq 1 ] && break 2
    sleep 1
  done
done
log "keepalive stopped"
exit 0
