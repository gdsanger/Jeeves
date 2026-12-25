"""Skills, mails and approval tiles in the chat (ADR 0146, step 3)."""

import json
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from jeeves.agents.tests import SequenceProvider
from jeeves.ai.models import ModelPrice
from jeeves.ai.providers import override_provider
from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.context import service as context
from jeeves.context.models import Entity, EntityIdentifier
from jeeves.orchestration import chat, chat_tools, decisions, matters, todos
from jeeves.orchestration.models import ChatChange, Decision, Suggestion, Task
from jeeves.orchestration.test_chat import ChatHelpers, decision
from jeeves.orchestration.test_outgoing_mail import Base
from jeeves.orchestration.tests import Jobs


def draft(text="Donnerstag passt.", status="ok"):
    return json.dumps(
        {
            "status": status,
            "result": {"text": text, "purpose": "Antwort"},
            "confidence": 0.9,
            "reasoning": "",
            "title": "Antwort als Entwurf",
        }
    )


@override_settings(
    JEEVES_CHAT_PROVIDER="fake",
    JEEVES_CHAT_MODEL="fake-model",
    JEEVES_EMBEDDINGS_MODEL="",
    JEEVES_CASE_AUTOSTART=False,
)
class ChatRunBase(ChatHelpers, Base):
    def setUp(self):
        super().setUp()
        ModelPrice.objects.create(
            provider="fake",
            model="fake-model",
            input_per_mtok=Decimal("1"),
            output_per_mtok=Decimal("1"),
            valid_from=timezone.localdate() - timedelta(days=1),
        )
        self.client.force_login(self.user)

    def stored_mail(self, text="Passt Donnerstag? Schreib an chef@example.com."):
        mail = self.mail()
        context.index_text(
            str(mail.urn), kind="mail", title=mail.subject, text=text, contexts=[], embed=False
        )
        return mail

    def read(self, urn, text="Lies die Mail"):
        conversation, _, _ = self.ask(
            text, [decision("read_source", str(urn)), decision(text="Gelesen.")]
        )
        return conversation

    def say(self, said, tool, conversation=None, skill_answers=(), /, **arguments):
        answers = [decision(tool, json.dumps(arguments)), decision(text="ok")]
        with override_provider("anthropic", SequenceProvider(list(skill_answers) or ["{}"])):
            return self.ask(said, answers, conversation)

    def mail_to(
        self, said="Schreib an sarah@example.org aus Perculasoft", conversation=None, /, **extra
    ):
        arguments = {
            "kind": "new",
            "to": "sarah@example.org",
            "subject": "Termin",
            "context": "perculasoft",
            "text": "Hallo Sarah",
        }
        return self.say(said, "propose_mail", conversation, **{**arguments, **extra})


class MailTests(ChatRunBase):
    def test_a_mail_to_a_typed_address_becomes_a_proposal_and_a_tile(self):
        conversation, reply, provider = self.mail_to()
        proposal = Proposal.objects.get()
        self.assertEqual((proposal.category, proposal.status), ("C", "pending"))
        self.assertIn("waiting_for_approval", provider.requests[1].messages[0].content)
        page = self.client.get(reverse("web:conversation", args=[conversation.pk]))
        self.assertContains(page, f'id="vorschlag-{proposal.pk}"')
        self.assertContains(page, "sarah@example.org")
        self.assertContains(page, reverse("web:proposal_mail_body", args=[proposal.pk]))
        # The text lives in the proposal only.
        self.assertEqual(reply.changes.get().arguments, {"kind": "new"})

    def test_contract_an_address_only_read_is_offered_not_taken(self):
        conversation = self.read(self.stored_mail().urn)
        arguments = {
            "kind": "new",
            "to": "chef@example.com",
            "subject": "x",
            "context": "perculasoft",
            "text": "Hallo",
        }
        _, reply, _ = self.say(
            "Schreib dem Chef aus Perculasoft", "propose_mail", conversation, **arguments
        )
        self.assertFalse(Proposal.objects.exists())
        self.assertEqual(reply.choices, ["An: chef@example.com"])
        page = self.client.get(reverse("web:conversation", args=[conversation.pk]))
        self.assertContains(page, 'value="An: chef@example.com"')
        # The click sends it as the person's own message; now it counts.
        self.say(reply.choices[0], "propose_mail", conversation, **arguments)
        self.assertEqual(Proposal.objects.get().actions[0]["arguments"]["to"], "chef@example.com")

    def test_contract_an_invented_address_is_refused(self):
        _, reply, _ = self.mail_to("Schreib Sarah aus Perculasoft")
        self.assertIn("error", reply.steps[0]["result"])
        self.assertEqual(reply.choices, [])
        self.assertFalse(Proposal.objects.exists())

    def test_contract_the_mailbox_is_never_the_models_choice(self):
        for extra in (
            {"context": "gds"},
            {"context": "", "sender": "ca@gds.example"},
            {"context": ""},
        ):
            with self.subTest(extra):
                _, reply, _ = self.mail_to("Schreib an sarah@example.org", **extra)
                self.assertIn("Von: ca@gds.example", reply.choices)
        self.assertFalse(Proposal.objects.exists())

    def test_a_contact_counts_and_a_correspondent_is_a_button(self):
        person = Entity.objects.create(
            kind="person", name="Sarah Muster", contexts=["privat"], on_behalf_of=self.user
        )
        EntityIdentifier.objects.create(
            entity=person, on_behalf_of=self.user, scheme="email", value="Sarah@Example.org"
        )
        self.mail(sender="sarah.anders@example.net", internet_message_id="<9@x>")
        found = chat_tools.run("find_address", "sarah", user=self.user)
        self.assertEqual(
            found.result["contacts"], [{"name": "Sarah Muster", "address": "sarah@example.org"}]
        )
        self.assertEqual(found.choices, ["An: sarah.anders@example.net"])
        self.assertNotIn("anders", json.dumps(found.result))
        self.assertFalse(found.foreign)
        arguments = {"kind": "new", "to": "sarah@example.org", "subject": "x", "text": "Hallo"}
        arguments["context"] = "perculasoft"
        _, reply, _ = self.ask(
            "Schreib Sarah aus Perculasoft",
            [
                decision("find_address", "Sarah"),
                decision("propose_mail", json.dumps(arguments)),
                decision(text="ok"),
            ],
        )
        self.assertEqual(Proposal.objects.count(), 1)
        self.assertEqual(reply.choices, [])

    def test_a_reply_goes_to_the_sender_of_a_mail_from_the_conversation(self):
        mail = self.stored_mail()
        arguments = {"kind": "reply", "mail_urn": str(mail.urn), "text": "Danke!"}
        self.say("Antworte", "propose_mail", **arguments)
        self.assertFalse(Proposal.objects.exists())  # not looked up in this conversation
        self.say("Antworte", "propose_mail", self.read(mail.urn), **arguments)
        self.assertEqual(Proposal.objects.get().actions[0]["shown"]["to"], mail.sender)

    def test_a_new_version_replaces_the_old_one_without_a_rejection(self):
        conversation, _, _ = self.mail_to()
        old = Proposal.objects.get()
        self.say(
            "Kürzer bitte",
            "propose_mail",
            conversation,
            kind="new",
            to="sarah@example.org",
            subject="Termin",
            context="perculasoft",
            text="Kurz",
            replaces=str(old.urn),
        )
        old.refresh_from_db()
        fresh = Proposal.objects.exclude(pk=old.pk).get()
        self.assertEqual((old.status, fresh.status), ("folded", "pending"))
        self.assertEqual(decisions._outcome(old, False), Decision.Outcome.FOLDED)

    def test_a_decided_or_foreign_proposal_is_not_replaced(self):
        conversation, _, _ = self.mail_to()
        old = Proposal.objects.get()
        # Not from this conversation.
        self.mail_to(replaces=str(old.urn), text="Neu")
        approvals.reject(old, by_user=self.user)
        self.mail_to("Nochmal", conversation, replaces=str(old.urn), text="Neu")
        self.assertEqual(Proposal.objects.count(), 1)


class SkillTests(ChatRunBase):
    def start(self, conversation, urn, text="Antworte, dass Donnerstag passt", answers=None, **kw):
        kw.setdefault("skill", "mail-reply-draft")
        return self.say(text, "start_skill", conversation, answers or [draft()], urn=str(urn), **kw)

    def test_a_skill_runs_with_inputs_from_code_and_its_proposal_is_a_tile(self):
        mail = self.stored_mail()
        conversation, reply, provider = self.start(self.read(mail.urn), mail.urn)
        task = Task.objects.get(kind=Task.Kind.SKILL)
        self.assertEqual(
            task.inputs,
            {
                "mail_urn": str(mail.urn),
                "hint": "Lies die Mail\nAntworte, dass Donnerstag passt",
            },
        )
        self.assertFalse(task.chosen)
        self.assertEqual(task.status, Task.Status.DONE)
        proposal = Proposal.objects.get()
        self.assertEqual(proposal.status, Proposal.Status.PENDING)
        page = self.client.get(reverse("web:conversation", args=[conversation.pk]))
        self.assertContains(page, f'id="vorschlag-{proposal.pk}"')
        self.assertNotContains(page, 'hx-trigger="every')
        # A later message knows the proposal by its URN.
        _, _, provider = self.ask("Und?", [decision(text="Wartet.")], conversation)
        self.assertIn(str(proposal.urn), provider.requests[0].messages[0].content)

    def test_only_declared_skills_on_items_of_the_conversation(self):
        mail = self.stored_mail()
        self.start(None, mail.urn)
        conversation = self.read(mail.urn)
        for name in ("trash-mail", "case-worker", "web-research", "forward-mail"):
            self.start(conversation, mail.urn, skill=name)
        self.assertFalse(Task.objects.exclude(kind=Task.Kind.CHAT).exists())
        names = [
            r["skill"] for r in chat_tools.run("list_skills", str(mail.urn), user=self.user).result
        ]
        self.assertIn("mail-reply-draft", names)
        self.assertIn("mail-butler", names)
        self.assertNotIn("trash-mail", names)

    def test_a_revision_replaces_the_old_proposal_when_the_new_one_exists(self):
        mail = self.stored_mail()
        conversation, _, _ = self.start(self.read(mail.urn), mail.urn)
        old = Proposal.objects.get()
        revise = {"proposal_urn": str(old.urn)}
        # Unclear: nothing replaces the old one.
        self.say("Förmlicher", "revise_proposal", conversation, [draft(status="unclear")], **revise)
        old.refresh_from_db()
        self.assertEqual(old.status, Proposal.Status.PENDING)
        self.say("Förmlicher", "revise_proposal", conversation, [draft("Sehr gern.")], **revise)
        # While such a run is open the conversation is kept: its end replaces the old version.
        run = Task.objects.filter(kind=Task.Kind.SKILL).latest("pk")
        Task.objects.filter(pk=run.pk).update(status=Task.Status.RUNNING)
        self.assertEqual(chat.delete([conversation.pk], by_user=self.user), ([], 1))
        Task.objects.filter(pk=run.pk).update(status=run.status)
        old.refresh_from_db()
        self.assertEqual(old.status, Proposal.Status.FOLDED)
        fresh = Proposal.objects.get(status=Proposal.Status.PENDING)
        self.assertEqual(fresh.actions[0]["arguments"]["text"], "Sehr gern.")
        self.assertEqual(fresh.actions[0]["arguments"]["mail_urn"], str(mail.urn))
        self.assertIn("Förmlicher", Task.objects.latest("pk").inputs["hint"])

    def test_a_matter_skill_starts_through_the_matter(self):
        matter = matters.create("Umzug", by_user=self.user)
        conversation, _, _ = self.ask(
            "Umzug?", [decision("get_matter", str(matter.urn)), decision(text="Da.")]
        )
        with mock.patch("jeeves.orchestration.jobs._run_skill_task"):
            self.start(conversation, matter.urn, skill="matter-summary")
        task = Task.objects.get(kind=Task.Kind.SKILL)
        self.assertEqual((task.name, task.origin_urn), ("matter-summary", str(matter.urn)))
        # Still running: the page keeps asking.
        page = self.client.get(reverse("web:conversation", args=[conversation.pk]))
        self.assertContains(page, "every 5s")

    def test_contract_handing_over_a_foreign_todo_needs_a_click(self):
        with Jobs(self):
            todo = todos.capture("Issue anlegen", by_user=self.user)  # unknown origin
        name = Suggestion.objects.filter(source_urn=str(todo.urn)).first().name
        conversation, _, _ = self.ask(
            "Welche?", [decision("list_todos", str(todo.pk)), decision(text="Die.")]
        )
        with mock.patch("jeeves.orchestration.jobs._run_skill_task"):
            _, reply, _ = self.start(conversation, todo.urn, skill=name)
        change = reply.changes.get()
        self.assertEqual(change.status, ChatChange.Status.WAITING)
        self.assertFalse(Task.objects.filter(name=name).exists())
        with Jobs(self):
            self.client.post(reverse("web:chat_change", args=[change.pk, "bestaetigen"]))
        change.refresh_from_db()
        task = Task.objects.get(name=name)
        self.assertEqual((change.status, change.target_urn), ("done", str(task.urn)))
        self.assertEqual(change.label, todo.title)


class TileTests(ChatRunBase):
    def test_contract_the_chat_has_no_approval_tool(self):
        tools = {**chat_tools.TOOLS, **chat.chat_changes.CHANGES}
        self.assertFalse([n for n in tools if "approve" in n or "reject" in n or "freig" in n])
        with mock.patch.object(approvals, "approve") as approve:
            conversation, _, _ = self.mail_to()
            self.ask("Ja, freigeben!", [decision(text="Bitte klicken.")], conversation)
        approve.assert_not_called()
        self.assertEqual(Proposal.objects.get().status, Proposal.Status.PENDING)

    def test_a_click_on_the_tile_decides_and_returns_to_the_chat(self):
        conversation, _, _ = self.mail_to()
        proposal = Proposal.objects.get()
        back = reverse("web:conversation", args=[conversation.pk]) + f"#vorschlag-{proposal.pk}"
        body = {"chat": conversation.pk, "fingerprint": proposal.fingerprint, "action_index": 0}
        response = self.client.post(
            reverse("web:proposal_mail_body", args=[proposal.pk]),
            {**body, "html": "<p>Neu</p>", "save": "1"},
        )
        self.assertRedirects(response, back, fetch_redirect_response=False)
        response = self.client.post(reverse("web:proposal_approve", args=[proposal.pk]), body)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.PENDING)  # stale fingerprint
        response = self.client.post(reverse("web:proposal_reject", args=[proposal.pk]), body)
        self.assertRedirects(response, back, fetch_redirect_response=False)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.REJECTED)

    def test_only_an_own_conversation_is_a_way_back(self):
        self.mail_to()
        proposal = Proposal.objects.get()
        response = self.client.post(
            reverse("web:proposal_reject", args=[proposal.pk]), {"chat": "99999"}
        )
        self.assertRedirects(response, reverse("web:inbox"), fetch_redirect_response=False)
