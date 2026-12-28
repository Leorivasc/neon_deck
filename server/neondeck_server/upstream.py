"""Small HTTP client for radio stations.

Radio servers need two things general clients do not offer together: accepting
the old "ICY 200 OK" status line, and checking the address actually used, so a
redirect cannot reach the private network.
"""

import asyncio
import ipaddress
import socket
import ssl
from urllib.parse import quote, urljoin, urlsplit

CONNECT_TIMEOUT = 10
READ_TIMEOUT = 30
MAX_REDIRECTS = 5
CHUNK = 16 * 1024


class UpstreamError(Exception):
    pass


class Upstream:
    """An open response. Always call close()."""

    def __init__(self, status: int, headers: dict[str, str], reader, writer):
        self.status = status
        self.headers = headers
        self._reader = reader
        self._writer = writer

    async def chunks(self):
        chunked = "chunked" in self.headers.get("transfer-encoding", "").lower()
        while True:
            try:
                async with asyncio.timeout(READ_TIMEOUT):
                    if chunked:
                        size = int((await self._reader.readline()).partition(b";")[0], 16)
                        if not 0 <= size <= 2**24:
                            raise ValueError("Invalid chunk")
                        data = await self._reader.readexactly(size)
                        await self._reader.readline()
                    else:
                        data = await self._reader.read(CHUNK)
            except (OSError, ValueError, asyncio.IncompleteReadError) as error:
                raise UpstreamError("The station stopped sending audio") from error
            if not data:
                return
            yield data

    def close(self) -> None:
        self._writer.close()


async def open_url(url: str, redirects: int = MAX_REDIRECTS) -> Upstream:
    """The first address is trusted, because the admin wrote it. Redirects to
    another server must lead to a public address."""
    first_host = urlsplit(url).hostname
    for _ in range(redirects + 1):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise UpstreamError("The station redirects to an unsupported address")
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                response = await _request(parts, public_only=parts.hostname != first_host)
        except UpstreamError:
            raise
        except (OSError, ValueError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError) as error:
            raise UpstreamError(f"Cannot connect to {parts.hostname}") from error
        if response.status not in (301, 302, 303, 307, 308):
            return response
        response.close()
        url = urljoin(url, response.headers.get("location", ""))
    raise UpstreamError("Too many redirects")


async def _request(parts, public_only: bool) -> Upstream:
    host = parts.hostname.encode("idna").decode()
    secure = parts.scheme == "https"
    port = parts.port or (443 if secure else 80)
    found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = [item[4][0] for item in found]
    if public_only:
        # Connecting to the checked address, not to the name, prevents a
        # second DNS answer from pointing somewhere else.
        addresses = [item for item in addresses if is_public(item)]
        if not addresses:
            raise UpstreamError("The station redirects to a private address")

    options = {"ssl": ssl.create_default_context(), "server_hostname": host} if secure else {}
    problem: Exception | None = None
    for address in addresses:
        try:
            reader, writer = await asyncio.open_connection(address, port, **options)
            break
        except OSError as error:
            problem = error
    else:
        raise problem or OSError("No address found")

    try:
        target = quote(parts.path or "/", safe="%/:@!$&'()*+,;=~")
        if parts.query:
            target += "?" + quote(parts.query, safe="%/:@!$&'()*+,;=~?")
        name = f"[{host}]" if ":" in host else host
        if parts.port:
            name += f":{port}"
        # HTTP/1.0 asks the station not to split the audio into chunks.
        writer.write(f"GET {target} HTTP/1.0\r\nHost: {name}\r\nUser-Agent: NeonDeckServer\r\n"
                     "Accept: */*\r\nConnection: close\r\n\r\n".encode("ascii"))
        await writer.drain()
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
        protocol, _, rest = head[0].partition(" ")
        if protocol != "ICY" and not protocol.startswith("HTTP/1."):
            raise ValueError("Not an HTTP response")
        headers = {}
        for line in head[1:]:
            key, _, value = line.partition(":")
            headers[key.strip().lower()] = value.strip()
        return Upstream(int(rest[:3]), headers, reader, writer)
    except BaseException:
        writer.close()
        raise


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.partition("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast
