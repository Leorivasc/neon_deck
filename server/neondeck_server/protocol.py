"""Limits for connections, so idle or endless ones cannot use up the server."""

import ipaddress

from uvicorn.protocols.http.h11_impl import H11Protocol

REQUEST_SECONDS = 15  # To send the request line and the headers.
MAX_CONNECTIONS = 1000
MAX_PER_CLIENT = 64


class LimitedProtocol(H11Protocol):
    """uvicorn only limits the wait between requests, not the time to send one."""

    source = None
    _deadline = None

    def connection_made(self, transport) -> None:
        super().connection_made(transport)
        self.source = network_of(self.client[0] if self.client else "")
        same = sum(other.source == self.source for other in self.connections)
        # A local proxy brings everybody from this same computer.
        if len(self.connections) > MAX_CONNECTIONS or (self.source and same > MAX_PER_CLIENT):
            transport.abort()
            return
        self._watch()

    def data_received(self, data: bytes) -> None:
        super().data_received(data)
        self._watch()

    def connection_lost(self, exc) -> None:
        self._cancel()
        super().connection_lost(exc)

    def _waiting(self) -> bool:
        return self.cycle is None or self.cycle.response_complete

    def _watch(self) -> None:
        """The time is for the whole request: sending one byte does not renew it."""
        if not self._waiting():
            self._cancel()
        elif self._deadline is None and not self.transport.is_closing():
            self._deadline = self.loop.call_later(REQUEST_SECONDS, self._expired)

    def _expired(self) -> None:
        self._deadline = None
        if self._waiting():
            self.transport.abort()

    def _cancel(self) -> None:
        if self._deadline:
            self._deadline.cancel()
            self._deadline = None


def network_of(address: str) -> str | None:
    """Identifies who connects, or None for this computer."""
    try:
        ip = ipaddress.ip_address(address.partition("%")[0])
    except ValueError:
        return address or None
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip.is_loopback:
        return None
    if ip.version == 6:  # One home usually has a whole /64.
        return str(ipaddress.ip_network((ip, 64), strict=False))
    return str(ip)
