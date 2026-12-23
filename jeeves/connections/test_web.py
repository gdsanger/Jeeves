"""Web search and page fetching (ADR 0087)."""

import socket
from unittest import mock

import httpx
from cryptography.fernet import Fernet
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings

from jeeves.connections import web
from jeeves.connections.models import Connection
from jeeves.connections.tools import client_for

ROBOTS_OPEN = "User-agent: *\nAllow: /\n"


def client(routes: dict, calls: list | None = None) -> httpx.Client:
    """A client whose answers come from ``routes`` (url -> httpx.Response or callable)."""

    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(str(request.url))
        answer = routes.get(str(request.url)) or routes.get(str(request.url.copy_with(query=None)))
        if answer is None:
            return httpx.Response(404)
        return answer(request) if callable(answer) else answer

    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def html(body: str, status: int = 200, **headers) -> httpx.Response:
    return httpx.Response(
        status, headers={"content-type": "text/html; charset=utf-8", **headers}, text=body
    )


class NormalizeTests(SimpleTestCase):
    def test_http_becomes_https_and_fragment_goes(self):
        self.assertEqual(web.normalize("http://Example.org/a?b=1#top"), "https://example.org/a?b=1")

    def test_refusals(self):
        cases = {
            "ftp://example.org/": "not_https",
            "file:///etc/passwd": "not_https",
            "https://user:pw@example.org/": "credentials",
            "https://example.org:8443/": "port",
            "https://localhost/": "bad_url",
            "https://127.0.0.1/": "blocked_address",
            "https://10.0.0.5/": "blocked_address",
            "https://169.254.169.254/latest/meta-data/": "blocked_address",
            "https://[::1]/": "blocked_address",
            "https://[::ffff:192.168.1.1]/": "blocked_address",
            "": "bad_url",
        }
        for url, reason in cases.items():
            with self.subTest(url=url), self.assertRaises(web.Refused) as ctx:
                web.normalize(url)
            self.assertEqual(ctx.exception.reason, reason)

    def test_domain_matches_subdomains_only(self):
        self.assertTrue(web.domain_matches("docs.python.org", ["python.org"]))
        self.assertTrue(web.domain_matches("python.org", ["python.org"]))
        self.assertFalse(web.domain_matches("evilpython.org", ["python.org"]))


class PublicAddressTests(SimpleTestCase):
    def info(self, *addresses):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 443)) for a in addresses]

    def test_public_name_resolves(self):
        with mock.patch("socket.getaddrinfo", return_value=self.info("93.184.216.34")):
            self.assertEqual(web.public_address("example.org", 443), "93.184.216.34")

    def test_any_private_address_refuses_dns_rebinding(self):
        answer = self.info("93.184.216.34", "192.168.178.1")
        with mock.patch("socket.getaddrinfo", return_value=answer):
            with self.assertRaises(web.Refused) as ctx:
                web.public_address("rebind.example", 443)
        self.assertEqual(ctx.exception.reason, "blocked_address")

    def test_backend_connects_to_the_checked_address_only(self):
        backend = web.PublicOnlyBackend()
        with (
            mock.patch("socket.getaddrinfo", return_value=self.info("10.1.2.3")),
            mock.patch("httpcore.SyncBackend.connect_tcp") as connect,
        ):
            with self.assertRaises(web.Refused):
                backend.connect_tcp("intranet.example", 443)
        connect.assert_not_called()
        with (
            mock.patch("socket.getaddrinfo", return_value=self.info("93.184.216.34")),
            mock.patch("httpcore.SyncBackend.connect_tcp") as connect,
        ):
            backend.connect_tcp("example.org", 443)
        self.assertEqual(connect.call_args.args[0], "93.184.216.34")

    def test_page_client_ignores_proxy_environment(self):
        with mock.patch.dict("os.environ", {"HTTPS_PROXY": "http://proxy.invalid:3128"}):
            page_client = web.page_client()
        self.assertIsInstance(page_client._transport, web.PublicOnlyTransport)
        self.assertFalse(page_client._mounts)
        page_client.close()


class FetchTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def test_reads_html_without_navigation_and_scripts(self):
        page = html(
            "<html><head><title>Titel</title><script>evil()</script></head><body>"
            "<nav>Menü</nav><h1>Überschrift</h1><p>Inhalt &amp; mehr</p>"
            "<ul><li>Punkt</li></ul><footer>Impressum</footer></body></html>"
        )
        result = web.fetch(
            "https://example.org/a",
            client=client(
                {
                    "https://example.org/robots.txt": httpx.Response(200, text=ROBOTS_OPEN),
                    "https://example.org/a": page,
                }
            ),
        )
        self.assertEqual(result.title, "Titel")
        self.assertIn("# Überschrift", result.text)
        self.assertIn("Inhalt & mehr", result.text)
        self.assertIn("- Punkt", result.text)
        for hidden in ("evil", "Menü", "Impressum"):
            self.assertNotIn(hidden, result.text)

    def test_robots_disallow_is_honoured(self):
        calls = []
        robots = httpx.Response(200, text="User-agent: JeevesBot\nDisallow: /privat/\n")
        with self.assertRaises(web.Refused) as ctx:
            web.fetch(
                "https://example.org/privat/x",
                client=client(
                    {
                        "https://example.org/robots.txt": robots,
                        "https://example.org/privat/x": html("x"),
                    },
                    calls,
                ),
            )
        self.assertEqual(ctx.exception.reason, "robots")
        self.assertEqual(calls, ["https://example.org/robots.txt"])

    def test_missing_robots_allows_and_broken_robots_forbids(self):
        page = {"https://example.org/": html("<p>ok</p>")}
        self.assertEqual(web.fetch("https://example.org/", client=client(page)).text, "ok")
        cache.clear()
        broken = {**page, "https://example.org/robots.txt": httpx.Response(503)}
        with self.assertRaises(web.Refused) as ctx:
            web.fetch("https://example.org/", client=client(broken))
        self.assertEqual(ctx.exception.reason, "robots")

    def test_redirect_to_a_private_address_is_refused(self):
        routes = {
            "https://example.org/go": httpx.Response(302, headers={"location": "http://10.0.0.1/"}),
        }
        with self.assertRaises(web.Refused) as ctx:
            web.fetch("https://example.org/go", client=client(routes))
        self.assertEqual(ctx.exception.reason, "blocked_address")

    @override_settings(JEEVES_WEB_MAX_REDIRECTS=1)
    def test_too_many_redirects(self):
        routes = {
            "https://example.org/a": httpx.Response(302, headers={"location": "/b"}),
            "https://example.org/b": httpx.Response(302, headers={"location": "/c"}),
        }
        with self.assertRaises(web.Refused) as ctx:
            web.fetch("https://example.org/a", client=client(routes))
        self.assertEqual(ctx.exception.reason, "redirects")

    def test_other_content_types_are_refused(self):
        routes = {
            "https://example.org/x.zip": httpx.Response(
                200, headers={"content-type": "application/zip"}, content=b"PK"
            )
        }
        with self.assertRaises(web.Refused) as ctx:
            web.fetch("https://example.org/x.zip", client=client(routes))
        self.assertEqual(ctx.exception.reason, "content_type")

    def test_markdown_json_and_feeds_are_read_as_text(self):
        for content_type, body in (
            ("text/markdown; charset=utf-8", "# Release notes\n\n- neu"),
            ("application/json", '{"version": "5.5"}'),
            ("application/rss+xml", "<rss><item>Neu</item></rss>"),
            ("text/csv", "a;b\n1;2"),
        ):
            with self.subTest(content_type=content_type):
                cache.clear()
                routes = {
                    "https://example.org/x": httpx.Response(
                        200, headers={"content-type": content_type}, text=body
                    )
                }
                result = web.fetch("https://example.org/x", client=client(routes))
                self.assertEqual(result.text, body)

    def test_scripts_and_style_sheets_stay_refused(self):
        for content_type in ("text/javascript", "text/css", "image/png"):
            with self.subTest(content_type=content_type):
                self.assertFalse(web.is_readable_type(content_type))

    @override_settings(JEEVES_WEB_PAGE_MAX_CHARS=20)
    def test_long_text_is_cut(self):
        routes = {"https://example.org/": html("<p>" + "wort " * 50 + "</p>")}
        result = web.fetch("https://example.org/", client=client(routes))
        self.assertTrue(result.truncated)
        self.assertLessEqual(len(result.text), 20)

    def test_cookies_are_not_kept(self):
        seen = []

        def page(request):
            seen.append(request.headers.get("cookie"))
            return html("<p>x</p>", **{"set-cookie": "track=1; Path=/"})

        c = client({"https://example.org/": page})
        web.fetch("https://example.org/", client=c)
        web.fetch("https://example.org/", client=c)
        self.assertEqual(seen, [None, None])


@override_settings(JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()])
class SearchTests(TestCase):
    def setUp(self):
        self.connection = Connection.objects.create(
            name="Web", slug="web", kind="web", config={"country": "DE"}
        )
        self.connection.set_secret("brave-key")
        self.connection.save()

    def test_search_sends_key_and_keeps_https_hits(self):
        sent = {}

        def answer(request):
            sent["key"] = request.headers["x-subscription-token"]
            sent["country"] = request.url.params["country"]
            return httpx.Response(
                200,
                json={
                    "web": {
                        "results": [
                            {"title": "<b>A</b>", "url": "https://a.example/x", "description": "d"},
                            {"title": "B", "url": "http://b.example/"},
                            {"title": "C", "url": "https://127.0.0.1/"},
                        ]
                    }
                },
            )

        hits = web.search(self.connection, "frage", client=client({web.BRAVE_URL: answer}))
        self.assertEqual(sent, {"key": "brave-key", "country": "DE"})
        self.assertEqual([h["url"] for h in hits], ["https://a.example/x"])
        self.assertEqual(hits[0]["title"], "A")

    def test_client_for_web_connection_offers_two_read_tools(self):
        tools = client_for(self.connection).list_tools()
        self.assertEqual([t.name for t in tools], ["web_search", "fetch_page"])

    def test_tool_errors_are_results_not_exceptions(self):
        tools = web.WebTools(self.connection, page_client=client({}))
        result = tools.call_tool("fetch_page", {"url": "https://10.0.0.1/"})
        self.assertTrue(result.is_error)
        self.assertEqual(result.structured, {"error": "blocked_address"})

    def test_fetch_page_names_the_pages_own_preview_images(self):
        page = html(
            '<head><meta property="og:image" content="/a/w.jpg">'
            '<meta property="og:image:width" content="1200">'
            '<meta property="og:image:height" content="630">'
            '<meta property="og:image" content="https://example.org/a/t.jpg">'
            '<meta property="og:image:alt" content="Motiv &amp; mehr">'
            '<meta property="og:image" content="https://10.0.0.1/x.jpg"></head><p>Text</p>'
        )
        tools = web.WebTools(self.connection, page_client=client({"https://example.org/x": page}))
        result = tools.call_tool("fetch_page", {"url": "https://example.org/x"})
        self.assertEqual(
            result.structured["images"],
            [
                {"url": "https://example.org/a/w.jpg", "width": 1200, "height": 630},
                {"url": "https://example.org/a/t.jpg", "alt": "Motiv & mehr"},
            ],
        )
