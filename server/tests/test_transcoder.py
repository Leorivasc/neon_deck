import shutil
import subprocess
import time

import pytest
from conftest import LOGIN, make_song
from mutagen.mp3 import MP3
from starlette.testclient import TestClient

from neondeck_server.app import create_app
from neondeck_server.config import ConfigError
from neondeck_server.scanner import Scanner
from neondeck_server.transcoder import Transcoder, find_ffmpeg

FFMPEG = find_ffmpeg(None)
needs_ffmpeg = pytest.mark.skipif(Transcoder().problem is not None, reason="ffmpeg is missing")


@pytest.fixture
def http(library, music, config):
    source = make_song(music / "Formatos" / "Ñandú's %d & 1.wav", seconds=4)
    if FFMPEG:
        for name, codec in (("Ñandú's %d & 1.wma", "wmav2"), ("b.wv", "wavpack"),
                            ("alac.m4a", "alac"), ("aac.m4a", "aac"), ("c.mp3", "libmp3lame")):
            subprocess.run([FFMPEG, "-v", "error", "-i", source, "-ar", "44100", "-c:a", codec,
                            source.parent / name], check=True, timeout=30)
    (source.parent / "rota.ape").write_bytes(b"nothing" * 100)
    Scanner(library).run()
    with TestClient(create_app(config, scan_on_start=False)) as client:
        yield client


def ask(http, name, **params):
    with http.app.state.database.connect() as conn:
        song = conn.execute("SELECT id FROM media_file WHERE path = ?", (f"Formatos/{name}",)).fetchone()
    return http.get("/rest/stream", params={**LOGIN, "id": song["id"], **params})


def length(response, tmp_path):
    file = tmp_path / "out.mp3"
    file.write_bytes(response.content)
    return MP3(file).info


@needs_ffmpeg
def test_converts_only_what_browsers_cannot_play(http, tmp_path):
    for name in ("Ñandú's %d & 1.wma", "b.wv", "alac.m4a"):
        response = ask(http, name)
        assert (response.status_code, response.headers["content-type"]) == (200, "audio/mpeg"), name
        info = length(response, tmp_path)
        assert abs(info.length - 4) < 0.3 and info.bitrate == 256000
    assert ask(http, "aac.m4a").headers["content-type"] == "audio/mp4"
    assert ask(http, "c.mp3").headers["accept-ranges"] == "bytes"
    assert http.app.state.transcoder.running == 0


@needs_ffmpeg
def test_client_options(http, tmp_path):
    wma = "Ñandú's %d & 1.wma"
    assert ask(http, wma, format="raw").headers["content-type"] == "audio/x-ms-wma"
    assert length(ask(http, wma, maxBitRate="130"), tmp_path).bitrate == 128000
    assert length(ask(http, "Ñandú's %d & 1.wav", maxBitRate="48"), tmp_path).bitrate == 48000
    assert ask(http, "c.mp3", maxBitRate="320", format="mp3").headers["accept-ranges"] == "bytes"
    assert ask(http, "c.mp3", maxBitRate="x²").headers["accept-ranges"] == "bytes"


@needs_ffmpeg
def test_failures(http, tmp_path):
    assert ask(http, "rota.ape").status_code == 500
    transcoder = http.app.state.transcoder
    transcoder.running = 8
    assert ask(http, "b.wv").status_code == 503
    transcoder.running = 0
    # A playlist disguised as audio must not make ffmpeg open its addresses.
    fake = tmp_path / "x.wma"
    fake.write_text("#EXTM3U\n#EXTINF:1,\nhttp://127.0.0.1:9/a.ts\n")
    result = subprocess.run(transcoder.command(fake, 128), capture_output=True, timeout=30)
    assert not result.stdout and b"127.0.0.1" not in result.stderr.replace(b"'http://127.0.0.1:9/a.ts'", b"")
    transcoder.program = str(tmp_path / "gone")
    assert ask(http, "b.wv").status_code == 500 and transcoder.running == 0


@needs_ffmpeg
def test_stops_when_the_listener_leaves(http, tmp_path):
    import asyncio
    long = make_song(tmp_path / "long.wav", seconds=3600)
    transcoder = http.app.state.transcoder

    async def scenario():
        response = transcoder.respond(long, 320)
        sent = []

        async def receive():
            while len(sent) < 3:
                await asyncio.sleep(0.01)
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)
            await asyncio.sleep(0.01)
        await asyncio.wait_for(response({"type": "http", "asgi": {"spec_version": "2.3"}},
                                        receive, send), 20)
        end = time.time() + 5
        while response.process.returncode is None and time.time() < end:
            await asyncio.sleep(0.05)
        return response.process.returncode
    assert asyncio.run(scenario()) not in (None, 0)
    assert transcoder.running == 0


def test_without_ffmpeg(http):
    http.app.state.transcoder.program = None
    assert ask(http, "rota.ape").content == b"nothing" * 100


def test_configuration(config, tmp_path):
    config.ffmpeg = str(tmp_path / "no")
    with pytest.raises(ConfigError, match="ffmpeg"):
        config.validate()
    config.ffmpeg, config.transcode_bit_rate = None, 9
    with pytest.raises(ConfigError, match="transcode_bit_rate"):
        config.validate()
    assert "not found" in Transcoder(str(tmp_path / "no")).problem
    broken = tmp_path / "broken.exe"
    shutil.copy(__file__, broken)
    broken.chmod(0o755)
    assert Transcoder(str(broken)).problem
