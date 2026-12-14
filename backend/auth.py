#!/usr/bin/env python3
"""Zero-dependency HttpOnly session authentication with constant-time verification and IP rate limiting."""

import hashlib
import hmac
import os
import secrets
import threading
import time
from http.cookies import SimpleCookie
from typing import Any, Dict, List, Optional, Tuple

COOKIE_NAME = "sm_session"


class SessionAuthManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._failed_attempts: Dict[str, List[float]] = {}
        self._secret = os.environ.get("SESSION_SECRET", "").strip() or secrets.token_hex(32)
        self.enabled = os.environ.get("AUTH_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")
        self.admin_user = os.environ.get("ADMIN_USER", "").strip() or os.environ.get("DB_USER", "admin").strip()
        self.admin_password = os.environ.get("ADMIN_PASSWORD", "") or os.environ.get("DB_PASSWORD", "")
        try:
            self.default_ttl_sec = max(300, int(os.environ.get("SESSION_TTL_HOURS", "12")) * 3600)
        except ValueError:
            self.default_ttl_sec = 12 * 3600
        self.remember_ttl_sec = 7 * 86400
        self.rate_limit_window = 60.0
        self.rate_limit_max = 6

    def _hash_token(self, token: str) -> str:
        return hmac.new(self._secret.encode("utf-8"), token.encode("utf-8"), hashlib.sha256).hexdigest()

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, v in self._sessions.items() if v["expires_at"] <= now]
        for k in expired:
            self._sessions.pop(k, None)

    def _extract_token(self, cookie_header: Optional[str]) -> Optional[str]:
        if not cookie_header:
            return None
        jar = SimpleCookie()
        try:
            jar.load(cookie_header)
        except Exception:
            return None
        morsel = jar.get(COOKIE_NAME)
        return morsel.value.strip() if morsel and morsel.value else None

    def get_session(self, cookie_header: Optional[str]) -> Optional[Dict[str, Any]]:
        if not self.enabled:
            return {"user": self.admin_user or "operator", "auth_disabled": True}
        token = self._extract_token(cookie_header)
        if not token:
            return None
        thash = self._hash_token(token)
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            sess = self._sessions.get(thash)
            if not sess or sess["expires_at"] <= now:
                return None
            return dict(sess)

    def _check_rate_limit(self, client_ip: str, now: float) -> Tuple[bool, int]:
        with self._lock:
            attempts = [t for t in self._failed_attempts.get(client_ip, []) if (now - t) < self.rate_limit_window]
            self._failed_attempts[client_ip] = attempts
            if len(attempts) >= self.rate_limit_max:
                retry_after = max(1, int(self.rate_limit_window - (now - attempts[0])))
                return False, retry_after
            return True, 0

    def _record_failure(self, client_ip: str, now: float) -> None:
        with self._lock:
            attempts = [t for t in self._failed_attempts.get(client_ip, []) if (now - t) < self.rate_limit_window]
            attempts.append(now)
            self._failed_attempts[client_ip] = attempts

    def _clear_failures(self, client_ip: str) -> None:
        with self._lock:
            self._failed_attempts.pop(client_ip, None)

    def authenticate(
        self,
        username: str,
        password: str,
        client_ip: str = "127.0.0.1",
        remember: bool = False,
    ) -> Tuple[bool, int, str, Optional[str], int]:
        """Returns (ok, http_status, message, raw_token, max_age_sec)."""
        if not self.enabled:
            return True, 200, "Authentication disabled", None, 0

        if not self.admin_user or not self.admin_password:
            return False, 503, "ADMIN_USER and ADMIN_PASSWORD are not configured in .env.", None, 0

        now = time.time()
        allowed, retry_after = self._check_rate_limit(client_ip, now)
        if not allowed:
            return False, 429, f"Too many failed sign-in attempts. Try again in {retry_after}s.", None, 0

        u_ok = hmac.compare_digest(str(username or "").strip(), self.admin_user)
        p_ok = hmac.compare_digest(str(password or ""), self.admin_password)
        if not (u_ok and p_ok):
            self._record_failure(client_ip, now)
            return False, 401, "Invalid username or password.", None, 0

        self._clear_failures(client_ip)
        ttl = self.remember_ttl_sec if remember else self.default_ttl_sec
        raw_token = secrets.token_urlsafe(32)
        thash = self._hash_token(raw_token)
        with self._lock:
            self._prune_locked(now)
            self._sessions[thash] = {
                "user": self.admin_user,
                "created_at": now,
                "expires_at": now + ttl,
                "client_ip": client_ip,
            }
        return True, 200, "Signed in", raw_token, ttl

    def revoke(self, cookie_header: Optional[str]) -> Optional[str]:
        token = self._extract_token(cookie_header)
        if not token:
            return None
        thash = self._hash_token(token)
        with self._lock:
            sess = self._sessions.pop(thash, None)
            return sess.get("user") if sess else None

    def make_set_cookie(self, token: str, max_age: int) -> str:
        return f"{COOKIE_NAME}={token}; HttpOnly; SameSite=Lax; Path=/; Max-Age={int(max_age)}"

    def make_clear_cookie(self) -> str:
        return f"{COOKIE_NAME}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"
