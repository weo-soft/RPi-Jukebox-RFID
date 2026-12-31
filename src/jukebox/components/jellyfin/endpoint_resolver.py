"""Ordered selection of the configured Jellyfin server addresses.

The preferred address is used first. After a transport failure it is skipped
for a short recovery interval while the optional fallback address is used.
When the interval expires the preferred address is tried again, so a single
failure never pins the client to the fallback.

The resolver keeps no background state and performs no network access; the
request layer reports the outcome of every attempt through
:meth:`JellyfinEndpointResolver.mark_reachable` and
:meth:`JellyfinEndpointResolver.mark_unreachable`.
"""

import threading
import time
from typing import Callable

#: Seconds the preferred address stays behind the fallback after a failure.
PRIMARY_RETRY_SECONDS = 60.0


def normalize_jellyfin_host(host):
    """Return the canonical base URL for a configured Jellyfin address.

    Leading and trailing whitespace is ignored, a missing scheme is treated as
    plain HTTP and a trailing slash is removed. An empty value stays empty.
    """
    host = (host or '').strip()
    if host and '://' not in host:
        host = f'http://{host}'
    return host.rstrip('/')


class JellyfinEndpointResolver:
    """Select the server addresses for one Jellyfin request.

    :param primary: Preferred base URL (``players.jellyfin.host``).
    :param fallback: Optional fallback base URL (``players.jellyfin.fallback_host``).
    :param retry_interval: Seconds a failed address stays blocked.
    :param clock: Monotonic clock used for the block interval; injectable in
        tests.
    """

    def __init__(self, primary: str, fallback: str = '',
                 *, retry_interval: float = PRIMARY_RETRY_SECONDS,
                 clock: Callable[[], float] = time.monotonic):
        addresses = []
        for candidate in (primary, fallback):
            normalized = normalize_jellyfin_host(candidate)
            if normalized and normalized not in addresses:
                addresses.append(normalized)
        self._addresses = tuple(addresses)
        self._retry_interval = max(0.0, float(retry_interval))
        self._clock = clock
        self._retry_after = {address: 0.0 for address in self._addresses}
        self._lock = threading.Lock()

    @property
    def addresses(self) -> tuple:
        """Return the configured addresses in preference order."""
        return self._addresses

    def candidates(self) -> tuple:
        """Return all addresses in the order this request should try them.

        Addresses that are not blocked come first in configuration order.
        Blocked addresses follow in the same order, so an address is never
        excluded from a request entirely.
        """
        with self._lock:
            now = self._clock()
            available = []
            blocked = []
            for address in self._addresses:
                if self._retry_after[address] <= now:
                    available.append(address)
                else:
                    blocked.append(address)
            return tuple(available + blocked)

    def mark_reachable(self, base_url: str) -> None:
        """Clear a block after the address answered a request."""
        address = normalize_jellyfin_host(base_url)
        with self._lock:
            if address in self._retry_after:
                self._retry_after[address] = 0.0

    def mark_unreachable(self, base_url: str) -> None:
        """Block the address for the recovery interval after a failure."""
        address = normalize_jellyfin_host(base_url)
        with self._lock:
            if address in self._retry_after:
                self._retry_after[address] = (
                    self._clock() + self._retry_interval)
