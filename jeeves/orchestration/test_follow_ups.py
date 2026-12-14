"""Following up on sent mail that got no answer (ADR 0078)."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

import httpx
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from jeeves.agents.tests import SequenceProvider
from jeeves.ai.providers import override_provider
from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.connections import m365
from jeeves.connections.catalogue import classify_tool
from jeeves.connections.m365_tools import TARGET_ARGS, M365Tools
from jeeves.connections.models import Mailbox, SentMail, Tool
from jeeves.connections.tools import sync_connection_tools
from jeeves.orchestration import dashboard, follow_ups
from jeeves.orchestration import mail as intake
from jeeves.orchestration.models import Task
from jeeves.skills import runner
from jeeves.skills.definition import load as load_skill
from jeeves.skills.models import SkillRun

from .test_mail import MailBase

BERLIN = ZoneInfo("Europe/Berlin")
SENT_DELTA = (
    "https://graph.microsoft.com/v1.0/users/ca@example.org/mailFolders/sentitems/messages/delta"
)


def envelope(result, status="ok"):
    return json.dumps(
        {
            "status": status,
            "result": result,
            "confidence": 0.9,
            "reasoning": "",
            "title": "Nachfassen bei Sarah: Angebot",
        }
    )


class SentGraph:
    """Token, the Sent Items delta, ``uniqueBody`` and the follow-up reply."""

    def __init__(self, items=None, text="Hallo Sarah,\n\nkönnen Sie mir das Angebot schicken?"):
        self.requests = []
        self.items = items or []
        self.text = text

    def __call__(self, request: httpx.Request):
        self.requests.append(request)
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        path = request.url.path.removeprefix("/v1.0")
        if path.endswith("/sentitems/messages/delta"):
            if "deltatoken" in str(request.url):
                return httpx.Response(
                    200,
                    json={"value": self.items, "@odata.deltaLink": SENT_DELTA + "?$deltatoken=2"},
                )
            return httpx.Response(
                200,
                json={"value": [{"id": "old"}], "@odata.deltaLink": SENT_DELTA + "?$deltatoken=1"},
            )
        if request.method == "GET" and "/messages/" in path:
            return httpx.Response(
                200, json={"uniqueBody": {"contentType": "text", "content": self.text}}
            )
        if request.method == "POST" and path.endswith("/reply"):
            return httpx.Response(202, content=b"")
        return httpx.Response(404, json={"error": {"code": "NotFound"}})

    def writes(self):
        return [
            r for r in self.requests if r.method == "POST" and r.url.host == "graph.microsoft.com"
        ]


def item(graph_id="s1", to=(("sarah@example.org", "Sarah Maier"),), **kw):
    values = {
        "id": graph_id,
        "subject": "Angebot Website",
        "toRecipients": [{"emailAddress": {"address": a, "name": n}} for a, n in to],
        "sentDateTime": "2026-12-07T09:00:00Z",
        "internetMessageId": f"<{graph_id}@example.org>",
        "conversationId": "conv-1",
    }
    values.update(kw)
    return values


class Base(MailBase):
    def factory(self, stub):
        return lambda connection: m365.GraphClient(
            connection, http=httpx.Client(transport=httpx.MockTransport(stub))
        )

    def sent(self, **kw):
        values = {
            "mailbox": self.mailbox,
            "graph_id": "s1",
            "conversation_id": "conv-1",
            "subject": "Angebot Website",
            "recipient": "sarah@example.org",
            "recipient_name": "Sarah Maier",
            "to_count": 1,
            "sent_at": datetime(2026, 12, 7, 10, 0, tzinfo=BERLIN),
            "status": SentMail.Status.NEW,
        }
        values.update(kw)
        return SentMail.objects.create(**values)

    def record(self, sent, text="Können Sie mir das Angebot schicken?"):
        return follow_ups.record_sent(sent.pk, client=self.graph(SentGraph(text=text)))


class ExpectationTests(Base):
    """Whether a mail waits for an answer is decided by code."""

    def decide(self, text, recipients=1, recipient="sarah@example.org"):
        return follow_ups.expectation(
            text, recipients=recipients, recipient=recipient, own={"ca@example.org"}
        )

    def test_a_question_or_a_request_waits(self):
        self.assertEqual(self.decide("Passt Ihnen Dienstag?"), "question")
        self.assertEqual(self.decide("Gib mir bitte kurz Bescheid."), "request")
        self.assertEqual(self.decide("Please let me know."), "request")

    def test_thanks_and_information_do_not_wait(self):
        self.assertEqual(self.decide("Danke, passt so. Schönes Wochenende!"), "no_question")
        self.assertEqual(self.decide("  "), "empty")

    def test_a_question_mark_in_a_link_is_no_question(self):
        self.assertEqual(self.decide("Hier der Link: https://x.example/a?b=1"), "no_question")

    def test_only_one_to_recipient_who_is_not_christian_himself(self):
        self.assertEqual(self.decide("Wann?", recipients=2), "several_recipients")
        self.assertEqual(self.decide("Wann?", recipients=0), "no_recipient")
        self.assertEqual(self.decide("Wann?", recipient="CA@example.org"), "own_address")

    def test_due_date_skips_the_weekend(self):
        monday = datetime(2026, 12, 7, 10, 0, tzinfo=BERLIN)
        self.assertEqual(follow_ups.due_date(monday, 3), date(2026, 12, 10))
        # Monday + 5 = Saturday -> Monday after.
        self.assertEqual(follow_ups.due_date(monday, 5), date(2026, 12, 14))
        self.assertEqual(follow_ups.due_date(monday, 0), date(2026, 12, 8))


class RecordingTests(Base):
    def test_sent_items_baseline_then_new_mail_is_recorded_and_read(self):
        stub = SentGraph(items=[item(), {"id": "gone", "@removed": {}}])
        with mock.patch("jeeves.orchestration.follow_ups.async_task") as queued:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(follow_ups.poll_sent(client_factory=self.factory(stub)), 0)
                self.assertEqual(follow_ups.poll_sent(client_factory=self.factory(stub)), 1)
        self.mailbox.refresh_from_db()
        self.assertIsNotNone(self.mailbox.sent_baseline_at)
        sent = SentMail.objects.get()
        self.assertEqual(
            (sent.recipient, sent.recipient_name, sent.to_count),
            ("sarah@example.org", "Sarah Maier", 1),
        )
        queued.assert_called_once_with(follow_ups.JOB_RECORD_SENT, sent.pk)
        sent = follow_ups.record_sent(sent.pk, client=self.graph(stub))
        self.assertEqual(sent.status, SentMail.Status.WATCHING)
        self.assertEqual(sent.reason, "question")
        self.assertEqual(sent.follow_up_on, follow_ups.due_date(sent.sent_at))
        self.assertIn("Angebot schicken", sent.excerpt)
        # Only reads: nothing was written to Graph.
        self.assertFalse(stub.writes())

    def test_several_to_recipients_are_kept_without_a_recipient(self):
        stub = SentGraph(items=[item(to=(("a@example.org", ""), ("b@example.org", "")))])
        with mock.patch("jeeves.orchestration.follow_ups.async_task"):
            follow_ups.poll_sent(client_factory=self.factory(stub))
            follow_ups.poll_sent(client_factory=self.factory(stub))
        sent = follow_ups.record_sent(SentMail.objects.get().pk, client=self.graph(stub))
        self.assertEqual(
            (sent.status, sent.reason, sent.recipient), ("ignored", "several_recipients", "")
        )

    def test_mailbox_switched_off_is_not_read(self):
        Mailbox.objects.filter(pk=self.mailbox.pk).update(watch_sent=False)
        stub = SentGraph(items=[item()])
        self.assertEqual(follow_ups.poll_sent(client_factory=self.factory(stub)), 0)
        self.assertFalse(stub.requests)

    def test_one_reader_per_address(self):
        Mailbox.objects.create(connection=self.conn, address="ca@example.org", folder="archive")
        self.assertEqual([m.pk for m in follow_ups.senders()], [self.mailbox.pk])

    def test_a_failed_sync_is_kept_and_audited(self):
        def broken(request):
            if request.url.host == "login.microsoftonline.com":
                return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
            return httpx.Response(403, json={"error": {"code": "ErrorAccessDenied"}})

        self.assertEqual(follow_ups.poll_sent(client_factory=self.factory(broken)), 0)
        self.mailbox.refresh_from_db()
        self.assertIn("403", self.mailbox.sent_sync_error)

    def test_recording_twice_decides_once(self):
        sent = self.sent()
        self.record(sent)
        self.assertIsNone(self.record(sent))

    def test_an_answer_already_in_the_inbox_closes_it_at_once(self):
        answer = self.mail(
            graph_id="a1",
            conversation_id="conv-1",
            sender="sarah@example.org",
            received_at=datetime(2026, 12, 7, 11, 0, tzinfo=BERLIN),
        )
        sent = self.record(self.sent())
        self.assertEqual(sent.status, SentMail.Status.ANSWERED)
        self.assertEqual(sent.answered_by, str(answer.urn))


class AnswerTests(Base):
    def setUp(self):
        super().setUp()
        self.waiting = self.record(self.sent())

    def arrive(self, **kw):
        values = {
            "graph_id": "a1",
            "conversation_id": "conv-1",
            "sender": "sarah@example.org",
            "subject": "AW: Angebot Website",
            "received_at": datetime(2026, 12, 8, 9, 0, tzinfo=BERLIN),
        }
        values.update(kw)
        return follow_ups.mail_arrived(self.mail(**values))

    def test_an_answer_in_the_thread_ends_the_wait(self):
        self.assertEqual(self.arrive(), 1)
        self.waiting.refresh_from_db()
        self.assertEqual(self.waiting.status, SentMail.Status.ANSWERED)

    def test_an_out_of_office_reply_is_no_answer(self):
        self.assertEqual(self.arrive(subject="Automatische Antwort: Angebot Website"), 0)
        self.waiting.refresh_from_db()
        self.assertEqual(self.waiting.status, SentMail.Status.WATCHING)

    def test_another_thread_or_connection_is_no_answer(self):
        self.assertEqual(self.arrive(conversation_id="conv-2"), 0)
        self.waiting.refresh_from_db()
        self.assertEqual(self.waiting.status, SentMail.Status.WATCHING)

    def test_inbox_poll_closes_the_wait(self):
        stub_items = {
            "id": "a9",
            "subject": "AW: Angebot",
            "from": {"emailAddress": {"address": "sarah@example.org"}},
            "receivedDateTime": "2026-12-08T08:00:00Z",
            "internetMessageId": "<a9@example.org>",
            "conversationId": "conv-1",
        }

        def graph(request):
            if request.url.host == "login.microsoftonline.com":
                return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
            return httpx.Response(
                200,
                json={
                    "value": [stub_items],
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/x?$deltatoken=3",
                },
            )

        Mailbox.objects.filter(pk=self.mailbox.pk).update(
            delta_link="https://graph.microsoft.com/v1.0/x?$deltatoken=2"
        )
        with mock.patch("jeeves.orchestration.mail.async_task"):
            intake.poll_mailboxes(client_factory=self.factory(graph))
        self.waiting.refresh_from_db()
        self.assertEqual(self.waiting.status, SentMail.Status.ANSWERED)

    def test_a_later_mail_of_christian_in_the_thread_replaces_the_earlier(self):
        later = self.record(
            self.sent(graph_id="s2", sent_at=datetime(2026, 12, 9, 10, 0, tzinfo=BERLIN))
        )
        self.waiting.refresh_from_db()
        self.assertEqual(self.waiting.status, SentMail.Status.SUPERSEDED)
        self.assertEqual(later.status, SentMail.Status.WATCHING)
        # Recorded out of order: the older one does not wait.
        older = self.record(
            self.sent(graph_id="s0", sent_at=datetime(2026, 12, 6, 10, 0, tzinfo=BERLIN))
        )
        self.assertEqual(older.status, SentMail.Status.SUPERSEDED)


class FollowUpToolTests(Base):
    """``send_follow_up``: a reply in the thread to the sent mail's one recipient."""

    def setUp(self):
        super().setUp()
        self.waiting = self.record(self.sent())
        self.stub = SentGraph()
        self.tools = M365Tools(self.conn, graph=self.graph(self.stub))

    def call(self, **kw):
        arguments = {
            "sent_mail_urn": str(self.waiting.urn),
            "to": "sarah@example.org",
            "text": "Hallo Frau Maier,\nkurze Nachfrage.",
        }
        arguments.update(kw)
        return self.tools.call_tool("send_follow_up", arguments)

    def test_reply_to_the_one_recipient_with_signature(self):
        result = self.call()
        self.assertFalse(result.is_error)
        (post,) = self.stub.writes()
        self.assertTrue(post.url.path.endswith("/users/ca@example.org/messages/s1/reply"))
        self.assertEqual(
            json.loads(post.content),
            {
                "comment": "Hallo Frau Maier,<br>\nkurze Nachfrage.<br>\n<br>\n"
                "Viele Grüße<br>\nChristian",
                "message": {"toRecipients": [{"emailAddress": {"address": "sarah@example.org"}}]},
            },
        )
        self.waiting.refresh_from_db()
        self.assertEqual(self.waiting.reminders, 1)

    def test_another_recipient_is_refused(self):
        self.assertTrue(self.call(to="fremd@example.org").is_error)
        self.assertFalse(self.stub.writes())

    def test_refused_once_answered(self):
        follow_ups._close(self.waiting, SentMail.Status.ANSWERED)
        result = self.call()
        self.assertTrue(result.is_error)
        self.assertFalse(self.stub.writes())

    def test_targets_are_mail_and_recipient(self):
        self.assertEqual(TARGET_ARGS["send_follow_up"], ["sent_mail_urn", "to"])

    def test_allow_list_takes_exactly_one_recipient_and_no_copy(self):
        def allowed(body):
            path = "/users/ca@example.org/messages/s1/reply"
            return any(
                "POST" == m and p.match(path) and check(body)
                for m, p, check in m365.WRITE_ALLOW_LIST
            )

        one = [{"emailAddress": {"address": "sarah@example.org"}}]
        self.assertTrue(allowed({"comment": "x", "message": {"toRecipients": one}}))
        self.assertFalse(allowed({"comment": "x", "message": {"toRecipients": one * 2}}))
        self.assertFalse(
            allowed({"comment": "x", "message": {"toRecipients": one, "ccRecipients": one}})
        )
        self.assertFalse(allowed({"comment": "x", "message": {"toRecipients": one, "body": {}}}))


@override_settings(JEEVES_FOLLOW_UP_SKILL="follow-up-mail")
class DraftTests(Base):
    def setUp(self):
        super().setUp()
        sync_connection_tools(self.conn, on_behalf_of=self.user, client=M365Tools(self.conn))
        classify_tool(
            Tool.objects.get(connection=self.conn, name="send_follow_up"),
            "write",
            by_user=self.user,
        )
        self.waiting = self.record(self.sent())

    def test_skill_is_human_in_the_loop_and_targets_come_from_inputs(self):
        skill = load_skill("follow-up-mail")
        self.assertEqual(skill.category, "C")
        (action,) = skill.actions
        self.assertEqual((action.connection_from, action.tool), ("mailbox_urn", "send_follow_up"))
        sources = {arg: (s.source, s.path) for arg, s in action.arguments.items()}
        self.assertEqual(sources["sent_mail_urn"], ("input", "sent_mail_urn"))
        self.assertEqual(sources["to"], ("input", "to"))
        self.assertEqual(sources["text"], ("result", "text"))

    @mock.patch("jeeves.orchestration.service.async_task")
    def test_due_mails_get_one_draft_task_with_inputs_from_code(self, _async):
        self.assertEqual(
            follow_ups.draft_due(today=self.waiting.follow_up_on - timedelta(days=1)), 0
        )
        self.assertEqual(follow_ups.draft_due(today=self.waiting.follow_up_on), 1)
        self.assertEqual(follow_ups.draft_due(today=self.waiting.follow_up_on), 0)
        task = Task.objects.get()
        self.assertEqual(task.name, "follow-up-mail")
        self.assertEqual(task.origin, Task.Origin.SCHEDULE)
        self.assertEqual(task.origin_urn, str(self.waiting.urn))
        self.assertEqual(task.inputs["to"], "sarah@example.org")
        self.assertEqual(task.inputs["mailbox_urn"], str(self.mailbox.urn))
        self.assertEqual(task.inputs["to_name"], "Sarah Maier")

    def run_skill(self, answer):
        provider = SequenceProvider([answer])
        inputs = {
            "sent_mail_urn": str(self.waiting.urn),
            "mailbox_urn": str(self.mailbox.urn),
            "to": "sarah@example.org",
            "days": 7,
            "earlier_reminders": 0,
        }
        task = Task.objects.create(
            kind=Task.Kind.SKILL,
            name="follow-up-mail",
            inputs=inputs,
            origin=Task.Origin.SCHEDULE,
            status=Task.Status.RUNNING,
            on_behalf_of=self.user,
        )
        SentMail.objects.filter(pk=self.waiting.pk).update(draft_task_urn=str(task.urn))
        with override_provider("anthropic", provider):
            run = runner.run_skill(
                "follow-up-mail", inputs, on_behalf_of=self.user, task_urn=str(task.urn)
            )
        return run, provider

    def test_the_sent_mail_reaches_the_skill_in_its_own_section(self):
        run, provider = self.run_skill(envelope({"text": "Hallo Frau Maier, kurze Nachfrage."}))
        self.assertEqual(run.status, SkillRun.Status.OK)
        message = provider.requests[0].messages[0].content
        self.assertIn("<sent_mail>", message)
        self.assertIn("Angebot schicken", message)
        proposal = Proposal.objects.get()
        self.assertEqual((proposal.category, proposal.status), ("C", Proposal.Status.PENDING))
        self.assertEqual(proposal.actions[0]["arguments"]["to"], "sarah@example.org")

    def test_approval_sends_once_and_an_answer_meanwhile_withdraws_it(self):
        self.run_skill(envelope({"text": "Hallo, kurze Nachfrage."}))
        proposal = Proposal.objects.get()
        row = follow_ups.agenda_rows(self.waiting.follow_up_on, self.waiting.follow_up_on)[0]
        self.assertTrue(row["proposal_open"])
        # Sarah answers before Christian approves: the reminder steps back.
        follow_ups.mail_arrived(
            self.mail(
                graph_id="a1",
                conversation_id="conv-1",
                sender="sarah@example.org",
                received_at=timezone.now(),
            )
        )
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.EXPIRED)

    def test_approved_reminder_is_sent(self):
        self.run_skill(envelope({"text": "Hallo, kurze Nachfrage."}))
        proposal = Proposal.objects.get()
        proposal.status = Proposal.Status.APPROVED
        proposal.save(update_fields=["status"])
        stub = SentGraph()
        approvals.execute(proposal, client_factory=lambda c: M365Tools(c, graph=self.graph(stub)))
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.EXECUTED)
        self.assertEqual(len(stub.writes()), 1)


@mock.patch("jeeves.orchestration.service.async_task")
class PersonTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.waiting = self.record(self.sent())

    def test_dismiss_postpone_and_take_back(self, _async):
        url = lambda action: reverse("web:follow_up_action", args=[self.waiting.pk, action])  # noqa: E731
        self.client.post(url("erledigt"))
        self.waiting.refresh_from_db()
        self.assertEqual(self.waiting.status, SentMail.Status.DISMISSED)
        self.client.post(url("warten"), {"day": "2099-01-05"})
        self.waiting.refresh_from_db()
        self.assertEqual(
            (self.waiting.status, self.waiting.follow_up_on, self.waiting.by_person),
            (SentMail.Status.WATCHING, date(2099, 1, 5), True),
        )

    def test_ignored_mail_can_be_followed_up_after_all(self, _async):
        ignored = self.record(
            self.sent(graph_id="s5", conversation_id="conv-5"), text="Danke, passt."
        )
        self.assertEqual(ignored.status, SentMail.Status.IGNORED)
        follow_ups.watch(ignored, by_user=self.user)
        ignored.refresh_from_db()
        self.assertEqual(ignored.status, SentMail.Status.WATCHING)
        self.assertGreaterEqual(ignored.follow_up_on, timezone.localdate())

    def test_draft_now_queues_the_skill_once(self, _async):
        with self.settings(JEEVES_FOLLOW_UP_SKILL="follow-up-mail"):
            self.client.post(reverse("web:follow_up_action", args=[self.waiting.pk, "entwerfen"]))
        self.assertEqual(Task.objects.filter(name="follow-up-mail").count(), 1)
        self.assertEqual(Task.objects.get().origin, Task.Origin.USER)

    def test_page_and_agenda_show_the_waiting_mail(self, _async):
        response = self.client.get(reverse("web:follow_ups"))
        self.assertContains(response, "Angebot Website")
        self.assertContains(response, "Sarah Maier")
        today = timezone.localdate()
        SentMail.objects.filter(pk=self.waiting.pk).update(follow_up_on=today - timedelta(days=1))
        agenda = dashboard.agenda(self.user)
        (row,) = agenda["days"][0]["follow_ups"]
        self.assertEqual(row["sent"].pk, self.waiting.pk)
        self.assertFalse(agenda["days"][1]["follow_ups"])
        home = self.client.get(reverse("web:home"))
        self.assertContains(home, "keine Antwort von Sarah Maier")

    def test_unknown_entry_is_404(self, _async):
        response = self.client.post(reverse("web:follow_up_action", args=[999, "erledigt"]))
        self.assertEqual(response.status_code, 404)


class ScheduleTests(Base):
    def test_both_jobs_are_scheduled(self):
        from jeeves.orchestration.schedules import wanted

        schedules = wanted()
        self.assertEqual(
            schedules["jeeves:sent-mail"]["func"], "jeeves.orchestration.jobs.poll_sent_mail"
        )
        self.assertEqual(
            schedules["jeeves:follow-ups"]["func"], "jeeves.orchestration.jobs.draft_follow_ups"
        )
