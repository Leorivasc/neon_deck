"""Incremental library scanner: many tag readers, one database writer."""

import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path

from .db import SEARCH_INDEX, Database, execute_all
from .tags import MIME_TYPES, Tags, read_tags

LOG = logging.getLogger(__name__)

IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".webp")
COVER_NAMES = ("cover.jpg", "cover.jpeg", "cover.png", "cover.webp", "cover.gif",
               "folder.jpg", "folder.jpeg", "folder.png", "front.jpg", "front.png")
IGNORED_NAMES = {"@eadir", "$recycle.bin", "system volume information", "lost+found"}
BATCH_SIZE = 200


class ScanError(Exception):
    pass


class ScanCancelled(Exception):
    pass


@dataclass
class Folder:
    mtime_ns: int
    songs: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)


@dataclass
class Tree:
    """What was found on disk. `failed` lists paths that could not be read."""
    folders: dict[str, Folder] = field(default_factory=dict)
    songs: dict[str, tuple[int, int]] = field(default_factory=dict)  # path: (size, mtime_ns)
    failed: list[str] = field(default_factory=list)


@dataclass
class ScanSummary:
    songs: int = 0
    added: int = 0
    updated: int = 0
    missing: int = 0
    problems: list[str] = field(default_factory=list)
    seconds: float = 0


class Scanner:
    def __init__(self, database: Database, workers: int | None = None):
        self.database = database
        self.workers = workers or min(8, (os.cpu_count() or 2) + 2)
        self.scanning = False
        self.count = 0
        self.last: ScanSummary | None = None  # Result of the last finished scan.
        self._guard = threading.Lock()
        self._again = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, again: bool = False) -> bool:
        """Starts a background scan. Returns False when one is running.

        With `again`, a running scan is followed by another one, for changes
        that it may have missed.
        """
        with self._guard:
            if self._stop.is_set():
                return False
            if self.scanning:
                self._again = self._again or again
                return False
            self.scanning = True
            self.count = 0
            self._thread = threading.Thread(target=self._run_logged, name="scanner")
            self._thread.start()
            return True

    def run(self) -> ScanSummary:
        with self._guard:
            if self.scanning:
                raise ScanError("A scan is already running")
            self.scanning = True
            self.count = 0
        try:
            return self._scan()
        finally:
            self.scanning = False

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join()

    def _run_logged(self) -> None:
        while True:
            self._scan_logged()
            with self._guard:
                if not self._again or self._stop.is_set():
                    self.scanning = False
                    return
                self._again = False
                self.count = 0

    def _scan_logged(self) -> None:
        try:
            self._scan()
        except ScanCancelled:
            LOG.info("Scan cancelled")
        except ScanError as error:
            LOG.warning("%s", error)
        except Exception:
            LOG.exception("Scan failed")

    def _scan(self) -> ScanSummary:
        started = time.monotonic()
        summary = ScanSummary()
        with process_lock(self.database.path.with_name("scan.lock")):
            with self.database.connect() as conn:
                folders = conn.execute("SELECT id, name, path FROM music_folder WHERE enabled = 1").fetchall()
            with ThreadPoolExecutor(self.workers, "tags") as pool:
                for folder in folders:
                    self._scan_folder(folder, pool, summary)
            with self.database.write() as conn:
                rebuild_albums(conn)
                execute_all(conn, SEARCH_INDEX)
                conn.execute(
                    "INSERT OR REPLACE INTO setting VALUES ('last_scan', ?)",
                    (str(time.time_ns() // 1_000_000),),
                )
        summary.seconds = time.monotonic() - started
        self.last = summary
        for problem in summary.problems:
            LOG.warning("%s", problem)
        LOG.info(
            "Scan finished in %.1f s: %d songs, %d added, %d updated, %d missing",
            summary.seconds, summary.songs, summary.added, summary.updated, summary.missing,
        )
        return summary

    def _check_stop(self) -> None:
        if self._stop.is_set():
            raise ScanCancelled

    def _scan_folder(self, folder, pool: ThreadPoolExecutor, summary: ScanSummary) -> None:
        root = Path(folder["path"])
        LOG.info("Scanning %s", root)
        tree = self._walk(root)
        summary.problems += [f"Could not read: {root / path}" for path in tree.failed]

        with self.database.connect() as conn:
            existing = {
                row["path"]: row for row in conn.execute(
                    "SELECT id, path, is_dir, size, mtime_ns, present FROM media_file "
                    "WHERE folder_id = ?", (folder["id"],))
            }
        if not tree.songs:
            # An unmounted disk usually looks like a missing or empty folder.
            # Never treat that as "the user deleted everything".
            if "" in tree.failed or any(r["present"] and not r["is_dir"] for r in existing.values()):
                summary.problems.append(f"Skipped, folder unavailable or without music: {root}")
                return

        needed = {""}
        for path in tree.songs:
            while (path := parent_of(path)) not in needed:
                needed.add(path)
        with self.database.write() as conn:
            folder_ids = self._save_folders(conn, folder, tree, needed, existing)

        changed = [
            path for path, (size, mtime) in tree.songs.items()
            if (row := existing.get(path)) is None or row["is_dir"]
            or (row["size"], row["mtime_ns"]) != (size, mtime)
        ]
        self.count += len(tree.songs) - len(changed)
        for start in range(0, len(changed), BATCH_SIZE):
            batch = changed[start:start + BATCH_SIZE]
            self._check_stop()
            tags = list(pool.map(lambda path: read_tags(root / path), batch))
            with self.database.write() as conn:
                for path, item in zip(batch, tags):
                    self._save_song(conn, folder["id"], folder_ids, path, tree.songs[path], item)
            for path, item in zip(batch, tags):
                if item.error:
                    summary.problems.append(f"No tags read from {root / path} ({item.error})")
                if path in existing:
                    summary.updated += 1
                else:
                    summary.added += 1
            self.count += len(batch)

        found = needed | tree.songs.keys()
        returned = [(row["id"],) for path, row in existing.items()
                    if path in found and not row["present"]]
        missing = [row for path, row in existing.items()
                   if row["present"] and path not in found and not is_unknown(path, tree.failed)]
        with self.database.write() as conn:
            conn.executemany("UPDATE media_file SET present = 1 WHERE id = ?", returned)
            conn.executemany(
                "UPDATE media_file SET present = 0 WHERE id = ?", [(row["id"],) for row in missing]
            )
            update_folder_details(conn, folder["id"], tree)
        summary.songs += len(tree.songs)
        summary.missing += sum(not row["is_dir"] for row in missing)

    def _walk(self, root: Path) -> Tree:
        tree = Tree()
        # Ancestors identify folders by device and inode, so a link that
        # points back to one of its parents does not loop forever.
        pending: list[tuple[str, frozenset]] = [("", frozenset())]
        while pending:
            self._check_stop()
            path, ancestors = pending.pop()
            try:
                info = os.stat(root / path)
                identity = (info.st_dev, info.st_ino)
                if identity in ancestors:
                    continue
                with os.scandir(root / path) as iterator:
                    entries = sorted(iterator, key=lambda entry: entry.name)
            except OSError:
                tree.failed.append(path)
                continue
            folder = tree.folders[path] = Folder(info.st_mtime_ns)
            for entry in entries:
                name = entry.name
                if name.startswith(".") or name.lower() in IGNORED_NAMES:
                    continue
                child = f"{path}/{name}" if path else name
                try:
                    name.encode("utf-8")
                    if entry.is_dir():
                        pending.append((child, ancestors | {identity}))
                        continue
                    suffix = os.path.splitext(name)[1].lower()
                    if suffix[1:] in MIME_TYPES:
                        # DirEntry.stat() can be stale for hard links on
                        # Windows, but it avoids one disk access per file.
                        stat = entry.stat()
                        tree.songs[child] = (stat.st_size, stat.st_mtime_ns)
                        folder.songs.append(name)
                    elif suffix in IMAGE_SUFFIXES:
                        folder.images.append(name)
                except UnicodeEncodeError:
                    LOG.warning("Skipped, name is not valid Unicode: %r", child)
                except OSError:
                    tree.failed.append(child)
        return tree

    def _save_folders(self, conn, folder, tree: Tree, needed: set, existing: dict) -> dict[str, int]:
        ids: dict[str, int] = {}
        # Parents sort before their children by depth.
        for path in sorted(needed, key=lambda item: (item != "", item.count("/"), item)):
            title = path.rpartition("/")[2] or folder["name"]
            parent = ids[parent_of(path)] if path else None
            mtime = tree.folders[path].mtime_ns
            row = existing.get(path)
            if row and row["is_dir"] and row["mtime_ns"] == mtime:
                ids[path] = row["id"]
                continue
            ids[path] = conn.execute(
                """INSERT INTO media_file (folder_id, parent_id, path, is_dir, title, mtime_ns)
                   VALUES (?, ?, ?, 1, ?, ?)
                   ON CONFLICT (folder_id, path) DO UPDATE SET
                       parent_id = excluded.parent_id, is_dir = 1, title = excluded.title,
                       mtime_ns = excluded.mtime_ns, present = 1
                   RETURNING id""",
                (folder["id"], parent, path, title, mtime),
            ).fetchone()[0]
        return ids

    def _save_song(self, conn, folder_id, folder_ids, path, stat, tags: Tags) -> None:
        apply_path_defaults(tags, path)
        size, mtime = stat
        conn.execute(
            """INSERT INTO media_file (
                   folder_id, parent_id, path, is_dir, title, artist, album, album_artist, track,
                   disc, year, genre, duration, bit_rate, size, mtime_ns, suffix, has_art)
               VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (folder_id, path) DO UPDATE SET
                   parent_id = excluded.parent_id, is_dir = 0, is_album = 0, cover = NULL,
                   title = excluded.title, artist = excluded.artist, album = excluded.album,
                   album_artist = excluded.album_artist, track = excluded.track,
                   disc = excluded.disc, year = excluded.year, genre = excluded.genre,
                   duration = excluded.duration, bit_rate = excluded.bit_rate,
                   size = excluded.size, mtime_ns = excluded.mtime_ns, suffix = excluded.suffix,
                   has_art = excluded.has_art, present = 1""",
            (folder_id, folder_ids[parent_of(path)], path, tags.title, tags.artist, tags.album,
             tags.album_artist, tags.track, tags.disc, tags.year, tags.genre, tags.duration,
             tags.bit_rate, size, mtime, path.rpartition(".")[2].lower(), tags.has_art),
        )


def parent_of(path: str) -> str:
    return path.rpartition("/")[0]


def is_unknown(path: str, failed: list[str]) -> bool:
    """True when an unreadable path hides whether this one still exists."""
    return any(
        path == item or path.startswith(item + "/") or item.startswith(path + "/")
        for item in failed
    )


def apply_path_defaults(tags: Tags, path: str) -> None:
    """Fills missing tags from an Artist/Album/01 - Title.ext layout."""
    parts = path.split("/")
    if not tags.title:
        stem = parts[-1].rpartition(".")[0]
        match = re.match(r"(\d{1,3})(?:\s*[-._]\s*|\s+)(?=\S)(.+)", stem)
        if match:
            tags.title = match.group(2)
            tags.track = tags.track or int(match.group(1)) or None
        else:
            tags.title = stem
    if not tags.album and len(parts) > 1:
        tags.album = parts[-2]
    if not tags.artist and len(parts) > 2:
        tags.artist = parts[-3]
    tags.album_artist = tags.album_artist or tags.artist


def choose_cover(images: list[str]) -> str | None:
    lowered = {name.lower(): name for name in images}
    preferred = next((lowered[name] for name in COVER_NAMES if name in lowered), None)
    return preferred or (images[0] if images else None)


def update_folder_details(conn, folder_id: int, tree: Tree) -> None:
    """Gives each album folder the details of its first song, and a cover."""
    songs = conn.execute(
        """SELECT parent_id, path, artist, album, album_artist, year, genre, has_art
           FROM media_file WHERE folder_id = ? AND is_dir = 0 AND present = 1
           ORDER BY parent_id, ifnull(disc, 1), track IS NULL, track, path""", (folder_id,))
    albums = {parent: list(items) for parent, items in groupby(songs, lambda row: row["parent_id"])}
    updates = []
    for row in conn.execute(
        """SELECT id, path, is_album, artist, album, album_artist, year, genre, cover
           FROM media_file WHERE folder_id = ? AND is_dir = 1 AND present = 1""", (folder_id,)):
        path = row["path"]
        if path not in tree.folders:
            continue  # Could not be read this time: keep what is known.
        prefix = f"{path}/" if path else ""
        items = albums.get(row["id"], [])
        image = choose_cover(tree.folders[path].images)
        cover = prefix + image if image else next((s["path"] for s in items if s["has_art"]), None)
        if items and path:
            first = items[0]
            values = (1, first["album_artist"], first["album"], first["album_artist"],
                      first["year"], first["genre"], cover)
        else:
            values = (0, None, None, None, None, None, cover)
        if tuple(row)[2:] != values:
            updates.append((*values, row["id"]))
    conn.executemany(
        """UPDATE media_file SET is_album = ?, artist = ?, album = ?, album_artist = ?,
               year = ?, genre = ?, cover = ? WHERE id = ?""", updates)


def rebuild_albums(conn) -> None:
    """Derives albums and artists from the songs, keeping existing IDs."""
    conn.execute(
        """INSERT INTO artist (name)
           SELECT DISTINCT album_artist FROM media_file
           WHERE is_dir = 0 AND present = 1 AND album_artist IS NOT NULL
           ON CONFLICT (name) DO NOTHING""")
    conn.execute(
        """INSERT INTO album (name, artist)
           SELECT DISTINCT album, album_artist FROM media_file
           WHERE is_dir = 0 AND present = 1 AND album IS NOT NULL AND album_artist IS NOT NULL
           ON CONFLICT (name, artist) DO NOTHING""")
    conn.execute(
        """UPDATE media_file SET album_id = (
               SELECT id FROM album
               WHERE album.name = media_file.album AND album.artist = media_file.album_artist)
           WHERE is_dir = 0""")
    conn.execute("UPDATE album SET present = 0, song_count = 0, duration = 0, cover_dir_id = NULL")
    conn.execute(
        """UPDATE album SET present = 1, song_count = s.songs, duration = s.duration,
               year = s.year, genre = s.genre, created = s.created, cover_dir_id = s.cover_dir_id
           FROM (SELECT m.album_id, count(*) AS songs, ifnull(sum(m.duration), 0) AS duration,
                        max(m.year) AS year, min(m.genre) AS genre, min(m.mtime_ns) AS created,
                        min(CASE WHEN p.cover IS NOT NULL THEN p.id END) AS cover_dir_id
                 FROM media_file m JOIN media_file p ON p.id = m.parent_id
                 WHERE m.is_dir = 0 AND m.present = 1 AND m.album_id IS NOT NULL
                 GROUP BY m.album_id) AS s
           WHERE album.id = s.album_id""")
    conn.execute(
        """UPDATE artist SET
               album_count = (SELECT count(*) FROM album
                              WHERE album.artist = artist.name AND album.present = 1),
               present = EXISTS (SELECT 1 FROM album
                                 WHERE album.artist = artist.name AND album.present = 1)""")


@contextmanager
def process_lock(path: Path):
    """Prevents the server and the command line from scanning together."""
    with open(path, "a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ScanError("Another process is already scanning this library") from error
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
