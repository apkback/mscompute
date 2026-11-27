# Next steps, plainly

You changed `ms` creds → new account → new studio containers will land under
**that** account. Containers are **PRIVATE**, not public. Nothing here pushes
for you; `mshell`/`create_studio` pushing to *ModelScope studios* is separate
and only happens when you run it.

## Private containers

- `create_studio.py` now defaults **`--visibility private`** (`ms create --visibility private`).
  Options: `private`, `public`, `internal`. (`ms studio settings` also has
  `protected`.) 
  ```bash
  python3 create_studio.py --name node --count 3                 # private
  python3 create_studio.py --name node --visibility private      # explicit
  ms studio settings <owner>/<name> --private                    # make an existing studio private
  ms studio settings <owner>/<name> --visibility private
  ```
- "Private" here = ModelScope repo/studio visibility. It does **not** replace
  app auth. The web terminal still needs **`WEB_PASSWORD`** (≥12) + **`AUTH_SECRET`**
  (≥32) + `hmac`. A private studio is only reachable by you/members at the
  ModelScope layer. 
- **Unknown / verify:** `mshell` talks to `https://<owner>-<name>.ms.fun/terminal/api/…`
  with `WEB_PASSWORD`. If a private studio's gateway *also* requires a
  ModelScope session, `mshell` must present it. We did **not** test private
  studios. Quick check: create one private, then
  `python3 mshell.py --studio X --exec 'echo ok'`. If it's `401/403`, we add
  ModelScope auth to `mshell`. 

## `ms` account changed

```bash
ms login                 # log in to the NEW account
ms whoami                # owner name = new account
```
- `create_studio.py` `--owner` defaults to `ms whoami`. 
- git token `~/.modelscope/credentials/git_token` (or `MS_GIT_TOKEN`) for the
  **new** account; `ms login` persists it. 
- `create_studio` clones/pushes `https://oauth2:<git_token>@www.modelscope.ai/studios/<owner>/<name>.git`. 
- `ms studio secret …`, `ms deploy …`, `ms studio list` all use the new account. 
- `studios.json` `base_url` becomes `https://<new-owner>-<name>.ms.fun`. 
- Existing `studios.json` entries point at the OLD account; rebuild/re-register. 

## Exactly what to do ahead (in order)

1. **`ms login`** to the new account; `ms whoami`. 
2. **Skim once:** `README.md`, `docs/MS-CLI.md`, `docs/NEXT-STEPS.md`, `SECURITY.md`, `gradio-terminal/RAY.md`. 
3. **Create private containers** (or make existing ones private):
   `python3 gradio-terminal/create_studio.py --name node --count 3 --visibility private`
   (or `ms studio settings … --private`). Remember `create_studio` will
   `ms create` + set secrets + push app + `ms deploy` unless `--no-push/--no-deploy`.
4. **Set required secrets per studio** (`ms studio secret add`):
   `WEB_PASSWORD`(≥12), `AUTH_SECRET`(≥32), `TERMINAL_USER=ms-terminal`,
   `LANG=C.UTF-8`, `LC_ALL=C.UTF-8`, optional `REDIS_URL`, `AUTH_TOKEN_TTL_SECONDS`.
   (`create_studio` sets these; **existing studios need `AUTH_SECRET`.**)
5. **`ms deploy <owner>/<name> --repo-type studio`.** 
6. **Verify:** `ms studio logs`; `python3 mshell.py --all --exec '…'`;
   `df -h` English; `echo $LANG`. 
7. **Test offloading once:** `compute.py …`, `ray_offload.py …`. 
8. **You push** this repo (we won't). 

## Short version

- `ms login` → new account. 
- Private studio, app-password + auth-secret still required. 
- `create_studio.py --visibility private`, or `ms studio settings --private`. 
- Fill `studios.json`, `ms deploy`, test `mshell`, test `compute.py`/Ray. 
- **No pushing by me.**
