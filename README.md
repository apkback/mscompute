# ModelScope — containerized web terminal + compute offloading

Turn ModelScope Studio containers (**Gradio SDK; no Docker binding / no real-name
verification**) into scriptable shells and a **compute-offloading pool** to
reduce local throttling.

**Properly structured repo. Nothing pushed. No secrets committed.** Containers are **private**; see [`docs/NEXT-STEPS.md`](docs/NEXT-STEPS.md) + [`docs/MS-CLI.md`](docs/MS-CLI.md).

## Three steps

```text
1) create_studio.py   →   2) mshell.py   →   3) Ray load balancing
   (deploy containers)     (connect)          (offload compute)
```

### 0. Set up `ms` CLI → see [`docs/MS-CLI.md`](docs/MS-CLI.md)

```bash
python3 -m pip install modelscope-hub        # package `modelscope-hub`; `ms`
ms login --token <API_TOKEN>                 # or interactive `ms login`
ms whoami                                    # confirm
```
`ms` + `git` required. No `push` is done by this repo's tooling unless you
ask; **you push**.

### 1. Container deployment (`ms` as the only dependency) — `gradio-terminal/create_studio.py`

```bash
cd gradio-terminal
python3 create_studio.py --name node --count 3
# options: --count N, --alias, --owner, --no-push, --no-deploy, --no-wait,
#          --wait, --config, --app-dir,
#          --tailscale, --ts-env            (Tailscale opt-in; see below)
```
Creates N Gradio studios; random `MsTerm-…` `WEB_PASSWORD`; random `AUTH_SECRET`;
sets `TERMINAL_USER=ms-terminal`; pushes `app.py` + `auth.py` + `requirements.txt`
+ `ms_deploy.json`; `ms deploy`; waits ready; writes **`studios.json`**
(gitignored). **No remote push; `--no-push` leaves a local clone.**

### 2. Connect with `mshell.py` — `gradio-terminal/mshell.py`

```bash
python3 mshell.py --list
python3 mshell.py --studio node --exec 'nproc; uname -a'
python3 mshell.py --all    --exec 'df -h /mnt/workspace'
python3 mshell.py --studio node            # interactive TTY
```
Stdlib-only. **Not raw SSH.** ModelScope exposes only app port `7860`; input is
**base64-POSTed** (`/terminal/api/input`) because the gateway drops client→server
WS frames and the edge WAF rejects shell-looking bodies; output is long-polled
(`/terminal/api/output`) / streamed (`/terminal/ws`). `studios.json` schema in
`studios.example.json`. `mkstemp`-style; `password` required.

### 3. Compute offloading

**Ray (recommended)** — `gradio-terminal/ray_offload.py`, `RAY.md`:
```bash
python3 ray_offload.py --node node --count 8 --num-cpus 2
python3 ray_offload.py --node node --count 8 --script work.example.py
# inside a container: sh ray_cluster.sh head | worker <head:port> | down
# periodic echo every ~2 min (NOT a native Ray cron; see notes):
python3 ray_keepalive.py --interval 120
```
Ray 2.49.0 inside container; **single-node** Ray load-balances `@ray.remote`
tasks across all CPUs. **No Tailscale required.**

**No-Ray fallback (works across ALL containers here):** `compute.py`
```bash
python3 compute.py status                         # nproc/load/mem; least-loaded
python3 compute.py run     --exec '…'
python3 compute.py fanout  --count 9 --exec '…{i}…'
python3 compute.py benchmark
```

## Security / hardening — `SECURITY.md`

Fail-closed `WEB_PASSWORD`(≥12) + `AUTH_SECRET`(≥32); **secrets stripped from
shell env**; `hmac.compare_digest`; **token TTL + revocation** (`auth.Auth`,
`/terminal/api/logout`, `/terminal/api/revoke-all`, `AUTH_TOKEN_TTL_SECONDS`);
**CSRF** (`_csrf_ok` + JSON + token + `_safe_next`); **distributed
rate-limiting** (`REDIS_URL` + `redis`, in-memory fallback); **non-root shell**
(`TERMINAL_USER=ms-terminal`); security headers; no anti-frame (embedded in
ModelScope iframe). **Known gaps** in `SECURITY.md`. Hardened `app.py`+`auth.py`
**must be pushed + `ms deploy`**; **not pushed here.**

## Layout

```
modelscope/
  README.md
  SECURITY.md                 # hardening + known gaps
  docs/MS-CLI.md              # `ms` CLI setup (this)
  .gitignore                  # secrets/caches
  Dockerfile, ms_deploy.json  # unused reference
  gradio-terminal/
    app.py                    # Gradio + PTY + xterm + HTTP API (hardened)
    auth.py                   # token TTL/revocation + RateLimiter (REDIS_URL)
    create_studio.py          # `ms` provisioning + --no-push/--no-deploy/--tailscale
    mshell.py                 # stdlib shell client
    compute.py                # no-Ray router
    ray_offload.py ray_cluster.sh RAY.md work.example.py
    ray_keepalive.py          # Ray periodic echo (not native cron)
    tailnet.py ts_bootstrap.sh# Tailscale (opt-in; NOT Ray; TCP unverified)
    studios.example.json      # committed template; studios.json gitignored
    ms_deploy.json requirements.txt README.md
```

## Container down? Make it up

ModelScope can scale-down on inactivity; in-memory lost; `/mnt/workspace` +
secrets + repo persist. **`ms deploy <owner>/<name> --repo-type studio`** re-pulls
+ rebuilds + restarts (no `ms studio start`; opening URL likely wakes; secrets
persist; revocation lost on restart; `mshell` reopen; `ray_offload` re-`ray
start --head` + reinstalls). **A keepalive inside can't run while down;** schedule
externally (`automation`/external cron) if needed. **Not verified.**

## License
MIT-style; adjust. `ms`/ModelScope + Ray have their own licenses.
