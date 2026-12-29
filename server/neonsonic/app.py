"""HTTP application: Subsonic API, admin page, radio relay, and the web player's files."""

import asyncio
import logging
import mimetypes
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from urllib.parse import parse_qsl

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import library, media, userdata
from .admin import Admin, scan_interval
from .auth import allowed_folders, authenticate
from .client import ClientInfo, base_url
from .config import Config
from .db import Database, get_setting
from .limiter import LoginLimiter
from .radio_relay import RadioRelay
from .response import ApiError, failed, ok
from .scanner import Scanner
from .transcoder import Transcoder

LOG = logging.getLogger(__name__)
MAX_FORM_BYTES = 512 * 1024
MAX_FORM_FIELDS = 25_000  # A playlist sends one for each song.
FORM_SECONDS = 30

# Only these files are published, never the rest of the deck folder.
DECK_FILES = {
    "/": "index.html", "/index.html": "index.html", "/sw.js": "sw.js",
    "/manifest.webmanifest": "manifest.webmanifest",
    "/dist/app.bundle.js": "dist/app.bundle.js",
    "/dist/app.bundle.min.js": "dist/app.bundle.min.js",
}
DECK_FOLDERS = ("assets", "lib")


@dataclass
class Call:
    user: object
    library: library.Library
    params: dict[str, str]
    lists: dict[str, list[str]]  # Every value of the parameters that can be repeated.
    base_url: str

    def number(self, name: str, default: int | None = None, low: int = 0,
               high: int | None = None) -> int | None:
        """Returns a number inside the limits, or the default when it was not sent."""
        value = self.params.get(name)
        if not value:
            return default
        if not (value.removeprefix("-").isdecimal() and value.isascii() and len(value) <= 18):
            raise ApiError(ApiError.GENERIC, f"Invalid number: {name}")
        number = max(low, int(value))
        return number if high is None else min(high, number)

    def page(self, kind: str) -> tuple[int, int]:
        return self.number(f"{kind}Count", 20), self.number(f"{kind}Offset", 0)

    def item(self, prefix: str = "") -> int:
        """The number in the ID. Artist and album IDs are also accepted without prefix."""
        return library.parse_id(self.params["id"].removeprefix(prefix))


@dataclass
class Endpoint:
    run: Callable[[Call], dict | Response]
    required: tuple[str, ...] = ()


class Api:
    def __init__(self, config: Config, database: Database, scanner: Scanner,
                 covers: media.CoverArt, relay: RadioRelay, limiter: LoginLimiter,
                 transcoder: Transcoder):
        self.config = config
        self.limiter = limiter
        self.database = database
        self.scanner = scanner
        self.transcoder = transcoder
        self.playing = userdata.NowPlaying()
        one = ("id",)
        self.endpoints = {
            # System
            "ping": Endpoint(lambda call: {}),
            "getLicense": Endpoint(lambda call: {"license": {"valid": True}}),
            "getUser": Endpoint(self._user, ("username",)),
            "startScan": Endpoint(self._start_scan),
            "getScanStatus": Endpoint(lambda call: self._scan_status()),
            # Browsing by folder
            "getMusicFolders": Endpoint(lambda call: call.library.music_folders()),
            "getIndexes": Endpoint(
                lambda call: call.library.indexes(call.number("ifModifiedSince", 0))),
            "getMusicDirectory": Endpoint(lambda call: call.library.directory(call.item()), one),
            "getSong": Endpoint(lambda call: call.library.song(call.item()), one),
            # Browsing by tag
            "getArtists": Endpoint(lambda call: call.library.artist_index()),
            "getArtist": Endpoint(lambda call: call.library.artist(call.item("ar-")), one),
            "getAlbum": Endpoint(lambda call: call.library.album(call.item("al-")), one),
            "getGenres": Endpoint(lambda call: call.library.genres()),
            # Many apps ask for these in every view, so an empty answer avoids error messages.
            "getArtistInfo": Endpoint(lambda call: {"artistInfo": {}}, one),
            "getArtistInfo2": Endpoint(lambda call: {"artistInfo2": {}}, one),
            "getAlbumInfo": Endpoint(lambda call: {"albumInfo": {}}, one),
            "getAlbumInfo2": Endpoint(lambda call: {"albumInfo": {}}, one),
            "getSimilarSongs": Endpoint(lambda call: {"similarSongs": {"song": []}}, one),
            "getSimilarSongs2": Endpoint(lambda call: {"similarSongs2": {"song": []}}, one),
            "getLyrics": Endpoint(lambda call: {"lyrics": {}}),
            # Lists and search
            "getAlbumList": Endpoint(lambda call: self._album_list(call, False), ("type",)),
            "getAlbumList2": Endpoint(lambda call: self._album_list(call, True), ("type",)),
            "getRandomSongs": Endpoint(lambda call: call.library.random_songs(
                call.number("size", 10, high=library.MAX_LIST), call.params.get("genre"),
                call.number("fromYear"), call.number("toYear"))),
            "getSongsByGenre": Endpoint(lambda call: call.library.songs_by_genre(
                call.params["genre"], call.number("count", 10, high=library.MAX_LIST),
                call.number("offset", 0)), ("genre",)),
            "getTopSongs": Endpoint(lambda call: call.library.top_songs(
                call.params["artist"], call.number("count", 50, high=library.MAX_LIST)), ("artist",)),
            "search2": Endpoint(lambda call: self._search(call, False)),
            "search3": Endpoint(lambda call: self._search(call, True)),
            # Favorites, ratings, and plays
            "star": Endpoint(lambda call: userdata.star(call.library, call.lists, True)),
            "unstar": Endpoint(lambda call: userdata.star(call.library, call.lists, False)),
            "getStarred": Endpoint(lambda call: userdata.starred(call.library, False)),
            "getStarred2": Endpoint(lambda call: userdata.starred(call.library, True)),
            "setRating": Endpoint(lambda call: userdata.set_rating(
                call.library, call.params["id"], call.params["rating"]), ("id", "rating")),
            "scrobble": Endpoint(lambda call: userdata.scrobble(
                call.library, call.user, call.params["c"], self.playing, call.lists,
                call.params.get("submission", "true").lower() != "false"), one),
            "getNowPlaying": Endpoint(lambda call: self.playing.list(call.library)),
            "getPlayQueue": Endpoint(lambda call: userdata.queue(call.library, call.user["name"])),
            "savePlayQueue": Endpoint(lambda call: userdata.save_queue(
                call.library, call.params["c"], call.lists.get("id", []),
                call.params.get("current"), call.number("position", 0))),
            # Playlists
            "getPlaylists": Endpoint(lambda call: call.library.playlists()),
            "getPlaylist": Endpoint(lambda call: call.library.playlist(call.item()), one),
            "createPlaylist": Endpoint(lambda call: userdata.create_playlist(
                call.library, call.params.get("name"), call.params.get("playlistId"),
                call.lists.get("songId", []))),
            "updatePlaylist": Endpoint(lambda call: userdata.update_playlist(
                call.library, call.params["playlistId"], call.params.get("name"),
                call.params.get("comment"), call.params.get("public"),
                call.lists.get("songIdToAdd", []), call.lists.get("songIndexToRemove", [])),
                ("playlistId",)),
            "deletePlaylist": Endpoint(
                lambda call: userdata.delete_playlist(call.library, call.params["id"]), one),
            # Media
            "getInternetRadioStations": Endpoint(lambda call: library.radio_stations(
                call.library.conn, lambda station: relay.url(call.base_url, station, call.user))),
            "stream": Endpoint(
                lambda call: media.stream(call.library, call.params, transcoder), one),
            "download": Endpoint(lambda call: media.download(call.library, call.params), one),
            "getCoverArt": Endpoint(lambda call: covers.respond(call.library, call.params), one),
        }

    async def handle(self, request: Request) -> Response:
        pairs = request.query_params.multi_items()
        params = dict(pairs)
        try:
            if request.method == "POST":
                pairs += await _form(request)
                params = dict(pairs)
            name = request.path_params["name"].removesuffix(".view")
            client = ClientInfo(request, self.config)
            return await run_in_threadpool(
                self._call, name, pairs, client.key, base_url(request, client, self.config))
        except ApiError as error:
            return failed(error, params)
        except Exception:
            LOG.exception("Request failed: %s", request.url.path)
            return failed(ApiError(ApiError.GENERIC, "Internal server error."), params)

    def _call(self, name: str, pairs: list, client: str, base: str) -> Response:
        params = dict(pairs)
        lists: dict[str, list[str]] = {}
        for key, value in pairs:
            lists.setdefault(key, []).append(value)
        with self.database.connect() as conn:
            user = authenticate(conn, params, self.limiter, client)
            endpoint = self.endpoints.get(name)
            if not endpoint:
                raise ApiError(ApiError.GENERIC, "This server does not support this function.")
            for key in endpoint.required:
                if not params.get(key):
                    raise ApiError(
                        ApiError.MISSING_PARAMETER, f"Required parameter is missing: {key}")
            view = library.Library(
                conn, allowed_folders(conn, user), user["id"], self.transcoder.converted)
            call = Call(user, view, params, lists, base)
            call.library = view.inside(call.number("musicFolderId"))
            result = endpoint.run(call)
        return result if isinstance(result, Response) else ok(result, params)

    def _album_list(self, call: Call, by_tags: bool) -> dict:
        kind, genre = call.params["type"], call.params.get("genre", "")
        years = [call.number(name, 0) for name in ("fromYear", "toYear")]
        for wanted, name in (("byYear", "fromYear"), ("byYear", "toYear"), ("byGenre", "genre")):
            if kind == wanted and not call.params.get(name):
                raise ApiError(ApiError.MISSING_PARAMETER, f"Required parameter is missing: {name}")
        return call.library.album_list(
            by_tags, kind=kind, size=call.number("size", 10, high=library.MAX_LIST),
            offset=call.number("offset", 0), first_year=years[0], last_year=years[1], genre=genre)

    def _search(self, call: Call, by_tags: bool) -> dict:
        if "query" not in call.params:  # An empty one is valid.
            raise ApiError(ApiError.MISSING_PARAMETER, "Required parameter is missing: query")
        return call.library.search(call.params["query"], by_tags, {
            kind: call.page(kind) for kind in ("artist", "album", "song")})

    def _user(self, call: Call) -> dict:
        if call.params["username"].casefold() != call.user["name"].casefold():
            raise ApiError(ApiError.NOT_AUTHORIZED, "Users are managed on the admin page.")
        allowed = ("downloadRole", "playlistRole", "streamRole")
        denied = ("adminRole", "settingsRole", "uploadRole", "coverArtRole", "commentRole",
                  "podcastRole", "jukeboxRole", "shareRole", "videoConversionRole")
        return {"user": {
            "username": call.user["name"], "scrobblingEnabled": True,
            **dict.fromkeys(allowed, True), **dict.fromkeys(denied, False),
            "folder": [int(item) for item in call.library.folders.split(",") if item]}}

    def _start_scan(self, call: Call) -> dict:
        self.scanner.start()
        return self._scan_status()

    def _scan_status(self) -> dict:
        return {"scanStatus": {"scanning": self.scanner.scanning, "count": self.scanner.count}}


async def _form(request: Request) -> list[tuple[str, str]]:
    kind = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if kind != "application/x-www-form-urlencoded":
        return []
    body = bytearray()
    try:
        async with asyncio.timeout(FORM_SECONDS):
            async for chunk in request.stream():
                body += chunk
                if len(body) > MAX_FORM_BYTES:
                    raise ApiError(ApiError.GENERIC, "Request too large.")
        return await run_in_threadpool(parse_qsl, body.decode("utf-8", "replace"),
                                       keep_blank_values=True, max_num_fields=MAX_FORM_FIELDS)
    except TimeoutError as error:
        raise ApiError(ApiError.GENERIC, "The request took too long.") from error
    except ValueError as error:
        raise ApiError(ApiError.GENERIC, "Too many parameters.") from error


class SafeHeaders:
    """Adds common headers and logs requests without their query string,
    which carries Subsonic credentials."""

    def __init__(self, app, https_only: bool = False):
        self.app = app
        self.headers = [(b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"no-referrer"),
                        (b"x-frame-options", b"SAMEORIGIN")]
        if https_only:
            self.headers.append((b"strict-transport-security", b"max-age=15552000"))

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message["headers"] = [*message["headers"], *self.headers]
                LOG.debug("%s %s %s", scope["method"], scope["path"], message["status"])
            await send(message)

        await self.app(scope, receive, send_with_headers)


def deck_routes(config: Config) -> list:
    # Windows can register other types for these in its registry.
    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("image/svg+xml", ".svg")
    mimetypes.add_type("application/manifest+json", ".webmanifest")

    def file_route(url: str, name: str) -> Route:
        async def endpoint(request: Request) -> Response:
            return FileResponse(config.deck_dir / name, headers={"Cache-Control": "no-cache"})
        return Route(url, endpoint)

    return [file_route(url, name) for url, name in DECK_FILES.items()] + [
        Mount(f"/{name}", StaticFiles(directory=config.deck_dir / name)) for name in DECK_FOLDERS
    ]


async def scan_periodically(database: Database, scanner: Scanner) -> None:
    def due() -> bool:
        with database.connect() as conn:
            hours = scan_interval(conn)
            last = int(get_setting(conn, "last_scan", "0")) / 1000
        # A failed scan does not update last_scan, so attempts count too.
        return hours > 0 and time.time() - max(last, attempt) >= hours * 3600

    attempt = time.time()
    while True:
        await asyncio.sleep(60)
        try:
            if await run_in_threadpool(due):
                attempt = time.time()
                scanner.start()
        except Exception:
            LOG.exception("Scheduled scan failed")


def create_app(config: Config, scan_on_start: bool = True) -> Starlette:
    database = Database(config.db_path)
    scanner = Scanner(database)
    limiter = LoginLimiter()
    relay = RadioRelay(config, database)
    transcoder = Transcoder(config.ffmpeg, config.transcode_bit_rate)
    if transcoder.problem:
        LOG.warning("Formats such as WMA and APE will not be converted: %s", transcoder.problem)
    admin = Admin(config, database, scanner, limiter, transcoder)
    api = Api(config, database, scanner, media.CoverArt(config.data_dir / "covers"), relay,
              limiter, transcoder)

    @asynccontextmanager
    async def lifespan(app):
        if scan_on_start:
            scanner.start()
        schedule = asyncio.create_task(scan_periodically(database, scanner))
        yield
        schedule.cancel()
        await run_in_threadpool(scanner.stop)
        database.close()

    # Any web page may call the API: every request needs credentials that the
    # browser never adds by itself.
    cors = Middleware(
        CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"], allow_headers=["*"],
        expose_headers=["Content-Length", "Content-Range", "Accept-Ranges"],
    )
    routes = [Mount("/rest", routes=[
        Route("/{name}", api.handle, methods=["GET", "POST"]),
    ], middleware=[cors]), *relay.routes(), *admin.routes()]
    if config.serve_deck:
        routes += deck_routes(config)
    # Only with a public address: browsers apply it to every port of the domain.
    headers = Middleware(SafeHeaders, https_only=bool(config.public_url))
    app = Starlette(routes=routes, middleware=[headers], lifespan=lifespan)
    app.state.scanner = scanner
    app.state.database = database
    app.state.transcoder = transcoder
    return app
