import io
import wave
from pathlib import Path

import pytest
from mutagen.id3 import APIC, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK
from mutagen.wave import WAVE
from PIL import Image
from starlette.testclient import TestClient

from neondeck_server import manage
from neondeck_server.app import create_app
from neondeck_server.config import Config
from neondeck_server.db import Database
from neondeck_server.scanner import Scanner

AIRSONIC = Path(__file__).resolve().parents[3] / "airsonic-advanced"
LOGIN = {"u": "leo", "p": "secreto-largo", "v": "1.16.0", "c": "test"}


def image_bytes(color="red", size=(300, 200), kind="JPEG"):
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, kind)
    return output.getvalue()


def make_song(path, art=None, seconds=1, **tags):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as file:
        file.setparams((1, 1, 8000, 0, "NONE", None))
        file.writeframes(b"\x80" * 8000 * seconds)
    frames = {"title": TIT2, "artist": TPE1, "album_artist": TPE2, "album": TALB,
              "track": TRCK, "disc": TPOS, "genre": TCON, "year": TDRC}
    if tags or art:
        audio = WAVE(path)
        audio.add_tags()
        for name, value in tags.items():
            audio.tags.add(frames[name](encoding=3, text=str(value)))
        if art:
            audio.tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="", data=art))
        audio.save()
    return path


@pytest.fixture
def music(tmp_path):
    root = tmp_path / "music"
    album = root / "The Ñandú" / "Canción"
    common = {"artist": "The Ñandú", "album": "Canción", "year": 1999, "genre": "Rock"}
    make_song(album / "b.wav", title="Dos", track="2/3", **common)
    make_song(album / "a.wav", title="Tres", track="1", disc="2", **common)
    make_song(album / "c.wav", title="Uno", track="1", **common)
    (album / "cover.jpg").write_bytes(image_bytes())
    make_song(root / "Árbol" / "Verde" / "01 - Hoja.wav", art=image_bytes("green"))
    make_song(root / "suelta.wav", title="Suelta & <rara>", artist="Nadie")
    (root / "sin musica").mkdir()
    return root


@pytest.fixture
def config(tmp_path):
    return Config(data_dir=tmp_path / "data", deck_dir=Path(__file__).resolve().parents[2])


@pytest.fixture
def database(config):
    database = Database(config.db_path)
    yield database
    database.close()


@pytest.fixture
def library(database, music):
    manage.add_user(database, "leo", "secreto-largo")
    manage.add_folder(database, str(music))
    Scanner(database).run()
    return database


class Api:
    def __init__(self, http):
        self.http = http

    def raw(self, name, /, **params):
        return self.http.get(f"/rest/{name}", params={**LOGIN, **params})

    def __call__(self, name, /, **params):
        response = self.raw(name, f="json", **params)
        assert response.status_code == 200
        return response.json()["subsonic-response"]

    def error(self, name, /, **params):
        body = self(name, **params)
        assert body["status"] == "failed"
        return body["error"]["code"]


@pytest.fixture
def api(library, config):
    with TestClient(create_app(config, scan_on_start=False)) as http:
        yield Api(http)
