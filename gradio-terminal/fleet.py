#!/usr/bin/env python3
"""fleet.py - truthful fleet status and conservative repair for ModelScope studios.

Why this exists
---------------
ModelScope can report a studio as ``Running`` in its lifecycle API while the
gateway in front of it has *no healthy upstream* (HTTP 503). Those are two
different states:

* a monitoring client losing its WebSocket is **transport churn**, not death;
* ``503 no healthy upstream`` means the container instance behind the URL is
  gone - your own process cannot recover it, only a redeploy can.

So "keeper running" is not "fleet healthy". This tool classifies every studio
from *outside* using a cheap HTTP probe, and repairs only the ones that are
really dead, with ``ms deploy``.

States
------
  ok        HTTP 200 from /terminal/login                (app is serving)
  degraded  HTTP 200, but `mshell --exec` fails          (app up, shell/auth broken)
  auth      HTTP 401/403                                 (app up, wrong m_session_id)
  dead      HTTP 503 / "no healthy upstream"             (instance gone -> deploy)
  unknown   timeout / DNS / TLS error / other 5xx
  skipped   no m_session_id for the owner in .sessions

Usage
-----
  python fleet.py status [--deep] [--json] [--lifecycle]
  python fleet.py repair --yes [--deep] [--max 3] [--min-age 900] [--wait 240]
  python fleet.py lock --yes          # force every studio private

`repair` is opt-in (``--yes``) and rate-limited per studio, because a deploy
restarts the container and kills anything running inside it.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
STUDIOS = os.environ.get("FLEET_JSON", os.path.join(HERE, "studios.json"))
SESSIONS = os.environ.get("FLEET_SESSIONS", os.path.join(HERE, ".sessions"))
STATE = os.environ.get("FLEET_STATE", os.path.join(HERE, ".fleet_state.json"))
MSHELL = os.environ.get("FLEET_MSHELL", os.path.join(HERE, "mshell.py"))
MS = os.environ.get("FLEET_MS") or shutil.which("ms") or "ms"
UA = "Mozilla/5.0 (fleet.py)"

_owner_token: dict[str, str | None] = {}


# --------------------------------------------------------------------------- io
def load_studios() -> list[dict]:
    with open(STUDIOS, encoding="utf-8") as fh:
        return json.load(fh)["studios"]


def load_sessions() -> dict[str, str]:
    out: dict[str, str] = {}
    if not os.path.exists(SESSIONS):
        return out
    with open(SESSIONS, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if "|" in line:
                owner, sid = line.split("|", 1)
                if owner and sid:
                    out[owner] = sid.strip()
    return out


def load_state() -> dict:
    try:
        with open(STATE, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
    os.replace(tmp, STATE)


# ------------------------------------------------------------------------- probes
def http_probe(base_url: str, sid: str | None, timeout: float) -> tuple[int, str]:
    """Return (status_code, detail). 0 = timeout, -1 = transport error."""
    url = base_url.rstrip("/") + "/terminal/login"
    headers = {"User-Agent": UA}
    if sid:
        headers["Cookie"] = "m_session_id=" + sid
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, ""
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = (exc.read(200) or b"").decode("utf-8", "replace").strip()
        except Exception:  # noqa: BLE001 - body is best-effort
            pass
        return exc.code, detail
    except urllib.error.URLError as exc:
        return -1, str(exc.reason)[:120]
    except TimeoutError:
        return 0, "timeout"
    except Exception as exc:  # noqa: BLE001
        return -1, f"{type(exc).__name__}: {exc}"[:120]


def classify(code: int, detail: str) -> str:
    if code == 200:
        return "ok"
    if code in (401, 403):
        return "auth"
    if code == 503 or "no healthy upstream" in detail.lower():
        return "dead"
    return "unknown"


def deep_probe(name: str, sid: str, timeout: float) -> tuple[bool, str]:
    """Run a real command through mshell; proves PTY + auth + app together."""
    env = dict(os.environ, MS_M_SESSION_ID=sid)
    cmd = [sys.executable, MSHELL, "--config", STUDIOS, "--studio", name,
           "--exec", "echo FLEET_OK"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return False, "mshell timeout"
    out = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode == 0 and "FLEET_OK" in out:
        return True, ""
    tail = [ln for ln in out.strip().splitlines() if ln.strip()][-1:] or [""]
    return False, tail[0][:120]


# ---------------------------------------------------------------------- lifecycle
def _ms(*args: str, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run([MS, *args], capture_output=True, text=True,
                          timeout=timeout)


def token_for(owner: str) -> str | None:
    """Resolve MODELSCOPE_API_TOKEN_N -> owner via `ms login` + `ms whoami`."""
    if owner in _owner_token:
        return _owner_token[owner]
    for i in range(1, 10):
        token = os.environ.get(f"MODELSCOPE_API_TOKEN_{i}")
        if not token:
            continue
        if _ms("login", "--token", token).returncode != 0:
            continue
        who = _ms("whoami")
        match = re.search(r"username\s*:\s*(\S+)", who.stdout or "")
        if not match:
            continue
        _owner_token[match.group(1)] = token
        if match.group(1) == owner:
            return token
    return _owner_token.get(owner)


def login_as(owner: str) -> str | None:
    """Resolve the owner's token AND make it the active `ms` credential.

    Caching the token is not enough: `ms` keeps one global login, so a later
    command would otherwise run as whichever owner was last logged in.
    """
    token = token_for(owner)
    if token is None:
        return None
    if _ms("login", "--token", token).returncode != 0:
        return None
    return token


def studio_map(owners: list[str]) -> dict[str, dict[str, str]]:
    """studio -> {visibility, status} from `ms studio list`. Best effort."""
    result: dict[str, dict[str, str]] = {}
    for owner in owners:
        if login_as(owner) is None:
            continue
        out = _ms("studio", "list", "--owner", owner, "--page-size", "50",
                  timeout=180).stdout or ""
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[0].startswith(owner + "/"):
                result[parts[0]] = {"visibility": parts[1], "status": parts[4]}
    return result


def lifecycle_map(owners: list[str]) -> dict[str, str]:
    """studio -> platform lifecycle status (Running/Sleeping/...)."""
    return {k: v["status"] for k, v in studio_map(owners).items()}


# -------------------------------------------------------------------------- status
def collect(deep: bool, lifecycle: bool, timeout: float,
            jobs: int) -> list[dict]:
    studios = load_studios()
    sessions = load_sessions()
    rows: list[dict] = []

    def one(studio: dict) -> dict:
        owner = studio["studio"].split("/")[0]
        sid = sessions.get(owner)
        row = {
            "name": studio["name"],
            "studio": studio["studio"],
            "owner": owner,
            "base_url": studio["base_url"].rstrip("/"),
            "http": None,
            "state": "skipped",
            "detail": "" if sid else f"no m_session_id for {owner}",
        }
        if not sid:
            return row
        code, detail = http_probe(row["base_url"], sid, timeout)
        row["http"] = code
        row["state"] = classify(code, detail)
        row["detail"] = detail[:120]
        if deep and row["state"] in ("ok", "auth"):
            ok, why = deep_probe(row["name"], sid, max(timeout, 60))
            if not ok:
                row["state"] = "degraded"
                row["detail"] = why
            else:
                row["detail"] = "shell ok"
        return row

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        rows = list(pool.map(one, studios))

    if lifecycle:
        lc = lifecycle_map(sorted({r["owner"] for r in rows}))
        for row in rows:
            row["lifecycle"] = lc.get(row["studio"], "?")

    order = {"dead": 0, "unknown": 1, "degraded": 2, "auth": 3,
             "skipped": 4, "ok": 5}
    rows.sort(key=lambda r: (order.get(r["state"], 9), r["name"]))
    return rows


def print_status(rows: list[dict], as_json: bool) -> None:
    if as_json:
        print(json.dumps(rows, indent=2))
    else:
        print(f"{'NAME':<15}{'HTTP':<6}{'STATE':<10}{'LIFECYCLE':<11}DETAIL")
        for row in rows:
            print(f"{row['name']:<15}{str(row['http'] or '-'):<6}"
                  f"{row['state']:<10}{row.get('lifecycle', '-'):<11}"
                  f"{row['detail']}")
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["state"]] = counts.get(row["state"], 0) + 1
    dead = counts.get("dead", 0)
    print("\n" + "  ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    print(f"SERVING {counts.get('ok', 0)}/{len(rows)} | "
          f"needs deploy {dead} | lifecycle says Running but HTTP != 200: "
          f"{sum(1 for r in rows if r.get('lifecycle') == 'Running' and r['state'] != 'ok')}")
    if dead:
        print("next: python fleet.py repair --yes   (deploy restarts the container)")


# -------------------------------------------------------------------------- repair
def repair(args) -> int:
    rows = collect(deep=args.deep, lifecycle=False, timeout=args.timeout,
                   jobs=args.jobs)
    dead = [r for r in rows if r["state"] == "dead"]
    if not dead:
        print("nothing dead; no deploy needed")
        return 0

    print(f"dead: {', '.join(r['name'] for r in dead)}; confirming in "
          f"{args.confirm_wait}s ...")
    time.sleep(args.confirm_wait)
    sessions = load_sessions()
    confirmed = []
    for row in dead:
        code, _ = http_probe(row["base_url"], sessions.get(row["owner"]),
                             args.timeout)
        if classify(code, "") == "dead":
            confirmed.append(row)
        else:
            print(f"{row['name']}: recovered by itself (HTTP {code})")

    if not confirmed:
        print("nothing to repair")
        return 0
    if not args.yes:
        print("would deploy: " + ", ".join(r["studio"] for r in confirmed))
        print("re-run with --yes to actually do it")
        return 0

    state = load_state()
    now = time.time()
    deployed, failed, skipped = [], [], []
    for row in confirmed[: args.max]:
        last = float(state.get(row["studio"], 0))
        if now - last < args.min_age:
            skipped.append((row["studio"], int(args.min_age - (now - last))))
            continue
        if login_as(row["owner"]) is None:
            failed.append((row["studio"], f"no token for {row['owner']}"))
            continue
        print(f"deploy {row['studio']} ...", flush=True)
        proc = _ms("deploy", row["studio"], "--repo-type", "studio",
                   timeout=600)
        if proc.returncode != 0:
            tail = (proc.stdout + proc.stderr).strip().splitlines()[-1:]
            failed.append((row["studio"], tail[0][:120] if tail else "deploy failed"))
            continue
        state[row["studio"]] = time.time()
        save_state(state)

        sid = sessions.get(row["owner"])
        ok = False
        deadline = time.time() + args.wait
        while time.time() < deadline:
            code, _ = http_probe(row["base_url"], sid, args.timeout)
            if code == 200:
                ok = True
                break
            time.sleep(5)
        (deployed if ok else failed).append(
            (row["studio"], "" if ok else f"not 200 after {args.wait}s"))

    print("\n" + json.dumps({"deployed": deployed, "failed": failed,
                             "skipped_rate_limited": skipped}, indent=2))
    return 0 if not failed else 1


# ---------------------------------------------------------------------------- lock
def lock(args) -> int:
    studios = load_studios()
    info = studio_map(sorted({s["studio"].split("/")[0] for s in studios}))
    targets = [s for s in studios
               if info.get(s["studio"], {}).get("visibility") != "private"]
    if not targets:
        print("every studio is already private")
        return 0
    for studio in targets:
        vis = info.get(studio["studio"], {}).get("visibility", "?")
        print(f"{studio['studio']:<32} currently {vis}")
    if not args.yes:
        print("\nre-run with --yes to set them private")
        return 0

    bad: list[str] = []
    for studio in targets:
        owner = studio["studio"].split("/")[0]
        if login_as(owner) is None:
            bad.append(studio["studio"])
            continue
        proc = _ms("studio", "settings", studio["studio"], "--private",
                   timeout=180)
        print(f"{studio['studio']:<32} rc={proc.returncode}")
        if proc.returncode != 0:
            bad.append(studio["studio"])
    if bad:
        print("failed: " + ", ".join(bad))
    return 0 if not bad else 1


# ---------------------------------------------------------------------------- main
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--timeout", type=float, default=20.0)
        p.add_argument("--jobs", type=int, default=8)
        p.add_argument("--deep", action="store_true",
                       help="also run `mshell --exec` on reachable studios")

    p_status = sub.add_parser("status", help="probe the fleet, read-only")
    common(p_status)
    p_status.add_argument("--json", action="store_true")
    p_status.add_argument("--no-lifecycle", action="store_true",
                          help="skip `ms studio list` (faster)")

    p_repair = sub.add_parser("repair", help="deploy studios that are really dead")
    common(p_repair)
    p_repair.add_argument("--yes", action="store_true")
    p_repair.add_argument("--max", type=int, default=3)
    p_repair.add_argument("--min-age", type=float, default=900,
                          help="seconds before the same studio may be redeployed")
    p_repair.add_argument("--wait", type=float, default=240,
                          help="seconds to wait for HTTP 200 after deploy")
    p_repair.add_argument("--confirm-wait", type=float, default=10)

    p_lock = sub.add_parser("lock", help="force every studio private")
    common(p_lock)
    p_lock.add_argument("--yes", action="store_true")

    args = parser.parse_args()
    if args.cmd == "status":
        print_status(collect(deep=args.deep, lifecycle=not args.no_lifecycle,
                             timeout=args.timeout, jobs=args.jobs), args.json)
        return 0
    if args.cmd == "repair":
        return repair(args)
    return lock(args)


if __name__ == "__main__":
    raise SystemExit(main())
