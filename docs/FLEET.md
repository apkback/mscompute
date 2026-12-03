# Fleet status and repair

`gradio-terminal/fleet.py` answers one question truthfully: **is each studio
actually serving?** It exists because a "keeper" that is running is not the same
as a fleet that is healthy.

## The two failure classes

| Symptom | What it really is | Who can fix it |
|---|---|---|
| monitor says `reconnecting` / `stale` | the monitor's own WebSocket/transport dropped. ModelScope's gateway closes idle WS connections and strips WS query params. The container may be fine. | nobody; reconnect and re-probe |
| `HTTP 503 no healthy upstream` | the container instance behind `*.ms.fun` is gone. The app process is not listening. | `ms deploy` only |

`ms studio list` can say **Running** in both cases. The lifecycle API is not a
health check. Probe the URL.

## Probe states

```
ok        HTTP 200 from /terminal/login
degraded  HTTP 200, but `mshell --exec` fails   (app up, PTY/auth broken)
auth      HTTP 401/403                          (app up, wrong m_session_id)
dead      HTTP 503 / "no healthy upstream"      (instance gone -> deploy)
unknown   timeout / DNS / TLS / other 5xx
skipped   no m_session_id for the owner in .sessions
```

## Commands

```bash
cd gradio-terminal
source ~/.zshrc                 # MODELSCOPE_API_TOKEN_1/2/3

python3 fleet.py status                  # read-only, fast
python3 fleet.py status --deep           # also runs a real command per node
python3 fleet.py repair --yes            # deploy only the dead ones
python3 fleet.py repair --yes --max 2 --min-age 1800
python3 fleet.py lock --yes              # force every studio private
```

`repair` probes, waits 10 s, probes again, then deploys only nodes that are
still 503. Deploys are rate-limited per studio by `.fleet_state.json`
(gitignored). It needs the owner token in the environment, because `ms` keeps a
single global login and a deploy must run as the studio's owner.

## Why an in-container keeper cannot recover a 503

If the gateway has no healthy upstream, your request never reaches the
container. Nothing running *inside* the container can revive it. The keeper must
run **outside** and must be able to call `ms deploy`.

That is also the bug behind "stuck at `monitoring_blocked`": if recovery is
gated on the monitoring session being healthy, and the monitoring session is
what broke, recovery can never start. **Monitoring state must never gate
repair.** Repair decision = external HTTP probe only.

## Ray workers = 0 is normal

Ray runs **single-node inside each container** (pod-to-pod TCP is blocked), so
there is no fleet-wide Ray cluster. `Active Ray workers: 0` means "no driver is
currently submitting", not "the fleet is down". Do not use it as a health
signal.

## After a deploy

`ms deploy` restarts the container, which kills `tailscaled`. The state in
`/mnt/workspace/.tailscale` persists, so restarting the daemon reconnects with
the same identity:

```bash
/mnt/workspace/.tailscale/tailscale --socket=/mnt/workspace/.tailscale/tailscaled.sock status
# or run keepalive with KEEPALIVE_TS_RESTART=1
```

Same for any in-memory app state: sessions, rate-limit counters and token
revocations are cleared by a deploy.

## Suggested schedule

External, so it survives the container:

```bash
# every 2 min: traffic (keepalive)
KEEPALIVE_CMD='tailscale status' KEEPALIVE_TS_RESTART=1 bash keepalive.sh

# every 10 min: real repair (only deploys what is actually dead)
python3 fleet.py repair --yes --max 2 --min-age 1800
```

Windows:

```powershell
schtasks /create /sc minute /mo 2  /tn keepalive    /tr "pwsh -File C:\path\gradio-terminal\keepalive.ps1 -Once"
schtasks /create /sc minute /mo 10 /tn fleet-repair /tr "python C:\path\gradio-terminal\fleet.py repair --yes --max 2"
```
