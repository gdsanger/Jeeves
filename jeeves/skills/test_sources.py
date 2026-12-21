import json
from unittest import mock

import yaml
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings

from jeeves.ai.providers import override_provider
from jeeves.ai.providers.fake import FakeProvider
from jeeves.approvals.models import Proposal
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import McpError, ToolResult
from jeeves.connections.models import Connection, Tool, ToolInvocation
from jeeves.rules.models import Rule
from jeeves.skills import sources
from jeeves.skills.definition import CONTEXT_SOURCES, lint
from jeeves.skills.runner import run_skill

from .tests import TempSkills, write_skill


class NoActionEvidenceTests(SimpleTestCase):
    """Code, not the model, decides whether "nothing to do" is supported. The shapes are
    assumptions until checked against a sanitized deployed ``get_issue_details`` answer."""

    def details(self, *, handled, text="Invalid credentials", level="warning"):
        return {
            "level": level,
            "latestEvent": {
                "message": text,
                "entries": [{"type": "exception", "mechanism": {"handled": h}} for h in handled],
            },
        }

    def test_handled_login_rejection_is_supported(self):
        evidence = self.details(handled=[True])
        self.assertTrue(sources.no_action_supported(evidence, "invalid_credentials"))

    def test_unhandled_mixed_or_missing_evidence_stays_visible(self):
        for evidence in (
            self.details(handled=[True, False]),
            self.details(handled=[False]),
            self.details(handled=[]),
            self.details(handled=[True], text="Authentication backend unreachable"),
            self.details(handled=[True], level="fatal"),
            None,
        ):
            self.assertFalse(sources.no_action_supported(evidence, "invalid_credentials"))

    def test_unknown_reason_is_unsupported(self):
        self.assertFalse(sources.no_action_supported(self.details(handled=[True]), "other"))


DETAILS = {
    "issue": {"shortId": "JEEVES-1A", "title": "TypeError: 'NoneType' object"},
    "event": {"stacktrace": "jeeves/orchestration/mail.py in sync_mailbox"},
}


class FakeClient:
    """Answers per tool name; records every call."""

    def __init__(self, answers=None, error=None):
        self.answers, self.error, self.calls = answers or {}, error, []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if self.error:
            raise self.error
        return self.answers[name]


def patched(client):
    return mock.patch("jeeves.connections.tools.client_for", return_value=client)


class ContractTests(SimpleTestCase):
    def test_every_declarable_source_has_a_builder(self):
        self.assertEqual(set(sources.BUILDERS), set(CONTEXT_SOURCES))


class LintTests(TempSkills):
    def meta(self, value):
        folder = write_skill(self.root)
        meta = yaml.safe_load((folder / "jeeves.yaml").read_text())
        meta["context_sources"] = value
        (folder / "jeeves.yaml").write_text(yaml.safe_dump(meta))
        return lint(folder)

    def test_known_sources_pass(self):
        self.assertEqual(self.meta(["sentry_issue", "search"]), [])

    def test_unknown_or_repeated_source_is_refused(self):
        self.assertTrue(self.meta(["shell"]))
        self.assertTrue(self.meta(["search", "search"]))
        self.assertTrue(self.meta("search"))


@override_settings(JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()])
class SectionTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian")
        self.sentry = Connection.objects.create(
            name="Sentry", slug="sentry", kind="mcp", config={"organization": "angerlabs"}
        )
        sync_tools(self.sentry, [ToolSpec("get_issue_details")], on_behalf_of=self.user)
        self.agira = Connection.objects.create(name="Agira", slug="agira", kind="mcp")
        sync_tools(self.agira, [ToolSpec("list_open_items")], on_behalf_of=self.user)

    def classify(self, connection, name, value="read"):
        classify_tool(Tool.objects.get(connection=connection, name=name), value, by_user=self.user)

    def test_sentry_details_are_not_read_without_read_classification(self):
        client = FakeClient()
        with patched(client):
            text = sources.sentry_issue({"sentry_issue": "JEEVES-1A"}, on_behalf_of=self.user)
        self.assertIn("nicht verfügbar", text)
        self.assertEqual(client.calls, [])
        self.classify(self.sentry, "get_issue_details", "write")
        with patched(client):
            sources.sentry_issue({"sentry_issue": "JEEVES-1A"}, on_behalf_of=self.user)
        self.assertEqual(client.calls, [])

    def test_sentry_details_land_in_their_own_section(self):
        self.classify(self.sentry, "get_issue_details")
        client = FakeClient(
            {"get_issue_details": ToolResult(is_error=False, texts=[], structured=DETAILS)}
        )
        with patched(client):
            text = sources.sentry_issue({"sentry_issue": "JEEVES-1A"}, on_behalf_of=self.user)
        self.assertTrue(text.startswith("<sentry_issue>") and text.endswith("</sentry_issue>"))
        self.assertIn("sync_mailbox", text)
        self.assertEqual(
            client.calls,
            [("get_issue_details", {"issueId": "JEEVES-1A", "organizationSlug": "angerlabs"})],
        )
        self.assertEqual(ToolInvocation.objects.get().is_write, False)

    def test_long_details_are_shortened_and_a_failure_is_named(self):
        self.classify(self.sentry, "get_issue_details")
        big = ToolResult(is_error=False, texts=["x" * (sources.SENTRY_MAX_CHARS + 500)])
        with patched(FakeClient({"get_issue_details": big})):
            text = sources.sentry_issue({"sentry_issue": "J-1"}, on_behalf_of=self.user)
        self.assertLess(len(text), sources.SENTRY_MAX_CHARS + 100)
        self.assertIn("[…]", text)
        with patched(FakeClient(error=McpError("down"))):
            text = sources.sentry_issue({"sentry_issue": "J-1"}, on_behalf_of=self.user)
        self.assertIn("nicht abrufbar", text)

    def test_agira_items_come_from_the_rule_project(self):
        self.classify(self.agira, "list_open_items")
        Rule.objects.create(
            name="Sentry jeeves → Agira 25",
            skill="sentry-to-agira",
            conditions=[{"field": "input.sentry_project", "op": "eq", "value": "jeeves"}],
            effect={"targets": {"agira_project": 25, "agira_type": 1}},
        )
        items = [{"id": 7, "title": "Mail-Abruf hängt", "status": "Working"}, {"id": "x"}]
        client = FakeClient(
            {"list_open_items": ToolResult(is_error=False, texts=[json.dumps(items)])}
        )
        with patched(client):
            text = sources.agira_open_items(
                {"sentry_issue": "J-1", "sentry_project": "jeeves"},
                on_behalf_of=self.user,
                skill="sentry-to-agira",
            )
        self.assertEqual(client.calls, [("list_open_items", {"project_id": 25})])
        self.assertIn("#7 [Working] Mail-Abruf hängt", text)
        with patched(client):
            text = sources.agira_open_items(
                {"sentry_issue": "J-1", "sentry_project": "kigis"},
                on_behalf_of=self.user,
                skill="sentry-to-agira",
            )
        self.assertIn("Kein Agira-Projekt", text)
        self.assertEqual(len(client.calls), 1)

    def test_search_section_uses_the_context_service(self):
        hit = mock.Mock(title="Mail-Eingang", source_urn="outline:document:abc", text="Baseline")
        with mock.patch.object(sources.context, "search", return_value=[hit]) as search:
            text = sources.search(
                {"title": "TypeError", "sentry_culprit": "mail.sync"}, on_behalf_of=self.user
            )
        search.assert_called_once_with("TypeError mail.sync", limit=sources.SEARCH_LIMIT)
        self.assertIn('<hit title="Mail-Eingang" urn="outline:document:abc">', text)
        self.assertEqual(sources.search({}, on_behalf_of=self.user), "")


@override_settings(JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()])
class RepositorySkillTests(TestCase):
    """The shipped skill ``sentry-to-agira`` end to end, with a fake model."""

    def setUp(self):
        self.user = get_user_model().objects.create_user("christian")
        self.sentry = Connection.objects.create(name="Sentry", slug="sentry", kind="mcp")
        sync_tools(self.sentry, [ToolSpec("get_issue_details")], on_behalf_of=self.user)
        classify_tool(Tool.objects.get(name="get_issue_details"), "read", by_user=self.user)
        self.agira = Connection.objects.create(name="Agira", slug="agira", kind="mcp")
        schema = {"type": "object", "properties": {"project_id": {}, "type_id": {}}}
        sync_tools(self.agira, [ToolSpec("create_item", "", schema)], on_behalf_of=self.user)
        classify_tool(
            Tool.objects.get(name="create_item"),
            "write",
            by_user=self.user,
            target_args=["project_id", "type_id"],
        )
        Rule.objects.create(
            name="Sentry jeeves → Agira 25",
            skill="sentry-to-agira",
            conditions=[{"field": "input.sentry_project", "op": "eq", "value": "jeeves"}],
            effect={"targets": {"agira_project": 25, "agira_type": 3}},
        )

    def run_skill(self):
        answer = json.dumps(
            {
                "status": "ok",
                "result": {
                    "title": "TypeError beim Mail-Abruf",
                    "description": "## Fehler\n…",
                    "product": "Jeeves",
                },
                "confidence": 0.7,
                "reasoning": "Stacktrace zeigt sync_mailbox.",
                "title": "Sentry JEEVES-1A als Issue",
            }
        )
        client = FakeClient(
            {"get_issue_details": ToolResult(is_error=False, texts=[], structured=DETAILS)}
        )
        with override_provider("anthropic", FakeProvider("anthropic", text=answer)) as fake:
            with patched(client), mock.patch.object(sources.context, "search", return_value=[]):
                run = run_skill(
                    "sentry-to-agira",
                    {"sentry_issue": "JEEVES-1A", "sentry_project": "jeeves", "title": "TypeError"},
                    on_behalf_of=self.user,
                    task_urn="jeeves:task:1",
                )
        return run, fake

    def test_analysis_becomes_a_pending_agira_proposal_in_the_rule_project(self):
        run, fake = self.run_skill()
        self.assertEqual(run.status, "ok")
        prompt = fake.requests[0].messages[0].content
        for section in ("<input>", "<sentry_issue>", "<context>", "<agira_items"):
            self.assertIn(section, prompt)
        proposal = Proposal.objects.get()
        self.assertEqual(proposal.status, Proposal.Status.PENDING)
        self.assertEqual(proposal.category, "C")
        args = proposal.actions[0]["arguments"]
        self.assertEqual((args["project_id"], args["type_id"]), (25, 3))
        self.assertEqual(args["title"], "TypeError beim Mail-Abruf")


class AgiraSimilarRankingTests(SimpleTestCase):
    """Similar Agira items are ranked by code, not by a model (ADR 0057)."""

    def test_rank_by_shared_title_words(self):
        from jeeves.skills.sources import rank_items

        items = [
            {"id": 1, "title": "Login schlägt fehl"},
            {"id": 2, "title": "Export liefert leere Datei"},
            {"id": 3, "title": "Export im Kalender"},
            {"id": "x", "title": "Export kaputt"},
            {"id": 4},
        ]
        ranked = rank_items("Der Export liefert eine leere Datei beim Kunden", items)
        self.assertEqual([item["id"] for _, item in ranked], [2, 3])
        self.assertEqual(rank_items("", items), [])


class SupportSourceSectionTests(TestCase):
    """``agira_similar`` section for the support skill (ADR 0057)."""

    def test_similar_items_with_details_of_the_best_ones(self):
        from jeeves.connections.mcp_client import ToolResult
        from jeeves.context.models import Source
        from jeeves.skills import sources

        Source.objects.create(urn="jeeves:mail:5", kind="mail", title="Export", status="indexed")
        overview = {
            "open": {"items": [{"id": 7, "title": "Export liefert leere Datei", "status": "x"}]},
            "closed": {"items": [{"id": 3, "title": "Login hakt"}]},
        }

        def fake_call(slug, tool, arguments, on_behalf_of):
            if tool == "list_items_overview":
                return ToolResult(is_error=False, structured=overview[arguments["state"]])
            if tool == "get_item":
                self.assertEqual(arguments, {"item_id": 7})
                return ToolResult(
                    is_error=False,
                    structured={"description": "Leer", "solution_description": "Cache leeren"},
                )
            raise AssertionError(tool)

        inputs = {"source_urn": "jeeves:mail:5", "title": "Export liefert leere Datei"}
        with (
            mock.patch.object(sources, "_call", fake_call),
            mock.patch.object(sources.context, "text_for", return_value="Der Export ist leer."),
        ):
            similar = sources.agira_similar(inputs, on_behalf_of=None)
        self.assertIn("#7 [x] Export liefert leere Datei", similar)
        self.assertIn("Lösung:\nCache leeren", similar)
        self.assertNotIn("Login", similar)


class SupportAgiraItemSectionTests(TestCase):
    """``agira_item``: the Agira issue a person named as the reference of a case (ADR 0078)."""

    def test_named_item_with_description_and_solution(self):
        from jeeves.connections.mcp_client import ToolResult
        from jeeves.skills import sources

        calls = []

        def fake_call(slug, tool, arguments, on_behalf_of):
            calls.append((slug, tool, arguments))
            return ToolResult(
                is_error=False,
                structured={
                    "title": "Export leer",
                    "status": "Testing",
                    "description": "Leerer Export",
                    "solution_description": "Filter ergänzt",
                },
            )

        with mock.patch.object(sources, "_call", fake_call):
            section = sources.agira_item({"agira_item": 815}, on_behalf_of=None)
            self.assertEqual(sources.agira_item({}, on_behalf_of=None), "")
            self.assertEqual(sources.agira_item({"agira_item": True}, on_behalf_of=None), "")
        self.assertEqual(calls, [("agira", "get_item", {"item_id": 815})])
        self.assertTrue(section.startswith('<agira_item id="815">'))
        self.assertIn("#815 [Testing] Export leer", section)
        self.assertIn("Lösung:\nFilter ergänzt", section)

    def test_missing_tool_is_said_in_the_section(self):
        from jeeves.skills import sources

        section = sources.agira_item({"agira_item": 3}, on_behalf_of=None)
        self.assertIn("nicht verfügbar", section)

    def test_outline_documents_count_as_sources_for_the_search(self):
        from jeeves.skills import sources

        self.assertEqual(
            sources._source_urn({"source_urn": "outline:document:abc"}), "outline:document:abc"
        )
        self.assertEqual(sources._source_urn({"source_urn": "kaputt"}), "")
