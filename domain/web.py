"""What the website itself says: HTTP behaviour, technologies and basic SEO facts."""
import asyncio
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from .names import Name
from .net import LookupFailed, Response, fetch

HTML_ACCEPT = "text/html,application/xhtml+xml,*/*;q=0.8"
SMALL_FILE  = 512 * 1024
EXTRA_TIME  = 4.0   # per optional file, so a slow one cannot cost us the home page

SECURITY_HEADERS = {
    "strict-transport-security": "Forces HTTPS (HSTS)",
    "content-security-policy":   "Content Security Policy",
    "x-frame-options":           "Clickjacking protection",
    "x-content-type-options":    "MIME sniffing protection",
    "referrer-policy":           "Referrer Policy",
    "permissions-policy":        "Permissions Policy",
}
# (technology, header to look in or None for the HTML, pattern)
TECHNOLOGIES = [
    ("Cloudflare", "cf-ray", r"."), ("Amazon CloudFront", "x-amz-cf-id", r"."), ("Fastly", "x-served-by", r"cache-"),
    ("Vercel", "x-vercel-id", r"."), ("Netlify", "x-nf-request-id", r"."), ("Akamai", "server", r"akamai"),
    ("GitHub Pages", "server", r"(?-i:GitHub\.com)"), ("nginx", "server", r"nginx"), ("Apache", "server", r"apache"),
    ("LiteSpeed", "server", r"litespeed"), ("Microsoft IIS", "server", r"microsoft-iis"), ("Caddy", "server", r"caddy"),
    ("PHP", "x-powered-by", r"php"), ("ASP.NET", "x-powered-by", r"asp\.net"), ("Express", "x-powered-by", r"express"),
    ("WordPress", None, r"/wp-(content|includes)/"), ("Shopify", None, r"cdn\.shopify\.com"),
    ("Wix", None, r"static\.wixstatic\.com"), ("Squarespace", None, r"static1?\.squarespace\.com"),
    ("Webflow", None, r"data-wf-(page|site)="), ("Drupal", None, r"data-drupal-|/sites/default/files/"),
    ("Joomla", None, r"/media/(jui|system)/js/"), ("Next.js", None, r"/_next/static/"), ("Nuxt", None, r"/_nuxt/"),
    ("Gatsby", None, r"id=[\"']___gatsby"), ("Astro", None, r"<astro-island|/_astro/"),
    ("Angular", None, r"ng-version="), ("jQuery", None, r"jquery[.\-\w]*\.js"),
    ("Bootstrap", None, r"bootstrap[.\-\w]*\.(css|js)"), ("Google Tag Manager", None, r"googletagmanager\.com/gtm\.js"),
    ("Google Analytics", None, r"googletagmanager\.com/gtag/js|google-analytics\.com"),
    ("Matomo", None, r"matomo\.(js|php)"), ("Plausible", None, r"plausible\.io/js"),
]


class _Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = self.lang = self.canonical = None
        self.meta: dict[str, str] = {}
        self.h1: list[str] = []
        self._capture: str | None = None
        self._buffer: list[str] = []
        self._in_svg = 0

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        if tag == "svg":
            self._in_svg += 1
        elif tag == "html" and self.lang is None:
            self.lang = a.get("lang") or None
        elif tag == "meta" and (a.get("name") or a.get("property")):
            self.meta.setdefault((a.get("name") or a["property"]).strip().lower(), a.get("content", "").strip())
        elif tag == "link" and "canonical" in a.get("rel", "").lower().split() and not self.canonical:
            self.canonical = a.get("href", "").strip() or None
        elif tag == "h1" or (tag == "title" and self.title is None and not self._in_svg):
            self._capture, self._buffer = tag, []

    def handle_endtag(self, tag):
        if tag == "svg":
            self._in_svg = max(0, self._in_svg - 1)
        if tag != self._capture:
            return
        text = " ".join("".join(self._buffer).split())
        if tag == "title":
            self.title = text or None
        elif text:
            self.h1.append(text)
        self._capture = None

    def handle_data(self, data):
        if self._capture:
            self._buffer.append(data)


def decode(r: Response) -> str:
    m = re.search(r"charset=[\"']?([\w\-]+)", r.headers.get("content-type", ""), re.I) \
        or re.search(r"<meta[^>]+charset=[\"']?([\w\-]+)", r.body[:4096].decode("latin-1"), re.I)
    try:
        return r.body.decode(m[1] if m else "utf-8", "replace")
    except LookupError:   # unknown charset
        return r.body.decode("utf-8", "replace")


def parse_page(html: str, url: str) -> dict:
    page = _Page()
    page.feed(html)
    page.close()
    canonical = page.canonical
    if canonical:
        try:
            canonical = urljoin(url, canonical)
        except ValueError:
            pass
    return {
        "title": page.title, "description": page.meta.get("description") or None, "canonical": canonical,
        "language": page.lang, "h1": page.h1[:5], "h1_count": len(page.h1),
        "meta_robots": page.meta.get("robots") or None, "generator": page.meta.get("generator") or None,
    }


def technologies(headers, html: str, generator: str | None) -> list[str]:
    found = [label for label, header, pattern in TECHNOLOGIES
             if re.search(pattern, html if header is None else headers.get(header, ""), re.I)]
    if generator and not any(generator.lower().startswith(f.lower()) for f in found):
        found.append(generator[:60])
    return found


def parse_robots(text: str) -> dict:
    sitemaps, blocks_all, agents, in_rules = [], False, [], False
    for line in text.splitlines():
        key, sep, value = line.split("#", 1)[0].partition(":")
        key, value = key.strip().lower(), value.strip()
        if not sep:
            continue
        if key == "sitemap" and value:
            sitemaps.append(value)
        elif key == "user-agent":
            if in_rules:
                agents, in_rules = [], False
            agents.append(value)
        elif key in ("allow", "disallow"):
            in_rules = True
            if "*" in agents and key == "disallow" and value == "/":
                blocks_all = True
    return {"sitemaps": sitemaps, "blocks_all": blocks_all}


async def _file(url: str) -> tuple[Response | None, bool]:
    """(small text file or None if the site has none, whether the request failed)"""
    try:
        async with asyncio.timeout(EXTRA_TIME):
            r = await fetch(url, verify=False, max_body=SMALL_FILE)
    except (LookupFailed, TimeoutError):
        return None, True
    # Many sites answer every unknown address with an HTML page and status 200.
    is_html = "html" in r.headers.get("content-type", "").lower() or r.body[:200].lstrip().lower().startswith(b"<!doctype html")
    return (r if r.status == 200 and r.body and not is_html else None), r.status >= 500


async def _sitemap(url: str, listed: bool) -> dict:
    r, failed = await _file(url)
    if r is None:
        return {"url": url if listed else None, "found": False, "failed": failed, "entries": None, "is_index": False}
    readable = b"<urlset" in r.body[:4096] or b"<sitemapindex" in r.body[:4096]
    return {"url": r.url, "found": True, "failed": False, "is_index": b"<sitemapindex" in r.body[:4096],
            "entries": len(re.findall(rb"<loc[\s>]", r.body)) if readable and not r.truncated else None}


async def collect(name: Name) -> dict:
    # An untrusted certificate is reported by the SSL section, so it is not enforced here.
    secure, plain = await asyncio.gather(
        fetch(f"https://{name.host}/", HTML_ACCEPT, verify=False),
        fetch(f"http://{name.host}/", HTML_ACCEPT, verify=False),
        return_exceptions=True,
    )
    for r in (secure, plain):
        if isinstance(r, BaseException) and not isinstance(r, LookupFailed):
            raise r
    page = secure if isinstance(secure, Response) else plain
    if not isinstance(page, Response):
        raise secure

    parts = urlsplit(page.url)
    origin = f"{parts.scheme}://{parts.netloc}"
    (robots_file, robots_failed), (security, security_failed) = await asyncio.gather(
        _file(origin + "/robots.txt"), _file(origin + "/.well-known/security.txt"))
    robots = parse_robots(decode(robots_file)) if robots_file else {"sitemaps": [], "blocks_all": False}
    listed = robots["sitemaps"]
    sitemap = await _sitemap(urljoin(origin, listed[0]) if listed else origin + "/sitemap.xml", bool(listed))

    is_html = "html" in page.headers.get("content-type", "").lower()
    html = decode(page) if is_html else ""
    seo = parse_page(html, page.url)
    generator = seo.pop("generator")
    x_robots = page.headers.get("x-robots-tag")
    directives = f"{seo['meta_robots'] or ''},{x_robots or ''}".lower()

    return {
        "final_url": page.url,
        "status_code": page.status,
        "redirects": page.hops,
        "response_ms": page.elapsed_ms,
        "https_works": isinstance(secure, Response),
        "http_redirects_to_https": urlsplit(plain.url).scheme == "https" if isinstance(plain, Response) else None,
        "server": page.headers.get("server"),
        "content_type": page.headers.get("content-type"),
        "compression": page.headers.get("content-encoding"),
        "page_bytes": len(page.body), "page_truncated": page.truncated,
        "security_headers": [{"header": h, "label": label, "value": page.headers.get(h)}
                             for h, label in SECURITY_HEADERS.items()],
        "security_txt": security.url if security else None,
        "security_txt_failed": security_failed,
        "technologies": technologies(page.headers, html, generator),
        "seo": {
            **seo, "is_html": is_html, "x_robots_tag": x_robots,
            "noindex": bool(re.search(r"\b(noindex|none)\b", directives)),
            "robots_txt": robots_file.url if robots_file else None,
            "robots_txt_failed": robots_failed,
            "robots_blocks_all": robots["blocks_all"],
            "sitemap": sitemap,
        },
    }
