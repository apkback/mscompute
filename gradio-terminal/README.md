# mshell — programmatic shell access to ModelScope Studios

`mshell.py` is a single-file client that gives you an interactive shell (or
one-shot command execution) on one or many ModelScope Studio web terminals.
Credentials for every studio live in one JSON file.

## Why HTTP and not SSH

ModelScope Studios only expose the app port (7860) over HTTP/WebSocket. Port 22
is not reachable, so a real `sshd` cannot be used. Each studio instead runs a
real PTY behind a small HTTP API, and `mshell.py` drives that API:

- **output** is long-polled from `GET /terminal/api/output`
- **input** is `POST`ed to `/terminal/api/input`, base64-encoded so the
  ModelScope edge WAF never sees shell metacharacters (`&&`, `|`, quotes, ...)
- a per-command marker carries the real exit code back

The result behaves like an SSH session: interactive TTY, resize support,
stdin/stdout streaming, and correct exit codes.

## Install

No dependencies: Python 3.8+ standard library only.

## Configure

`studios.json` (next to the script by default):

```json
{
  "studios": [
    {
      "name": "primary",
      "base_url": "https://meowghost-web-terminal.ms.fun",
      "password": "MsTerm-..."
    },
    {
      "name": "secondary",
      "base_url": "https://meowghost-web-terminal-2.ms.fun",
      "password": "MsTerm-2-..."
    }
  ]
}
```

Optional per-entry key: `"timeout": 30` (seconds, HTTP timeout).

Keep this file private: `chmod 600 studios.json`.

## Usage

```bash
# list configured studios
python3 mshell.py --list

# interactive shell on one studio
python3 mshell.py --studio primary

# one-shot command (prints stdout/stderr, exits with the remote exit code)
python3 mshell.py --studio primary --exec "uname -a"

# run the same command on every studio
python3 mshell.py --all --exec "df -h /mnt/workspace"

# custom config path
python3 mshell.py --config ~/studios.json --studio secondary
```

Interactive mode supports window resizing and `Ctrl-C`/`Ctrl-D` like a normal
terminal. `exit` closes the remote shell.

## Notes

- Each `--exec` run creates a fresh shell and closes it afterwards.
- Interactive sessions end when you `exit` or press `Ctrl-D`.
- `/mnt/workspace` is persistent storage; the shell process itself is not.
- If a studio restarts, the password stays valid; the client logs in again on
  every run, so no stale tokens are cached on disk.
