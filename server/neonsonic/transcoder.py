"""Converts audio to MP3 with ffmpeg when the player could not use the original."""

import asyncio
import logging
import shutil
import subprocess
import sys
from pathlib import Path

from starlette.requests import ClientDisconnect
from starlette.responses import PlainTextResponse, StreamingResponse

LOG = logging.getLogger(__name__)
CHUNK = 64 * 1024
MAX_CONVERSIONS = 8
# Browsers reuse a song without asking again, even after the file or its conversion changed.
NO_STORE = {"Cache-Control": "no-store"}
START_SECONDS = 60  # A sleeping disk can take a while to answer.
MP3_RATES = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)

# Formats that browsers do not play, with the ffmpeg decoders each one may need.
DECODERS = {
    "wma": ("wmav1", "wmav2", "wmapro", "wmalossless"), "ape": ("ape",),
    "wv": ("wavpack",), "mpc": ("mpc7", "mpc8"), "tta": ("tta",), "shn": ("shorten",),
    "dsf": ("dsd_lsbf_planar",), "aif": ("pcm_s16be",), "aiff": ("pcm_s16be",), "mka": (),
}
# An address inside a file must never make ffmpeg open the network.
INPUT_OPTIONS = ("-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe")
# Windows would otherwise open a console window for each conversion.
FLAGS = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}


class Transcoder:
    def __init__(self, ffmpeg: str | None = None, bit_rate: int = 256):
        self.bit_rate = bit_rate
        self.running = 0
        self.program = None
        self.problem = None
        self.missing: list[str] = []
        program = find_ffmpeg(ffmpeg)
        if not program:
            self.problem = "ffmpeg was not found"
            return
        try:
            decoders = _codecs(program, "-decoders")
            encoders = _codecs(program, "-encoders")
        except (OSError, subprocess.SubprocessError) as error:
            self.problem = f"{program} does not work: {error}"
            return
        if "libmp3lame" not in encoders:
            self.problem = f"{program} cannot create MP3 audio"
            return
        self.program = program
        self.missing = sorted(
            {name for names in DECODERS.values() for name in names} - decoders)

    @property
    def converted(self) -> frozenset:
        return frozenset(DECODERS) if self.program else frozenset()

    def target(self, suffix: str, bit_rate: int | None, path: Path, params: dict) -> int | None:
        """Returns the MP3 bit rate to convert to, or None to send the original."""
        wanted = params.get("format", "").lower()
        if not self.program or wanted == "raw":
            return None
        limit = params.get("maxBitRate", "")
        limit = int(limit[:9]) if limit.isascii() and limit.isdecimal() else 0  # 0: no limit.
        too_big = limit and bit_rate and bit_rate > limit
        if not (suffix in DECODERS or too_big or (wanted == "mp3" and suffix != "mp3")
                or _is_alac(suffix, bit_rate, path)):
            return None
        ceiling = min(limit or self.bit_rate, self.bit_rate)
        return max((rate for rate in MP3_RATES if rate <= ceiling), default=MP3_RATES[0])

    def respond(self, path: Path, bit_rate: int) -> "ConvertedResponse":
        return ConvertedResponse(self, path, bit_rate)

    def command(self, path: Path, bit_rate: int) -> list[str]:
        return [self.program, *INPUT_OPTIONS, "-i", f"file:{path}",
                "-map", "0:a:0", "-map_metadata", "-1", "-c:a", "libmp3lame",
                "-b:a", f"{bit_rate}k", "-write_xing", "0", "-f", "mp3", "pipe:1"]


class ConvertedResponse(StreamingResponse):
    """Audio sent while it is converted. ffmpeg stops when the listener leaves."""

    def __init__(self, transcoder: Transcoder, path: Path, bit_rate: int):
        super().__init__(self._audio(), media_type="audio/mpeg",
                         headers={"Accept-Ranges": "none", **NO_STORE})
        self.transcoder = transcoder
        self.path = path
        self.bit_rate = bit_rate
        self.process = None
        self.first = b""

    async def __call__(self, scope, receive, send) -> None:
        if self.transcoder.running >= MAX_CONVERSIONS:
            await PlainTextResponse("Too many conversions", 503)(scope, receive, send)
            return
        self.transcoder.running += 1
        errors = None
        try:
            self.process = await asyncio.create_subprocess_exec(
                *self.transcoder.command(self.path, self.bit_rate),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, **FLAGS)
            errors = asyncio.create_task(self._log_errors(self.process.stderr))
            # The status can still report a failure until the first audio arrives.
            async with asyncio.timeout(START_SECONDS):
                self.first = await self.process.stdout.read(CHUNK)
            if self.first:
                await super().__call__(scope, receive, send)
            else:
                await PlainTextResponse("The song could not be converted", 500)(
                    scope, receive, send)
        except TimeoutError:
            LOG.warning("Conversion did not start: %s", self.path)
            await PlainTextResponse("The conversion did not start", 500)(scope, receive, send)
        except ClientDisconnect:
            pass
        except OSError as error:
            if self.process:
                return  # The listener disconnected.
            LOG.warning("Cannot run ffmpeg: %s", error)
            await PlainTextResponse("The song could not be converted", 500)(scope, receive, send)
        finally:
            self.transcoder.running -= 1
            if self.process and self.process.returncode is None:
                try:
                    self.process.kill()
                except ProcessLookupError:
                    pass

    async def _audio(self):
        yield self.first
        while chunk := await self.process.stdout.read(CHUNK):
            yield chunk

    async def _log_errors(self, stream) -> None:
        text = await stream.read(2000)
        if text:
            LOG.warning("ffmpeg, %s: %s", self.path, text.decode("utf-8", "replace").strip())
        while await stream.read(CHUNK):  # A full pipe would stop the conversion.
            pass


def find_ffmpeg(configured: str | None) -> str | None:
    if configured:
        return shutil.which(configured)
    try:  # Optional package with a complete ffmpeg.
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, RuntimeError):
        return shutil.which("ffmpeg")


def _codecs(program: str, option: str) -> set[str]:
    output = subprocess.run([program, "-hide_banner", option], capture_output=True, check=True,
                            stdin=subprocess.DEVNULL, timeout=30, **FLAGS).stdout
    lines = (line.split() for line in output.decode("utf-8", "replace").splitlines())
    return {words[1] for words in lines if len(words) > 1}


def _is_alac(suffix: str, bit_rate: int | None, path: Path) -> bool:
    """Apple Lossless uses the same extension as AAC, but few browsers play it."""
    if suffix not in ("m4a", "m4b") or (bit_rate and bit_rate <= 320):
        return False
    from mutagen import MutagenError
    from mutagen.mp4 import MP4
    try:
        return MP4(path).info.codec == "alac"
    except (MutagenError, OSError):
        return False
