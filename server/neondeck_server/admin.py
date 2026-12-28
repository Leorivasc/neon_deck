"""Admin page: password, sessions, and the API behind the interface."""

import functools
import hashlib
import hmac
import json
import logging
import secrets
import socket
import sqlite3
import ssl
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from . import __version__, manage
from .client import ClientInfo, admin_refusal
from .config import Config
from .db import Database, get_setting, set_setting
from .limiter import LoginLimiter
from .scanner import Scanner
from .transcoder import Transcoder

LOG = logging.getLogger(__name__)
STATIC = Path(__file__).with_name("admin_static")
FILES = {"": "index.html", "admin.js": "admin.js", "admin.css": "admin.css"}
COOKIE = "neondeck_admin"
SESSION_SECONDS = 12 * 3600
MIN_PASSWORD = 10
MAX_BODY = 64 * 1024
MAX_PROBLEMS = 200
MAX_REVIEW = 500
NO_DURATION = ("mka", "shn")  # Mutagen cannot read these, so a missing duration is normal.
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"),
}


class AdminError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def set_admin_password(database: Database, password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise manage.ManageError(f"The admin password needs at least {MIN_PASSWORD} characters")
    salt = secrets.token_bytes(16)
    with database.write() as conn:
        set_setting(conn, "admin_password", f"{salt.hex()}:{_scrypt(password, salt).hex()}")
        conn.execute("DELETE FROM admin_session")


def _scrypt(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8", "replace"), salt=salt, n=2**15, r=8, p=1,
                          maxmem=64 * 1024 * 1024)


def _password_matches(conn, password: str) -> bool:
    salt, _, expected = (get_setting(conn, "admin_password") or "").partition(":")
    return bool(expected) and hmac.compare_digest(
        _scrypt(password, bytes.fromhex(salt)), bytes.fromhex(expected))


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()


class Admin:
    def __init__(self, config: Config, database: Database, scanner: Scanner,
                 limiter: LoginLimiter, transcoder: Transcoder):
        self.config = config
        self.database = database
        self.scanner = scanner
        self.limiter = limiter
        self.transcoder = transcoder
        self._certificate: tuple[float, dict] | None = None
        # Method and resource, with True when the path ends in an item ID.
        self.actions = {
            ("GET", "status", False): self._status,
            ("GET", "review", False): self._review,
            ("GET", "certificate", False): self._certificate_info,
            ("GET", "users", False): self._users,
            ("POST", "users", False): self._add_user,
            ("PATCH", "users", True): self._change_user,
            ("DELETE", "users", True): functools.partial(self._remove, "user"),
            ("GET", "folders", False): self._folders,
            ("POST", "folders", False): self._add_folder,
            ("PATCH", "folders", True): self._change_folder,
            ("DELETE", "folders", True): functools.partial(self._remove, "music_folder"),
            ("GET", "radios", False): self._radios,
            ("POST", "radios", False): self._add_radio,
            ("PATCH", "radios", True): self._change_radio,
            ("DELETE", "radios", True): functools.partial(self._remove, "radio"),
            ("POST", "scan", False): self._scan,
            ("POST", "purge", False): self._purge,
            ("PATCH", "settings", False): self._settings,
            ("POST", "password", False): self._password,
        }

    def routes(self) -> list[Route]:
        return [
            Route("/admin", self.page),
            Route("/admin/{name}", self.page),
            Route("/admin/api/{path:path}", self.api, methods=["GET", "POST", "PATCH", "DELETE"]),
        ]

    async def page(self, request: Request) -> Response:
        if refusal := admin_refusal(request, ClientInfo(request, self.config), self.config):
            return PlainTextResponse(refusal, 403, HEADERS)
        name = FILES.get(request.path_params.get("name", ""))
        if not name:
            return PlainTextResponse("Not found", 404, HEADERS)
        return FileResponse(STATIC / name, headers=HEADERS)

    async def api(self, request: Request) -> Response:
        client = ClientInfo(request, self.config)
        try:
            if refusal := admin_refusal(request, client, self.config):
                raise AdminError(403, refusal)
            body = {} if request.method == "GET" else await _json_body(request)
            result = await run_in_threadpool(self._handle, request, client, body)
        except AdminError as error:
            result = JSONResponse({"error": str(error)}, error.status)
        except manage.ManageError as error:
            result = JSONResponse({"error": str(error)}, 400)
        except Exception:
            LOG.exception("Admin request failed: %s", request.url.path)
            result = JSONResponse({"error": "Internal server error"}, 500)
        response = result if isinstance(result, Response) else JSONResponse(result)
        response.headers.update(HEADERS)
        return response

    # Sessions

    def _handle(self, request: Request, client: ClientInfo, body: dict):
        path = request.path_params["path"]
        token = request.cookies.get(COOKIE, "")
        with self.database.connect() as conn:
            session = conn.execute(
                "SELECT * FROM admin_session WHERE token_hash = ? AND expires > ?",
                (_hash(token), int(time.time()))).fetchone() if token else None
            configured = bool(get_setting(conn, "admin_password"))
        if (request.method, path) == ("GET", "session"):
            return {"configured": configured, "csrf": session["csrf"] if session else None}
        if (request.method, path) == ("POST", "login"):
            return self._login(client, body)
        if not session:
            raise AdminError(401, "Sign in first")
        if request.method != "GET" and not hmac.compare_digest(
                request.headers.get("x-csrf-token", "").encode(), session["csrf"].encode()):
            raise AdminError(403, "The page is out of date. Reload it.")
        if (request.method, path) == ("POST", "logout"):
            with self.database.write() as conn:
                conn.execute("DELETE FROM admin_session WHERE token_hash = ?", (_hash(token),))
            response = JSONResponse({})
            response.delete_cookie(COOKIE, path="/admin")
            return response

        resource, separator, item = path.partition("/")
        action = self.actions.get((request.method, resource, bool(separator)))
        if not action:
            raise AdminError(404, "Not found")
        if not separator:
            return action(body)
        if not (item.isascii() and item.isdecimal() and len(item) <= 18):
            raise AdminError(404, "Not found")
        return action(int(item), body)

    def _login(self, client: ClientInfo, body: dict) -> Response:
        limits = [(("admin", client.key), 5)]
        if self.limiter.blocked(limits):
            raise AdminError(429, "Too many attempts. Wait 10 minutes.")
        # Counted before the slow check, so parallel guesses cannot slip through.
        self.limiter.failed(limits)
        with self.database.connect() as conn:
            if not _password_matches(conn, _text(body, "password")):
                LOG.warning("Failed admin login from %s", client.key)
                raise AdminError(401, "Wrong password")
        self.limiter.clear(limits)
        return self._new_session({}, client.scheme == "https")

    def _new_session(self, payload: dict, secure: bool) -> Response:
        token, csrf, now = secrets.token_urlsafe(32), secrets.token_urlsafe(32), int(time.time())
        with self.database.write() as conn:
            conn.execute("DELETE FROM admin_session WHERE expires <= ?", (now,))
            conn.execute("INSERT INTO admin_session VALUES (?, ?, ?)",
                         (_hash(token), csrf, now + SESSION_SECONDS))
        response = JSONResponse({**payload, "csrf": csrf})
        # Plain HTTP only happens on this same computer.
        response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, path="/admin",
                            secure=secure, httponly=True, samesite="strict")
        return response

    def _password(self, body: dict) -> dict:
        with self.database.connect() as conn:
            if not _password_matches(conn, _text(body, "current")):
                raise AdminError(400, "The current password is wrong")
        set_admin_password(self.database, _text(body, "password"))
        return {}

    # Library

    def _status(self, body: dict) -> dict:
        with self.database.connect() as conn:
            totals = conn.execute(
                """SELECT ifnull(sum(m.present), 0) AS songs, ifnull(sum(1 - m.present), 0) AS missing,
                          count(DISTINCT CASE WHEN m.present THEN m.album_id END) AS albums,
                          count(DISTINCT CASE WHEN m.present THEN m.album_artist END) AS artists,
                          ifnull(sum(m.size * m.present), 0) AS size,
                          ifnull(sum(m.duration * m.present), 0) AS duration
                   FROM media_file m JOIN music_folder f ON f.id = m.folder_id
                   WHERE m.is_dir = 0 AND f.enabled = 1""").fetchone()
            last_scan = get_setting(conn, "last_scan")
            interval = scan_interval(conn)
        last = self.scanner.last
        return {
            "version": __version__, "totals": dict(totals),
            "scanning": self.scanner.scanning, "count": self.scanner.count,
            "last_scan": int(last_scan) if last_scan else None, "scan_interval_hours": interval,
            "last_result": last and {
                "added": last.added, "updated": last.updated, "missing": last.missing,
                "seconds": round(last.seconds, 1), "problem_count": len(last.problems),
                "problems": last.problems[:MAX_PROBLEMS]},
            "conversion": {"program": self.transcoder.program, "problem": self.transcoder.problem,
                           "missing": self.transcoder.missing},
        }

    def _review(self, body: dict) -> dict:
        """Songs that are probably damaged: empty, or without recognizable audio."""
        marks = ", ".join("?" * len(NO_DURATION))
        with self.database.connect() as conn:
            rows = conn.execute(
                f"""SELECT m.id, f.path AS root, m.path, m.size FROM media_file m
                    JOIN music_folder f ON f.id = m.folder_id
                    WHERE m.is_dir = 0 AND m.present = 1 AND f.enabled = 1
                        AND (m.size = 0 OR (m.duration IS NULL AND m.suffix NOT IN ({marks})))
                    ORDER BY f.id, m.path COLLATE NOCASE""", NO_DURATION).fetchall()
        return {"total": len(rows), "songs": [
            {"id": row["id"], "path": str(Path(row["root"], row["path"])), "size": row["size"],
             "reason": "No audio recognized" if row["size"] else "Empty file"}
            for row in rows[:MAX_REVIEW]]}

    def _certificate_info(self, body: dict) -> dict:
        if not self.config.public_url:
            return {"url": None}
        if not self._certificate or time.monotonic() - self._certificate[0] > 3600:
            self._certificate = (time.monotonic(), read_certificate(self.config.public_url))
        return self._certificate[1]

    def _scan(self, body: dict) -> dict:
        self.scanner.start()
        return {}

    def _purge(self, body: dict) -> dict:
        self._require_idle()
        with self.database.write() as conn:
            songs = conn.execute(
                "SELECT count(*) FROM media_file WHERE present = 0 AND is_dir = 0").fetchone()[0]
            conn.execute("DELETE FROM media_file WHERE present = 0")
            conn.execute("DELETE FROM album WHERE present = 0")
            conn.execute("DELETE FROM artist WHERE present = 0")
        return {"songs": songs}

    def _settings(self, body: dict) -> dict:
        hours = body.get("scan_interval_hours")
        if type(hours) is not int or not 0 <= hours <= 720:
            raise AdminError(400, "The interval must be between 0 and 720 hours")
        with self.database.write() as conn:
            set_setting(conn, "scan_interval_hours", hours)
        return {}

    def _require_idle(self) -> None:
        if self.scanner.scanning:
            raise AdminError(409, "Wait until the scan finishes")

    def _folders(self, body: dict) -> dict:
        with self.database.connect() as conn:
            rows = conn.execute(
                """SELECT f.id, f.name, f.path, f.enabled, count(m.id) AS songs FROM music_folder f
                   LEFT JOIN media_file m ON m.folder_id = f.id AND m.is_dir = 0 AND m.present = 1
                   GROUP BY f.id ORDER BY f.id""")
            return {"folders": [
                {**row, "enabled": bool(row["enabled"])} for row in map(dict, rows)]}

    def _add_folder(self, body: dict) -> dict:
        path = _text(body, "path").strip()
        if not path or not Path(path).expanduser().is_absolute():
            raise AdminError(400, "Write the full path of a folder on the server")
        manage.add_folder(self.database, path, _text(body, "name", "").strip() or None)
        self.scanner.start(again=True)
        return {}

    def _change_folder(self, item: int, body: dict) -> dict:
        with self.database.write() as conn:
            row = _row(conn, "music_folder", item)
            name = _text(body, "name", row["name"]).strip()
            enabled = _flag(body, "enabled", row["enabled"])
            if not name:
                raise AdminError(400, "The name cannot be empty")
            conn.execute("UPDATE music_folder SET name = ?, enabled = ? WHERE id = ?",
                         (name, enabled, item))
            conn.execute("UPDATE media_file SET title = ? WHERE folder_id = ? AND path = ''",
                         (name, item))
            _mark_changed(conn)
        if enabled and not row["enabled"]:
            self.scanner.start(again=True)
        return {}

    def _remove(self, table: str, item: int, body: dict) -> dict:
        if table == "music_folder":
            self._require_idle()
        with self.database.write() as conn:
            _row(conn, table, item)
            conn.execute(f"DELETE FROM {table} WHERE id = ?", (item,))
            _mark_changed(conn)
        return {}

    # Users

    def _users(self, body: dict) -> dict:
        with self.database.connect() as conn:
            access: dict[int, list[int]] = {}
            for row in conn.execute("SELECT * FROM user_folder ORDER BY folder_id"):
                access.setdefault(row["user_id"], []).append(row["folder_id"])
            rows = conn.execute(
                """SELECT u.id, u.name, u.enabled, u.all_folders, count(l.id) AS playlists
                   FROM user u LEFT JOIN playlist l ON l.user_id = u.id
                   GROUP BY u.id ORDER BY u.name""")
            return {"users": [{
                "id": row["id"], "name": row["name"], "enabled": bool(row["enabled"]),
                "all_folders": bool(row["all_folders"]), "folders": access.get(row["id"], []),
                "playlists": row["playlists"]} for row in rows]}

    def _add_user(self, body: dict) -> dict:
        manage.add_user(self.database, _text(body, "name"), _text(body, "password"))
        return {}

    def _change_user(self, item: int, body: dict) -> dict:
        with self.database.write() as conn:
            row = _row(conn, "user", item)
            password = _text(body, "password", row["password"])
            if not password:
                raise AdminError(400, "The password cannot be empty")
            conn.execute(
                "UPDATE user SET password = ?, enabled = ?, all_folders = ? WHERE id = ?",
                (password, _flag(body, "enabled", row["enabled"]),
                 _flag(body, "all_folders", row["all_folders"]), item))
            if "folders" in body:
                folders = body["folders"]
                if not isinstance(folders, list) or any(type(f) is not int for f in folders):
                    raise AdminError(400, "Invalid folders")
                conn.execute("DELETE FROM user_folder WHERE user_id = ?", (item,))
                try:
                    conn.executemany("INSERT INTO user_folder VALUES (?, ?)",
                                     [(item, folder) for folder in set(folders)])
                except (sqlite3.IntegrityError, OverflowError) as error:
                    raise AdminError(400, "A folder no longer exists") from error
            _mark_changed(conn)
        return {}

    # Radio

    def _radios(self, body: dict) -> dict:
        with self.database.connect() as conn:
            rows = conn.execute("SELECT * FROM radio ORDER BY name COLLATE NOCASE, id")
            return {"radios": [
                {**row, "relayed": bool(row["relayed"])} for row in map(dict, rows)]}

    def _add_radio(self, body: dict) -> dict:
        relayed = _flag(body, "relayed", None) if "relayed" in body else None
        manage.add_radio(self.database, _text(body, "name"), _text(body, "stream_url").strip(),
                         _text(body, "homepage_url", "").strip() or None, relayed)
        return {}

    def _change_radio(self, item: int, body: dict) -> dict:
        with self.database.write() as conn:
            row = _row(conn, "radio", item)
            name = _text(body, "name", row["name"]).strip()
            url = _text(body, "stream_url", row["stream_url"]).strip()
            homepage = _text(body, "homepage_url", row["homepage_url"] or "").strip() or None
            manage.check_radio(name, url, homepage)
            conn.execute(
                "UPDATE radio SET name = ?, stream_url = ?, homepage_url = ?, relayed = ? WHERE id = ?",
                (name, url, homepage, _flag(body, "relayed", row["relayed"]), item))
        return {}


def scan_interval(conn) -> int:
    return int(get_setting(conn, "scan_interval_hours", "24"))


def read_certificate(url: str) -> dict:
    """Reads the certificate that visitors get at the public address."""
    parts = urlsplit(url)
    result = {"url": url, "error": None, "issuer": None, "domains": [], "expires": None}
    try:
        with socket.create_connection((parts.hostname, parts.port or 443), timeout=5) as plain:
            context = ssl.create_default_context()
            with context.wrap_socket(plain, server_hostname=parts.hostname) as secure:
                details = secure.getpeercert()
    except ssl.SSLCertVerificationError as error:
        return {**result, "error": f"The certificate is not valid: {error.verify_message}"}
    except (OSError, ValueError) as error:
        return {**result, "error": f"Cannot check the public address from the server: {error}"}
    issuer = {key: value for group in details.get("issuer", ()) for key, value in group}
    return {
        **result,
        "issuer": issuer.get("organizationName") or issuer.get("commonName"),
        "domains": [value for kind, value in details.get("subjectAltName", ()) if kind == "DNS"],
        "expires": datetime.fromtimestamp(
            ssl.cert_time_to_seconds(details["notAfter"]), timezone.utc).isoformat(),
    }


def _mark_changed(conn) -> None:
    """Tells apps that keep a copy of the index to ask for it again."""
    set_setting(conn, "library_changed", time.time_ns() // 1_000_000)


def _row(conn, table: str, item: int):
    row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (item,)).fetchone()
    if not row:
        raise AdminError(404, "It no longer exists. Reload the page.")
    return row


_REQUIRED = object()


def _text(body: dict, key: str, default=_REQUIRED) -> str:
    value = body.get(key, default)
    if value is _REQUIRED:
        raise AdminError(400, f"Missing value: {key}")
    if not isinstance(value, str) or len(value) > 4096 or "\0" in value:
        raise AdminError(400, f"Invalid value: {key}")
    return value


def _flag(body: dict, key: str, default) -> int:
    value = body.get(key, bool(default))
    if not isinstance(value, bool):
        raise AdminError(400, f"Invalid value: {key}")
    return int(value)


async def _json_body(request: Request) -> dict:
    # Other sites cannot send this type without a permission we never give.
    if request.headers.get("content-type", "").partition(";")[0].strip() != "application/json":
        raise AdminError(415, "JSON required")
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_BODY:
            raise AdminError(413, "Request too large")
    try:
        body = json.loads(data or b"{}")
    except (ValueError, RecursionError) as error:
        raise AdminError(400, "Invalid JSON") from error
    if not isinstance(body, dict):
        raise AdminError(400, "Invalid JSON")
    return body
