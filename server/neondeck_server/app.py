"""HTTP application: Subsonic API, admin page, radio relay, and the Neon Deck files."""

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

from . import library, media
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
MAX_FORM_BYTES = 2 * 1024 * 1024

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
    conn: object
    user: object
    folders: str  # Accessible folder IDs, for SQL.
    params: dict
    base_url: str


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
        self.endpoints = {
            "ping": Endpoint(lambda call: {}),
            "getMusicFolders": Endpoint(lambda call: library.music_folders(call.conn, call.folders)),
            "getIndexes": Endpoint(lambda call: library.indexes(
                call.conn, call.folders, _integer(call.params, "musicFolderId"),
                _integer(call.params, "ifModifiedSince") or 0)),
            "getMusicDirectory": Endpoint(lambda call: library.directory(
                call.conn, call.folders, library.parse_id(call.params["id"], "Directory")), ("id",)),
            "getSong": Endpoint(lambda call: {"song": library.child(library.song(
                call.conn, call.folders, library.parse_id(call.params["id"], "Song")))}, ("id",)),
            "getPlaylists": Endpoint(lambda call: library.playlists(
                call.conn, call.folders, call.user["id"])),
            "getPlaylist": Endpoint(lambda call: library.playlist(
                call.conn, call.folders, call.user["id"],
                library.parse_id(call.params["id"], "Playlist")), ("id",)),
            "getInternetRadioStations": Endpoint(lambda call: library.radio_stations(
                call.conn, lambda station: relay.url(call.base_url, station, call.user))),
            "stream": Endpoint(
                lambda call: media.stream(
                    call.conn, call.folders, call.params, transcoder), ("id",)),
            "getCoverArt": Endpoint(
                lambda call: covers.respond(call.conn, call.folders, call.params), ("id",)),
            "startScan": Endpoint(self._start_scan),
            "getScanStatus": Endpoint(lambda call: self._scan_status()),
        }

    async def handle(self, request: Request) -> Response:
        params = dict(request.query_params)
        try:
            if request.method == "POST":
                params |= await _form(request)
            name = request.path_params["name"].removesuffix(".view")
            client = ClientInfo(request, self.config)
            return await run_in_threadpool(
                self._call, name, params, client.key, base_url(request, client, self.config))
        except ApiError as error:
            return failed(error, params)
        except Exception:
            LOG.exception("Request failed: %s", request.url.path)
            return failed(ApiError(ApiError.GENERIC, "Internal server error."), params)

    def _call(self, name: str, params: dict, client: str, base: str) -> Response:
        with self.database.connect() as conn:
            user = authenticate(conn, params, self.limiter, client)
            endpoint = self.endpoints.get(name)
            if not endpoint:
                raise ApiError(ApiError.GENERIC, "This server does not support this function.")
            for key in endpoint.required:
                if not params.get(key):
                    raise ApiError(
                        ApiError.MISSING_PARAMETER, f"Required parameter is missing: {key}")
            result = endpoint.run(
                Call(conn, user, allowed_folders(conn, user), params, base))
        return result if isinstance(result, Response) else ok(result, params)

    def _start_scan(self, call: Call) -> dict:
        self.scanner.start()
        return self._scan_status()

    def _scan_status(self) -> dict:
        return {"scanStatus": {"scanning": self.scanner.scanning, "count": self.scanner.count}}


def _integer(params: dict, name: str) -> int | None:
    value = params.get(name)
    if not value:
        return None
    if value.removeprefix("-").isdecimal() and value.isascii() and len(value) <= 18:
        return int(value)
    raise ApiError(ApiError.GENERIC, f"Invalid number: {name}")


async def _form(request: Request) -> dict:
    kind = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if kind != "application/x-www-form-urlencoded":
        return {}
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_FORM_BYTES:
            raise ApiError(ApiError.GENERIC, "Request too large.")
    return dict(parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True))


class SafeHeaders:
    """Adds common headers and logs requests without their query string,
    which carries Subsonic credentials."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message["headers"] = [*message["headers"], (b"x-content-type-options", b"nosniff"),
                                      (b"referrer-policy", b"no-referrer")]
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
    app = Starlette(routes=routes, middleware=[Middleware(SafeHeaders)], lifespan=lifespan)
    app.state.scanner = scanner
    app.state.database = database
    app.state.transcoder = transcoder
    return app
