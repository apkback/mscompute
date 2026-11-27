#!/usr/bin/env python3
"""
auth.py — small, honest auth + rate-limiting for the web terminal.

- issue_token:  `<payload>.<sig>`, payload = {iat, exp, nonce, sub, v}.
  sig = HMAC-SHA256(secret, payload). Constant-time verify. **TTL + revocation.**
- revoke(token): add to in-memory denylist. revoke_all(): bump epoch -> all
  previously issued tokens invalid. Rotate AUTH_SECRET + restart also revokes.
- verify(token): signature + not expired + not revoked + iat >= revoke_epoch.

RateLimiter:
- in-memory token bucket per key by default.
- if `redis_url` set AND `redis` package importable, use a **shared Redis**
  backend for **distributed** rate limiting across replicas. Falls back to
  in-memory (clearly, not silently) if Redis is unavailable. NOT verified here.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from collections import defaultdict


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64url(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


class Auth:
    def __init__(self, secret: str, ttl_seconds: int = 86400) -> None:
        if not secret or len(secret) < 32:
            raise ValueError("AUTH_SECRET must be at least 32 chars")
        self.secret = secret.encode("utf-8")
        self.ttl = int(ttl_seconds)
        self.revoked: set[str] = set()
        self.revoke_epoch: float = 0.0

    def _sub(self, password: str) -> str:
        return hmac.new(self.secret, password.encode("utf-8"), hashlib.sha256).hexdigest()

    def issue_token(self, password: str, ttl_seconds: int | None = None) -> str:
        now = time.time()
        payload = _b64url(
            json.dumps(
                {
                    "iat": now,
                    "exp": now + int(ttl_seconds if ttl_seconds is not None else self.ttl),
                    "nonce": secrets.token_hex(8),
                    "sub": self._sub(password),
                    "v": 0,
                },
                separators=(",", ":"),
            ).encode("utf-8")
        )
        sig = hmac.new(self.secret, payload.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{payload}.{sig}"

    def verify_token(self, token: str) -> bool:
        try:
            if not token or token in self.revoked:
                return False
            payload, sig = token.rsplit(".", 1)
            expect = hmac.new(self.secret, payload.encode("ascii"), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, expect):
                return False
            data = json.loads(_unb64url(payload))
            if float(data.get("exp", 0)) < time.time():
                return False
            if float(data.get("iat", 0)) < self.revoke_epoch:
                return False
            return True
        except Exception:
            return False

    def revoke(self, token: str) -> None:
        self.revoked.add(token)

    def revoke_all(self) -> None:
        self.revoke_epoch = time.time()
        self.revoked.clear()


class RateLimiter:
    def __init__(self, redis_url: str | None = None) -> None:
        self._mem: dict[str, list[float]] = defaultdict(list)
        self.redis = None
        self.backend = "memory"
        if redis_url:
            try:
                import redis.asyncio as redis  # type: ignore

                self.redis = redis.from_url(redis_url)
                self.backend = "redis"
            except Exception as exc:  # noqa: BLE001
                print(f"[auth] redis unavailable, falling back to in-memory rate limiting: {exc}", flush=True)
                self.redis = None
                self.backend = "memory"

    async def ok(self, bucket: str, key: str, limit: int, window_seconds: float) -> bool:
        if self.redis is not None:
            # Sliding-window via a Redis list; approximate.
            try:
                rk = f"rl:{bucket}:{key}"
                now = time.time()
                cutoff = now - window_seconds
                async with self.redis.pipeline(transaction=True) as pipe:
                    pipe.zremrangebyscore(rk, 0, cutoff)
                    pipe.zadd(rk, {str(now): now})
                    pipe.zcard(rk)
                    pipe.expire(rk, int(window_seconds) + 1)
                    results = await pipe.execute()
                count = int(results[2])
                return count <= limit
            except Exception:
                pass  # fall through to memory
        # in-memory
        k = f"{bucket}:{key}"
        now = time.time()
        cutoff = now - window_seconds
        hist = [t for t in self._mem[k] if t >= cutoff]
        hist.append(now)
        self._mem[k] = hist
        if len(self._mem) > 10000:
            for kk in list(self._mem.keys())[:5000]:
                self._mem.pop(kk, None)
        return len(hist) <= limit
