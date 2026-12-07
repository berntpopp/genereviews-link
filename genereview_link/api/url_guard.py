"""Host-allowlist guard for outbound E-utils requests and redirects.

Kept in the runtime package (not the offline-only ``download_guard``) so the pruned
production image can import it.
"""

from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

import httpx


class DisallowedURLError(Exception):
    """Raised when an outbound E-utils request or redirect targets a disallowed host."""


def _build_host_allowlist(*urls: str) -> frozenset[str]:
    hosts = {host.lower() for url in urls if (host := urlsplit(url).hostname)}
    return frozenset(hosts)


def _make_url_guard(allowed_hosts: frozenset[str]) -> Callable[[httpx.Request], Awaitable[None]]:
    async def _guard(request: httpx.Request) -> None:
        url = request.url
        if url.scheme != "https":
            raise DisallowedURLError(f"non-https scheme: {url.scheme}")
        if url.username or url.password:
            raise DisallowedURLError("userinfo not permitted in URL")
        host = (url.host or "").lower()
        if host not in allowed_hosts:
            raise DisallowedURLError(f"host not allowlisted: {host}")

    return _guard
