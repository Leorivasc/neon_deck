import pytest
from conftest import LOGIN
from starlette.testclient import TestClient

from neondeck_server.app import create_app
from neondeck_server.mpeg import audio_start
from neondeck_server.scanner import Scanner

FRAME = b"\xff\xfb\x90\x00" + bytes(413)  # MPEG 1 Layer III, 128 kbps, 44.1 kHz.
AUDIO = FRAME * 40


@pytest.mark.parametrize("data,start", [
    (AUDIO, 0), (b"ID3" + bytes(500) + AUDIO, 0), (bytes(417) + AUDIO, 417),
    (b"RIFF" + bytes(60) + AUDIO, 64), (b"\xff\xfb\x90\x00junk" + AUDIO, 8), (b"\xff" * 9 + AUDIO, 9),
    ((b"\xff\xf3\x80\x00" + bytes(204)) * 5, 0), ((b"\xff\xf3\x80\x00" + bytes(205)) * 5, None),
    (b"", None), (b"\xff", None), (bytes(200_000), None), (bytes(200_000) + AUDIO, None)])
def test_audio_start(tmp_path, data, start):
    file = tmp_path / "x.mp3"
    file.write_bytes(data)
    assert audio_start(file) == start


def test_stream_skips_the_junk(library, music, config):
    (music / "ceros.mp3").write_bytes(bytes(417) + AUDIO)
    (music / "sana.mp3").write_bytes(AUDIO)
    (music / "nada.mp3").write_bytes(b"nothing")
    Scanner(library).run()
    with TestClient(create_app(config, scan_on_start=False)) as http:
        def ask(name, call="stream", headers=None, **params):
            with http.app.state.database.connect() as conn:
                song = conn.execute("SELECT id FROM media_file WHERE path = ?", (name,)).fetchone()[0]
            return http.get(f"/rest/{call}", params={**LOGIN, "id": song, **params}, headers=headers)
        response = ask("ceros.mp3")
        assert response.content == AUDIO and response.headers["content-type"] == "audio/mpeg"
        assert response.headers["content-length"] == str(len(AUDIO))
        for name, call in (("ceros.mp3", "stream"), ("sana.mp3", "stream"), ("sana.mp3", "download")):
            assert ask(name, call).headers["cache-control"] == "no-store"
        size = len(AUDIO)
        for wanted, status, part in (
                ("bytes=0-", 206, AUDIO), ("bytes=0-3", 206, AUDIO[:4]), ("bytes=417-420", 206, FRAME[:4]),
                (f"bytes={size - 2}-{size + 50}", 206, AUDIO[-2:]), ("bytes=-5", 206, AUDIO[-5:]),
                (f"bytes={size}-", 416, b""), ("bytes=5-2", 416, b""), ("bytes=-", 200, AUDIO),
                ("x", 200, AUDIO)):
            response = ask("ceros.mp3", headers={"Range": wanted})
            assert (response.status_code, response.content) == (status, part), wanted
        assert ask("ceros.mp3", headers={"Range": "bytes=1-3"}).headers[
            "content-range"] == f"bytes 1-3/{size}"
        original = bytes(417) + AUDIO
        assert ask("ceros.mp3", format="raw").content == original
        assert ask("ceros.mp3", "download").content == original
        assert ask("sana.mp3").content == AUDIO
        http.app.state.transcoder.program = None
        assert ask("nada.mp3").content == b"nothing"
