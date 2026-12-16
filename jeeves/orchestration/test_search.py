"""The global search over every area of the app (ADR 0095)."""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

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
