#!/usr/bin/env python3
"""
ray_offload.py — run a Ray job inside a studio container via mshell.

This is step 3 of the pipeline:
    1) create_studio.py   (container deployment, `ms`)
    2) mshell.py          (connect / run shell)
    3) ray_offload.py     (load balancing: Ray scheduler, replacing the simple
                           compute.py router; Tailscale not required)

The selected node installs Ray (if needed), starts a **single-node** Ray cluster
(`ray start --head`), and runs `@ray.remote` tasks; Ray load-balances them
across all CPUs on that container. Compute is offloaded off the local machine.

See RAY.md for why multi-*container* Ray can't form in this sandbox.

Usage
-----
    python3 ray_offload.py --node primary --count 8 --num-cpus 2 --script work.py

`work.py` must define `def work(i): ... return <json-serializable>`.
A ready example is generated if --script is omitted.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import mshell  # noqa: E402

CONFIG = HERE / "studios.json"
RESULTS_MARKER = "RAY_RESULTS_JSON"

DEFAULT_WORK = """def work(i):
    import time
    time.sleep(0.05)
    return {"i": i, "square": i * i}
"""

RAY_DRIVER_TEMPLATE = """import json, ray
ray.init(address="auto")
{work_source}
@ray.remote
def _remote_work(i):
    return work(i)
print("CLUSTER", ray.cluster_resources())
results = ray.get([_remote_work.remote(i) for i in range({count})])
print("{marker}", json.dumps(results))
"""


def make_studio(name: str, timeout: float = 60.0) -> mshell.Studio:
    data = json.loads(CONFIG.read_text())
    items = data.get("studios", data) if isinstance(data, dict) else data
    c = next(c for c in items if c["name"] == name)
    return mshell.Studio(name=name, base_url=c["base_url"], password=c["password"], timeout=timeout)


def studio_names() -> list[str]:
    data = json.loads(CONFIG.read_text())
    items = data.get("studios", data) if isinstance(data, dict) else data
    return [c["name"] for c in items]


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a Ray job on a studio container via mshell")
    parser.add_argument("--node", help="studio name (default: first)", default=None)
    parser.add_argument("--count", type=int, default=8, help="number of @ray.remote tasks")
    parser.add_argument("--num-cpus", type=int, default=2, help="CPUs for the Ray node")
    parser.add_argument("--script", help="local python file defining `def work(i): ... return`")
    parser.add_argument("--timeout", type=float, default=240.0)
    parser.add_argument("--no-install", action="store_true", help="skip `pip install ray` inside the container")
    args = parser.parse_args()

    node = args.node or studio_names()[0]
    work_source = DEFAULT_WORK if not args.script else Path(args.script).read_text()
    driver = RAY_DRIVER_TEMPLATE.format(
        work_source=work_source.strip(),
        count=args.count,
        marker=RESULTS_MARKER,
    )

    studio = make_studio(node)
    # Build a single shell command: install ray, start head, run driver.
    cmd = (
        "set -e\n"
        + ("" if args.no_install else
           "python3 -c 'import ray' 2>/dev/null || pip install -q --disable-pip-version-check 'ray[default]==2.49.0'\n")
        + "ray stop -f >/dev/null 2>&1 || true\n"
        + f"ray start --head --num-cpus={args.num_cpus} --dashboard-host=127.0.0.1 >/tmp/ray_start.log 2>&1\n"
        + "sleep 4\n"
        + f"cat > /tmp/ray_driver.py <<'__RAY_EOF__'\n{driver}\n__RAY_EOF__\n"
        + "python3 /tmp/ray_driver.py 2>&1 | tail -n 12\n"
    )
    try:
        code, out = studio.run(cmd, timeout=args.timeout)
    finally:
        studio.close()

    print(out.strip())

    # Surface the JSON results on stdout for the caller.
    match = re.search(rf"{RESULTS_MARKER} (.+)", out)
    if match:
        try:
            results = json.loads(match.group(1).strip())
            print("\n[ray] results:")
            print(json.dumps(results, indent=2))
            return 0 if code == 0 else 1
        except json.JSONDecodeError:
            pass
    print("\n[ray] could not parse results marker; raw output above.", file=sys.stderr)
    return 1 if code not in (0, None) else 0


if __name__ == "__main__":
    sys.exit(main())
