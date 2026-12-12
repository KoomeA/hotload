"""Password hashing and signed session cookies."""

import secrets
import time

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from itsdangerous import BadSignature, URLSafeTimedSerializer

COOKIE = "hl_session"
MAX_AGE = 30 * 24 * 3600
_ph = PasswordHasher()
_DUMMY = _ph.hash("hotload-dummy-password")  # verified against for unknown emails, to even out timing


def hash_password(password: str) -> str:
    return _ph.hash(password)


def verify_password(stored: str | None, password: str) -> bool:
    try:
        return _ph.verify(stored or _DUMMY, password) and stored is not None
    except (VerificationError, InvalidHashError):
        return False


class Sessions:
    def __init__(self, secret: str):
        if not secret:  # sessions then reset on every restart; fine for dev, warn loudly in docs
            secret = secrets.token_urlsafe(48)
        self.signer = URLSafeTimedSerializer(secret, salt="hotload-session")

    def issue(self, user_id: str, epoch: int = 0, session_id: str | None = None) -> str:
        data = {"uid": user_id, "ep": epoch, "iat": int(time.time())}
        if session_id:
            data["sid"] = session_id
        return self.signer.dumps(data)

    def read(self, token: str | None) -> tuple[str, int, str | None] | None:
        """(user id, session epoch, session id) from a valid token. The caller must compare the epoch with the user's
        current one (bumping `users.session_epoch` revokes every session issued before it) and check that the session's
        row still exists (deleting it signs that one browser out). Cookies issued before session rows existed carry no
        session id: they are honoured until they expire (MAX_AGE) or the epoch moves."""
        if not token:
            return None
        try:
            data = self.signer.loads(token, max_age=MAX_AGE)
        except BadSignature:
            return None
        if not isinstance(data, dict) or not isinstance(data.get("uid"), str):
            return None
        sid = data.get("sid")
        return data["uid"], int(data.get("ep", 0)), sid if isinstance(sid, str) and sid else None


_BROWSERS = (("Edg/", "Edge"), ("OPR/", "Opera"), ("SamsungBrowser/", "Samsung Internet"), ("Firefox/", "Firefox"),
             ("FxiOS/", "Firefox"), ("CriOS/", "Chrome"), ("Chrome/", "Chrome"), ("Safari/", "Safari"))
_SYSTEMS = (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("CrOS", "ChromeOS"), ("Windows", "Windows"),
            ("Macintosh", "macOS"), ("Mac OS X", "macOS"), ("Linux", "Linux"))


def describe_agent(user_agent: str | None) -> str:
    """'Firefox on Windows' from a User-Agent header. Only this label is stored, never the header (which is close to a
    fingerprint). Order matters: Edge and Opera also say Chrome, and Chrome also says Safari."""
    ua = (user_agent or "")[:512]
    browser = next((name for marker, name in _BROWSERS if marker in ua), None)
    system = next((name for marker, name in _SYSTEMS if marker in ua), None)
    if browser and system:
        return f"{browser} on {system}"
    return browser or system or "Unknown browser"


def coarse_network(ip: str | None) -> str:
    """The network an address belongs to, not the address: enough to tell home from abroad, not to single out a house."""
    import ipaddress

    try:
        addr = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return ""
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    prefix = 24 if addr.version == 4 else 48
    return str(ipaddress.ip_network(f"{addr}/{prefix}", strict=False))


class Tokens:
    """Stateless, purpose-bound, expiring tokens for email links (verify address, reset password).

    Each token is signed with its own salt, so a token for one purpose is useless for another, and carries a `binding`
    string the caller must compare with current state: a reset token is bound to a fingerprint of the password hash, so
    it stops working the moment the password changes (single use) and a verify token to the address it was sent to.
    """

    def __init__(self, secret: str):
        self.secret = secret or secrets.token_urlsafe(48)

    def issue(self, purpose: str, user_id: str, binding: str) -> str:
        return URLSafeTimedSerializer(self.secret, salt=f"hotload-{purpose}").dumps({"uid": user_id, "b": binding})

    def read(self, purpose: str, token: str | None, max_age: int) -> tuple[str, str] | None:
        if not token or len(token) > 1024:
            return None
        try:
            data = URLSafeTimedSerializer(self.secret, salt=f"hotload-{purpose}").loads(token, max_age=max_age)
        except BadSignature:
            return None
        if not isinstance(data, dict) or not isinstance(data.get("uid"), str) or not isinstance(data.get("b"), str):
            return None
        return data["uid"], data["b"]


def fingerprint(value: str | None) -> str:
    return hashlib.sha256((value or "").encode()).hexdigest()[:24]


def safe_equal(a: str | None, b: str | None) -> bool:
    """Constant-time string comparison that cannot raise on non-ASCII input (compare_digest on str can)."""
    return hmac.compare_digest((a or "").encode("utf-8", "ignore"), (b or "").encode("utf-8", "ignore"))


# --- API keys ---------------------------------------------------------------------------------------------
# Format: hl_<id>_<secret>. The id is public (lookup); only a SHA-256 of the secret is stored. The secret has 256
# bits of entropy, so a fast hash is appropriate here (unlike passwords).

import hashlib  # noqa: E402
import hmac  # noqa: E402


def new_api_key() -> tuple[str, str, str, str]:
    """Return (full key shown once, key id, secret hash, webhook signing secret)."""
    key_id = secrets.token_hex(6)
    secret = secrets.token_urlsafe(32)
    return f"hl_{key_id}_{secret}", key_id, hash_secret(secret), secrets.token_urlsafe(32)


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def parse_api_key(token: str) -> tuple[str, str] | None:
    parts = token.split("_", 2)
    if len(parts) != 3 or parts[0] != "hl" or not parts[1] or not parts[2]:
        return None
    return parts[1], parts[2]


def key_matches(stored_hash: str, secret: str) -> bool:
    return hmac.compare_digest(stored_hash, hash_secret(secret))
