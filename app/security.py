"""Password hashing, session tokens and MCP bearer tokens.

Three distinct credential types, deliberately not sharing machinery:

  * **Passwords** -- Argon2id. Slow by design, salted per user.
  * **Session JWTs** -- short-lived, used by the Genie web UI.
  * **MCP bearer tokens** -- opaque random strings. Only their SHA-256 is
    stored, so a leaked database dump cannot be replayed against the live MCP
    endpoint. These authorise spending, so they get the stricter treatment.

We use argon2-cffi directly rather than through passlib. passlib's bcrypt
backend emits a version-detection warning against modern bcrypt releases and
its last release predates them; depending on it for a credential path that has
a working, maintained alternative is not a trade we need to make.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from jose import JWTError, jwt

from .config import settings

_hasher = PasswordHasher()

JWT_ALGORITHM = "HS256"

#: Prefix on MCP tokens. Makes a leaked credential greppable in logs and
#: recognisable to secret scanners.
TOKEN_PREFIX = "twg_"


# ----------------------------------------------------------------- passwords


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        return _hasher.verify(stored_hash, password)
    except (VerifyMismatchError, InvalidHashError, Exception):
        # Any failure is an auth failure. We never leak *why* a credential was
        # rejected, since the difference between "no such user" and "wrong
        # password" is an account-enumeration oracle.
        return False


def needs_rehash(stored_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(stored_hash)
    except Exception:
        return False


# ------------------------------------------------------------- session JWTs


def create_access_token(user_id: str, *, minutes: int | None = None) -> str:
    ttl = minutes if minutes is not None else settings.access_token_ttl_minutes
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_id,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=ttl)).timestamp()),
        "typ": "session",
    }
    return jwt.encode(payload, settings.effective_secret, algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> str | None:
    """Return the user id, or None if the token is unusable for any reason."""
    try:
        payload = jwt.decode(
            token, settings.effective_secret, algorithms=[JWT_ALGORITHM]
        )
    except JWTError:
        return None
    if payload.get("typ") != "session":
        return None
    sub = payload.get("sub")
    return sub if isinstance(sub, str) else None


# --------------------------------------------------------- MCP bearer tokens


def mint_api_token() -> tuple[str, str]:
    """Create a bearer token. Returns `(plaintext, sha256_hex)`.

    The plaintext is returned exactly once, to the caller that created it. We
    store only the digest.
    """
    plaintext = TOKEN_PREFIX + secrets.token_urlsafe(32)
    return plaintext, hash_api_token(plaintext)


def hash_api_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def tokens_equal(a: str, b: str) -> bool:
    """Constant-time comparison, so timing cannot be used to recover a token."""
    return hmac.compare_digest(a, b)


# ------------------------------------------------------------------- HMAC


def sign(payload: str) -> str:
    """Keyed digest over `payload`, truncated to 32 hex characters.

    Used to make confirmation ids self-authenticating; see
    `services/confirmation.py`.
    """
    mac = hmac.new(
        settings.effective_secret.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    )
    return mac.hexdigest()[:32]


def verify_signature(payload: str, signature: str) -> bool:
    return hmac.compare_digest(sign(payload), signature)
