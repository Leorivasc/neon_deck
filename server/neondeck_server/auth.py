"""Subsonic request authentication."""

import hashlib
import hmac
import logging

from .limiter import LoginLimiter
from .response import ApiError

LOG = logging.getLogger(__name__)
API_MAJOR = 1


def authenticate(conn, params: dict, limiter: LoginLimiter, client: str):
    """Returns the user row, or raises the matching Subsonic error."""
    name, version = params.get("u"), params.get("v")
    password, token, salt = params.get("p"), params.get("t"), params.get("s")
    if not (name and version and params.get("c") and (password or (token and salt))):
        raise ApiError(ApiError.MISSING_PARAMETER, "Required parameter is missing.")

    major = version.partition(".")[0]
    if not major.isdecimal() or int(major[:9]) < API_MAJOR:
        raise ApiError(ApiError.CLIENT_TOO_OLD, "Incompatible protocol version. Client must upgrade.")
    if int(major[:9]) > API_MAJOR:
        raise ApiError(ApiError.SERVER_TOO_OLD, "Incompatible protocol version. Server must upgrade.")

    keys = [(("user", client, name.casefold()), 10), (("client", client), 50)]
    if limiter.blocked(keys):
        # Not a credentials error: clients could discard a login that is valid.
        raise ApiError(ApiError.GENERIC, "Too many failed logins. Try again later.")
    user = conn.execute(
        "SELECT * FROM user WHERE name = ? AND enabled = 1", (name,)).fetchone()
    stored = user["password"] if user else ""
    if token and salt:
        expected = hashlib.md5(_encode(stored + salt), usedforsecurity=False).hexdigest()
        valid = hmac.compare_digest(expected.encode(), _encode(token.lower()))
    else:
        valid = hmac.compare_digest(_encode(stored), _encode(_decode_password(password)))
    if not (user and valid):
        limiter.failed(keys)
        # An unknown name is not written: people sometimes type the password there.
        LOG.warning("Failed login from %s, user %s", client, user["name"] if user else "unknown")
        raise ApiError(ApiError.WRONG_CREDENTIALS, "Wrong username or password.")
    return user


def allowed_folders(conn, user) -> str:
    """Returns the folder IDs the user can access, ready for an SQL IN (...)."""
    if user["all_folders"]:
        rows = conn.execute("SELECT id FROM music_folder WHERE enabled = 1")
    else:
        rows = conn.execute(
            """SELECT f.id FROM music_folder f JOIN user_folder u ON u.folder_id = f.id
               WHERE f.enabled = 1 AND u.user_id = ?""", (user["id"],))
    return ",".join(str(int(row["id"])) for row in rows)


def _encode(text: str) -> bytes:
    return text.encode("utf-8", "replace")


def _decode_password(password: str) -> str:
    if password.startswith("enc:"):
        try:
            raw = bytes.fromhex(password[4:])
        except ValueError:
            return password
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:  # Some clients send one byte for each letter.
            return raw.decode("latin-1")
    return password
