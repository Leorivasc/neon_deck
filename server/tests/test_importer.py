import hashlib
import http.server
import json
import threading
from urllib.parse import parse_qsl

import pytest
from test_cli import run

from neondeck_server import manage
from neondeck_server.importer import Source, SourceError, migrate, report


def song(path=None, **tags):
    return {"id": "9", **({"path": path} if path else {}), **tags}


PLAYLISTS = [
    {"id": 1, "name": "Mía", "owner": "admin", "public": False, "comment": "ñ", "entry": [
        song("the ñandú\\canción\\A.wav"),                                   # Case and separators.
        song("Other/place.mp3", artist="the ñandú", title="Dos", album="Canción", duration=2),
        song("nope.mp3", artist="Nadie", title="Nada"),
        song("suelta.wav"), song("suelta.wav")]},                            # Repeated song.
    {"id": 2, "name": "De Ana", "owner": "ana", "public": True, "entry": song("suelta.wav")},
    {"id": 3, "name": "De Eva", "owner": "eva", "public": "true", "entry": [song("suelta.wav")]},
    {"id": 4, "name": "Vacía", "owner": "admin", "entry": [song("nope.mp3")]},
    {"id": 5, "name": "Mía", "owner": "admin", "entry": [song("suelta.wav")]},
]
RADIOS = [{"name": "A", "streamUrl": "http://a.test/x", "homepageUrl": "javascript:1"},
          {"name": "B", "streamUrl": "https://b.test/x", "homePageUrl": "https://b.test"},
          {"name": "Again", "streamUrl": "http://a.test/x"},
          {"name": "Bad\x1b[2J", "streamUrl": "mms://c.test"}]


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        server = self.server
        query = dict(parse_qsl(self.rfile.read(int(self.headers["Content-Length"])).decode()))
        name = self.path.removeprefix("/rest/").removesuffix(".view")
        server.calls.append((name, query))
        if server.mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "https://other.test/rest/ping")
            self.end_headers()
            return
        if server.mode == "html":
            self.reply(b"<html>")
            return
        token = hashlib.md5(("clave ñ" + query.get("s", "")).encode()).hexdigest()
        code = None
        if int(query["v"].split(".")[1]) > server.minor:
            code = 30
        elif "t" in query and server.mode == "ldap":
            code = 41
        elif token != query.get("t") and query.get("p") != "enc:" + "clave ñ".encode().hex():
            code = 40
        elif name == "getInternetRadioStations" and server.mode == "no radio":
            code = 0
        body = {"status": "ok", "version": f"1.{server.minor}.0"}
        if code is not None:
            body |= {"status": "failed", "error": {"code": code, "message": f"error {code}"}}
        elif name == "getPlaylists":
            body["playlists"] = {"playlist": [{"id": p["id"], "name": p["name"]} for p in PLAYLISTS]}
        elif name == "getPlaylist":
            body["playlist"] = next(p for p in PLAYLISTS if str(p["id"]) == query["id"])
        elif name == "getStarred2":
            body["starred2"] = {
                "song": [song("suelta.wav"), song("nope.mp3")], "artist": {"name": "THE ñandú"},
                "album": [{"name": "canción", "artist": "The Ñandú"}, {"name": "?", "artist": "?"}]}
        elif name == "getInternetRadioStations":
            body["internetRadioStations"] = {"internetRadioStation": RADIOS}
        self.reply(json.dumps({"subsonic-response": body}).encode())

    def reply(self, data):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def other():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.mode, server.minor, server.calls = "", 16, []
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def source(other, password="clave ñ"):
    return Source(other.url + "/", "admin", password)


def contents(library):
    with library.connect() as conn:
        return [tuple(row) for row in conn.execute(
            """SELECT u.name, p.name, p.public, group_concat(m.title, '|' ORDER BY e.position)
               FROM playlist p JOIN user u ON u.id = p.user_id
               JOIN playlist_entry e ON e.playlist_id = p.id
               JOIN media_file m ON m.id = e.media_id GROUP BY p.id ORDER BY p.id""")]


EXPECTED = [("leo", "Mía", 0, "Tres|Dos|Suelta & <rara>|Suelta & <rara>"),
            ("ana", "De Ana", 1, "Suelta & <rara>"), ("leo", "De Eva", 1, "Suelta & <rara>"),
            ("leo", "Mía", 0, "Suelta & <rara>")]


def test_import_and_repeat(library, other):
    manage.add_user(library, "ana", "x" * 10)
    plan = migrate(library, source(other), "leo", dry_run=True)
    assert contents(library) == []
    text = report(plan, True)
    assert "Would import: 4 playlists, 3 favorites, and 2 stations" in text and "\x1b" not in text
    assert "not found: nope.mp3" in text and "Station skipped" in text

    migrate(library, source(other), "leo")
    assert contents(library) == EXPECTED
    with library.connect() as conn:
        assert [tuple(r) for r in conn.execute(
            "SELECT name, stream_url, homepage_url, relayed FROM radio ORDER BY id")] == [
            ("A", "http://a.test/x", None, 1), ("B", "https://b.test/x", "https://b.test", 0)]

    assert "Favorite not found: song nope.mp3" in text
    with library.connect() as conn:
        assert [tuple(r) for r in conn.execute("""
            SELECT m.title, a.name, r.name FROM user_item s LEFT JOIN media_file m ON m.id = s.media_id
            LEFT JOIN album a ON a.id = s.album_id LEFT JOIN artist r ON r.id = s.artist_id
            WHERE s.starred > 0 AND s.user_id = 1 ORDER BY s.id""")] == [
            ("Suelta & <rara>", None, None), (None, "Canción", None), (None, None, "The Ñandú")]

    with library.write() as conn:
        conn.execute("DELETE FROM playlist_entry WHERE playlist_id = 1 AND position > 0")
    changed = contents(library)
    plan = migrate(library, source(other), "leo")
    assert contents(library) == changed and not plan.radios and plan.known_radios == 3
    migrate(library, source(other), "leo", replace=True)
    assert contents(library) == EXPECTED


@pytest.mark.parametrize("minor,mode,plain", [(15, "", False), (12, "", True), (16, "ldap", True)])
def test_older_servers(library, other, minor, mode, plain):
    other.minor, other.mode = minor, mode
    migrate(library, source(other), "leo")
    assert contents(library)
    assert ("p" in other.calls[-1][1]) == plain


def test_problems(library, other, database):
    with pytest.raises(SourceError, match="error 40"):
        migrate(library, source(other, "mala"), "leo")
    with pytest.raises(manage.ManageError, match="--to"):
        migrate(library, source(other), "nadie")
    for mode, text in (("redirect", "https://other.test"), ("html", "Subsonic server")):
        other.mode = mode
        with pytest.raises(SourceError, match=text):
            migrate(library, source(other), "leo")
    with pytest.raises(SourceError, match="Cannot connect"):
        migrate(library, Source("http://127.0.0.1:9", "a", "b"), "leo")
    for url in ("localhost:4040", "ftp://x", "http://u:p@x", "http://x/?a=1"):
        with pytest.raises(SourceError):
            Source(url, "a", "b")
    other.mode = "no radio"
    plan = migrate(library, source(other), "leo")
    assert contents(library) and "getInternetRadioStations" in plan.problems[0]


def test_same_title_in_other_album_needs_to_be_unambiguous(library, other):
    from neondeck_server.importer import SongMatcher
    with library.connect() as conn:
        matcher = SongMatcher(conn)
        base = {"artist": "The Ñandú", "title": "Dos"}
        assert matcher.find({**base, "album": "Grandes éxitos"})
        assert not matcher.find({**base, "album": "Canción", "duration": 200})
        conn_rows = matcher.by_tags["the ñandú", "dos"]
        conn_rows.append(conn_rows[0])
        assert not matcher.find({**base, "album": "Grandes éxitos"})


def test_command(tmp_path, library, config, other):
    file = tmp_path / "c.toml"
    file.write_text(f"data_dir = {json.dumps(str(config.data_dir))}")
    args = ("import", "--url", other.url, "--user", "admin", "--to", "leo", "--password-stdin")
    result = run(file, *args, "--dry-run", stdin="clave ñ\n".encode())
    assert result.returncode == 0 and b"Nothing was changed" in result.stdout, result.stderr
    assert contents(library) == []
    assert run(file, *args, stdin=b"mala\n").returncode == 1
    assert b"Imported: 4" in run(file, *args, stdin="clave ñ\n".encode()).stdout
    assert all("clave" not in str(query) for _, query in other.calls)
