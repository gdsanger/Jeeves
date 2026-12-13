import json
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.approvals.models import Proposal
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.orchestration import dashboard, notices, sentry
from jeeves.orchestration.models import Notice, Task
from jeeves.orchestration.service import OfferError
from jeeves.rules.models import Rule
from jeeves.skills.models import SkillRun

WATCH = next(w for w in notices.WATCHES if w.source == "sentry")


def issue(short_id="JEEVES-1A", **extra):
    return {
        "shortId": short_id,
        "title": "TypeError: 'NoneType' object is not subscriptable",
        "culprit": "jeeves.orchestration.mail in sync_mailbox",
        "project": {"slug": "jeeves", "name": "Jeeves"},
        "level": "error",
        "count": "12",
        "userCount": 1,
        "permalink": f"https://angerlabs.sentry.io/issues/{short_id}/",
        **extra,
    }


class FakeClient:
    def __init__(self, result):
        self.result, self.calls = result, []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return self.result


class ParserTests(TestCase):
    def test_issue_becomes_notice_with_code_built_data(self):
        data = notices.parse_sentry_issue(issue())
        self.assertEqual(data.key, "JEEVES-1A")
        self.assertEqual(data.reason, "Error")
        self.assertEqual(
            data.detail,
            "JEEVES-1A · jeeves · jeeves.orchestration.mail in sync_mailbox · 12× gesehen · "
            "1 Nutzer",
        )
        self.assertEqual(data.url, "https://angerlabs.sentry.io/issues/JEEVES-1A/")
        self.assertEqual(data.data["short_id"], "JEEVES-1A")
        self.assertEqual(data.data["project"], "jeeves")

    def test_other_field_names_are_read_too(self):
        data = notices.parse_sentry_issue(
            {"issueId": "KIGIS-7", "title": "x", "project": "kigis", "url": "https://s/i/7"}
        )
        self.assertEqual(
            (data.key, data.data["project"], data.url), ("KIGIS-7", "kigis", "https://s/i/7")
        )

    def test_unreadable_issue_and_unsafe_link_are_dropped(self):
        self.assertIsNone(notices.parse_sentry_issue({"title": "ohne Kennung"}))
        self.assertIsNone(notices.parse_sentry_issue(issue(short_id="a b/../c")))
        self.assertEqual(notices.parse_sentry_issue(issue(permalink="javascript:x")).url, "")

    def test_entries_unwrap_the_issue_list(self):
        wrapped = {"query": "is:unresolved", "issues": [issue()]}
        structured = ToolResult(is_error=False, texts=[], structured=wrapped)
        text = ToolResult(is_error=False, texts=[json.dumps(wrapped)])
        for result in (structured, text):
            self.assertEqual(notices.entries(result, "issues"), [issue()])


class PollTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian")
        self.conn = Connection.objects.create(
            name="Sentry", slug="sentry", kind="mcp", config={"organization": "angerlabs"}
        )
        sync_tools(self.conn, [ToolSpec(WATCH.tool)], on_behalf_of=self.user)

    def poll(self, issues):
        client = FakeClient(ToolResult(is_error=False, texts=[], structured={"issues": issues}))
        with mock.patch("jeeves.connections.tools.client_for", return_value=client):
            outcome = notices.poll_watch(WATCH, on_behalf_of=self.user)
        return outcome, client

    def test_nothing_is_called_until_search_is_classified_read(self):
        outcome, client = self.poll([issue()])
        self.assertIsNone(outcome)
        self.assertEqual(client.calls, [])

    def test_unresolved_issues_become_notices_and_disappear_when_resolved(self):
        classify_tool(Tool.objects.get(name=WATCH.tool), "read", by_user=self.user)
        outcome, client = self.poll([issue(), issue("JEEVES-1B")])
        self.assertEqual(outcome, (2, 0))
        self.assertEqual(
            client.calls[0][1],
            {
                "query": "is:unresolved",
                "period": "14d",
                "limit": 25,
                "sort": "date",
                "organizationSlug": "angerlabs",
            },
        )
        notice = Notice.objects.get(key="JEEVES-1A")
        self.assertEqual((notice.source, notice.data["project"]), ("sentry", "jeeves"))
        self.assertEqual(self.poll([issue("JEEVES-1B")])[0], (0, 1))
        self.assertIsNotNone(Notice.objects.get(key="JEEVES-1A").resolved_at)

    def test_configured_query_replaces_the_default(self):
        classify_tool(Tool.objects.get(name=WATCH.tool), "read", by_user=self.user)
        self.conn.config = {"sentry_query": "is:unresolved level:error", "project": "jeeves"}
        self.conn.save()
        _, client = self.poll([])
        self.assertEqual(client.calls[0][1]["query"], "is:unresolved level:error")
        self.assertEqual(client.calls[0][1]["projectSlugOrId"], "jeeves")
        self.assertNotIn("organizationSlug", client.calls[0][1])


class AnalyseTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        data = notices.parse_sentry_issue(issue())
        self.notice = Notice.objects.create(
            source="sentry",
            key=data.key,
            title=data.title,
            data=data.data,
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
        )

    def analyse(self):
        with mock.patch("jeeves.orchestration.service.async_task"):
            with self.captureOnCommitCallbacks(execute=True):
                return sentry.analyse(self.notice, by_user=self.user)

    def test_click_starts_one_skill_task_with_code_built_inputs(self):
        task = self.analyse()
        self.assertEqual((task.kind, task.name, task.origin), ("skill", "sentry-to-agira", "user"))
        self.assertEqual(
            task.inputs,
            {
                "sentry_issue": "JEEVES-1A",
                "title": "TypeError: 'NoneType' object is not subscriptable",
                "sentry_project": "jeeves",
                "sentry_culprit": "jeeves.orchestration.mail in sync_mailbox",
                "sentry_url": "https://angerlabs.sentry.io/issues/JEEVES-1A/",
            },
        )
        self.assertEqual(task.origin_urn, f"jeeves:notice:{self.notice.pk}")
        self.assertEqual(self.notice.analysis, task)

    def test_second_click_starts_nothing_until_the_first_run_failed(self):
        task = self.analyse()
        with self.assertRaises(OfferError) as ctx:
            self.analyse()
        self.assertEqual(ctx.exception.reason, "already_analysed")
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)
        self.assertNotEqual(self.analyse().pk, task.pk)

    def test_resolved_or_foreign_notice_is_refused(self):
        other = Notice.objects.create(
            source="agira-queue",
            key="1:x",
            title="x",
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
        )
        with self.assertRaises(OfferError):
            sentry.analyse(other, by_user=self.user)
        self.notice.resolved_at = timezone.now()
        with self.assertRaises(OfferError):
            sentry.analyse(self.notice, by_user=self.user)
        self.assertFalse(Task.objects.exists())

    def test_button_on_the_dashboard_starts_the_analysis(self):
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:home")).content.decode()
        self.assertIn(reverse("web:notice_analyse", args=[self.notice.pk]), page)
        with mock.patch("jeeves.orchestration.service.async_task"):
            response = self.client.post(reverse("web:notice_analyse", args=[self.notice.pk]))
        self.assertRedirects(response, reverse("web:home"), fetch_redirect_response=False)
        self.assertEqual(Task.objects.get().name, "sentry-to-agira")
        page = self.client.get(reverse("web:home")).content.decode()
        # While the analysis runs, the notice steps back: it shows under "Läuft gerade".
        self.assertNotIn(reverse("web:notice_analyse", args=[self.notice.pk]), page)
        self.assertFalse(notices.open_notices(self.user).exists())


class SentryCase(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.conn = Connection.objects.create(name="Sentry", slug="sentry", kind="mcp")
        sync_tools(self.conn, [ToolSpec(WATCH.tool)], on_behalf_of=self.user)
        classify_tool(Tool.objects.get(name=WATCH.tool), "read", by_user=self.user)

    def poll(self, issues):
        client = FakeClient(ToolResult(is_error=False, texts=[], structured={"issues": issues}))
        with mock.patch("jeeves.connections.tools.client_for", return_value=client):
            return notices.poll_watch(WATCH, on_behalf_of=self.user)

    def proposal(self, short_id="JEEVES-1A", status=Proposal.Status.UNCLEAR):
        run = SkillRun.objects.create(
            task_urn="jeeves:task:1",
            skill=sentry.SKILL,
            status="ok",
            inputs={"sentry_issue": short_id},
            on_behalf_of=self.user,
        )
        return Proposal.objects.create(
            skill=sentry.SKILL,
            run_urn=str(run.urn),
            category="C",
            title="DisallowedHost",
            actions=[],
            status=status,
            on_behalf_of=self.user,
            expires_at=timezone.now() + timedelta(days=7),
        )


class DiscardTests(SentryCase):
    def test_discarding_the_proposal_dismisses_its_notice_while_sentry_lists_it(self):
        self.poll([issue()])
        proposal = sentry.discard(self.proposal(), by_user=self.user, note="nur Scanner")
        self.assertEqual(proposal.status, Proposal.Status.DISMISSED)
        self.assertEqual(proposal.decision_note, "Verworfen: nichts zu tun. nur Scanner")
        self.assertFalse(notices.open_notices(self.user).exists())
        self.assertEqual(dashboard.core(self.user)["needs"], 0)
        self.assertEqual(self.poll([issue()]), (0, 0))
        self.assertFalse(notices.open_notices(self.user).exists())

    def test_a_regression_after_resolution_brings_the_notice_back(self):
        self.poll([issue()])
        sentry.discard_notice(Notice.objects.get(), by_user=self.user)
        self.poll([])  # resolved in Sentry
        self.assertEqual(self.poll([issue()]), (1, 0))
        self.assertTrue(notices.open_notices(self.user).exists())

    def test_only_sentry_proposals_and_notices_can_be_discarded(self):
        other = Proposal.objects.create(
            skill="mail-to-agira-issue",
            run_urn="jeeves:run:999",
            category="C",
            title="x",
            actions=[],
            on_behalf_of=self.user,
            expires_at=timezone.now() + timedelta(days=7),
        )
        with self.assertRaises(OfferError):
            sentry.discard(other, by_user=self.user)
        foreign = Notice.objects.create(
            source="agira-queue",
            key="1:x",
            title="x",
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
        )
        with self.assertRaises(OfferError):
            sentry.discard_notice(foreign, by_user=self.user)

    def test_buttons_on_proposal_page_and_notice(self):
        self.poll([issue()])
        proposal = self.proposal()
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:proposal", args=[proposal.pk])).content.decode()
        self.assertIn(reverse("web:proposal_discard", args=[proposal.pk]), page)
        home = self.client.get(reverse("web:home")).content.decode()
        notice = Notice.objects.get()
        self.assertIn(reverse("web:notice_discard", args=[notice.pk]), home)
        response = self.client.post(reverse("web:proposal_discard", args=[proposal.pk]))
        self.assertRedirects(response, reverse("web:inbox"), fetch_redirect_response=False)
        notice.refresh_from_db()
        self.assertIsNotNone(notice.dismissed_at)


class OneEntryPerErrorTests(SentryCase):
    """A Sentry error is one entry under "Braucht dich": notice or proposal, never both."""

    def test_open_proposal_replaces_the_notice_and_a_decision_removes_both(self):
        self.poll([issue(), issue("JEEVES-1B")])
        self.assertEqual(dashboard.core(self.user)["needs"], 2)
        proposal = self.proposal(status=Proposal.Status.PENDING)
        SkillRun.objects.filter(pk=proposal.run_urn.rsplit(":", 1)[-1]).update(
            proposal_urn=str(proposal.urn)
        )
        self.assertEqual(dashboard.core(self.user)["needs"], 2)
        self.assertEqual(
            list(notices.open_notices(self.user).values_list("key", flat=True)), ["JEEVES-1B"]
        )
        Proposal.objects.filter(pk=proposal.pk).update(status=Proposal.Status.EXECUTED)
        self.assertEqual(dashboard.core(self.user)["needs"], 1)

    def test_resolved_in_sentry_is_shown_on_the_open_proposal(self):
        self.poll([issue()])
        proposal = self.proposal()
        self.poll([])
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:proposal", args=[proposal.pk])).content.decode()
        self.assertIn("In Sentry gelöst", page)
        self.assertNotIn(reverse("web:proposal_reanalyse", args=[proposal.pk]), page)

    def test_reanalyse_closes_the_unclear_proposal_and_starts_a_new_run(self):
        self.poll([issue()])
        proposal = self.proposal()
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:proposal", args=[proposal.pk])).content.decode()
        self.assertIn(reverse("web:proposal_reanalyse", args=[proposal.pk]), page)
        with mock.patch("jeeves.orchestration.service.async_task"):
            task = sentry.reanalyse(proposal, by_user=self.user)
        self.assertEqual(task.inputs["sentry_issue"], "JEEVES-1A")
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.DISMISSED)
        with self.assertRaises(OfferError):
            sentry.reanalyse(self.proposal(), by_user=self.user)  # first run still queued


class TargetChoiceTests(TestCase):
    """No rule for the Sentry project: the person picks the Agira target (ADR 0042)."""

    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.agira = Connection.objects.create(name="Agira", slug="agira", kind="mcp")
        schema = {"type": "object", "properties": {"project_id": {}, "type_id": {}}}
        sync_tools(
            self.agira,
            [ToolSpec("create_item", "", schema), ToolSpec("list_projects")],
            on_behalf_of=self.user,
        )
        classify_tool(
            Tool.objects.get(name="create_item"),
            "write",
            by_user=self.user,
            target_args=["project_id", "type_id"],
        )
        classify_tool(Tool.objects.get(name="list_projects"), "read", by_user=self.user)
        self.run = SkillRun.objects.create(
            task_urn="jeeves:task:1",
            skill=sentry.SKILL,
            status="error",
            error_type="missing_rule_target",
            inputs={"sentry_issue": "FINDUS-1", "sentry_project": "findus"},
            result={"title": "DisallowedHost", "description": "## Fehler\nx", "product": "Findus"},
            reasoning="Bots auf der IP.",
            on_behalf_of=self.user,
        )
        self.proposal = Proposal.objects.create(
            skill=sentry.SKILL,
            run_urn=str(self.run.urn),
            category="C",
            title="DisallowedHost in Findus",
            actions=[],
            status=Proposal.Status.UNCLEAR,
            on_behalf_of=self.user,
            expires_at=timezone.now() + timedelta(days=7),
        )
        projects = [{"id": 25, "name": "Jeeves"}, {"id": 31, "name": "Findus"}]
        self.client_mock = FakeClient(ToolResult(is_error=False, texts=[json.dumps(projects)]))

    def patched(self):
        return mock.patch("jeeves.connections.tools.client_for", return_value=self.client_mock)

    def test_form_lists_agira_projects_and_suggests_the_known_type(self):
        Rule.objects.create(
            name="jeeves",
            skill=sentry.SKILL,
            conditions=[{"field": "input.sentry_project", "op": "eq", "value": "jeeves"}],
            effect={"targets": {"agira_project": 25, "agira_type": 7}},
        )
        self.client.force_login(self.user)
        with self.patched():
            page = self.client.get(reverse("web:proposal", args=[self.proposal.pk]))
        html = page.content.decode()
        self.assertIn(reverse("web:proposal_target", args=[self.proposal.pk]), html)
        self.assertIn("Findus (#31)", html)
        self.assertIn('name="agira_type" min="1" required value="7"', html)

    def test_choice_creates_a_pending_proposal_and_remembers_the_rule(self):
        with self.patched():
            projects = sentry.agira_projects(on_behalf_of=self.user)
        new = sentry.choose_target(
            self.proposal,
            project_id="31",
            type_id="7",
            remember=True,
            by_user=self.user,
            projects=projects,
        )
        self.assertEqual((new.status, new.category), (Proposal.Status.PENDING, "C"))
        args = new.actions[0]["arguments"]
        self.assertEqual((args["project_id"], args["type_id"]), (31, 7))
        self.assertEqual(args["title"], "DisallowedHost")
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, Proposal.Status.DISMISSED)
        rule = Rule.objects.get()
        self.assertEqual(rule.effect, {"targets": {"agira_project": 31, "agira_type": 7}})
        self.assertEqual(rule.conditions[0]["value"], "findus")
        self.assertIsNone(sentry.needs_target(new))

    def test_unknown_project_or_bad_input_is_refused(self):
        projects = [{"id": 25, "name": "Jeeves"}]
        for project, type_id in (("99", "7"), ("x", "7"), ("25", "0")):
            with self.assertRaises(OfferError):
                sentry.choose_target(
                    self.proposal,
                    project_id=project,
                    type_id=type_id,
                    remember=False,
                    by_user=self.user,
                    projects=projects,
                )
        self.assertFalse(Rule.objects.exists())
        self.assertEqual(Proposal.objects.count(), 1)

    def test_view_redirects_to_the_new_proposal(self):
        self.client.force_login(self.user)
        with self.patched():
            response = self.client.post(
                reverse("web:proposal_target", args=[self.proposal.pk]),
                {"agira_project": "25", "agira_type": "3"},
            )
        new = Proposal.objects.exclude(pk=self.proposal.pk).get()
        self.assertRedirects(
            response, reverse("web:proposal", args=[new.pk]), fetch_redirect_response=False
        )
        self.assertFalse(Rule.objects.exists())
