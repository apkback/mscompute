#!/usr/bin/env python3
"""
create_studio.py — provision ModelScope Studio web-terminal nodes with `ms`.

Creates N Gradio studios, sets a random shell password + auth secret, pushes the
terminal app, deploys, waits until the node answers, and registers the
credentials in studios.json (the file consumed by mshell.py).

Dependencies: `ms` (logged in), `git`, Python 3.8+.

Examples
--------
    python3 create_studio.py --name web-terminal-3
    python3 create_studio.py --name node --count 3
    python3 create_studio.py --name node --count 2 --no-wait
    python3 create_studio.py --name node --alias lab --owner someone

Environment
-----------
MS_GIT_TOKEN   optional override for the git token
               (default: ~/.modelscope/credentials/git_token)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

SDK_VERSION = "6.29.1"
BASE_IMAGE = "ubuntu22.04-py312-torch2.10.0-modelscope1.37.0"
HARDWARE = "platform/2v-cpu-16g-mem"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "studios.json"
APP_FILES = ("app.py", "auth.py", "requirements.txt")


# --------------------------------------------------------------------------- #
# shell helpers
# --------------------------------------------------------------------------- #

def run(cmd: list[str], *, check: bool = True, timeout: float | None = None,
        capture: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        cmd,
        text=True,
        capture_output=capture,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"{' '.join(cmd)} failed ({proc.returncode}): {detail[:500]}")
    return proc


def ms(*args: str, check: bool = True, timeout: float | None = None) -> subprocess.CompletedProcess:
    exe = shutil.which("ms") or "ms"
    return run([exe, *args], check=check, timeout=timeout)


def git_in(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "user.name=modelscope",
         "-c", "user.email=modelscope@users.noreply.github.com", *args],
        cwd=str(cwd),
        text=True,
        capture_output=True,
        timeout=240,
    )


# --------------------------------------------------------------------------- #
# identity / config
# --------------------------------------------------------------------------- #

def current_owner() -> str:
    proc = ms("whoami", check=False)
    for line in (proc.stdout or "").splitlines():
        if line.lower().startswith("username"):
            _, _, value = line.partition(":")
            value = value.strip()
            if value:
                return value
    raise RuntimeError("could not read username from `ms whoami`; pass --owner")


def git_token() -> str:
    env = os.environ.get("MS_GIT_TOKEN", "").strip()
    if env:
        return env
    path = Path.home() / ".modelscope" / "credentials" / "git_token"
    if not path.exists():
        raise RuntimeError(
            f"git token not found at {path}; run `ms login` or set MS_GIT_TOKEN"
        )
    token = path.read_text().strip()
    if not token:
        raise RuntimeError(f"empty git token at {path}")
    return token


def load_config(path: Path) -> dict:
    if path.exists():
        try:
            data = json.loads(path.read_text())
        except json.JSONDecodeError as exc:
            raise SystemExit(f"invalid JSON in {path}: {exc}")
        if isinstance(data, dict) and isinstance(data.get("studios"), list):
            return data
        if isinstance(data, list):
            return {"studios": data}
    return {"studios": []}


def save_config(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)
    try:
        path.chmod(0o600)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# provisioning
# --------------------------------------------------------------------------- #

def make_password() -> str:
    # Printable, copy-paste friendly: no shell-hostile characters.
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
    body = "".join(secrets.choice(alphabet) for _ in range(20))
    return f"MsTerm-{body}"


def set_secret(repo_id: str, key: str, value: str) -> None:
    proc = ms("studio", "secret", "add", repo_id, key, value, check=False)
    if proc.returncode == 0:
        return
    proc = ms("studio", "secret", "update", repo_id, key, value, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"could not set secret {key} on {repo_id}: {detail[:400]}")


def write_deploy_config(dest: Path) -> None:
    dest.write_text(
        json.dumps(
            {
                "$schema": "https://modelscope.cn/api/v1/studios/deploy_schema.json",
                "sdk_type": "gradio",
                "sdk_version": SDK_VERSION,
                "resource_configuration": HARDWARE,
                "base_image": BASE_IMAGE,
            },
            indent=2,
        )
        + "\n"
    )


def modelscope_m_session_id() -> str:
    """Pull ModelScope `m_session_id` from `ms` pickled cookiejar (stdlib)."""
    env = os.environ.get("MS_M_SESSION_ID", "").strip()
    if env:
        return env
    path = Path.home() / ".modelscope" / "credentials" / "cookies"
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    try:
        import pickletools
        names = [a for _o, a, _p in pickletools.genops(data) if isinstance(a, str)]
        for i, val in enumerate(names):
            if val == "m_session_id" and i + 1 < len(names):
                return names[i + 1]
    except Exception:
        pass
    m = re.search(rb"m_session_id.{1,8}?(ms-[A-Za-z0-9-]+|[A-Za-z0-9_-]{16,})", data)
    return m.group(1).decode("ascii", "replace") if m else ""


def wait_ready(base_url: str, password: str, timeout: float) -> bool:
    """Poll until the node answers. Uses GET /terminal/login (no rate-limited
    login POST, no hammering the 5/60s login limiter)."""
    deadline = time.time() + timeout
    interval = 10.0
    msid = modelscope_m_session_id()
    headers = {"User-Agent": USER_AGENT, **({"Cookie": f"m_session_id={msid}"} if msid else {})}
    while time.time() < deadline:
        try:
            req = urllib.request.Request(f"{base_url}/terminal/login", headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=20) as resp:
                if resp.status == 200:
                    return True
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                time.sleep(interval)  # back off
        except (urllib.error.URLError, ValueError, TimeoutError):
            pass
        time.sleep(interval)
    return False


def read_env_file(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.exists():
        return data
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        data[k.strip()] = v.strip().strip('"').strip("'")
    return data


def setup_tailscale(name: str, env_path: Path) -> None:
    """Install + start tailscaled and authenticate headlessly inside a container."""
    tn = HERE / "tailnet.py"
    bootstrap = HERE / "ts_bootstrap.sh"
    if not tn.exists() or not bootstrap.exists():
        print(f"[{name}] --tailscale: tailnet.py / ts_bootstrap.sh not found; skipped", flush=True)
        return
    env = {**os.environ, **read_env_file(env_path)}
    print(f"[{name}] --tailscale: installing tailscaled + authenticating (env from {env_path})", flush=True)
    try:
        subprocess.run(
            [sys.executable, str(tn), "setup", "--only", name],
            env=env, check=False, timeout=900,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[{name}] --tailscale: {exc}", file=sys.stderr, flush=True)


def provision(
    repo_id: str,
    owner: str,
    name: str,
    alias: str,
    config_path: Path,
    app_dir: Path,
    token: str,
    wait_seconds: float,
    no_wait: bool,
    no_push: bool = False,
    no_deploy: bool = False,
    visibility: str = "private",
) -> dict:
    password = make_password()
    auth_secret = secrets.token_hex(32)
    base_url = f"https://{owner}-{name.lower()}.ms.fun"

    print(f"[{repo_id}] creating studio ...", flush=True)
    ms(
        "create", repo_id,
        "--repo-type", "studio",
        "--sdk-type", "gradio",
        "--sdk-version", SDK_VERSION,
        "--base-image", BASE_IMAGE,
        "--hardware", HARDWARE,
        "--exist-ok",
        "--visibility", visibility,
        "--description", f"Web terminal node {name} (provisioned by create_studio.py)",
    )

    print(f"[{repo_id}] setting secrets ...", flush=True)
    set_secret(repo_id, "WEB_PASSWORD", password)
    set_secret(repo_id, "AUTH_SECRET", auth_secret)
    set_secret(repo_id, "TERMINAL_USER", "ms-terminal")  # non-root shell (follow-up 1)
    set_secret(repo_id, "LANG", "C.UTF-8")               # English, not zh_*
    set_secret(repo_id, "LC_ALL", "C.UTF-8")

    work = Path(tempfile.mkdtemp(prefix=f"studio-{name}-"))
    clone_url = f"https://oauth2:{token}@www.modelscope.ai/studios/{repo_id}.git"
    try:
        print(f"[{repo_id}] cloning ...", flush=True)
        last = None
        for attempt in range(1, 7):
            proc = subprocess.run(
                ["git", "clone", "--depth", "1", clone_url, str(work / "repo")],
                text=True, capture_output=True,
            )
            if proc.returncode == 0:
                break
            last = (proc.stderr or proc.stdout).strip()
            time.sleep(3)
        else:
            raise RuntimeError(f"git clone failed: {last[:400]}")

        repo = work / "repo"
        for fname in APP_FILES:
            src = app_dir / fname
            if not src.exists():
                raise RuntimeError(f"missing {src}")
            shutil.copy2(src, repo / fname)
        write_deploy_config(repo / "ms_deploy.json")

        print(f"[{repo_id}] committing app locally ...", flush=True)
        git_in(["add", "-A"], repo)
        # A no-op commit is fine; if nothing changed, deploy still re-pulls.
        git_in(["commit", "-m", "Provision web terminal node"], repo, check=False)
        if no_push:
            print(f"[{repo_id}] --no-push: NOT pushing to origin. Local clone kept at {repo}; run: git -C {repo} push origin HEAD:master && ms deploy {repo_id} --repo-type studio", flush=True)
        else:
            print(f"[{repo_id}] pushing app ...", flush=True)
            push = git_in(["push", "origin", "HEAD:master"], repo)
            if push.returncode != 0:
                detail = (push.stderr or push.stdout).strip()
                raise RuntimeError(f"git push failed: {detail[:400]}")

        if no_push or no_deploy:
            print(f"[{repo_id}] not deploying (no_push/no_deploy); push + `ms deploy` yourself.", flush=True)
        else:
            print(f"[{repo_id}] deploying ...", flush=True)
            ms("deploy", repo_id, "--repo-type", "studio")
    finally:
        if no_push:
            print(f"[{repo_id}] leaving local clone at {work}/repo (not pushed, not deployed).", flush=True)
        else:
            shutil.rmtree(work, ignore_errors=True)

    ready = False
    if no_wait or no_push or no_deploy:
        print(f"[{repo_id}] --no-wait: not waiting for readiness", flush=True)
    else:
        print(f"[{repo_id}] waiting for {base_url} (up to {int(wait_seconds)}s) ...", flush=True)
        ready = wait_ready(base_url, password, wait_seconds)
        print(f"[{repo_id}] {'ready' if ready else 'NOT READY (check build logs)'}", flush=True)

    entry = {
        "name": alias,
        "studio": repo_id,
        "base_url": base_url,
        "password": password,
        "ready": ready,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    data = load_config(config_path)
    data["studios"] = [
        s for s in data["studios"]
        if s.get("studio") != repo_id and s.get("name") != alias
    ]
    data["studios"].append(entry)
    save_config(config_path, data)
    print(f"[{repo_id}] registered in {config_path}", flush=True)
    return entry


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main() -> int:
    parser = argparse.ArgumentParser(description="Create ModelScope Studio web-terminal nodes")
    parser.add_argument("--name", required=True, help="studio repo name (e.g. web-terminal-3)")
    parser.add_argument("--count", type=int, default=1,
                        help="create N nodes; names are <name>, <name>-2, ...")
    parser.add_argument("--alias", help="alias in studios.json (default: repo name)")
    parser.add_argument("--owner", help="ModelScope owner (default: `ms whoami`)")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG),
                        help="studios.json path (default: next to this script)")
    parser.add_argument("--app-dir", default=str(HERE),
                        help="directory holding app.py/requirements.txt")
    parser.add_argument("--wait", type=float, default=900.0,
                        help="seconds to wait for each node to answer (default 900)")
    parser.add_argument("--no-wait", action="store_true", help="do not poll readiness")
    parser.add_argument("--visibility", default="private", choices=["public", "private", "internal"],
                        help="studio visibility (default private; `ms create --visibility`). 'protected' only via `ms studio settings`.")
    parser.add_argument("--no-push", action="store_true", help="do NOT `git push` to the studio repo; commit locally only. You push yourself. (implies not deploying / not waiting)")
    parser.add_argument("--no-deploy", action="store_true", help="do NOT run `ms deploy`; push + deploy yourself")
    parser.add_argument("--tailscale", action="store_true", help="after deploy, install + start tailscaled inside the container and authenticate headlessly. Reads TS_AUTHKEY / TS_API_ACCESS_TOKEN / TN_DNS_NAME / PLAN from --ts-env (and env). Requires NOT --no-push and NOT --no-deploy.")
    parser.add_argument("--ts-env", default=str(HERE / ".env"), help="path to .env with TS_AUTHKEY / TS_API_ACCESS_TOKEN / TN_DNS_NAME (default gradio-terminal/.env)")
    args = parser.parse_args()

    owner = args.owner or current_owner()
    token = git_token()
    config_path = Path(args.config).expanduser()
    app_dir = Path(args.app_dir).expanduser()

    if args.count < 1:
        raise SystemExit("--count must be >= 1")

    results: list[dict] = []
    for i in range(args.count):
        name = args.name if i == 0 else f"{args.name}-{i + 1}"
        alias = (args.alias or name) if i == 0 else f"{args.alias or args.name}-{i + 1}"
        repo_id = f"{owner}/{name}"
        try:
            results.append(
                provision(
                    repo_id=repo_id,
                    owner=owner,
                    name=name,
                    alias=alias,
                    config_path=config_path,
                    app_dir=app_dir,
                    token=token,
                    wait_seconds=args.wait,
                    no_wait=args.no_wait,
                    no_push=args.no_push,
                    no_deploy=args.no_deploy,
                    visibility=args.visibility,
                )
            )
        except Exception as exc:  # keep going; report at the end
            print(f"[{repo_id}] ERROR: {exc}", file=sys.stderr, flush=True)

    if args.tailscale and not args.no_push and not args.no_deploy:
        for entry in results:
            setup_tailscale(entry["name"], Path(args.ts_env).expanduser())

    print("\n=== summary ===")
    for entry in results:
        print(f"{entry['name']:<16} {entry['base_url']}")
        print(f"{'':16} password: {entry['password']}")
        print(f"{'':16} studio:   {entry['studio']}")
    if not results:
        return 1
    ready = sum(1 for entry in results if entry["ready"])
    if not args.no_wait and ready != len(results):
        print(f"\n{ready}/{len(results)} nodes responded; check `ms studio logs <owner/name>`.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
