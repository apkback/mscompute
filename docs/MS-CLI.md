# Setting up the `ms` CLI (ModelScope)

`ms` is the ModelScope CLI used by `create_studio.py`. It is shipped in the
**`modelscope-hub`** package (not `modelscope`). 

## Requirements

- **Python 3.8+** (`python3 -V`). On this machine `ms` is `modelscope-hub 0.7.2`.
- **`git`** on PATH (`git --version`) — `create_studio.py` clones/pushes the
  studio app repo.
- Internet access to `https://www.modelscope.ai`, plus `https://pkgs.tailscale.com`
  **only if** you pass `--tailscale`.
- A **ModelScope account**. Gradio-SDK studios need **no Docker binding and no
  real-name / Alibaba Cloud verification**.

## Install

```bash
python3 -m pip install --upgrade pip
python3 -m pip install modelscope-hub          # provides `ms`

# or isolated:
pipx install modelscope-hub                    # `pipx` (not required here)
uv tool install modelscope-hub                 # `uv` is available as `uv`

# optional full SDK (not needed for `ms`); `ms` warns "full ModelScope SDK not installed":
python3 -m pip install modelscope
```

Verify:

```bash
command -v ms                 # e.g. /home/you/.local/bin/ms
ms -V                         # -> modelscope-hub 0.7.2 (full ModelScope SDK not installed)
ms --help
```

## Authenticate with an API token

1. Sign up / log in at <https://www.modelscope.ai>.
2. Create an access token. On ModelScope this is under **Settings → Access
   Tokens** (account/API token). Treat it like a password.
3. Log in (persists credentials):

```bash
ms login                                  # interactive prompt for the token
ms login --token <YOUR_API_TOKEN>         # non-interactive  (`ms login --help`)
```

`ms login` **verifies** the token and persists it under
`~/.modelscope/credentials/` (`chmod 600`): `git_token`, `session`, `user`,
`cookies`. Confirm:

```bash
ms whoami        # username + email
ms logout        # clear persisted credentials
```

`create_studio.py` reads the **git token** from `~/.modelscope/credentials/git_token`
or **`MS_GIT_TOKEN`**, and clones/pushes
`https://oauth2:<git_token>@www.modelscope.ai/studios/<owner>/<name>.git`.
`--owner` defaults to `ms whoami` `username`.

> **Never commit `~/.modelscope`, `.env`, `studios.json`, or tokens.**
> `.gitignore` already excludes `.env`, `studios.json`, `*.key/pem`; keep it.

## Container visibility (PRIVATE by default)

`ms create --visibility {public,private,internal}`. `create_studio.py` defaults **`--visibility private`**. Existing studio: `ms studio settings <owner>/<name> --private`. Private = ModelScope visibility; app still needs `WEB_PASSWORD`+`AUTH_SECRET`. **Unverified for `mshell`:** if a private studio's gateway also requires a ModelScope session, `mshell` must present it; test. 

## What `create_studio.py` uses

- `ms create <owner>/<name> --repo-type studio --sdk-type gradio …`
- `ms studio secret add|update <id> KEY VALUE` (`WEB_PASSWORD`, `AUTH_SECRET`,
  `TERMINAL_USER`, `TS_*`, …)
- `ms studio logs <id>`, `ms deploy <id> --repo-type studio`, `ms studio list`,
  `ms studio stop`
- `git clone/push` to the studio repo
- `python3 mshell.py` (this repo) + `compute.py` / `ray_offload.py`

See `create_studio.py --help`. **`--no-push` / `--no-deploy`** stop before
pushing/deploying. `--no-push` leaves a local committed clone; **you push.**
**Nothing here pushes for you.**

## Git identity (separate from `ms`)

For this repo / studio repos, set git identity:

```bash
git config user.name  '<name>'
git config user.email '<email>'
# repo-local (recommended):
git -C . config user.name … ; git -C . config user.email …
```

`create_studio.py` uses `user.name=modelscope` / `user.email=modelscope@users.noreply.github.com`
for **studio-repo** commits; your repo identity is separate.

## Verify end-to-end (no push)

```bash
ms -V && ms whoami
python3 create_studio.py --name node --no-push --no-deploy   # stops before push/deploy
```
