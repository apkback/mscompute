#!/usr/bin/env python3
"""
ray_keepalive.py — periodic keepalive via Ray.

IMPORTANT, honestly:
- **Ray has no built-in cron scheduler.** This is a tiny `@ray.remote` loop, not
  a Ray-native cron. (The harness has a separate `automation` cron; or use
  external `cron`/`systemd`.)
- **A keepalive inside a container cannot run when the container is scaled down.**
  If ModelScope scales it to zero, this process is stopped too. It can only help
  while the container is running and if scale-down checks *activity*, not strict
  idle. We did NOT verify ModelScope's exact scale-down signal.
- A `@ray.remote def echo` that returns/`subprocess echo` does **not** by itself
  hit the ModelScope gateway. To actually keep a studio reachable/awake, schedule
  *externally* (not just inside Ray):
    - harness `automation.create(trigger=cron '*/2 * * * *', …)` running
      `python3 mshell.py --studio X --exec 'echo keepalive'`, or
    - `python3 mshell.py …` from external cron, or hit `https://X.ms.fun/` …
  But `mshell` `POST /terminal/api/login` requires auth, and self-loopback
  (`http://127.0.0.1:7860/`) may not count as external gateway activity.

Default mode `--echo`: lightweight `echo` every `--interval` seconds.
Use `--self-http` to also GET `http://127.0.0.1:7860/` from inside.

Make-it-up (see README): `ms deploy <owner>/<name> --repo-type studio`.
"""
from __future__ import annotations

import argparse
import subprocess
import time
import urllib.request

import ray


@ray.remote
def _echo(self_http: bool, port: int = 7860) -> dict:
    out = subprocess.run(["echo", "keepalive"], capture_output=True, text=True)
    result = {"ts": time.time(), "echo": (out.stdout or "").strip()}
    if self_http:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                result["self_http"] = r.status
        except Exception as exc:  # noqa: BLE001
            result["self_http_error"] = str(exc)[:120]
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Ray keepalive loop (not a native Ray cron)")
    parser.add_argument("--address", default="auto", help="Ray cluster address (default auto)")
    parser.add_argument("--interval", type=float, default=120.0, help="seconds between ticks (default 120)")
    parser.add_argument("--once", action="store_true", help="single tick then exit")
    parser.add_argument("--self-http", action="store_true", help="also GET http://127.0.0.1:7860/ inside")
    parser.add_argument("--port", type=int, default=7860)
    args = parser.parse_args()

    ray.init(address=args.address, namespace="keepalive")
    print(f"[keepalive] ray={ray.cluster_resources()} interval={args.interval}s once={args.once}", flush=True)
    while True:
        res = ray.get(_echo.remote(args.self_http, args.port))
        print(f"[keepalive] {res}", flush=True)
        if args.once:
            break
        time.sleep(args.interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
