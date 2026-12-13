"""Receipt → expense claim in MoneyPlan (ADR 0048)."""

from __future__ import annotations

import base64
import json
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from jsonschema import Draft202012Validator

from jeeves.agents.tests import SequenceProvider
from jeeves.ai.providers import override_provider
from jeeves.approvals import service as approvals
from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.context import service as context
from jeeves.skills import runner
from jeeves.skills.definition import load as load_skill
from jeeves.skills.models import SkillRun
from jeeves.storage import service as storage

SKILL = "receipt-to-moneyplan-expense"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
RESULT = {
    "date": "2026-12-12",
    "amount": 82.14,
    "description": "Tanken Aral Landshut",
    "notes": "48,3 l Super E10",
}


def envelope(result, status="ok"):
    return json.dumps(
        {
            "status": status,
            "result": result,
            "confidence": 0.9,
            "reasoning": "",
            "title": "Auslage 82,14 € vom 12.12.2026: Tanken Aral Landshut",
        }
    )


class ReceiptSkillDefinitionTests(TestCase):
    def test_skill_is_human_in_the_loop_and_offered_for_uploads(self):
        skill = load_skill(SKILL)
        self.assertEqual(skill.category, "C")
        self.assertIn("upload", skill.suggest_for)
        self.assertEqual(skill.label, "Als Auslage nach MoneyPlan")

    def test_one_action_on_the_moneyplan_connection(self):
        (action,) = load_skill(SKILL).actions
        self.assertEqual((action.connection, action.tool), ("moneyplan", "create_expense_claim"))
        sources = {arg: (s.source, s.path) for arg, s in action.arguments.items()}
        # The bytes are the upload the task names; the file name is the upload's own.
        self.assertEqual(sources["content_base64"], ("file", "upload_urn"))
        self.assertEqual(sources["filename"], ("input", "filename"))
        # Only the receipt's values come from the model.
        self.assertEqual(
            {arg for arg, (source, _) in sources.items() if source == "result"},
            {"date", "amount", "description", "notes"},
        )

    def test_result_schema_refuses_implausible_values(self):
        validator = Draft202012Validator(load_skill(SKILL).result_schema)
        self.assertFalse(list(validator.iter_errors(RESULT)))
        for bad in (
            {**RESULT, "amount": 0},
            {**RESULT, "amount": -3.5},
            {**RESULT, "amount": "82,14"},
            {**RESULT, "date": "12.12.2026"},
            {**RESULT, "description": ""},
            {**RESULT, "description": "x" * 61},
            {**RESULT, "recipient": "someone@example.org"},
        ):
            self.assertTrue(list(validator.iter_errors(bad)), bad)


class ReceiptToExpenseFlowTests(TestCase):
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
        self.user = get_user_model().objects.create_user("christian")
        self.conn = Connection.objects.create(name="MoneyPlan", slug="moneyplan", kind="mcp")
        sync_tools(self.conn, [ToolSpec("create_expense_claim")], on_behalf_of=self.user)
        classify_tool(
            Tool.objects.get(connection=self.conn, name="create_expense_claim"),
            "write",
            by_user=self.user,
        )
        self.upload, _ = storage.store(
            ContentFile(PNG, name="tankbeleg.png"), uploaded_by=self.user
        )
        context.index_text(
            str(self.upload.urn),
            kind="upload",
            title="tankbeleg.png",
            text="Bildbeschreibung: Tankbeleg.\nErkannter Text: Summe EUR 82,14",
            embed=False,
        )
        self.inputs = {
            "upload_urn": str(self.upload.urn),
            "filename": "tankbeleg.png",
            "content_type": "image/png",
            "instruction": "Als Auslage nach MoneyPlan",
        }

    def run_skill(self, answer):
        provider = SequenceProvider([answer])
        with override_provider("anthropic", provider):
            run = runner.run_skill(
                SKILL, self.inputs, on_behalf_of=self.user, task_urn="jeeves:task:1"
            )
        return run, provider

    def test_receipt_becomes_a_pending_proposal_without_any_call(self):
        run, provider = self.run_skill(envelope(RESULT))
        self.assertEqual(run.status, SkillRun.Status.OK)
        # The model reads the text Jeeves already has, in its own section.
        message = provider.requests[0].messages[0].content
        self.assertIn("Summe EUR 82,14", message)
        proposal = Proposal.objects.get()
        self.assertEqual((proposal.category, proposal.status), ("C", Proposal.Status.PENDING))
        (action,) = proposal.actions
        self.assertEqual(action["connection"], "moneyplan")
        self.assertEqual(
            action["arguments"],
            {
                **RESULT,
                "filename": "tankbeleg.png",
                "content_base64": {"$file": str(self.upload.urn)},
            },
        )
        self.assertFalse(ActionExecution.objects.exists())

    def test_unreadable_receipt_writes_nothing(self):
        run, _ = self.run_skill(envelope({}, "unclear"))
        self.assertEqual(run.status, SkillRun.Status.UNCLEAR)
        self.assertFalse(ActionExecution.objects.exists())
        for proposal in Proposal.objects.all():
            self.assertEqual(proposal.category, "C")
            self.assertEqual(proposal.status, Proposal.Status.UNCLEAR)

    def test_approved_proposal_sends_the_stored_receipt_once(self):
        self.run_skill(envelope(RESULT))
        proposal = Proposal.objects.get()
        proposal.status = Proposal.Status.APPROVED
        proposal.save()
        calls = []

        class FakeMoneyPlan:
            def call_tool(self, name, arguments):
                calls.append((name, arguments))
                return ToolResult(is_error=False, structured={"id": 7, "status": "pending"})

        approvals.execute(proposal, client_factory=lambda c: FakeMoneyPlan())
        with self.assertRaises(approvals.ProposalError):
            approvals.execute(proposal, client_factory=lambda c: FakeMoneyPlan())
        self.assertEqual(len(calls), 1)
        name, arguments = calls[0]
        self.assertEqual(name, "create_expense_claim")
        self.assertEqual(arguments["content_base64"], base64.b64encode(PNG).decode())
        self.assertEqual(arguments["amount"], 82.14)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.EXECUTED)
