"""The morning briefing (ADR 0080): built by code, stored once a day, mailed once to Christian."""

import json
from datetime import datetime, time, timedelta
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from jeeves.approvals.models import Proposal
from jeeves.audit.models import AuditEntry
from jeeves.connections.catalogue import classify_tool
from jeeves.connections.m365_tools import M365Tools
from jeeves.connections.models import Mailbox, MailMessage, Tool
from jeeves.connections.tools import sync_connection_tools
from jeeves.orchestration import briefing, jobs
from jeeves.orchestration import mail as intake
from jeeves.orchestration.models import (
    Autonomy,
    Briefing,
    CalendarEvent,
    HealthCheck,
    Notice,
    Todo,
)
from jeeves.orchestration.schedules import wanted

from .test_mail import Graph, MailBase


def local(day, hour=0, minute=0):
    return timezone.make_aware(datetime.combine(day, time(hour, minute)))


class Base(MailBase):
    def setUp(self):
        super().setUp()
        # MailBase: connection "m365" with mailbox ca@example.org (signature set).
        self.today = timezone.localdate()
        sync_connection_tools(self.conn, on_behalf_of=self.user)
        self.stub = Graph()

    def tools(self):
        return M365Tools(self.conn, graph=self.graph(self.stub))

    def classify(self):
        classify_tool(
            Tool.objects.get(connection=self.conn, name="send_mail"), "write", by_user=self.user
        )

    def sent(self):
        return [r for r in self.stub.requests if r.url.path.endswith("/sendMail")]


class ComposeTests(Base):
    def test_the_day_is_put_together_from_what_the_dashboard_shows(self):
        CalendarEvent.objects.create(
            source="m365:m365:ca@example.org",
            calendar="ca@example.org",
            external_id="e1",
            title="Steuerberater",
            location="Landshut",
            starts_at=local(self.today, 10),
            ends_at=local(self.today, 11),
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
        )
        Todo.objects.create(
            text="Angebot",
            title="Angebot schreiben",
            due_on=self.today - timedelta(days=2),
            priority=1,
            on_behalf_of=self.user,
        )
        Todo.objects.create(
            text="später",
            title="Später",
            due_on=self.today + timedelta(days=3),
            on_behalf_of=self.user,
        )
        Proposal.objects.create(
            skill="s",
            run_urn="jeeves:run:1",
            category="C",
            status=Proposal.Status.PENDING,
            title="Antwort an Sarah",
            fingerprint="f",
            on_behalf_of=self.user,
            expires_at=local(self.today, 23, 30),
        )
        Notice.objects.create(
            source="sentry",
            key="1",
            title="Fehler in KiGis",
            url="https://sentry.example/1",
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
        )
        content = briefing.compose(self.user)
        self.assertEqual([e["title"] for e in content["events"]], ["Steuerberater"])
        self.assertEqual(content["events"][0]["time"], "10:00–11:00")
        self.assertEqual([t["title"] for t in content["todos"]], ["Angebot schreiben"])
        self.assertTrue(content["todos"][0]["overdue"])
        self.assertTrue(content["todos"][0]["high"])
        self.assertEqual((content["needs"]["proposals"], content["needs"]["notices"]), (1, 1))
        self.assertEqual(
            [i["title"] for i in content["needs"]["items"]], ["Antwort an Sarah", "Fehler in KiGis"]
        )
        self.assertEqual([p["title"] for p in content["expiring"]], ["Antwort an Sarah"])
        self.assertEqual(
            content["headline"], "Heute: 1 Termin, 1 Aufgabe und 2 Sachen brauchen dich."
        )
        json.dumps(content)  # stored as JSON

    def test_an_empty_day_says_so(self):
        content = briefing.compose(self.user)
        self.assertEqual(content["headline"], "Heute steht nichts an, und nichts wartet auf dich.")

    def test_only_the_persons_own_items(self):
        other = get_user_model().objects.create_user("other")
        Todo.objects.create(text="x", title="Fremd", due_on=self.today, on_behalf_of=other)
        self.assertEqual(briefing.compose(self.user)["todos"], [])

    def test_health_names_the_stored_findings_and_a_missing_backup(self):
        now = timezone.now()
        HealthCheck.objects.create(
            key="mailbox:1",
            label="Postfach ca@example.org",
            state=HealthCheck.State.ERROR,
            reason="Abruf fehlgeschlagen",
            since=now,
            checked_at=now,
        )
        HealthCheck.objects.create(
            key="ok", label="Alles gut", state=HealthCheck.State.OK, since=now, checked_at=now
        )
        problems = briefing.compose(self.user)["health"]
        self.assertIn("Postfach ca@example.org: Abruf fehlgeschlagen", problems)
        self.assertNotIn("Alles gut", " ".join(problems))
        self.assertIn("Die Datensicherung ist nicht eingerichtet.", problems)

    def test_health_says_when_the_checks_stopped(self):
        then = timezone.now() - timedelta(days=1)
        HealthCheck.objects.create(
            key="ok", label="Alles gut", state=HealthCheck.State.OK, since=then, checked_at=then
        )
        self.assertTrue(
            briefing.compose(self.user)["health"][0].startswith("Die Selbstprüfung lief zuletzt")
        )

    def test_no_model_is_called(self):
        with mock.patch("jeeves.ai.gateway.complete") as model:
            briefing.run_briefing()
        model.assert_not_called()


class StoreTests(Base):
    def test_one_briefing_a_day(self):
        first = briefing.run_briefing()
        second = briefing.run_briefing()
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(Briefing.objects.count(), 1)
        self.assertEqual(first.day, self.today)
        self.assertTrue(AuditEntry.objects.filter(action="orchestration.briefing_created").exists())

    def test_refresh_rebuilds_the_content_but_never_mails_again(self):
        b, _new = briefing.create(self.user)
        Todo.objects.create(text="x", title="Neu", due_on=self.today, on_behalf_of=self.user)
        again, created = briefing.create(self.user, refresh=True)
        self.assertFalse(created)
        self.assertEqual(again.pk, b.pk)
        self.assertEqual([t["title"] for t in again.content["todos"]], ["Neu"])

    def test_schedule_runs_on_weekdays_at_eight(self):
        entry = wanted()["jeeves:briefing"]
        self.assertEqual(entry["func"], "jeeves.orchestration.jobs.run_briefing")
        self.assertEqual(entry["cron"], "0 8 * * 1-5")

    def test_job_entry_point(self):
        jobs.run_briefing()
        self.assertTrue(Briefing.objects.filter(on_behalf_of=self.user).exists())


@override_settings(JEEVES_BRIEFING_MAILBOX="ca@example.org")
class MailTests(Base):
    def run_job(self):
        return briefing.run_briefing(client=self.tools())

    def test_mail_goes_once_to_christian_himself_through_the_tool_gate(self):
        self.classify()
        b = self.run_job()
        self.assertEqual(b.mail_status, Briefing.Mail.SENT)
        self.assertEqual(len(self.sent()), 1)
        body = json.loads(self.sent()[0].content)
        self.assertEqual(
            body["message"]["toRecipients"], [{"emailAddress": {"address": "ca@example.org"}}]
        )
        self.assertTrue(body["message"]["subject"].startswith("Jeeves · Briefing "))
        self.assertEqual(body["message"]["body"]["contentType"], "Text")
        self.assertIn("/briefing/", body["message"]["body"]["content"])
        self.assertEqual(b.mail_from, "ca@example.org")
        self.run_job()  # the schedule again (deploy, catch-up): no second mail
        self.assertEqual(len(self.sent()), 1)
        self.assertTrue(
            AuditEntry.objects.filter(
                action="orchestration.briefing_mailed", outcome=AuditEntry.Outcome.OK
            ).exists()
        )

    @override_settings(JEEVES_BRIEFING_MAIL_TO="fremd@example.com")
    def test_contract_briefing_mail_goes_only_to_christian(self):
        # Contract (CLAUDE.md, ADR 0080): the recipient must be one of Jeeves' own mailboxes.
        self.classify()
        b = self.run_job()
        self.assertEqual((b.mail_status, b.mail_error), (Briefing.Mail.OFF, "recipient_not_own"))
        self.assertEqual(self.sent(), [])

    @override_settings(JEEVES_BRIEFING_MAIL_TO="privat@example.org")
    def test_another_own_mailbox_may_receive_it(self):
        Mailbox.objects.create(connection=self.conn, address="privat@example.org")
        self.classify()
        self.assertEqual(self.run_job().mail_status, Briefing.Mail.SENT)
        body = json.loads(self.sent()[0].content)
        self.assertEqual(
            body["message"]["toRecipients"], [{"emailAddress": {"address": "privat@example.org"}}]
        )

    def test_emergency_stop_holds_the_mail(self):
        self.classify()
        Autonomy.objects.update_or_create(pk=Autonomy.current().pk, defaults={"paused": True})
        b = self.run_job()
        self.assertEqual(b.mail_status, Briefing.Mail.PAUSED)
        self.assertEqual(self.sent(), [])
        self.assertTrue(b.content["paused"])

    def test_unclassified_tool_fails_once_and_is_never_retried(self):
        b = self.run_job()
        self.assertEqual(b.mail_status, Briefing.Mail.FAILED)
        self.assertTrue(b.mail_error.startswith("refused_"))
        self.classify()
        self.assertEqual(self.run_job().mail_status, Briefing.Mail.FAILED)
        self.assertEqual(self.sent(), [])

    @override_settings(JEEVES_BRIEFING_MAILBOX="")
    def test_without_a_mailbox_it_stays_in_the_app(self):
        self.classify()
        b = self.run_job()
        self.assertEqual((b.mail_status, b.mail_error), (Briefing.Mail.OFF, ""))
        self.assertEqual(self.sent(), [])

    @override_settings(JEEVES_BRIEFING_MAILBOX="unbekannt@example.org")
    def test_unknown_mailbox_is_named(self):
        b = self.run_job()
        self.assertEqual((b.mail_status, b.mail_error), (Briefing.Mail.OFF, "no_mailbox"))

    def test_text_holds_titles_and_links_only(self):
        Todo.objects.create(
            text="Langer Rohtext mit Details",
            title="Kurz",
            due_on=self.today,
            on_behalf_of=self.user,
        )
        content = briefing.compose(self.user)
        text = briefing.text(content)
        self.assertIn("Kurz · fällig heute", text)
        self.assertNotIn("Langer Rohtext", text)
        self.assertIn("Im Dashboard: http", text)


class OwnMailTests(Base):
    def test_the_briefing_in_the_inbox_is_not_triaged(self):
        # The Graph stub delivers "Rechnung 42" from lieferant@example.com after the baseline.
        Briefing.objects.create(
            on_behalf_of=self.user,
            day=self.today,
            created_at=timezone.now(),
            mail_subject="Rechnung 42",
            mail_from="lieferant@example.com",
        )
        factory = lambda conn: self.graph(self.stub)  # noqa: E731
        with mock.patch.object(intake, "async_task") as queued:
            with self.captureOnCommitCallbacks(execute=True):
                intake.poll_mailboxes(client_factory=factory)  # baseline
                self.assertEqual(intake.poll_mailboxes(client_factory=factory), 0)
        self.assertFalse(MailMessage.objects.exists())
        queued.assert_not_called()

    def test_other_mail_from_the_same_mailbox_is_triaged(self):
        Briefing.objects.create(
            on_behalf_of=self.user,
            day=self.today,
            created_at=timezone.now(),
            mail_subject="Jeeves · Briefing Montag, 14.12.2026",
            mail_from="lieferant@example.com",
        )
        self.assertFalse(briefing.is_own_mail("lieferant@example.com", "Rechnung 42"))
        self.assertTrue(
            briefing.is_own_mail("LIEFERANT@example.com", "Jeeves · Briefing Montag, 14.12.2026")
        )
        self.assertFalse(briefing.is_own_mail("", ""))


class WebTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_dashboard_shows_todays_unread_briefing_until_read(self):
        self.assertNotContains(self.client.get(reverse("web:home")), "Morgen-Briefing")
        b = briefing.run_briefing()
        page = self.client.get(reverse("web:home"))
        self.assertContains(page, "Morgen-Briefing")
        self.assertContains(page, b.content["headline"])
        self.client.post(reverse("web:briefing_read", args=[b.pk]))
        b.refresh_from_db()
        self.assertIsNotNone(b.read_at)
        self.assertNotContains(self.client.get(reverse("web:home")), "Morgen-Briefing")

    def test_page_builds_on_click_and_marks_read(self):
        page = self.client.get(reverse("web:briefing"))
        self.assertContains(page, "Jetzt zusammenstellen")
        self.client.post(reverse("web:briefing_refresh"))
        b = Briefing.objects.get()
        page = self.client.get(reverse("web:briefing"))
        self.assertContains(page, b.content["headline"])
        b.refresh_from_db()
        self.assertIsNotNone(b.read_at)
        self.assertEqual(b.mail_status, Briefing.Mail.NONE)  # a click never mails

    def test_someone_elses_briefing_is_404(self):
        other = get_user_model().objects.create_user("other")
        b = Briefing.objects.create(on_behalf_of=other, day=self.today, created_at=timezone.now())
        self.assertEqual(self.client.get(reverse("web:briefing_day", args=[b.pk])).status_code, 404)
        self.assertEqual(
            self.client.post(reverse("web:briefing_read", args=[b.pk])).status_code, 404
        )

    def test_phone_shortcut(self):
        data = json.loads(self.client.get(reverse("web:manifest")).content)
        self.assertIn(reverse("web:briefing"), [s["url"] for s in data["shortcuts"]])


class BriefingFitsTheShortClusterTimeoutContract(SimpleTestCase):
    """The morning briefing makes no model call and at most one Graph write, so it runs with
    the short cluster timeout and passes none of its own (ADR 0080)."""

    def test_one_graph_write_fits_into_the_cluster_timeout(self):
        self.assertLess(settings.JEEVES_CONNECTION_HTTP_TIMEOUT, settings.Q_CLUSTER["timeout"])
        self.assertNotIn("kwargs", wanted()["jeeves:briefing"])
