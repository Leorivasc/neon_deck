"""The calls used by Subsonic apps other than Neon Deck."""

from xml.etree import ElementTree

import pytest
from conftest import AIRSONIC, LOGIN, make_song
from test_api import flatten, flatten_xml

from neondeck_server import manage
from neondeck_server.library import search_terms
from neondeck_server.scanner import Scanner


def names(items, key="name"):
    return [item[key] for item in items]


def songs(api):
    return {s["title"]: s for s in api("search3", query="", songCount=100)["searchResult3"]["song"]}


@pytest.fixture
def ana(api, library):
    """Another user, called like the api fixture."""
    manage.add_user(library, "ana", "x" * 10)

    def call(name, /, **params):
        return api.http.get("/rest/" + name, params={
            **LOGIN, "u": "ana", "p": "x" * 10, "f": "json", **params}).json()["subsonic-response"]
    return call


def test_browsing_by_tags(api):
    index = api("getArtists")["artists"]["index"]
    assert [(i["name"], names(i["artist"])) for i in index] == [
        ("A", ["Árbol"]), ("N", ["The Ñandú"])]
    entry = index[1]["artist"][0]
    assert entry["albumCount"] == 1
    artist = api("getArtist", id=entry["id"])["artist"]
    album = artist["album"][0]
    assert (album["name"], album["songCount"], album["duration"], album["year"]) == ("Canción", 3, 3, 1999)
    full = api("getAlbum", id=album["id"])["album"]
    assert names(full["song"], "title") == ["Uno", "Dos", "Tres"]
    assert full["song"][0]["albumId"] == album["id"] and full["song"][0]["artistId"] == entry["id"]
    assert api("getAlbum", id=album["id"].removeprefix("al-"))["album"] == full
    for name, bad in (("getAlbum", "al-99"), ("getArtist", "al-1"), ("getArtist", "x")):
        assert api.error(name, id=bad) == 70
    genres = api("getGenres")["genres"]["genre"]
    assert genres == [{"songCount": 3, "albumCount": 1, "value": "Rock"}]
    assert len(api("getSongsByGenre", genre="rock", count=2)["songsByGenre"]["song"]) == 2


@pytest.mark.parametrize("text,artists,albums,titles", [
    ("nandu", ["The Ñandú"], ["Canción"], {"Uno", "Dos", "Tres"}),
    ("CANC ñan", [], ["Canción"], {"Uno", "Dos", "Tres"}),
    ("dos", [], [], {"Dos"}),
    ("rara suel", [], [], {"Suelta & <rara>"}),
    ('"dos"*', [], [], {"Dos"}),
    ("zzz", [], [], set()), ("%", [], [], set()), ("NEAR(", [], [], set()),
])
def test_search(api, text, artists, albums, titles):
    result = api("search3", query=text)["searchResult3"]
    assert names(result["artist"]) == artists and names(result["album"]) == albums
    assert set(names(result["song"], "title")) == titles
    folders = api("search2", query=text)["searchResult2"]
    assert set(names(folders["song"], "title")) == titles
    if text == "nandu":
        assert names(folders["artist"]) == ["The Ñandú"]
        assert names(folders["album"], "title") == ["Canción"]


def test_empty_search_pages_through_everything(api):
    for query in ("", '""', "*"):
        found = [s["id"] for offset in (0, 2, 4, 6) for s in api(
            "search3", query=query, songCount=2, songOffset=offset, artistCount=0,
            albumCount=0)["searchResult3"]["song"]]
        assert len(found) == len(set(found)) == 5
    assert api.error("search3") == 10
    assert search_terms("a b") == '"a"* "b"*'


def test_search_follows_the_library(api, library, music):
    (music / "suelta.wav").unlink()
    make_song(music / "nueva.wav", title="Novísima")
    Scanner(library).run()
    assert not api("search3", query="suelta")["searchResult3"]["song"]
    assert api("search3", query="novisi")["searchResult3"]["song"]


@pytest.mark.parametrize("name,key,title", [
    ("getAlbumList", "albumList", "title"), ("getAlbumList2", "albumList2", "name")])
def test_album_lists(api, name, key, title):
    def ask(kind, **params):
        return names(api(name, type=kind, **params)[key]["album"], title)
    everything = ask("alphabeticalByName")
    assert "Canción" in everything and "Verde" in everything
    for kind in ("random", "newest", "alphabeticalByArtist"):
        assert sorted(ask(kind)) == sorted(everything), kind
    assert ask("alphabeticalByName", size=1, offset=1) == everything[1:2]
    assert ask("byYear", fromYear=2000, toYear=1990) == ["Canción"] and not ask(
        "byYear", fromYear=2001, toYear=2010)
    assert ask("byGenre", genre="rock") == ["Canción"]
    for kind in ("starred", "highest", "frequent", "recent"):
        assert ask(kind) == []
    assert api.error(name, type="byYear") == 10 and api.error(name, type="x") == 0
    assert api.error(name) == 10 and api.error(name, type="random", size="x") == 0

    found = next(a for a in api(name, type="newest")[key]["album"] if a[title] == "Canción")
    song = songs(api)["Dos"]
    api("star", id=found["id"])
    api("setRating", id=found["id"], rating=4)
    api("scrobble", id=song["id"])
    for kind in ("starred", "highest", "frequent", "recent"):
        assert ask(kind) == ["Canción"], kind


def test_favorites_and_ratings_belong_to_each_user(api, ana):
    song, album = songs(api)["Dos"], api("getAlbumList2", type="byGenre", genre="Rock")["albumList2"]["album"][0]
    api("star", id=song["id"], albumId=album["id"], artistId=album["artistId"].removeprefix("ar-"))
    result = api("getStarred2")["starred2"]
    assert [names(result["song"], "title"), names(result["album"]), names(result["artist"])] == [
        ["Dos"], ["Canción"], ["The Ñandú"]]
    first = result["song"][0]["starred"]
    api("star", id=song["id"])
    assert api("getSong", id=song["id"])["song"]["starred"] == first
    api("setRating", id=song["id"], rating=5)
    assert api("getSong", id=song["id"])["song"]["userRating"] == 5
    assert not any(ana("getStarred2")["starred2"].values())
    assert "userRating" not in ana("getSong", id=song["id"])["song"]
    api("setRating", id=song["id"], rating=0)
    assert "userRating" not in api("getSong", id=song["id"])["song"]
    api("unstar", id=song["id"], albumId=album["id"])
    result = api("getStarred2")["starred2"]
    assert not result["song"] and not result["album"] and result["artist"]
    api("star", id=song["parent"])
    assert names(api("getStarred")["starred"]["album"], "title") == ["Canción"]
    assert api.error("star") == 10 and api.error("star", id="999") == 70
    assert api.error("setRating", id=song["id"], rating="6") == 0


def test_plays(api, ana):
    song = songs(api)["Dos"]
    assert song["playCount"] == 0
    api("scrobble", id=song["id"], submission="false")
    playing, = ana("getNowPlaying")["nowPlaying"]["entry"]
    assert (playing["title"], playing["username"], playing["minutesAgo"]) == ("Dos", "leo", 0)
    assert songs(api)["Dos"]["playCount"] == 0
    other = songs(api)["Uno"]
    response = api.http.get("/rest/scrobble", params=[
        *LOGIN.items(), ("id", song["id"]), ("id", other["id"]), ("id", song["id"]),
        ("time", "1000000000000"), ("time", "x")])
    assert 'status="ok"' in response.text
    assert (songs(api)["Dos"]["playCount"], songs(api)["Uno"]["playCount"]) == (2, 1)
    assert names(api("getTopSongs", artist="the Ñandú")["topSongs"]["song"], "title") == ["Dos", "Uno"]
    assert api.error("scrobble", id="999") == 70


def test_play_queue(api, ana):
    assert "playQueue" not in api("getPlayQueue")
    one, two = songs(api)["Uno"]["id"], songs(api)["Dos"]["id"]
    api.http.post("/rest/savePlayQueue", data={
        **LOGIN, "id": [one, two, one], "current": two, "position": "1234"})
    result = api("getPlayQueue")["playQueue"]
    assert names(result["entry"], "id") == [one, two, one]
    assert (result["current"], result["position"], result["changedBy"]) == (two, 1234, "test")
    assert "playQueue" not in ana("getPlayQueue")
    api("savePlayQueue")
    assert "playQueue" not in api("getPlayQueue")


def test_editing_playlists(api, ana, library, music):
    all_songs = songs(api)
    one, two, loose = (all_songs[t]["id"] for t in ("Uno", "Dos", "Suelta & <rara>"))
    made = api("createPlaylist", name="Mía", songId=[one, loose, two, one])["playlist"]
    assert names(made["entry"], "id") == [one, loose, two, one] and made["public"] is False
    number = made["id"]
    assert ana("getPlaylist", id=number)["error"]["code"] == 70
    api("updatePlaylist", playlistId=number, public="true", comment="ñ", name="Otra")
    assert ana("getPlaylist", id=number)["playlist"]["comment"] == "ñ"
    for call, params in (("updatePlaylist", {"playlistId": number, "name": "x"}),
                         ("createPlaylist", {"playlistId": number}), ("deletePlaylist", {"id": number})):
        assert ana(call, **params)["error"]["code"] == 50

    # The app never saw the missing song, so the indexes must skip it.
    (music / "suelta.wav").rename(music.parent / "fuera.wav")
    Scanner(library).run()
    api("updatePlaylist", playlistId=number, songIndexToRemove=[1, 9], songIdToAdd=[two, two])
    assert names(api("getPlaylist", id=number)["playlist"]["entry"], "id") == [one, one, two, two]
    (music.parent / "fuera.wav").rename(music / "suelta.wav")
    Scanner(library).run()
    result = api("getPlaylist", id=number)["playlist"]
    assert names(result["entry"], "id") == [one, loose, one, two, two]
    assert (result["name"], result["public"]) == ("Otra", True)

    api("createPlaylist", playlistId=number, songId=[two])
    assert names(api("getPlaylist", id=number)["playlist"]["entry"], "id") == [two]
    assert api.error("createPlaylist", name="x", songId="999") == 70
    assert api.error("createPlaylist") == 10
    api("deletePlaylist", id=number)
    assert api("getPlaylists")["playlists"]["playlist"] == []


def test_permissions(api, ana, library, tmp_path):
    make_song(tmp_path / "otra" / "Grupo" / "Disco" / "x.wav", title="Secreta", artist="Grupo",
              album="Canción", album_artist="The Ñandú", genre="Secreto")
    manage.add_folder(library, str(tmp_path / "otra"))
    Scanner(library).run()
    secret = songs(api)["Secreta"]
    calls = [("getArtists", {}), ("getGenres", {}), ("search3", {"query": ""}), ("search2", {"query": ""}),
             ("getRandomSongs", {"size": 99}), ("getAlbumList", {"type": "newest"}),
             ("getSongsByGenre", {"genre": "Secreto"}), ("getAlbum", {"id": secret["albumId"]}),
             ("getStarred2", {}), ("getStarred", {}), ("getPlayQueue", {}), ("getNowPlaying", {}),
             ("getTopSongs", {"artist": "Grupo"})]
    ana("star", id=[secret["id"], secret["parent"]])
    ana("savePlayQueue", id=secret["id"], current=secret["id"])
    ana("scrobble", id=secret["id"])
    ana("scrobble", id=secret["id"], submission="false")
    seen = [name for name, params in calls if "Secret" in str(ana(name, **params)) or "Disco" in str(
        ana(name, **params))]
    assert set(seen) >= {name for name, _ in calls} - {"getArtists"}
    with library.write() as conn:
        conn.execute("UPDATE user SET all_folders = 0 WHERE name = 'ana'")
        conn.execute("INSERT INTO user_folder SELECT id, 1 FROM user WHERE name = 'ana'")
    for name, params in calls:
        text = str(ana(name, **params))
        assert "Secret" not in text and "Disco" not in text and secret["id"] not in names(
            ana("search3", query="", songCount=99)["searchResult3"]["song"], "id"), name
    assert ana("getAlbum", id=secret["albumId"])["album"]["songCount"] == 3
    assert api("getAlbum", id=secret["albumId"])["album"]["songCount"] == 4
    for name in ("star", "scrobble", "savePlayQueue", "download"):
        assert ana(name, id=secret["id"])["error"]["code"] == 70, name
    assert ana("createPlaylist", name="x", songId=secret["id"])["error"]["code"] == 70
    # One folder at a time, when the app asks for it.
    assert names(api("search3", query="", musicFolderId=2)["searchResult3"]["song"], "title") == ["Secreta"]


def test_user_and_download(api, ana, music):
    user = api("getUser", username="leo")["user"]
    assert user["downloadRole"] and not user["adminRole"] and user["folder"] == [1]
    assert ana("getUser", username="leo")["error"]["code"] == 50
    assert api("getLicense")["license"]["valid"] is True
    response = api.raw("download", id=songs(api)["Suelta & <rara>"]["id"])
    assert response.content == (music / "suelta.wav").read_bytes()
    assert "suelta.wav" in response.headers["content-disposition"]


def test_encoded_passwords(api, library):
    manage.add_user(library, "eva", "ñu" * 5)
    for encoded, status in (("c3b175" * 5, "ok"), ("F175" * 5, "ok"), ("zz", "failed"), ("75", "failed")):
        text = api.http.get("/rest/ping", params={**LOGIN, "u": "eva", "p": "enc:" + encoded}).text
        assert f'status="{status}"' in text


def test_deleting_items_cleans_user_data(api, library):
    song = songs(api)["Dos"]
    api("star", id=song["id"], albumId=song["albumId"])
    api("savePlayQueue", id=song["id"], current=song["id"])
    manage.remove(library, "music_folder", 1)
    with library.connect() as conn:
        assert conn.execute("SELECT count(*) FROM user_item WHERE media_id > 0").fetchone()[0] == 0
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    assert api("getPlayQueue")["playQueue"]["entry"] == []


@pytest.mark.skipif(not AIRSONIC.is_dir(), reason="Airsonic Advanced is not checked out")
def test_xml_matches_schema_and_json(api, library):
    import xmlschema
    schema = xmlschema.XMLSchema(
        AIRSONIC / "subsonic-rest-api/src/main/resources/subsonic-rest-api.xsd")
    song = songs(api)["Dos"]
    api("star", id=[song["id"], song["parent"]], albumId=song["albumId"], artistId=song["artistId"])
    api("setRating", id=song["id"], rating=3)
    api("scrobble", id=song["id"])
    api("scrobble", id=song["id"], submission="false")
    api("savePlayQueue", id=song["id"], current=song["id"])
    api("createPlaylist", name="P", songId=song["id"])
    for name, params in [
        ("getLicense", {}), ("getUser", {"username": "leo"}), ("getArtists", {}), ("getGenres", {}),
        ("getArtist", {"id": song["artistId"]}), ("getAlbum", {"id": song["albumId"]}),
        ("getAlbumList", {"type": "newest"}), ("getAlbumList2", {"type": "newest"}),
        ("getRandomSongs", {"size": 0}), ("getSongsByGenre", {"genre": "Rock"}),
        ("getTopSongs", {"artist": "The Ñandú"}), ("search2", {"query": "nandu"}),
        ("search3", {"query": "nandu"}), ("getStarred", {}), ("getStarred2", {}),
        ("getNowPlaying", {}), ("getPlayQueue", {}), ("getPlaylist", {"id": 1}), ("getIndexes", {}),
        ("getMusicDirectory", {"id": song["parent"]}), ("getArtistInfo", {"id": 1}),
        ("getArtistInfo2", {"id": 1}), ("getAlbumInfo2", {"id": 1}), ("getSimilarSongs", {"id": 1}),
        ("getSimilarSongs2", {"id": 1}), ("getLyrics", {}),
    ]:
        text = api.raw(name, **params).text
        schema.validate(text)
        assert sorted(flatten_xml(ElementTree.fromstring(text))) == sorted(
            flatten(api(name, **params))), name
