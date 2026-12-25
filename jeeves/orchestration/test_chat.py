"""The chat (ADR 0146): conversations, the step loop, the read tools and the page."""

import json
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from jeeves.agents.tests import SequenceProvider
from jeeves.ai.models import ModelPrice
from jeeves.ai.providers import override_provider
from jeeves.approvals.models import Proposal
from jeeves.audit.models import AuditEntry
from jeeves.orchestration import chat, chat_tools, dashboard, matters, service
from jeeves.orchestration.models import ChatConversation, ChatMessage, Task, Todo
from jeeves.orchestration.tests import Jobs


def decision(action="answer", argument="", text="", refs=()):
    return json.dumps({"action": action, "argument": argument, "text": text, "refs": list(refs)})


@override_settings(
    JEEVES_CHAT_PROVIDER="fake", JEEVES_CHAT_MODEL="fake-model", JEEVES_EMBEDDINGS_MODEL=""
)
class ChatTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        ModelPrice.objects.create(
            provider="fake",
            model="fake-model",
            input_per_mtok=Decimal("1"),
            output_per_mtok=Decimal("1"),
            valid_from=timezone.localdate() - timedelta(days=1),
        )

    def todo(self, title="Angebot schreiben", **kwargs):
        return Todo.objects.create(text=title, title=title, on_behalf_of=self.user, **kwargs)

    def ask(self, text, answers, conversation=None):
        provider = SequenceProvider(answers)
        with override_provider("fake", provider), Jobs(self) as jobs:
            with self.captureOnCommitCallbacks(execute=True):
                conversation = chat.send(text, by_user=self.user, conversation=conversation)
            jobs.drain()
        return conversation, conversation.messages.last(), provider

    def test_a_tool_step_and_an_answer_take_one_model_call_per_job(self):
        todo = self.todo()
        conversation, reply, provider = self.ask(
            "Was steht an?",
            [
                decision("list_todos"),
                decision(text="Ein Angebot.", refs=[str(todo.urn), "jeeves:todo:999"]),
            ],
        )
        self.assertEqual(reply.status, ChatMessage.Status.DONE)
        self.assertEqual(reply.text, "Ein Angebot.")
        self.assertEqual([s["tool"] for s in reply.steps], ["list_todos"])
        self.assertIn("Angebot schreiben", provider.requests[1].messages[0].content)
        # Only what a tool returned becomes a link.
        self.assertEqual([r["urn"] for r in reply.refs], [str(todo.urn)])
        self.assertEqual(reply.refs[0]["path"], reverse("web:todo", args=[todo.pk]))
        task = Task.objects.get(kind=Task.Kind.CHAT)
        self.assertEqual(task.status, Task.Status.DONE)
        self.assertEqual(task.inputs, {"message": reply.pk})
        self.assertEqual(chat.cost(reply), Decimal("0.003"))
        self.assertFalse(conversation.busy)

    def test_the_conversation_so_far_reaches_the_model(self):
        conversation, _, _ = self.ask("Erste Frage", [decision(text="Erste Antwort")])
        _, _, provider = self.ask("Zweite Frage", [decision(text="Zweite")], conversation)
        content = provider.requests[0].messages[0].content
        for text in ("Erste Frage", "Erste Antwort", "Zweite Frage"):
            self.assertIn(text, content)

    def test_the_audit_log_holds_no_message_text(self):
        self.ask("Geheimwort Zitrone", [decision(text="Antwort Mango")])
        logged = json.dumps(list(AuditEntry.objects.values()), default=str)
        self.assertNotIn("Zitrone", logged)
        self.assertNotIn("Mango", logged)

    @override_settings(JEEVES_CHAT_MAX_STEPS=1)
    def test_after_the_step_limit_the_model_can_only_answer(self):
        _, reply, provider = self.ask("?", [decision("list_todos"), decision(text="Fertig")])
        self.assertEqual(reply.text, "Fertig")
        schema = provider.requests[1].json_schema
        self.assertEqual(schema["properties"]["action"]["enum"], ["answer"])

    @override_settings(JEEVES_CHAT_COST_LIMIT_EUR=0.001)
    def test_the_cost_limit_ends_the_reply(self):
        _, reply, provider = self.ask("?", [decision("list_todos")])
        self.assertEqual(reply.status, ChatMessage.Status.FAILED)
        self.assertEqual(reply.error_type, "cost_limit")
        self.assertEqual(len(provider.requests), 1)

    def test_an_unreadable_decision_fails_the_reply(self):
        _, reply, _ = self.ask("?", ["kein JSON"])
        self.assertEqual(reply.error_type, "decision_unreadable")
        self.assertEqual(Task.objects.get().status, Task.Status.FAILED)

    def test_one_message_at_a_time_and_cancel_frees_the_conversation(self):
        with Jobs(self):
            conversation = chat.send("Erste", by_user=self.user)
            with self.assertRaises(chat.ChatError) as raised:
                chat.send("Zweite", by_user=self.user, conversation=conversation)
        self.assertEqual(raised.exception.reason, "busy")
        service.cancel(Task.objects.get(), by_user=self.user)
        self.assertFalse(conversation.busy)

    def test_an_interrupted_reply_is_not_restarted(self):
        with Jobs(self) as jobs:
            with self.captureOnCommitCallbacks(execute=True):
                conversation = chat.send("Hallo", by_user=self.user)
            jobs.queue.clear()
            Task.objects.update(
                status=Task.Status.RUNNING, updated_at=timezone.now() - timedelta(days=1)
            )
            service.recover()
            self.assertEqual(jobs.queue, [])
        self.assertEqual(conversation.messages.last().error_type, "interrupted")

    def test_a_reply_is_not_counted_as_work_done(self):
        self.ask("Hallo", [decision(text="Hallo")])
        self.assertEqual(dashboard.core(self.user)["done_today"], 0)

    def test_old_conversations_are_deleted_and_tasks_stay(self):
        self.ask("Alt", [decision(text="a")])
        ChatConversation.objects.update(updated_at=timezone.now() - timedelta(days=91))
        self.ask("Neu", [decision(text="b")])
        self.assertEqual(chat.purge(), 1)
        self.assertEqual([c.title for c in ChatConversation.objects.all()], ["Neu"])
        self.assertEqual(Task.objects.count(), 2)

    def test_every_tool_reads_and_changes_nothing(self):
        todo = self.todo()
        matter = matters.create("Versicherung", by_user=self.user)
        arguments = {"search": "Versicherung", "get_matter": str(matter.urn)}
        arguments["read_source"] = "jeeves:upload:999"
        before = (Todo.objects.count(), Task.objects.count(), Proposal.objects.count())
        for name in chat_tools.TOOLS:
            outcome = chat_tools.run(name, arguments.get(name, ""), user=self.user)
            json.dumps(outcome.result, default=str)
        self.assertEqual(
            before, (Todo.objects.count(), Task.objects.count(), Proposal.objects.count())
        )
        todo.refresh_from_db()
        self.assertEqual(todo.status, Todo.Status.OPEN)

    def test_tools_read_only_the_persons_own_rows(self):
        other = get_user_model().objects.create_user("other", password="pw")
        matter = matters.create("Fremd", by_user=other)
        Todo.objects.create(text="fremd", title="fremd", on_behalf_of=other)
        self.assertEqual(chat_tools.run("list_todos", "", user=self.user).result, [])
        result = chat_tools.run("get_matter", str(matter.urn), user=self.user).result
        self.assertIn("error", result)

    def test_the_page_sends_shows_and_escapes(self):
        self.client.force_login(self.user)
        with override_provider("fake", SequenceProvider([decision(text="<b>x</b>")])):
            with Jobs(self) as jobs:
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.client.post(reverse("web:chat"), {"text": "<i>Hi</i>"})
                conversation = ChatConversation.objects.get()
                url = reverse("web:conversation", args=[conversation.pk])
                self.assertRedirects(response, url, fetch_redirect_response=False)
                thread = reverse("web:chat_thread", args=[conversation.pk])
                self.assertContains(self.client.get(thread), "every 2s")
                jobs.drain()
        response = self.client.get(url)
        self.assertContains(response, "&lt;i&gt;Hi&lt;/i&gt;")
        self.assertContains(response, "&lt;b&gt;x&lt;/b&gt;")
        self.assertNotContains(self.client.get(thread), "every 2s")

    def test_another_persons_conversation_is_not_found(self):
        conversation, _, _ = self.ask("Hallo", [decision(text="Hallo")])
        other = get_user_model().objects.create_user("other", password="pw")
        self.client.force_login(other)
        for name in ("web:conversation", "web:chat_thread"):
            response = self.client.get(reverse(name, args=[conversation.pk]))
            self.assertEqual(response.status_code, 404)

    @override_settings(JEEVES_CHAT_MODEL="")
    def test_an_empty_model_switches_the_chat_off(self):
        with self.assertRaises(chat.ChatError):
            chat.send("Hallo", by_user=self.user)
