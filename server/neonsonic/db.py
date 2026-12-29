"""SQLite storage: schema, connections, and transactions."""

import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA_VERSION = 3

# media_file holds folders and songs. Paths are relative to the music folder
# and use "/" on every platform; the music folder itself has the path "".
# Rows of missing files are kept with present = 0 so their IDs stay stable.
SCHEMA = """
CREATE TABLE music_folder (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE
);
CREATE TABLE artist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    album_count INTEGER NOT NULL DEFAULT 0,
    present INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE album (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    artist TEXT NOT NULL,
    song_count INTEGER NOT NULL DEFAULT 0,
    duration INTEGER NOT NULL DEFAULT 0,
    year INTEGER,
    genre TEXT,
    created INTEGER NOT NULL DEFAULT 0,
    cover_dir_id INTEGER REFERENCES media_file(id) ON DELETE SET NULL,
    present INTEGER NOT NULL DEFAULT 1,
    UNIQUE (name, artist)
);
CREATE INDEX album_artist ON album(artist);
CREATE INDEX album_cover ON album(cover_dir_id);
CREATE TABLE media_file (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    folder_id INTEGER NOT NULL REFERENCES music_folder(id) ON DELETE CASCADE,
    parent_id INTEGER REFERENCES media_file(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    is_dir INTEGER NOT NULL,
    is_album INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL,
    artist TEXT,
    album TEXT,
    album_artist TEXT,
    album_id INTEGER REFERENCES album(id) ON DELETE SET NULL,
    track INTEGER,
    disc INTEGER,
    year INTEGER,
    genre TEXT,
    duration INTEGER,
    bit_rate INTEGER,
    size INTEGER,
    mtime_ns INTEGER NOT NULL,
    suffix TEXT,
    has_art INTEGER NOT NULL DEFAULT 0,
    cover TEXT,
    present INTEGER NOT NULL DEFAULT 1,
    UNIQUE (folder_id, path)
);
CREATE INDEX media_parent ON media_file(parent_id);
CREATE INDEX media_album ON media_file(album_id);
CREATE TABLE user (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password TEXT NOT NULL
);
CREATE TABLE playlist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    comment TEXT,
    public INTEGER NOT NULL DEFAULT 0,
    created INTEGER NOT NULL,
    changed INTEGER NOT NULL
);
CREATE INDEX playlist_user ON playlist(user_id);
CREATE TABLE playlist_entry (
    playlist_id INTEGER NOT NULL REFERENCES playlist(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    media_id INTEGER NOT NULL REFERENCES media_file(id) ON DELETE CASCADE,
    PRIMARY KEY (playlist_id, position)
) WITHOUT ROWID;
CREATE INDEX playlist_entry_media ON playlist_entry(media_id);
CREATE TABLE radio (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    stream_url TEXT NOT NULL,
    homepage_url TEXT
);
CREATE TABLE setting (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;
"""


# Refills the search tables. Their row IDs are the IDs of the items.
SEARCH_INDEX = """
DELETE FROM search_media;
INSERT INTO search_media (rowid, title, artist, album)
    SELECT id, title, artist, album FROM media_file WHERE present = 1 AND path <> '';
DELETE FROM search_album;
INSERT INTO search_album (rowid, name, artist)
    SELECT id, name, artist FROM album WHERE present = 1;
DELETE FROM search_artist;
INSERT INTO search_artist (rowid, name) SELECT id, name FROM artist WHERE present = 1;
"""

# Each entry upgrades the database from that version to the next one.
MIGRATIONS = {
    1: """
ALTER TABLE user ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1;
ALTER TABLE user ADD COLUMN all_folders INTEGER NOT NULL DEFAULT 1;
ALTER TABLE music_folder ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1;
ALTER TABLE radio ADD COLUMN relayed INTEGER NOT NULL DEFAULT 0;
UPDATE radio SET relayed = 1 WHERE lower(stream_url) LIKE 'http:%';
CREATE TABLE user_folder (
    user_id INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    folder_id INTEGER NOT NULL REFERENCES music_folder(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, folder_id)
) WITHOUT ROWID;
CREATE INDEX user_folder_folder ON user_folder(folder_id);
CREATE TABLE admin_session (
    token_hash TEXT PRIMARY KEY,
    csrf TEXT NOT NULL,
    expires INTEGER NOT NULL
) WITHOUT ROWID;
""",
    # user_item refers to one song or folder, album, or artist in each row.
    2: """
CREATE TABLE user_item (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    media_id INTEGER REFERENCES media_file(id) ON DELETE CASCADE,
    album_id INTEGER REFERENCES album(id) ON DELETE CASCADE,
    artist_id INTEGER REFERENCES artist(id) ON DELETE CASCADE,
    starred INTEGER,
    rating INTEGER,
    play_count INTEGER NOT NULL DEFAULT 0,
    last_played INTEGER,
    CHECK ((media_id IS NOT NULL) + (album_id IS NOT NULL) + (artist_id IS NOT NULL) = 1),
    UNIQUE (user_id, media_id),
    UNIQUE (user_id, album_id),
    UNIQUE (user_id, artist_id)
);
CREATE INDEX user_item_media ON user_item(media_id);
CREATE INDEX user_item_album ON user_item(album_id);
CREATE INDEX user_item_artist ON user_item(artist_id);
CREATE TABLE play_queue (
    user_id INTEGER PRIMARY KEY REFERENCES user(id) ON DELETE CASCADE,
    current_id INTEGER REFERENCES media_file(id) ON DELETE SET NULL,
    position_ms INTEGER NOT NULL,
    changed INTEGER NOT NULL,
    changed_by TEXT NOT NULL
);
CREATE INDEX play_queue_current ON play_queue(current_id);
CREATE TABLE play_queue_entry (
    user_id INTEGER NOT NULL REFERENCES play_queue(user_id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    media_id INTEGER NOT NULL REFERENCES media_file(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, position)
) WITHOUT ROWID;
CREATE INDEX play_queue_entry_media ON play_queue_entry(media_id);
CREATE INDEX media_genre ON media_file(genre COLLATE NOCASE);
CREATE INDEX media_artist ON media_file(artist COLLATE NOCASE);
CREATE VIRTUAL TABLE search_media USING fts5(
    title, artist, album, tokenize = 'unicode61 remove_diacritics 2');
CREATE VIRTUAL TABLE search_album USING fts5(
    name, artist, tokenize = 'unicode61 remove_diacritics 2');
CREATE VIRTUAL TABLE search_artist USING fts5(
    name, tokenize = 'unicode61 remove_diacritics 2');
""" + SEARCH_INDEX,
}


class DatabaseError(Exception):
    pass


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            # The database stores recoverable passwords.
            self.path.parent.chmod(0o700)
            self.path.touch(mode=0o600)
            self.path.chmod(0o600)
        # Kept open so SQLite does not checkpoint and drop the WAL file every
        # time a short request connection closes.
        self._keeper = self._open()
        self._keeper.execute("PRAGMA journal_mode = WAL")
        self._prepare_schema()

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path, timeout=30, isolation_level=None, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def _prepare_schema(self) -> None:
        version = self._keeper.execute("PRAGMA user_version").fetchone()[0]
        if 0 < version < SCHEMA_VERSION:
            self._backup_before_upgrade(version)
        with transaction(self._keeper):
            version = self._keeper.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise DatabaseError(
                    f"{self.path} was created by a newer version (schema {version}); "
                    f"this version supports schema {SCHEMA_VERSION}."
                )
            if version == 0:
                self._execute_all(SCHEMA)
                version = 1
            while version < SCHEMA_VERSION:
                self._execute_all(MIGRATIONS[version])
                version += 1
            self._keeper.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _execute_all(self, script: str) -> None:
        execute_all(self._keeper, script)

    def _backup_before_upgrade(self, version: int) -> None:
        target = self.path.with_name(f"{self.path.stem}-schema{version}-{time.time_ns()}.db")
        target.touch(mode=0o600)
        copy = sqlite3.connect(target)
        try:
            self._keeper.backup(copy)
        finally:
            copy.close()

    @contextmanager
    def connect(self):
        conn = self._open()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write(self):
        with self.connect() as conn, transaction(conn):
            yield conn

    def close(self) -> None:
        self._keeper.close()


def execute_all(conn: sqlite3.Connection, script: str) -> None:
    # executescript() would commit the surrounding transaction.
    for statement in script.split(";"):
        if statement.strip():
            conn.execute(statement)


@contextmanager
def transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def get_setting(conn, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM setting WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn, key: str, value) -> None:
    conn.execute("INSERT OR REPLACE INTO setting VALUES (?, ?)", (key, str(value)))
