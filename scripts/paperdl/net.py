from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set
from urllib.parse import urljoin, urlsplit


PUBLISHER_CDNS = {
    "elsevier": ("sciencedirect.com", "sciencedirectassets.com", "elsevier.com"),
    "wiley": ("wiley.com", "onlinelibrary.wiley.com"),
    "acs": ("acs.org", "pubs.acs.org"),
    "rsc": ("rsc.org", "pubs.rsc.org"),
    "oup": ("oup.com", "academic.oup.com", "silverchair.com"),
    "pnas": ("pnas.org",),
    "mdpi": ("mdpi.com",),
    "springer-like": ("springer.com", "springernature.com", "nature.com", "sciopen.com"),
    "sciopen": ("sciopen.com",),
}


@dataclass
class SafeResponse:
    status_code: int
    url: str
    headers: Mapping[str, str]
    content: bytes
    history: Sequence[str]

    @property
    def text(self) -> str:
        content_type = str(self.headers.get("Content-Type", ""))
        charset = "utf-8"
        if "charset=" in content_type.lower():
            charset = content_type.lower().split("charset=", 1)[1].split(";", 1)[0].strip() or "utf-8"
        try:
            return self.content.decode(charset, errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")


def _ip_is_public(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return True
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


def _resolved_addresses(host: str, port: int) -> tuple:
    # Resolve for every request/redirect. A persistent cache creates a DNS
    # rebinding gap between validation and later connections.
    return tuple(sorted({item[4][0] for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}))


def validate_public_http_url(url: str, resolve_dns: bool = True) -> str:
    parts = urlsplit(str(url or ""))
    if parts.scheme.lower() not in ("http", "https"):
        raise ValueError("Only public HTTP(S) URLs are allowed")
    if parts.username is not None or parts.password is not None:
        raise ValueError("URLs containing userinfo are not allowed")
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host or host in ("localhost", "localhost.localdomain") or host.endswith(".localhost"):
        raise ValueError("Localhost URLs are not allowed")
    if not _ip_is_public(host):
        raise ValueError("Private or special IP URLs are not allowed")
    if resolve_dns:
        try:
            addresses = set(_resolved_addresses(host, parts.port or (443 if parts.scheme == "https" else 80)))
        except socket.gaierror as exc:
            raise ValueError("URL hostname could not be resolved") from exc
        if not addresses or any(not _ip_is_public(address) for address in addresses):
            raise ValueError("URL resolves to a private or special address")
    return url


def host_matches(host: str, allowed: Iterable[str]) -> bool:
    host = (host or "").lower().rstrip(".")
    for candidate in allowed:
        candidate = (candidate or "").lower().lstrip(".").rstrip(".")
        if host == candidate or host.endswith("." + candidate):
            return True
    return False


def candidate_allowed_hosts(article_url: str, publisher: str) -> Set[str]:
    host = (urlsplit(article_url).hostname or "").lower()
    allowed = {host} if host else set()
    allowed.update(PUBLISHER_CDNS.get(publisher, ()))
    return {value for value in allowed if value}


def validate_candidate_url(url: str, article_url: str, publisher: str, resolve_dns: bool = True) -> str:
    validate_public_http_url(url, resolve_dns=resolve_dns)
    host = urlsplit(url).hostname or ""
    allowed = candidate_allowed_hosts(article_url, publisher)
    if allowed and not host_matches(host, allowed):
        raise ValueError("PDF candidate host is outside the article/publisher allowlist")
    return url


def safe_get(
    session,
    url: str,
    timeout: float,
    headers: Optional[Mapping[str, str]] = None,
    max_bytes: int = 2 * 1024 * 1024,
    max_non_pdf_bytes: Optional[int] = None,
    allowed_hosts: Optional[Iterable[str]] = None,
    max_redirects: int = 8,
    resolve_dns: bool = True,
) -> SafeResponse:
    current = url
    history: List[str] = []
    for _ in range(max_redirects + 1):
        validate_public_http_url(current, resolve_dns=resolve_dns)
        host = urlsplit(current).hostname or ""
        if allowed_hosts and not host_matches(host, allowed_hosts):
            raise ValueError("Redirect or request host is outside the allowlist")
        response = session.get(current, timeout=timeout, allow_redirects=False, headers=dict(headers or {}), stream=True)
        try:
            validate_public_http_url(response.url or current, resolve_dns=resolve_dns)
        except Exception:
            response.close()
            raise
        if response.is_redirect or response.is_permanent_redirect:
            location = response.headers.get("Location", "")
            response.close()
            if not location:
                break
            history.append(current)
            current = urljoin(current, location)
            continue
        chunks = []
        total = 0
        first_payload = b""
        try:
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                if not first_payload:
                    first_payload = chunk[:64]
                total += len(chunk)
                stream_is_pdf = first_payload.lstrip().startswith(b"%PDF")
                effective_limit = int(max_bytes) if stream_is_pdf or max_non_pdf_bytes is None else int(max_non_pdf_bytes)
                if total > effective_limit:
                    raise ValueError("Response exceeds configured size limit")
                chunks.append(chunk)
        finally:
            response.close()
        return SafeResponse(response.status_code, response.url or current, dict(response.headers), b"".join(chunks), tuple(history))
    raise ValueError("Too many redirects")
