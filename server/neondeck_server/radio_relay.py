"""Forwards the radio stations that have the relay enabled."""

import hashlib
import hmac
import json
import logging
import secrets
import time
from urllib.parse import urlencode, urljoin, urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from .config import Config
from .db import Database, get_setting, set_setting
from .upstream import Upstream, UpstreamError, open_url

LOG = logging.getLogger(__name__)
MAX_LISTENERS = 50
MAX_STATUS_BYTES = 1024 * 1024
RECHECK_SECONDS = 60
CORS = {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"}
PLAYLIST_TYPES = ("mpegurl", "scpls", "pls")


class RadioRelay:
    def __init__(self, config: Config, database: Database):
        self.config = config
        self.database = database
        self.listeners = 0
        with database.write() as conn:
            secret = get_setting(conn, "relay_secret")
            if not secret:
                secret = secrets.token_hex(32)
                set_setting(conn, "relay_secret", secret)
        self._secret = bytes.fromhex(secret)

    def routes(self) -> list[Route]:
        return [Route("/radio/{station}/live", self.live),
                Route("/radio/{station}/status-json.xsl", self.status)]

    def url(self, base: str, station_id: int, user) -> str:
        """Media players cannot send a login, so the address carries a signature."""
        query = urlencode({"user": user["id"], "sig": self._sign(station_id, user)})
        return f"{base}/radio/{station_id}/live?{query}"

    def _sign(self, station_id: int, user) -> str:
        # Including the password makes old addresses stop working when it changes.
        message = json.dumps([station_id, user["id"], user["password"]]).encode()
        return hmac.new(self._secret, message, hashlib.sha256).hexdigest()

    def _station(self, station_id: int, user_id: str, signature: str):
        """Returns the station when the signed user may still listen to it."""
        if not (user_id.isascii() and user_id.isdecimal() and len(user_id) <= 18):
            return None
        with self.database.connect() as conn:
            user = conn.execute(
                "SELECT * FROM user WHERE id = ? AND enabled = 1", (int(user_id),)).fetchone()
            if not user or not hmac.compare_digest(
                    self._sign(station_id, user).encode(), signature.encode("utf-8", "replace")):
                return None
            return conn.execute(
                "SELECT * FROM radio WHERE id = ? AND relayed = 1", (station_id,)).fetchone()

    async def _authorized(self, request: Request):
        number = request.path_params["station"]
        if not (number.isascii() and number.isdecimal() and len(number) <= 18):
            return None
        station_id = int(number)
        return await run_in_threadpool(
            self._station, station_id, request.query_params.get("user", ""),
            request.query_params.get("sig", ""))

    async def live(self, request: Request) -> Response:
        station = await self._authorized(request)
        if not station:
            return PlainTextResponse("Not allowed", 403, CORS)
        if self.listeners >= MAX_LISTENERS:
            return PlainTextResponse("Too many listeners", 503, CORS)
        self.listeners += 1
        upstream = None
        try:
            upstream = await open_url(station["stream_url"])
            media_type = audio_type(upstream)
        except UpstreamError as error:
            self.listeners -= 1
            if upstream:
                upstream.close()
            LOG.warning("Radio %s: %s", station["name"], error)
            return PlainTextResponse(str(error), 502, CORS)
        except BaseException:
            self.listeners -= 1
            raise
        return _RelayResponse(self, upstream, self._audio(request, station, upstream),
                              media_type=media_type, headers=CORS)

    async def _audio(self, request: Request, station, upstream: Upstream):
        checked = time.monotonic()
        try:
            async for chunk in upstream.chunks():
                if time.monotonic() - checked > RECHECK_SECONDS:
                    current = await self._authorized(request)
                    if not current or current["stream_url"] != station["stream_url"]:
                        return
                    checked = time.monotonic()
                yield chunk
        except UpstreamError as error:
            LOG.warning("Radio %s: %s", station["name"], error)

    async def status(self, request: Request) -> Response:
        """Gives the station's own Icecast status in the form the deck expects."""
        station = await self._authorized(request)
        if not station:
            return PlainTextResponse("Not allowed", 403, CORS)
        source = None
        try:
            upstream = await open_url(urljoin(station["stream_url"], "/status-json.xsl"), redirects=0)
            try:
                # Some servers answer any path with endless audio.
                if upstream.status == 200 and "json" in upstream.headers.get("content-type", ""):
                    body = bytearray()
                    async for chunk in upstream.chunks():
                        body += chunk
                        if len(body) > MAX_STATUS_BYTES:
                            raise ValueError("Status too large")
                    source = find_source(json.loads(body.decode("utf-8", "replace")),
                                         urlsplit(station["stream_url"]).path)
            finally:
                upstream.close()
        except (UpstreamError, ValueError):
            pass
        if source is None:
            return PlainTextResponse("No status available", 404, CORS)
        path = f"/radio/{station['id']}/live"
        return JSONResponse({"icestats": {"source": {
            "listenurl": f"http://relay{path}",
            "artist": source.get("artist"), "title": source.get("title"),
        }}}, headers=CORS)


class _RelayResponse(StreamingResponse):
    """Closes the station connection however the listener leaves."""

    def __init__(self, relay: RadioRelay, upstream: Upstream, content, **options):
        super().__init__(content, **options)
        self._relay = relay
        self._upstream = upstream

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        except (ClientDisconnect, OSError):
            pass  # The listener disconnected.
        finally:
            self._relay.listeners -= 1
            self._upstream.close()


def audio_type(upstream: Upstream) -> str:
    if upstream.status != 200:
        raise UpstreamError(f"The station answered with error {upstream.status}")
    kind = upstream.headers.get("content-type", "").partition(";")[0].strip().lower()
    if any(name in kind for name in PLAYLIST_TYPES):
        raise UpstreamError("The address is a playlist file, not the audio stream")
    if kind in ("", "application/octet-stream"):  # Old stations send no type.
        return "audio/mpeg"
    if kind.startswith("audio/") or kind in ("application/ogg", "video/ogg"):
        return kind
    raise UpstreamError("The address does not return audio")


def find_source(status, path: str) -> dict | None:
    stats = status.get("icestats") if isinstance(status, dict) else None
    sources = stats.get("source") if isinstance(stats, dict) else None
    for source in sources if isinstance(sources, list) else [sources]:
        if isinstance(source, dict) and urlsplit(str(source.get("listenurl"))).path == path:
            return source
    return None
