import sqlite3
import time

import pytest
from conftest import LOGIN, make_song
from starlette.testclient import TestClient

from neondeck_server import admin, db, manage
from neondeck_server.app import create_app
from neondeck_server.config import Config
from neondeck_server.db import Database
from neondeck_server.limiter import LoginLimiter
from neondeck_server.scanner import Scanner

PASSWORD = "admin password"


class AdminClient:
    def __init__(self, http):
        self.http = http
        self.csrf = ""

    def __call__(self, method, path, status=200, /, **body):
        options = {} if method == "GET" else {"json": body}
        response = self.http.request(
            method, f"/admin/api/{path}", headers={"X-CSRF-Token": self.csrf}, **options)
        assert response.status_code == status, response.text
        return response.json()

    def login(self):
        self.csrf = self("POST", "login", password=PASSWORD)["csrf"]
        return self

    def idle(self):
        scanner = self.http.app.state.scanner
        end = time.time() + 20
        while scanner.scanning and time.time() < end:
            time.sleep(0.02)
        assert not scanner.scanning


@pytest.fixture
def http(library, config):
    admin.set_admin_password(library, PASSWORD)
    with TestClient(create_app(config, scan_on_start=False), base_url="http://localhost",
                    client=("127.0.0.1", 5000)) as client:
        yield client


@pytest.fixture
def panel(http):
    return AdminClient(http).login()


def music_api(http, name, user="leo", password="secreto-largo", **params):
    query = {**LOGIN, "u": user, "p": password, "f": "json", **params}
    return http.get(f"/rest/{name}", params=query).json()["subsonic-response"]


def test_login_and_session(http):
    panel = AdminClient(http)
    assert panel("GET", "session") == {"configured": True, "csrf": None}
    panel("GET", "status", 401)
    panel("POST", "login", 401, password="secreto-largo")  # A music password.
    panel("POST", "login", 400)
    panel.login()
    cookie = http.cookies.jar._cookies["localhost.local"]["/admin"]["neondeck_admin"]
    assert cookie.has_nonstandard_attr("HttpOnly")
    assert panel("GET", "session")["csrf"] == panel.csrf
    token, panel.csrf = panel.csrf, "x"
    panel("POST", "scan", 403)
    panel.csrf = token
    panel("POST", "logout")
    panel("GET", "status", 401)


def test_every_action_needs_a_session(http):
    app = http.app
    anonymous = AdminClient(http)
    actions = next(r for r in app.routes if getattr(r, "path", "") == "/admin/api/{path:path}")
    for method, resource, item in actions.endpoint.__self__.actions:
        anonymous(method, f"{resource}/1" if item else resource, 401)


def test_only_json_bodies(http):
    assert http.post("/admin/api/login", data={"password": PASSWORD}).status_code == 415
    for data in ("[]", "{", '{"password": 5}', "[" * 50000):
        response = http.post("/admin/api/login", content=data,
                             headers={"Content-Type": "application/json"})
        assert response.status_code == 400


def test_login_attempts_are_limited(http):
    panel = AdminClient(http)
    for _ in range(5):
        panel("POST", "login", 401, password="no")
    panel("POST", "login", 429, password=PASSWORD)
    # Music users are counted separately.
    assert music_api(http, "ping")["status"] == "ok"
    for _ in range(10):
        assert music_api(http, "ping", password="no")["error"]["code"] == 40
    error = music_api(http, "ping")["error"]
    assert error["code"] == 0 and "Too many" in error["message"]


def test_limiter_window():
    now = [0]
    limiter = LoginLimiter(lambda: now[0])
    keys = [(("a",), 2)]
    limiter.failed(keys)
    assert not limiter.blocked(keys)
    limiter.failed(keys)
    assert limiter.blocked(keys) and not limiter.blocked([(("b",), 2)])
    now[0] = 601
    assert not limiter.blocked(keys)


def test_changing_password_closes_sessions(panel):
    panel("POST", "password", 400, current="no", password="another password")
    panel("POST", "password", 400, current=PASSWORD, password="short")
    panel("POST", "password", current=PASSWORD, password="another password")
    panel("GET", "status", 401)


@pytest.mark.parametrize("peer,headers,options,allowed", [
    ("127.0.0.1", {}, {}, True),
    ("127.0.0.1", {"X-Forwarded-For": "192.168.1.9"}, {}, True),
    ("127.0.0.1", {"X-Forwarded-For": "8.8.8.8"}, {}, False),
    # Whatever the visitor wrote comes before the address added by the proxy.
    ("127.0.0.1", {"X-Forwarded-For": "192.168.1.9, 8.8.8.8"}, {}, False),
    ("127.0.0.1", {"X-Forwarded-For": "nonsense"}, {}, False),
    ("127.0.0.1", {"X-Forwarded-For": "::ffff:192.168.1.9"}, {}, True),
    ("127.0.0.1", {"X-Forwarded-For": "[2001:db8::1]:99"}, {}, False),
    # A proxy that forgets the header must not make visitors look local.
    ("127.0.0.1", {"Host": "music.example.com"}, {}, False),
    ("127.0.0.1", {}, {"public_url": "https://music.example.com"}, False),
    ("127.0.0.1", {"X-Forwarded-For": "10.0.0.5"}, {"public_url": "https://music.example.com"}, True),
    # Without a local proxy the header is only a claim.
    ("8.8.8.8", {"X-Forwarded-For": "192.168.1.9"}, {}, False),
    ("192.168.1.9", {}, {"admin_networks": ("10.0.0.0/8",)}, False),
])
def test_only_from_local_network(library, config, peer, headers, options, allowed):
    for key, value in options.items():
        setattr(config, key, value)
    app = create_app(config, scan_on_start=False)
    with TestClient(app, base_url="http://localhost", client=(peer, 1)) as client:
        for path in ("/admin", "/admin/admin.js", "/admin/api/session"):
            status = client.get(path, headers=headers).status_code
            assert status == (200 if allowed else 403), path


def test_secure_cookie_behind_https_proxy(http):
    response = http.post("/admin/api/login", json={"password": PASSWORD}, headers={
        "X-Forwarded-For": "192.168.1.9", "X-Forwarded-Proto": "https"})
    cookie = response.headers["set-cookie"].lower()
    assert "secure" in cookie and "httponly" in cookie and "samesite=strict" in cookie


def test_page_headers(http):
    response = http.get("/admin")
    assert response.status_code == 200 and "script-src 'self'" in response.headers[
        "content-security-policy"]
    assert http.get("/admin/admin.py").status_code == 404
    assert http.get("/admin/..%2fadmin.py").status_code == 404


def test_user_management(panel, http):
    panel("POST", "users", name="ana", password="contraseña uno")
    panel("POST", "users", 400, name="ANA", password="contraseña uno")
    ana = next(u for u in panel("GET", "users")["users"] if u["name"] == "ana")
    assert "password" not in ana
    path = f"users/{ana['id']}"
    assert music_api(http, "ping", "ana", "contraseña uno")["status"] == "ok"
    panel("PATCH", path, password="contraseña dos")
    assert music_api(http, "ping", "ana", "contraseña uno")["status"] == "failed"
    panel("PATCH", path, enabled=False)
    assert music_api(http, "ping", "ana", "contraseña dos")["error"]["code"] == 40
    panel("PATCH", path, 400, enabled="no")
    panel("PATCH", path, 400, folders=[99])
    panel("DELETE", path)
    panel("DELETE", path, 404)


def test_folder_permissions_apply_everywhere(panel, http, library, music, tmp_path):
    make_song(tmp_path / "otra" / "Grupo" / "Disco" / "x.wav", title="Secreta", artist="Grupo",
              album="Disco")
    (tmp_path / "otra" / "Grupo" / "Disco" / "cover.jpg").write_bytes(
        (music / "The Ñandú" / "Canción" / "cover.jpg").read_bytes())
    panel("POST", "folders", path=str(tmp_path / "otra"))
    panel.idle()
    file = tmp_path / "l.m3u"
    file.write_text("otra/Grupo/Disco/x.wav\nmusic/suelta.wav", encoding="utf-8")
    manage.import_m3u(library, str(file), "leo", public=True)
    with library.connect() as conn:
        song = conn.execute("SELECT * FROM media_file WHERE title = 'Secreta'").fetchone()
        artist = conn.execute("SELECT id FROM artist WHERE name = 'Grupo'").fetchone()[0]
    manage.add_user(library, "ana", "x" * 10)
    ana = next(u for u in panel("GET", "users")["users"] if u["name"] == "ana")

    def visible():
        def ask(name, **params):
            return music_api(http, name, "ana", "x" * 10, **params)
        covers = [song["parent_id"], song["id"], f"al-{song['album_id']}", f"ar-{artist}"]
        images = [http.get("/rest/getCoverArt", params={**LOGIN, "u": "ana", "p": "x" * 10, "id": i})
                  .headers["content-type"] == "image/jpeg" for i in covers]
        stream = http.get("/rest/stream", params={**LOGIN, "u": "ana", "p": "x" * 10, "id": song["id"]})
        return {
            "folder" : len(ask("getMusicFolders")["musicFolders"]["musicFolder"]) == 2,
            "index": "Grupo" in str(ask("getIndexes")),
            "index by folder": "Grupo" in str(ask("getIndexes", musicFolderId=song["folder_id"])),
            "directory": ask("getMusicDirectory", id=song["parent_id"])["status"] == "ok",
            "song": ask("getSong", id=song["id"])["status"] == "ok",
            "stream": stream.headers["content-type"] == "audio/wav",
            "playlist": "Secreta" in str(ask("getPlaylist", id=1)),
            "count": ask("getPlaylists")["playlists"]["playlist"][0]["songCount"] == 2,
            "covers": any(images), "all covers": all(images),
        }

    assert all(visible().values())
    panel("PATCH", f"users/{ana['id']}", all_folders=False, folders=[1])
    assert not any(visible().values())
    panel("PATCH", f"users/{ana['id']}", folders=[1, song["folder_id"]])
    assert all(visible().values())
    panel("PATCH", f"folders/{song['folder_id']}", enabled=False)
    assert not any(visible().values())


def test_folder_management(panel, http, music, tmp_path):
    panel("POST", "folders", 400, path="relative")
    panel("POST", "folders", 400, path=str(music))
    changed = music_api(http, "getIndexes")["indexes"]["lastModified"]
    time.sleep(0.01)
    panel("PATCH", "folders/1", name="Casa")
    folder = panel("GET", "folders")["folders"][0]
    assert (folder["name"], folder["songs"], folder["enabled"]) == ("Casa", 5, True)
    assert "indexes" in music_api(http, "getIndexes", ifModifiedSince=changed)
    panel("DELETE", "folders/1")
    assert panel("GET", "status")["totals"]["songs"] == 0
    assert (music / "suelta.wav").exists()


def test_scan_purge_and_settings(panel, music):
    (music / "suelta.wav").unlink()
    panel("POST", "scan")
    panel.idle()
    status = panel("GET", "status")
    assert status["totals"]["missing"] == 1 and status["last_result"]["missing"] == 1
    panel.http.app.state.scanner.scanning = True
    panel("POST", "purge", 409)
    panel("DELETE", "folders/1", 409)
    panel.http.app.state.scanner.scanning = False
    assert panel("POST", "purge") == {"songs": 1}
    assert panel("GET", "status")["totals"]["missing"] == 0
    panel("PATCH", "settings", scan_interval_hours=6)
    assert panel("GET", "status")["scan_interval_hours"] == 6
    for bad in (-1, 721, True, "6"):
        panel("PATCH", "settings", 400, scan_interval_hours=bad)


def test_folder_added_during_a_scan_is_scanned_after_it(library, tmp_path, monkeypatch):
    make_song(tmp_path / "otra" / "x.wav", title="X")
    scanner = Scanner(library)
    original = scanner._scan
    runs = []

    def scan():
        runs.append(1)
        if len(runs) == 1:
            manage.add_folder(library, str(tmp_path / "otra"))
            assert scanner.start(again=True) is False
        return original()
    monkeypatch.setattr(scanner, "_scan", scan)
    scanner.start()
    scanner._thread.join(20)
    assert len(runs) == 2 and not scanner.scanning


def test_damaged_files_are_listed_for_review(panel, library, music, monkeypatch):
    assert panel("GET", "review") == {"total": 0, "songs": []}
    (music / "vacía.mp3").write_bytes(b"")
    (music / "página.mp3").write_bytes(b"<html>404</html>")
    (music / "normal.mka").write_bytes(b"not readable by Mutagen")
    Scanner(library).run()
    found = panel("GET", "review")
    assert found["total"] == 2
    assert {(song["path"], song["size"], song["reason"]) for song in found["songs"]} == {
        (str(music / "vacía.mp3"), 0, "Empty file"),
        (str(music / "página.mp3"), 16, "No audio recognized")}
    monkeypatch.setattr(admin, "MAX_REVIEW", 1)
    limited = panel("GET", "review")
    assert limited["total"] == 2 and len(limited["songs"]) == 1

    make_song(music / "vacía.mp3", title="Arreglada")
    (music / "página.mp3").unlink()
    Scanner(library).run()
    assert panel("GET", "review")["total"] == 0


def test_radio_management(panel):
    panel("POST", "radios", name="A", stream_url="http://a.test/live")
    panel("POST", "radios", name="B", stream_url="https://b.test/live")
    panel("POST", "radios", 400, name="C", stream_url="file:///x")
    a, b = panel("GET", "radios")["radios"]
    assert (a["relayed"], b["relayed"]) == (True, False)
    panel("PATCH", f"radios/{a['id']}", relayed=False, name="Z")
    panel("PATCH", f"radios/{a['id']}", 400, stream_url="javascript:1")
    assert panel("GET", "radios")["radios"][1] == {**a, "relayed": False, "name": "Z"}
    panel("DELETE", f"radios/{a['id']}")


def test_certificate_errors_are_reported(config):
    assert "Cannot check" in admin.read_certificate("https://127.0.0.1:9")["error"]


def test_upgrade_from_first_schema(tmp_path):
    path = tmp_path / "library.db"
    conn = sqlite3.connect(path)
    conn.executescript(db.SCHEMA)
    conn.executescript("""
        INSERT INTO user (name, password) VALUES ('leo', 'x');
        INSERT INTO radio (name, stream_url) VALUES ('A', 'http://a'), ('B', 'https://b');
        PRAGMA user_version = 1;""")
    conn.close()
    database = Database(path)
    with database.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        user = conn.execute("SELECT * FROM user").fetchone()
        assert (user["enabled"], user["all_folders"]) == (1, 1)
        assert [r["relayed"] for r in conn.execute("SELECT * FROM radio ORDER BY id")] == [1, 0]
    database.close()
    backup, = tmp_path.glob("library-schema1-*.db")
    conn = sqlite3.connect(backup)
    assert conn.execute("SELECT name FROM user").fetchone() == ("leo",)
    conn.close()
    Database(path).close()
    assert len(list(tmp_path.glob("library-schema*"))) == 1
