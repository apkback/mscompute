#!/bin/sh
# ts_bootstrap.sh — bring a ModelScope Studio container onto a Tailscale tailnet
# headlessly (userspace networking: no /dev/net/tun, no NET_ADMIN needed).
#
# Required env:
#   TS_AUTHKEY   auth key (tskey-auth-...)
#   TS_HOSTNAME  hostname to register
# Optional env:
#   TS_VERSION (default 1.104.7), TS_ARCH (amd64), TS_DIR (/tmp/tailscale)
set -eu

TS_VERSION="${TS_VERSION:-1.104.7}"
TS_ARCH="${TS_ARCH:-amd64}"
TS_DIR="${TS_DIR:-/mnt/workspace/.tailscale}"
TS_SOCK="$TS_DIR/tailscaled.sock"
TS_STATE="$TS_DIR/tailscaled.state"
TS_LOG="$TS_DIR/tailscaled.log"
: "${TS_AUTHKEY:?TS_AUTHKEY is required}"
: "${TS_HOSTNAME:?TS_HOSTNAME is required}"

mkdir -p "$TS_DIR"

if [ ! -x "$TS_DIR/tailscale" ] || [ ! -x "$TS_DIR/tailscaled" ]; then
  PKG="tailscale_${TS_VERSION}_${TS_ARCH}.tgz"
  echo "[ts] downloading $PKG"
  curl -fsSL "https://pkgs.tailscale.com/stable/$PKG" -o "/tmp/$PKG"
  tar -xzf "/tmp/$PKG" -C /tmp
  cp "/tmp/tailscale_${TS_VERSION}_${TS_ARCH}/tailscale" "$TS_DIR/"
  cp "/tmp/tailscale_${TS_VERSION}_${TS_ARCH}/tailscaled" "$TS_DIR/"
  chmod +x "$TS_DIR/tailscale" "$TS_DIR/tailscaled"
else
  echo "[ts] binaries already present"
fi

echo "[ts] stopping old daemon (if any)"
"$TS_DIR/tailscale" --socket="$TS_SOCK" down >/dev/null 2>&1 || true
pkill -f "tailscaled --tun=userspace-networking.*$TS_SOCK" 2>/dev/null || true
sleep 1

echo "[ts] starting tailscaled (userspace)"
setsid nohup "$TS_DIR/tailscaled" \
  --tun=userspace-networking \
  --state="$TS_STATE" \
  --socket="$TS_SOCK" \
  --socks5-server=localhost:1055 \
  --port=41641 \
  > "$TS_LOG" 2>&1 < /dev/null &

i=0
while [ ! -S "$TS_SOCK" ] && [ "$i" -lt 80 ]; do
  sleep 0.5
  i=$((i + 1))
done
if [ ! -S "$TS_SOCK" ]; then
  echo "[ts] tailscaled socket did not appear; log:" >&2
  tail -30 "$TS_LOG" >&2 || true
  exit 1
fi

echo "[ts] tailscale up as $TS_HOSTNAME"
"$TS_DIR/tailscale" --socket="$TS_SOCK" up \
  --authkey="$TS_AUTHKEY" \
  --hostname="$TS_HOSTNAME" \
  --accept-routes \
  --ssh \
  --reset

echo "[ts] status"
"$TS_DIR/tailscale" --socket="$TS_SOCK" status || true
echo "[ts] ip"
"$TS_DIR/tailscale" --socket="$TS_SOCK" ip -4 || true
