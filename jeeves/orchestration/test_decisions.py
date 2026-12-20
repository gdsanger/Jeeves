from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from jeeves.agents.models import AgentRun
from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.memory import service as memory
from jeeves.memory.models import Experience
from jeeves.orchestration import decisions
from jeeves.orchestration.models import Decision
from jeeves.skills.models import SkillRun

ACTION = [{"name": "reply", "connection": "m365", "tool": "draft_reply", "arguments": {}}]


class DecisionFixture:
    """Six unchanged, two edited and two rejected decisions of ``mail-reply@1.2``, plus rule
    approvals, expiries and an unclear proposal that must not move the acceptance."""

    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.now = timezone.now()

    def proposal(self, status, *, skill="mail-reply", version="1.2", decided=True, actions=True):
        run = SkillRun.objects.create(
            skill=skill,
            skill_version=version,
            status=SkillRun.Status.OK,
            task_urn="jeeves:task:1",
            on_behalf_of=self.user,
        )
        return Proposal.objects.create(
            skill=skill,
            run_urn=str(run.urn),
            category="C",
            status=status,
            title="x",
            actions=ACTION if actions else [],
            fingerprint="f",
            on_behalf_of=self.user,
            decided_by=self.user if decided else None,
            decided_at=self.now if decided else None,
        )

    def build_fixture(self):
        for _ in range(6):
            self.proposal(Proposal.Status.EXECUTED)
        for _ in range(2):
            edited = self.proposal(Proposal.Status.EXECUTED)
            audit.record(
                action="approvals.corrected",
                actor_user=self.user,
                on_behalf_of=self.user,
                object_urn=edited.urn,
                skill="mail-reply",
                details={"action_index": 0, "arguments": ["body", "subject"]},
            )
        for _ in range(2):
            self.proposal(Proposal.Status.REJECTED)
        # Not judged by a person: must not move the acceptance.
        for _ in range(3):
            self.proposal(Proposal.Status.EXECUTED, decided=False)
        for _ in range(2):
            self.proposal(Proposal.Status.EXPIRED, decided=False)
        self.proposal(Proposal.Status.REJECTED, actions=False)  # unclear, "Verwerfen"
        self.proposal(Proposal.Status.PENDING, decided=False)  # still open: no row

    def rebuild(self):
        return decisions.rebuild(self.now - timedelta(days=1), self.now + timedelta(days=1))


class DecisionTests(DecisionFixture, TestCase):
    def test_fixture_gives_sixty_percent_unchanged_acceptance(self):
        self.build_fixture()
        self.rebuild()
        totals = decisions.totals(Decision.objects.filter(skill="mail-reply", version="1.2"))
        self.assertEqual(totals["approved"], 6)
        self.assertEqual(totals["edited"], 2)
        self.assertEqual(totals["rejected"], 2)
        self.assertEqual(totals["by_rule"], 3)
        self.assertEqual(totals["expired"], 2)
        self.assertEqual(totals["dismissed"], 1)
        self.assertEqual(totals["human"], 10)
        self.assertAlmostEqual(totals["acceptance"], 0.6)
        self.assertAlmostEqual(totals["edit_rate"], 0.2)

    def test_rebuilding_the_same_period_twice_gives_identical_totals(self):
        self.build_fixture()
        self.rebuild()
        first = decisions.totals(Decision.objects.all())
        rows = list(Decision.objects.order_by("proposal_id").values())
        self.rebuild()
        self.assertEqual(decisions.totals(Decision.objects.all()), first)
        self.assertEqual(list(Decision.objects.order_by("proposal_id").values()), rows)

    def test_open_proposals_have_no_row_and_one_row_per_proposal(self):
        proposal = self.proposal(Proposal.Status.EXECUTED)
        proposal.actions = ACTION * 3
        proposal.save()
        self.proposal(Proposal.Status.PENDING, decided=False)
        self.proposal(Proposal.Status.UNCLEAR, decided=False, actions=False)
        self.assertEqual(self.rebuild(), 1)
        self.assertEqual(Decision.objects.count(), 1)

    def test_edited_fields_are_names_only(self):
        proposal = self.proposal(Proposal.Status.EXECUTED)
        audit.record(
            action="approvals.corrected",
            on_behalf_of=self.user,
            object_urn=proposal.urn,
            details={"arguments": ["body"]},
        )
        audit.record(
            action="approvals.files_attached", on_behalf_of=self.user, object_urn=proposal.urn
        )
        self.rebuild()
        decision = Decision.objects.get()
        self.assertEqual(decision.outcome, Decision.Outcome.EDITED)
        self.assertEqual(decision.edited_fields, ["attachments", "body"])

    def test_execution_failure_is_kept_apart_from_the_approval(self):
        self.proposal(Proposal.Status.FAILED)
        self.proposal(Proposal.Status.FAILED, decided=False)
        self.rebuild()
        totals = decisions.totals(Decision.objects.all())
        self.assertEqual(totals["approved"], 1)
        self.assertEqual(totals["by_rule"], 1)
        self.assertEqual(totals["execution_failed"], 2)
        self.assertEqual(totals["acceptance"], 1.0)

    def test_unclear_proposals_are_dismissed_or_folded_never_rejected(self):
        self.proposal(Proposal.Status.DISMISSED, actions=False)
        self.proposal(Proposal.Status.REJECTED, actions=False)
        self.proposal(Proposal.Status.FOLDED, decided=False, actions=False)
        self.rebuild()
        totals = decisions.totals(Decision.objects.all())
        self.assertEqual((totals["dismissed"], totals["folded"], totals["rejected"]), (2, 1, 0))
        self.assertIsNone(totals["acceptance"])

    def test_versions_are_kept_apart_and_a_missing_run_is_unknown(self):
        self.proposal(Proposal.Status.EXECUTED, version="1.2")
        self.proposal(Proposal.Status.REJECTED, version="1.3")
        self.proposal(Proposal.Status.EXECUTED, version="")
        gone = self.proposal(Proposal.Status.EXECUTED)
        gone.run_urn = "jeeves:run:999999"
        gone.save()
        reconciler = self.proposal(Proposal.Status.EXECUTED, decided=False)
        reconciler.run_urn = "jeeves:reconcile:agira-merges"
        reconciler.save()
        self.rebuild()
        self.assertEqual(Decision.objects.filter(version="1.2").count(), 1)
        self.assertEqual(Decision.objects.filter(version="1.3").count(), 1)
        unknown = Decision.objects.filter(link_known=False)
        self.assertEqual(unknown.count(), 3)
        self.assertEqual(set(unknown.values_list("version", flat=True)), {""})

    def test_agent_runs_carry_the_agent_version(self):
        run = AgentRun.objects.create(
            agent="case-worker",
            agent_version="2.0",
            status=AgentRun.Status.OK,
            phase=AgentRun.Phase.DONE,
            task_urn="jeeves:task:7",
            on_behalf_of=self.user,
        )
        Proposal.objects.create(
            skill="agent:case-worker",
            run_urn=str(run.urn),
            category="C",
            status=Proposal.Status.DISMISSED,
            title="x",
            fingerprint="f",
            on_behalf_of=self.user,
            decided_by=self.user,
        )
        self.rebuild()
        decision = Decision.objects.get()
        self.assertEqual((decision.version, decision.task_urn), ("2.0", "jeeves:task:7"))

    def test_a_proposal_outside_the_period_is_left_alone(self):
        old = self.proposal(Proposal.Status.EXECUTED)
        Proposal.objects.filter(pk=old.pk).update(created_at=self.now - timedelta(days=10))
        self.rebuild()
        self.assertFalse(Decision.objects.exists())

    def test_experience_summary_is_unchanged(self):
        proposal = self.proposal(Proposal.Status.EXECUTED)
        audit.record(
            action="approvals.approved",
            actor_user=self.user,
            on_behalf_of=self.user,
            object_urn=proposal.urn,
            skill="mail-reply",
        )
        memory.condense_experience()
        before = Experience.objects.get(skill="mail-reply").summary
        self.rebuild()
        memory.condense_experience()
        self.assertEqual(Experience.objects.get(skill="mail-reply").summary, before)
        self.assertIn("1 von Christian freigegeben", before)

    def test_the_command_rebuilds_recent_decisions(self):
        self.proposal(Proposal.Status.EXECUTED)
        call_command("rebuild_decisions", "--days", "2", stdout=StringIO())
        self.assertEqual(Decision.objects.count(), 1)
