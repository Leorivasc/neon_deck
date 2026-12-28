"""Audio files and cover art."""

import hashlib
import io
import os
import re
import tempfile
import threading
import warnings
from pathlib import Path

import anyio
from PIL import Image, ImageOps
from starlette.datastructures import Headers
from starlette.responses import FileResponse, Response, StreamingResponse

from .library import Library, parse_id
from .mpeg import audio_start
from .response import ApiError
from .tags import MIME_TYPES, read_artwork
from .transcoder import NO_STORE, Transcoder

CHUNK = 64 * 1024
RANGE = re.compile(r"bytes=(\d{0,18})-(\d{0,18})", re.ASCII)
COVER_CACHE_BYTES = 256 * 1024 * 1024
COVER_HEADERS = {"Cache-Control": "private, max-age=86400"}
IMAGE_TYPES = {"JPEG": "image/jpeg", "PNG": "image/png", "GIF": "image/gif", "WEBP": "image/webp"}
MAX_COVER_SIZE = 2000


def stream(library: Library, params: dict, transcoder: Transcoder) -> Response:
    row, path = _song_file(library, params["id"])
    bit_rate = transcoder.target(row["suffix"], row["bit_rate"], path, params)
    if bit_rate:
        return transcoder.respond(path, bit_rate)
    if row["suffix"] == "mp3" and params.get("format", "").lower() != "raw":
        start = audio_start(path)
        if start:
            return FileTail(path, start, MIME_TYPES["mp3"])
        if start is None and transcoder.program:  # Damaged, or another format inside.
            return transcoder.respond(path, transcoder.bit_rate)
    return FileResponse(path, media_type=MIME_TYPES[row["suffix"]], headers=NO_STORE)


class FileTail(Response):
    """A file without its first bytes, with support for ranges."""

    def __init__(self, path: Path, start: int, media_type: str):
        super().__init__(media_type=media_type)
        self.path = path
        self.start = start

    async def __call__(self, scope, receive, send) -> None:
        async with await anyio.open_file(self.path, "rb") as file:
            total = await file.seek(0, os.SEEK_END) - self.start
            first, last, status = 0, total - 1, 200
            headers = {"Accept-Ranges": "bytes", **NO_STORE}
            wanted = RANGE.fullmatch(Headers(scope=scope).get("range", ""))
            if wanted and any(wanted.groups()):
                begin, end = wanted.groups()
                if begin:
                    first, last = int(begin), min(int(end or last), last)
                else:  # The last N bytes.
                    first = max(0, total - int(end))
                if first > last:
                    headers["Content-Range"] = f"bytes */{total}"
                    await Response(status_code=416, headers=headers)(scope, receive, send)
                    return
                status = 206
                headers["Content-Range"] = f"bytes {first}-{last}/{total}"

            async def chunks():
                await file.seek(self.start + first)
                left = last - first + 1
                while left > 0 and (chunk := await file.read(min(CHUNK, left))):
                    left -= len(chunk)
                    yield chunk

            headers["Content-Length"] = str(last - first + 1)
            await StreamingResponse(chunks(), status, headers, self.media_type)(scope, receive, send)


def download(library: Library, params: dict) -> Response:
    """Always the original file."""
    row, path = _song_file(library, params["id"])
    return FileResponse(path, media_type=MIME_TYPES[row["suffix"]], headers=NO_STORE,
                        filename=path.name)


def _song_file(library: Library, value: str) -> tuple:
    row = library.media_row(parse_id(value, "Song"), False)
    path = _full_path(library.conn, row["folder_id"], row["path"])
    if not path.is_file():
        raise ApiError(ApiError.NOT_FOUND, "The file is not available.")
    return row, path


def _full_path(conn, folder_id: int, relative: str) -> Path:
    root = conn.execute("SELECT path FROM music_folder WHERE id = ?", (folder_id,)).fetchone()
    return Path(root["path"], relative)


class CoverArt:
    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        cache_dir.mkdir(parents=True, exist_ok=True)
        self._slots = threading.Semaphore(4)
        self._trim_lock = threading.Lock()
        self._written = 0

    def respond(self, library: Library, params: dict) -> Response:
        source = self._find(library, params["id"])
        size = params.get("size", "")
        if size and not (size.isascii() and size.isdecimal() and int(size[:9]) > 0):
            raise ApiError(ApiError.GENERIC, "Invalid size.")
        pixels = min(int(size[:9]), MAX_COVER_SIZE) if size else MAX_COVER_SIZE
        try:
            return self._resized(source, pixels)
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError,
                Image.DecompressionBombWarning) as error:
            raise ApiError(ApiError.NOT_FOUND, "Cover art could not be read.") from error

    def _find(self, library: Library, cover_id: str) -> Path:
        conn, folders = library.conn, library.folders
        prefix, _, number = cover_id.rpartition("-")
        item_id = parse_id(number, "Cover art")
        if prefix == "":
            query = f"""SELECT ifnull(m.cover, p.cover) AS cover, m.folder_id
                       FROM media_file m LEFT JOIN media_file p
                           ON p.id = m.parent_id AND m.is_dir = 0
                       WHERE m.id = ? AND m.folder_id IN ({folders})"""
        elif prefix == "al":
            query = f"""SELECT d.cover, d.folder_id FROM album a
                       JOIN media_file d ON d.id = a.cover_dir_id
                       WHERE a.id = ? AND d.folder_id IN ({folders})"""
        elif prefix == "ar":
            query = f"""SELECT d.cover, d.folder_id FROM artist r
                       JOIN album a ON a.artist = r.name AND a.present = 1
                       JOIN media_file d ON d.id = a.cover_dir_id
                       WHERE r.id = ? AND d.folder_id IN ({folders}) ORDER BY a.year, a.id LIMIT 1"""
        elif prefix == "pl":
            library.playlist_row(item_id)  # Refuses the private playlists of other users.
            query = f"""SELECT d.cover, d.folder_id FROM playlist_entry e
                       JOIN media_file m ON m.id = e.media_id AND m.present = 1
                       JOIN media_file d ON d.id = m.parent_id
                       WHERE e.playlist_id = ? AND d.cover IS NOT NULL
                           AND d.folder_id IN ({folders})
                       ORDER BY e.position LIMIT 1"""
        else:
            query = None
        row = conn.execute(query, (item_id,)).fetchone() if query else None
        if not row or not row["cover"]:
            raise ApiError(ApiError.NOT_FOUND, "Cover art not found.")
        return _full_path(conn, row["folder_id"], row["cover"])

    def _resized(self, source: Path, size: int) -> Response:
        modified = source.stat().st_mtime_ns
        key = hashlib.sha256(f"{source}\0{modified}\0{size}".encode()).hexdigest()
        cached = self.cache_dir / key
        try:
            data = cached.read_bytes()
            os.utime(cached)  # Marks it as recently used for _trim().
        except FileNotFoundError:
            with self._slots:
                data = self._create(source, size)
            self._store(cached, data)
        media_type = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"
        return Response(data, media_type=media_type, headers=COVER_HEADERS)

    def _create(self, source: Path, size: int) -> bytes:
        if source.suffix[1:].lower() in MIME_TYPES:
            data = read_artwork(source)
            if not data:
                raise ValueError("No embedded artwork")
        else:
            data = source.read_bytes()
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=list(IMAGE_TYPES)) as original:
                original.draft("RGB", (size, size))  # Decodes large JPEG files faster.
                image = ImageOps.exif_transpose(original)
                transparent = image.has_transparency_data
                image = image.convert("RGBA" if transparent else "RGB")
        image.thumbnail((size, size))
        output = io.BytesIO()
        if transparent:
            image.save(output, "PNG")
        else:
            image.save(output, "JPEG", quality=88)
        return output.getvalue()

    def _store(self, path: Path, data: bytes) -> None:
        # Written aside and renamed, so readers never see a partial image.
        handle, temporary = tempfile.mkstemp(dir=self.cache_dir)
        try:
            with os.fdopen(handle, "wb") as file:
                file.write(data)
            os.replace(temporary, path)
        except OSError:
            Path(temporary).unlink(missing_ok=True)
            return
        with self._trim_lock:
            self._written += len(data)
            if self._written > COVER_CACHE_BYTES // 10:
                self._written = 0
                self._trim()

    def _trim(self) -> None:
        files = []
        for path in self.cache_dir.iterdir():
            try:
                info = path.stat()
                files.append((info.st_mtime_ns, info.st_size, path))
            except OSError:
                continue
        total = sum(size for _, size, _ in files)
        for _, size, path in sorted(files):
            if total <= COVER_CACHE_BYTES * 0.8:
                break
            try:
                path.unlink()
                total -= size
            except OSError:
                continue
