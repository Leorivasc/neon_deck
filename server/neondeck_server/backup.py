"""Copies of the library database, which also holds users and playlists."""

import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .db import SCHEMA_VERSION, Database
from .manage import ManageError

PATTERN = "library-????????-??????.db"


def create(database: Database, folder: Path, keep: int | None = None) -> Path:
    """Saves a consistent copy, also while the server is running."""
    target = folder / time.strftime("library-%Y%m%d-%H%M%S.db")
    partial = target.with_suffix(".partial")
    try:
        folder.mkdir(parents=True, exist_ok=True)
        # The copy contains recoverable passwords.
        os.close(os.open(partial, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600))
        with database.connect() as conn, closing(sqlite3.connect(partial)) as copy:
            conn.backup(copy)
            copy.execute("PRAGMA journal_mode = DELETE")  # One file, without a -wal companion.
        os.replace(partial, target)
    except (OSError, sqlite3.Error) as error:
        partial.unlink(missing_ok=True)
        raise ManageError(f"Cannot save the backup in {folder}: {error}") from error
    if keep:
        # The names sort by date. Other files in the folder are never touched.
        for old in sorted(folder.glob(PATTERN))[:-keep]:
            old.unlink(missing_ok=True)
    return target


def restore(path: Path, source: Path, backups: Path) -> Path | None:
    """Replaces the library with a backup. Returns the copy made of the old one."""
    _check(source)
    safety = None
    if path.exists() and path.stat().st_size:
        _require_stopped(path)
        with closing(sqlite3.connect(path)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version:
            # Opened directly: Database() would upgrade it first.
            safety = backups / time.strftime(f"before-restore-%Y%m%d-%H%M%S-{time.time_ns() % 1000}.db")
            backups.mkdir(parents=True, exist_ok=True)
            os.close(os.open(safety, os.O_CREAT | os.O_WRONLY, 0o600))
            _copy(path, safety)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    # SQLite writes the copy as one transaction: an interruption keeps the old data.
    _copy(source, path)
    database = Database(path)  # Upgrades backups made by an older version.
    try:
        with database.write() as conn:
            conn.execute("DELETE FROM admin_session")
    finally:
        database.close()
    return safety


def _check(source: Path) -> None:
    try:
        with closing(sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            healthy = conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            conn.execute("SELECT 1 FROM media_file, playlist, user LIMIT 1")
    except sqlite3.Error as error:
        raise ManageError(f"Not a library backup: {source} ({error})") from error
    if not healthy:
        raise ManageError(f"The backup is damaged: {source}")
    if version > SCHEMA_VERSION:
        raise ManageError("The backup was made by a newer version of the server")


def _require_stopped(path: Path) -> None:
    """Leaving WAL mode only works when nobody else has the database open."""
    with closing(sqlite3.connect(path, timeout=1, isolation_level=None)) as conn:
        try:
            conn.execute("PRAGMA journal_mode = DELETE")
        except sqlite3.OperationalError as error:
            raise ManageError("Stop the server before restoring a backup") from error


def _copy(source: Path, target: Path) -> None:
    try:
        with closing(sqlite3.connect(source)) as old, closing(sqlite3.connect(target)) as new:
            old.backup(new)
    except sqlite3.Error as error:
        raise ManageError(f"Cannot copy {source} to {target}: {error}") from error
