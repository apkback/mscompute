#!/usr/bin/env python3
"""
tailnet.py — drive Tailscale inside the ModelScope Studio containers.

The containers have no /dev/net/tun and no NET_ADMIN, so Tailscale runs in
userspace-networking mode (SOCKS5 on localhost:1055, Serve for inbound).

Commands
--------
    python3 tailnet.py setup                 # install + join every node
    python3 tailnet.py status                # tailscale status per node
    python3 tailnet.py serve                 # expose an HTTP server as svc:web
    python3 tailnet.py unserve               # remove svc:web from every node
    python3 tailnet.py curl --count 6        # hit svc:web repeatedly, show hosts
    python3 tailnet.py down                  # tailscale down on every node
    python3 tailnet.py settings              # print tailnet route-selection mode

`setup` uses TS_AUTHKEY from .env. If absent, it creates a reusable,
preauthorized, tagged key through the Tailscale API (TS_API_ACCESS_TOKEN).
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import string
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import mshell  # noqa: E402

TS_DIR = os.environ.get("TS_DIR", "/mnt/workspace/.tailscale")
TS = f"{TS_DIR}/tailscale"
TS_SOCK = f"{TS_DIR}/tailscaled.sock"
TS_CTL = f"{TS} --socket={TS_SOCK}"
ENV_PATH = HERE / ".env"
SERVICE = "svc:web"
SERVICE_PORT = 80
LOCAL_PORT = 18080
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


# --------------------------------------------------------------------------- #
# config / API
# --------------------------------------------------------------------------- #

def load_env() -> dict[str, str]:
    data: dict[str, str] = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            data[key.strip()] = value.strip().strip('"').strip("'")
    for key in ("TS_API_ACCESS_TOKEN", "TN_DNS_NAME", "PLAN", "TS_AUTHKEY"):
        if os.environ.get(key):
            data[key] = os.environ[key]
    return data


def save_env(data: dict[str, str]) -> None:
    order = ["TS_API_ACCESS_TOKEN", "TN_DNS_NAME", "PLAN", "TS_AUTHKEY"]
    lines = [f"{k}={data[k]}" for k in order if k in data]
    for k, v in data.items():
        if k not in order:
            lines.append(f"{k}={v}")
    ENV_PATH.write_text("\n".join(lines) + "\n")
    try:
        ENV_PATH.chmod(0o600)
    except OSError:
        pass


def api(env: dict[str, str], method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    token = env.get("TS_API_ACCESS_TOKEN", "")
    tailnet = env.get("TN_DNS_NAME", "-")
    url = f"https://api.tailscale.com/api/v2/tailnet/{tailnet}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
            return resp.status, (json.loads(body) if body else {})
    except urllib.error.HTTPError as exc:
        body = exc.read()
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, {"raw": body[:300].decode("utf-8", "replace")}


def ensure_authkey(env: dict[str, str]) -> str:
    if env.get("TS_AUTHKEY"):
        return env["TS_AUTHKEY"]
    status, data = api(
        env,
        "POST",
        "/keys",
        {
            "capabilities": {
                "devices": {
                    "create": {
                        "reusable": True,
                        "ephemeral": False,
                        "preauthorized": True,
                        "tags": ["tag:server"],
                    }
                }
            }
        },
    )
    if status != 200 or not data.get("key"):
        raise SystemExit(f"could not create auth key: HTTP {status}: {data}")
    env["TS_AUTHKEY"] = data["key"]
    save_env(env)
    print(f"[tailnet] created reusable auth key {data['key'][:18]}… (saved to .env)")
    return env["TS_AUTHKEY"]


# --------------------------------------------------------------------------- #
# container helpers
# --------------------------------------------------------------------------- #

def studios(only: str | None = None) -> list[mshell.Studio]:
    items = mshell.load_config(HERE / "studios.json")
    if only:
        names = {only} if isinstance(only, str) else set(only)
        items = [s for s in items if s.name in names]
    return items


def node_hostname(name: str) -> str:
    return f"ms-{re.sub(r'[^a-z0-9-]', '-', name.lower())}"


def run_on(studio: mshell.Studio, command: str, timeout: float = 180.0) -> tuple[int, str]:
    try:
        return studio.run(command, timeout=timeout)
    finally:
        studio.close()


def bootstrap(studio: mshell.Studio, authkey: str, host: str) -> tuple[int, str]:
    script = (HERE / "ts_bootstrap.sh").read_text()
    command = (
        "cat > /tmp/ts_bootstrap.sh <<'__TS_EOF__'\n"
        + script
        + "\n__TS_EOF__\n"
        + "chmod +x /tmp/ts_bootstrap.sh\n"
        + f"TS_AUTHKEY='{authkey}' TS_HOSTNAME='{host}' sh /tmp/ts_bootstrap.sh"
    )
    return run_on(studio, command, timeout=300)


SERVE_PY = """import socket, http.server
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        b = ("host=%s\\n" % socket.gethostname()).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)
    def log_message(self, *a):
        pass
http.server.HTTPServer(("127.0.0.1", __PORT__), H).serve_forever()
""".replace("__PORT__", str(LOCAL_PORT))


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #

def cmd_setup(args, env: dict[str, str]) -> int:
    authkey = ensure_authkey(env)
    failures = 0
    for studio in studios(args.only):
        host = node_hostname(studio.name)
        print(f"\n=== {studio.name} -> {host}")
        try:
            code, out = bootstrap(studio, authkey, host)
        except Exception as exc:
            print(f"[{studio.name}] ERROR {exc}")
            failures += 1
            continue
        for line in out.splitlines():
            if line.startswith("[ts]") or re.match(r"^100\.", line):
                print(line)
        if code != 0:
            failures += 1
    return 1 if failures else 0


def cmd_status(args, env: dict[str, str]) -> int:
    for studio in studios(args.only):
        print(f"\n=== {studio.name}")
        code, out = run_on(
            studio,
            f"{TS_CTL} status 2>&1; echo '--- ip:'; {TS_CTL} ip -4 2>&1",
            timeout=60,
        )
        print(out.strip())
    return 0


def cmd_serve(args, env: dict[str, str]) -> int:
    for studio in studios(args.only):
        print(f"\n=== {studio.name}")
        command = (
            f"cat > /tmp/serve_node.py <<'__PY__'\n{SERVE_PY}__PY__\n"
            "pkill -f serve_node.py 2>/dev/null || true\n"
            f"setsid nohup python3 /tmp/serve_node.py >/tmp/serve_node.log 2>&1 < /dev/null &\n"
            "sleep 1\n"
            f"{TS_CTL} serve --service={SERVICE} --http={SERVICE_PORT} 127.0.0.1:{LOCAL_PORT} 2>&1\n"
        )
        code, out = run_on(studio, command, timeout=90)
        print(out.strip()[-900:])
    return 0


def cmd_unserve(args, env: dict[str, str]) -> int:
    for studio in studios(args.only):
        print(f"\n=== {studio.name}")
        command = (
            f"{TS_CTL} serve clear {SERVICE} 2>&1; "
            "pkill -f serve_node.py 2>/dev/null || true"
        )
        code, out = run_on(studio, command, timeout=60)
        print(out.strip()[-400:])
    return 0


def cmd_curl(args, env: dict[str, str]) -> int:
    target = args.target or f"http://{SERVICE.split(':')[1]}.{env['TN_DNS_NAME']}/"
    counts: dict[str, int] = {}
    print(f"hitting {target} through the tailnet SOCKS proxy ({args.count} requests)")
    for studio in studios(args.only or ["primary"]):
        results = []
        for _ in range(args.count):
            code, out = run_on(
                studio,
                f"curl -sS --max-time {args.timeout} --socks5-hostname 127.0.0.1:1055 '{target}'",
                timeout=args.timeout + 30,
            )
            results.append(out.strip())
        print(f"\n=== from {studio.name}")
        for line in results:
            print(line)
            counts[line] = counts.get(line, 0) + 1
    print("\n--- distribution:")
    for line, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"{n:>3}  {line}")
    return 0


def cmd_down(args, env: dict[str, str]) -> int:
    for studio in studios(args.only):
        print(f"\n=== {studio.name}")
        code, out = run_on(studio, f"{TS_CTL} down 2>&1; {TS_CTL} status 2>&1", timeout=60)
        print(out.strip()[-400:])
    return 0


def cmd_settings(args, env: dict[str, str]) -> int:
    status, data = api(env, "GET", "/settings")
    print(f"HTTP {status}")
    print(json.dumps(data, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Tailscale control for ModelScope Studio nodes")
    parser.add_argument("command", choices=["setup", "status", "serve", "unserve", "curl", "down", "settings"])
    parser.add_argument("--only", nargs="*", help="studio names (default: all)")
    parser.add_argument("--count", type=int, default=6, help="requests for `curl`")
    parser.add_argument("--target", help="URL for `curl` (default: svc MagicDNS name)")
    parser.add_argument("--timeout", type=float, default=5.0, help="per-request timeout")
    args = parser.parse_args()

    env = load_env()
    handlers = {
        "setup": cmd_setup,
        "status": cmd_status,
        "serve": cmd_serve,
        "unserve": cmd_unserve,
        "curl": cmd_curl,
        "down": cmd_down,
        "settings": cmd_settings,
    }
    return handlers[args.command](args, env)


if __name__ == "__main__":
    sys.exit(main())
