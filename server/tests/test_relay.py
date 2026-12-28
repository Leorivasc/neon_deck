import json
import socketserver
import threading
from urllib.parse import urlsplit

import pytest
from conftest import LOGIN
from starlette.testclient import TestClient

from neondeck_server import manage
from neondeck_server.app import create_app
from neondeck_server.upstream import is_public

AUDIO = bytes(range(256)) * 200
STATUS = {"icestats": {"source": [
    {"listenurl": "http://internal:8000/other", "title": "No"},
    {"listenurl": "http://internal:8000/live", "artist": "Los Tres", "title": "Pájaros"}]}}
ANSWERS = {
    "/live": b"HTTP/1.0 200 OK\r\nContent-Type: audio/mpeg\r\n\r\n" + AUDIO,
    "/icy": b"ICY 200 OK\r\nicy-name: x\r\n\r\n" + AUDIO,
    "/chunked": b"HTTP/1.1 200 OK\r\nContent-Type: audio/aac\r\nTransfer-Encoding: chunked\r\n\r\n"
                b"5\r\nhello\r\n3;x=1\r\nyou\r\n0\r\n\r\n",
    "/list": b"HTTP/1.0 200 OK\r\nContent-Type: audio/x-mpegurl\r\n\r\nhttp://x",
    "/html": b"HTTP/1.0 200 OK\r\nContent-Type: text/html\r\n\r\n<script>",
    "/gone": b"HTTP/1.0 404 Not Found\r\n\r\n",
    "/bad": b"nonsense\r\n\r\n",
    "/moved": b"HTTP/1.0 302 Found\r\nLocation: /live\r\n\r\n",
    "/loop": b"HTTP/1.0 302 Found\r\nLocation: /loop\r\n\r\n",
    "/private": b"HTTP/1.0 302 Found\r\nLocation: http://localhost:PORT/live\r\n\r\n",
    "/file": b"HTTP/1.0 302 Found\r\nLocation: file:///etc/passwd\r\n\r\n",
    "/status-json.xsl": b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n"
                        + json.dumps(STATUS).encode(),
}


@pytest.fixture
def station():
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            path = self.rfile.readline().split()[1].decode()
            while self.rfile.readline().strip():
                pass
            self.wfile.write(ANSWERS[path].replace(b"PORT", str(port).encode()))

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{port}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def http(library, config):
    with TestClient(create_app(config, scan_on_start=False)) as client:
        yield client


def relay_url(http, library, address):
    manage.add_radio(library, "R", address, relayed=True)
    response = http.get("/rest/getInternetRadioStations", params={**LOGIN, "f": "json"}).json()
    url = response["subsonic-response"]["internetRadioStations"]["internetRadioStation"][-1]["streamUrl"]
    parts = urlsplit(url)
    return f"{parts.path}?{parts.query}"


@pytest.mark.parametrize("path,kind,body", [
    ("/live", "audio/mpeg", AUDIO), ("/icy", "audio/mpeg", AUDIO),
    ("/chunked", "audio/aac", b"helloyou"), ("/moved", "audio/mpeg", AUDIO)])
def test_relays_audio(http, library, station, path, kind, body):
    response = http.get(relay_url(http, library, station + path))
    assert (response.status_code, response.headers["content-type"]) == (200, kind)
    assert response.content == body
    assert response.headers["access-control-allow-origin"] == "*"


@pytest.mark.parametrize("path,text", [
    ("/list", "playlist file"), ("/html", "not return audio"), ("/gone", "error 404"),
    ("/bad", "Cannot connect"), ("/loop", "Too many redirects"),
    ("/private", "private address"), ("/file", "unsupported address")])
def test_refuses_what_is_not_a_station(http, library, station, path, text):
    response = http.get(relay_url(http, library, station + path))
    assert response.status_code == 502 and text in response.text
    assert response.headers["content-type"].startswith("text/plain")


def test_status(http, library, station):
    url = relay_url(http, library, station + "/live")
    source = http.get(url.replace("/live", "/status-json.xsl")).json()["icestats"]["source"]
    assert (source["artist"], source["title"]) == ("Los Tres", "Pájaros")
    assert urlsplit(source["listenurl"]).path == "/radio/1/live"
    other = relay_url(http, library, station + "/icy")
    assert http.get(other.replace("/live", "/status-json.xsl")).status_code == 404


def test_signature(http, library, station):
    url = relay_url(http, library, station + "/live")
    second = relay_url(http, library, station + "/icy")
    query = url.partition("?")[2]
    bad = [url[:-1] + ("0" if url[-1] != "0" else "1"), "/radio/1/live", "/radio/1/live?user=1&sig=ñ",
           f"/radio/2/live?{query}", url.replace("user=1", "user=2"),
           url + "&url=http://localhost", f"/radio/{10**30}/live?{query}"]
    assert [http.get(item).status_code for item in bad] == [403, 403, 403, 403, 403, 200, 403]
    assert http.get(second).status_code == 200

    with library.write() as conn:
        conn.execute("UPDATE radio SET relayed = 0 WHERE id = 2")
    assert http.get(second).status_code == 403
    with library.write() as conn:
        conn.execute("UPDATE user SET enabled = 0")
    assert http.get(url).status_code == 403
    with library.write() as conn:
        conn.execute("UPDATE user SET enabled = 1, password = 'new'")
    assert http.get(url).status_code == 403


def test_public_url_is_used(library, config, station):
    config.public_url = "https://music.example.com"
    manage.add_radio(library, "R", station + "/live")
    with TestClient(create_app(config, scan_on_start=False)) as http:
        text = http.get("/rest/getInternetRadioStations", params=LOGIN).text
    assert 'streamUrl="https://music.example.com/radio/1/live?' in text


def test_private_addresses():
    private = ("127.0.0.1", "10.1.1.1", "192.168.1.1", "169.254.169.254", "::1", "fe80::1%3",
               "::ffff:127.0.0.1", "0.0.0.0", "100.64.0.1", "224.0.0.1")
    assert not any(is_public(item) for item in private)
    assert is_public("8.8.8.8") and is_public("2606:4700::1111")
