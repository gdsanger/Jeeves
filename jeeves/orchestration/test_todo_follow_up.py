"""Follow-up and reminder drafts for todos Christian does himself (ADR 0055)."""

from __future__ import annotations

import json
from datetime import timedelta
from unittest import mock

import httpx
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from jsonschema import Draft202012Validator

from jeeves.agents.tests import SequenceProvider
from jeeves.ai.providers import override_provider
from jeeves.approvals import service as approvals
from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.audit.models import AuditEntry
from jeeves.connections import m365
from jeeves.connections.catalogue import classify_tool
from jeeves.connections.m365_tools import TARGET_ARGS, M365Tools
from jeeves.connections.models import Connection, Mailbox, Tool
from jeeves.connections.tools import sync_connection_tools
from jeeves.orchestration import dashboard, todos
from jeeves.orchestration.models import Task, Todo
from jeeves.skills import runner
from jeeves.skills.definition import ActionSpec, ArgumentSource
from jeeves.skills.definition import load as load_skill
from jeeves.skills.models import SkillRun

KEY = Fernet.generate_key().decode()
SKILL = "todo-reminder-mail"
RESULT = {
    "subject": "Kurze Nachfrage: Lehrstelle",
    "text": "Hallo Sarah,\n\nwie sieht es mit der Lehrstelle aus?\n\nViele Grüße",
}


def envelope(result, status="ok"):
    return json.dumps(
        {
            "status": status,
            "result": result,
            "confidence": 0.9,
            "reasoning": "",
            "title": "Erinnerung an Sarah: Lehrstelle",
        }
    )


class Graph:
    """Token plus the draft endpoint; records every request."""

    def __init__(self):
        self.requests = []

    def __call__(self, request: httpx.Request):
        self.requests.append(request)
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        if request.method == "POST" and request.url.path.endswith("/messages"):
            return httpx.Response(201, json={"id": "draft-1", "webLink": "https://outlook/x"})
        return httpx.Response(404, json={"error": {"code": "NotFound"}})

    def writes(self):
        return [r for r in self.requests if r.url.host == "graph.microsoft.com"]


@override_settings(JEEVES_ENCRYPTION_KEYS=[KEY])
class Base(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.conn = Connection.objects.create(
            name="M365 privat",
            slug="m365ca",
            kind=Connection.Kind.M365,
            config={"tenant_id": "t", "client_id": "c"},
        )
        self.conn.set_secret("s")
        self.conn.save()
        self.mailbox = Mailbox.objects.create(
            connection=self.conn, address="ca@example.org", signature="Christian"
        )
        self.todo = Todo.objects.create(
            text="Sarah: Lehrstelle prüfen",
            title="Sarah: Lehrstelle prüfen",
            on_behalf_of=self.user,
        )

    def graph(self, stub):
        return m365.GraphClient(self.conn, http=httpx.Client(transport=httpx.MockTransport(stub)))


class DraftAllowListContract(TestCase):
    """A draft is a new mail to exactly one recipient, saved in Drafts; nothing in the
    allow-list sends a draft (ADR 0055). Plain text, or HTML a person edited (ADR 0073). Sending
    a new mail (ADR 0074) needs the same one-recipient message, without a file, kept in Sent
    Items."""

    def allowed(self, method, path, body):
        return any(
            method == m and pattern.match(path) and check(body)
            for m, pattern, check in m365.WRITE_ALLOW_LIST
        )

    def body(self, **changes):
        body = {
            "subject": "Nachfrage",
            "body": {"contentType": "Text", "content": "Hallo"},
            "toRecipients": [{"emailAddress": {"address": "sarah@example.org"}}],
        }
        body.update(changes)
        return body

    def test_draft_to_one_recipient_is_allowed(self):
        self.assertTrue(self.allowed("POST", "/users/a/messages", self.body()))

    def test_html_draft_to_one_recipient_is_allowed(self):
        html = self.body(body={"contentType": "HTML", "content": "<p>Hallo</p>"})
        self.assertTrue(self.allowed("POST", "/users/a/messages", html))

    def test_anything_more_than_one_plain_draft_is_refused(self):
        two = [{"emailAddress": {"address": f"{n}@example.org"}} for n in ("a", "b")]
        refused = [
            ("POST", "/users/a/messages", self.body(toRecipients=two)),
            ("POST", "/users/a/messages", self.body(toRecipients=[])),
            ("POST", "/users/a/messages", {**self.body(), "ccRecipients": two[:1]}),
            ("POST", "/users/a/messages", {**self.body(), "bccRecipients": two[:1]}),
            ("POST", "/users/a/messages", {**self.body(), "attachments": []}),
            ("POST", "/users/a/messages", {**self.body(), "isDraft": False}),
            ("POST", "/users/a/messages", self.body(body={"contentType": "Rtf", "content": "x"})),
            (
                "POST",
                "/users/a/messages",
                self.body(toRecipients=[{"emailAddress": {"address": "kein-at"}}]),
            ),
            ("POST", "/users/a/messages/1/send", {}),
            ("POST", "/users/a/sendMail", {"message": self.body()}),
            ("POST", "/users/a/sendMail", {"message": self.body(), "saveToSentItems": False}),
            (
                "POST",
                "/users/a/sendMail",
                {"message": self.body(toRecipients=two), "saveToSentItems": True},
            ),
            (
                "POST",
                "/users/a/sendMail",
                {"message": {**self.body(), "bccRecipients": two[:1]}, "saveToSentItems": True},
            ),
            (
                "POST",
                "/users/a/sendMail",
                {"message": {**self.body(), "attachments": []}, "saveToSentItems": True},
            ),
            ("POST", "/users/a/mailFolders/inbox/messages", self.body()),
            ("POST", "/users/a/messages/1/forward", {"comment": "x", "toRecipients": two}),
        ]
        for call in refused:
            self.assertFalse(self.allowed(*call), call)


class DraftToolTests(Base):
    def test_draft_mail_saves_a_draft_with_signature_and_never_sends(self):
        stub = Graph()
        tools = M365Tools(self.conn, graph=self.graph(stub))
        result = tools.call_tool(
            "draft_mail",
            {"mailbox_urn": str(self.mailbox.urn), "to": "sarah@example.org", **RESULT},
        )
        self.assertFalse(result.is_error, result.texts)
        self.assertEqual(result.structured["web_link"], "https://outlook/x")
        (write,) = stub.writes()
        self.assertEqual(write.url.path, "/v1.0/users/ca@example.org/messages")
        body = json.loads(write.content)
        self.assertEqual(body["toRecipients"], [{"emailAddress": {"address": "sarah@example.org"}}])
        self.assertTrue(body["body"]["content"].endswith("Viele Grüße\n\nChristian"))
        self.assertNotIn("send", write.url.path.lower())

    def test_mailbox_must_belong_to_the_connection_and_be_active(self):
        other = Connection.objects.create(name="GDS", slug="m365gds", kind="m365")
        foreign = Mailbox.objects.create(connection=other, address="ca@gds.example")
        off = Mailbox.objects.create(connection=self.conn, address="alt@example.org", enabled=False)
        stub = Graph()
        tools = M365Tools(self.conn, graph=self.graph(stub))
        for urn in (str(foreign.urn), str(off.urn), "jeeves:mail:1", "x"):
            result = tools.call_tool(
                "draft_mail", {"mailbox_urn": urn, "to": "sarah@example.org", **RESULT}
            )
            self.assertTrue(result.is_error, urn)
        result = tools.call_tool(
            "draft_mail", {"mailbox_urn": str(self.mailbox.urn), "to": "kein-at", **RESULT}
        )
        self.assertTrue(result.is_error)
        self.assertEqual(stub.writes(), [])

    def test_mailbox_and_recipient_are_target_arguments(self):
        self.assertEqual(TARGET_ARGS["draft_mail"], ["mailbox_urn", "to"])
        sync_connection_tools(self.conn, on_behalf_of=self.user, client=M365Tools(self.conn))
        tool = Tool.objects.get(connection=self.conn, name="draft_mail")
        self.assertEqual(tool.target_args, ["mailbox_urn", "to"])


class ConnectionFromMailboxTests(Base):
    def spec(self):
        return ActionSpec(
            name="a",
            connection="",
            connection_from="mailbox_urn",
            tool="draft_mail",
            arguments={"mailbox_urn": ArgumentSource("input", path="mailbox_urn")},
        )

    def test_a_mailbox_urn_selects_its_connection(self):
        sync_connection_tools(self.conn, on_behalf_of=self.user, client=M365Tools(self.conn))
        action = runner.resolve_action(
            self.spec(), inputs={"mailbox_urn": str(self.mailbox.urn)}, result={}, targets={}
        )
        self.assertEqual(action["connection"], "m365ca")

    def test_unknown_or_model_chosen_mailbox_is_refused(self):
        with self.assertRaises(runner.ActionResolutionError) as caught:
            runner.resolve_action(
                self.spec(), inputs={"mailbox_urn": "jeeves:mailbox:999"}, result={}, targets={}
            )
        self.assertEqual(caught.exception.reason, "mailbox_not_found")
        with self.assertRaises(runner.ActionResolutionError) as caught:
            runner.resolve_action(
                self.spec(),
                inputs={"mailbox_urn": str(self.mailbox.urn)},
                result={},
                targets={},
                trusted_inputs={},
            )
        self.assertEqual(caught.exception.reason, "target_from_model_output")


class ReminderSkillTests(Base):
    def setUp(self):
        super().setUp()
        sync_connection_tools(self.conn, on_behalf_of=self.user, client=M365Tools(self.conn))
        classify_tool(
            Tool.objects.get(connection=self.conn, name="draft_mail"), "write", by_user=self.user
        )
        self.inputs = {
            "todo_urn": str(self.todo.urn),
            "mailbox_urn": str(self.mailbox.urn),
            "to": "sarah@example.org",
            "to_name": "Sarah",
        }
        # The todo's text reaches the skill through the context index, as after capture.
        todos._index(self.todo)

    def run_skill(self, answer):
        provider = SequenceProvider([answer])
        with override_provider("anthropic", provider):
            run = runner.run_skill(
                SKILL, self.inputs, on_behalf_of=self.user, task_urn="jeeves:task:1"
            )
        return run, provider

    def test_skill_is_human_in_the_loop_and_targets_come_from_inputs(self):
        skill = load_skill(SKILL)
        self.assertEqual(skill.category, "C")
        self.assertEqual(skill.suggest_for, ())
        (action,) = skill.actions
        self.assertEqual((action.connection_from, action.tool), ("mailbox_urn", "draft_mail"))
        sources = {arg: (s.source, s.path) for arg, s in action.arguments.items()}
        self.assertEqual(sources["mailbox_urn"], ("input", "mailbox_urn"))
        self.assertEqual(sources["to"], ("input", "to"))
        self.assertEqual(
            {arg for arg, (source, _) in sources.items() if source == "result"},
            {"subject", "text"},
        )
        validator = Draft202012Validator(skill.result_schema)
        self.assertTrue(list(validator.iter_errors({**RESULT, "to": "x@example.org"})))

    def test_proposal_waits_with_the_typed_recipient_and_nothing_is_written(self):
        run, provider = self.run_skill(envelope(RESULT))
        self.assertEqual(run.status, SkillRun.Status.OK)
        message = provider.requests[0].messages[0].content
        self.assertIn("<todo>", message)
        self.assertIn("Sarah: Lehrstelle prüfen", message)
        proposal = Proposal.objects.get()
        self.assertEqual((proposal.category, proposal.status), ("C", Proposal.Status.PENDING))
        (action,) = proposal.actions
        self.assertEqual(action["connection"], "m365ca")
        self.assertEqual(action["arguments"]["to"], "sarah@example.org")
        self.assertEqual(action["arguments"]["mailbox_urn"], str(self.mailbox.urn))
        self.assertFalse(ActionExecution.objects.exists())

    def test_approved_proposal_saves_one_draft(self):
        self.run_skill(envelope(RESULT))
        proposal = Proposal.objects.get()
        proposal.status = Proposal.Status.APPROVED
        proposal.save()
        stub = Graph()
        factory = lambda c: M365Tools(c, graph=self.graph(stub))  # noqa: E731
        approvals.execute(proposal, client_factory=factory)
        with self.assertRaises(approvals.ProposalError):
            approvals.execute(proposal, client_factory=factory)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.EXECUTED)
        self.assertEqual(len(stub.writes()), 1)


@mock.patch("jeeves.orchestration.service.async_task")
class DraftReminderServiceTests(Base):
    def test_queues_the_skill_with_the_persons_choice_and_sets_the_follow_up(self, _async):
        day = timezone.localdate() + timedelta(days=7)
        task = todos.draft_reminder(
            self.todo,
            mailbox=self.mailbox,
            to=" sarah@example.org ",
            to_name="Sarah",
            hint="freundlich",
            follow_up_on=day,
            by_user=self.user,
        )
        self.assertEqual((task.kind, task.name), (Task.Kind.SKILL, SKILL))
        self.assertEqual(
            task.inputs,
            {
                "todo_urn": str(self.todo.urn),
                "mailbox_urn": str(self.mailbox.urn),
                "to": "sarah@example.org",
                "to_name": "Sarah",
                "hint": "freundlich",
            },
        )
        self.todo.refresh_from_db()
        self.assertEqual(self.todo.follow_up_on, day)
        entry = AuditEntry.objects.get(action="orchestration.todo_reminder_requested")
        self.assertNotIn("sarah", json.dumps(entry.details))

    def test_refuses_bad_recipient_inactive_mailbox_and_closed_todo(self, _async):
        off = Mailbox.objects.create(connection=self.conn, address="alt@example.org", enabled=False)
        cases = [
            ({"mailbox": self.mailbox, "to": "kein-at"}, "recipient"),
            ({"mailbox": off, "to": "sarah@example.org"}, "mailbox"),
        ]
        for kwargs, reason in cases:
            with self.assertRaises(todos.TodoError) as caught:
                todos.draft_reminder(self.todo, by_user=self.user, **kwargs)
            self.assertEqual(caught.exception.reason, reason)
        todos.done(self.todo, by_user=self.user)
        with self.assertRaises(todos.TodoError) as caught:
            todos.draft_reminder(
                self.todo, mailbox=self.mailbox, to="sarah@example.org", by_user=self.user
            )
        self.assertEqual(caught.exception.reason, "not_open")
        self.assertFalse(Task.objects.exists())

    @override_settings(JEEVES_TODO_REMINDER_SKILL="")
    def test_without_skill_nothing_is_queued(self, _async):
        with self.assertRaises(todos.TodoError):
            todos.draft_reminder(
                self.todo, mailbox=self.mailbox, to="sarah@example.org", by_user=self.user
            )

    def test_one_mailbox_per_address(self, _async):
        Mailbox.objects.create(connection=self.conn, address="ca@example.org", folder="archiv")
        self.assertEqual(todos.reminder_mailboxes(), [self.mailbox])


class FollowUpAgendaTests(Base):
    def setUp(self):
        super().setUp()
        self.today = timezone.localdate()
        self.tomorrow = self.today + timedelta(days=1)

    def make(self, title, **fields):
        return Todo.objects.create(text=title, title=title, on_behalf_of=self.user, **fields)

    def test_follow_ups_show_on_their_day_and_stay_under_today_until_handled(self):
        self.make("Seit Montag", follow_up_on=self.today - timedelta(days=3))
        self.make("Morgen nachfassen", follow_up_on=self.tomorrow)
        self.make("Später", follow_up_on=self.today + timedelta(days=5))
        self.make("Fertig", follow_up_on=self.today, status=Todo.Status.DONE)
        self.make("Beides heute", due_on=self.today, follow_up_on=self.today)
        today, tomorrow = dashboard.agenda(self.user)["days"]
        rows = {r["todo"].title: r for r in today["todos"]}
        self.assertEqual(set(rows), {"Seit Montag", "Beides heute"})
        self.assertEqual(rows["Seit Montag"]["follow_up_since"], self.today - timedelta(days=3))
        self.assertFalse(rows["Seit Montag"]["due"])
        self.assertTrue(rows["Beides heute"]["due"] and rows["Beides heute"]["follow_up"])
        self.assertEqual([r["todo"].title for r in tomorrow["todos"]], ["Morgen nachfassen"])

    def test_card_names_the_follow_up(self):
        self.make("Sarah fragen", follow_up_on=self.today - timedelta(days=2))
        self.client.force_login(self.user)
        response = self.client.get("/teile/agenda/")
        self.assertContains(response, "Sarah fragen")
        self.assertContains(response, "Wiedervorlage seit")
        self.assertContains(response, "Nachfassen")


@mock.patch("jeeves.orchestration.service.async_task")
class TodoPageFollowUpTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_quick_follow_up_and_clearing_it(self, _async):
        url = reverse("web:todo_action", args=[self.todo.pk, "wiedervorlage"])
        self.client.post(url, {"days": "7"})
        self.todo.refresh_from_db()
        self.assertEqual(self.todo.follow_up_on, timezone.localdate() + timedelta(days=7))
        self.assertIsNotNone(self.todo.edited_at)
        self.client.post(url, {"days": ""})
        self.todo.refresh_from_db()
        self.assertIsNone(self.todo.follow_up_on)
        self.assertEqual(self.client.post(url, {"days": "999"}).status_code, 404)

    def test_detail_offers_the_reminder_and_the_form_queues_it(self, _async):
        page = self.client.get(reverse("web:todo", args=[self.todo.pk]))
        self.assertContains(page, "Erinnerungsmail entwerfen")
        self.assertContains(page, "ca@example.org")
        url = reverse("web:todo_reminder", args=[self.todo.pk])
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                url,
                {"mailbox": str(self.mailbox.pk), "to": "sarah@example.org", "to_name": "Sarah"},
            )
        self.assertRedirects(response, reverse("web:todo", args=[self.todo.pk]))
        task = Task.objects.get(name=SKILL)
        self.assertEqual(task.inputs["to"], "sarah@example.org")
        self.assertEqual(task.origin_urn, str(self.todo.urn))

    def test_bad_input_shows_the_form_again_and_queues_nothing(self, _async):
        url = reverse("web:todo_reminder", args=[self.todo.pk])
        response = self.client.post(url, {"mailbox": str(self.mailbox.pk), "to": "kein-at"})
        self.assertEqual(response.status_code, 400)
        response = self.client.post(url, {"mailbox": "999", "to": "sarah@example.org"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Task.objects.exists())

    def test_others_todos_are_404(self, _async):
        other = get_user_model().objects.create_user("x")
        foreign = Todo.objects.create(text="t", title="t", on_behalf_of=other)
        url = reverse("web:todo_reminder", args=[foreign.pk])
        self.assertEqual(self.client.post(url, {}).status_code, 404)
