from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.agents.models import AgentRun
from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.orchestration import autonomy
from jeeves.orchestration.models import Event, Task
from jeeves.skills.models import SkillRun


class AutonomyTests(TestCase):
    """Degree of autonomy (ADR 0045): counted by code, notices are not cases."""

    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.other = get_user_model().objects.create_user("fremd")
        self.now = timezone.now()

    def task(self, name="mail-triage", *, days_ago=0, status=Task.Status.DONE, result="ok", **kw):
        task = Task.objects.create(
            kind=kw.pop("kind", Task.Kind.SKILL),
            name=name,
            origin=Task.Origin.EVENT,
            status=status,
            result_status=result,
            on_behalf_of=kw.pop("user", self.user),
            finished_at=self.now - timedelta(days=days_ago, minutes=1),
            **kw,
        )
        return task

    def proposal(self, task, status, *, category="C", decided=False):
        run = SkillRun.objects.create(
            skill=task.name,
            status=SkillRun.Status.OK,
            task_urn=str(task.urn),
            on_behalf_of=self.user,
        )
        return Proposal.objects.create(
            skill=task.name,
            run_urn=str(run.urn),
            category=category,
            status=status,
            title="x",
            fingerprint="f",
            on_behalf_of=self.user,
            decided_by=self.user if decided else None,
        )

    def test_a_task_without_proposal_or_with_a_rule_approval_ran_on_its_own(self):
        self.task()
        rule = self.task()
        self.proposal(rule, Proposal.Status.EXECUTED, category="A")
        overview = autonomy.overview(self.user, now=self.now)
        self.assertEqual(overview["week"]["total"], 2)
        self.assertEqual(overview["week"]["percent"], 100)
        self.assertEqual(overview["reasons"], [])

    def test_each_way_a_person_was_needed_has_one_reason(self):
        approved = self.task()
        self.proposal(approved, Proposal.Status.EXECUTED, decided=True)
        corrected = self.task()
        proposal = self.proposal(corrected, Proposal.Status.EXECUTED, decided=True)
        audit.record(action="approvals.corrected", on_behalf_of=self.user, object_urn=proposal.urn)
        self.proposal(self.task(), Proposal.Status.PENDING)
        self.proposal(self.task(), Proposal.Status.DISMISSED, decided=True)
        self.proposal(self.task(), Proposal.Status.EXPIRED)
        self.task(result="unclear")
        self.task(status=Task.Status.FAILED, result="error")
        self.task()  # on its own
        overview = autonomy.overview(self.user, now=self.now)
        self.assertEqual(overview["week"]["total"], 8)
        self.assertEqual(overview["week"]["autonomous"], 1)
        self.assertEqual(overview["week"]["percent"], 12)
        self.assertEqual(
            dict(overview["reasons"]),
            {"approved": 1, "corrected": 1, "waiting": 1, "unclear": 2, "expired": 1, "failed": 1},
        )

    def test_agent_runs_and_reconciler_proposals_are_cases(self):
        agent_task = self.task("agent-x", kind=Task.Kind.AGENT, result="unclear")
        run = AgentRun.objects.create(
            agent="agent-x",
            status=AgentRun.Status.UNCLEAR,
            phase=AgentRun.Phase.DONE,
            task_urn=str(agent_task.urn),
            on_behalf_of=self.user,
        )
        Proposal.objects.create(
            skill="agent:agent-x",
            run_urn=str(run.urn),
            category="C",
            status=Proposal.Status.UNCLEAR,
            title="x",
            fingerprint="f",
            on_behalf_of=self.user,
        )
        event = Event.objects.create(
            source="agira", external_id="1", type="merge", occurred_at=self.now
        )
        Proposal.objects.create(
            skill="agira-merge",
            run_urn=str(event.urn),
            category="A",
            status=Proposal.Status.EXECUTED,
            title="x",
            fingerprint="f",
            on_behalf_of=self.user,
        )
        overview = autonomy.overview(self.user, now=self.now)
        self.assertEqual(overview["week"]["total"], 2)
        self.assertEqual(overview["week"]["autonomous"], 1)
        self.assertEqual(dict(overview["reasons"]), {"unclear": 1})

    def test_ranking_helpers_other_users_and_open_tasks_do_not_count(self):
        self.task(followup=Task.Followup.RANK_SUGGESTIONS)
        self.task(user=self.other)
        Task.objects.create(
            kind=Task.Kind.SKILL,
            name="x",
            origin=Task.Origin.USER,
            status=Task.Status.RUNNING,
            on_behalf_of=self.user,
        )
        overview = autonomy.overview(self.user, now=self.now)
        self.assertEqual(overview["month"]["total"], 0)
        self.assertIsNone(overview["month"]["percent"])

    def test_windows_and_trend(self):
        self.task(days_ago=1)
        self.proposal(self.task(days_ago=1), Proposal.Status.EXECUTED, decided=True)
        self.proposal(self.task(days_ago=9), Proposal.Status.EXECUTED, decided=True)
        self.task(days_ago=20)
        self.task(days_ago=40)  # outside
        overview = autonomy.overview(self.user, now=self.now)
        self.assertEqual(overview["week"]["percent"], 50)
        self.assertEqual(overview["previous_week"]["percent"], 0)
        self.assertEqual(overview["trend"], 50)
        self.assertEqual(overview["month"]["total"], 4)

    def test_a_skill_approved_unchanged_often_enough_is_a_candidate_for_category_a(self):
        for _ in range(autonomy.CANDIDATE_MIN_CASES):
            self.proposal(self.task("reply"), Proposal.Status.EXECUTED, decided=True)
        for _ in range(autonomy.CANDIDATE_MIN_CASES):
            self.proposal(self.task("tagging"), Proposal.Status.EXECUTED, decided=True)
        self.proposal(self.task("reply"), Proposal.Status.PENDING)
        self.proposal(self.task("tagging"), Proposal.Status.REJECTED, decided=True)
        overview = autonomy.overview(self.user, now=self.now)
        self.assertEqual(overview["candidates"], ["reply"])

    def test_dashboard_and_control_room_show_the_degree(self):
        self.task()
        self.proposal(self.task("reply"), Proposal.Status.EXECUTED, decided=True)
        self.client.force_login(self.user)
        response = self.client.get(reverse("web:home"))
        self.assertContains(response, "Autonomiegrad")
        self.assertContains(response, "1 von 2 Fällen")
        self.assertContains(response, "Freigabe · 1")
        response = self.client.get(reverse("web:control_room"))
        self.assertContains(response, "Autonomiegrad je Skill")
        self.assertContains(response, "<strong>reply</strong>", html=False)

    def test_today_starts_at_local_midnight_not_utc(self):
        # 00:01 in Berlin is 23:01 UTC of the day before: a case at 23:30 Berlin is yesterday.
        self.now = timezone.make_aware(
            timezone.datetime(2026, 12, 14, 0, 1), timezone.get_current_timezone()
        )
        self.task()  # one minute before now: 00:00, today
        yesterday = self.task()
        yesterday.finished_at = self.now - timedelta(minutes=31)
        yesterday.save(update_fields=["finished_at"])
        overview = autonomy.overview(self.user, now=self.now)
        self.assertEqual(overview["today"]["total"], 1)
        self.assertEqual(overview["week"]["total"], 2)

    def test_the_dashboard_tile_refreshes_itself(self):
        # The core tile polls; the degree must too, or "heute" outlives midnight on an open page.
        self.task()
        self.client.force_login(self.user)
        home = self.client.get(reverse("web:home"))
        self.assertContains(home, reverse("web:live_autonomy"))
        tile = self.client.get(reverse("web:live_autonomy"))
        self.assertContains(tile, 'id="autonomy"')
        self.assertContains(tile, "heute · 1 Fall")
