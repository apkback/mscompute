# Ray for compute offloading on the studio containers

Ray ([ray.io](https://www.ray.io)) replaces the hand-rolled `compute.py` router
with Ray's scheduler. No Tailscale.

## The 3-step pipeline

1. **Container deployment** — `create_studio.py` (`ms`).
   ```bash
   python3 create_studio.py --name node --count 3
   ```
   Creates N studio containers, random passwords, `AUTH_SECRET`, pushes the app,
   `ms deploy`, waits for readiness, writes `studios.json`.

2. **Connection** — `mshell.py`.
   ```bash
   python3 mshell.py --list
   python3 mshell.py --studio node --exec 'nproc'
   python3 mshell.py --all --exec 'uname -srm'
   python3 mshell.py --studio node            # interactive
   ```
   Real PTY shell over HTTP; works because the ModelScope gateway drops
   client→server WS frames, so input is base64 POST `/terminal/api/input`.
   `mshell.py` is stdlib-only. Or `python3 compute.py …` for the simple router.

3. **Load balancing** — **Ray**, `ray_offload.py`.
   ```bash
   python3 ray_offload.py --node primary --count 8 --num-cpus 2
   python3 ray_offload.py --node primary --count 8 --script work.py
   ```
   `work.py`:
   ```python
   def work(i):
       import time
       time.sleep(0.05)
       return {"i": i, "square": i * i}
   ```
   `ray_offload.py` (via `mshell`):
   - `pip install ray[default]==2.49.0` inside the container (once),
   - `ray start --head --num-cpus=N --dashboard-host=127.0.0.1`,
   - runs a driver `ray.init(address="auto")`, `@ray.remote def _remote_work`,
     `ray.get([_remote_work.remote(i) …])`,
   - Ray **load-balances tasks across all CPUs** on that node; prints
     `CLUSTER ray.cluster_resources()` and `RAY_RESULTS_JSON …`, which
     `ray_offload.py` re-prints as JSON.
   - `--node` chooses which container; `--num-cpus`; `--count`; `--timeout`.
   Compute runs in the container, off your local machine, reducing local
   throttling.

   Lower-level: `ray_cluster.sh` is meant to run **inside** a container:
   ```sh
   sh ray_cluster.sh head                     # start head
   sh ray_cluster.sh worker HEAD_HOST:6379    # join   (see caveat below)
   sh ray_cluster.sh down                     # stop
   ```

## Verified

- Ray **2.49.0** installs and runs inside the studio (Python 3.12, no Docker).
- Single-node cluster on one container: `ray status` → `0.0/2.0 CPU`,
  `ray.cluster_resources()` → `{'CPU': 2.0, ...}`; `@ray.remote` tasks ran and
  `ray.get` returned results; `ray_offload.py` printed parsed JSON.
- Connecting **inside** the container uses `172.32.x.x`/`127.0.0.1`, which works
  (`ray.init` → `Connected to Ray cluster …`, address `<pod-ip>:6379`).

## Honest limitation: multi-**container** Ray in this sandbox

I could not form a multi-node Ray cluster across the three containers, and I am
not claiming it works. Evidence:

- Raw pod-to-pod TCP is **blocked**: a process bound to `0.0.0.0:PORT` on node B
  is not reachable from node A on either interface (`eth0` `11.224.x.x`
  connection-refused, `eth1` `172.32.x.x` timeout); node A → node B `:7860`
  also refused. ModelScope only exposes each app via its public gateway on
  port 7860; only localhost works inside a pod.
- A worker on node B running `ray start --address=<head-ip>:6379` times out /
  `ConnectionError`, because it cannot reach `6379` on the head.
- The head advertises a private `<pod-ip>:6379` that other pods cannot dial.
- Ray needs several TCP ports (6379 GCS, 10001 client, 8265 dashboard, worker
  ranges, object-manager, node-manager) on a full mesh.

**What this means:** `ray_cluster.sh worker`, `ray start --address=…`, and
multi-node `ray.init`, `ray.util` placement groups, etc. **require inter-
container networking**. In this environment, use **single-node Ray inside one
container** for LB, or use **`compute.py`** which is already verified to spread
jobs across all containers over `mshell` (no extra networking).

**If you provide inter-container connectivity** (open ports, a shared network,
or an overlay), the multi-node recipe is:

```sh
# on node 1 (head), inside container
sh ray_cluster.sh head --node-ip-address=<reachable-head-ip>
# on node 2, inside container
sh ray_cluster.sh worker <head-ip>:6379 --node-ip-address=<node2-ip>
# driver (anywhere that can reach head):
ray.init(address="<head-ip>:6379"); @ray.remote …
```

We previously tried a Tailscale mesh for this and **could not verify Tailscale
TCP data** in these containers; per request we no longer rely on it. That work
is unused and can be ignored.
