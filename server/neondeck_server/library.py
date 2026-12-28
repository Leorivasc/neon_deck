"""Library queries, returned in the shape of the Subsonic API."""

import unicodedata
from datetime import datetime, timezone

from .db import get_setting
from .response import ApiError
from .tags import MIME_TYPES

IGNORED_ARTICLES = "The El La Los Las Le Les"
INDEXES = {letter: letter for letter in "ABCDEFGHIJKLMNOPQRSTUVW"} | dict.fromkeys("XYZ", "X-Z")

CHILD_QUERY = """
    SELECT m.*, p.path AS parent_path, p.cover AS parent_cover, a.id AS artist_id
    FROM media_file m
    LEFT JOIN media_file p ON p.id = m.parent_id
    LEFT JOIN artist a ON a.name = m.artist AND a.present = 1
"""


def parse_id(value: str, kind: str = "Item") -> int:
    if value.isascii() and value.isdecimal() and len(value) <= 18:
        return int(value)
    raise ApiError(ApiError.NOT_FOUND, f"{kind} not found.")


def iso_date(nanoseconds: int) -> str:
    moment = datetime.fromtimestamp(max(0, nanoseconds) // 1_000_000_000, timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def sort_name(name: str) -> str:
    """Moves a leading article to the end and ignores case and accents."""
    for article in IGNORED_ARTICLES.split():
        if name.lower().startswith(article.lower() + " "):
            name = f"{name[len(article) + 1:]}, {article}"
            break
    decomposed = unicodedata.normalize("NFKD", name)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def child(row) -> dict:
    """Converts a CHILD_QUERY row to a Subsonic Child."""
    has_cover = row["cover"] if row["is_dir"] else row["parent_cover"]
    cover_id = row["id"] if row["is_dir"] else row["parent_id"]
    result = {
        "id": str(row["id"]),
        "parent": str(row["parent_id"]) if row["parent_path"] else None,
        "isDir": bool(row["is_dir"]),
        "title": row["title"],
        "album": row["album"],
        "artist": row["artist"],
        "year": row["year"],
        "genre": row["genre"],
        "coverArt": str(cover_id) if has_cover else None,
        "created": iso_date(row["mtime_ns"]),
    }
    if not row["is_dir"]:
        result |= {
            "track": row["track"],
            "discNumber": row["disc"],
            "size": row["size"],
            "contentType": MIME_TYPES.get(row["suffix"], "application/octet-stream"),
            "suffix": row["suffix"],
            "duration": row["duration"],
            "bitRate": row["bit_rate"],
            "path": row["path"],
            "isVideo": False,
            "albumId": str(row["album_id"]) if row["album_id"] else None,
            "artistId": str(row["artist_id"]) if row["artist_id"] else None,
            "type": "music",
        }
    return result


def child_order(row):
    """Folders, then album folders by year, then songs by disc and track."""
    if row["is_dir"]:
        year = row["year"] if row["is_album"] else None
        return (0, row["is_album"], year is None, year or 0, sort_key(row["title"]), row["path"])
    track = row["track"]
    position = (row["disc"] or 1) * 1000 + (track or 0)
    return (1, 0, track is None, position if track else 0, row["path"].casefold(), row["path"])


def sort_key(text: str) -> str:
    return text.casefold()


# `folders` is always the text from auth.allowed_folders(): a list of integers.

def children(conn, parent_id: int) -> list:
    rows = conn.execute(
        CHILD_QUERY + "WHERE m.parent_id = ? AND m.present = 1", (parent_id,)).fetchall()
    return sorted(rows, key=child_order)


def music_folders(conn, folders: str) -> dict:
    rows = conn.execute(f"SELECT id, name FROM music_folder WHERE id IN ({folders}) ORDER BY id")
    return {"musicFolders": {"musicFolder": [dict(row) for row in rows]}}


def indexes(conn, folders: str, folder_id: int | None, if_modified_since: int) -> dict:
    last_modified = max(int(get_setting(conn, key, "0")) for key in ("last_scan", "library_changed"))
    if if_modified_since and last_modified <= if_modified_since:
        return {}
    roots = conn.execute(
        f"""SELECT id, folder_id FROM media_file
            WHERE path = '' AND present = 1 AND folder_id IN ({folders}) ORDER BY folder_id"""
    ).fetchall()
    # An unknown folder means all of them. Neon Deck sends 0 for that.
    selected = [row for row in roots if row["folder_id"] == folder_id] or roots

    groups: dict[str, list] = {}
    songs = []
    for root in selected:
        for item in children(conn, root["id"]):
            if item["is_dir"]:
                name = sort_name(item["title"])
                groups.setdefault(INDEXES.get(name[:1].upper(), "#"), []).append((name, item))
            else:
                songs.append(child(item))
    index = []
    for letter in sorted(groups, key=lambda value: (value == "#", value)):
        items = sorted(groups[letter], key=lambda pair: (pair[0], pair[1]["id"]))
        artists = [{"id": str(item["id"]), "name": item["title"]} for _, item in items]
        index.append({"name": letter, "artist": artists})
    return {"indexes": {
        "lastModified": last_modified, "ignoredArticles": IGNORED_ARTICLES,
        "index": index, "child": songs,
    }}


def directory(conn, folders: str, media_id: int) -> dict:
    row = conn.execute(
        CHILD_QUERY + f"WHERE m.id = ? AND m.is_dir = 1 AND m.present = 1 "
        f"AND m.folder_id IN ({folders})", (media_id,)).fetchone()
    if not row:
        raise ApiError(ApiError.NOT_FOUND, "Directory not found.")
    return {"directory": {
        "id": str(row["id"]),
        "parent": str(row["parent_id"]) if row["parent_path"] else None,
        "name": row["title"],
        "child": [child(item) for item in children(conn, media_id)],
    }}


def song(conn, folders: str, media_id: int):
    row = conn.execute(
        CHILD_QUERY + f"WHERE m.id = ? AND m.is_dir = 0 AND m.present = 1 "
        f"AND m.folder_id IN ({folders})", (media_id,)).fetchone()
    if not row:
        raise ApiError(ApiError.NOT_FOUND, "Song not found.")
    return row


def playlist_query(folders: str) -> str:
    return f"""
    SELECT l.id, l.name, l.comment, l.public, l.created, l.changed, l.user_id,
           u.name AS owner, count(m.id) AS songs, ifnull(sum(m.duration), 0) AS duration
    FROM playlist l
    JOIN user u ON u.id = l.user_id
    LEFT JOIN playlist_entry e ON e.playlist_id = l.id
    LEFT JOIN media_file m ON m.id = e.media_id AND m.present = 1
        AND m.folder_id IN ({folders})
"""


def _playlist(row) -> dict:
    return {
        "id": str(row["id"]), "name": row["name"], "comment": row["comment"],
        "owner": row["owner"], "public": bool(row["public"]), "songCount": row["songs"],
        "duration": row["duration"], "created": iso_date(row["created"]),
        "changed": iso_date(row["changed"]), "coverArt": f"pl-{row['id']}",
    }


def playlists(conn, folders: str, user_id: int) -> dict:
    rows = conn.execute(
        playlist_query(folders) + "WHERE l.user_id = ? OR l.public = 1 GROUP BY l.id "
        "ORDER BY l.name COLLATE NOCASE, l.id", (user_id,))
    return {"playlists": {"playlist": [_playlist(row) for row in rows]}}


def playlist(conn, folders: str, user_id: int, playlist_id: int) -> dict:
    row = conn.execute(
        playlist_query(folders) + "WHERE l.id = ? GROUP BY l.id", (playlist_id,)).fetchone()
    # A private playlist is reported like a missing one, so it stays private.
    if not row or not (row["public"] or row["user_id"] == user_id):
        raise ApiError(ApiError.NOT_FOUND, "Playlist not found.")
    entries = conn.execute(
        CHILD_QUERY + "JOIN playlist_entry e ON e.media_id = m.id "
        f"WHERE e.playlist_id = ? AND m.present = 1 AND m.folder_id IN ({folders}) "
        "ORDER BY e.position", (playlist_id,))
    return {"playlist": {**_playlist(row), "entry": [child(item) for item in entries]}}


def radio_stations(conn, relay_url) -> dict:
    """`relay_url` builds the address of a station that the engine forwards."""
    rows = conn.execute("SELECT * FROM radio ORDER BY name COLLATE NOCASE, id")
    return {"internetRadioStations": {"internetRadioStation": [
        {"id": str(row["id"]), "name": row["name"], "streamUrl": relay_url(row["id"]) if row["relayed"] else row["stream_url"],
         "homePageUrl": row["homepage_url"]} for row in rows
    ]}}
