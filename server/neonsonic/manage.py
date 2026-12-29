"""Library setup used by the command line."""

import os
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlsplit

from .db import Database


MIN_PASSWORD = 10


class ManageError(Exception):
    pass


def check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise ManageError(f"The password needs at least {MIN_PASSWORD} characters")


def add_user(database: Database, name: str, password: str) -> None:
    name = name.strip()
    if not name:
        raise ManageError("The user name cannot be empty")
    check_password(password)
    try:
        with database.write() as conn:
            conn.execute("INSERT INTO user (name, password) VALUES (?, ?)", (name, password))
    except sqlite3.IntegrityError as error:
        raise ManageError(f"The user already exists: {name}") from error


def set_password(database: Database, name: str, password: str) -> None:
    check_password(password)
    with database.write() as conn:
        if not conn.execute(
                "UPDATE user SET password = ? WHERE name = ?", (password, name)).rowcount:
            raise ManageError(f"User not found: {name}")


def add_folder(database: Database, path: str, name: str | None = None) -> None:
    folder = Path(path).expanduser().resolve()
    if not folder.is_dir():
        raise ManageError(f"Folder not found: {folder}")
    with database.write() as conn:
        for row in conn.execute("SELECT path FROM music_folder"):
            other = Path(row["path"])
            if folder == other or folder in other.parents or other in folder.parents:
                raise ManageError(f"The folder overlaps one already in the library: {other}")
        conn.execute("INSERT INTO music_folder (name, path) VALUES (?, ?)",
                     (name or folder.name or str(folder), str(folder)))


def check_radio(name: str, url: str, homepage: str | None) -> None:
    for value in filter(None, (url, homepage)):
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ManageError(f"Not an http(s) address: {value}")
    if not name.strip():
        raise ManageError("The station name cannot be empty")


def add_radio(database: Database, name: str, url: str, homepage: str | None = None,
              relayed: bool | None = None) -> None:
    check_radio(name, url, homepage)
    if relayed is None:  # Browsers block HTTP audio on an HTTPS page.
        relayed = urlsplit(url).scheme == "http"
    with database.write() as conn:
        conn.execute(
            "INSERT INTO radio (name, stream_url, homepage_url, relayed) VALUES (?, ?, ?, ?)",
            (name.strip(), url, homepage or None, relayed))


def remove(database: Database, table: str, item_id: int) -> None:
    assert table in ("music_folder", "user", "radio", "playlist")
    with database.write() as conn:
        if not conn.execute(f"DELETE FROM {table} WHERE id = ?", (item_id,)).rowcount:
            raise ManageError(f"Not found: {item_id}")


def import_m3u(database: Database, file: str, user: str, name: str | None = None,
               public: bool = False) -> tuple[int, list[str]]:
    """Creates a playlist from an M3U file. Returns the songs added and the lines not found."""
    source = Path(file).expanduser().resolve()
    try:
        raw = source.read_bytes()
    except OSError as error:
        raise ManageError(f"Cannot read {source}: {error}") from error
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", "replace")
    lines = [line.strip() for line in text.splitlines()]
    lines = [line for line in lines if line and not line.startswith("#")]

    with database.write() as conn:
        owner = conn.execute("SELECT id FROM user WHERE name = ?", (user,)).fetchone()
        if not owner:
            raise ManageError(f"User not found: {user}")
        songs = {
            os.path.normcase(os.path.join(row["root"], row["path"])).replace("\\", "/"): row["id"]
            for row in conn.execute(
                """SELECT m.id, m.path, f.path AS root FROM media_file m
                   JOIN music_folder f ON f.id = m.folder_id WHERE m.is_dir = 0""")
        }
        found, missing = [], []
        for line in lines:
            # Playlists written on Windows use "\" even when read elsewhere.
            for candidate in (line, line.replace("\\", "/")):
                full = os.path.normcase(os.path.normpath(source.parent / candidate))
                if media_id := songs.get(full.replace("\\", "/")):
                    found.append(media_id)
                    break
            else:
                missing.append(line)
        if not found:
            raise ManageError("No song in the playlist was found in the library. Scan it first.")
        now = time.time_ns()
        playlist_id = conn.execute(
            """INSERT INTO playlist (user_id, name, public, created, changed)
               VALUES (?, ?, ?, ?, ?)""",
            (owner["id"], name or source.stem, public, now, now)).lastrowid
        conn.executemany("INSERT INTO playlist_entry VALUES (?, ?, ?)",
                         [(playlist_id, position, item) for position, item in enumerate(found)])
    return len(found), missing
