import ipaddress
import socket
from urllib.parse import urlparse, urlunparse

import httpcore
import httpx


class UnsafeTargetError(ValueError):
    """Raised when an outbound URL can reach a non-public network target."""


def validate_http_url_structure(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("URL must use the HTTP or HTTPS protocol")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL must not contain embedded credentials")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("URL contains an invalid port") from exc
    return url


def resolve_public_addresses(hostname: str, port: int) -> set[str]:
    try:
        addresses = {
            item[4][0]
            for item in socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        }
    except socket.gaierror as exc:
        raise UnsafeTargetError("Target hostname could not be resolved") from exc
    if not addresses:
        raise UnsafeTargetError("Target hostname did not resolve to an address")
    for address in addresses:
        if not ipaddress.ip_address(address).is_global:
            raise UnsafeTargetError("Target resolves to a private or non-public address")
    return addresses


def ensure_public_http_url(url: str) -> str:
    validate_http_url_structure(url)
    parsed = urlparse(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    resolve_public_addresses(parsed.hostname or "", port)
    return url


class PinnedNetworkBackend(httpcore.SyncBackend):
    """Connect to prevalidated IPs while keeping the original TLS hostname.

    httpcore performs TLS on the returned stream with the URL hostname, so SNI
    and certificate validation keep working. DNS cannot change between policy
    validation and the TCP connection (DNS rebinding/TOCTOU protection).
    """

    def __init__(self, hostname: str, addresses: set[str]):
        self.hostname = hostname.lower()
        self.addresses = sorted(addresses)

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        normalized_host = host.decode("ascii") if isinstance(host, bytes) else host
        if normalized_host.lower() != self.hostname:
            raise httpcore.ConnectError("Transport host differs from validated host")

        last_error = None
        for address in self.addresses:
            try:
                return super().connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except httpcore.ConnectError as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
        raise httpcore.ConnectError("No validated address available")


def create_pinned_transport(url: str) -> httpx.HTTPTransport:
    """Create a direct HTTP transport pinned to public DNS answers for this URL."""
    validate_http_url_structure(url)
    parsed = urlparse(url)
    hostname = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    addresses = resolve_public_addresses(hostname, port)

    transport = httpx.HTTPTransport(trust_env=False, retries=0)
    transport._pool.close()
    transport._pool = httpcore.ConnectionPool(
        ssl_context=httpx.create_ssl_context(trust_env=False),
        network_backend=PinnedNetworkBackend(hostname, addresses),
        retries=0,
    )
    return transport


def safe_url_for_log(url: str) -> str:
    parsed = urlparse(url)
    if not parsed.hostname:
        return "<invalid-url>"
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return urlunparse((parsed.scheme, host, "", "", "", ""))
