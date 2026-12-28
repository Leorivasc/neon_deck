import hashlib
import io
from xml.etree import ElementTree

import pytest
from conftest import AIRSONIC, LOGIN
from PIL import Image

from neondeck_server import manage
from neondeck_server.config import Config, ConfigError, load_config


def token(password="secreto-largo", salt="abc"):
    return {"u": "leo", "s": salt, "t": hashlib.md5((password + salt).encode()).hexdigest(),
            "v": "1.16.0", "c": "test", "f": "json"}


def find(api, *names):
    """Walks the folder view and returns the last item."""
    item = next(a for i in api("getIndexes")["indexes"]["index"] for a in i["artist"]
                if a["name"] == names[0])
    for name in names[1:]:
        children = api("getMusicDirectory", id=item["id"])["directory"]["child"]
        item = next(c for c in children if c["title"] == name)
    return item


def code(response):
    return response.json()["subsonic-response"].get("error", {}).get("code")


def test_authentication(api):
    get = lambda params: code(api.http.get("/rest/ping", params=params))
    assert get(token()) is None
    assert get(token("mala")) == 40
    assert get(token("")) == 40
    assert get({**token(), "u": "otro"}) == 40
    # An unknown user must not be accepted with the token of an empty password.
    assert get({**token(""), "u": "otro"}) == 40
    assert get({**LOGIN, "f": "json", "p": "enc:" + "secreto-largo".encode().hex()}) is None
    assert get({**LOGIN, "f": "json", "p": "ñ"}) == 40
    assert get({"f": "json"}) == 10
    assert get({**token(), "v": "0.9"}) == 20
    assert get({**token(), "v": "2.0"}) == 30
    assert get({**token(), "v": "1.99.0"}) is None


def test_every_endpoint_requires_login(api):
    names = ("ping getMusicFolders getIndexes getMusicDirectory getSong getPlaylists getPlaylist "
             "getInternetRadioStations stream getCoverArt startScan getScanStatus nada").split()
    for name in names:
        response = api.http.get(f"/rest/{name}", params={"f": "json", "id": "1"})
        assert code(response) == 10, name


def test_view_suffix_post_and_cors(api):
    response = api.http.post("/rest/ping.view", data=token(), headers={"Origin": "http://x.test"})
    assert code(response) is None
    assert response.headers["access-control-allow-origin"] == "*"


def test_indexes(api):
    # Neon Deck asks for folder 0, which means every folder.
    result = api("getIndexes", musicFolderId=0)["indexes"]
    assert [(i["name"], [a["name"] for a in i["artist"]]) for i in result["index"]] == [
        ("A", ["Árbol"]), ("N", ["The Ñandú"])]
    assert [c["title"] for c in result["child"]] == ["Suelta & <rara>"]
    assert "indexes" not in api("getIndexes", ifModifiedSince=result["lastModified"])


def test_directory_order_and_song(api):
    album = find(api, "The Ñandú", "Canción")
    assert album["isDir"] is True and album["coverArt"] == album["id"]
    songs = api("getMusicDirectory", id=album["id"])["directory"]["child"]
    assert [s["title"] for s in songs] == ["Uno", "Dos", "Tres"]
    song = api("getSong", id=songs[0]["id"])["song"]
    assert song == songs[0]
    assert song["isDir"] is False and song["parent"] == album["id"] and song["albumId"]
    assert song["contentType"] == "audio/wav"


@pytest.mark.parametrize("bad", ["999999", "abc", "-1", "9" * 40, "../x", "١"])
def test_unknown_ids(api, bad):
    for name in ("getSong", "getMusicDirectory", "stream", "getCoverArt", "getPlaylist"):
        assert api.error(name, id=bad) == 70


def test_bad_requests(api):
    assert api.error("getSong") == 10
    assert api.error("getIndexes", musicFolderId="x") == 0
    assert api.error("getVideos") == 0


def test_stream(api, music):
    data = (music / "The Ñandú" / "Canción" / "b.wav").read_bytes()
    song = find(api, "The Ñandú", "Canción", "Dos")
    response = api.raw("stream", id=song["id"])
    assert response.content == data and response.headers["content-type"] == "audio/wav"
    assert int(response.headers["content-length"]) == len(data)
    part = api.http.get("/rest/stream", params={**LOGIN, "id": song["id"]},
                        headers={"Range": "bytes=10-19"})
    assert part.status_code == 206 and part.content == data[10:20]
    # Folders are not songs, and a file deleted after the scan is an API error.
    assert api.error("stream", id=song["parent"]) == 70
    (music / "The Ñandú" / "Canción" / "b.wav").unlink()
    assert api.error("stream", id=song["id"]) == 70


def test_covers(api, music):
    album = find(api, "The Ñandú", "Canción")
    song = find(api, "The Ñandú", "Canción", "Dos")
    for cover_id in (album["id"], song["id"], song["albumId"], song["artistId"]):
        for _ in range(2):  # Created, then cached.
            response = api.raw("getCoverArt", id=cover_id, size=100)
            assert Image.open(io.BytesIO(response.content)).size == (100, 67)
    embedded = find(api, "Árbol", "Verde")
    image = Image.open(io.BytesIO(api.raw("getCoverArt", id=embedded["id"]).content))
    assert image.size == (300, 200) and image.getpixel((5, 5))[1] > 100
    assert api.error("getCoverArt", id=album["id"], size="0") == 0
    (music / "The Ñandú" / "Canción" / "cover.jpg").write_bytes(b"broken")
    assert api.error("getCoverArt", id=album["id"], size=100) == 70


def test_playlists_and_radio(api, library, music):
    file = music / "lista.m3u"
    file.write_text("suelta.wav\nThe Ñandú/Canción/b.wav\nsuelta.wav\n", encoding="utf-8")
    manage.add_user(library, "ana", "x" * 10)
    manage.import_m3u(library, str(file), "leo", "Mía")
    manage.import_m3u(library, str(file), "ana", "Privada")
    manage.import_m3u(library, str(file), "ana", "Pública", public=True)
    manage.add_radio(library, "Radio", "https://radio.test/live")
    lists = api("getPlaylists")["playlists"]["playlist"]
    assert [(p["name"], p["songCount"], p["duration"]) for p in lists] == [
        ("Mía", 3, 3), ("Pública", 3, 3)]
    result = api("getPlaylist", id=lists[0]["id"])["playlist"]
    assert [e["title"] for e in result["entry"]] == ["Suelta & <rara>", "Dos", "Suelta & <rara>"]
    assert api.error("getPlaylist", id=2) == 70
    assert api.raw("getCoverArt", id=lists[0]["coverArt"]).headers["content-type"] == "image/jpeg"
    radio = api("getInternetRadioStations")["internetRadioStations"]["internetRadioStation"]
    assert radio == [{"id": "1", "name": "Radio", "streamUrl": "https://radio.test/live"}]
    for bad in ("file:///etc/passwd", "javascript:alert(1)", "radio"):
        with pytest.raises(manage.ManageError):
            manage.add_radio(library, "x", bad)


def test_empty_lists_are_arrays(api):
    assert api("getPlaylists")["playlists"] == {"playlist": []}


def test_scan_from_api(api, music):
    (music / "suelta.wav").rename(music / "otra.wav")
    assert api("startScan")["scanStatus"]["scanning"] in (True, False)
    api.http.app.state.scanner._thread.join(20)
    assert api("getScanStatus")["scanStatus"] == {"scanning": False, "count": 5}
    assert len(api("getIndexes")["indexes"]["child"]) == 1


def test_jsonp(api):
    assert api.raw("ping", f="jsonp", callback="a.b").text.startswith("a.b({")
    assert api.raw("ping", f="jsonp", callback="alert(1);x").text.startswith("<?xml")


def flatten(value, path=""):
    if isinstance(value, dict):
        return [x for key, item in value.items() for x in flatten(item, f"{path}/{key}")]
    if isinstance(value, list):
        return [x for item in value for x in flatten(item, path)]
    return [(path, str(value).lower() if isinstance(value, bool) else str(value))]


def flatten_xml(element, path=""):
    result = [(f"{path}/{key}", value) for key, value in element.attrib.items()]
    if element.text and element.text.strip():
        result.append((f"{path}/value" if element.attrib else path, element.text))
    for item in element:
        result += flatten_xml(item, f"{path}/{item.tag.partition('}')[2]}")
    return result


@pytest.mark.skipif(not AIRSONIC.is_dir(), reason="Airsonic Advanced is not checked out")
def test_xml_matches_schema_and_json(api, library, music):
    import xmlschema
    schema = xmlschema.XMLSchema(
        AIRSONIC / "subsonic-rest-api/src/main/resources/subsonic-rest-api.xsd")
    file = music / "l.m3u"
    file.write_text("suelta.wav", encoding="utf-8")
    manage.import_m3u(library, str(file), "leo")
    manage.add_radio(library, "Radio", "http://radio.test/live", "http://radio.test/")
    album = find(api, "The Ñandú", "Canción")
    song = find(api, "The Ñandú", "Canción", "Dos")
    for name, params in [
        ("ping", {}), ("getMusicFolders", {}), ("getIndexes", {}), ("getSong", {"id": song["id"]}),
        ("getMusicDirectory", {"id": album["id"]}), ("getPlaylists", {}),
        ("getPlaylist", {"id": 1}), ("getInternetRadioStations", {}), ("getScanStatus", {}),
        ("getSong", {"id": 999}),
    ]:
        text = api.raw(name, **params).text
        schema.validate(text)
        assert sorted(flatten_xml(ElementTree.fromstring(text))) == sorted(flatten(api(name, **params)))


def test_deck_publishes_only_its_files(api):
    for path in ("/", "/sw.js", "/lib/p5.js", "/dist/app.bundle.min.js", "/assets/play.png"):
        assert api.http.get(path).status_code == 200, path
    assert "javascript" in api.http.get("/lib/player.js").headers["content-type"]
    for path in ("/.git/config", "/README.md", "/server/pyproject.toml", "/dist/build-bundle.sh",
                 "/lib/..%2f.git/config", "/lib/%2e%2e/README.md", "/lib/..%5cREADME.md"):
        assert api.http.get(path).status_code == 404, path


def test_configuration(tmp_path, config):
    config.validate()
    with pytest.raises(ConfigError, match="without HTTPS"):
        Config(data_dir=tmp_path, host="0.0.0.0", serve_deck=False).validate()
    file = tmp_path / "config.toml"
    file.write_text('data_dir = "datos"\nport = 5000\n')
    loaded = load_config(str(file))
    assert (loaded.data_dir, loaded.port) == ((tmp_path / "datos").resolve(), 5000)
    for bad in ('port = "x"', "port = true", "otra = 1", "port ="):
        file.write_text(bad)
        with pytest.raises(ConfigError):
            load_config(str(file))
