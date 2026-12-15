"""Settings an admin can change from the UI (today: the RocketReach connection).

Secret values are encrypted with keys derived from SECRET_KEY (standard library only): an HMAC-SHA256 keystream
with a random nonce, plus an HMAC-SHA256 tag checked before decrypting (encrypt-then-MAC). A copy of the database
alone does not reveal them, and they are never returned to the browser in full."""
from __future__ import annotations
import base64
import hashlib
import hmac
import secrets
from backend.db import Database, now_iso

_VER = b"v1"


def _keys(secret_key: str) -> tuple[bytes, bytes]:
    base = (secret_key or "").encode()
    return (hashlib.sha256(b"leaddeck-settings-enc:" + base).digest(), hashlib.sha256(b"leaddeck-settings-mac:" + base).digest())


def _stream(key: bytes, nonce: bytes, n: int) -> bytes:
    out = b"".join(hmac.new(key, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest() for i in range((n + 31) // 32))
    return out[:n]


def encrypt(secret_key: str, plain: str) -> str:
    ek, mk = _keys(secret_key)
    nonce, data = secrets.token_bytes(16), plain.encode()
    ct = bytes(a ^ b for a, b in zip(data, _stream(ek, nonce, len(data))))
    tag = hmac.new(mk, _VER + nonce + ct, hashlib.sha256).digest()
    return _VER.decode() + ":" + base64.urlsafe_b64encode(nonce + ct + tag).decode()


def decrypt(secret_key: str, token: str) -> str | None:
    """None when the token was made with another SECRET_KEY or was altered."""
    try:
        ver, body = token.split(":", 1)
        raw = base64.urlsafe_b64decode(body.encode())
    except ValueError:
        return None
    if ver.encode() != _VER or len(raw) < 48:
        return None
    ek, mk = _keys(secret_key)
    nonce, ct, tag = raw[:16], raw[16:-32], raw[-32:]
    if not hmac.compare_digest(tag, hmac.new(mk, _VER + nonce + ct, hashlib.sha256).digest()):
        return None
    return bytes(a ^ b for a, b in zip(ct, _stream(ek, nonce, len(ct)))).decode()


def get(db: Database, key: str, default: str | None = None) -> str | None:
    row = db.one("SELECT value FROM app_settings WHERE key=?", (key,))
    return row["value"] if row else default


def put(db: Database, key: str, value: str, user: str = "") -> None:
    row = db.one("SELECT id FROM app_settings WHERE key=?", (key,))
    data = {"value": value, "updated_by": user, "updated_at": now_iso()}
    if row:
        db.update("app_settings", row["id"], data)
    else:
        db.insert("app_settings", {"key": key, **data})


def delete(db: Database, key: str) -> None:
    db.execute("DELETE FROM app_settings WHERE key=?", (key,))


def put_secret(db: Database, secret_key: str, key: str, value: str, user: str = "") -> None:
    put(db, key, encrypt(secret_key, value), user)


def get_secret(db: Database, secret_key: str, key: str) -> tuple[str | None, bool]:
    """Returns (value, unreadable). unreadable=True when a value is stored but SECRET_KEY has changed since."""
    token = get(db, key)
    if not token:
        return None, False
    value = decrypt(secret_key, token)
    return value, value is None


def mask(value: str | None) -> str:
    if not value:
        return ""
    return value[:4] + "••••" + value[-4:] if len(value) > 10 else "••••"
