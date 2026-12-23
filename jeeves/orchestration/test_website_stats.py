"""The website's figures in the weekly review, read from Umami (ADR 0143)."""

from datetime import date
from unittest import mock

import httpx
from cryptography.fernet import Fernet
from django.test import SimpleTestCase, override_settings
from django.urls import reverse

from jeeves.connections import umami
from jeeves.connections.models import Connection
from jeeves.orchestration import website_stats, weekly_review
from jeeves.orchestration.models import SocialPost, WebsiteWeek
from jeeves.orchestration.test_weekly_review import NOW, WEEK, Base

KEYS = override_settings(JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()])
SITE = "90e2ab35-1f23-414f-ac27-2706fab3eb0c"
ARTICLE = "https://example.org/logbuch/neu.html"


class FakeUmami:
    """Umami's reading API (3.x) for one website; keeps the requests it saw."""

    def __init__(self, since="2026-11-01T08:00:00.000Z", status=200):
        self.since, self.status, self.seen = since, status, []

    def __call__(self, request):
        self.seen.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": "secret detail"})
        path = request.url.path.removeprefix(f"/api/websites/{SITE}")
        query = dict(request.url.params)
        if path == "":
            return httpx.Response(200, json={"id": SITE, "domain": "example.org"})
        if path == "/daterange":
            return httpx.Response(200, json={"startDate": self.since, "endDate": self.since})
        if path == "/stats":
            return httpx.Response(
                200, json={"pageviews": "310", "visitors": 120, "visits": 150, "comparison": {}}
            )
        rows = {
            "path": [
                {"x": "/", "y": 90},
                {"x": "/logbuch/neu.html", "y": 40},
                {"x": ".evil.example/", "y": 9},
            ],
            "referrer": [{"x": "linkedin.com", "y": 30}, {"x": None, "y": 1}],
            "utmCampaign": [{"x": "logbuch-neu", "y": 17}]
            if query.get("utmSource") == "linkedin"
            else [],
        }
        return httpx.Response(200, json=rows[query["type"]])


@KEYS
class AddressTests(SimpleTestCase):
    def test_the_key_travels_unencrypted_only_inside_the_own_network(self):
        for good in (
            "https://umami.example.org/",
            "http://umami:3000",
            "http://192.168.1.5:3000",
            "http://box.local",
        ):
            self.assertEqual(umami.base_url(good), good.rstrip("/"))
        for bad in (
            "http://umami.example.org",
            "http://8.8.8.8",
            "https://user:pw@umami.example.org",
            "ftp://umami",
            "",
            None,
        ):
            with self.subTest(bad), self.assertRaises(umami.UmamiError):
                umami.base_url(bad)

    def test_only_reading_paths_leave(self):
        connection = Connection(
            kind="umami", config={"url": "https://u.example", "website_id": SITE}
        )
        connection.set_secret("umami_key")
        fake = FakeUmami()
        client = umami.UmamiClient(connection, httpx.Client(transport=httpx.MockTransport(fake)))
        for path in ("/sessions", "/reset", "/../users"):
            with self.assertRaises(umami.UmamiError):
                client.get(path)
        self.assertEqual(fake.seen, [])


@KEYS
class WebsiteTests(Base):
    def connect(self, fake):
        connection = Connection.objects.create(
            name="Umami",
            slug="umami",
            kind="umami",
            config={"url": "http://umami:3000", "website_id": SITE},
        )
        connection.set_secret("umami_key")
        connection.save()
        real = umami.UmamiClient
        patch = mock.patch.object(
            website_stats,
            "UmamiClient",
            lambda source, http=None: real(
                source, httpx.Client(transport=httpx.MockTransport(fake))
            ),
        )
        patch.start()
        self.addCleanup(patch.stop)
        return fake

    def test_without_a_connection_the_report_is_unchanged(self):
        report = weekly_review.generate(self.user, WEEK)
        self.assertNotIn("website", report.figures)
        self.assertNotIn("website_visitors", weekly_review.totals(report.figures))
        self.assertFalse(WebsiteWeek.objects.exists())

    def test_figures_of_the_week_with_visitors_per_post(self):
        SocialPost.objects.create(
            on_behalf_of=self.user, article_url=ARTICLE, article_title="Neu", settled=True
        )
        fake = self.connect(FakeUmami())
        report = weekly_review.generate(self.user, WEEK)
        website = report.figures["website"]
        self.assertEqual(
            (website["visitors"], website["visits"], website["pageviews"]), (120, 150, 310)
        )
        # The start page is left out, and a path that would change the link's host.
        self.assertEqual(website["pages"], [{"path": "/logbuch/neu.html", "visitors": 40}])
        self.assertEqual(website["referrers"], [{"domain": "linkedin.com", "visitors": 30}])
        self.assertEqual(
            website["posts"],
            [
                {
                    "network": "LinkedIn",
                    "campaign": "logbuch-neu",
                    "visitors": 17,
                    "title": "Neu",
                }
            ],
        )
        request = next(r for r in fake.seen if r.url.path.endswith("/stats"))
        self.assertEqual(request.headers["authorization"], "Bearer umami_key")
        self.assertEqual(int(request.url.params["startAt"]), WEEK.start_at.timestamp() * 1000)
        self.assertEqual(int(request.url.params["endAt"]), WEEK.end_at.timestamp() * 1000 - 1)
        row = next(r for r in weekly_review.comparison(report) if r["key"] == "website_visitors")
        self.assertEqual((row["value"], row["previous"]), (120, 120))

    def test_a_week_read_completely_is_never_read_again(self):
        fake = self.connect(FakeUmami())
        first = weekly_review.generate(self.user, WEEK).figures
        count = len(fake.seen)
        self.assertEqual(weekly_review.generate(self.user, WEEK).figures, first)
        self.assertEqual(len(fake.seen), count)

    def test_a_week_counted_in_part_is_shown_but_not_compared(self):
        self.connect(FakeUmami(since="2026-12-10T09:00:00.000Z"))
        report = weekly_review.generate(self.user, WEEK)
        self.assertEqual(report.figures["website"]["counted_from"], "2026-12-10")
        self.assertIsNone(weekly_review.totals(report.figures)["website_visitors"])
        # The week before the first visit is unavailable, not zero.
        self.assertFalse(report.previous["website"]["available"])

    def test_a_failure_leaves_the_rest_of_the_report_and_is_tried_again(self):
        fake = self.connect(FakeUmami(status=401))
        report = weekly_review.generate(self.user, WEEK)
        self.assertEqual(
            report.figures["website"],
            {"available": False, "reason": "Umami lehnt den API-Schlüssel ab"},
        )
        self.assertIn("approvals", report.figures)
        fake.status = 200
        self.assertTrue(weekly_review.generate(self.user, WEEK).figures["website"]["available"])

    def test_a_week_that_has_not_ended_is_not_read(self):
        fake = self.connect(FakeUmami())
        self.assertGreater(date(2026, 12, 21), NOW.date())
        week = weekly_review.Week(date(2026, 12, 14), date(2026, 12, 21))
        self.assertIsNone(website_stats.ensure(week))
        self.assertEqual(fake.seen, [])

    def test_the_page_shows_stored_figures_and_never_calls_umami(self):
        fake = self.connect(FakeUmami())
        report = weekly_review.generate(self.user, WEEK)
        count = len(fake.seen)
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:weekly_review", args=[report.pk]))
        self.assertContains(page, "120 Besucher")
        self.assertContains(page, "https://example.org/logbuch/neu.html")
        self.assertContains(page, "linkedin.com")
        self.assertEqual(len(fake.seen), count)
