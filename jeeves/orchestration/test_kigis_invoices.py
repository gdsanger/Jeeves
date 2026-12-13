"""Uploaded invoices to KiGis, and handing an upload on to another skill (ADR 0052)."""

from __future__ import annotations

import base64
import json
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse
from jsonschema import Draft202012Validator

from jeeves.agents.tests import SequenceProvider
from jeeves.ai.providers import override_provider
from jeeves.approvals import service as approvals
from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.context import service as context
from jeeves.orchestration import uploads
from jeeves.orchestration.models import Task
from jeeves.orchestration.service import OfferError
from jeeves.skills import runner
from jeeves.skills.definition import load as load_skill
from jeeves.storage import service as storage

OUTGOING = "outgoing-invoice-to-kigis"
INCOMING = "incoming-invoice-to-kigis"
RECEIPT = "receipt-to-moneyplan-expense"
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
OUT_RESULT = {
    "kind": "rechnung",
    "invoice_number": "R10008",
    "customer": "Karl Ebner GmbH & Co. KG",
    "invoice_date": "2026-12-01",
    "amount": "1.190,00 €",
}
IN_RESULT = {
    "supplier": "Hetzner Online GmbH",
    "invoice_number": "2026-1234",
    "invoice_date": "2026-12-02",
    "amount": "59,50 €",
    "due_date": "",
}


def envelope(result, status="ok", title="Rechnung"):
    return json.dumps(
        {"status": status, "result": result, "confidence": 0.9, "reasoning": "", "title": title}
    )


class InvoiceSkillDefinitionTests(TestCase):
    def test_both_skills_are_human_in_the_loop_and_offered_for_uploads(self):
        for name, label in (
            (OUTGOING, "Als Ausgangsrechnung nach KiGis"),
            (INCOMING, "Als Eingangsrechnung nach KiGis"),
        ):
            skill = load_skill(name)
            self.assertEqual(skill.category, "C")
            self.assertIn("upload", skill.suggest_for)
            self.assertEqual(skill.label, label)

    def test_outgoing_uploads_then_imports_the_same_file(self):
        upload, import_ = load_skill(OUTGOING).actions
        self.assertEqual((upload.connection, upload.tool), ("kigis", "dokument_hochladen"))
        self.assertEqual((import_.connection, import_.tool), ("kigis", "beleg_importieren"))
        sources = {arg: (s.source, s.path) for arg, s in upload.arguments.items()}
        self.assertEqual(sources["inhalt"], ("file", "upload_urn"))
        self.assertEqual(sources["dateiname"], ("input", "filename"))
        self.assertEqual(import_.arguments["dokument_id"].source, "previous")
        # The model only says whether it is an invoice or a correction.
        self.assertEqual(
            {arg for arg, s in import_.arguments.items() if s.source == "result"}, {"typ"}
        )

    def test_incoming_uploads_then_records_the_same_file(self):
        upload, record = load_skill(INCOMING).actions
        self.assertEqual((upload.connection, upload.tool), ("kigis", "dokument_hochladen"))
        self.assertEqual((record.connection, record.tool), ("kigis", "eingangsbeleg_erfassen"))
        self.assertEqual(upload.arguments["inhalt"].source, "file")
        self.assertEqual(record.arguments["dokument_id"].source, "previous")
        for action in (upload, record):
            self.assertFalse([a for a, s in action.arguments.items() if s.source == "result"])

    def test_result_schemas_refuse_extra_and_malformed_values(self):
        out = Draft202012Validator(load_skill(OUTGOING).result_schema)
        inc = Draft202012Validator(load_skill(INCOMING).result_schema)
        self.assertFalse(list(out.iter_errors(OUT_RESULT)))
        self.assertFalse(list(inc.iter_errors(IN_RESULT)))
        self.assertFalse(list(inc.iter_errors({**IN_RESULT, "due_date": "2026-12-16"})))
        for bad in (
            {**OUT_RESULT, "kind": "angebot"},
            {**OUT_RESULT, "invoice_date": "01.12.2026"},
            {**OUT_RESULT, "dokument_id": "d1"},
        ):
            self.assertTrue(list(out.iter_errors(bad)), bad)
        for bad in (
            {**IN_RESULT, "due_date": "bald"},
            {**IN_RESULT, "invoice_number": ""},
            {**IN_RESULT, "partner_id": "p1"},
        ):
            self.assertTrue(list(inc.iter_errors(bad)), bad)


class _UploadCase(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        media = override_settings(
            STORAGES={
                "default": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {"location": tmp.name},
                },
                "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
            }
        )
        media.enable()
        self.addCleanup(media.disable)
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.upload, _ = storage.store(ContentFile(PDF, name="R10008.pdf"), uploaded_by=self.user)
        context.index_text(
            str(self.upload.urn),
            kind="upload",
            title="R10008.pdf",
            text="Perculasoft e.K. Rechnung R10008 an Karl Ebner GmbH & Co. KG, 1.190,00 €",
            embed=False,
        )
        self.inputs = {
            "upload_urn": str(self.upload.urn),
            "filename": "R10008.pdf",
            "content_type": "application/pdf",
        }

    def run_skill(self, name, answer, inputs=None):
        with override_provider("anthropic", SequenceProvider([answer])):
            return runner.run_skill(
                name, inputs or self.inputs, on_behalf_of=self.user, task_urn="jeeves:task:1"
            )


class OutgoingInvoiceFlowTests(_UploadCase):
    def test_approved_invoice_is_uploaded_and_imported_once(self):
        conn = Connection.objects.create(name="KiGis", slug="kigis", kind="mcp")
        sync_tools(
            conn,
            [ToolSpec("dokument_hochladen"), ToolSpec("beleg_importieren")],
            on_behalf_of=self.user,
        )
        for tool in Tool.objects.filter(connection=conn):
            classify_tool(tool, "write", by_user=self.user)
        self.run_skill(OUTGOING, envelope(OUT_RESULT))
        proposal = Proposal.objects.get()
        self.assertEqual((proposal.category, proposal.status), ("C", Proposal.Status.PENDING))
        self.assertFalse(ActionExecution.objects.exists())
        proposal.status = Proposal.Status.APPROVED
        proposal.save()
        calls = []

        class FakeKiGis:
            def call_tool(self, name, arguments):
                calls.append((name, arguments))
                if name == "dokument_hochladen":
                    return ToolResult(is_error=False, structured={"id": "d7", "neu": True})
                return ToolResult(is_error=False, structured={"id": "d7", "eingereiht": True})

        approvals.execute(proposal, client_factory=lambda c: FakeKiGis())
        with self.assertRaises(approvals.ProposalError):
            approvals.execute(proposal, client_factory=lambda c: FakeKiGis())
        self.assertEqual([name for name, _ in calls], ["dokument_hochladen", "beleg_importieren"])
        self.assertEqual(
            calls[0][1],
            {
                "dateiname": "R10008.pdf",
                "inhalt": base64.b64encode(PDF).decode(),
                "typ": "rechnung",
            },
        )
        self.assertEqual(calls[1][1], {"dokument_id": "d7", "typ": "rechnung"})


class HandOnTests(_UploadCase):
    def unclear_receipt(self):
        self.run_skill(
            RECEIPT, envelope({}, "unclear", "Keine Auslage: R10008 ist eine eigene Rechnung")
        )
        return Proposal.objects.get(skill=RECEIPT)

    def test_unclear_upload_proposal_offers_the_other_upload_skills(self):
        names = {s.name for s in uploads.alternatives(self.unclear_receipt())}
        self.assertIn(OUTGOING, names)
        self.assertIn(INCOMING, names)
        self.assertNotIn(RECEIPT, names)

    def test_hand_on_closes_the_proposal_and_runs_the_chosen_skill_on_the_same_file(self):
        proposal = self.unclear_receipt()
        task = uploads.hand_on(proposal, OUTGOING, by_user=self.user)
        proposal.refresh_from_db()
        self.assertNotIn(proposal.status, Proposal.OPEN)
        self.assertEqual(proposal.decision_note, "Weitergegeben: Als Ausgangsrechnung nach KiGis")
        self.assertEqual((task.kind, task.name), (Task.Kind.SKILL, OUTGOING))
        # Inputs are built from the stored upload, not taken from the earlier run.
        self.assertEqual(
            task.inputs,
            {**self.inputs, "instruction": "Als Ausgangsrechnung nach KiGis"},
        )
        self.assertEqual(task.origin, Task.Origin.USER)
        with self.assertRaises((OfferError, approvals.ProposalError)):
            uploads.hand_on(proposal, INCOMING, by_user=self.user)

    def test_only_declared_upload_skills_can_take_over(self):
        proposal = self.unclear_receipt()
        for name in (RECEIPT, "sentry-to-agira", "no-such-skill", ""):
            with self.assertRaises(OfferError):
                uploads.hand_on(proposal, name, by_user=self.user)
        self.assertIn(Proposal.objects.get(pk=proposal.pk).status, Proposal.OPEN)

    def test_a_file_already_in_work_there_is_not_started_twice(self):
        proposal = self.unclear_receipt()
        Task.objects.create(
            kind=Task.Kind.SKILL,
            name=OUTGOING,
            inputs=self.inputs,
            on_behalf_of=self.user,
            origin=Task.Origin.USER,
            status=Task.Status.QUEUED,
        )
        with self.assertRaises(OfferError):
            uploads.hand_on(proposal, OUTGOING, by_user=self.user)
        self.assertIn(Proposal.objects.get(pk=proposal.pk).status, Proposal.OPEN)

    def test_proposals_without_an_upload_offer_nothing(self):
        proposal = approvals.create(
            skill=RECEIPT,
            run_urn="jeeves:run:999",
            category="C",
            title="T",
            summary="",
            actions=[],
            on_behalf_of=self.user,
            unclear=True,
        )
        self.assertEqual(uploads.alternatives(proposal), [])
        other = approvals.create(
            skill="triage-mail",
            run_urn="jeeves:run:1",
            category="C",
            title="T",
            summary="",
            actions=[],
            on_behalf_of=self.user,
            unclear=True,
        )
        self.assertEqual(uploads.alternatives(other), [])

    def test_page_shows_the_choice_and_a_click_hands_on(self):
        proposal = self.unclear_receipt()
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:proposal", args=[proposal.pk]))
        self.assertContains(page, "Stattdessen")
        self.assertContains(page, "Als Ausgangsrechnung nach KiGis")
        response = self.client.post(
            reverse("web:proposal_hand_on", args=[proposal.pk]), {"skill": OUTGOING}
        )
        self.assertRedirects(response, reverse("web:inbox"), fetch_redirect_response=False)
        self.assertTrue(Task.objects.filter(name=OUTGOING).exists())
        page = self.client.get(reverse("web:proposal", args=[proposal.pk]))
        self.assertNotContains(page, "Stattdessen")
