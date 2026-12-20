"""The global search over every area of the app (ADR 0095)."""

from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from jeeves.context import service as context
from jeeves.context.models import Matter, MatterItem
from jeeves.memory.models import Fact
from jeeves.orchestration import search
from jeeves.orchestration.models import SupportCase, Todo, WebResearch

QUESTION = "Was habe ich mit der Allianz zu tun?"


class GlobalSearchTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.user = users.create_user("christian", password="pw")
        self.other = users.create_user("andere", password="pw")
        # No price for the embedding model: the gateway refuses, search runs on keywords only.
        context.index_text(
            "jeeves:note:1",
            kind="note",
            title="Beitragsrechnung Kfz",
            text="Die Allianz Versicherungs-AG schickt die Beitragsrechnung für das Auto.",
            embed=False,
        )
        context.index_text(
            "jeeves:note:2", kind="note", title="Hetzner", text="Rechnung von Hetzner.", embed=False
        )

    def test_a_question_finds_every_area(self):
        todo = Todo.objects.create(
            text="Allianz anrufen wegen Schadenfall", title="Schaden melden", on_behalf_of=self.user
        )
        Todo.objects.create(text="Hetzner kündigen", title="Hetzner", on_behalf_of=self.user)
        by_title = Matter.objects.create(title="Allianz Hausrat", on_behalf_of=self.user)
        by_source = Matter.objects.create(title="Kfz-Versicherung", on_behalf_of=self.user)
        MatterItem.objects.create(
            matter=by_source, urn="jeeves:note:1", kind="note", state=MatterItem.State.ATTACHED
        )
        case = SupportCase.objects.create(
            request_text="Kunde fragt nach der Allianz-Schnittstelle", on_behalf_of=self.user
        )
        research = WebResearch.objects.create(
            question="Wie kündige ich bei der Allianz?", on_behalf_of=self.user
        )
        fact = Fact.objects.create(
            text="Christians Kfz ist bei der Allianz versichert.",
            status=Fact.Status.CONFIRMED,
            origin=Fact.Origin.USER,
            on_behalf_of=self.user,
        )

        result = search.search(QUESTION, user=self.user)

        self.assertEqual(result.terms, ["allianz"])
        self.assertEqual([h.source.urn for h in result.sources], ["jeeves:note:1"])
        self.assertEqual(result.sources[0].match, context.Match.EXACT)
        self.assertEqual([h.obj for h in result.todos], [todo])
        self.assertIn("Allianz anrufen", result.todos[0].snippet)
        self.assertEqual([h.obj for h in result.matters], [by_title, by_source])
        self.assertEqual(result.matters[1].via, "Beitragsrechnung Kfz")
        self.assertEqual([h.obj for h in result.support_cases], [case])
        self.assertEqual([h.obj for h in result.researches], [research])
        self.assertEqual(result.facts, [fact])

    def test_title_counts_double_and_other_users_are_never_found(self):
        body = Todo.objects.create(text="Allianz", title="Anrufen", on_behalf_of=self.user)
        head = Todo.objects.create(text="Hausrat", title="Allianz Hausrat", on_behalf_of=self.user)
        Todo.objects.create(text="Allianz", title="Allianz", on_behalf_of=self.other)
        Matter.objects.create(title="Allianz", on_behalf_of=self.other)
        result = search.search("Allianz", user=self.user)
        self.assertEqual([h.obj for h in result.todos], [head, body])
        self.assertEqual(result.matters, [])

    def test_empty_query_searches_nothing(self):
        result = search.search("   ", user=self.user)
        self.assertEqual((result.terms, result.total), ([], 0))

    def test_snippet_around_the_first_term(self):
        text = "x " * 200 + "die Allianz schreibt" + " y" * 200
        piece = search.snippet(text, ["allianz"])
        self.assertIn("Allianz", piece)
        self.assertTrue(piece.startswith("…") and piece.endswith("…"))
        self.assertEqual(search.snippet("kurz", ["fehlt"]), "kurz")


class RankingBeforeLimitTests(TestCase):
    """The score is computed in PostgreSQL over every eligible row, before LIMIT (ADR 0095)."""

    LIMIT = 5

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.user = users.create_user("christian")
        cls.other = users.create_user("andere")
        cls.now = timezone.now()

    # (model, title field, body field, recency field) of the four ranked areas.
    AREAS = {
        "todos": (Todo, "title", "text", "created_at"),
        "matters": (Matter, "title", "notes", "updated_at"),
        "support_cases": (SupportCase, "issue_title", "request_text", "created_at"),
        "researches": (WebResearch, "title", "question", "created_at"),
    }

    def _ranked(self, area, terms, user=None):
        return getattr(search.search(" ".join(terms), user=user or self.user), area)

    def _make(self, area, user=None, *, title="", body="", days_ago=0):
        model, title_field, body_field, recency = self.AREAS[area]
        obj = model.objects.create(
            **{title_field: title, body_field: body, "on_behalf_of": user or self.user}
        )
        model.objects.filter(pk=obj.pk).update(**{recency: self.now - timedelta(days=days_ago)})
        return obj

    @override_settings(JEEVES_GLOBAL_SEARCH_PER_AREA=LIMIT)
    def test_old_title_match_beats_thirty_newer_weak_matches_in_every_area(self):
        expected = {}
        for area, (model, title, body, _) in self.AREAS.items():
            expected[area] = self._make(area, title="Allianz Hausrat", days_ago=100)
            model.objects.bulk_create(
                [
                    model(on_behalf_of=self.user, **{title: f"Notiz {n}", body: "siehe Allianz"})
                    for n in range(30)
                ]
            )
        result = search.search("Allianz Hausrat", user=self.user)
        for area, strong in expected.items():
            with self.subTest(area=area):
                hits = getattr(result, area)
                self.assertEqual(len(hits), self.LIMIT)
                self.assertEqual(hits[0].obj, strong)

    def test_ties_go_to_the_newest_then_the_highest_pk(self):
        for area in self.AREAS:
            with self.subTest(area=area):
                same = [self._make(area, body="Allianz", days_ago=5) for _ in range(3)]
                newer = self._make(area, body="Allianz", days_ago=1)
                hits = self._ranked(area, ["allianz"])
                expected = [newer, *sorted(same, key=lambda o: o.pk, reverse=True)]
                self.assertEqual([h.obj for h in hits], expected)
                self.assertEqual([h.obj for h in self._ranked(area, ["allianz"])], expected)

    def test_a_term_in_title_and_body_counts_two_not_three(self):
        for area in self.AREAS:
            with self.subTest(area=area):
                both = self._make(area, title="Allianz", body="Allianz Allianz", days_ago=9)
                two_terms = self._make(area, title="x", body="Allianz Hausrat", days_ago=1)
                best = self._make(area, title="Allianz", body="Hausrat", days_ago=20)
                hits = self._ranked(area, ["allianz", "hausrat"])
                # best = 2 + 1; both = 2 + 0 and two_terms = 1 + 1 tie, the newer one first.
                self.assertEqual([h.obj for h in hits], [best, two_terms, both])

    def test_other_users_rows_never_appear_however_strong_or_new(self):
        for area in self.AREAS:
            with self.subTest(area=area):
                mine = self._make(area, body="Allianz", days_ago=50)
                theirs = self._make(area, user=self.other, title="Allianz", body="Allianz")
                self.assertEqual([h.obj for h in self._ranked(area, ["allianz"])], [mine])
                theirs_found = self._ranked(area, ["allianz"], user=self.other)
                self.assertEqual([h.obj for h in theirs_found], [theirs])

    def test_snippets_are_kept(self):
        todo = self._make("todos", title="x", body="lang " * 80 + "die Allianz meldet sich")
        [hit] = self._ranked("todos", ["allianz"])
        self.assertEqual(hit.obj, todo)
        self.assertIn("Allianz", hit.snippet)

    def test_no_terms_find_nothing(self):
        self._make("todos", body="Allianz")
        self.assertEqual(self._ranked("todos", []), [])

    def test_wildcards_are_literal(self):
        self._make("todos", body="500 Äpfel")
        literal = self._make("todos", body="50% Rabatt")
        self.assertEqual([h.obj for h in self._ranked("todos", ["50%"])], [literal])

    def test_long_query_at_the_input_limit(self):
        target = self._make("todos", title="00", body="01", days_ago=3)
        self._make("todos", body="02", days_ago=1)
        terms = [f"{n:02d}" for n in range(150)]
        self.assertLessEqual(len(" ".join(terms)), search.MAX_QUERY_CHARS)
        hits = search._ranked(
            Todo.objects.filter(on_behalf_of=self.user),
            "title",
            ["text", "description"],
            terms,
            self.LIMIT,
            recency="created_at",
        )
        self.assertEqual(hits[0].obj, target)


class SearchPageTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.client.force_login(self.user)
        context.index_text(
            "jeeves:note:1",
            kind="note",
            title="Beitragsrechnung Kfz",
            text="Die Allianz schickt die Beitragsrechnung.",
            embed=False,
        )

    def test_header_has_the_search_field(self):
        page = self.client.get(reverse("web:todos"))
        self.assertContains(page, 'class="global-search"')
        self.assertContains(page, f'action="{reverse("web:search")}"')

    def test_page_groups_hits_and_links_the_context_search(self):
        Todo.objects.create(text="Allianz anrufen", title="Allianz", on_behalf_of=self.user)
        page = self.client.get(reverse("web:search"), {"q": QUESTION})
        self.assertContains(page, "Beitragsrechnung Kfz")
        self.assertContains(page, "Aufgaben")
        self.assertContains(page, reverse("web:context") + "?q=Was%20habe")
        # The page has its own field; the header field is left out there.
        self.assertNotContains(page, 'class="global-search"')

    def test_nothing_found(self):
        page = self.client.get(reverse("web:search"), {"q": "Zebra"})
        self.assertContains(page, "Nichts gefunden.")

    def test_login_required(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("web:search"), {"q": "x"}).status_code, 302)
