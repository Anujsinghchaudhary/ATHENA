"""Checks for provider base URLs a user types in (server-side request forgery guard).

ATHENA's API and workers call these URLs. A URL must not point them at their own containers, the stack's internal
services or cloud metadata endpoints. Local model servers on the host are reached through ``host.docker.internal``.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import time
from urllib.parse import urlsplit

INTERNAL_HOSTS = frozenset({"postgres", "redis", "chromadb", "jaeger", "api", "worker", "ui", "migrate"})
_CACHE_SECONDS = 60.0
_cache: tuple[float, frozenset[str]] = (0.0, frozenset())


class UnsafeUrl(ValueError):
    pass


def _blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str | None:
    if ip.is_loopback:
        return "loopback addresses reach the ATHENA container itself; use host.docker.internal for this machine"
    if ip.is_link_local:
        return "link-local addresses (such as cloud metadata endpoints) are not allowed"
    if ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        return "this address cannot be a provider"
    return None


def _internal_ips() -> frozenset[str]:
    """Addresses of the stack's services, from ATHENA_INTERNAL_HOSTS (set in Compose). Cached for a minute,
    because containers get new addresses when they restart."""
    global _cache
    names = [n.strip() for n in os.environ.get("ATHENA_INTERNAL_HOSTS", "").split(",") if n.strip()]
    if not names:
        return frozenset()
    stamp, ips = _cache
    if time.monotonic() - stamp < _CACHE_SECONDS:
        return ips
    found: set[str] = set()
    for name in names:
        try:
            found.update(info[4][0] for info in socket.getaddrinfo(name, None))
        except OSError:
            continue  # a stopped service (migrate) has no address
    _cache = (time.monotonic(), frozenset(found))
    return _cache[1]


def normalize(url: str) -> str:
    """Validate a base URL and return it without a trailing slash. Raises UnsafeUrl."""
    url = (url or "").strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise UnsafeUrl("the base URL must start with https:// or http://")
    if not parts.hostname:
        raise UnsafeUrl("the base URL has no host")
    if parts.username or parts.password:
        raise UnsafeUrl("put credentials in the API key field, not in the URL")
    if parts.query or parts.fragment:
        raise UnsafeUrl("the base URL cannot have a query string or fragment")
    host = parts.hostname.lower()
    if host in INTERNAL_HOSTS or host == "localhost" or host.endswith(".localhost"):
        raise UnsafeUrl(f"{host} is an ATHENA service, not a provider; use host.docker.internal for this machine")
    try:
        infos = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80))
    except OSError as exc:
        raise UnsafeUrl(f"cannot resolve {host}") from exc
    internal = _internal_ips()
    for info in infos:
        address = info[4][0]
        problem = _blocked_ip(ipaddress.ip_address(address.split("%")[0]))
        if problem:
            raise UnsafeUrl(problem)
        if address in internal:
            raise UnsafeUrl(f"{host} resolves to an ATHENA service")
    return url.rstrip("/")
