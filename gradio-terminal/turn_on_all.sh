#!/bin/bash
# turn_on_all.sh — (re)start EVERY created studio container once, across accounts.
#
# `ms studio stop` exists; the reverse is `ms deploy` (re-pull + rebuild +
# restart). `ms create` does not create a studio without `ms deploy`.
#
# Needs the 3 keys: MODELSCOPE_API_TOKEN_1/_2/_3 (source ~/.zshrc).
# Pure bash; jq; `ms`.
set -uo pipefail
HERE="${KEEPALIVE_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
LOG="${TURNON_LOG:-$HERE/turn_on_all.log}"
DRY=0; [ "${1:-}" = "--dry-run" ] && DRY=1

log(){ printf '%s %s\n' "$(date -Is)" "$*" | tee -a "$LOG"; }

KEYS=( "${MODELSCOPE_API_TOKEN_1:-}" "${MODELSCOPE_API_TOKEN_2:-}" "${MODELSCOPE_API_TOKEN_3:-}" )

studios_for_owner(){ # owner -> ids, one per line; `ms studio list --owner`
  ms studio list --owner "$1" --page-size 50 2>/dev/null \
    | awk -v o="$1" 'NR>2 && $1 ~ /^[A-Za-z0-9._-]+\// {print $1}' \
    | sort -u
}

log "turn_on_all started (dry=$DRY)"
n=0
for i in 0 1 2; do
  tok="${KEYS[$i]:-}"
  [ -z "$tok" ] && { log "SKIP key $((i+1)): empty"; continue; }
  ms login --token "$tok" >/dev/null 2>&1 || { log "FAIL login key $((i+1))"; continue; }
  OWNER=$(ms whoami 2>/dev/null | sed -n 's/^username[[:space:]]*:[[:space:]]*//p')
  [ -z "$OWNER" ] && { log "SKIP key $((i+1)): no owner"; continue; }
  while IFS= read -r id; do
    [ -z "$id" ] && continue
    if [ "$DRY" -eq 1 ]; then log "DRY would deploy $id"; n=$((n+1)); continue; fi
    ms deploy "$id" --repo-type studio >>"$LOG" 2>&1 && rc=0 || rc=$?
    log "DEPLOY $id rc=$rc"
    n=$((n+1))
  done < <(studios_for_owner "$OWNER")
done
log "turn_on_all done n=$n"
