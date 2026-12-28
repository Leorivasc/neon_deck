"""Works out who is really calling when a local HTTPS proxy is in front."""

import ipaddress
import socket
import sys
from pathlib import Path
from urllib.parse import urlsplit

from starlette.requests import Request

from .config import Config, is_loopback


class ClientInfo:
    """Address and scheme of the caller. `address` is None when unknown."""

    def __init__(self, request: Request, config: Config):
        peer = _address(request.client.host if request.client else "")
        self.scheme = request.url.scheme
        self.address = peer
        self.direct = True
        if peer and peer.is_loopback and not config.tls_cert:
            # Only a proxy on this machine may speak for somebody else. It adds
            # the caller at the end; anything before that came from outside.
            forwarded = request.headers.getlist("x-forwarded-for")
            if forwarded:
                self.direct = False
                self.address = _address(forwarded[-1].rpartition(",")[2])
                if request.headers.get("x-forwarded-proto", "").strip().lower() == "https":
                    self.scheme = "https"

    @property
    def key(self) -> str:
        """Identifies the caller for login limits."""
        if self.address is None:
            return "unknown"
        if self.address.version == 6:  # One home usually has a whole /64.
            return str(ipaddress.ip_network((self.address, 64), strict=False))
        return str(self.address)


def admin_refusal(request: Request, info: ClientInfo, config: Config) -> str | None:
    """Explains why this caller cannot use the admin page, or returns None."""
    networks = [ipaddress.ip_network(item) for item in config.admin_networks]
    if info.address is None or not any(
        info.address.version == net.version and info.address in net for net in networks
    ):
        return ("The admin page is available only from the local network. "
                f"Your address is seen as {info.address or 'unknown'}.")
    if str(info.address) in router_addresses() and not any(
            net.num_addresses == 1 and info.address in net for net in networks):
        # Some routers replace the address of internet visitors with their own.
        return ("The admin page is not available through the router, because visitors from the "
                "internet can look the same. Point the domain to the server's local address.")
    if info.direct and not config.tls_cert:
        # Without a forwarding header, a visitor coming through a badly
        # configured proxy would look like somebody sitting at this computer.
        if config.public_url:
            return "Open the admin page through the public address. If you did, the proxy is not sending X-Forwarded-For."
        if not is_loopback(urlsplit(f"//{request.headers.get('host', '')}").hostname or ""):
            return "The proxy is not sending X-Forwarded-For."
    return None


def router_addresses(table: Path = Path("/proc/net/route")) -> set[str]:
    """The default gateways. Only Linux offers this list."""
    try:
        rows = [line.split() for line in table.read_text().splitlines()[1:]]
        return {socket.inet_ntoa(int(row[2], 16).to_bytes(4, sys.byteorder))
                for row in rows if row[1] == "00000000" and row[2] != "00000000"}
    except (OSError, ValueError, IndexError):
        return set()


def base_url(request: Request, info: ClientInfo, config: Config) -> str:
    return config.public_url or f"{info.scheme}://{request.headers.get('host', '')}"


def _address(text: str):
    text = text.strip()
    if text.startswith("["):
        text = text[1:].partition("]")[0]
    elif text.count(":") == 1:
        text = text.partition(":")[0]
    try:
        address = ipaddress.ip_address(text.partition("%")[0])
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address
