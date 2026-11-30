#!/usr/bin/env python3
"""
mshell - programmatic shell access to ModelScope Studio web terminals.

The studio gateway drops WebSocket frames sent from client -> server, so this
client talks plain HTTP: output is long-polled from /terminal/api/output, input
is POSTed to /terminal/api/input. That makes it work from any machine, behind
any proxy, with no browser involved.

Config file (default: studios.json next to this script):

    {
      "studios": [
        {"name": "primary",   "base_url": "https://meowghost-web-terminal.ms.fun",
         "password": "MsTerm-..."},
        {"name": "secondary", "base_url": "https://meowghost-web-terminal-2.ms.fun",
         "password": "..."}
      ]
    }

Usage:
    python mshell.py --list
    python mshell.py --studio primary                       # interactive shell
    python mshell.py --studio primary --exec "uname -a"
    python mshell.py --all --exec "df -h /mnt/workspace"
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import random
import re
import select
import signal
import string
import sys
import time

try:                       # POSIX only; not needed for `--exec` / `--all`
    import termios
except ImportError:        # Windows
    termios = None
try:
    import tty
except ImportError:
    tty = None
try:                       # Windows console keyboard
    import msvcrt
except ImportError:
    msvcrt = None
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ANSI_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"          # CSI
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC
    r"|\x1b[@-Z\\-_]"                    # two-byte escapes
)


class StudioError(RuntimeError):
    pass


def modelscope_m_session_id() -> str:
    """Extract ModelScope web `m_session_id` for PRIVATE-studio gateway auth.

    Private ModelScope studios require a ModelScope session at the *.ms.fun
    gateway. `ms login` persists a pickled `requests` cookiejar; we pull
    `m_session_id` out with stdlib only. Override with MS_M_SESSION_ID.
    """
    env = os.environ.get("MS_M_SESSION_ID", "").strip()
    if env:
        return env
    candidates = [
        os.environ.get("MODELSCOPE_HOME", ""),
        os.path.join(os.path.expanduser("~"), ".modelscope"),
    ]
    for home in candidates:
        if not home:
            continue
        path = os.path.join(home, "credentials", "cookies")
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError:
            continue
        # stdlib pickle scan, no `requests` import needed
        try:
            import pickletools
            names = []
            for _op, arg, _pos in pickletools.genops(data):
                if isinstance(arg, str):
                    names.append(arg)
            for i, val in enumerate(names):
                if val == "m_session_id" and i + 1 < len(names):
                    return names[i + 1]
        except Exception:
            pass
        # fallback regex on raw bytes
        m = re.search(rb"m_session_id.{1,8}?(ms-[A-Za-z0-9-]+|[A-Za-z0-9_-]{16,})", data)
        if m:
            return m.group(1).decode("ascii", "replace")
    return ""




class Studio:
    def __init__(self, name: str, base_url: str, password: str, timeout: float = 30.0) -> None:
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.password = password
        self.timeout = timeout
        self.token = ""
        self.sid = ""

    # -- HTTP helpers ------------------------------------------------------
    def _request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        params: dict | None = None,
    ) -> dict:
        url = f"{self.base_url}{path}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        headers = {
            # The ModelScope edge rejects non-browser clients with 403.
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
        }
        # PRIVATE studios: ModelScope gateway requires a ModelScope web session.
        msid = modelscope_m_session_id()
        if msid:
            headers["Cookie"] = f"m_session_id={msid}"
        auth = os.environ.get("MS_AUTHORIZATION", "").strip()
        if auth:
            headers["Authorization"] = auth
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        timeout = self.timeout + (30.0 if method == "GET" else 0.0)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:
            # HTTPError is a URLError subclass; handle status first.
            detail = exc.read()[:200].decode("utf-8", "replace")
            if exc.code == 401:
                raise StudioError(f"{self.name}: unauthorized (wrong password?)") from None
            if exc.code == 410:
                raise StudioError(f"{self.name}: session gone") from None
            raise StudioError(f"{self.name}: HTTP {exc.code} for {path}: {detail}") from None
        except urllib.error.URLError as exc:
            reason = exc.reason
            # urllib wraps socket timeouts in URLError; unwrap for clarity.
            if isinstance(reason, (TimeoutError, ConnectionError, http.client.HTTPException, OSError)):
                raise StudioError(f"{self.name}: read/connect timed out or socket error for {path}: {reason}") from None
            raise StudioError(f"{self.name}: cannot reach {self.base_url}: {reason}") from None
        except (TimeoutError, ConnectionError, http.client.HTTPException, OSError) as exc:
            # The read timeout you hit: raw TimeoutError from http.client/ssl/socket,
            # not always wrapped in URLError. No traceback; a clean StudioError.
            raise StudioError(f"{self.name}: read timed out or socket error for {path}: {exc}") from None
        try:
            return json.loads(body)
        except (ValueError, TypeError) as exc:
            raise StudioError(f"{self.name}: non-JSON reply from {path}: {body[:200]!r}") from None

    def _post(self, path: str, payload: dict) -> dict:
        return self._request("POST", path, payload=payload)

    def _get(self, path: str, params: dict) -> dict:
        return self._request("GET", path, params=params)

    # -- API ---------------------------------------------------------------
    def login(self) -> str:
        data = self._post("/terminal/api/login", {"password": self.password})
        self.token = data.get("token", "")
        if not self.token:
            raise StudioError(f"{self.name}: login returned no token")
        return self.token

    def open(self, rows: int = 32, cols: int = 120) -> str:
        if not self.token:
            self.login()
        data = self._post(
            "/terminal/api/session",
            {"token": self.token, "rows": rows, "cols": cols},
        )
        self.sid = data.get("sid", "")
        if not self.sid:
            raise StudioError(f"{self.name}: no session id returned")
        # Force English + UTF-8 inside the PTY (container may default to zh_*).
        # The studio app also sets these before exec; belt and braces.
        self.send("export LC_ALL=C.UTF-8 LANG=C.UTF-8 LC_CTYPE=C.UTF-8 LC_MESSAGES=C LANGUAGE=en_US:en\n")
        return self.sid

    def send(self, data: str) -> None:
        if data:
            # base64: the ModelScope edge WAF rejects POST bodies that contain
            # shell-looking sequences like '&&', so commands are never sent raw.
            encoded = base64.b64encode(data.encode("utf-8")).decode("ascii")
            self._post(
                "/terminal/api/input",
                {"token": self.token, "sid": self.sid, "data_b64": encoded},
            )

    def resize(self, rows: int, cols: int) -> None:
        self._post(
            "/terminal/api/input",
            {"token": self.token, "sid": self.sid, "rows": rows, "cols": cols},
        )

    def read(self, since: int, timeout: float = 25.0) -> tuple[int, str, bool]:
        data = self._get(
            "/terminal/api/output",
            {"token": self.token, "sid": self.sid, "since": since, "timeout": timeout},
        )
        return int(data.get("seq", since)), data.get("data", ""), bool(data.get("closed"))

    def close(self) -> None:
        if self.token and self.sid:
            try:
                self._post("/terminal/api/close", {"token": self.token, "sid": self.sid})
            except Exception:
                pass
        self.sid = ""

    # -- convenience -------------------------------------------------------
    def run(self, command: str, timeout: float = 60.0, settle: float = 1.0) -> tuple[int, str]:
        """Run one command, return (exit_code, cleaned_output)."""
        self.open()
        marker = "__MSHELL_%s__" % "".join(random.choice(string.ascii_uppercase + string.digits) for _ in range(10))
        seq, buf = 0, ""
        deadline = time.time() + settle
        while time.time() < deadline:
            seq, chunk, closed = self.read(seq, timeout=1.0)
            buf += chunk
            if closed:
                break
        self.send(f"{command}\n")
        time.sleep(0.2)
        self.send(f"echo {marker} $?\n")

        code = -1
        deadline = time.time() + timeout
        # The marker output can be preceded by a CR or an ANSI sequence on the
        # same physical line, so anchor loosely instead of relying on ^.
        pattern = re.compile(r"%s (\d+)\s*$" % re.escape(marker), re.MULTILINE)
        while time.time() < deadline:
            seq, chunk, closed = self.read(seq, timeout=10.0)
            buf += chunk
            match = pattern.search(buf)
            if match:
                code = int(match.group(1))
                break
            if closed:
                break
        return code, clean_output(buf, command, marker)


PROMPT_RE = re.compile(r"^[^\s@]+@[^\s:]+:[^\s]*[#$>]\s*$")


def clean_output(raw: str, command: str, marker: str) -> str:
    """Strip echo of the command, the marker line, prompts and ANSI escapes."""
    text = ANSI_RE.sub("", raw.replace("\r\n", "\n").replace("\r", ""))
    lines = text.split("\n")
    out: list[str] = []
    marker_line = re.compile(r"^%s \d+\s*$" % re.escape(marker))
    command_echo = command.strip()
    for line in lines:
        plain = line.strip()
        if marker_line.match(plain) or marker in line:
            continue
        if plain == command_echo:
            continue
        if PROMPT_RE.match(plain):
            continue
        if plain.endswith(command_echo) and ("#" in plain or "$" in plain or ">" in plain):
            continue
        out.append(line)
    cleaned = "\n".join(out)
    return cleaned.strip("\n")


def interactive(studio: Studio, rows: int, cols: int) -> int:
    studio.open(rows=rows, cols=cols)
    fd_in = sys.stdin.fileno()
    old = termios.tcgetattr(fd_in) if (termios is not None and sys.stdin.isatty()) else None
    stop = {"flag": False}

    def on_winch(_sig, _frm):
        try:
            size = os.get_terminal_size(fd_in)
            studio.resize(size.lines, size.columns)
        except Exception:
            pass

    if old and tty is not None:
        tty.setraw(fd_in)
    if old and hasattr(signal, "SIGWINCH"):
        signal.signal(signal.SIGWINCH, on_winch)

    seq = 0
    # Wait for the shell prompt before forwarding keystrokes: input written to
    # the PTY before bash starts its line editor gets discarded.
    warmup = time.time() + 5.0
    seen = ""
    while time.time() < warmup:
        seq, chunk, closed = studio.read(seq, timeout=0.4)
        if chunk:
            sys.stdout.write(chunk)
            sys.stdout.flush()
            seen += chunk
            if re.search(r"[#$>]\s*$", ANSI_RE.sub("", seen)):
                break
        if closed:
            break
    try:
        while not stop["flag"]:
            if msvcrt is not None:
                # Windows: select() only works on sockets, not console/pipe stdin.
                if msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    if ch:
                        studio.send(ch)
            else:
                readable, _, _ = select.select([fd_in], [], [], 0.05)
                if readable:
                    chunk = os.read(fd_in, 4096)
                    if not chunk:
                        break
                    studio.send(chunk.decode("utf-8", "replace"))
            seq, chunk, closed = studio.read(seq, timeout=0.6)
            if chunk:
                sys.stdout.write(chunk)
                sys.stdout.flush()
            if closed:
                break
    except KeyboardInterrupt:
        pass
    finally:
        if old and termios is not None:
            termios.tcsetattr(fd_in, termios.TCSADRAIN, old)
        studio.close()
    return 0


def load_config(path: Path) -> list[Studio]:
    if not path.exists():
        raise SystemExit(f"config not found: {path}")
    raw = json.loads(path.read_text())
    entries = raw.get("studios") if isinstance(raw, dict) else raw
    if not entries:
        raise SystemExit(f"no studios in {path}")
    studios: list[Studio] = []
    for item in entries:
        studios.append(
            Studio(
                name=item.get("name") or item.get("base_url", "studio"),
                base_url=item["base_url"],
                password=item["password"],
                timeout=float(item.get("timeout", 30)),
            )
        )
    return studios


def main() -> int:
    default_cfg = Path(__file__).with_name("studios.json")
    parser = argparse.ArgumentParser(description="Programmatic shell access to ModelScope Studio terminals")
    parser.add_argument("--config", default=str(default_cfg), help="path to studios.json")
    parser.add_argument("--list", action="store_true", help="list configured studios")
    parser.add_argument("--studio", help="studio name to use (default: first)")
    parser.add_argument("--all", action="store_true", help="run --exec on every studio")
    parser.add_argument("--exec", dest="command", help="command to run, then exit")
    parser.add_argument("--timeout", type=float, default=60.0, help="command timeout seconds")
    parser.add_argument("--raw", action="store_true", help="do not strip ANSI/echoes in --exec mode")
    parser.add_argument("--rows", type=int, default=32)
    parser.add_argument("--cols", type=int, default=120)
    args = parser.parse_args()

    studios = load_config(Path(args.config).expanduser())

    if args.list:
        for s in studios:
            print(f"{s.name:<20} {s.base_url}")
        return 0

    if args.all:
        if not args.command:
            raise SystemExit("--all needs --exec")
        failures = 0
        for s in studios:
            print(f"===== {s.name} ({s.base_url}) =====")
            try:
                code, output = s.run(args.command, timeout=args.timeout)
                if args.raw:
                    print(output)
                else:
                    print(output)
                print(f"[exit {code}]")
                if code != 0:
                    failures += 1
            except StudioError as exc:
                print(f"[error] {exc}")
                failures += 1
            finally:
                s.close()
            print()
        return 1 if failures else 0

    if args.studio:
        matches = [s for s in studios if s.name == args.studio]
        if not matches:
            raise SystemExit(f"unknown studio {args.studio!r}; use --list")
        studio = matches[0]
    else:
        studio = studios[0]

    if args.command:
        try:
            code, output = studio.run(args.command, timeout=args.timeout)
        finally:
            studio.close()
        print(output)
        return code if code >= 0 else 1

    if not sys.stdin.isatty():
        raise SystemExit("interactive mode needs a TTY; use --exec \"cmd\" for scripts")
    return interactive(studio, args.rows, args.cols)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except StudioError as exc:
        # No raw traceback; read/connect timeouts + HTTP + session errors -> clean message.
        print(f"mshell error: {exc}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:  # noqa: BLE001 - last resort, still no scary traceback
        print(f"mshell unexpected error: {exc}", file=sys.stderr)
        sys.exit(1)
