"""HTTPS downloads from a short allowlist of hosts; nothing else on the network is ever reachable from a plan."""
import ipaddress
import socket
from typing import Callable
from urllib.parse import urlsplit

import httpx

ALLOWED_HOSTS = ('easyeda.com', 'modules.easyeda.com')
USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) kicad-agent'
TIMEOUT = 25.0
MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_MODEL_BYTES = 20 * 1024 * 1024


class FetchError(RuntimeError):
    pass


def public_addresses(host: str) -> list[str]:
    return [item[4][0] for item in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)]


class Fetcher:
    """GET and form POST with a hard size cap. Redirects are refused, so the allowlist cannot be bypassed."""

    def __init__(self, transport: httpx.BaseTransport | None = None,
                 resolver: Callable[[str], list[str]] = public_addresses, allowed: tuple[str, ...] = ALLOWED_HOSTS):
        self.transport, self.resolver, self.allowed = transport, resolver, allowed

    def check(self, url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme != 'https' or parts.hostname not in self.allowed or parts.username or parts.port not in (None, 443):
            raise FetchError('That address is not on the list of allowed sources')
        try:
            addresses = self.resolver(parts.hostname)
        except OSError:
            raise FetchError(f'Cannot reach {parts.hostname}')
        if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
            raise FetchError(f'{parts.hostname} does not resolve to a public address')

    def request(self, method: str, url: str, limit: int, data: dict | None = None) -> bytes:
        self.check(url)
        try:
            with httpx.Client(transport=self.transport, timeout=TIMEOUT, follow_redirects=False, trust_env=False,
                              headers={'User-Agent': USER_AGENT, 'Accept': '*/*'}) as client:
                with client.stream(method, url, data=data) as response:
                    if response.status_code != 200:
                        raise FetchError(f'{urlsplit(url).hostname} answered {response.status_code}')
                    chunks, size = [], 0
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > limit:
                            raise FetchError('The download is larger than allowed')
                        chunks.append(chunk)
        except httpx.HTTPError as error:
            raise FetchError(f'Download failed ({type(error).__name__})')
        return b''.join(chunks)

    def get(self, url: str, limit: int = MAX_JSON_BYTES) -> bytes:
        return self.request('GET', url, limit)

    def post_form(self, url: str, data: dict, limit: int = MAX_JSON_BYTES) -> bytes:
        return self.request('POST', url, limit, data)
