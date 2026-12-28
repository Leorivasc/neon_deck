"""Protections that matter when the server is reachable from the internet."""

import contextlib
import logging
import socket
import threading
import time

import pytest
import uvicorn
from conftest import LOGIN
from starlette.testclient import TestClient

from neondeck_server import client, manage, protocol
from neondeck_server.app import create_app

FORM = {"Content-Type": "application/x-www-form-urlencoded"}


@pytest.fixture
def port(library, config):
    server = uvicorn.Server(uvicorn.Config(
        create_app(config, scan_on_start=False), port=0, log_config=None,
        server_header=False, http=protocol.LimitedProtocol))
    thread = threading.Thread(target=server.run)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    yield server.servers[0].sockets[0].getsockname()[1]
    server.should_exit = True
    thread.join()


def closed_after(connection, seconds, keep_sending=b""):
    """Seconds until the server closes the connection, or None."""
    start = time.monotonic()
    connection.settimeout(0.1)
    while time.monotonic() - start < seconds:
        try:
            if keep_sending:
                connection.sendall(keep_sending)
            if not connection.recv(65536):
                return time.monotonic() - start
        except TimeoutError:
            continue
        except OSError:
            return time.monotonic() - start
    return None


@pytest.mark.parametrize("sent,more", [
    (b"", b""), (b"GET / HTTP/1.1\r\nHost: x\r\n", b""), (b"GET / HTTP/1.1\r\n", b"A: b\r\n"),
    (b"GET /none HTTP/1.1\r\nHost: x\r\nContent-Length: 99999\r\n\r\n", b"a")])
def test_unfinished_requests_are_closed(port, monkeypatch, sent, more):
    monkeypatch.setattr(protocol, "REQUEST_SECONDS", 0.5)
    with socket.create_connection(("127.0.0.1", port)) as connection:
        connection.sendall(sent)
        assert closed_after(connection, 4, more) is not None


def test_a_slow_answer_is_not_cut(port, monkeypatch, library):
    monkeypatch.setattr(protocol, "REQUEST_SECONDS", 0.3)
    original = manage.Database.connect

    @contextlib.contextmanager
    def slow(self):
        time.sleep(1)
        with original(self) as conn:
            yield conn
    monkeypatch.setattr(manage.Database, "connect", slow)
    query = "&".join(f"{key}={value}" for key, value in LOGIN.items())
    with socket.create_connection(("127.0.0.1", port), timeout=5) as connection:
        for _ in range(2):  # The same connection serves another request.
            connection.sendall(f"GET /rest/ping?{query} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            assert b'status="ok"' in read_answer(connection)


def read_answer(connection):
    data = b""
    while b"</subsonic-response>" not in data and b" />" not in data:
        chunk = connection.recv(65536)
        assert chunk
        data += chunk
    return data


@pytest.mark.parametrize("address,limit,name", [
    ("8.8.8.8", 3, "MAX_PER_CLIENT"), (None, 3, "MAX_CONNECTIONS")])
def test_connection_limits(port, monkeypatch, address, limit, name):
    monkeypatch.setattr(protocol, "network_of", lambda _: address)
    monkeypatch.setattr(protocol, name, limit)
    with contextlib.ExitStack() as stack:
        def connect():
            return stack.enter_context(socket.create_connection(("127.0.0.1", port)))
        first = [connect() for _ in range(limit)]
        time.sleep(0.2)
        assert closed_after(connect(), 2) is not None
        assert closed_after(first[0], 0.3) is None
        first[0].close()
        time.sleep(0.2)
        assert closed_after(connect(), 0.3) is None


def test_network_of():
    assert [protocol.network_of(item) for item in (
        "127.0.0.1", "::1", "::ffff:127.0.0.1", "", "8.8.8.8", "::ffff:8.8.8.8", "2001:db8::5")] == [
        None, None, None, None, "8.8.8.8", "8.8.8.8", "2001:db8::/64"]


def test_forms_are_limited(api):
    def send(body):
        return api.http.post("/rest/ping", content=body, headers=FORM).text
    login = "&".join(f"{key}={value}" for key, value in LOGIN.items())
    assert 'status="ok"' in send(login + "&songId=123456" * 20_000)
    assert "Too many parameters" in send(b"a&" * 100_000)
    assert "Request too large" in send(b"a" * 600_000)


def test_passwords_have_a_minimum_length(library):
    with pytest.raises(manage.ManageError):
        manage.add_user(library, "ana", "123456789")
    with pytest.raises(manage.ManageError):
        manage.set_password(library, "leo", "123456789")
    manage.set_password(library, "leo", "1234567890")


def test_failed_logins_are_logged_without_secrets(api, caplog):
    with caplog.at_level(logging.WARNING):
        api("ping", p="equivocada")
        api("ping", u="una-clave", p="equivocada")
    assert [record.getMessage() for record in caplog.records] == [
        "Failed login from unknown, user leo", "Failed login from unknown, user unknown"]


def test_router_address_cannot_open_admin(library, config, tmp_path, monkeypatch):
    table = tmp_path / "route"
    table.write_text("Iface Destination Gateway Flags\neth0 00000000 0101A8C0 0003\n"
                     "eth0 0001A8C0 00000000 0001\n")
    monkeypatch.setattr(client.sys, "byteorder", "little")
    assert client.router_addresses(table) == {"192.168.1.1"}
    assert client.router_addresses(tmp_path / "none") == set()
    monkeypatch.setattr(client, "router_addresses", lambda: {"192.168.1.1"})
    with TestClient(create_app(config, scan_on_start=False), base_url="http://localhost",
                    client=("127.0.0.1", 1)) as http:
        def status(address):
            return http.get("/admin", headers={"X-Forwarded-For": address}).status_code
        assert (status("192.168.1.1"), status("192.168.1.9")) == (403, 200)
        config.admin_networks = ("192.168.1.1/32",)
        assert (status("192.168.1.1"), status("192.168.1.9")) == (200, 403)


def test_cover_of_a_private_playlist(api, library):
    song = api("search3", query="", songCount=500)["searchResult3"]["song"]
    song = next(item for item in song if item.get("coverArt"))
    playlist = api("createPlaylist", name="Privada", songId=song["id"])["playlist"]
    manage.add_user(library, "ana", "x" * 10)
    ana = {"u": "ana", "p": "x" * 10, "id": f"pl-{playlist['id']}"}
    assert api.raw("getCoverArt", id=ana["id"]).headers["content-type"].startswith("image/")
    assert api.error("getCoverArt", **ana) == 70
    api("updatePlaylist", playlistId=playlist["id"], public="true")
    assert api.raw("getCoverArt", **ana).headers["content-type"].startswith("image/")


def test_radio_numbers(api):
    for number in ("1" * 5000, "x", "-1", "٣"):
        assert api.http.get(f"/radio/{number}/live").status_code == 403


def test_headers(library, config):
    def headers():
        with TestClient(create_app(config, scan_on_start=False)) as http:
            return http.get("/").headers
    plain = headers()
    assert plain["x-frame-options"] == "SAMEORIGIN" and "strict-transport-security" not in plain
    config.public_url = "https://music.example.com"
    assert "max-age" in headers()["strict-transport-security"]
