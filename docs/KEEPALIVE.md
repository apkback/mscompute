# Keepalive — external keep-alive for ModelScope studio terminals

Goal: **don't let the app go down** (ModelScope idle scale-down) by sending a
lightweight command to every container from **outside**, every ~2 minutes.

## `keepalive.sh` (pure bash system service)

`gradio-terminal/keepalive.sh` — pure-bash orchestrator; the only python is the
existing `mshell.py` client (or none, in `curl` mode).

```
bash keepalive.sh --once     # one pass (testing) — verified
bash keepalive.sh            # loop forever
```

### What each tick does
For every studio in `studios.json`:
```
MS_M_SESSION_ID=<owner's m_session_id> python3 mshell.py \
  --config studios.json --studio <name> --exec 'echo keepalive'
```
i.e. `mshell` opens a real PTY session and runs a command on the machine, which
means **real HTTPS traffic to the ModelScope gateway for that container**.
`MODE=curl` instead just `curl`s `/terminal/login` with `Cookie: m_session_id=…`
(**no python, no session**). Logs `keepalive.log`, `rc`, `wall`. `SIGTERM`-safe.

### `.sessions` (secret, gitignored, chmod 600)
```
yooounknown|ms-<uuid>
dracmac|ms-<uuid>
meowghost|ms-<uuid>
```
ModelScope `m_session_id` per **owner** (extracted from `ms`'s pickled cookie
jar). Required for **private** studios; lets one keepalive hit studios in all 3
accounts. `owner` = part of `studio` before `/`. Refresh after `ms login`.

### `studios.json`
Same file `mshell` uses. **Only studios listed here are kept alive.**

### There are actually 15 studios across 3 accounts (verified)
`ms studio list --owner <X>` reveals more than we created:
- `yooounknown`: node-01, node-02, node-03, node-04, **terminal** (5)
- `meowghost`: **fastghost**, web-terminal, web-terminal-2, web-terminal-3, web-terminal-4 (5)
- `dracmac`: d-01, d-02, d-03, d-04, d-05 (5)

**`turn_on_all.sh` (below) deploys all 15, `n=15`, rc=0.** But `studios.json`
currently lists **9** (4 `meowghost/web-terminal*` + 5 `dracmac/d-*`). Keepalive
covers only what's in `studios.json`. `yooounknown` (incl. node-01..04 +
`terminal`) + `meowghost/fastghost` need credentials/entries added to
`studios.json` (own hardened app + `WEB_PASSWORD` + `AUTH_SECRET`, not
verified) to be covered. 

### systemd (system service)
```
mkdir -p ~/.config/systemd/user
cp keepalive.service keepalive.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now keepalive.timer      # strict every-2-min cadence
# OR loop-inside variant:
systemctl --user enable --now keepalive.service    # internal sleep INTERVAL
```
`keepalive.service` `Restart=always`, `After=network-online.target`, sets
`KEEPALIVE_*`. `keepalive.timer` `OnUnitActiveSec=2min`. 
**No systemd?** `nohup bash keepalive.sh >> keepalive.log 2>&1 &`. 

### Knobs
`KEEPALIVE_INTERVAL` (120s), `KEEPALIVE_CMD` (`echo keepalive`),
`KEEPALIVE_MODE` (mshell|curl), `KEEPALIVE_JSON`, `KEEPALIVE_SESSIONS`,
`KEEPALIVE_LOG`, `KEEPALIVE_MSHELL`, `KEEPALIVE_DIR`. 

### Knobs verified
`bash keepalive.sh --once` → `n=9`, `rc=0`, `wall=6s`, `mode=mshell`, real
`echo keepalive` output; `PASS done`, no errors. 

## `turn_on_all.sh` (turn every device on once)

`gradio-terminal/turn_on_all.sh [--dry-run]`. `ms studio stop` exists; **no
`ms studio start`** — **`ms deploy <id> --repo-type studio`** re-pulls + rebuilds
+ restarts. Logs into each of `MODELSCOPE_API_TOKEN_1/2/3`, lists that owner's
studios (`ms studio list`), and `ms deploy`s every one. **No `ms delete`.**

```
source ~/.zshrc
bash turn_on_all.sh --dry-run    # list what would be deployed
bash turn_on_all.sh              # deploy/restart everything once
```

## `ray_keepalive.py` vs this
`ray_keepalive.py` is a Ray `@ray.remote echo` **inside** a container — it can't
run while the container is down and isn't external. **Use `keepalive.sh`.**

## Known limits (honest)
- **External keepalive only prevents idle scale-down _if_ ModelScope keys
  scale-down on gateway inactivity**, and only while this machine + service run.
  If ModelScope hard-scales to zero, no keepalive can run; recover with
  `ms deploy`. **Not verified which scale-down signal ModelScope uses.**
- `studios.json` (9) ⊂ 15 deployed; `yooounknown` nodes + `yooounknown/terminal`
  + `meowghost/fastghost` not in it. `node-01` not on Tailscale.
- `ms studio stop` ≠ delete; **no `ms studio delete`.** 
- `ms deploy` restart clears in-memory app state (sessions, `_RATE`, revocation).
- `studios.json`, `.sessions`, `.env` gitignored; **nothing pushed.**

## studios.json now has 14 working web-terminals (and 15 studios total)

Re-deployed the remaining 6 with a **new `WEB_PASSWORD` + `AUTH_SECOPE`(=`AUTH_SECRET`)**, latest hardened app, `ms deploy`, tailscale, registered:

- `yooounknown`: node-01..node-04 (+ tailscale), `terminal`
- `meowghost/fastghost`

**`studios.json` = 14 working web-terminals.** `ms studio list --owner` totals **15 studios**; `yooounknown/terminal` is a **Cloudflare tunnel**, not a ModelScope web-terminal (`GET /terminal/login` 404; `cloudflared` logs; `/terminal` absent). **It cannot be a 15th web-terminal unless you change that studio to a Gradio SDK / push `app.py` / set secrets**, and it's excluded from `studios.json` so keepalive won't choke.

So: **15 studios across 3 accounts; 14 working web-terminals kept alive; nothing pushed.**
