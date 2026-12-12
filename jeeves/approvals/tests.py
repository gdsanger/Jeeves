from datetime import timedelta
from pathlib import Path

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from jeeves.approvals import service
from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.audit.models import AuditEntry
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import McpError, ToolResult
from jeeves.connections.models import Connection, Tool

ACTION = {"name": "a", "connection": "agira", "tool": "t", "arguments": {"x": 1}, "target_args": []}


class Client:
    def __init__(self, error=None):
        self.calls, self.error = [], error

    def call_tool(self, name, arguments):
        self.calls.append(name)
        if self.error:
            raise self.error
        return ToolResult(is_error=False)


@override_settings(JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()])
class ApprovalTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian")
        self.conn = Connection.objects.create(name="Agira", slug="agira", kind="mcp")
        sync_tools(self.conn, [ToolSpec("t")], on_behalf_of=self.user)
        classify_tool(Tool.objects.get(), "write", by_user=self.user)
        self.client_ = Client()
        self._orig = service.call_tool

        def fake_call(connection, tool, arguments, *, on_behalf_of, client=None):
            return self._orig(
                connection, tool, arguments, on_behalf_of=on_behalf_of, client=self.client_
            )

        service.call_tool = fake_call

    def tearDown(self):
        service.call_tool = self._orig

    def proposal(self, category="C", actions=None):
        return service.create(
            skill="triage",
            run_urn="jeeves:run:1",
            category=category,
            title="T",
            actions=actions if actions is not None else [ACTION],
            on_behalf_of=self.user,
        )

    def test_approve_executes_actions_once(self):
        p = self.proposal()
        p = service.approve(p, by_user=self.user, expected_fingerprint=p.fingerprint)
        self.assertEqual(p.status, Proposal.Status.EXECUTED)
        self.assertEqual(self.client_.calls, ["t"])
        p.status = Proposal.Status.APPROVED  # even if somebody tried again
        p.save()
        service.execute(p)
        self.assertEqual(self.client_.calls, ["t"])
        self.assertEqual(ActionExecution.objects.count(), 1)
        self.assertTrue(AuditEntry.objects.filter(action="approvals.approved").exists())

    def test_stale_fingerprint_does_nothing(self):
        p = self.proposal()
        old = p.fingerprint
        service.correct(p, by_user=self.user, action_index=0, arguments={"x": 2})
        with self.assertRaises(service.ProposalError) as ctx:
            service.approve(p, by_user=self.user, expected_fingerprint=old)
        self.assertEqual(ctx.exception.reason, "stale")
        self.assertEqual(self.client_.calls, [])

    def test_tampered_actions_are_stale(self):
        p = self.proposal()
        Proposal.objects.filter(pk=p.pk).update(actions=[{**ACTION, "arguments": {"x": 99}}])
        with self.assertRaises(service.ProposalError):
            service.approve(p, by_user=self.user, expected_fingerprint=p.fingerprint)

    def test_expired_proposal_cannot_be_approved(self):
        p = self.proposal()
        Proposal.objects.filter(pk=p.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        with self.assertRaises(service.ProposalError) as ctx:
            service.approve(p, by_user=self.user, expected_fingerprint=p.fingerprint)
        self.assertEqual(ctx.exception.reason, "expired")
        self.assertEqual(Proposal.objects.get().status, Proposal.Status.EXPIRED)

    def test_expire_due(self):
        p = self.proposal()
        Proposal.objects.filter(pk=p.pk).update(expires_at=timezone.now() - timedelta(days=1))
        self.assertEqual(service.expire_due(), 1)

    def test_reject_and_dismiss(self):
        p = service.reject(self.proposal(), by_user=self.user)
        self.assertEqual(p.status, Proposal.Status.REJECTED)
        unclear = service.create(
            skill="s",
            run_urn="jeeves:run:2",
            category="C",
            title="?",
            actions=[],
            on_behalf_of=self.user,
            unclear=True,
        )
        self.assertEqual(service.reject(unclear, by_user=self.user).status, "dismissed")

    def test_only_category_a_is_approved_by_rule(self):
        with self.assertRaises(service.ProposalError):
            service.approve_by_rule(self.proposal("C"))
        p = service.approve_by_rule(self.proposal("A"))
        self.assertEqual(p.status, Proposal.Status.EXECUTED)
        self.assertIsNone(p.decided_by)

    def test_failure_stops_following_actions(self):
        self.client_.error = McpError("boom", error_type="http_500")
        p = self.proposal(actions=[ACTION, {**ACTION, "name": "b"}])
        p = service.approve(p, by_user=self.user, expected_fingerprint=p.fingerprint)
        self.assertEqual(p.status, Proposal.Status.FAILED)
        statuses = list(ActionExecution.objects.values_list("status", flat=True))
        self.assertEqual(statuses, ["error", "skipped"])
        self.assertEqual(len(self.client_.calls), 1)


class ApprovalOnlyInTheAppContract(TestCase):
    """Approving happens only in the app, never via MCP or chat (CLAUDE.md)."""

    def test_mcp_server_and_api_never_approve(self):
        root = Path(__file__).resolve().parent.parent
        for package in ("mcp_server", "api"):
            for file in (root / package).rglob("*.py"):
                text = file.read_text()
                for forbidden in ("approve(", "approve_by_rule(", "approvals.service"):
                    self.assertNotIn(forbidden, text, f"{file} must not approve")
