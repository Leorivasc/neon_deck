"""Copies playlists, favorites, and radio stations from another Subsonic-compatible server."""

import hashlib
import json
import re
import secrets
import time
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from http.client import HTTPException
from urllib import error, parse, request

from .db import Database
from .manage import ManageError, check_radio

CLIENT = "NeonsonicImport"
DURATION_TOLERANCE = 3  # Seconds: servers round and estimate differently.


class SourceError(ManageError):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


class _NoRedirects(request.HTTPRedirectHandler):
    """The login must go only to the address that the user wrote."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = parse.urlsplit(newurl)
        raise SourceError(f"The server redirects to {parts.scheme}://{parts.netloc}. "
                          "Use the final address with --url.")


class Source:
    """The server being migrated."""

    def __init__(self, url: str, user: str, password: str):
        url = url.strip().rstrip("/")
        parts = parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise SourceError(f"Not an http(s) address: {url}")
        if parts.query or parts.fragment or parts.username:
            raise SourceError("Write only the address of the server, without user or parameters")
        self.url, self.user, self.password = url, user, password
        self.version = "1.16.1"
        self.use_token = True
        self.opener = request.build_opener(_NoRedirects)

    def connect(self) -> None:
        """Agrees on the API version and on how to send the password."""
        for _ in range(3):
            try:
                self.call("ping")
                return
            except SourceError as problem:
                if problem.code == 30 and self.server_version != self.version:
                    self.version = self.server_version
                    # Tokens exist since API 1.13.
                    self.use_token = int(self.version.split(".")[1]) >= 13
                elif problem.code == 41 and self.use_token:  # For example, LDAP users.
                    self.use_token = False
                else:
                    raise
        raise SourceError("Could not agree on an API version with the server")

    def call(self, name: str, **params) -> dict:
        query = {**params, "u": self.user, "v": self.version, "c": CLIENT, "f": "json"}
        if self.use_token:
            query["s"] = secrets.token_hex(8)
            query["t"] = hashlib.md5(
                (self.password + query["s"]).encode(), usedforsecurity=False).hexdigest()
        else:
            query["p"] = "enc:" + self.password.encode().hex()
        # A form body keeps the login out of the other server's access log.
        call = request.Request(f"{self.url}/rest/{name}.view", parse.urlencode(query).encode())
        try:
            with self.opener.open(call, timeout=60) as response:
                body = json.loads(response.read())["subsonic-response"]
                status = body["status"]
        except error.HTTPError as problem:
            raise SourceError(f"The server answered {name} with error {problem.code}") from problem
        except (OSError, HTTPException) as problem:
            reason = getattr(problem, "reason", problem)
            raise SourceError(f"Cannot connect to {self.url}: {reason}") from problem
        except (ValueError, KeyError, TypeError) as problem:
            raise SourceError(f"{self.url} does not answer as a Subsonic server") from problem
        if status != "ok":
            details = body.get("error") or {}
            version = str(body.get("version"))
            self.server_version = version if re.fullmatch(r"1\.\d{1,3}(\.\d+)?", version) else self.version
            raise SourceError(f"The server refused {name}: {details.get('message') or 'no reason given'}",
                              details.get("code"))
        return body

    def playlists(self) -> list[dict]:
        found = _list(self.call("getPlaylists").get("playlists"), "playlist")
        return [self.call("getPlaylist", id=item["id"])["playlist"] for item in found]

    def radios(self) -> list[dict]:
        return _list(self.call("getInternetRadioStations").get("internetRadioStations"),
                     "internetRadioStation")

    def favorites(self) -> dict:
        return self.call("getStarred2").get("starred2") or {}


class SongMatcher:
    """Finds the local copy of a song described by another server."""

    def __init__(self, conn):
        self.by_path = defaultdict(list)
        self.by_tags = defaultdict(list)
        self.count = 0
        for row in conn.execute(
                """SELECT m.id, m.path, m.artist, m.album, m.title, m.duration, m.size
                   FROM media_file m JOIN music_folder f ON f.id = m.folder_id
                   WHERE m.is_dir = 0 AND m.present = 1 ORDER BY f.enabled DESC, m.id"""):
            self.count += 1
            self.by_path[_path(row["path"])].append(row)
            self.by_tags[_text(row["artist"]), _text(row["title"])].append(row)

    def find(self, song: dict) -> int | None:
        if song.get("path"):
            same_path = self.by_path.get(_path(song["path"]), [])
            if same_path:
                return self._best(song, same_path)["id"]
        if not song.get("title"):
            return None
        same_tags = [row for row in self.by_tags.get(
            (_text(song.get("artist")), _text(song["title"])), []) if _same_length(song, row)]
        album = _text(song.get("album"))
        same_album = [row for row in same_tags if _text(row["album"]) == album]
        if same_album:
            return self._best(song, same_album)["id"]
        # Without the same album, only an unambiguous song is safe.
        return same_tags[0]["id"] if len(same_tags) == 1 else None

    @staticmethod
    def _best(song, rows):
        """Between copies, prefers the same file size and then the same tags."""
        return max(rows, key=lambda row: (
            str(row["size"]) == str(song.get("size")),
            _text(row["title"]) == _text(song.get("title")),
            _text(row["artist"]) == _text(song.get("artist"))))


@dataclass
class PlaylistPlan:
    name: str
    owner: str
    owner_id: int
    public: bool
    comment: str | None
    songs: list[int]
    missing: list[str]
    existing_id: int | None = None
    action: str = "add"  # add | replace | exists | empty


@dataclass
class Plan:
    playlists: list[PlaylistPlan] = field(default_factory=list)
    radios: list[tuple[str, str, str | None]] = field(default_factory=list)
    known_radios: int = 0
    problems: list[str] = field(default_factory=list)
    favorites: list[tuple[str, int]] = field(default_factory=list)  # Column and local ID.
    missing_favorites: list[str] = field(default_factory=list)


def migrate(database: Database, source: Source, target: str, replace: bool = False,
            dry_run: bool = False) -> Plan:
    """Copies everything the user of the other server can see.

    Playlists of other people go to the local user with the same name, or to
    `target` when there is none.
    """
    with database.connect() as conn:
        users = {row["name"].casefold(): row for row in conn.execute("SELECT id, name FROM user")}
    if target.casefold() not in users:
        raise ManageError(f"User not found in this server: {target}. Create it or choose one with --to.")

    source.connect()
    playlists = source.playlists()
    plan = Plan()
    radios, favorites = [], {}
    try:  # Servers without these functions still have playlists.
        radios = source.radios()
    except SourceError as problem:
        plan.problems.append(str(problem))
    try:
        favorites = source.favorites()
    except SourceError as problem:
        plan.problems.append(str(problem))

    # Everything is downloaded before the database is locked.
    with database.connect() if dry_run else database.write() as conn:
        matcher = SongMatcher(conn)
        if (playlists or favorites) and not matcher.count:
            raise ManageError(
                "The library has no songs yet. Add the music folders and scan them first.")
        _plan_playlists(conn, matcher, plan, playlists, users, source.user, target, replace)
        _plan_favorites(conn, matcher, plan, favorites)
        _plan_radios(conn, plan, radios)
        if not dry_run:
            _save(conn, plan, users[target.casefold()]["id"])
    return plan


def _plan_playlists(conn, matcher, plan, playlists, users, source_user, target, replace):
    existing = defaultdict(list)
    for row in conn.execute("SELECT id, user_id, name FROM playlist ORDER BY id"):
        existing[row["user_id"], row["name"]].append(row["id"])

    for playlist in playlists:
        author = str(playlist.get("owner") or source_user)
        local = target if author.casefold() == source_user.casefold() else author
        owner = users.get(local.casefold()) or users[target.casefold()]
        name = str(playlist.get("name") or "Playlist")
        item = PlaylistPlan(name, owner["name"], owner["id"], _is_true(playlist.get("public")),
                            playlist.get("comment") or None, [], [])
        for song in _list(playlist, "entry"):
            if media_id := matcher.find(song):
                item.songs.append(media_id)
            else:
                item.missing.append(song.get("path") or " - ".join(
                    str(song[key]) for key in ("artist", "title") if song.get(key)))
        same_name = existing[owner["id"], name]
        if same_name:  # Playlists that share a name are paired in order.
            item.existing_id = same_name.pop(0)
        if not item.songs:
            item.action = "empty"
        elif item.existing_id:
            item.action = "replace" if replace else "exists"
        plan.playlists.append(item)


def _plan_favorites(conn, matcher, plan, favorites):
    albums = {(_text(row["name"]), _text(row["artist"])): row["id"] for row in conn.execute(
        "SELECT id, name, artist FROM album WHERE present = 1")}
    artists = {_text(row["name"]): row["id"] for row in conn.execute(
        "SELECT id, name FROM artist WHERE present = 1")}
    for kind, column, find in (
        ("song", "media_id", matcher.find),
        ("album", "album_id",
         lambda item: albums.get((_text(item.get("name")), _text(item.get("artist"))))),
        ("artist", "artist_id", lambda item: artists.get(_text(item.get("name")))),
    ):
        for item in _list(favorites, kind):
            if number := find(item):
                plan.favorites.append((column, number))
            else:
                name = item.get("path") or item.get("title") or item.get("name")
                plan.missing_favorites.append(f"{kind} {name}")


def _plan_radios(conn, plan, radios):
    known = {row["stream_url"] for row in conn.execute("SELECT stream_url FROM radio")}
    for radio in radios:
        name, url = str(radio.get("name") or "").strip(), str(radio.get("streamUrl") or "").strip()
        homepage = radio.get("homePageUrl") or radio.get("homepageUrl") or None
        if url in known:
            plan.known_radios += 1
            continue
        try:
            check_radio(name, url, None)
        except (ManageError, ValueError) as problem:
            plan.problems.append(f"Station skipped: {name or url}: {problem}")
            continue
        try:
            check_radio(name, url, homepage)
        except (ManageError, ValueError):
            homepage = None  # Not worth losing the station.
        known.add(url)
        plan.radios.append((name, url, homepage))


def _save(conn, plan, user_id):
    now = time.time_ns()
    # The list comes with the newest first. Existing favorites keep their date.
    for age, (column, number) in enumerate(plan.favorites):
        conn.execute(
            f"""INSERT INTO user_item (user_id, {column}, starred) VALUES (?, ?, ?)
                ON CONFLICT (user_id, {column}) DO UPDATE SET
                    starred = ifnull(starred, excluded.starred)""", (user_id, number, now - age * 10**9))
    for item in plan.playlists:
        if item.action == "add":
            playlist_id = conn.execute(
                """INSERT INTO playlist (user_id, name, comment, public, created, changed)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (item.owner_id, item.name, item.comment, item.public, now, now)).lastrowid
        elif item.action == "replace":
            playlist_id = item.existing_id
            conn.execute("UPDATE playlist SET comment = ?, public = ?, changed = ? WHERE id = ?",
                         (item.comment, item.public, now, playlist_id))
            conn.execute("DELETE FROM playlist_entry WHERE playlist_id = ?", (playlist_id,))
        else:
            continue
        conn.executemany("INSERT INTO playlist_entry VALUES (?, ?, ?)",
                         [(playlist_id, position, song) for position, song in enumerate(item.songs)])
    conn.executemany(
        "INSERT INTO radio (name, stream_url, homepage_url, relayed) VALUES (?, ?, ?, ?)",
        [(name, url, homepage, parse.urlsplit(url).scheme == "http")
         for name, url, homepage in plan.radios])


def report(plan: Plan, dry_run: bool) -> str:
    labels = {"add": "new", "replace": "replaced", "exists": "already here, not changed",
              "empty": "skipped, no songs found"}
    lines = []
    for item in plan.playlists:
        total = len(item.songs) + len(item.missing)
        lines.append(f"{item.name} ({item.owner}): {len(item.songs)} of {total} songs, "
                     f"{labels[item.action]}")
        lines += [f"  not found: {song}" for song in item.missing]
    lines += [f"Station: {name}" for name, _, _ in plan.radios]
    lines += [f"Favorite not found: {name}" for name in plan.missing_favorites]
    lines += plan.problems
    saved = sum(item.action in ("add", "replace") for item in plan.playlists)
    lines.append(f"{'Would import' if dry_run else 'Imported'}: {saved} playlists, "
                 f"{len(plan.favorites)} favorites, and {len(plan.radios)} stations. Already here: "
                 f"{sum(item.action == 'exists' for item in plan.playlists)} playlists and "
                 f"{plan.known_radios} stations.")
    if dry_run:
        lines.append("Nothing was changed.")
    # Names come from another server: keep them from controlling the terminal.
    return "\n".join("".join(c if c.isprintable() else " " for c in line) for line in lines)


def _list(container, key) -> list[dict]:
    """Some servers send a single item without its list."""
    value = container.get(key) if isinstance(container, dict) else None
    return [item for item in (value if isinstance(value, list) else [value])
            if isinstance(item, dict)]


def _is_true(value) -> bool:
    return value is True or str(value).lower() == "true"


def _text(value) -> str:
    return " ".join(unicodedata.normalize("NFC", str(value or "")).casefold().split())


def _path(value) -> str:
    return unicodedata.normalize("NFC", str(value)).replace("\\", "/").strip("/").casefold()


def _same_length(song, row) -> bool:
    try:
        return abs(int(song["duration"]) - row["duration"]) <= DURATION_TOLERANCE
    except (KeyError, TypeError, ValueError):
        return True  # Unknown in one of the servers.
