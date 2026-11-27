#!/usr/bin/env python3
"""
compute.py — offload compute to the studio containers to reduce local throttling.

Spreads commands / jobs across every registered node in studios.json using a
"compute" routing policy: pick the node with the most spare CPU capacity
(nproc - load1, tie-broken by available memory) instead of blindly hammering
one host. This is the piece Tailscale itself does NOT provide on a Personal
plan — Tailscale Services is network-layer; capacity-aware (compute) routing
via MagicRoute is Premium/Enterprise. compute.py implements compute routing
on top of the proven per-node shell access (mshell), no extra plan needed.

Commands
--------
    python3 compute.py status
    python3 compute.py run --exec "nproc; python3 -V"
    python3 compute.py fanout --count 8 --exec "python3 -c 'print(2**16)'"
    python3 compute.py benchmark
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import mshell  # noqa: E402

CONFIG = HERE / "studios.json"
LOAD_QUERY = (
    "echo NPROC=$(nproc); "
    "echo LOAD=$(cut -d' ' -f1-3 /proc/loadavg); "
    "echo MEMAVAIL=$(awk '/MemAvailable/{print $2}' /proc/meminfo)"
)


# --------------------------------------------------------------------------- #
# node registry
# --------------------------------------------------------------------------- #

def creds() -> list[dict]:
    if CONFIG.exists():
        data = json.loads(CONFIG.read_text())
        return data.get("studios", data) if isinstance(data, dict) else data
    raise SystemExit(f"no studios config at {CONFIG}")


def node_names(only: list[str] | None = None) -> list[str]:
    names = [c["name"] for c in creds()]
    if only:
        names = [n for n in names if n in only]
    return names


def make_studio(name: str, timeout: float = 60.0) -> mshell.Studio:
    c = next(c for c in creds() if c["name"] == name)
    return mshell.Studio(name=name, base_url=c["base_url"], password=c["password"], timeout=timeout)


def run_on(name: str, command: str, timeout: float = 120.0) -> tuple[int, str]:
    studio = make_studio(name)
    try:
        return studio.run(command, timeout=timeout)
    except mshell.StudioError as exc:
        return -1, f"[{name}] error: {exc}"
    finally:
        studio.close()


# --------------------------------------------------------------------------- #
# load probing + routing
# --------------------------------------------------------------------------- #

def probe(name: str) -> dict:
    code, out = run_on(name, LOAD_QUERY, timeout=45.0)
    info = {"name": name, "nproc": 1, "load1": 0.0, "mem_avail_kb": 0, "capacity": 1.0}
    m = re.search(r"NPROC=(\d+)", out)
    if m:
        info["nproc"] = int(m.group(1))
    m = re.search(r"LOAD=([\d.]+)", out)
    if m:
        info["load1"] = float(m.group(1))
    m = re.search(r"MEMAVAIL=(\d+)", out)
    if m:
        info["mem_avail_kb"] = int(m.group(1))
    info["capacity"] = max(0.05, info["nproc"] - info["load1"])
    return info


def snapshot(only: list[str] | None = None) -> list[dict]:
    names = node_names(only)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(names))) as pool:
        return sorted(pool.map(probe, names), key=lambda i: (-i["capacity"], -i["mem_avail_kb"]))


def pick_least_loaded(snap: list[dict], busy: dict[str, int] | None = None) -> dict:
    """Choose node maximizing (nproc - load1 - tasks-we-assigned) / nproc."""
    busy = busy or {}

    def score(i: dict) -> float:
        cap = i["nproc"] - i["load1"] - busy.get(i["name"], 0)
        return (cap / max(1, i["nproc"]), i["mem_avail_kb"])

    return max(snap, key=score)


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #

def cmd_status(args) -> int:
    snap = snapshot(args.only)
    print(f"{'node':<12} {'nproc':>5} {'load1':>7} {'memAvailMB':>10} {'capacity':>9}")
    for i in snap:
        print(f"{i['name']:<12} {i['nproc']:>5} {i['load1']:>7.2f} {i['mem_avail_kb']//1024:>10} {i['capacity']:>9.2f}")
    print(f"\nleast-loaded right now: {pick_least_loaded(snap)['name']}")
    return 0


def cmd_run(args) -> int:
    snap = snapshot(args.only)
    target = pick_least_loaded(snap)
    print(f"[route] {target['name']} (capacity {target['capacity']:.2f} of {target['nproc']} CPU)", file=sys.stderr)
    t0 = time.time()
    code, out = run_on(target["name"], args.task, timeout=args.timeout)
    print(out)
    print(f"\n[route] node={target['name']} exit={code} wall={time.time()-t0:.2f}s", file=sys.stderr)
    return code if code >= 0 else 1


def cmd_fanout(args) -> int:
    snap = snapshot(args.only)
    if not snap:
        raise SystemExit("no nodes")
    # Spread tasks round-robin across every node, ordered by spare capacity
    # (most-spare first). All nodes here have identical CPU; this balances.
    names = [i["name"] for i in sorted(snap, key=lambda i: -i["capacity"])]
    assignment = [names[t % len(names)] for t in range(args.count)]
    print("[route] " + ", ".join(assignment), file=sys.stderr)

    def task(pair):
        task_id, node = pair
        cmd = args.task.replace("{i}", str(task_id))
        t0 = time.time()
        code, out = run_on(node, cmd, timeout=args.timeout)
        return task_id, node, code, time.time() - t0, out

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(args.count, args.jobs))) as pool:
        results = list(pool.map(task, enumerate(assignment)))

    results.sort()
    for task_id, node, code, wall, out in results:
        print(f"--- task {task_id} on {node} (exit={code}, {wall:.2f}s)")
        if out.strip():
            print(out.rstrip())
    total = sum(r[3] for r in results)
    print(f"\n[route] {len(results)} tasks; serial-wall-sum={total:.2f}s; nodes={sorted({r[1] for r in results})}", file=sys.stderr)
    return 0 if all(r[2] == 0 for r in results) else 1


def cmd_benchmark(args) -> int:
    seconds = args.seconds
    spin_cmd = (
        "python3 -c "
        + shlex.quote(
            "import time; t=time.time()+%s; n=0" % seconds
            + "\nwhile time.time()<t: n+=1"
            + "\nprint(n)"
        )
    )
    print(f"CPU benchmark: {seconds}s spin, iterations counted\n")

    print("--- local")
    t0 = time.time()
    local = subprocess.run(["sh", "-c", spin_cmd], capture_output=True, text=True, timeout=seconds + 30)
    print(f"local wall={time.time()-t0:.2f}s out={(local.stdout or local.stderr).strip()[-80:]}")

    snap = snapshot(args.only)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(snap))) as pool:
        results = list(pool.map(lambda i: run_on(i["name"], spin_cmd, timeout=seconds + 60), snap))
    for i, (code, out) in zip(snap, results):
        print(f"--- {i['name']} (nproc={i['nproc']}, cap={i['capacity']:.2f}) exit={code} out={out.strip()[-80:]}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Compute-routing across studio containers")
    parser.add_argument("command", choices=["status", "run", "fanout", "benchmark"])
    parser.add_argument("--exec", dest="command_str", help="command to run")
    parser.add_argument("--count", type=int, default=6, help="number of tasks for fanout")
    parser.add_argument("--jobs", type=int, default=8, help="max concurrent tasks")
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--only", nargs="*", help="restrict to these node names")
    parser.add_argument("--seconds", type=float, default=3.0, help="benchmark duration")
    args = parser.parse_args()
    # `--exec` carries the task string; `args.command` stays the subcommand.
    if args.command in ("run", "fanout") and not args.command_str:
        raise SystemExit("--exec is required")
    args.task = args.command_str or ""

    handlers = {"status": cmd_status, "run": cmd_run, "fanout": cmd_fanout, "benchmark": cmd_benchmark}
    return handlers[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
