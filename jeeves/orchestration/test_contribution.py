from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from jeeves.agents.models import AgentRun
from jeeves.ai.models import AiCall
from jeeves.approvals.models import Proposal
from jeeves.orchestration import contribution, decisions
from jeeves.orchestration.models import ContributionBaseline
from jeeves.orchestration.test_decisions import DecisionFixture
from jeeves.skills.models import SkillRun


def call(run_urn: str, cost: str):
    return AiCall.objects.create(
        provider="anthropic",
        model="m",
        requested_model="m",
        kind=AiCall.Kind.STRUCTURED,
        status=AiCall.Status.OK,
        run_urn=run_urn,
        cost_eur=Decimal(cost),
    )


class ContributionTests(DecisionFixture, TestCase):
    """The contribution report (ADR 0117) on top of the decisions of ADR 0116."""

    def finish_runs(self):
        SkillRun.objects.update(finished_at=self.now)

    def row(self, report, skill, version):
        for s in report["skills"]:
            for r in s["versions"]:
                if (s["skill"], r["version"]) == (skill, version):
                    return r
        raise AssertionError(f"no row {skill}@{version}")

    def test_the_decision_fixture_reconciles_with_the_report(self):
        self.build_fixture()
        self.rebuild()
        report = contribution.report(self.user, 30, now=self.now)
        row = self.row(report, "mail-reply", "1.2")
        self.assertEqual(row["sample"], 10)
        self.assertEqual(row["acceptance"], 60)
        self.assertEqual(row["edit_rate"], 20)
        self.assertEqual(row["by_rule"], 3)
        self.assertFalse(row["small_sample"])
        self.assertEqual(report["acceptance"], 60)

    def test_zero_denominators_show_no_data(self):
        self.proposal(Proposal.Status.EXECUTED, decided=False)
        self.rebuild()
        report = contribution.report(self.user, 30, now=self.now)
        row = self.row(report, "mail-reply", "1.2")
        self.assertIsNone(row["acceptance"])
        self.assertIsNone(row["cost_per_run"])
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:contribution"))
        self.assertContains(page, "Keine Daten")
        self.assertContains(page, "kleine Stichprobe")

    def test_each_charge_appears_once(self):
        agent = AgentRun.objects.create(
            agent="case-worker",
            agent_version="2.0",
            status=AgentRun.Status.OK,
            phase=AgentRun.Phase.DONE,
            task_urn="jeeves:task:7",
            on_behalf_of=self.user,
            finished_at=self.now,
            cost_eur=Decimal("3.00"),  # already holds its step below: never added again
        )
        step = SkillRun.objects.create(
            skill="mail-reply",
            skill_version="1.2",
            status=SkillRun.Status.OK,
            task_urn="jeeves:task:7",
            source_urn=f"jeeves:agentstep:{agent.pk}-1",
            on_behalf_of=self.user,
            finished_at=self.now,
            cost_eur=Decimal("2.00"),
        )
        call(str(agent.urn), "1.00")
        call(str(step.urn), "2.00")
        call("", "0.50")  # embeddings without a run
        report = contribution.report(self.user, 30, now=self.now)
        self.assertEqual(report["booked"], Decimal("3.50"))
        self.assertEqual(report["unallocated"], Decimal("0.50"))
        self.assertEqual(self.row(report, "agent:case-worker", "2.0")["cost"], Decimal("1.00"))
        self.assertEqual(self.row(report, "mail-reply", "1.2")["cost"], Decimal("2.00"))
        per_row = sum(r["cost"] for s in report["skills"] for r in s["versions"])
        self.assertEqual(per_row + report["unallocated"], report["booked"])

    def test_cost_per_completed_run(self):
        for _ in range(2):
            run = SkillRun.objects.create(
                skill="mail-reply",
                skill_version="1.2",
                status=SkillRun.Status.OK,
                task_urn="jeeves:task:1",
                on_behalf_of=self.user,
                finished_at=self.now,
            )
            call(str(run.urn), "0.30")
        SkillRun.objects.create(
            skill="mail-reply",
            skill_version="1.2",
            status=SkillRun.Status.RUNNING,
            task_urn="jeeves:task:1",
            on_behalf_of=self.user,
        )
        row = self.row(contribution.report(self.user, 30, now=self.now), "mail-reply", "1.2")
        self.assertEqual(row["runs"], 2)
        self.assertEqual(row["cost_per_run"], Decimal("0.30"))

    def test_a_version_comparison_shows_both_samples_and_flags_an_unusual_change(self):
        for _ in range(5):
            self.proposal(Proposal.Status.EXECUTED, version="1.2")
        for _ in range(2):
            self.proposal(Proposal.Status.EXECUTED, version="1.10")
        rejected = [self.proposal(Proposal.Status.REJECTED, version="1.10") for _ in range(3)]
        self.rebuild()
        report = contribution.report(self.user, 30, now=self.now)
        skill = report["skills"][0]
        self.assertEqual(skill["comparison"]["new"]["version"], "1.10")
        self.assertEqual(skill["comparison"]["new"]["sample"], 5)
        self.assertEqual(skill["comparison"]["old"]["sample"], 5)
        unusual = skill["comparison"]["new"]["unusual"]
        self.assertEqual(unusual["delta"], -60)
        self.assertEqual({d.proposal_id for d in unusual["decisions"]}, {p.pk for p in rejected})
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:contribution") + "?tage=7")
        self.assertContains(page, "(n = 5) gegen 1.2 (n = 5)")
        self.assertContains(page, reverse("web:proposal", args=[rejected[0].pk]))

    def test_small_samples_are_never_flagged(self):
        self.proposal(Proposal.Status.EXECUTED, version="1.2")
        self.proposal(Proposal.Status.REJECTED, version="1.3")
        self.rebuild()
        skill = contribution.report(self.user, 30, now=self.now)["skills"][0]
        self.assertIsNone(skill["comparison"]["new"]["unusual"])
        self.assertTrue(skill["comparison"]["new"]["small_sample"])

    def test_unknown_versions_are_their_own_row(self):
        self.proposal(Proposal.Status.EXECUTED, version="")
        self.rebuild()
        report = contribution.report(self.user, 30, now=self.now)
        self.assertTrue(self.row(report, "mail-reply", "")["unknown"])
        self.assertEqual(report["unknown"], 1)

    def test_time_estimate_only_with_a_baseline(self):
        self.build_fixture()
        self.rebuild()
        self.assertIsNone(contribution.report(self.user, 30, now=self.now)["saved_minutes"])
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:contribution"))
        self.assertNotContains(page, "Geschätzte Zeitersparnis")
        self.client.post(
            reverse("web:contribution_baseline"),
            {"skill": "mail-reply", "manual_minutes": "10", "review_minutes": "2"},
        )
        # 11 executed (6 + 2 + 3 by rule) × 10 − 10 judged × 2 = 90
        report = contribution.report(self.user, 30, now=self.now)
        self.assertEqual(report["saved_minutes"], 90)
        page = self.client.get(reverse("web:contribution"))
        self.assertContains(page, "Schätzung aus deinen Zeitannahmen")
        self.client.post(
            reverse("web:contribution_baseline"),
            {"skill": "mail-reply", "manual_minutes": "0"},
        )
        self.assertFalse(ContributionBaseline.objects.exists())

    def test_windows_are_seven_thirty_and_ninety_days(self):
        old = self.proposal(Proposal.Status.EXECUTED)
        Proposal.objects.filter(pk=old.pk).update(created_at=self.now - timedelta(days=20))
        decisions.rebuild(self.now - timedelta(days=100), self.now + timedelta(days=1))
        self.assertEqual(contribution.report(self.user, 7, now=self.now)["totals"]["total"], 0)
        self.assertEqual(contribution.report(self.user, 30, now=self.now)["totals"]["total"], 1)
        self.assertEqual(contribution.report(self.user, 999, now=self.now)["days"], 30)
