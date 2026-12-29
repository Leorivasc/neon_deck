"""What each user stores: favorites, ratings, plays, queue, and playlists."""

import threading
import time

from .db import transaction
from .library import ITEM_COLUMNS, Library, iso_date, parse_id, parse_item
from .response import ApiError

NOW_PLAYING_SECONDS = 3600


class NowPlaying:
    """What is being heard. Kept only in memory."""

    def __init__(self):
        self._lock = threading.Lock()
        self._entries: dict[tuple[int, str], tuple[str, int, float]] = {}

    def set(self, user, client: str, media_id: int) -> None:
        now = time.monotonic()
        with self._lock:
            # Also drops the old ones, so invented client names cannot pile up.
            recent = [(key, value) for key, value in self._entries.items()
                      if now - value[2] < NOW_PLAYING_SECONDS]
            self._entries = dict(recent[-200:])
            self._entries.pop((user["id"], client), None)
            self._entries[user["id"], client] = (user["name"], media_id, now)

    def list(self, library: Library) -> dict:
        now = time.monotonic()
        with self._lock:
            entries = [(key[1], *value) for key, value in self._entries.items()]
        result = []
        for number, (client, name, media_id, moment) in enumerate(entries):
            if now - moment < NOW_PLAYING_SECONDS and (songs := library.media([media_id])):
                result.append({**songs[0], "username": name, "minutesAgo": int((now - moment) // 60),
                               "playerId": number, "playerName": client})
        return {"nowPlaying": {"entry": result}}


def _items(library: Library, values: list[str]) -> list[tuple[str, int]]:
    """Checks that the user can see every item. Returns their columns and numbers."""
    result = []
    for value in values:
        prefix, number = parse_item(value)
        find = {"": library.media, "al-": library.albums, "ar-": library.artists}[prefix]
        if not find([number]):
            raise ApiError(ApiError.NOT_FOUND, f"Not found: {value}")
        result.append((ITEM_COLUMNS[prefix], number))
    return result


def star(library: Library, lists: dict[str, list[str]], add: bool) -> dict:
    # Older apps send plain numbers in albumId and artistId.
    values = list(lists.get("id", []))
    for name, prefix in (("albumId", "al-"), ("artistId", "ar-")):
        values += [prefix + value.removeprefix(prefix) for value in lists.get(name, [])]
    if not values:
        raise ApiError(ApiError.MISSING_PARAMETER, "Required parameter is missing: id")
    items = _items(library, values)
    with transaction(library.conn) as conn:
        now = time.time_ns()
        for column, number in items:
            if add:  # An item that is already a favorite keeps its date.
                conn.execute(
                    f"""INSERT INTO user_item (user_id, {column}, starred) VALUES (?, ?, ?)
                        ON CONFLICT (user_id, {column}) DO UPDATE SET
                            starred = ifnull(starred, excluded.starred)""",
                    (library.user_id, number, now))
            else:
                conn.execute(f"UPDATE user_item SET starred = NULL WHERE user_id = ? AND {column} = ?",
                             (library.user_id, number))
    return {}


def set_rating(library: Library, value: str, rating: str) -> dict:
    if rating not in ("0", "1", "2", "3", "4", "5"):
        raise ApiError(ApiError.GENERIC, "The rating must be from 0 to 5.")
    (column, number), = _items(library, [value])
    library.conn.execute(
        f"""INSERT INTO user_item (user_id, {column}, rating) VALUES (?, ?, ?)
            ON CONFLICT (user_id, {column}) DO UPDATE SET rating = excluded.rating""",
        (library.user_id, number, int(rating) or None))
    return {}


def starred(library: Library, by_tags: bool) -> dict:
    def ids(column: str, extra: str = "") -> list[int]:
        return library.ids(
            f"""SELECT s.{column} FROM user_item s {extra} WHERE s.user_id = {library.user_id}
                AND s.starred IS NOT NULL AND s.{column} IS NOT NULL ORDER BY s.starred DESC, s.id""")

    songs = library.media(ids("media_id", "JOIN media_file m ON m.id = s.media_id AND m.is_dir = 0"))
    if by_tags:
        return {"starred2": {"artist": library.artists(ids("artist_id")),
                             "album": library.albums(ids("album_id")), "song": songs}}
    folder = "JOIN media_file m ON m.id = s.media_id AND m.is_dir = 1 AND m.is_album = {}"
    artists = library.media(ids("media_id", folder.format(0)))
    return {"starred": {
        "artist": [{"id": item["id"], "name": item["title"], "starred": item["starred"]}
                   for item in artists],
        "album": library.media(ids("media_id", folder.format(1))), "song": songs}}


def scrobble(library: Library, user, client: str, playing: NowPlaying,
             lists: dict[str, list[str]], submission: bool) -> dict:
    ids = [parse_id(value, "Song") for value in lists["id"]]
    for media_id in ids:
        library.media_row(media_id, False)
    if not submission:
        playing.set(user, client, ids[-1])
        return {}
    now = time.time_ns()
    times = lists.get("time", [])
    with transaction(library.conn) as conn:
        for number, media_id in enumerate(ids):
            # Apps send the plays made offline later, with their time in milliseconds.
            text = times[number] if number < len(times) else ""
            valid = text.isascii() and text.isdecimal() and len(text) <= 13
            moment = min(int(text) * 1_000_000, now) if valid else now
            conn.execute(
                """INSERT INTO user_item (user_id, media_id, play_count, last_played)
                   VALUES (?, ?, 1, ?)
                   ON CONFLICT (user_id, media_id) DO UPDATE SET play_count = play_count + 1,
                       last_played = max(ifnull(last_played, 0), excluded.last_played)""",
                (library.user_id, media_id, moment))
    return {}


# Play queue

def save_queue(library: Library, client: str, ids: list[str], current: str | None,
               position: int) -> dict:
    songs = _songs(library, ids)
    selected = parse_id(current, "Song") if current else None
    with transaction(library.conn) as conn:
        conn.execute("DELETE FROM play_queue WHERE user_id = ?", (library.user_id,))
        if songs:
            conn.execute("INSERT INTO play_queue VALUES (?, ?, ?, ?, ?)",
                         (library.user_id, selected if selected in songs else None,
                          max(0, position), time.time_ns(), client[:200]))
            conn.executemany("INSERT INTO play_queue_entry VALUES (?, ?, ?)", [
                (library.user_id, number, song) for number, song in enumerate(songs)])
    return {}


def queue(library: Library, user_name: str) -> dict:
    row = library.conn.execute(
        "SELECT * FROM play_queue WHERE user_id = ?", (library.user_id,)).fetchone()
    if not row:
        return {}
    songs = library.media(library.ids(
        "SELECT media_id FROM play_queue_entry WHERE user_id = ? ORDER BY position", library.user_id))
    current = str(row["current_id"])
    return {"playQueue": {
        "current": current if any(song["id"] == current for song in songs) else None,
        "position": row["position_ms"], "username": user_name, "changed": iso_date(row["changed"]),
        "changedBy": row["changed_by"], "entry": songs}}


# Playlists

def create_playlist(library: Library, name: str | None, playlist_id: str | None,
                    song_ids: list[str]) -> dict:
    """With an ID, replaces the songs of that playlist, as the API defines."""
    if not name and not playlist_id:
        raise ApiError(ApiError.MISSING_PARAMETER, "Required parameter is missing: name")
    songs = _songs(library, song_ids)
    with transaction(library.conn) as conn:
        now = time.time_ns()
        if playlist_id:
            number = _own_playlist(library, playlist_id)
            conn.execute("UPDATE playlist SET name = ifnull(?, name), changed = ? WHERE id = ?",
                         (name or None, now, number))
            conn.execute("DELETE FROM playlist_entry WHERE playlist_id = ?", (number,))
        else:
            number = conn.execute(
                "INSERT INTO playlist (user_id, name, created, changed) VALUES (?, ?, ?, ?)",
                (library.user_id, name, now, now)).lastrowid
        _append(conn, number, songs)
    return library.playlist(number)


def update_playlist(library: Library, playlist_id: str, name: str | None, comment: str | None,
                    public: str | None, add: list[str], remove: list[str]) -> dict:
    songs = _songs(library, add)
    indexes = {parse_id(value) for value in remove}
    with transaction(library.conn) as conn:
        number = _own_playlist(library, playlist_id)
        if indexes:
            # The app counts only the songs that it received.
            positions = library.ids(
                f"""SELECT e.position FROM playlist_entry e JOIN media_file m ON m.id = e.media_id
                    WHERE e.playlist_id = ? AND {library.visible} ORDER BY e.position""", number)
            conn.executemany(
                "DELETE FROM playlist_entry WHERE playlist_id = ? AND position = ?",
                [(number, positions[index]) for index in indexes if index < len(positions)])
        _append(conn, number, songs)
        conn.execute(
            """UPDATE playlist SET name = ifnull(?, name), comment = ifnull(?, comment),
                   public = ifnull(?, public), changed = ? WHERE id = ?""",
            (name or None, comment, None if public is None else public.lower() == "true",
             time.time_ns(), number))
    return {}


def delete_playlist(library: Library, playlist_id: str) -> dict:
    with transaction(library.conn) as conn:
        conn.execute("DELETE FROM playlist WHERE id = ?", (_own_playlist(library, playlist_id),))
    return {}


def _own_playlist(library: Library, value: str) -> int:
    row = library.playlist_row(parse_id(value, "Playlist"))
    if row["user_id"] != library.user_id:
        raise ApiError(ApiError.NOT_AUTHORIZED, "Only its owner can change this playlist.")
    return row["id"]


def _append(conn, playlist_id: int, songs: list[int]) -> None:
    start = conn.execute("SELECT ifnull(max(position) + 1, 0) FROM playlist_entry WHERE playlist_id = ?",
                         (playlist_id,)).fetchone()[0]
    conn.executemany("INSERT INTO playlist_entry VALUES (?, ?, ?)", [
        (playlist_id, start + number, song) for number, song in enumerate(songs)])


def _songs(library: Library, values: list[str]) -> list[int]:
    ids = [parse_id(value, "Song") for value in values]
    found = {int(item["id"]) for item in library.media(list(set(ids))) if not item["isDir"]}
    if missing := set(ids) - found:
        raise ApiError(ApiError.NOT_FOUND, f"Song not found: {min(missing)}")
    return ids
