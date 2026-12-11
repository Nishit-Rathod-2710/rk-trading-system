"""Dashboard auth: password hash, signed session cookie, CSRF tokens, login rate limit, Host check.

Local mode (``dashboard.remote: false``): no login; every browser gets an anonymous signed session cookie the
first time it asks for a CSRF token, so the token is still bound to a session and a page on another site cannot
post to ``127.0.0.1``. Remote mode: one user from ``.env`` (``DASHBOARD_USER`` plus an scrypt
``DASHBOARD_PASSWORD_HASH`` made by ``scripts/make_dashboard_password.py``), session cookie signed with
itsdangerous (HttpOnly, SameSite=Strict, Secure unless the request is plain HTTP from 127.0.0.1), 5 failed logins
per 15 min per client IP, then refused.

The signing key is random per process start: a bot restart signs everyone out (no secret is written to disk).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass

from itsdangerous import BadSignature, URLSafeTimedSerializer

COOKIE = "goldbot_session"
LOGIN_MAX_FAILS = 5
LOGIN_WINDOW_S = 15 * 60
SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_DKLEN = 2**14, 8, 1, 32
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}


class AuthConfigError(RuntimeError):
    """The dashboard cannot start with this configuration (for example remote mode without a password hash)."""


# Password hash ------------------------------------------------------------------------------------
def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def hash_password(password: str, salt: bytes | None = None, n: int = SCRYPT_N, r: int = SCRYPT_R,
                  p: int = SCRYPT_P) -> str:
    """``scrypt$n$r$p$salt_b64$hash_b64`` (stdlib ``hashlib.scrypt``)."""
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=SCRYPT_DKLEN,
                            maxmem=_maxmem(n, r, p))
    return f"scrypt${n}${r}${p}${_b64(salt)}${_b64(digest)}"


def _maxmem(n: int, r: int, p: int) -> int:
    return 128 * n * r * p * 2 + 1024 * 1024


def parse_hash(encoded: str) -> tuple[int, int, int, bytes, bytes]:
    parts = encoded.strip().split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        raise AuthConfigError("DASHBOARD_PASSWORD_HASH must look like scrypt$n$r$p$salt$hash "
                              "(make it with scripts/make_dashboard_password.py)")
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt, digest = base64.b64decode(parts[4], validate=True), base64.b64decode(parts[5], validate=True)
    except ValueError as err:
        raise AuthConfigError(f"DASHBOARD_PASSWORD_HASH is malformed: {err}") from err
    if n < 2 or n & (n - 1) or r < 1 or p < 1 or not salt or len(digest) < 16:
        raise AuthConfigError("DASHBOARD_PASSWORD_HASH has invalid scrypt parameters")
    return n, r, p, salt, digest


def verify_password(password: str, encoded: str) -> bool:
    n, r, p, salt, digest = parse_hash(encoded)
    got = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(digest),
                         maxmem=_maxmem(n, r, p))
    return hmac.compare_digest(got, digest)


# Sessions and CSRF ---------------------------------------------------------------------------------
@dataclass(frozen=True)
class Session:
    sid: str
    user: str  # "local" for the anonymous local-mode session
    expires_at: float  # unix time


class SessionManager:
    def __init__(self, session_hours: float, key: bytes | None = None):
        self.max_age = int(session_hours * 3600)
        self._key = key or secrets.token_bytes(32)
        self._ser = URLSafeTimedSerializer(self._key, salt="goldbot-session")
        self._revoked: dict[str, float] = {}  # sid -> expiry (logout)

    def issue(self, user: str) -> tuple[str, Session]:
        sess = Session(secrets.token_urlsafe(18), user, time.time() + self.max_age)
        return self._ser.dumps({"sid": sess.sid, "user": user, "exp": sess.expires_at}), sess

    def read(self, cookie: str | None) -> Session | None:
        if not cookie:
            return None
        try:
            data = self._ser.loads(cookie, max_age=self.max_age)
        except BadSignature:  # also covers SignatureExpired
            return None
        if not isinstance(data, dict) or data.get("sid") in self._revoked:
            return None
        if float(data.get("exp", 0)) < time.time():
            return None
        return Session(str(data["sid"]), str(data["user"]), float(data["exp"]))

    def revoke(self, sess: Session) -> None:
        now = time.time()
        self._revoked = {k: v for k, v in self._revoked.items() if v > now}
        self._revoked[sess.sid] = sess.expires_at

    def csrf_token(self, sess: Session) -> str:
        return hmac.new(self._key, b"csrf:" + sess.sid.encode(), hashlib.sha256).hexdigest()[:32]

    def check_csrf(self, sess: Session | None, token: str | None) -> bool:
        return bool(sess and token) and hmac.compare_digest(self.csrf_token(sess), token)


# Login rate limit ---------------------------------------------------------------------------------
class LoginLimiter:
    def __init__(self, max_fails: int = LOGIN_MAX_FAILS, window_s: float = LOGIN_WINDOW_S, clock=time.monotonic):
        self.max_fails = max_fails
        self.window_s = window_s
        self.clock = clock
        self._fails: dict[str, deque[float]] = {}

    def _recent(self, ip: str) -> deque[float]:
        now = self.clock()
        q = self._fails.setdefault(ip, deque())
        while q and now - q[0] > self.window_s:
            q.popleft()
        return q

    def retry_after(self, ip: str) -> int:
        """Seconds until a new attempt is allowed (0 = allowed now)."""
        q = self._recent(ip)
        if len(q) < self.max_fails:
            return 0
        return max(1, int(self.window_s - (self.clock() - q[0])) + 1)

    def failed(self, ip: str) -> None:
        self._recent(ip).append(self.clock())

    def succeeded(self, ip: str) -> None:
        self._fails.pop(ip, None)


# Host header ---------------------------------------------------------------------------------------
_HOST_RE = re.compile(r"^(\[[0-9a-fA-F:.]+\]|[^:\[\]]+)(?::(\d{1,5}))?$")


def host_is_local(host_header: str | None) -> bool:
    """True for ``127.0.0.1``, ``localhost`` or ``[::1]`` with an optional port (DNS-rebinding protection)."""
    m = _HOST_RE.match((host_header or "").strip())
    if not m:
        return False
    host = m.group(1).lower()
    if host in LOCAL_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def is_loopback_ip(ip: str | None) -> bool:
    try:
        return ipaddress.ip_address((ip or "").strip("[]")).is_loopback
    except ValueError:
        return False
