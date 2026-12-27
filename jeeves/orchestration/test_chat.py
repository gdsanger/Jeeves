"""The chat (ADR 0146): conversations, the step loop, the read tools and the page."""

import json
import uuid
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from jeeves.agents.tests import SequenceProvider
from jeeves.ai.models import ModelPrice
from jeeves.ai.providers import override_provider
from jeeves.approvals.models import Proposal
from jeeves.audit.models import AuditEntry
from jeeves.context.models import MatterItem
from jeeves.orchestration import chat, chat_tools, dashboard, matters, service
from jeeves.orchestration.models import (
    ChatChange,
    ChatConversation,
    ChatMessage,
    Task,
    Todo,
)
from jeeves.orchestration.tests import Jobs


def decision(action="answer", argument="", text="", refs=()):
    return json.dumps({"action": action, "argument": argument, "text": text, "refs": list(refs)})


class ChatHelpers:
    """Send one message and run everything it starts."""

    def ask(self, text, answers, conversation=None):
        provider = SequenceProvider(answers)
        with override_provider("fake", provider), Jobs(self) as jobs:
            with self.captureOnCommitCallbacks(execute=True):
                conversation = chat.send(text, by_user=self.user, conversation=conversation)
            jobs.drain()
        return conversation, conversation.messages.last(), provider

    def act(self, tool, conversation=None, **arguments):
        """One message in which the model names one change."""
        return self.ask(
            "Mach das", [decision(tool, json.dumps(arguments)), decision(text="ok")], conversation
        )


@override_settings(
    JEEVES_CHAT_PROVIDER="fake", JEEVES_CHAT_MODEL="fake-model", JEEVES_EMBEDDINGS_MODEL=""
)
class ChatTests(ChatHelpers, TestCase):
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

    def test_the_person_deletes_ticked_conversations_and_the_rest_stays(self):
        self.client.force_login(self.user)
        todo = self.todo()
        old, _, _ = self.ask("Alt", [decision(text="a")])
        ChatChange.objects.create(
            message=old.messages.last(),
            tool="complete_todo",
            target_urn=str(todo.urn),
            label="x",
            path="/",
            status=ChatChange.Status.WAITING,
        )
        new, _, _ = self.ask("Neu", [decision(text="b")])
        url = reverse("web:chat_delete")
        page = self.client.get(reverse("web:conversation", args=[new.pk]))
        self.assertContains(page, f'name="gespraech" value="{old.pk}"')
        self.assertEqual(self.client.get(url).status_code, 405)
        stay = self.client.post(url, {"gespraech": [old.pk, "x"], "offen": new.pk})
        self.assertRedirects(stay, reverse("web:conversation", args=[new.pk]))
        self.assertEqual(list(ChatConversation.objects.all()), [new])
        self.assertEqual(Task.objects.count(), 2)
        todo.refresh_from_db()
        self.assertEqual(todo.status, Todo.Status.OPEN)
        entry = AuditEntry.objects.get(action="orchestration.chat_deleted")
        self.assertEqual((entry.object_urn, entry.details), (str(old.urn), {"messages": 2}))
        gone = self.client.post(url, {"gespraech": new.pk, "offen": new.pk})
        self.assertRedirects(gone, reverse("web:chat"))

    def test_a_busy_or_foreign_conversation_is_not_deleted(self):
        busy = chat.send("Hallo", by_user=self.user)
        self.assertEqual(chat.delete([busy.pk], by_user=self.user), ([], 1))
        other = get_user_model().objects.create_user("other", password="pw")
        self.assertEqual(chat.delete([busy.pk], by_user=other), ([], 0))
        self.assertTrue(ChatConversation.objects.filter(pk=busy.pk).exists())

    def test_every_read_tool_changes_nothing(self):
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

    def test_the_page_reads_like_a_chat_and_enter_sends(self):
        conversation, _, _ = self.ask("Hallo", [decision(text="Hallo")])
        self.client.force_login(self.user)
        response = self.client.get(reverse("web:conversation", args=[conversation.pk]))
        self.assertContains(response, 'class="chat-msg person"')
        self.assertContains(response, 'class="chat-msg jeeves"')
        self.assertContains(response, "jeeves/chat.js")
        self.assertContains(response, "Enter sendet")
        script = open(finders.find("jeeves/chat.js"), encoding="utf-8").read()
        self.assertIn('e.key !== "Enter"', script)
        self.assertIn("e.shiftKey", script)
        self.assertIn("isComposing", script)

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

    # Changes (step 2) ------------------------------------------------------------------------

    def looked_up(self, todo):
        conversation, _, _ = self.ask(
            "Welche?", [decision("list_todos", str(todo.pk)), decision(text="Die.")]
        )
        return conversation

    def test_a_todo_is_captured_directly_and_shown(self):
        conversation, reply, provider = self.act("create_todo", text="Morgen Kalle anrufen")
        todo = Todo.objects.get()
        self.assertEqual(todo.text, "Morgen Kalle anrufen")
        self.assertTrue(todo.own_words)
        self.assertFalse(conversation.foreign)
        self.assertEqual(reply.changes.get().status, ChatChange.Status.DONE)
        self.assertIn(str(todo.urn), provider.requests[1].messages[0].content)
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:conversation", args=[conversation.pk]))
        self.assertContains(page, "Aufgabe anlegen")
        self.assertContains(page, reverse("web:todo", args=[todo.pk]))

    def test_own_todos_are_changed_directly_while_no_foreign_text_was_read(self):
        todo = self.todo(own_words=True, description="Alt")
        conversation = self.looked_up(todo)
        urn = str(todo.urn)
        self.act("update_todo", conversation, urn=urn, priority=1, due_on="2027-01-15", note="Neu")
        self.act("set_follow_up", conversation, urn=urn, day="2027-01-10")
        todo.refresh_from_db()
        self.assertEqual(
            (todo.priority, str(todo.due_on), str(todo.follow_up_on), todo.description),
            (1, "2027-01-15", "2027-01-10", "Alt\n\nNeu"),
        )
        self.act("complete_todo", conversation, urn=urn)
        todo.refresh_from_db()
        self.assertFalse(todo.is_open)
        self.assertEqual(
            set(ChatChange.objects.values_list("status", flat=True)), {ChatChange.Status.DONE}
        )

    def waiting(self, tool="complete_todo", **arguments):
        todo = self.todo()  # unknown origin
        conversation = self.looked_up(todo)
        conversation, reply, provider = self.act(tool, conversation, urn=str(todo.urn), **arguments)
        return todo, conversation, reply.changes.get(), provider

    def test_contract_after_foreign_text_a_change_only_waits_for_a_click(self):
        todo, conversation, change, provider = self.waiting()
        conversation.refresh_from_db()
        self.assertTrue(conversation.foreign)
        self.assertEqual(change.status, ChatChange.Status.WAITING)
        self.assertIn("waiting_for_click", provider.requests[1].messages[0].content)
        # Words in the chat confirm nothing, also in a later message.
        self.act("complete_todo", conversation, urn=str(todo.urn))
        todo.refresh_from_db()
        self.assertTrue(todo.is_open)
        self.assertEqual(ChatChange.objects.count(), 1)
        # A new conversation starts unmarked.
        fresh, _, _ = self.ask("Hallo", [decision(text="Hallo")])
        self.assertFalse(fresh.foreign)

    def test_contract_every_tool_with_foreign_text_marks_it(self):
        matter = matters.create("Versicherung", by_user=self.user)
        self.todo("Versicherung prüfen")
        for name, argument in (
            ("search", "Versicherung"),
            ("list_todos", ""),
            ("list_matters", ""),
            ("get_matter", str(matter.urn)),
        ):
            with self.subTest(name):
                self.assertTrue(chat_tools.run(name, argument, user=self.user).foreign)

    def test_an_own_todo_shows_the_typed_words_not_the_written_title(self):
        todo = self.todo("Kalle anrufen", own_words=True)
        Todo.objects.filter(pk=todo.pk).update(title="Titel aus der Qualifizierung")
        self.todo("Kalle: aus einer Mail")
        outcome = chat_tools.run("list_todos", f"#{todo.pk}", user=self.user)
        self.assertFalse(outcome.foreign)
        self.assertEqual([r["title"] for r in outcome.result], ["Kalle anrufen"])
        self.assertTrue(chat_tools.run("list_todos", "kalle", user=self.user).foreign)

    def click(self, change, action="bestaetigen", user=None):
        self.client.force_login(user or self.user)
        return self.client.post(reverse("web:chat_change", args=[change.pk, action]))

    def test_the_click_runs_a_waiting_change_once(self):
        todo, conversation, change, _ = self.waiting()
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:conversation", args=[conversation.pk]))
        self.assertContains(page, reverse("web:chat_change", args=[change.pk, "bestaetigen"]))
        other = get_user_model().objects.create_user("other", password="pw")
        self.assertEqual(self.click(change, user=other).status_code, 404)
        self.assertEqual(self.click(change, "unsinn").status_code, 404)
        self.assertEqual(self.client.get(self.click(change).url).status_code, 200)
        todo.refresh_from_db()
        change.refresh_from_db()
        self.assertFalse(todo.is_open)
        self.assertEqual(change.status, ChatChange.Status.DONE)
        with self.assertRaises(chat.ChatError):
            chat.decide_change(change, accept=True, by_user=self.user)

    def test_a_dismissed_change_does_nothing(self):
        todo, _, change, _ = self.waiting()
        self.click(change, "verwerfen")
        todo.refresh_from_db()
        change.refresh_from_db()
        self.assertTrue(todo.is_open)
        self.assertEqual(change.status, ChatChange.Status.DISMISSED)

    def test_a_change_is_stale_when_what_it_touches_changed(self):
        todo, conversation, change, _ = self.waiting("update_todo", due_on="2027-01-15")
        _, reply, _ = self.act("update_todo", conversation, urn=str(todo.urn), priority=1)
        self.assertEqual(reply.changes.count(), 0)  # one waiting change per kind and todo
        _, reply, _ = self.act("set_follow_up", conversation, urn=str(todo.urn), day="2027-01-10")
        # Another confirmed tile leaves this one valid; an edit of the same field does not.
        self.click(reply.changes.get())
        Todo.objects.filter(pk=todo.pk).update(due_on="2027-02-01")
        self.click(change)
        todo.refresh_from_db()
        change.refresh_from_db()
        self.assertEqual(str(todo.follow_up_on), "2027-01-10")
        self.assertEqual(str(todo.due_on), "2027-02-01")
        self.assertEqual(change.status, ChatChange.Status.STALE)

    def test_contract_a_target_must_come_from_a_tool_and_be_the_persons(self):
        todo = self.todo(own_words=True)
        other = get_user_model().objects.create_user("other", password="pw")
        foreign = Todo.objects.create(text="x", title="x", on_behalf_of=other)
        self.act("complete_todo", urn=str(todo.urn))
        conversation = self.looked_up(todo)
        reply = conversation.messages.last()
        reply.steps[0]["refs"][str(foreign.urn)] = {"label": "x", "path": "/"}
        reply.save()
        self.act("complete_todo", conversation, urn=str(foreign.urn))
        for row in (todo, foreign):
            row.refresh_from_db()
            self.assertTrue(row.is_open)
        self.assertFalse(ChatChange.objects.exists())

    def test_invalid_arguments_go_back_to_the_model(self):
        todo = self.todo(own_words=True)
        conversation = self.looked_up(todo)
        for argument in (
            "kein JSON",
            "[]",
            json.dumps({"urn": str(todo.urn), "due_on": "morgen"}),
            json.dumps({"urn": str(todo.urn), "priority": 9}),
            json.dumps({"urn": str(todo.urn), "status": "done"}),
            json.dumps({"urn": str(todo.urn)}),
        ):
            with self.subTest(argument):
                _, reply, _ = self.ask(
                    "?",
                    [decision("update_todo", argument), decision(text="Ging nicht")],
                    conversation,
                )
                self.assertEqual(reply.status, ChatMessage.Status.DONE)
                self.assertIn("error", reply.steps[0]["result"])
        self.assertFalse(ChatChange.objects.exists())

    def test_a_matter_is_created_and_gets_a_todo(self):
        conversation, _, _ = self.act("create_todo", text="Kartons kaufen")
        todo = Todo.objects.get()
        self.act("create_matter", conversation, title="Umzug")
        matter = matters.open_matters(self.user)[0]
        self.act("add_to_matter", conversation, matter_urn=str(matter.urn), item_urn=str(todo.urn))
        item = MatterItem.objects.get(matter=matter)
        self.assertEqual((item.urn, item.via), (str(todo.urn), MatterItem.Via.CHAT))

    def test_a_cancelled_reply_changes_nothing(self):
        answers = [decision("create_todo", json.dumps({"text": "Zu spät"}))]
        with override_provider("fake", SequenceProvider(answers)), Jobs(self):
            with self.captureOnCommitCallbacks(execute=True):
                conversation = chat.send("Mach", by_user=self.user)
            task = Task.objects.get()
            reply = conversation.messages.last()
            reply.pending = {"tool": "create_todo", "argument": json.dumps({"text": "Zu spät"})}
            reply.save()
            chat.cancelled(task)
            chat._run_tool(reply)
        self.assertFalse(Todo.objects.exists())

    def test_the_audit_log_names_the_change_without_its_text(self):
        self.act("create_todo", text="Zitrone kaufen")
        entry = AuditEntry.objects.get(action="orchestration.chat_change")
        self.assertEqual(entry.details["tool"], "create_todo")
        logged = json.dumps(list(AuditEntry.objects.values()), default=str)
        self.assertNotIn("Zitrone", logged)

    def test_only_text_typed_in_the_app_counts_as_own_words(self):
        self.client.force_login(self.user)
        url = reverse("web:todo_capture")
        with Jobs(self):
            self.client.post(url, {"text": "Getippt"})
            self.client.post(url, {"text": "Geteilt", "prefilled": "1"})
            for text, extra in (("Schnell", {}), ("Schnell geteilt", {"prefilled": "True"})):
                self.client.post(
                    reverse("web:capture"),
                    {"capture_id": str(uuid.uuid4()), "kind": "todo", "text": text, **extra},
                )
        found = dict(Todo.objects.values_list("text", "own_words"))
        self.assertEqual(
            found,
            {"Getippt": True, "Geteilt": False, "Schnell": True, "Schnell geteilt": False},
        )
        page = self.client.get(reverse("web:capture"), {"text": "Von anderswo"})
        self.assertContains(page, 'name="prefilled"')
        page = self.client.get(reverse("web:todos"), {"text": "Von anderswo"})
        self.assertContains(page, 'name="prefilled"')
