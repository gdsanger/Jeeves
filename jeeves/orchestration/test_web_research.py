"""Web researches (ADR 0087): start, the agent's rounds, the report and its follow-ups."""

import json
from unittest import mock

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from jeeves.agents.tests import SequenceProvider
from jeeves.ai.providers import override_provider
from jeeves.approvals.models import Proposal
from jeeves.connections import web
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.models import Connection, Mailbox, Tool
from jeeves.context import service as context_service
from jeeves.context.models import Matter, Source
from jeeves.orchestration import web_research
from jeeves.orchestration.models import Task, Todo, WebResearch
from jeeves.orchestration.service import OfferError
from jeeves.orchestration.tests import Jobs
from jeeves.skills.models import WebSource
from jeeves.skills.test_web_sources import FakeWeb, hit

REPORT = {
    "title": "Wärmepumpen 2026",
    "answer": "Kurz: lohnt sich.",
    "report": "## Ergebnis\n\nEs lohnt sich [1].\n\n## Quellen\n\n1. A — https://a.example/",
    "open_questions": ["Förderung 2027?"],
}


def decision(action, skill="", inputs=None, status="ok", summary=""):
    return json.dumps(
        {
            "action": action,
            "skill": skill,
            "inputs_json": json.dumps(inputs or {}),
            "status": status,
            "summary": summary,
            "reasoning": "",
        }
    )


def envelope(result, status="ok"):
    return json.dumps(
        {"status": status, "result": result, "confidence": 0.8, "reasoning": "", "title": "t"}
    )


ROUND = {
    "findings": [{"statement": "Lohnt sich", "source_url": "https://a.example/", "quote": "q"}],
    "contradictions": [],
    "open_questions": [],
    "next_queries": [],
    "promising_urls": [],
    "enough": True,
    "summary": "Gut.",
}


@override_settings(JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()])
class WebResearchTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian")
        connection = Connection.objects.create(name="Web", slug="web", kind="web")
        sync_tools(connection, web.TOOLS, on_behalf_of=self.user)
        for tool in Tool.objects.filter(connection=connection):
            classify_tool(tool, "read", by_user=self.user)
        self.web = FakeWeb(
            hits={"wärmepumpe kosten": [hit("https://a.example/")]},
            pages={"https://a.example/": "Wärmepumpen lohnen sich."},
        )

    def run_research(self, answers, **kw):
        provider = SequenceProvider(answers)
        with (
            Jobs(self) as q,
            override_provider("anthropic", provider),
            mock.patch("jeeves.connections.tools.client_for", return_value=self.web),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                research = web_research.start(
                    kw.pop("question", "Lohnt sich eine Wärmepumpe?"), by_user=self.user, **kw
                )
            q.drain()
        research.refresh_from_db()
        self.provider = provider
        return research

    def ready(self, **kw):
        return self.run_research(
            [
                decision(
                    "run_skill",
                    "web-research-round",
                    {
                        "question": "Lohnt sich eine Wärmepumpe?",
                        "queries": ["wärmepumpe kosten"],
                    },
                ),
                envelope(ROUND),
                decision("run_skill", "research-report", {"question": "Lohnt sich?"}),
                envelope(REPORT),
                decision("finish", summary="Fertig."),
            ],
            **kw,
        )

    def test_rounds_and_report_end_in_the_research(self):
        research = self.ready()
        self.assertEqual(research.status, WebResearch.Status.READY)
        self.assertEqual(research.title, "Wärmepumpen 2026")
        self.assertEqual(research.open_questions, ["Förderung 2027?"])
        self.assertGreater(research.cost_eur, 0)
        task = Task.objects.get(name="web-research")
        self.assertEqual(task.followup, Task.Followup.WEB_RESEARCH)
        self.assertEqual(task.origin_urn, str(research.urn))
        self.assertEqual([p.url for p in web_research.pages(research)], ["https://a.example/"])
        # The round's model saw the page; the agent's model never did.
        prompts = [r.messages[0].content for r in self.provider.requests]
        self.assertIn("Wärmepumpen lohnen sich.", prompts[1])
        self.assertNotIn("Wärmepumpen lohnen sich.", prompts[2])
        self.assertIn("<web_findings>", prompts[3])

    def test_background_reaches_the_report_but_never_the_round(self):
        matter = Matter.objects.create(
            title="Jeeves", notes="Code-Recherche mit Agent SDK", on_behalf_of=self.user
        )
        context_service.index_text(
            "outline:doc:adr-0057",
            kind="outline",
            title="ADR 0057",
            text="Jeeves nutzt claude-agent-sdk für Python.",
            embed=False,
        )
        research = self.ready(
            background="Jeeves ist in Python geschrieben.",
            matter=str(matter.pk),
            source_urns=["outline:doc:adr-0057"],
        )
        self.assertEqual(research.matter_urn, str(matter.urn))
        task = Task.objects.get(name="web-research")
        self.assertEqual(task.inputs["background"], "Jeeves ist in Python geschrieben.")
        self.assertEqual(task.inputs["source_urns"], ["outline:doc:adr-0057"])
        prompts = [r.messages[0].content for r in self.provider.requests]
        round_prompt, report_prompt = prompts[1], prompts[3]
        for marker in ("<background>", "Code-Recherche mit Agent SDK", "claude-agent-sdk"):
            self.assertIn(marker, report_prompt)
            self.assertNotIn(marker, round_prompt)

    def test_background_of_someone_else_or_removed_is_refused(self):
        other = get_user_model().objects.create_user("fremd")
        foreign = Matter.objects.create(title="Fremd", on_behalf_of=other)
        with self.assertRaises(OfferError) as ctx:
            web_research.start("Frage", by_user=self.user, matter=foreign.pk)
        self.assertEqual(ctx.exception.reason, "matter")
        Source.objects.create(urn="outline:doc:weg", kind="outline", status="removed")
        with self.assertRaises(OfferError) as ctx:
            web_research.start("Frage", by_user=self.user, source_urns=["outline:doc:weg"])
        self.assertEqual(ctx.exception.reason, "source")
        self.assertFalse(WebResearch.objects.exists())

    def test_task_inputs_are_only_the_persons_settings(self):
        research = self.run_research(
            [decision("finish", status="unclear")],
            urls="https://docs.example/x\n",
            blocked_domains="bad.example",
            max_rounds=2,
        )
        task = Task.objects.get(name="web-research")
        self.assertEqual(
            task.inputs,
            {
                "question": "Lohnt sich eine Wärmepumpe?",
                "max_rounds": 2,
                "pages_per_round": 4,
                "urls": ["https://docs.example/x"],
                "blocked_domains": ["bad.example"],
            },
        )
        self.assertEqual(research.status, WebResearch.Status.FAILED)
        self.assertEqual(research.error_type, "no_report")

    def test_bad_input_is_refused(self):
        for kwargs, reason in (
            ({"question": " "}, "empty"),
            ({"urls": "https://10.0.0.1/"}, "bad_url"),
            ({"max_rounds": 99}, "limits"),
        ):
            with self.subTest(reason=reason), self.assertRaises(OfferError) as ctx:
                web_research.start(kwargs.pop("question", "Frage"), by_user=self.user, **kwargs)
            self.assertEqual(ctx.exception.reason, reason)
        self.assertFalse(WebResearch.objects.exists())

    def test_refresh_takes_the_end_of_a_cancelled_task(self):
        with Jobs(self):
            with self.captureOnCommitCallbacks(execute=True):
                research = web_research.start("Frage", by_user=self.user)
        Task.objects.update(status=Task.Status.CANCELLED, error_type="cancelled")
        research = web_research.refresh(research)
        self.assertEqual((research.status, research.error_type), ("failed", "cancelled"))

    def test_archive_indexes_the_report_as_research(self):
        research = self.ready()
        web_research.archive(research, by_user=self.user)
        source = Source.objects.get(urn=str(research.urn))
        self.assertEqual((source.kind, source.title), ("research", "Wärmepumpen 2026"))
        self.assertIsNotNone(research.archived_at)

    def test_todo_once(self):
        research = self.ready()
        todo = web_research.to_todo(research, by_user=self.user)
        self.assertIn("Wärmepumpen 2026", todo.text)
        with self.assertRaises(OfferError):
            web_research.to_todo(research, by_user=self.user)
        self.assertEqual(Todo.objects.count(), 1)

    def test_issue_targets_are_the_persons_picks_checked_against_agira(self):
        research = self.ready()
        agira = Connection.objects.create(name="Agira", slug="agira", kind="mcp")
        sync_tools(agira, [ToolSpec("create_item")], on_behalf_of=self.user)
        classify_tool(Tool.objects.get(connection=agira), "write", by_user=self.user)
        lists = {
            "projects": [{"id": 25, "name": "Jeeves", "status": ""}],
            "types": [{"id": 2, "name": "Feature", "key": ""}],
        }
        with mock.patch.object(web_research, "issue_choices", return_value=lists):
            with self.assertRaises(OfferError):
                web_research.propose_issue(research, by_user=self.user, project=99, item_type=2)
            proposal = web_research.propose_issue(
                research, by_user=self.user, project=25, item_type=2
            )
        self.assertEqual(proposal.category, "C")
        self.assertEqual(proposal.status, Proposal.Status.PENDING)
        args = proposal.actions[0]["arguments"]
        self.assertEqual((args["project_id"], args["type_id"]), (25, 2))
        self.assertIn("## Quellen", args["description"])

    def test_pages_of_other_tasks_are_not_shown(self):
        research = self.ready()
        WebSource.objects.create(
            task_urn="jeeves:task:999", url="https://x.example/", status="read"
        )
        self.assertEqual(len(web_research.pages(research)), 1)


@override_settings(JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()])
class WebResearchPageTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.client.force_login(self.user)
        self.research = WebResearch.objects.create(
            question="Frage?",
            status=WebResearch.Status.READY,
            title="Bericht <script>",
            answer="Antwort „gut“ – 5 €",
            report="## Teil\n\n- **wichtig** ✓\n- zwei\n\n1. eins\n2. zwei",
            on_behalf_of=self.user,
        )

    def test_start_from_matter_or_source_prefills_the_background(self):
        matter = Matter.objects.create(title="Mein Vorgang", on_behalf_of=self.user)
        Source.objects.create(urn="outline:doc:x", kind="outline", title="Doku X", status="indexed")
        page = self.client.get(reverse("web:matter", args=[matter.pk]))
        self.assertContains(page, f"?vorgang={matter.pk}")
        response = self.client.get(
            reverse("web:researches") + f"?vorgang={matter.pk}&quelle=outline:doc:x"
        )
        form = response.context["form"]
        self.assertEqual(form.initial["matter"], str(matter.pk))
        self.assertEqual(form.initial["source_urns"], ["outline:doc:x"])
        self.assertContains(response, "Doku X")

    def test_list_and_start(self):
        self.assertEqual(self.client.get(reverse("web:researches")).status_code, 200)
        with Jobs(self):
            response = self.client.post(
                reverse("web:researches"),
                {"question": "Was kostet X?", "max_rounds": 3, "pages_per_round": 4},
            )
        research = WebResearch.objects.exclude(pk=self.research.pk).get()
        self.assertRedirects(response, reverse("web:research", args=[research.pk]))

    def test_report_page_escapes_model_text(self):
        response = self.client.get(reverse("web:research", args=[self.research.pk]))
        self.assertContains(response, "Bericht &lt;script&gt;")
        self.assertNotContains(response, "Bericht <script>")

    def test_exports(self):
        for fmt, marker in (
            ("txt", b"Teil"),
            ("md", b"## Teil"),
            ("html", b"<strong>wichtig</strong>"),
            ("pdf", b"%PDF"),
        ):
            with self.subTest(fmt=fmt):
                response = self.client.get(
                    reverse("web:research_export", args=[self.research.pk, fmt])
                )
                self.assertEqual(response.status_code, 200)
                self.assertIn(marker, response.content)
                self.assertIn("attachment", response["Content-Disposition"])
                self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        html = self.client.get(reverse("web:research_export", args=[self.research.pk, "html"]))
        self.assertNotIn(b"<script>", html.content)
        self.assertEqual(
            self.client.get(
                reverse("web:research_export", args=[self.research.pk, "exe"])
            ).status_code,
            404,
        )

    def test_mail_is_prefilled_not_sent(self):
        m365 = Connection.objects.create(name="M365", slug="m365ca", kind=Connection.Kind.M365)
        Mailbox.objects.create(connection=m365, address="ca@example.org")
        response = self.client.post(reverse("web:research_action", args=[self.research.pk, "mail"]))
        self.assertRedirects(
            response,
            reverse("web:mail_new") + f"?recherche={self.research.pk}",
            fetch_redirect_response=False,
        )
        page = self.client.get(response["Location"])
        self.assertContains(page, "Antwort „gut“")
        self.assertFalse(Proposal.objects.exists())

    def test_other_users_research_is_hidden(self):
        other = get_user_model().objects.create_user("fremd")
        self.client.force_login(other)
        self.assertEqual(
            self.client.get(reverse("web:research", args=[self.research.pk])).status_code, 404
        )
        self.assertEqual(
            self.client.get(
                reverse("web:research_export", args=[self.research.pk, "md"])
            ).status_code,
            404,
        )
