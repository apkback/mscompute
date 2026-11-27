# Security — web terminal

The terminal is a real shell. Treat the password like an SSH password.

## Fail-closed secrets
- **`WEB_PASSWORD` is REQUIRED** (non-empty, **≥12 chars**). No fallback, no
  auto-generated password, **never printed to logs**. Set it as a studio secret.
- **`AUTH_SECRET` is REQUIRED** (non-empty, **≥32 chars**, random). Token =
  `HMAC-SHA256(AUTH_SECRET, WEB_PASSWORD)`, constant-time compare. No
  random-per-restart fallback. `create_studio.py` sets both.
- **No `TTYD_CREDENTIAL` / `ROOT_PASSWORD` fallbacks.**
- App refuses to start if secrets are missing/short.

```bash
ms studio secret add <owner>/<name> WEB_PASSWORD '<≥12 chars>'
ms studio secret add <owner>/<name> AUTH_SECRET "$(openssl rand -hex 32)"
```

## Secrets never reach the shell
The PTY shell inherits a **sanitized environment**: any var matching
`SECRET|TOKEN|PASSWORD|PASSWD|PASS|CREDENTIAL|APIKEY|API_KEY|PRIVATE_KEY|_KEY|AUTH|COOKIE`
is stripped before `exec`. `WEB_PASSWORD`, `AUTH_SECRET`, studio/Tailscale
tokens can't be read with `env` inside the shell. (The shell is still root in
the pod; the OS filesystem/process are not sandboxed — this only protects
*secrets in env*, and you are already authenticated.)

## Auth
- Constant-time `hmac.compare_digest` for password + token.
- `httponly`, `secure`, `SameSite=None` cookie (required because the app is
  embedded cross-site in a ModelScope iframe; `__Host-`/`SameSite=Strict` would
  break it). `Referrer-Policy: no-referrer` to reduce `?token` leakage.
- Auth accepted via **cookie**, **`X-Auth-Token` header**, request **body**, or
  (legacy) `?token`. Prefer header/body. `mshell` uses `POST … {"token": …}`.
- **Open-redirect safe** `next` (restricted to `/terminal`, rejects CRLF/`#`/off-site).
- **WebSocket** requires same token/cookie; `4401` close on failure.
- **`hmac` token is not a JWT; it doesn't expire server-side.** Mitigation:
  long random `AUTH_SECRET`, `Referrer-Policy: no-referrer`, `no-store` is not
  set on all routes — see "Known gaps". Rotate `AUTH_SECRET` + restart to revoke.

## Rate limiting
- `/terminal/api/login` + `/terminal/login`: **5 / 60s per IP → 429 + Retry-After**.
- `/terminal/api/session`: **20 / 60s per IP → 429**.
- IP from `X-Forwarded-For` then `request.client.host` (gateway sets XFF).
- **Distributed (follow-up 4):** `auth.RateLimiter`. Default in-memory per
  process. Set **`REDIS_URL`** + install `redis` → **shared Redis sliding
  window across replicas**; clearly falls back to in-memory if Redis is
  unavailable. (Redis backend not verified in this environment.)

## Security headers
`X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`,
`Permissions-Policy`, `Strict-Transport-Security`, `X-Permitted-Cross-Domain-Policies`.
**No `X-Frame-Options` / `CSP frame-ancestors`** because the app is embedded in
a cross-site ModelScope iframe; add `frame-ancestors https://*.modelscope.ai`
if you don't need embedding. (ModelScope gateway already terminates TLS.)

## Transport / edge
- HTTPS enforced by the ModelScope gateway; cookie `secure`.
- `hmac` + `Content-Type: application/json` + token body/header **mitigate CSRF**;
  still, don't rely on `SameSite=none` alone. Consider adding a CSRF token.

## Session hygiene
- `resolve_session` falls back to `_LATEST_SID` for authenticated callers when
  the (gateway-stripped) WS id is unknown. **Single-user-per-studio assumption.**
  Multi-tenant would remove this. 
- `Session.close()` kills the PTY process group on disconnect/`/api/close`.
- No session TTL/max-session-count server-side (rate-limited at creation).

## Non-root shell (follow-up 1)
- `TERMINAL_USER` (default unset → current user). If set and app runs as root,
  app creates `ms-terminal` (`useradd`/`adduser`) and **`setgid`+`setuid`**
  drops the PTY shell to that user; `_strip_sensitive_env` still applied; cwd
  `/mnt/workspace` chowned. **Never escalates**; `SHELL_CMD` as-is.
- `create_studio.py` sets `TERMINAL_USER=ms-terminal`. 
- Caveat: still inside the pod; not a container sandbox. Secret env already stripped.

## Token TTL + revocation (follow-up 2) — `auth.Auth`
- Token = `<payload>.<hmac>`; `payload={iat,exp,nonce,sub,v}`. **TTL**
  `AUTH_TOKEN_TTL_SECONDS` (default 86400). Constant-time verify; reject
  expired/bad-sig/revoked.
- `POST /terminal/api/logout` → revoke presented token + clear cookie.
- `POST /terminal/api/revoke-all` → bump `revoke_epoch`, all prior tokens invalid
  (restart-equivalent, no restart). Rotate `AUTH_SECRET`+restart also revokes.
- Revocation list/epoch **in-memory per process** (not shared across replicas);
  with `REDIS_URL` only *rate-limiting* is shared, not the revocation store.
  Verified offline (fresh/badsig/revoke/revoke-all/expiry/short-secret).

## CSRF (follow-up 3)
- `_csrf_ok`: mutating `/terminal/api/*` + `/terminal/input` require
  **`Content-Type: application/json`** (blocks classic form/text CSRF); auth
  token still required (not relying on `SameSite=none`); **origin not trusted
  for authorization**. `/terminal/login` (form) separate + rate-limited +
  `_safe_next`. **No per-request CSRF nonce yet.**

## Distributed rate-limit (follow-up 4)
See above. `auth.RateLimiter`. 

## Known gaps (be honest; follow-up 5 NOT done per request)
- **Shared `/mnt/workspace`** (excluded): still per-container `ossfs`, not
  shared across replicas.
- **`_LATEST_SID` fallback** + no multi-tenant isolation.
- `SameSite=none` + embedded iframe.
- No per-request CSRF nonce.
- Revocation list not shared across replicas.
- No audit log of commands (studio logs `[pty-in]`, owner-visible).
- `X-Forwarded-For` trusted for rate-limit IP.
- **Hardened `app.py` + `auth.py` must be pushed + `ms deploy`** to take effect;
  not pushed here. **Not live-tested** (not pushing).

## Language = English (not zh_*)
- app `_spawn_shell` forces `LANG=C.UTF-8 LC_ALL=C.UTF-8 LC_CTYPE=C.UTF-8 LC_MESSAGES=C LANGUAGE=en_US:en` (overriding container `zh_CN.UTF-8`); **`setdefault` is not enough**; shell is `SHELL_CMD=/bin/bash --noprofile --norc` (not `-l`, skip `/etc/profile` re-setting zh). `C.UTF-8` needs no locale package. `mshell.open()` also sends `export LC_ALL=C.UTF-8 LANG=C.UTF-8 … LANGUAGE=en_US:en`. `create_studio` sets `LANG`/`LC_ALL=C.UTF-8`. Works live for `mshell`.

## Error handling
- `mshell._request` catches **`HTTPError`, `URLError`, raw `TimeoutError`, `ConnectionError`, `http.client.HTTPException`, `OSError`, non-JSON** -> **`StudioError`, no raw traceback**; unwraps `URLError.reason`. Read timeout -> `…read timed out or socket error…`. `mshell` `main` -> `mshell error: …` (exit 2); `KeyboardInterrupt` 130; `compute.run_on` -> `(-1, msg)`. `app.py` ...
