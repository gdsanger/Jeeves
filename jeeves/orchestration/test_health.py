import inspect
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_q.models import Schedule
from django_q.models import Task as QTask

from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.audit.models import AuditEntry
from jeeves.connections.models import Connection, Mailbox, OAuthGrant, Tool, ToolInvocation
from jeeves.orchestration import health, notices
from jeeves.orchestration import schedules as schedule_defs
from jeeves.orchestration.models import HealthCheck, Notice

NO_DEPLOY = override_settings(JEEVES_DEPLOY_STATE_DIR="/nonexistent/jeeves-state")


def quiet_embeddings(pending=0, error=""):
    return mock.patch.multiple(
        health.context,
        pending_embeddings=mock.Mock(return_value=pending),
        check_embeddings=mock.Mock(return_value=error),
    )


@NO_DEPLOY
class HealthTestCase(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(settings.JEEVES_PRINCIPAL_USERNAME)
        schedule_defs.sync()
        Schedule.objects.update(next_run=timezone.now() + timedelta(minutes=5))
        patcher = quiet_embeddings()
        patcher.start()
        self.addCleanup(patcher.stop)

    def row(self, key):
        return HealthCheck.objects.filter(key=key).first()

    def open_notice(self, key):
        return Notice.objects.filter(source="health", key=key, resolved_at__isnull=True).first()


class MailboxTests(HealthTestCase):
    def setUp(self):
        super().setUp()
        conn = Connection.objects.create(name="M365", slug="m365", kind=Connection.Kind.M365)
        self.mailbox = Mailbox.objects.create(
            connection=conn, address="ca@example.com", last_sync_at=timezone.now()
        )
        self.key = f"mail:{self.mailbox.pk}"

    def test_a_sync_error_becomes_a_notice_from_the_second_run_and_goes_with_success(self):
        self.mailbox.sync_error = "GraphError · 403 · ErrorAccessDenied"
        self.mailbox.sync_error_at = timezone.now()
        self.mailbox.save()
        health.run()
        self.assertEqual(self.row(self.key).state, "error")
        self.assertIsNone(self.open_notice(self.key))  # one hiccup stays quiet
        health.run()
        notice = self.open_notice(self.key)
        self.assertIsNotNone(notice)
        self.assertIn("ErrorAccessDenied", notice.detail)
        self.assertEqual(notice.url, health.URL_MAIL)
        self.assertIn(notice, notices.open_notices(self.user))

        self.mailbox.sync_error = ""
        self.mailbox.last_sync_at = timezone.now()
        self.mailbox.save()
        health.run()
        self.assertEqual(self.row(self.key).state, "ok")
        self.assertIsNone(self.open_notice(self.key))

    def test_a_mailbox_not_read_for_long_is_an_error(self):
        self.mailbox.last_sync_at = timezone.now() - timedelta(hours=2)
        self.mailbox.save()
        health.run()
        self.assertEqual(self.row(self.key).state, "error")
        self.assertIn("Kein Abruf seit", self.row(self.key).reason)

    def test_a_dismissed_notice_stays_dismissed_while_the_error_lasts(self):
        self.mailbox.sync_error = "ConnectError"
        self.mailbox.save()
        health.run()
        health.run()
        notice = self.open_notice(self.key)
        notices.dismiss(notice, by_user=self.user)
        health.run()
        notice.refresh_from_db()
        self.assertIsNotNone(notice.dismissed_at)
        self.assertNotIn(notice, notices.open_notices(self.user))

    def test_a_removed_mailbox_leaves_no_row_and_no_notice(self):
        self.mailbox.sync_error = "ConnectError"
        self.mailbox.save()
        health.run()
        health.run()
        self.mailbox.delete()
        health.run()
        self.assertIsNone(self.row(self.key))
        self.assertIsNone(self.open_notice(self.key))

    def test_changes_are_logged_and_audited_with_codes_only(self):
        self.mailbox.sync_error = "ConnectError"
        self.mailbox.save()
        with self.assertLogs("jeeves.orchestration.health", "WARNING") as logs:
            health.run()
        self.assertIn(self.key, logs.output[0])
        entry = AuditEntry.objects.get(action="orchestration.health_changed")
        self.assertEqual(entry.details, {"check": self.key, "from": "", "to": "error"})


class WriteLimitTests(HealthTestCase):
    def setUp(self):
        super().setUp()
        self.conn = Connection.objects.create(
            name="Microsoft 365", slug="m365", kind=Connection.Kind.M365, daily_write_limit=5
        )

    def writes(self, n):
        for _ in range(n):
            ToolInvocation.objects.create(
                connection=self.conn,
                tool_name="reply_to_mail",
                is_write=True,
                status=ToolInvocation.Status.OK,
                on_behalf_of=self.user,
            )

    def test_near_the_limit_is_a_hint_without_notice(self):
        self.writes(4)
        health.run()
        self.assertEqual(self.row("limit:m365").state, "warn")
        self.assertIsNone(self.open_notice("limit:m365"))

    def test_a_reached_limit_is_a_notice_at_once(self):
        self.writes(5)
        health.run()
        self.assertEqual(self.row("limit:m365").state, "error")
        self.assertIsNotNone(self.open_notice("limit:m365"))

    def test_a_waiting_proposal_names_the_connection_before_the_click(self):
        proposal = Proposal.objects.create(
            skill="draft-mail-reply",
            title="Antwort",
            status=Proposal.Status.PENDING,
            on_behalf_of=self.user,
            actions=[{"name": "reply", "connection": "m365", "tool": "reply_to_mail"}],
        )
        self.assertEqual(approvals.limits_reached(proposal), [])
        self.writes(5)
        self.assertEqual(approvals.limits_reached(proposal), ["Microsoft 365"])
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:proposal", args=[proposal.pk]))
        self.assertContains(page, "Tageslimit erreicht: Microsoft 365")

    def test_health_never_raises_a_limit(self):
        self.writes(5)
        health.run()
        self.conn.refresh_from_db()
        self.assertEqual(self.conn.daily_write_limit, 5)


class WatchTests(HealthTestCase):
    """A notice watch that would silently do nothing is reported (15.12., ISARtec)."""

    def sentry(self, slug="sentry", classification=Tool.Classification.READ):
        conn = Connection.objects.create(name="Sentry", slug=slug, kind=Connection.Kind.MCP)
        Tool.objects.create(
            connection=conn, name="search_issues", schema_hash="x", classification=classification
        )
        return conn

    def call(self, conn, status=ToolInvocation.Status.OK, error_type="", minutes_ago=0):
        invocation = ToolInvocation.objects.create(
            connection=conn,
            tool_name="search_issues",
            status=status,
            error_type=error_type,
            on_behalf_of=self.user,
        )
        ToolInvocation.objects.filter(pk=invocation.pk).update(
            created_at=timezone.now() - timedelta(minutes=minutes_ago)
        )

    def test_a_source_that_is_not_set_up_stays_silent(self):
        health.run()
        self.assertFalse(HealthCheck.objects.filter(key__startswith="watch:").exists())

    def test_an_identifier_in_the_wrong_case_is_a_notice_at_once(self):
        conn = Connection.objects.create(name="Sentry", slug="sentry", kind=Connection.Kind.MCP)
        Connection.objects.filter(pk=conn.pk).update(slug="Sentry")  # as stored before 0011
        health.run()
        row = self.row("watch:sentry")
        self.assertEqual(row.state, "error")
        self.assertIn("„Sentry“ statt „sentry“", row.reason)
        self.assertIsNotNone(self.open_notice("watch:sentry"))

    def test_a_tool_not_classified_as_read_is_a_hint(self):
        self.sentry(classification=Tool.Classification.UNCLASSIFIED)
        health.run()
        self.assertEqual(self.row("watch:sentry").state, "warn")
        self.assertIsNone(self.open_notice("watch:sentry"))

    def test_a_failing_call_is_an_error_from_the_second_run(self):
        self.call(self.sentry(), ToolInvocation.Status.ERROR, "McpError")
        health.run()
        self.assertEqual(self.row("watch:sentry").state, "error")
        self.assertIn("McpError", self.row("watch:sentry").reason)
        self.assertIsNone(self.open_notice("watch:sentry"))
        health.run()
        self.assertIsNotNone(self.open_notice("watch:sentry"))

    def test_no_call_for_a_while_is_a_hint(self):
        self.call(self.sentry(), minutes_ago=settings.JEEVES_HEALTH_WATCH_STALE_MINUTES + 5)
        health.run()
        self.assertEqual(self.row("watch:sentry").state, "warn")

    def test_a_recent_successful_call_is_ok(self):
        self.call(self.sentry())
        health.run()
        self.assertEqual(self.row("watch:sentry").state, "ok")

    def test_a_switched_off_connection_stays_silent(self):
        conn = self.sentry()
        conn.enabled = False
        conn.save()
        health.run()
        self.assertIsNone(self.row("watch:sentry"))


class ConnectionSlugTests(TestCase):
    def test_the_identifier_is_lower_case(self):
        conn = Connection(name="Sentry", slug="Sentry", kind=Connection.Kind.MCP)
        with self.assertRaises(ValidationError):
            conn.full_clean()
        conn.slug = "sentry"
        conn.full_clean()


class LoginTests(HealthTestCase):
    def test_an_expired_login_is_a_notice_at_once(self):
        conn = Connection.objects.create(name="Agira", slug="agira", kind=Connection.Kind.MCP)
        OAuthGrant.objects.create(connection=conn, status=OAuthGrant.Status.NEEDS_LOGIN)
        health.run()
        notice = self.open_notice("login:agira")
        self.assertIsNotNone(notice)
        self.assertEqual(notice.url, health.URL_CONNECTIONS)


class EmbeddingTests(HealthTestCase):
    def test_nothing_pending_needs_no_probe(self):
        with mock.patch.object(health.context, "check_embeddings") as probe:
            health.run()
        probe.assert_not_called()
        self.assertEqual(self.row("embeddings").state, "ok")

    def test_a_host_that_does_not_answer_is_an_error(self):
        with quiet_embeddings(pending=12, error="connect_error"):
            health.run()
            health.run()
        row = self.row("embeddings")
        self.assertEqual(row.state, "error")
        self.assertIn("connect_error", row.reason)
        self.assertIn("12 Abschnitte", row.detail)
        self.assertIsNotNone(self.open_notice("embeddings"))


class ScheduleTests(HealthTestCase):
    def test_all_schedules_in_place_are_fine(self):
        health.run()
        rows = HealthCheck.objects.filter(key__startswith="schedule:")
        self.assertEqual(rows.count(), len(schedule_defs.wanted()))
        self.assertFalse(rows.exclude(state="ok").exists())
        self.assertIn("jeeves:health", schedule_defs.wanted())

    def test_a_missing_schedule_is_a_notice_at_once(self):
        Schedule.objects.filter(name="jeeves:reindex").delete()
        health.run()
        self.assertEqual(self.row("schedule:jeeves:reindex").state, "error")
        self.assertIsNotNone(self.open_notice("schedule:jeeves:reindex"))

    def test_a_schedule_far_behind_is_stuck(self):
        Schedule.objects.filter(name="jeeves:mail").update(
            next_run=timezone.now() - timedelta(hours=1)
        )
        health.run()
        self.assertIn("Hängt", self.row("schedule:jeeves:mail").reason)

    def test_failing_jobs_of_a_schedule_are_reported(self):
        now = timezone.now()
        for i in range(3):
            QTask.objects.create(
                id=f"t{i}",
                name=f"n{i}",
                func="jeeves.orchestration.jobs.reindex",
                group="jeeves:reindex",
                started=now,
                stopped=now,
                success=False,
            )
        health.run()
        row = self.row("schedule:jeeves:reindex")
        self.assertEqual(row.state, "error")
        self.assertIn("3× abgebrochen", row.reason)


class DeployTests(HealthTestCase):
    def setUp(self):
        super().setUp()
        self.dir = Path(tempfile.mkdtemp())
        override = override_settings(JEEVES_DEPLOY_STATE_DIR=str(self.dir), JEEVES_REVISION="abc")
        override.enable()
        self.addCleanup(override.disable)

    def test_an_instance_deployed_by_push_reports_nothing(self):
        health.run()
        self.assertIsNone(self.row("deploy"))

    def test_a_failed_pull_deployment_is_a_notice_at_once(self):
        (self.dir / "failed").write_text("0123456789abcdef\n")
        health.run()
        row = self.row("deploy")
        self.assertEqual(row.state, "error")
        self.assertIn("0123456789ab", row.reason)
        self.assertIn("abc", row.detail)
        self.assertIsNotNone(self.open_notice("deploy"))

    def test_paused_updates_are_a_hint(self):
        (self.dir / "paused").touch()
        health.run()
        self.assertEqual(self.row("deploy").state, "warn")

    def test_a_timer_that_stopped_pulling_is_an_error(self):
        (self.dir / "last-pull").write_text(str(int(time.time()) - 3 * 3600))
        health.run()
        self.assertIn("Kein Abruf", self.row("deploy").reason)
        (self.dir / "last-pull").write_text(str(int(time.time())))
        health.run()
        self.assertEqual(self.row("deploy").state, "ok")
        self.assertIsNone(self.open_notice("deploy"))


class BudgetTests(HealthTestCase):
    @override_settings(JEEVES_AI_MONTHLY_BUDGET_EUR="10")
    def test_a_spent_budget_is_a_notice(self):
        with mock.patch.object(health.gateway, "month_to_date_eur", return_value=10):
            health.run()
        self.assertEqual(self.row("budget").state, "error")
        self.assertIsNotNone(self.open_notice("budget"))


class RobustnessAndDisplayTests(HealthTestCase):
    def test_a_broken_check_does_not_hide_the_others(self):
        broken = mock.Mock(side_effect=RuntimeError("boom"), __name__="check_broken")
        with mock.patch.object(health, "CHECKS", (broken, health.check_budget)):
            health.run()
        self.assertEqual(self.row("check:broken").state, "warn")
        self.assertIsNotNone(self.row("budget"))

    def test_no_state_before_the_first_run(self):
        self.assertEqual(health.state(), "")
        self.assertFalse(health.overview()["stale"])

    def test_checks_that_stopped_running_count_as_an_error(self):
        health.run()
        self.assertEqual(health.state(), "ok")
        HealthCheck.objects.update(checked_at=timezone.now() - timedelta(hours=1))
        self.assertEqual(health.state(), "error")
        self.assertTrue(health.overview()["stale"])

    def test_header_chip_and_control_room_show_the_state(self):
        Connection.objects.create(name="Agira", slug="agira", kind=Connection.Kind.MCP)
        OAuthGrant.objects.create(
            connection=Connection.objects.get(slug="agira"),
            status=OAuthGrant.Status.NEEDS_LOGIN,
        )
        health.run()
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:control_room"))
        self.assertContains(page, "Kern: Störung")
        self.assertContains(page, 'id="gesundheit"')
        self.assertContains(page, "Anmeldung abgelaufen")
        home = self.client.get(reverse("web:home"))
        # A compact warning on the home page; details in the control room (ADR 0122).
        self.assertContains(home, "Anmeldung abgelaufen")
        self.assertContains(home, 'href="/leitstand/#systeme"')


class HealthChecksOnlyLookContract(TestCase):
    """Health checks look and report; they repair nothing (ADR 0081). The one call besides
    reading is the short embedding probe while chunks wait."""

    def test_no_write_path_in_the_health_module(self):
        source = inspect.getsource(health)
        for forbidden in (
            "call_tool",
            "async_task",
            "reindex_pending",
            "submit(",
            "daily_write_limit =",
            ".delete_link",
            "Autonomy",
        ):
            self.assertNotIn(forbidden, source)

    def test_probe_fits_into_the_short_cluster_timeout(self):
        self.assertLess(settings.JEEVES_EMBEDDINGS_HTTP_TIMEOUT, settings.Q_CLUSTER["timeout"])
