"""Working in the support area (ADR 0078): cases without a source, follow-ups on a case,
answer as a new mail, a work list with costs, and the same through the MCP server."""

from datetime import timedelta
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from jeeves.agents.tests import SequenceProvider
from jeeves.ai.models import AiCall
from jeeves.ai.providers import override_provider
from jeeves.approvals.models import Proposal
from jeeves.connections.models import Tool
from jeeves.context.models import Matter
from jeeves.orchestration import support
from jeeves.orchestration.models import SupportCase, SupportCaseMessage, Task
from jeeves.orchestration.service import OfferError
from jeeves.orchestration.test_support import GOOD, SupportBase, envelope
from jeeves.orchestration.tests import Jobs

REPLY = {**GOOD, "answer": "Förmlicher Text", "reply": "Ich habe die Antwort förmlicher gemacht."}


class SupportAreaTests(SupportBase):
    def created(self, text="KiGis: PDF-Export bricht ab\nBeim Export kommt Fehler 500.", **kw):
        provider = SequenceProvider([envelope({**GOOD, "reply": ""})])
        with Jobs(self) as q, override_provider("fake", provider):
            with self.captureOnCommitCallbacks(execute=True):
                case = support.create(text, by_user=self.user, **kw)
            q.drain()
        case.refresh_from_db()
        self.provider = provider
        return case

    def asked(self, case, text="Bitte förmlicher.", result=REPLY):
        provider = SequenceProvider([envelope(result)])
        with Jobs(self) as q, override_provider("fake", provider):
            with self.captureOnCommitCallbacks(execute=True):
                support.ask(case, text, by_user=self.user)
            q.drain()
        case.refresh_from_db()
        self.provider = provider
        return case

    # Creating a case without a source

    def test_case_from_typed_text_is_worked_out(self):
        matter = Matter.objects.create(title="Kunde Huber", on_behalf_of=self.user)
        case = self.created(product="KiGis", matter_urn=str(matter.urn), agira_item=815)
        self.assertEqual(case.status, SupportCase.Status.READY)
        self.assertEqual(case.origin, SupportCase.Origin.APP)
        self.assertEqual(case.source_urn, "")
        self.assertEqual(case.title, GOOD["issue_title"])
        self.assertEqual(case.source_title, "KiGis: PDF-Export bricht ab")
        # A product the person named stays, whatever the model says.
        self.assertEqual(case.product, "KiGis")
        task = Task.objects.get(name="support")
        self.assertEqual(
            task.inputs,
            {
                "request": "KiGis: PDF-Export bricht ab\nBeim Export kommt Fehler 500.",
                "title": "KiGis: PDF-Export bricht ab",
                "product": "KiGis",
                "matter_urn": str(matter.urn),
                "agira_item": 815,
            },
        )
        prompt = self.provider.requests[0].messages[0].content
        self.assertIn("Fehler 500", prompt)
        self.assertIn("<matter", prompt)

    def test_case_needs_text_and_known_references(self):
        for kwargs, reason in (
            ({"text": " "}, "empty"),
            ({"text": "x", "matter_urn": "jeeves:matter:999"}, "unknown_matter"),
            ({"text": "x", "agira_item": 0}, "invalid_agira_item"),
            ({"text": "x", "source_urn": "jeeves:mail:999"}, "unknown_source"),
            ({"text": "x" * (support.REQUEST_MAX + 1)}, "too_long"),
        ):
            with self.subTest(reason), self.assertRaises(OfferError) as ctx:
                text = kwargs.pop("text")
                support.create(text, by_user=self.user, **kwargs)
            self.assertEqual(ctx.exception.reason, reason)
        self.assertFalse(SupportCase.objects.exists())

    def test_files_are_stored_and_reach_the_skill_each_in_its_own_section(self):
        log = SimpleUploadedFile("fehler.log", b"Traceback: ZeroDivisionError", "text/plain")
        notes = SimpleUploadedFile("notiz.txt", b"Tritt nur montags auf", "text/plain")
        case = self.created(files=[log, notes])
        self.assertEqual(len(case.upload_urns), 2)
        self.assertEqual(Task.objects.get(name="support").inputs["upload_urns"], case.upload_urns)
        prompt = self.provider.requests[0].messages[0].content
        self.assertIn('<file name="fehler.log">', prompt)
        self.assertIn("ZeroDivisionError", prompt)
        self.assertIn('<file name="notiz.txt">', prompt)
        self.assertEqual([f["name"] for f in support.files(case)], ["fehler.log", "notiz.txt"])

    def test_at_most_five_files(self):
        many = [SimpleUploadedFile(f"{i}.txt", b"x%d" % i, "text/plain") for i in range(6)]
        with self.assertRaises(OfferError) as ctx:
            support.create("Frage", by_user=self.user, files=many)
        self.assertEqual(ctx.exception.reason, "too_many_files")

    def test_a_source_can_be_the_reference_of_a_typed_case(self):
        case = self.created(text="Der Kunde fragt nach.", source_urn=self.mail_urn)
        self.assertEqual(case.source_urn, self.mail_urn)
        inputs = Task.objects.get(name="support").inputs
        self.assertEqual(inputs["source_urn"], self.mail_urn)
        self.assertEqual(inputs["request"], "Der Kunde fragt nach.")

    # Follow-ups

    def test_follow_up_answers_and_revises_the_drafts(self):
        case = self.created()
        support.update(case, by_user=self.user, answer_text="Mein Entwurf")
        case = self.asked(case)
        self.assertEqual(case.status, SupportCase.Status.READY)
        self.assertEqual(case.answer_text, "Förmlicher Text")
        turns = list(case.messages.values_list("role", "text"))
        self.assertEqual(
            turns,
            [
                ("person", "Bitte förmlicher."),
                ("jeeves", "Ich habe die Antwort förmlicher gemacht."),
            ],
        )
        inputs = Task.objects.filter(name="support").order_by("pk").last().inputs
        self.assertEqual(inputs["follow_up"], "Bitte förmlicher.")
        # The model starts from the person's edit, and sees the conversation so far.
        self.assertEqual(inputs["drafts"]["answer"], "Mein Entwurf")
        self.assertEqual(inputs["conversation"], [])

    def test_an_edit_after_the_question_wins(self):
        case = self.created()
        with Jobs(self) as q, override_provider("fake", SequenceProvider([envelope(REPLY)])):
            with self.captureOnCommitCallbacks(execute=True):
                support.ask(case, "Förmlicher bitte", by_user=self.user)
            SupportCase.objects.filter(pk=case.pk).update(
                answer_text="Doch so", edited_at=timezone.now() + timedelta(seconds=5)
            )
            q.drain()
        case.refresh_from_db()
        self.assertEqual(case.answer_text, "Doch so")
        self.assertEqual(case.messages.last().role, SupportCaseMessage.Role.JEEVES)

    def test_reanalysing_never_replaces_the_persons_edits(self):
        case = self.created()
        support.update(case, by_user=self.user, issue_title="Meins")
        with Jobs(self) as q, override_provider("fake", SequenceProvider([envelope(REPLY)])):
            with self.captureOnCommitCallbacks(execute=True):
                support.reanalyse(case, by_user=self.user)
            q.drain()
        case.refresh_from_db()
        self.assertEqual(case.issue_title, "Meins")

    def test_failed_follow_up_keeps_the_case_ready(self):
        case = self.created()
        with Jobs(self) as q, override_provider("fake", SequenceProvider(["kaputt"])):
            with self.captureOnCommitCallbacks(execute=True):
                support.ask(case, "Und?", by_user=self.user)
            q.drain()
        case.refresh_from_db()
        self.assertEqual(case.status, SupportCase.Status.READY)
        self.assertEqual(case.answer_text, GOOD["answer"])
        self.assertIn("keine Antwort", case.messages.last().text)

    def test_follow_up_needs_a_worked_out_open_case(self):
        with Jobs(self):
            with self.captureOnCommitCallbacks(execute=True):
                case = support.create("Frage", by_user=self.user)
        with self.assertRaises(OfferError) as ctx:
            support.ask(case, "Und?", by_user=self.user)
        self.assertEqual(ctx.exception.reason, "busy")
        case = self.created()
        with self.assertRaises(OfferError) as ctx:
            support.ask(case, " ", by_user=self.user)
        self.assertEqual(ctx.exception.reason, "empty")
        support.close(case, by_user=self.user)
        with self.assertRaises(OfferError) as ctx:
            support.ask(case, "Und?", by_user=self.user)
        self.assertEqual(ctx.exception.reason, "closed")

    def test_follow_up_research_builds_on_the_previous_one(self):
        case = self.created()
        case.research_result = {"answer": "Filter fehlt", "confidence": "hoch"}
        self.assertIn("Filter fehlt", support.case_text(case))
        self.assertIn("Beim Export kommt Fehler 500", support.case_text(case))

    # Answer as a new mail

    def test_answer_of_a_typed_case_goes_out_as_a_new_mail_after_approval(self):
        Tool.objects.create(
            connection=self.mailbox.connection,
            name="send_mail",
            schema_hash="x",
            classification=Tool.Classification.WRITE,
            target_args=["mailbox_urn", "to"],
        )
        case = self.created()
        with self.assertRaises(OfferError) as ctx:
            support.propose_answer(case, by_user=self.user)
        self.assertEqual(ctx.exception.reason, "not_mail")
        with self.assertRaises(OfferError) as ctx:
            support.propose_answer_mail(
                case, by_user=self.user, to="kein-mail", subject="x", sender=str(self.mailbox.urn)
            )
        self.assertEqual(ctx.exception.reason, "mail_recipient")
        proposal = support.propose_answer_mail(
            case,
            by_user=self.user,
            to="kunde@example.com",
            subject="Ihr PDF-Export",
            sender=str(self.mailbox.urn),
        )
        action = proposal.actions[0]
        self.assertEqual((proposal.category, proposal.status), ("C", Proposal.Status.PENDING))
        self.assertEqual(action["tool"], "send_mail")
        self.assertEqual(action["arguments"]["to"], "kunde@example.com")
        self.assertEqual(action["arguments"]["text"], GOOD["answer"])
        case.refresh_from_db()
        self.assertEqual(case.answer_proposal_urn, str(proposal.urn))
        with self.assertRaises(OfferError):
            support.propose_answer_mail(
                case, by_user=self.user, to="a@example.com", subject="x", sender=""
            )

    # Work list and costs

    def test_costs_per_case_for_the_list(self):
        case = self.created()
        other = self.created(text="Zweite Frage")
        totals = support.costs_by_case([case, other])
        self.assertEqual(totals[case.pk], support.costs(case)["total"])
        self.assertGreater(totals[case.pk], Decimal(0))
        task = Task.objects.create(
            kind=Task.Kind.RESEARCH,
            name="code-research",
            origin=Task.Origin.USER,
            origin_urn=str(case.urn),
            status=Task.Status.DONE,
            on_behalf_of=self.user,
        )
        AiCall.objects.create(
            provider="anthropic",
            model="m",
            requested_model="m",
            kind=AiCall.Kind.AGENT,
            status=AiCall.Status.OK,
            run_urn=str(task.urn),
            cost_eur=Decimal("0.5"),
        )
        self.assertEqual(support.costs_by_case([case])[case.pk], support.costs(case)["total"])

    # App

    def test_support_area_creates_asks_and_lists(self):
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:support_cases"))
        self.assertContains(page, "Neuer Support-Fall")
        self.assertContains(page, 'enctype="multipart/form-data"')
        provider = SequenceProvider([envelope({**GOOD, "reply": ""}), envelope(REPLY)])
        with Jobs(self) as q, override_provider("fake", provider):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    reverse("web:support_cases"),
                    {
                        "text": "Wie exportiere ich?",
                        "files": [SimpleUploadedFile("bild.txt", b"Screenshot", "text/plain")],
                    },
                )
            q.drain()
            case = SupportCase.objects.get()
            self.assertRedirects(response, reverse("web:support_case", args=[case.pk]))
            page = self.client.get(reverse("web:support_case", args=[case.pk]))
            self.assertContains(page, "Wie exportiere ich?")
            self.assertContains(page, "bild.txt")
            self.assertContains(page, "Rückfragen")
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(reverse("web:support_ask", args=[case.pk]), {"text": "Förmlich?"})
            q.drain()
        page = self.client.get(reverse("web:support_case", args=[case.pk]))
        self.assertContains(page, "Ich habe die Antwort förmlicher gemacht.")
        self.assertContains(page, "Antwort als Mail vorschlagen")
        listing = self.client.get(reverse("web:support_cases"))
        self.assertContains(listing, "Wartet auf dich")
        self.assertContains(listing, GOOD["issue_title"])
        self.assertContains(listing, "Im Support-Bereich")

    def test_empty_request_shows_the_form_again(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse("web:support_cases"), {"text": ""})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(SupportCase.objects.exists())

    def test_other_users_cases_are_not_found(self):
        case = self.created()
        other = type(self.user).objects.create_user("fremd")
        self.client.force_login(other)
        self.assertEqual(
            self.client.post(reverse("web:support_ask", args=[case.pk]), {"text": "x"}).status_code,
            404,
        )


class ResearchResultTests(SupportBase):
    """The deeper research result (hypotheses, steps, workaround) reaches page and issue."""

    RESULT = {
        "answer": "Die Migration mischt Daten- und Schemaänderung.",
        "cause": "RunPython und AlterField in einer atomaren Migration.",
        "hypotheses": [
            {
                "hypothesis": "Aufgeschobene FK-Trigger",
                "evidence": "crm/migrations/0008_lead_quelle_fk.py:12-40",
                "likelihood": "hoch",
            }
        ],
        "locations": [{"path": "crm/migrations/0008.py", "lines": "12-40", "note": "RunPython"}],
        "fix_idea": "Migration aufteilen.",
        "fix_steps": ["Datenmigration in 0008a auslagern", "atomic = False prüfen"],
        "workaround": "Migration einzeln mit --fake nach manueller Prüfung.",
        "verification": "migrate auf Kopie der Datenbank.",
        "confidence": "hoch",
        "open_questions": [],
        "turns": 23,
    }

    def test_markdown_for_the_issue_carries_all_parts(self):
        text = support.research_markdown(self.RESULT)
        self.assertIn("**Hypothesen:**\n- Aufgeschobene FK-Trigger (hoch): crm/migrations", text)
        self.assertIn("1. Datenmigration in 0008a auslagern\n2. atomic = False prüfen", text)
        self.assertIn("**Workaround für die betroffene Installation:**", text)
        self.assertIn("**Prüfen:** migrate auf Kopie", text)

    def test_page_shows_hypotheses_steps_and_turns(self):
        case = SupportCase.objects.create(
            on_behalf_of=self.user,
            origin=SupportCase.Origin.APP,
            status=SupportCase.Status.READY,
            request_text="Migration scheitert",
            source_title="Migration scheitert",
            research=SupportCase.Research.DONE,
            research_result=self.RESULT,
        )
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:support_case", args=[case.pk]))
        self.assertContains(page, "Aufgeschobene FK-Trigger")
        self.assertContains(page, "atomic = False prüfen")
        self.assertContains(page, "Workaround für die Installation")
        self.assertContains(page, "23 Schritte")
