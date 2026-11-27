# syntax=docker/dockerfile:1
# ModelScope Studio (Docker SDK) - lightweight Debian + SSH + web terminal
# Exposes ttyd on 0.0.0.0:7860 (ModelScope Docker Studio requirement).
# sshd runs inside the container on port 22.

FROM debian:bookworm-slim

ARG TTYD_VERSION=1.7.7
ARG DEBIAN_FRONTEND=noninteractive

# Core packages: openssh-server for SSH access, ttyd deps/runtime helpers.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        curl \
        locales \
        openssh-server \
        openssh-client \
        procps \
        sudo \
        tini \
    && rm -rf /var/lib/apt/lists/*

# Install ttyd (web terminal) - serves the required HTTP port 7860.
# Supports amd64 and arm64; ModelScope Studios are typically amd64.
RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
        amd64) ttyd_arch="x86_64" ;; \
        arm64) ttyd_arch="aarch64" ;; \
        *) echo "unsupported architecture: $arch" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/tsl0922/ttyd/releases/download/${TTYD_VERSION}/ttyd.${ttyd_arch}" \
        -o /usr/local/bin/ttyd; \
    chmod +x /usr/local/bin/ttyd; \
    ttyd --version

# Minimal locale setup (helps interactive shells).
RUN sed -i 's/^# *en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' /etc/locale.gen \
    && locale-gen
ENV LANG=en_US.UTF-8 \
    LC_ALL=en_US.UTF-8

# SSH runtime dir and sane defaults. Password auth is controlled at startup.
RUN mkdir -p /run/sshd /var/run/sshd \
    && sed -i 's/^#\?PasswordAuthentication .*/PasswordAuthentication yes/' /etc/ssh/sshd_config \
    && sed -i 's/^#\?PermitRootLogin .*/PermitRootLogin yes/' /etc/ssh/sshd_config \
    && sed -i 's/^#\?PubkeyAuthentication .*/PubkeyAuthentication yes/' /etc/ssh/sshd_config \
    && sed -i 's/^#\?UsePAM .*/UsePAM yes/' /etc/ssh/sshd_config \
    && printf '\nClientAliveInterval 30\nClientAliveCountMax 6\n' >> /etc/ssh/sshd_config

# Optional workspace dir used by ModelScope for runtime persistence.
RUN mkdir -p /mnt/workspace

# Entrypoint: configure credentials, start sshd, then run ttyd on 7860.
COPY --chmod=0755 <<'ENTRYPOINT' /usr/local/bin/studio-entrypoint.sh
#!/usr/bin/env bash
set -euo pipefail

log() { printf '[studio] %s\n' "$*"; }

# Generate host keys on first boot (container filesystem may be ephemeral).
if ! ls /etc/ssh/ssh_host_* >/dev/null 2>&1; then
  log "Generating SSH host keys..."
  ssh-keygen -A
fi

# Credentials:
# - SSH_PASSWORD / ROOT_PASSWORD sets root password for SSH + ttyd basic auth (if TTYD_CREDENTIAL unset).
# - SSH_PUBLIC_KEY / AUTHORIZED_KEYS installs SSH public keys for root.
# - TTYD_CREDENTIAL in user:password form protects the web terminal.
ROOT_PASSWORD="${ROOT_PASSWORD:-${SSH_PASSWORD:-}}"
TTYD_CREDENTIAL="${TTYD_CREDENTIAL:-}"
SSH_PUBLIC_KEY="${SSH_PUBLIC_KEY:-${AUTHORIZED_KEYS:-}}"

if [[ -n "$SSH_PUBLIC_KEY" ]]; then
  mkdir -p /root/.ssh
  chmod 700 /root/.ssh
  touch /root/.ssh/authorized_keys
  chmod 600 /root/.ssh/authorized_keys
  # Support multiple keys separated by literal \n or real newlines.
  printf '%b\n' "$SSH_PUBLIC_KEY" | sed '/^[[:space:]]*$/d' >> /root/.ssh/authorized_keys
  sort -u /root/.ssh/authorized_keys -o /root/.ssh/authorized_keys
  log "Installed SSH public key(s) for root."
fi

if [[ -z "$ROOT_PASSWORD" ]]; then
  # Generate a random password if none supplied; printed to logs for manual first boot.
  ROOT_PASSWORD="$(LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 24 || true)"
  if [[ -z "$ROOT_PASSWORD" ]]; then
    ROOT_PASSWORD="modelscope-$(date +%s)"
  fi
  log "Generated ROOT_PASSWORD (set ROOT_PASSWORD/SSH_PASSWORD env to override): $ROOT_PASSWORD"
fi

echo "root:${ROOT_PASSWORD}" | chpasswd
log "Root password configured."

if [[ -z "$TTYD_CREDENTIAL" ]]; then
  # Default to protecting the web terminal with the same root password.
  TTYD_CREDENTIAL="root:${ROOT_PASSWORD}"
  log "TTYD_CREDENTIAL not set; using root:<ROOT_PASSWORD> for web terminal auth."
fi

# Start sshd in background (internal). ModelScope exposes only 7860 externally.
log "Starting sshd on 0.0.0.0:22 (internal container port)..."
/usr/sbin/sshd -E /var/log/sshd.log

# ModelScope Docker Studio requires the service to listen on 0.0.0.0:7860.
# ttyd provides a browser-accessible shell over HTTP/WebSocket.
TTYD_PORT="${TTYD_PORT:-7860}"
TTYD_CMD="${TTYD_CMD:-bash -l}"

log "Starting ttyd on 0.0.0.0:${TTYD_PORT}..."
exec /usr/local/bin/ttyd \
  --port "${TTYD_PORT}" \
  --interface 0.0.0.0 \
  --writable \
  --credential "${TTYD_CREDENTIAL}" \
  ${TTYD_CMD}
ENTRYPOINT

# ModelScope Docker Studio contract.
EXPOSE 7860

# Optional: document common env vars.
ENV TTYD_PORT=7860 \
    TTYD_CMD="bash -l"

# tini handles PID 1/signals; entrypoint manages sshd + ttyd.
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/studio-entrypoint.sh"]
