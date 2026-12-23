"""Web search and page fetching as built-in tools behind the tool gate (ADR 0087).

A connection of kind ``web`` offers two reading tools, like the built-in Microsoft 365 tools
(``m365_tools``): they are in the catalogue, blocked until a person classifies them as *read*,
and every call is booked in the tool ledger.

- ``web_search``: one query to the Brave Search API (the connection's secret is the API key).
  Returns title, URL and snippet of the hits; only ``https`` URLs are kept.
- ``fetch_page``: one page, read by code. Its rules live here, not in a prompt:

  * ``https`` only (``http`` is upgraded), port 443, no credentials in the URL.
  * Never into the own network: every connection, redirects included, resolves the host itself
    and refuses unless *all* its addresses are public (``ip.is_global``). The check happens in
    the network backend right before the socket opens, on the address actually used, so a DNS
    answer that changes between check and connect (rebinding) cannot slip through.
  * ``robots.txt`` is honoured for the user agent token ``JeevesBot`` (RFC 9309: a missing file
    allows everything, an unreachable one forbids everything).
  * No cookies, no login, no JavaScript; at most ``JEEVES_WEB_MAX_REDIRECTS`` redirects, each
    checked like the first URL; at most ``JEEVES_WEB_PAGE_MAX_BYTES``; HTML, plain text and PDF.
  * Text is extracted by code (navigation, scripts and forms dropped; PDF through ``pypdf``) and
    cut to ``JEEVES_WEB_PAGE_MAX_CHARS`` with a note. That limit is generous (whole terms of
    service fit); how much of a page reaches a prompt is the caller's choice (ADR 0111).

Which URLs may be fetched at all (only hits of the same research or URLs the person gave) is
decided by the caller (``jeeves.skills.sources``); this module only knows a single request.
Page text is data from the internet, never an instruction to Jeeves. One attempt per call, no
retry: a failed fetch is reported, the research goes on without the page.
"""

from __future__ import annotations

import html
import io
import ipaddress
import re
import socket
import time
import urllib.robotparser
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpcore
import httpx
from django.conf import settings
from django.core.cache import cache
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from .catalogue import ToolSpec
from .mcp_client import ToolResult
from .models import Connection

BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"
USER_AGENT = "Mozilla/5.0 (compatible; JeevesBot/1.0; private research assistant)"
ROBOTS_TOKEN = "JeevesBot"
QUERY_MAX = 400
COUNT_MAX = 10
ROBOTS_MAX_BYTES = 512 * 1024
ROBOTS_CACHE_SECONDS = 3600
PDF_MAX_PAGES = 40
IMAGES_MAX = 10
HTML_TYPES = ("text/html", "application/xhtml+xml")
PDF_TYPES = ("application/pdf",)
# Text-like answers are read as they are (Markdown docs, JSON, XML feeds, CSV). Script and
# style sheets are code, not content, and stay refused.
TEXT_APPLICATION_TYPES = (
    "application/json",
    "application/xml",
    "application/markdown",
    "application/x-yaml",
    "application/yaml",
)
NOT_TEXT_TYPES = ("text/css", "text/javascript", "text/ecmascript")


def is_text_type(content_type: str) -> bool:
    """Whether a page of this type is read as plain text (anything text/* but HTML and code,
    JSON, XML, YAML and their ``+json``/``+xml`` variants, e.g. RSS/Atom)."""
    if content_type in HTML_TYPES or content_type in NOT_TEXT_TYPES:
        return False
    return (
        content_type.startswith("text/")
        or content_type in TEXT_APPLICATION_TYPES
        or content_type.endswith(("+json", "+xml"))
    )


def is_readable_type(content_type: str) -> bool:
    return content_type in HTML_TYPES or content_type in PDF_TYPES or is_text_type(content_type)


URL_SCHEMA = {"type": "string", "minLength": 8, "maxLength": 2000}
TOOLS = [
    ToolSpec(
        name="web_search",
        description=(
            "Search the web (Brave Search) for one query. Returns title, URL and a short "
            "snippet per hit. Reads only."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": QUERY_MAX},
                "count": {"type": "integer", "minimum": 1, "maximum": COUNT_MAX},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True, "openWorldHint": True},
    ),
    ToolSpec(
        name="fetch_page",
        description=(
            "Fetch one public web page (https, robots.txt honoured, no login) and return its "
            "title and text. Reads only."
        ),
        input_schema={
            "type": "object",
            "properties": {"url": URL_SCHEMA},
            "required": ["url"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True, "openWorldHint": True},
    ),
]


class Refused(Exception):
    """A URL or answer Jeeves does not fetch or read. ``reason`` is a short code."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _error(reason: str) -> ToolResult:
    return ToolResult(is_error=True, texts=[reason], structured={"error": reason})


# Network: public addresses only ----------------------------------------------------------


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def public_address(host: str, port: int) -> str:
    """The address to connect to; refuses unless every address of the host is public."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as exc:
        raise Refused("dns") from exc
    addresses = [info[4][0] for info in infos]
    if not addresses or not all(_is_public(a) for a in addresses):
        raise Refused("blocked_address")
    return addresses[0]


class PublicOnlyBackend(httpcore.SyncBackend):
    """Opens a socket only to a public address, resolved here for every connection."""

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        address = public_address(host, port)
        return super().connect_tcp(address, port, timeout, local_address, socket_options)


class PublicOnlyTransport(httpx.HTTPTransport):
    """``httpx`` transport whose connections go through ``PublicOnlyBackend``. No proxy from
    the environment: a proxy would resolve names itself and defeat the check."""

    def __init__(self):
        super().__init__(trust_env=False)
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(trust_env=False),
            max_connections=4,
            network_backend=PublicOnlyBackend(),
        )


def _timeout() -> httpx.Timeout:
    return httpx.Timeout(settings.JEEVES_WEB_FETCH_TIMEOUT, connect=5)


def page_client() -> httpx.Client:
    return httpx.Client(
        transport=PublicOnlyTransport(),
        timeout=_timeout(),
        follow_redirects=False,
        trust_env=False,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": (
                "text/html,application/xhtml+xml,application/pdf,text/markdown,text/plain;q=0.9,"
                "*/*;q=0.5"
            ),
            "Accept-Language": "de,en;q=0.8",
        },
    )


# URLs --------------------------------------------------------------------------------------


def normalize(url: str) -> str:
    """The URL as Jeeves fetches it: ``https``, port 443, no credentials, no fragment.
    Raises ``Refused`` for anything else."""
    if not isinstance(url, str) or not url.strip() or len(url) > 2000:
        raise Refused("bad_url")
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError as exc:
        raise Refused("bad_url") from exc
    scheme = parts.scheme.lower()
    if scheme == "http":
        scheme = "https"
    if scheme != "https":
        raise Refused("not_https")
    if parts.username or parts.password:
        raise Refused("credentials")
    host = (parts.hostname or "").rstrip(".").lower()
    if port not in (None, 80, 443):
        raise Refused("port")
    try:
        literal = _is_public(host)
    except ValueError:
        literal = None  # a name, not an address literal: checked when the socket opens
    if literal is False:
        raise Refused("blocked_address")
    if literal is None and (not host or "." not in host):
        raise Refused("bad_url")
    netloc = f"[{host}]" if ":" in host else host
    return urlunsplit(("https", netloc, parts.path or "/", parts.query, ""))


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def domain_matches(host: str, domains) -> bool:
    """``host`` is one of ``domains`` or a subdomain of one."""
    host = host.lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in domains)


# robots.txt --------------------------------------------------------------------------------


def _robots(client: httpx.Client, url: str) -> urllib.robotparser.RobotFileParser:
    parts = urlsplit(url)
    key = f"jeeves:web:robots:{parts.hostname}"
    lines = cache.get(key)
    if lines is None:
        lines = _robots_lines(client, f"https://{parts.netloc}/robots.txt")
        cache.set(key, lines, ROBOTS_CACHE_SECONDS)
    parser = urllib.robotparser.RobotFileParser()
    parser.parse(lines)
    return parser


def _robots_lines(client: httpx.Client, robots_url: str) -> list[str]:
    """RFC 9309: 4xx allows everything, an unreachable file forbids everything."""
    disallow_all = ["User-agent: *", "Disallow: /"]
    try:
        with client.stream("GET", robots_url, timeout=settings.JEEVES_WEB_ROBOTS_TIMEOUT) as r:
            if r.is_redirect:
                return _follow_robots(client, r, robots_url)
            if 400 <= r.status_code < 500:
                return []
            if r.status_code != 200:
                return disallow_all
            body = _read_limited(r, ROBOTS_MAX_BYTES, settings.JEEVES_WEB_ROBOTS_TIMEOUT)[0]
    except (httpx.HTTPError, Refused):
        return disallow_all
    return body.decode("utf-8", "replace").splitlines()


def _follow_robots(client, response, robots_url) -> list[str]:
    """One redirect of robots.txt (common: http→https, www); further ones count as missing."""
    try:
        target = normalize(urljoin(robots_url, response.headers.get("location", "")))
        with client.stream("GET", target, timeout=settings.JEEVES_WEB_ROBOTS_TIMEOUT) as r:
            if 400 <= r.status_code < 500 or r.is_redirect:
                return []
            if r.status_code != 200:
                return ["User-agent: *", "Disallow: /"]
            return (
                _read_limited(r, ROBOTS_MAX_BYTES, settings.JEEVES_WEB_ROBOTS_TIMEOUT)[0]
                .decode("utf-8", "replace")
                .splitlines()
            )
    except (httpx.HTTPError, Refused):
        return ["User-agent: *", "Disallow: /"]


def robots_allow(client: httpx.Client, url: str) -> bool:
    return _robots(client, url).can_fetch(ROBOTS_TOKEN, url)


# Fetching ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Page:
    url: str
    final_url: str
    title: str
    content_type: str
    text: str
    truncated: bool
    images: tuple[dict, ...] = ()


def _read_limited(response: httpx.Response, limit: int, seconds: float) -> tuple[bytes, bool]:
    """At most ``limit`` bytes within ``seconds`` in total (a server that drips its answer is
    cut off, not waited for: the per-read timeout alone would not bound it)."""
    deadline = time.monotonic() + seconds
    chunks, size = [], 0
    for chunk in response.iter_bytes():
        if time.monotonic() > deadline:
            raise Refused("timeout")
        chunks.append(chunk)
        size += len(chunk)
        if size > limit:
            return b"".join(chunks)[:limit], True
    return b"".join(chunks), False


def fetch(url: str, *, client: httpx.Client | None = None) -> Page:
    """Fetch and read one page. Raises ``Refused`` with a reason code."""
    start = normalize(url)
    own = client is None
    client = client or page_client()
    try:
        current = start
        for _ in range(settings.JEEVES_WEB_MAX_REDIRECTS + 1):
            if not robots_allow(client, current):
                raise Refused("robots")
            client.cookies.clear()
            try:
                with client.stream("GET", current) as response:
                    if response.is_redirect:
                        location = response.headers.get("location", "")
                        current = normalize(urljoin(current, location))
                        continue
                    if response.status_code != 200:
                        raise Refused(f"http_{response.status_code}")
                    content_type = (
                        response.headers.get("content-type", "").split(";")[0].strip().lower()
                    )
                    if not is_readable_type(content_type):
                        raise Refused("content_type")
                    data, cut = _read_limited(
                        response,
                        settings.JEEVES_WEB_PAGE_MAX_BYTES,
                        settings.JEEVES_WEB_FETCH_TIMEOUT,
                    )
                    encoding = response.encoding or "utf-8"
            except httpx.TimeoutException as exc:
                raise Refused("timeout") from exc
            except httpx.HTTPError as exc:
                raise Refused("network") from exc
            if content_type in PDF_TYPES and cut:
                raise Refused("too_large")
            title, text = _extract(data, content_type, encoding)
            limit = settings.JEEVES_WEB_PAGE_MAX_CHARS
            truncated = cut or len(text) > limit
            if len(text) > limit:
                text = text[:limit]
            if not text.strip():
                raise Refused("no_text")
            images = page_images(data, encoding, current) if content_type in HTML_TYPES else ()
            return Page(start, current, title, content_type, text, truncated, images)
        raise Refused("redirects")
    finally:
        if own:
            client.close()


class _PageText(HTMLParser):
    """Readable text of a page: headings marked with ``#``, list items with ``-``; scripts,
    styles, navigation, headers, footers, forms and embedded frames dropped."""

    SKIP = {
        "script",
        "style",
        "noscript",
        "template",
        "svg",
        "nav",
        "header",
        "footer",
        "aside",
        "form",
        "iframe",
        "button",
        "select",
        "head",
    }
    VOID = {"br", "hr", "img", "input", "meta", "link", "source", "wbr", "area", "col", "embed"}
    BLOCKS = {"p", "div", "section", "article", "main", "tr", "table", "ul", "ol", "dl", "dt"}
    BLOCKS |= {"dd", "blockquote", "pre", "figure", "figcaption", "br", "hr", "td", "th"}
    HEADINGS = {"h1": "# ", "h2": "## ", "h3": "### ", "h4": "#### ", "h5": "##### "}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title_parts: list[str] = []
        self._skip: list[str] = []
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        if tag in self.SKIP and tag not in self.VOID:
            self._skip.append(tag)
            return
        if self._skip:
            return
        if tag in self.HEADINGS:
            self.parts.append("\n\n" + self.HEADINGS[tag])
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if self._skip:
            if tag == self._skip[-1]:
                self._skip.pop()
            return
        if tag in self.HEADINGS or tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title_parts.append(data)
        elif not self._skip:
            self.parts.append(data)

    def result(self) -> tuple[str, str]:
        raw = "".join(self.parts).replace("\xa0", " ")
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        lines = [line for line in lines if line not in ("-", "#", "##", "###")]
        text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
        return " ".join("".join(self.title_parts).split())[:300], text


def html_text(markup: str) -> tuple[str, str]:
    """``(title, text)`` of an HTML page."""
    parser = _PageText()
    parser.feed(markup or "")
    parser.close()
    return parser.result()


class _PageImages(HTMLParser):
    """The ``og:image`` entries of a page, each with the size and alt text that follow it."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found: list[dict] = []

    def handle_starttag(self, tag, attrs):
        if tag != "meta":
            return
        values = {k: v or "" for k, v in attrs}
        name = (values.get("property") or values.get("name") or "").strip().lower()
        content = values.get("content", "").strip()
        if name in ("og:image", "og:image:url"):
            if not self.found or self.found[-1]["url"] != content:
                self.found.append({"url": content})
        elif self.found and name in ("og:image:width", "og:image:height"):
            if content.isascii() and content.isdigit() and len(content) <= 5:
                self.found[-1][name.rsplit(":", 1)[-1]] = int(content)
        elif self.found and name == "og:image:alt":
            self.found[-1]["alt"] = " ".join(content.split())[:500]


def page_images(data: bytes, encoding: str, base: str) -> tuple[dict, ...]:
    """The images a page names for link previews: ``{"url", "width", "height", "alt"}``, public
    https addresses only. Nothing is downloaded."""
    try:
        markup = data.decode(encoding, "replace")
    except LookupError:
        markup = data.decode("utf-8", "replace")
    parser = _PageImages()
    parser.feed(markup)
    parser.close()
    images = []
    for image in parser.found[:IMAGES_MAX]:
        try:
            images.append({**image, "url": normalize(urljoin(base, image["url"]))})
        except (Refused, ValueError):
            continue
    return tuple(images)


def _extract(data: bytes, content_type: str, encoding: str) -> tuple[str, str]:
    if content_type in PDF_TYPES:
        try:
            reader = PdfReader(io.BytesIO(data))
            pages = [(p.extract_text() or "") for p in reader.pages[:PDF_MAX_PAGES]]
            title = str((reader.metadata or {}).get("/Title") or "")[:300]
        except (PdfReadError, ValueError, KeyError, OSError) as exc:
            raise Refused("unreadable") from exc
        return " ".join(title.split()), "\n\n".join(p.strip() for p in pages if p.strip())
    try:
        decoded = data.decode(encoding, "replace")
    except LookupError:
        decoded = data.decode("utf-8", "replace")
    if is_text_type(content_type):
        return "", decoded.strip()
    return html_text(decoded)


# Search ------------------------------------------------------------------------------------


_TAG = re.compile(r"<[^>]+>")


def _plain(value) -> str:
    """Search snippets carry a few tags (``<strong>``) and entities; plain text only."""
    if not isinstance(value, str):
        return ""
    return " ".join(html.unescape(_TAG.sub("", value)).split())


def search(connection: Connection, query: str, count: int = 8, *, client=None) -> list[dict]:
    """Hits of one Brave query: ``[{"title", "url", "snippet", "age"}]``, https only.
    Raises ``Refused`` (``no_key``, ``timeout``, ``http_<status>``, ``network``)."""
    key = connection.get_secret()
    if not key:
        raise Refused("no_key")
    config = connection.config or {}
    params = {
        "q": query[:QUERY_MAX],
        "count": max(1, min(int(count), COUNT_MAX)),
        "safesearch": "moderate",
        "text_decorations": "false",
    }
    for name in ("country", "search_lang", "ui_lang"):
        value = config.get(name)
        if isinstance(value, str) and value:
            params[name] = value
    own = client is None
    client = client or httpx.Client(timeout=settings.JEEVES_WEB_SEARCH_TIMEOUT)
    try:
        response = client.get(
            BRAVE_URL,
            params=params,
            headers={"Accept": "application/json", "X-Subscription-Token": key},
        )
    except httpx.TimeoutException as exc:
        raise Refused("timeout") from exc
    except httpx.HTTPError as exc:
        raise Refused("network") from exc
    finally:
        if own:
            client.close()
    if response.status_code != 200:
        raise Refused(f"http_{response.status_code}")
    try:
        results = ((response.json() or {}).get("web") or {}).get("results") or []
    except ValueError as exc:
        raise Refused("bad_answer") from exc
    hits = []
    for item in results:
        if not isinstance(item, dict):
            continue
        try:
            url = normalize(item.get("url", ""))
        except Refused:
            continue
        if not str(item.get("url", "")).lower().startswith("https://"):
            continue
        hits.append(
            {
                "title": _plain(item.get("title"))[:300] or host_of(url),
                "url": url,
                "snippet": _plain(item.get("description"))[:600],
                "age": str(item.get("age") or "")[:40],
            }
        )
    return hits


class WebTools:
    """Same interface as ``McpClient`` (``list_tools``, ``call_tool``) for a ``web``
    connection."""

    def __init__(self, connection: Connection, *, search_client=None, page_client=None):
        self.connection = connection
        self.search_client = search_client
        self.page_client = page_client

    def list_tools(self) -> list[ToolSpec]:
        return list(TOOLS)

    def call_tool(self, name: str, arguments: dict) -> ToolResult:
        arguments = arguments if isinstance(arguments, dict) else {}
        if name == "web_search":
            query = arguments.get("query")
            if not isinstance(query, str) or not query.strip():
                return _error("empty_query")
            count = arguments.get("count", 8)
            count = count if isinstance(count, int) and not isinstance(count, bool) else 8
            try:
                hits = search(self.connection, query.strip(), count, client=self.search_client)
            except Refused as exc:
                return _error(exc.reason)
            return ToolResult(is_error=False, structured={"results": hits})
        if name == "fetch_page":
            started = time.monotonic()
            try:
                page = fetch(arguments.get("url", ""), client=self.page_client)
            except Refused as exc:
                return _error(exc.reason)
            return ToolResult(
                is_error=False,
                structured={
                    "url": page.url,
                    "final_url": page.final_url,
                    "title": page.title,
                    "content_type": page.content_type,
                    "text": page.text,
                    "truncated": page.truncated,
                    "images": list(page.images),
                    "ms": int((time.monotonic() - started) * 1000),
                },
            )
        return _error("unknown_tool")
