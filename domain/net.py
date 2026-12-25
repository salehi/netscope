"""The only place in the domain feature that opens outside connections.

Visitors choose what we connect to, so every connection goes through
public_addresses(): the name is resolved once, private and internal addresses
are refused, and we connect to the exact address that was checked.
"""
import asyncio
import functools
import ipaddress
import ssl
import time
import zlib
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

import dns.asyncresolver
import dns.exception
import dns.resolver
import httpx
import idna

CONNECT_TIMEOUT = 8.0
DNS_TIMEOUT     = 6.0
MAX_BODY        = 2 * 1024 * 1024
MAX_REDIRECTS   = 5
MAX_ADDRESSES   = 3
USER_AGENT      = "Mozilla/5.0 (compatible; Netscope domain lookup)"

_PORTS = {"http": 80, "https": 443}
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class LookupFailed(Exception):
    """Carries a message that is fit to show to the visitor."""


class NotFound(LookupFailed):
    pass


# --- Addresses ---

def is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip.version == 6:
        embedded = ip.ipv4_mapped or ip.sixtofour
        if ip in _NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is not None:
            return is_public(str(embedded))
        if ip.teredo or ip.is_site_local or int(ip) >> 32 == 0:
            return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified)


@functools.lru_cache(maxsize=1)
def resolver() -> dns.asyncresolver.Resolver:
    r = dns.asyncresolver.Resolver()
    r.timeout  = 2.0
    r.lifetime = DNS_TIMEOUT
    return r


_running: dict[tuple[str, str], asyncio.Task] = {}


async def query(name: str, rdtype: str):
    """The cards of one page ask for the same records at the same moment, so identical
    queries that are still running are shared. Finished answers are not kept."""
    key = (name.rstrip(".").lower(), rdtype)
    task = _running.get(key)
    if task is None:
        # The trailing dot stops the container's search domains from being appended.
        task = asyncio.create_task(resolver().resolve(key[0] + ".", rdtype, search=False))
        _running[key] = task
        task.add_done_callback(lambda t: (_running.pop(key, None), t.cancelled() or t.exception()))
    return await asyncio.shield(task)


async def public_addresses(host: str) -> list[str]:
    host = host.strip("[]")
    try:
        found = [str(ipaddress.ip_address(host))]
    except ValueError:
        answers = await asyncio.gather(query(host, "A"), query(host, "AAAA"), return_exceptions=True)
        found = [r.address for a in answers if not isinstance(a, BaseException) for r in a]
        if not found:
            if all(isinstance(a, (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer)) for a in answers):
                raise LookupFailed(f"{host} has no IP address")
            raise LookupFailed(f"DNS lookup for {host} failed")
    allowed = [ip for ip in found if is_public(ip)]
    if not allowed:
        raise LookupFailed(f"{host} points to a private or reserved address, so Netscope will not connect to it")
    return allowed[:MAX_ADDRESSES]


# --- TCP / TLS ---

def _attempts(addresses: list[str]) -> list[str]:
    """A lone address gets a second try, because a single dropped connection is common.
    Callers skip addresses that already timed out."""
    return addresses * 2 if len(addresses) == 1 else addresses

@functools.lru_cache(maxsize=2)
def tls_context(verify: bool) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    # Browsers do not apply OpenSSL's strict RFC 5280 checks, so neither do we.
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


async def connect(host: str, port: int, context: ssl.SSLContext | None = None):
    """Returns (reader, writer). Certificate errors are raised as they are."""
    if port not in (43, 80, 443):
        raise LookupFailed(f"Port {port} is not allowed")
    slow = set()
    for ip in _attempts(await public_addresses(host)):
        if ip in slow:
            continue
        try:
            return await asyncio.wait_for(
                asyncio.open_connection(ip, port, ssl=context, server_hostname=host if context else None),
                CONNECT_TIMEOUT,
            )
        except ssl.SSLCertVerificationError:
            raise
        except ssl.SSLError as e:
            raise LookupFailed(f"TLS handshake with {host} failed ({e.reason or 'protocol error'})")
        except asyncio.TimeoutError:
            slow.add(ip)
        except OSError:
            pass
    raise LookupFailed(f"Could not connect to {host} on port {port}")


async def whois(server: str, text: str) -> str:
    reader, writer = await connect(server, 43)
    try:
        writer.write(text.encode("ascii") + b"\r\n")
        data = b""
        async with asyncio.timeout(CONNECT_TIMEOUT):
            while len(data) < 256 * 1024 and (chunk := await reader.read(16384)):
                data += chunk
    except (OSError, asyncio.TimeoutError):
        raise LookupFailed(f"WHOIS server {server} did not answer in time")
    finally:
        writer.close()
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


# --- HTTP ---

@dataclass
class Response:
    url:          str
    status:       int
    headers:      httpx.Headers
    body:         bytes = b""
    truncated:    bool = False
    elapsed_ms:   int = 0
    hops:         list = field(default_factory=list)   # [{"url", "status"}] before the final one


def check_url(url: str) -> tuple[str, str]:
    """Returns (hostname, normalised url) or refuses the URL."""
    try:
        parts = urlsplit(url)
        port = parts.port
        host = parts.hostname
    except ValueError:
        raise LookupFailed("Redirected to an invalid URL")
    if parts.scheme not in _PORTS or not host:
        raise LookupFailed("Only http and https addresses are allowed")
    if port not in (None, _PORTS[parts.scheme]):
        raise LookupFailed(f"Port {port} is not allowed")
    if not host.isascii():
        try:
            host = idna.encode(host, uts46=True).decode("ascii")
        except (idna.IDNAError, UnicodeError):
            raise LookupFailed("Redirected to an invalid URL")
    netloc = f"[{host}]" if ":" in host else host
    return host, parts._replace(netloc=netloc, path=parts.path or "/", fragment="").geturl()



async def _get_once(url: str, accept: str, verify: bool, max_body: int) -> Response:
    host, url = check_url(url)
    addresses = await public_addresses(host)
    parts = urlsplit(url)
    headers = {
        "Host": parts.netloc, "User-Agent": USER_AGENT, "Accept": accept,
        "Accept-Encoding": "gzip", "Accept-Language": "en", "Connection": "close",
    }
    async with httpx.AsyncClient(
        verify=tls_context(verify), trust_env=False, follow_redirects=False,
        timeout=httpx.Timeout(CONNECT_TIMEOUT),
    ) as client:
        slow = set()
        for ip in _attempts(addresses):
            if ip in slow:
                continue
            target = parts._replace(netloc=f"[{ip}]" if ":" in ip else ip).geturl()
            request = client.build_request("GET", target, headers=headers, extensions={"sni_hostname": host})
            started = time.monotonic()
            try:
                r = await client.send(request, stream=True)
            except httpx.ConnectTimeout:
                slow.add(ip)
                continue
            except httpx.ConnectError:
                continue
            except (httpx.HTTPError, httpx.InvalidURL, ssl.SSLError):
                raise LookupFailed(f"{host} did not return a valid response")
            try:
                out = Response(url, r.status_code, r.headers,
                               elapsed_ms=round((time.monotonic() - started) * 1000))
                # Decompress by hand so a tiny gzip bomb cannot expand past the cap.
                encoding = r.headers.get("content-encoding", "").strip().lower()
                gz = zlib.decompressobj(47) if encoding in ("gzip", "x-gzip", "deflate") else None
                body = bytearray()
                async for chunk in r.aiter_raw():
                    room = max_body - len(body)
                    body += gz.decompress(chunk, room + 1) if gz else chunk[:room + 1]
                    if len(body) > max_body:
                        out.truncated = True
                        break
                out.body = bytes(body[:max_body])
                return out
            except (httpx.HTTPError, zlib.error):
                raise LookupFailed(f"{host} sent an incomplete or broken response")
            finally:
                await r.aclose()
    raise LookupFailed(f"Could not connect to {host} on port {_PORTS[parts.scheme]}")


async def fetch(url: str, accept: str = "*/*", verify: bool = True, max_body: int = MAX_BODY) -> Response:
    hops = []
    for _ in range(MAX_REDIRECTS + 1):
        r = await _get_once(url, accept, verify, max_body)
        location = r.headers.get("location")
        if r.status not in (301, 302, 303, 307, 308) or not location:
            r.hops = hops
            return r
        hops.append({"url": r.url, "status": r.status})
        try:
            url = urljoin(r.url, location)
        except ValueError:
            raise LookupFailed("Redirected to an invalid URL")
    raise LookupFailed(f"More than {MAX_REDIRECTS} redirects")
