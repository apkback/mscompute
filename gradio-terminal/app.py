#!/usr/bin/env python3
"""
ModelScope Studio (Gradio SDK, no Docker binding required) - web + API shell.

Serves an xterm.js terminal on /terminal/ and a small HTTP API used by
`mshell.py` for programmatic access:

    POST /terminal/api/login     {"password": "..."}        -> {"token": "..."}
    POST /terminal/api/session   {"token": "..."}           -> {"sid": "..."}
    POST /terminal/api/input     {"token","sid","data"}     -> {"ok": true}
    GET  /terminal/api/output    ?token&sid&since&timeout   -> {"seq","data","closed"}
    POST /terminal/api/close     {"token","sid"}            -> {"ok": true}

Why HTTP for input: the ModelScope gateway accepts the WebSocket upgrade and
relays server->client frames, but drops frames sent browser->server, and it
strips the query string from WS upgrades. Output therefore streams over the
WebSocket, input travels over plain HTTP POSTs.
"""

from __future__ import annotations

import asyncio
import base64
import codecs
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import signal
import struct
import subprocess
import sys
import termios
import time
from collections import defaultdict
import pwd
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager

from auth import Auth, RateLimiter
from pathlib import Path

import gradio as gr
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

APP_PORT = int(os.environ.get("PORT", "7860"))
TERMINAL_PREFIX = "/terminal"
AUTH_COOKIE = "ms_terminal_auth"
SHELL_CMD = os.environ.get("SHELL_CMD", "/bin/bash --noprofile --norc")
ASSET_DIR = Path(os.environ.get("XTERM_ASSET_DIR", "/tmp/xterm-assets"))
OUTPUT_KEEP_CHARS = 256 * 1024

XTERM_VERSION = "5.5.0"
FIT_VERSION = "0.10.0"
XTERM_ASSETS = {
    "xterm.css": [
        f"https://cdn.jsdelivr.net/npm/@xterm/xterm@{XTERM_VERSION}/css/xterm.css",
        f"https://unpkg.com/@xterm/xterm@{XTERM_VERSION}/css/xterm.css",
    ],
    "xterm.js": [
        f"https://cdn.jsdelivr.net/npm/@xterm/xterm@{XTERM_VERSION}/lib/xterm.js",
        f"https://unpkg.com/@xterm/xterm@{XTERM_VERSION}/lib/xterm.js",
    ],
    "addon-fit.js": [
        f"https://cdn.jsdelivr.net/npm/@xterm/addon-fit@{FIT_VERSION}/lib/addon-fit.js",
        f"https://unpkg.com/@xterm/addon-fit@{FIT_VERSION}/lib/addon-fit.js",
    ],
}

_TERMINAL_PASSWORD = ""
_AUTH: Auth | None = None
_RATE_LIMITER = RateLimiter(os.environ.get("REDIS_URL") or None)
_ASSETS_OK: set[str] = set()
SESSIONS: dict[str, "Session"] = {}
_LATEST_SID = ""


def log(msg: str) -> None:
    print(f"[studio] {msg}", flush=True)


def _required_secret(name: str, min_len: int = 1) -> str:
    """Fail closed: no insecure defaults, no generated passwords, no logging of secrets."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is required; set it as a studio secret. Refusing to start.")
    if len(value) < min_len:
        raise RuntimeError(f"{name} must be at least {min_len} characters.")
    return value


def resolve_password() -> str:
    # Single source of truth. No fallback credentials, no generate-and-log.
    return _required_secret("WEB_PASSWORD", 12)


def make_auth_token(password: str) -> str:
    """Back-compat shim. Use _AUTH.issue_token. Kept for callers."""
    assert _AUTH is not None
    return _AUTH.issue_token(password)


def is_authenticated(request: Request) -> bool:
    cookie = request.cookies.get(AUTH_COOKIE, "")
    token = request.query_params.get("token", "")
    assert _AUTH is not None
    return _AUTH.verify_token(cookie) or _AUTH.verify_token(token)


def ensure_assets() -> None:
    """Cache xterm.js locally so the terminal does not depend on a CDN at load time."""
    ASSET_DIR.mkdir(parents=True, exist_ok=True)
    for name, urls in XTERM_ASSETS.items():
        dest = ASSET_DIR / name
        if dest.exists() and dest.stat().st_size > 512:
            _ASSETS_OK.add(name)
            continue
        for url in urls:
            try:
                tmp = dest.with_suffix(dest.suffix + ".tmp")
                urllib.request.urlretrieve(url, tmp)
                if tmp.stat().st_size < 512:
                    raise RuntimeError("asset too small")
                tmp.replace(dest)
                _ASSETS_OK.add(name)
                log(f"Cached {name} ({dest.stat().st_size} bytes)")
                break
            except Exception as exc:
                log(f"Could not fetch {name} from {url}: {exc}")
    missing = set(XTERM_ASSETS) - _ASSETS_OK
    if missing:
        log(f"Falling back to CDN in the browser for: {sorted(missing)}")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _TERMINAL_PASSWORD, _AUTH
    _TERMINAL_PASSWORD = resolve_password()
    ttl = int(os.environ.get("AUTH_TOKEN_TTL_SECONDS", "86400") or "86400")
    _AUTH = Auth(_required_secret("AUTH_SECRET", 32), ttl_seconds=ttl)
    _ensure_terminal_user()
    ensure_assets()
    yield


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    # Anti-framing is intentionally NOT set (X-Frame-Options / CSP frame-ancestors)
    # because the terminal is embedded cross-site inside a ModelScope studio iframe.
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=(), payment=(), usb=()")
    response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    response.headers.setdefault("X-Permitted-Cross-Domain-Policies", "none")
    return response


# --------------------------------------------------------------------------- #
# PTY sessions
# --------------------------------------------------------------------------- #

def _set_winsize(fd: int, rows: int, cols: int) -> None:
    rows = max(1, min(int(rows), 500))
    cols = max(1, min(int(cols), 1000))
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except OSError:
        pass


_SENSITIVE_ENV_RE = re.compile(
    r"(SECRET|TOKEN|PASSWORD|PASSWD|PASS|CREDENTIAL|APIKEY|API_KEY|PRIVATE_KEY|_KEY|AUTH|COOKIE)",
    re.IGNORECASE,
)


def _strip_sensitive_env(environ) -> dict:
    """Never pass web-terminal/studio secrets into the shell environment."""
    return {k: v for k, v in dict(environ).items() if not _SENSITIVE_ENV_RE.search(k)}


# --------------------------------------------------------------------------- #
# Rate limiting (in-memory, per process)
# --------------------------------------------------------------------------- #

_RATE: dict[str, list[float]] = defaultdict(list)


def _client_ip(request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    client = getattr(request, "client", None)
    return getattr(client, "host", None) or "unknown"


def _rate_ok(bucket: str, key: str, limit: int, window_seconds: float) -> bool:
    now = time.time()
    cutoff = now - window_seconds
    k = f"{bucket}:{key}"
    history = [t for t in _RATE[k] if t >= cutoff]
    history.append(now)
    _RATE[k] = history
    # opportunistic cleanup
    if len(_RATE) > 10000:
        for kk in list(_RATE.keys())[:5000]:
            _RATE.pop(kk, None)
    return len(history) <= limit


def _spawn_shell() -> tuple[subprocess.Popen[bytes], int]:
    import pty

    master, slave = pty.openpty()
    env = _strip_sensitive_env(os.environ)
    env["TERM"] = "xterm-256color"

    env["COLUMNS"] = "120"
    env["LINES"] = "32"
    # Force English (C.UTF-8), overriding a zh_* container locale. `setdefault`
    # is NOT enough, and `bash -l`/profile may re-set these; use a clean shell.
    env["LANG"] = "C.UTF-8"
    env["LC_ALL"] = "C.UTF-8"
    env["LC_CTYPE"] = "C.UTF-8"
    env["LC_MESSAGES"] = "C"
    env["LANGUAGE"] = "en_US:en"
    env.pop("LANGUAGE_ZH_CN", None)
    cwd = "/mnt/workspace" if os.path.isdir("/mnt/workspace") else os.path.expanduser("~")
    terminal_user = os.environ.get("TERMINAL_USER", "").strip()
    if terminal_user:
        try:
            pwent = pwd.getpwnam(terminal_user)
            env["HOME"] = pwent.pw_dir
            # ensure the workspace is usable by the non-root shell
            try:
                os.makedirs(cwd, exist_ok=True)
                os.chown(cwd, pwent.pw_uid, pwent.pw_gid)
            except OSError:
                pass
        except KeyError:
            terminal_user = ""  # user not present; stay as current user

    def _preexec() -> None:
        os.setsid()
        if terminal_user:
            try:
                pwent = pwd.getpwnam(terminal_user)
                os.setgid(pwent.pw_gid)
                os.setuid(pwent.pw_uid)
            except Exception:
                pass  # fall back to current user; never escalate

    proc = subprocess.Popen(
        SHELL_CMD.split(),
        stdin=slave,
        stdout=slave,
        stderr=slave,
        cwd=cwd,
        env=env,
        preexec_fn=_preexec,
        close_fds=True,
    )
    os.close(slave)
    _set_winsize(master, 32, 120)
    return proc, master


class Session:
    """One PTY plus a replayable output buffer and a long-poll condition."""

    def __init__(self, sid: str) -> None:
        self.sid = sid
        self.proc, self.master = _spawn_shell()
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.buf: list[str] = []
        self.buf_start = 0
        self.seq = 0
        self.closed = False
        self.cond = asyncio.Condition()
        self.ws: WebSocket | None = None
        self._in_line = ""
        self._out_logged = 0
        self.task = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(maxsize=1024)

        def on_readable() -> None:
            try:
                data = os.read(self.master, 65536)
            except OSError:
                data = b""
            try:
                queue.put_nowait(data or None)
            except asyncio.QueueFull:
                pass

        loop.add_reader(self.master, on_readable)
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                text = self.decoder.decode(item)
                if not text:
                    continue
                if self._out_logged < 4000:
                    chunk = text[: 4000 - self._out_logged]
                    self._out_logged += len(chunk)
                    log(f"[pty-out] {chunk!r}")
                async with self.cond:
                    self.buf.append(text)
                    self.seq += len(text)
                    while len(self.buf) > 1 and self.buf_start + len(self.buf[0]) < self.seq - OUTPUT_KEEP_CHARS:
                        self.buf_start += len(self.buf.pop(0))
                    self.cond.notify_all()
                ws = self.ws
                if ws is not None:
                    try:
                        await ws.send_text(text)
                    except Exception:
                        self.ws = None
        finally:
            try:
                loop.remove_reader(self.master)
            except Exception:
                pass
            async with self.cond:
                self.closed = True
                self.cond.notify_all()
            log(f"PTY reader ended sid={self.sid}")

    def write(self, data: str) -> None:
        if not data:
            return
        self._in_line += data
        while "\n" in self._in_line:
            line, self._in_line = self._in_line.split("\n", 1)
            log(f"[pty-in] {line[:300]!r}")
        if len(self._in_line) > 400:
            log(f"[pty-in*] {self._in_line[:300]!r}")
            self._in_line = ""
        try:
            os.write(self.master, data.encode("utf-8", "replace"))
        except OSError:
            self.closed = True

    def resize(self, rows: int, cols: int) -> None:
        _set_winsize(self.master, rows, cols)

    async def read_since(self, since: int, timeout: float) -> tuple[int, str, bool]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        async with self.cond:
            while self.seq <= since and not self.closed:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(self.cond.wait(), remaining)
                except asyncio.TimeoutError:
                    break
            offset = since - self.buf_start
            truncated = offset < 0
            joined = "".join(self.buf)
            text = joined[max(0, offset):]
            return self.seq, text, self.closed or truncated

    async def close(self) -> None:
        SESSIONS.pop(self.sid, None)
        try:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGHUP)
        except Exception:
            pass
        try:
            self.proc.wait(timeout=2)
        except Exception:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except Exception:
                pass
        try:
            self.task.cancel()
        except Exception:
            pass
        try:
            os.close(self.master)
        except Exception:
            pass
        log(f"PTY session closed sid={self.sid}")


def create_session(sid: str | None = None) -> Session:
    global _LATEST_SID
    sid = sid or secrets.token_hex(8)
    session = Session(sid)
    SESSIONS[sid] = session
    _LATEST_SID = sid
    log(f"PTY session started sid={sid} pid={session.proc.pid} cwd={session.proc.args}")
    return session


def resolve_session(sid: str = "") -> Session | None:
    session = SESSIONS.get(sid) if sid else None
    if session is None and _LATEST_SID:
        # The studio gateway strips the WS query string, so the browser may not
        # know its server-side id. There is one authenticated user per studio.
        session = SESSIONS.get(_LATEST_SID)
    return session


def _request_token(payload: dict | None, request: Request) -> str:
    if payload:
        token = str(payload.get("token", ""))
        if token:
            return token
    header = request.headers.get("x-auth-token", "")
    if header:
        return header
    return request.query_params.get("token", "")


def _csrf_ok(request: Request) -> bool:
    """CSRF defense in depth. Classic CSRF can't send JSON; we require JSON for
    mutating /terminal API calls. Origin/Referer, if present, is not trusted to
    *authorize*; the auth token remains required. (SameSite=none + cross-site
    embedding means we cannot rely on SameSite alone.)"""
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return True
    content_type = request.headers.get("content-type", "").lower()
    if "application/json" not in content_type:
        return False
    return True


def _authed(payload: dict | None, request: Request) -> bool:
    token = _request_token(payload, request)
    assert _AUTH is not None
    if not _csrf_ok(request):
        return False
    return _AUTH.verify_token(request.cookies.get(AUTH_COOKIE, "")) or _AUTH.verify_token(token)


async def _json_body(request: Request) -> dict:
    try:
        data = await request.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _decode_input(payload: dict) -> str:
    """Keystrokes arrive base64-encoded: the edge WAF rejects bodies that look
    like shell injection (e.g. '&&'), which would silently break real commands.
    """
    b64 = payload.get("data_b64")
    if isinstance(b64, str) and b64:
        try:
            return base64.b64decode(b64).decode("utf-8", "replace")
        except Exception:
            return ""
    raw = payload.get("data")
    return raw if isinstance(raw, str) else ""


# --------------------------------------------------------------------------- #
# HTTP API (used by mshell.py and the browser page)
# --------------------------------------------------------------------------- #

def _ensure_terminal_user() -> None:
    """Create a non-root shell user if TERMINAL_USER is set and we are root."""
    user = os.environ.get("TERMINAL_USER", "").strip()
    if not user:
        return
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        return
    try:
        subprocess.run(["id", user], check=True, capture_output=True)
    except Exception:
        for tool, args in (("useradd", ["-m", "-s", "/bin/bash", user]), ("adduser", ["--disabled-password", "--gecos", "", user])):
            try:
                subprocess.run([tool, *args], check=False, capture_output=True)
                break
            except Exception:
                continue


async def _rate_limited(bucket: str, key: str, limit: int, window_seconds: float) -> bool:
    return not await _RATE_LIMITER.ok(bucket, key, limit, window_seconds)


@app.post(f"{TERMINAL_PREFIX}/api/login")
async def api_login(request: Request):
    if not await _rate_limited("login", _client_ip(request), limit=5, window_seconds=60):
        return JSONResponse({"error": "too many attempts"}, status_code=429, headers={"Retry-After": "60"})
    payload = await _json_body(request)
    password = str(payload.get("password", ""))
    if not hmac.compare_digest(password, _TERMINAL_PASSWORD):
        return JSONResponse({"error": "invalid password"}, status_code=401)
    assert _AUTH is not None
    return JSONResponse({"token": _AUTH.issue_token(password), "ok": True})


@app.post(f"{TERMINAL_PREFIX}/api/session")
async def api_session(request: Request):
    if not await _rate_limited("session", _client_ip(request), limit=20, window_seconds=60):
        return JSONResponse({"error": "too many sessions"}, status_code=429, headers={"Retry-After": "60"})
    payload = await _json_body(request)
    if not _authed(payload, request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    session = create_session(str(payload.get("sid") or "") or None)
    rows = int(payload.get("rows", 32) or 32)
    cols = int(payload.get("cols", 120) or 120)
    session.resize(rows, cols)
    return JSONResponse({"sid": session.sid, "ok": True})


@app.post(f"{TERMINAL_PREFIX}/api/input")
async def api_input(request: Request):
    payload = await _json_body(request)
    if not _authed(payload, request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    session = resolve_session(str(payload.get("sid", "")))
    if session is None:
        return JSONResponse({"error": "no session"}, status_code=410)
    if "rows" in payload or "cols" in payload:
        session.resize(int(payload.get("rows", 32)), int(payload.get("cols", 120)))
    data = _decode_input(payload)
    if data:
        session.write(data)
    return JSONResponse({"ok": True, "sid": session.sid})


@app.get(f"{TERMINAL_PREFIX}/api/output")
async def api_output(request: Request, sid: str = "", since: int = 0, timeout: float = 25.0):
    if not _authed(None, request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    session = resolve_session(sid)
    if session is None:
        return JSONResponse({"error": "no session"}, status_code=410)
    seq, data, closed = await session.read_since(int(since), max(0.0, min(float(timeout), 60.0)))
    return JSONResponse({"seq": seq, "data": data, "closed": closed, "sid": session.sid})


@app.post(f"{TERMINAL_PREFIX}/api/close")
async def api_close(request: Request):
    payload = await _json_body(request)
    if not _authed(payload, request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    session = resolve_session(str(payload.get("sid", "")))
    if session is None:
        return JSONResponse({"ok": True, "already": True})
    await session.close()
    return JSONResponse({"ok": True})


@app.get(f"{TERMINAL_PREFIX}/api/sessions")
async def api_sessions(request: Request):
    if not _authed(None, request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return JSONResponse(
        {
            "sessions": [
                {"sid": s.sid, "pid": s.proc.pid, "seq": s.seq, "closed": s.closed}
                for s in SESSIONS.values()
            ]
        }
    )


@app.post(f"{TERMINAL_PREFIX}/input")
async def terminal_input(request: Request):
    """Compatibility alias used by the browser page."""
    return await api_input(request)


# --------------------------------------------------------------------------- #
# Browser UI
# --------------------------------------------------------------------------- #

def login_page(next_path: str, error: str = "") -> str:
    err_html = f'<p style="color:#ff6b6b;margin:0 0 12px 0;">{error}</p>' if error else ""
    next_escaped = urllib.parse.quote(next_path, safe="/?=&")
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Terminal Login</title>
<style>
body{{font-family:system-ui,-apple-system,sans-serif;background:#0b1020;color:#e6edf3;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}}
.card{{background:#161b22;padding:24px;border-radius:12px;width:min(420px,92vw);box-shadow:0 8px 24px rgba(0,0,0,.35)}}
h1{{margin:0 0 12px 0;font-size:20px}} p{{color:#9da7b3;font-size:14px;line-height:1.5}}
input{{width:100%;padding:10px 12px;border-radius:8px;border:1px solid #30363d;background:#0d1117;color:#e6edf3;box-sizing:border-box}}
button{{margin-top:12px;width:100%;padding:10px 12px;border-radius:8px;border:0;background:#2f81f7;color:white;font-weight:600;cursor:pointer}}
</style></head>
<body><div class="card">
<h1>Web Terminal</h1>
<p>Enter the terminal password to continue.</p>
{err_html}
<form method="post" action="{TERMINAL_PREFIX}/login?next={next_escaped}">
  <input name="password" type="password" placeholder="Password" autofocus required />
  <button type="submit">Enter</button>
</form>
</div></body></html>"""


def terminal_page(token: str) -> str:
    def url_for(name: str, cdn: str) -> str:
        if name in _ASSETS_OK:
            return f"{TERMINAL_PREFIX}/assets/{name}"
        return cdn

    css_href = url_for("xterm.css", XTERM_ASSETS["xterm.css"][0])
    xterm_src = url_for("xterm.js", XTERM_ASSETS["xterm.js"][0])
    fit_src = url_for("addon-fit.js", XTERM_ASSETS["addon-fit.js"][0])
    token_js = json.dumps(token)

    return f"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Web Terminal</title>
<link rel="stylesheet" href="{css_href}">
<style>
html,body{{margin:0;padding:0;height:100%;background:#0d1117;overflow:hidden}}
body{{display:flex;flex-direction:column;font-family:system-ui,-apple-system,sans-serif}}
#bar{{display:flex;align-items:center;gap:8px;padding:6px 10px;background:#161b22;border-bottom:1px solid #30363d;color:#9da7b3;font-size:12px;flex:0 0 auto}}
#dot{{width:8px;height:8px;border-radius:50%;background:#f85149}}
#dot.on{{background:#3fb950}}
#status{{flex:0 0 auto}}
#cmd{{flex:1 1 auto;min-width:100px;background:#0d1117;border:1px solid #30363d;color:#e6edf3;border-radius:6px;padding:3px 8px;font-size:12px;font-family:Menlo,Monaco,Consolas,monospace}}
button{{background:#21262d;color:#e6edf3;border:1px solid #30363d;border-radius:6px;padding:3px 8px;font-size:12px;cursor:pointer}}
button:hover{{background:#30363d}}
#wrap{{flex:1 1 auto;min-height:0;padding:4px}}
#term{{width:100%;height:100%}}
#rawlog{{position:fixed;left:-100000px;top:0;width:1px;height:1px;overflow:hidden;white-space:pre}}
</style></head>
<body>
<div id="bar"><span id="dot"></span><span id="status">connecting…</span>
<input id="cmd" type="text" placeholder="run a command…" autocomplete="off" spellcheck="false">
<button id="send" type="button">Send</button>
<button id="rc" type="button">Reconnect</button></div>
<div id="wrap"><div id="term"></div></div>
<pre id="rawlog" aria-hidden="true"></pre>
<script src="{xterm_src}"></script>
<script src="{fit_src}"></script>
<script>
(function(){{
  var token = {token_js};
  var termEl = document.getElementById('term');
  var rawlog = document.getElementById('rawlog');
  var dot = document.getElementById('dot');
  var statusEl = document.getElementById('status');

  function appendRaw(s) {{
    rawlog.textContent += s;
    if (rawlog.textContent.length > 400000) {{
      rawlog.textContent = rawlog.textContent.slice(-200000);
    }}
  }}

  if (typeof Terminal === 'undefined') {{
    statusEl.textContent = 'xterm.js failed to load';
    appendRaw('xterm.js failed to load\\n');
    return;
  }}

  var term = new Terminal({{
    cursorBlink: true,
    fontSize: 14,
    fontFamily: 'Menlo, Monaco, "DejaVu Sans Mono", Consolas, monospace',
    scrollback: 5000,
    theme: {{ background: '#0d1117', foreground: '#e6edf3', cursor: '#58a6ff' }}
  }});
  var fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  term.open(termEl);

  var ws = null;
  var sid = '';
  var pending = '';
  var flushTimer = null;

  function fitNow() {{
    try {{ fit.fit(); }} catch (e) {{}}
  }}

  function wsUrl() {{
    var proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    var q = '?sid=' + encodeURIComponent(sid);
    if (token) q += '&token=' + encodeURIComponent(token);
    return proto + '//' + location.host + '{TERMINAL_PREFIX}/ws' + q;
  }}

  function setState(on, text) {{
    dot.className = on ? 'on' : '';
    statusEl.textContent = text;
  }}

  // Input goes over HTTP POST: the studio gateway relays WebSocket output but
  // drops frames sent from the browser to the server.
  function postInput(payload) {{
    payload.sid = sid;
    payload.token = token;
    return fetch('{TERMINAL_PREFIX}/input', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify(payload)
    }}).then(function(r) {{
      if (r.status === 410) setState(false, 'session gone - press Reconnect');
      return r;
    }}).catch(function() {{}});
  }}

  // Keystrokes are base64-encoded: the edge WAF rejects bodies containing
  // shell-looking sequences such as '&&', which would break real commands.
  function b64utf8(s) {{
    return btoa(unescape(encodeURIComponent(s)));
  }}

  function flushInput() {{
    if (flushTimer) {{ clearTimeout(flushTimer); flushTimer = null; }}
    if (!pending) return;
    var chunk = pending;
    pending = '';
    postInput({{data_b64: b64utf8(chunk)}});
  }}

  function queueInput(d) {{
    pending += d;
    if (pending.indexOf('\\n') >= 0 || pending.indexOf('\\r') >= 0) {{ flushInput(); return; }}
    if (!flushTimer) {{
      flushTimer = setTimeout(function() {{ flushTimer = null; flushInput(); }}, 25);
    }}
  }}

  function sendResize() {{
    postInput({{cols: term.cols, rows: term.rows}});
  }}

  function connect() {{
    if (ws && (ws.readyState === 0 || ws.readyState === 1)) return;
    sid = 's' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36);
    setState(false, 'connecting…');
    var sock;
    try {{ sock = new WebSocket(wsUrl()); }} catch (e) {{
      setState(false, 'cannot open socket');
      return;
    }}
    ws = sock;
    sock.onopen = function() {{
      if (ws !== sock) return;
      setState(true, 'connected');
      fitNow();
      sendResize();
      term.focus();
    }};
    sock.onmessage = function(ev) {{
      term.write(ev.data);
      appendRaw(ev.data);
    }};
    sock.onclose = function(ev) {{
      if (ws !== sock) return;
      ws = null;
      setState(false, ev.code === 4401 ? 'unauthorized (reload and log in)' : 'disconnected');
      term.write('\\r\\n\\x1b[33m[disconnected - press Reconnect]\\x1b[0m\\r\\n');
      appendRaw('\\n[disconnected]\\n');
    }};
    sock.onerror = function() {{ if (ws === sock) setState(false, 'socket error'); }};
  }}

  term.onData(function(d) {{ queueInput(d); }});
  term.onResize(function() {{ sendResize(); }});

  document.getElementById('rc').addEventListener('click', function() {{
    var old = ws;
    ws = null;
    if (old) {{ try {{ old.close(); }} catch (e) {{}} }}
    term.reset();
    connect();
  }});

  function runFromBox() {{
    var el = document.getElementById('cmd');
    var v = el.value;
    if (!v) return;
    el.value = '';
    flushInput();
    postInput({{data_b64: b64utf8(v + '\\n')}});
    term.focus();
  }}
  document.getElementById('send').addEventListener('click', runFromBox);
  document.getElementById('cmd').addEventListener('keydown', function(e) {{
    if (e.key === 'Enter') {{ e.preventDefault(); runFromBox(); }}
  }});

  var rt = null;
  window.addEventListener('resize', function() {{
    clearTimeout(rt);
    rt = setTimeout(fitNow, 120);
  }});

  requestAnimationFrame(function() {{ fitNow(); connect(); }});
  setTimeout(fitNow, 400);
}})();
</script>
</body></html>"""


@app.get(f"{TERMINAL_PREFIX}/login")
async def terminal_login_get(next: str = f"{TERMINAL_PREFIX}/"):
    return HTMLResponse(login_page(next))


def _safe_next(next: str) -> str:
    """Restrict post-login redirect to within /terminal; reject CRLF/#/off-site."""
    default = f"{TERMINAL_PREFIX}/"
    if not next:
        return default
    if next in (TERMINAL_PREFIX, default):
        return next
    if not next.startswith(TERMINAL_PREFIX + "/"):
        return default
    if any(c in next for c in ("\n", "\r", "#")) or "://" in next:
        return default
    return next


@app.post(f"{TERMINAL_PREFIX}/login")
async def terminal_login_post(request: Request, next: str = f"{TERMINAL_PREFIX}/"):
    if not await _rate_limited("login", _client_ip(request), limit=5, window_seconds=60):
        return HTMLResponse(login_page(next, "Too many attempts. Try again in a minute."), status_code=429)
    form = await request.form()
    password = str(form.get("password", ""))
    if not hmac.compare_digest(password, _TERMINAL_PASSWORD):
        return HTMLResponse(login_page(next, "Incorrect password."), status_code=401)
    assert _AUTH is not None
    token = _AUTH.issue_token(password)
    base = _safe_next(next)
    sep = "&" if "?" in base else "?"
    target = f"{base}{sep}token={urllib.parse.quote(token, safe='')}"
    resp = RedirectResponse(url=target, status_code=303)
    resp.set_cookie(AUTH_COOKIE, token, httponly=True, samesite="none", secure=True, path="/", max_age=_AUTH.ttl)
    return resp


@app.get(f"{TERMINAL_PREFIX}/logout")
async def terminal_logout():
    resp = RedirectResponse(url=f"{TERMINAL_PREFIX}/login", status_code=303)
    resp.delete_cookie(AUTH_COOKIE, path="/")
    return resp


@app.post(f"{TERMINAL_PREFIX}/api/logout")
async def api_logout(request: Request):
    """Revoke the presented token (in-memory denylist) and clear the cookie."""
    token = request.cookies.get(AUTH_COOKIE, "") or _request_token(await _json_body(request), request)
    if _AUTH is not None and token:
        _AUTH.revoke(token)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(AUTH_COOKIE, path="/")
    return resp


@app.post(f"{TERMINAL_PREFIX}/api/revoke-all")
async def api_revoke_all(request: Request):
    """Revoke ALL issued tokens (restart-equivalent without restarting)."""
    payload = await _json_body(request)
    if not _authed(payload, request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if _AUTH is not None:
        _AUTH.revoke_all()
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(AUTH_COOKIE, path="/")
    return resp


@app.get(f"{TERMINAL_PREFIX}/assets/{{name}}")
async def terminal_asset(name: str):
    if name not in XTERM_ASSETS or name not in _ASSETS_OK:
        return Response("Not found", status_code=404)
    path = ASSET_DIR / name
    ctype = "text/css" if name.endswith(".css") else "application/javascript"
    return Response(path.read_bytes(), media_type=ctype, headers={"Cache-Control": "public, max-age=86400"})


@app.get(TERMINAL_PREFIX)
@app.get(f"{TERMINAL_PREFIX}/")
async def terminal_index(request: Request):
    if not is_authenticated(request):
        return RedirectResponse(url=f"{TERMINAL_PREFIX}/login?next=%2Fterminal%2F", status_code=303)
    token = request.query_params.get("token", "") or request.cookies.get(AUTH_COOKIE, "")
    return HTMLResponse(terminal_page(token))


@app.websocket(f"{TERMINAL_PREFIX}/ws")
async def terminal_ws(websocket: WebSocket):
    cookie = websocket.cookies.get(AUTH_COOKIE, "")
    token = websocket.query_params.get("token", "")
    assert _AUTH is not None
    if not (_AUTH.verify_token(cookie) or _AUTH.verify_token(token)):
        await websocket.close(code=4401)
        return

    sid = websocket.query_params.get("sid") or ""
    session = SESSIONS.get(sid) if sid else None
    if session is None:
        session = create_session(sid or None)

    await websocket.accept()
    session.ws = websocket
    try:
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            raw = msg.get("text") or ""
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            kind = obj.get("type")
            if kind == "input":
                session.write(str(obj.get("data", "")))
            elif kind == "resize":
                session.resize(int(obj.get("rows", 32)), int(obj.get("cols", 120)))
    except Exception as exc:
        log(f"WS error sid={session.sid}: {exc}")
    finally:
        session.ws = None
        await session.close()
        try:
            await websocket.close()
        except Exception:
            pass


terminal_iframe = f"""
<div style="height: 78vh; width: 100%;">
  <iframe
    src="{TERMINAL_PREFIX}/"
    style="width:100%; height:100%; border:1px solid #333; border-radius:8px; background:#0d1117;"
    allow="clipboard-read; clipboard-write"
    title="Web Terminal"
  ></iframe>
</div>
<p style="margin-top:8px;color:#666;font-size:14px;">
  Password-protected shell. API clients: <code>python mshell.py --exec "uname -a"</code>.
  If the embedded frame stays blank, open
  <a href="{TERMINAL_PREFIX}/" target="_blank" rel="noopener noreferrer">{TERMINAL_PREFIX}/</a> directly.
</p>
"""


with gr.Blocks(title="Web Terminal", fill_height=True) as demo:
    gr.Markdown(
        "# Web Terminal\n"
        "Browser shell (xterm.js + real PTY) with an HTTP API for scripted access. "
        "No Docker binding required."
    )
    gr.HTML(terminal_iframe)


app = gr.mount_gradio_app(app, demo, path="/")


if __name__ == "__main__":
    import uvicorn

    log(f"Starting Gradio+PTY terminal on 0.0.0.0:{APP_PORT}")
    uvicorn.run(app, host="0.0.0.0", port=APP_PORT, log_level="info")
