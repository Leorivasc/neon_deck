"""Library queries, returned in the shape of the Subsonic API."""

import re
import unicodedata
from datetime import datetime, timezone

from .db import get_setting
from .response import ApiError
from .tags import MIME_TYPES

IGNORED_ARTICLES = "The El La Los Las Le Les"
INDEXES = {letter: letter for letter in "ABCDEFGHIJKLMNOPQRSTUVW"} | dict.fromkeys("XYZ", "X-Z")

MAX_LIST = 500  # Limit of the API for lists of albums and random songs.
# Album and artist IDs carry a prefix, because songs and folders use plain numbers.
ALBUM, ARTIST = "al-", "ar-"
ITEM_COLUMNS = {"": "media_id", ALBUM: "album_id", ARTIST: "artist_id"}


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


def parse_item(value: str) -> tuple[str, int]:
    """Splits any ID into its prefix and number."""
    prefix = value[:3] if value[:3] in (ALBUM, ARTIST) else ""
    return prefix, parse_id(value[len(prefix):])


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


def search_terms(text: str) -> str | None:
    """Converts what a person typed to an FTS5 query. None matches everything."""
    words = re.findall(r"\w+", text)
    if not words:
        if text.strip(" \"'*"):
            raise ValueError("Nothing to search for")
        return None  # Some apps send "" or * to copy the whole library.
    return " ".join(f'"{word}"*' for word in words)


class Library:
    """The library as one user sees it.

    `folders` is always the text from auth.allowed_folders(): a list of integers.
    `converted` holds the file types that are sent as MP3.
    """

    def __init__(self, conn, folders: str, user_id: int = 0, converted: frozenset = frozenset()):
        self.conn = conn
        self.folders = folders
        self.user_id = int(user_id)
        self.converted = converted
        self.child_query = f"""
            SELECT m.*, p.path AS parent_path, p.cover AS parent_cover, a.id AS artist_id,
                   s.starred, s.rating, s.play_count
            FROM media_file m
            LEFT JOIN media_file p ON p.id = m.parent_id
            LEFT JOIN artist a ON a.name = m.artist AND a.present = 1
            LEFT JOIN user_item s ON s.media_id = m.id AND s.user_id = {self.user_id}
        """
        # The "+" keeps SQLite from using the index on folders, which hardly filters anything.
        self.visible = f"m.present = 1 AND +m.folder_id IN ({folders})"

    def inside(self, folder_id: int | None) -> "Library":
        """Limits the library to one music folder. An unknown one means all."""
        if folder_id is None or str(folder_id) not in self.folders.split(","):
            return self
        return Library(self.conn, str(folder_id), self.user_id, self.converted)

    def rows(self, query: str, *values) -> list:
        return self.conn.execute(query, values).fetchall()

    def ids(self, query: str, *values) -> list[int]:
        return [row[0] for row in self.conn.execute(query, values)]

    # Songs and folders

    def child(self, row) -> dict:
        """Converts a child_query row to a Subsonic Child."""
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
            "starred": _date(row["starred"]),
            "userRating": row["rating"] or None,
        }
        if not row["is_dir"]:
            converted = row["suffix"] in self.converted
            result |= {
                "track": row["track"],
                "discNumber": row["disc"],
                "size": row["size"],
                "contentType": MIME_TYPES.get(row["suffix"], "application/octet-stream"),
                "suffix": row["suffix"],
                "transcodedContentType": "audio/mpeg" if converted else None,
                "transcodedSuffix": "mp3" if converted else None,
                "duration": row["duration"],
                "bitRate": row["bit_rate"],
                "path": row["path"],
                "isVideo": False,
                "playCount": row["play_count"] or 0,
                "albumId": f"{ALBUM}{row['album_id']}" if row["album_id"] else None,
                "artistId": f"{ARTIST}{row['artist_id']}" if row["artist_id"] else None,
                "type": "music",
            }
        return result

    def media(self, ids: list[int]) -> list[dict]:
        """Songs or folders in the order of `ids`, without the ones that are not visible."""
        rows = self.rows(self.child_query + f"WHERE m.id IN ({_numbers(ids)}) AND {self.visible}")
        found = {row["id"]: self.child(row) for row in rows}
        return [found[item] for item in ids if item in found]

    def media_row(self, media_id: int, is_dir: bool):
        rows = self.rows(
            self.child_query + f"WHERE m.id = ? AND m.is_dir = ? AND {self.visible}",
            media_id, is_dir)
        if not rows:
            raise ApiError(ApiError.NOT_FOUND, "Directory not found." if is_dir else "Song not found.")
        return rows[0]

    def song(self, media_id: int) -> dict:
        return {"song": self.child(self.media_row(media_id, False))}

    def _children(self, parent_id: int) -> list:
        return sorted(
            self.rows(self.child_query + "WHERE m.parent_id = ? AND m.present = 1", parent_id),
            key=child_order)

    def music_folders(self) -> dict:
        rows = self.rows(f"SELECT id, name FROM music_folder WHERE id IN ({self.folders}) ORDER BY id")
        return {"musicFolders": {"musicFolder": [dict(row) for row in rows]}}

    def indexes(self, if_modified_since: int) -> dict:
        last_modified = max(
            int(get_setting(self.conn, key, "0")) for key in ("last_scan", "library_changed"))
        if if_modified_since and last_modified <= if_modified_since:
            return {}
        artists, songs = [], []
        for root in self.ids(f"SELECT m.id FROM media_file m WHERE m.parent_id IS NULL AND {self.visible} "
                             "ORDER BY m.folder_id"):
            for row in self._children(root):
                if row["is_dir"]:
                    artists.append({"id": str(row["id"]), "name": row["title"],
                                    "starred": _date(row["starred"])})
                else:
                    songs.append(self.child(row))
        return {"indexes": {
            "lastModified": last_modified, "ignoredArticles": IGNORED_ARTICLES,
            "index": _alphabet(artists), "child": songs,
        }}

    def directory(self, media_id: int) -> dict:
        row = self.media_row(media_id, True)
        return {"directory": {
            "id": str(row["id"]),
            "parent": str(row["parent_id"]) if row["parent_path"] else None,
            "name": row["title"],
            "starred": _date(row["starred"]),
            "userRating": row["rating"] or None,
            "child": [self.child(item) for item in self._children(media_id)],
        }}

    # Artists and albums, from tags. The totals count only what the user can see.

    def albums(self, ids: list[int]) -> list[dict]:
        rows = self.rows(f"""
            SELECT a.*, r.id AS artist_id, s.starred, count(m.id) AS songs,
                   ifnull(sum(m.duration), 0) AS seconds, ifnull(sum(u.play_count), 0) AS plays
            FROM album a
            JOIN media_file m ON m.album_id = a.id AND {self.visible}
            LEFT JOIN artist r ON r.name = a.artist AND r.present = 1
            LEFT JOIN user_item s ON s.album_id = a.id AND s.user_id = {self.user_id}
            LEFT JOIN user_item u ON u.media_id = m.id AND u.user_id = {self.user_id}
            WHERE a.id IN ({_numbers(ids)}) GROUP BY a.id""")
        found = {row["id"]: {
            "id": f"{ALBUM}{row['id']}", "name": row["name"], "artist": row["artist"],
            "artistId": f"{ARTIST}{row['artist_id']}" if row["artist_id"] else None,
            "coverArt": f"{ALBUM}{row['id']}" if row["cover_dir_id"] else None,
            "songCount": row["songs"], "duration": row["seconds"], "playCount": row["plays"],
            "created": iso_date(row["created"]), "starred": _date(row["starred"]),
            "year": row["year"], "genre": row["genre"],
        } for row in rows}
        return [found[item] for item in ids if item in found]

    def artists(self, ids: list[int] | None = None) -> list[dict]:
        """The artists in the order of `ids`, or all of them."""
        chosen = "" if ids is None else f"WHERE r.id IN ({_numbers(ids)})"
        rows = self.rows(f"""
            SELECT r.id, r.name, s.starred, count(DISTINCT a.id) AS albums
            FROM artist r
            JOIN album a ON a.artist = r.name
            JOIN media_file m ON m.album_id = a.id AND {self.visible}
            LEFT JOIN user_item s ON s.artist_id = r.id AND s.user_id = {self.user_id}
            {chosen} GROUP BY r.id""")
        found = {row["id"]: {
            "id": f"{ARTIST}{row['id']}", "name": row["name"], "coverArt": f"{ARTIST}{row['id']}",
            "albumCount": row["albums"], "starred": _date(row["starred"]),
        } for row in rows}
        return list(found.values()) if ids is None else [found[i] for i in ids if i in found]

    def artist_index(self) -> dict:
        return {"artists": {
            "ignoredArticles": IGNORED_ARTICLES, "index": _alphabet(self.artists())}}

    def artist(self, artist_id: int) -> dict:
        found = self.artists([artist_id])
        if not found:
            raise ApiError(ApiError.NOT_FOUND, "Artist not found.")
        albums = self.albums(self.ids(
            """SELECT a.id FROM album a JOIN artist r ON r.name = a.artist WHERE r.id = ?
               ORDER BY a.year IS NULL, a.year, a.name COLLATE NOCASE""", artist_id))
        return {"artist": {**found[0], "album": albums}}

    def album(self, album_id: int) -> dict:
        found = self.albums([album_id])
        if not found:
            raise ApiError(ApiError.NOT_FOUND, "Album not found.")
        songs = sorted(self.rows(
            self.child_query + f"WHERE m.album_id = ? AND {self.visible}", album_id),
            key=child_order)
        return {"album": {**found[0], "song": [self.child(row) for row in songs]}}

    def genres(self) -> dict:
        rows = self.rows(f"""
            SELECT m.genre, count(*) AS songs, count(DISTINCT m.album_id) AS albums
            FROM media_file m WHERE m.is_dir = 0 AND m.genre <> '' AND {self.visible}
            GROUP BY m.genre ORDER BY m.genre COLLATE NOCASE""")
        return {"genres": {"genre": [
            {"songCount": row["songs"], "albumCount": row["albums"], "value": row["genre"]}
            for row in rows]}}

    # Lists

    def album_ids(self, kind: str, size: int, offset: int, by_tags: bool, first_year: int = 0,
                  last_year: int = 0, genre: str = "") -> list[int]:
        """Albums from tags, or album folders, for getAlbumList2 and getAlbumList."""
        if by_tags:
            name, created, item, plays = "a.name", "a.created", "album_id", "album_id"
            source = "album a"
            where = f"EXISTS (SELECT 1 FROM media_file m WHERE m.album_id = a.id AND {self.visible})"
        else:
            name, created, item, plays = "a.title", "a.mtime_ns", "media_id", "parent_id"
            source = "media_file a"
            where = f"a.is_album = 1 AND a.present = 1 AND a.folder_id IN ({self.folders})"
        marks = (f" JOIN user_item s ON s.{item} = a.id AND s.user_id = {self.user_id}")
        played = f""" JOIN (
            SELECT m.{plays} AS id, sum(u.play_count) AS plays, max(u.last_played) AS last
            FROM user_item u JOIN media_file m ON m.id = u.media_id
            WHERE u.user_id = {self.user_id} AND u.play_count > 0 GROUP BY 1) t ON t.id = a.id"""
        values: list = []
        if kind == "random":
            order = "random()"
        elif kind == "newest":
            order = f"{created} DESC"
        elif kind == "alphabeticalByName":
            order = f"{name} COLLATE NOCASE"
        elif kind == "alphabeticalByArtist":
            order = f"a.artist COLLATE NOCASE, {name} COLLATE NOCASE"
        elif kind == "starred":
            source, order = source + marks, "s.starred DESC"
            where += " AND s.starred IS NOT NULL"
        elif kind == "highest":
            source, order = source + marks, "s.rating DESC"
            where += " AND s.rating > 0"
        elif kind == "frequent":
            source, order = source + played, "t.plays DESC"
        elif kind == "recent":
            source, order = source + played, "t.last DESC"
        elif kind == "byYear":
            order = "a.year" if first_year <= last_year else "a.year DESC"
            where += " AND a.year BETWEEN ? AND ?"
            values += sorted((first_year, last_year))
        elif kind == "byGenre":
            order = f"{name} COLLATE NOCASE"
            where += " AND a.genre = ? COLLATE NOCASE"
            values.append(genre)
        else:
            raise ApiError(ApiError.GENERIC, "Unknown list type.")
        return self.ids(f"SELECT a.id FROM {source} WHERE {where} ORDER BY {order}, a.id "
                        "LIMIT ? OFFSET ?", *values, size, offset)

    def album_list(self, by_tags: bool, **options) -> dict:
        ids = self.album_ids(by_tags=by_tags, **options)
        if by_tags:
            return {"albumList2": {"album": self.albums(ids)}}
        return {"albumList": {"album": self.media(ids)}}

    def random_songs(self, size: int, genre: str | None, first_year: int | None,
                     last_year: int | None) -> dict:
        where, values = f"m.is_dir = 0 AND {self.visible}", []
        for condition, value in (("m.genre = ? COLLATE NOCASE", genre), ("m.year >= ?", first_year),
                                 ("m.year <= ?", last_year)):
            if value is not None:
                where += f" AND {condition}"
                values.append(value)
        ids = self.ids(f"SELECT m.id FROM media_file m WHERE {where} ORDER BY random() LIMIT ?",
                       *values, size)
        return {"randomSongs": {"song": self.media(ids)}}

    def songs_by_genre(self, genre: str, count: int, offset: int) -> dict:
        ids = self.ids(f"""SELECT m.id FROM media_file m
            WHERE m.is_dir = 0 AND m.genre = ? COLLATE NOCASE AND {self.visible}
            ORDER BY m.id LIMIT ? OFFSET ?""", genre, count, offset)
        return {"songsByGenre": {"song": self.media(ids)}}

    def top_songs(self, artist: str, count: int) -> dict:
        """The songs by this artist that the user has played the most."""
        ids = self.ids(f"""SELECT m.id FROM media_file m
            JOIN user_item u ON u.media_id = m.id AND u.user_id = {self.user_id}
            WHERE m.artist = ? COLLATE NOCASE AND u.play_count > 0 AND {self.visible}
            ORDER BY u.play_count DESC, m.id LIMIT ?""", artist, count)
        return {"topSongs": {"song": self.media(ids)}}

    # Search

    def search(self, text: str, by_tags: bool, pages: dict[str, tuple[int, int]]) -> dict:
        """`pages` gives the count and offset of each kind of result."""
        try:
            terms = search_terms(text)
        except ValueError:
            terms, pages = None, dict.fromkeys(pages, (0, 0))

        def find(table: str, alias: str, source: str, where: str, page: tuple[int, int]) -> list[int]:
            order, values = f"{alias}.id", []
            if terms is not None:
                source += f" JOIN {table} f ON f.rowid = {alias}.id"
                where += f" AND f.{table} MATCH ?"
                order = f"f.rank, {alias}.id"
                values.append(terms)
            return self.ids(f"SELECT {alias}.id FROM {source} WHERE {where} "
                            f"ORDER BY {order} LIMIT ? OFFSET ?", *values, *page)

        def media(condition: str, page: tuple[int, int]) -> list[int]:
            return find("search_media", "m", "media_file m", f"{condition} AND {self.visible}", page)

        songs = self.media(media("m.is_dir = 0", pages["song"]))
        if not by_tags:
            top = "m.is_dir = 1 AND m.parent_id IN (SELECT id FROM media_file WHERE parent_id IS NULL)"
            artists = [{"id": item["id"], "name": item["title"], "starred": item["starred"]}
                       for item in self.media(media(top, pages["artist"]))]
            albums = self.media(media("m.is_album = 1", pages["album"]))
            return {"searchResult2": {"artist": artists, "album": albums, "song": songs}}
        seen = f"EXISTS (SELECT 1 FROM media_file m WHERE m.album_id = {{}} AND {self.visible})"
        artists = find(
            "search_artist", "r", "artist r", "EXISTS (SELECT 1 FROM album a "
            f"WHERE a.artist = r.name AND {seen.format('a.id')})", pages["artist"])
        albums = find("search_album", "a", "album a", seen.format("a.id"), pages["album"])
        return {"searchResult3": {
            "artist": self.artists(artists), "album": self.albums(albums), "song": songs}}

    # Playlists

    def playlists(self) -> dict:
        rows = self.rows(self._playlist_query() + "WHERE l.user_id = ? OR l.public = 1 GROUP BY l.id "
                         "ORDER BY l.name COLLATE NOCASE, l.id", self.user_id)
        return {"playlists": {"playlist": [_playlist(row) for row in rows]}}

    def playlist_row(self, playlist_id: int):
        rows = self.rows(self._playlist_query() + "WHERE l.id = ? GROUP BY l.id", playlist_id)
        # A private playlist is reported like a missing one, so it stays private.
        if not rows or not (rows[0]["public"] or rows[0]["user_id"] == self.user_id):
            raise ApiError(ApiError.NOT_FOUND, "Playlist not found.")
        return rows[0]

    def playlist(self, playlist_id: int) -> dict:
        row = self.playlist_row(playlist_id)
        entries = self.rows(
            self.child_query + "JOIN playlist_entry e ON e.media_id = m.id "
            f"WHERE e.playlist_id = ? AND {self.visible} ORDER BY e.position", playlist_id)
        return {"playlist": {**_playlist(row), "entry": [self.child(item) for item in entries]}}

    def _playlist_query(self) -> str:
        return f"""
            SELECT l.id, l.name, l.comment, l.public, l.created, l.changed, l.user_id,
                   u.name AS owner, count(m.id) AS songs, ifnull(sum(m.duration), 0) AS duration
            FROM playlist l
            JOIN user u ON u.id = l.user_id
            LEFT JOIN playlist_entry e ON e.playlist_id = l.id
            LEFT JOIN media_file m ON m.id = e.media_id AND {self.visible}
        """


def _playlist(row) -> dict:
    return {
        "id": str(row["id"]), "name": row["name"], "comment": row["comment"],
        "owner": row["owner"], "public": bool(row["public"]), "songCount": row["songs"],
        "duration": row["duration"], "created": iso_date(row["created"]),
        "changed": iso_date(row["changed"]), "coverArt": f"pl-{row['id']}",
    }


def _date(nanoseconds: int | None) -> str | None:
    return iso_date(nanoseconds) if nanoseconds else None


def _numbers(ids: list[int]) -> str:
    return ",".join(str(int(item)) for item in ids)


def _alphabet(artists: list[dict]) -> list[dict]:
    """Groups artists by letter, ignoring articles and accents."""
    groups: dict[str, list] = {}
    for item in artists:
        name = sort_name(item["name"])
        groups.setdefault(INDEXES.get(name[:1].upper(), "#"), []).append((name, item["id"], item))
    return [{"name": letter, "artist": [entry[2] for entry in sorted(groups[letter], key=lambda e: e[:2])]}
            for letter in sorted(groups, key=lambda value: (value == "#", value))]


def radio_stations(conn, relay_url) -> dict:
    """`relay_url` builds the address of a station that the engine forwards."""
    rows = conn.execute("SELECT * FROM radio ORDER BY name COLLATE NOCASE, id")
    return {"internetRadioStations": {"internetRadioStation": [
        {"id": str(row["id"]), "name": row["name"], "streamUrl": relay_url(row["id"]) if row["relayed"] else row["stream_url"],
         "homePageUrl": row["homepage_url"]} for row in rows
    ]}}
