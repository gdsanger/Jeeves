"""Matters ("Vorgänge"): items by URN, mail rules, skills on the matter, pages, MCP (ADR 0065)."""

from __future__ import annotations

import json
from datetime import timedelta
from unittest import mock

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from jeeves.agents.tests import SequenceProvider
from jeeves.ai.providers import override_provider
from jeeves.approvals.models import Proposal
from jeeves.audit.models import AuditEntry
from jeeves.connections.m365_tools import M365Tools
from jeeves.connections.models import Connection, Mailbox, MailMessage
from jeeves.connections.tools import sync_connection_tools
from jeeves.context import matters as reading
from jeeves.context import service as context
from jeeves.context.models import Matter, MatterItem
from jeeves.orchestration import mail as mail_intake
from jeeves.orchestration import matters
from jeeves.orchestration.models import Task
from jeeves.skills import runner
from jeeves.skills.definition import lint, load
from jeeves.skills.models import SkillRun

KEY = Fernet.generate_key().decode()


def envelope(result, status="ok", title="Titel"):
    return json.dumps(
        {"status": status, "result": result, "confidence": 0.9, "reasoning": "", "title": title}
    )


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
            connection=self.conn, address="ca@example.org", contexts=["privat"]
        )
        self.now = timezone.now()
        self.first = self.mail("m1", "Verrechnung November", "m.gotschall@example.org", "conv-a", 9)
        self.reply = self.mail(
            "m2", "AW: Verrechnung November", "m.gotschall@example.org", "conv-a", 7
        )
        self.other = self.mail("m3", "Belege Dezember", "m.gotschall@example.org", "conv-b", 5)
        self.own = self.mail("m4", "Mein Entwurf", "ca@example.org", "conv-c", 4)
        self.stranger = self.mail("m5", "Newsletter", "news@example.org", "conv-d", 3)

    def mail(self, graph_id, subject, sender, conversation, days_ago, text=""):
        mail = MailMessage.objects.create(
            mailbox=self.mailbox,
            graph_id=graph_id,
            internet_message_id=f"<{graph_id}@example.org>",
            conversation_id=conversation,
            subject=subject,
            sender=sender,
            received_at=self.now - timedelta(days=days_ago),
            status=MailMessage.Status.INGESTED,
        )
        context.index_text(
            str(mail.urn),
            kind="mail",
            title=subject,
            text=text or f"Von: {sender}\nBetreff: {subject}\n\nDie Verrechnung {subject}.",
            embed=False,
        )
        return mail

    def states(self, matter):
        return dict(matter.items.values_list("urn", "state"))


class AttachTests(Base):
    def test_attaching_a_mail_brings_its_thread_and_suggests_the_sender(self):
        matter = matters.create(
            "Verrechnung Gotschall", contexts=["Privat", "privat"], by_user=self.user
        )
        self.assertEqual(matter.contexts, ["privat"])
        matters.attach(matter, str(self.first.urn), by_user=self.user)
        states = self.states(matter)
        self.assertEqual(states[str(self.first.urn)], MatterItem.State.ATTACHED)
        self.assertEqual(states[str(self.reply.urn)], MatterItem.State.ATTACHED)
        self.assertEqual(states[str(self.other.urn)], MatterItem.State.SUGGESTED)
        self.assertNotIn(str(self.stranger.urn), states)
        self.assertEqual(
            MatterItem.objects.get(matter=matter, urn=str(self.reply.urn)).via, "thread"
        )
        entry = AuditEntry.objects.filter(action="orchestration.matter_item_attached").get()
        self.assertEqual(entry.details["thread"], 1)
        self.assertEqual(entry.details["suggested"], 1)

    def test_own_mailbox_is_never_matched_by_sender(self):
        matter = matters.create("Eigenes", by_user=self.user)
        matters.attach(matter, str(self.own.urn), by_user=self.user)
        self.assertEqual(list(self.states(matter)), [str(self.own.urn)])

    def test_suggestion_accept_and_dismiss(self):
        matter = matters.create("Verrechnung Gotschall", by_user=self.user)
        matters.attach(matter, str(self.first.urn), by_user=self.user)
        item = MatterItem.objects.get(matter=matter, urn=str(self.other.urn))
        matters.decide(matter, item.pk, accept=True, by_user=self.user)
        self.assertEqual(self.states(matter)[str(self.other.urn)], MatterItem.State.ATTACHED)
        with self.assertRaises(matters.MatterError):
            matters.decide(matter, item.pk, accept=False, by_user=self.user)

    def test_removed_item_does_not_come_back_by_a_rule(self):
        matter = matters.create("Verrechnung Gotschall", by_user=self.user)
        matters.attach(matter, str(self.first.urn), by_user=self.user)
        item = MatterItem.objects.get(matter=matter, urn=str(self.reply.urn))
        matters.detach(matter, item.pk, by_user=self.user)
        matters.attach(matter, str(self.first.urn), by_user=self.user)
        self.assertEqual(self.states(matter)[str(self.reply.urn)], MatterItem.State.DISMISSED)
        # The person can attach it again on purpose.
        matters.attach(matter, str(self.reply.urn), by_user=self.user)
        self.assertEqual(self.states(matter)[str(self.reply.urn)], MatterItem.State.ATTACHED)

    def test_reference_needs_a_title_and_an_https_link(self):
        matter = matters.create("Verrechnung Gotschall", by_user=self.user)
        with self.assertRaises(matters.MatterError) as no_title:
            matters.attach(matter, "kigis:beleg:R-2026-0042", by_user=self.user)
        self.assertEqual(no_title.exception.reason, "reference_title")
        with self.assertRaises(matters.MatterError) as http:
            matters.attach(
                matter,
                "kigis:beleg:R-2026-0042",
                title="Rechnung",
                url="http://kigis.example.org/b/42",
                by_user=self.user,
            )
        self.assertEqual(http.exception.reason, "url")
        with self.assertRaises(matters.MatterError):
            matters.attach(matter, "kein urn", title="x", by_user=self.user)
        item = matters.attach(
            matter,
            "kigis:beleg:R-2026-0042",
            title="Rechnung R-2026-0042",
            url="https://kigis.example.org/b/42",
            by_user=self.user,
        )
        self.assertEqual((item.kind, item.title), ("reference", "Rechnung R-2026-0042"))
        info = reading.describe(item.urn, title=item.title)
        self.assertFalse(info.known)

    def test_title_is_required(self):
        with self.assertRaises(matters.MatterError):
            matters.create("   ", by_user=self.user)

    def test_status(self):
        matter = matters.create("Verrechnung Gotschall", by_user=self.user)
        matters.set_status(matter, Matter.Status.DONE, by_user=self.user)
        matter.refresh_from_db()
        self.assertIsNotNone(matter.closed_at)
        self.assertFalse(matter.is_open)
        with self.assertRaises(matters.MatterError):
            matters.set_status(matter, "weg", by_user=self.user)


class MailArrivalTests(Base):
    def setUp(self):
        super().setUp()
        self.matter = matters.create("Verrechnung Gotschall", by_user=self.user)
        MatterItem.objects.create(
            matter=self.matter,
            urn=str(self.first.urn),
            kind="mail",
            state=MatterItem.State.ATTACHED,
            via="person",
        )

    def new_mail(self, sender, conversation):
        return self.mail("new", "Neu", sender, conversation, 0)

    def test_same_thread_is_attached(self):
        mail = self.new_mail("m.gotschall@example.org", "conv-a")
        self.assertEqual(matters.mail_arrived(mail), (1, 0))
        self.assertEqual(self.states(self.matter)[str(mail.urn)], MatterItem.State.ATTACHED)

    def test_same_sender_is_only_suggested(self):
        mail = self.new_mail("M.Gotschall@example.org", "conv-x")
        self.assertEqual(matters.mail_arrived(mail), (0, 1))
        self.assertEqual(self.states(self.matter)[str(mail.urn)], MatterItem.State.SUGGESTED)

    def test_unrelated_mail_and_done_matter_stay_out(self):
        self.assertEqual(matters.mail_arrived(self.new_mail("x@example.org", "conv-x")), (0, 0))
        matters.set_status(self.matter, Matter.Status.DONE, by_user=self.user)
        mail = self.mail("new2", "Neu", "m.gotschall@example.org", "conv-a", 0)
        self.assertEqual(matters.mail_arrived(mail), (0, 0))

    def test_dismissed_suggestion_stays_dismissed(self):
        mail = self.new_mail("m.gotschall@example.org", "conv-x")
        matters.mail_arrived(mail)
        item = MatterItem.objects.get(matter=self.matter, urn=str(mail.urn))
        matters.decide(self.matter, item.pk, accept=False, by_user=self.user)
        matters.mail_arrived(mail)
        self.assertEqual(self.states(self.matter)[str(mail.urn)], MatterItem.State.DISMISSED)

    def test_ingest_runs_the_rules(self):
        mail = MailMessage.objects.create(
            mailbox=self.mailbox,
            graph_id="g9",
            conversation_id="conv-a",
            sender="m.gotschall@example.org",
            subject="AW: AW: Verrechnung",
        )
        content = mock.Mock(text="Passt so.", to=["ca@example.org"], cc=[], attachments=[])
        with (
            mock.patch.object(mail_intake.m365, "fetch_message", return_value=content),
            mock.patch.object(mail_intake, "principal", return_value=self.user),
            mock.patch("jeeves.orchestration.service.async_task"),
        ):
            mail_intake.ingest_mail(mail.pk)
        self.assertEqual(self.states(self.matter)[str(mail.urn)], MatterItem.State.ATTACHED)


class ReadingTests(Base):
    def setUp(self):
        super().setUp()
        self.matter = matters.create(
            "Verrechnung Gotschall", notes="Sie hat am Telefon zugestimmt.", by_user=self.user
        )
        matters.attach(self.matter, str(self.first.urn), by_user=self.user)
        context.index_text(
            "outline:document:x", kind="outline", title="Stundensatz", text="85 Euro", embed=False
        )
        matters.attach(self.matter, "outline:document:x", by_user=self.user)

    def test_search_stays_within_the_matter(self):
        hits = reading.search(self.matter, "Verrechnung")
        self.assertEqual({h.source.urn for h in hits}, {str(self.first.urn), str(self.reply.urn)})
        self.assertEqual(context.search("Verrechnung", urns=[]), [])

    def test_prompt_section_holds_items_in_order_and_skips_own_sections(self):
        section = reading.prompt_section(str(self.matter.urn), skip=(str(self.reply.urn),))
        self.assertTrue(section.startswith('<matter title="Verrechnung Gotschall"'))
        self.assertIn("<notes>\nSie hat am Telefon zugestimmt.\n</notes>", section)
        self.assertLess(section.index(str(self.first.urn)), section.index(str(self.reply.urn)))
        self.assertIn("Die Verrechnung Verrechnung November.", section)
        self.assertNotIn("Die Verrechnung AW: Verrechnung November.", section)
        self.assertIn("85 Euro", section)
        self.assertIn('sender="m.gotschall@example.org"', section)

    def test_removed_source_gives_no_text_and_budget_is_kept(self):
        context.remove_from_index("outline:document:x")
        with override_settings(JEEVES_MATTER_PROMPT_MAX_CHARS=40):
            section = reading.prompt_section(str(self.matter.urn))
        self.assertNotIn("85 Euro", section)
        self.assertIn("Aus dem Kontext entfernt", section)
        self.assertIn("Gekürzt", section)

    def test_matters_with(self):
        self.assertEqual(list(reading.matters_with(str(self.first.urn))), [self.matter])
        self.assertEqual(list(reading.matters_with(str(self.stranger.urn))), [])


@mock.patch("jeeves.orchestration.service.async_task")
class SkillTests(Base):
    def setUp(self):
        super().setUp()
        sync_connection_tools(self.conn, on_behalf_of=self.user, client=M365Tools(self.conn))
        self.matter = matters.create("Verrechnung Gotschall", by_user=self.user)
        matters.attach(self.matter, str(self.first.urn), by_user=self.user)

    def test_offered_skills_come_from_declarations(self, _async):
        names = {s.name for s in matters.candidates()}
        self.assertEqual(
            names,
            {"matter-summary", "matter-advice", "matter-reply-draft", "matter-conversation"},
        )
        for name in names:
            self.assertEqual(load(name).category, "C")

    def test_inputs_are_built_by_code(self, _async):
        reply = load("matter-reply-draft")
        inputs = matters.skill_inputs(self.matter, reply, hint="  Zustimmen  ")
        self.assertEqual(inputs["matter_urn"], str(self.matter.urn))
        self.assertEqual(inputs["mail_urn"], str(self.reply.urn))  # the newest mail
        self.assertEqual(inputs["hint"], "Zustimmen")
        chosen = matters.skill_inputs(self.matter, reply, mail_urn=str(self.first.urn))
        self.assertEqual(chosen["mail_urn"], str(self.first.urn))
        with self.assertRaises(matters.MatterError) as foreign:
            matters.skill_inputs(self.matter, reply, mail_urn=str(self.stranger.urn))
        self.assertEqual(foreign.exception.reason, "mail")
        advice = matters.skill_inputs(self.matter, load("matter-advice"))
        self.assertEqual(
            [o["key"] for o in advice["options"]],
            ["summary", "reply", "write", "todo", "waiting", "close", "nothing"],
        )

    def test_reply_needs_a_mail(self, _async):
        empty = matters.create("Leer", by_user=self.user)
        with self.assertRaises(matters.MatterError) as no_mail:
            matters.start_skill(empty, "matter-reply-draft", by_user=self.user)
        self.assertEqual(no_mail.exception.reason, "no_mail")
        self.assertNotIn("reply", matters.advice_options(empty))

    def test_only_matter_skills_and_one_run_at_a_time(self, _async):
        with self.assertRaises(matters.MatterError):
            matters.start_skill(self.matter, "source-advice", by_user=self.user)
        task = matters.start_skill(self.matter, "matter-summary", by_user=self.user)
        self.assertEqual(task.origin_urn, str(self.matter.urn))
        with self.assertRaises(matters.MatterError) as running:
            matters.start_skill(self.matter, "matter-summary", by_user=self.user)
        self.assertEqual(running.exception.reason, "running")

    def run_one(self, name, inputs, answer, task):
        provider = SequenceProvider([answer])
        with override_provider("anthropic", provider):
            run = runner.run_skill(name, inputs, on_behalf_of=self.user, task_urn=str(task.urn))
        Task.objects.filter(pk=task.pk).update(status=Task.Status.DONE)
        return run, provider.requests[0].messages[0].content

    def test_summary_reads_the_matter_and_stays_at_it(self, _async):
        task = matters.start_skill(self.matter, "matter-summary", by_user=self.user)
        run, message = self.run_one(
            "matter-summary",
            task.inputs,
            envelope({"summary": "Es geht um **November**.", "open_points": ["Betrag klären"]}),
            task,
        )
        self.assertEqual(run.status, SkillRun.Status.OK)
        self.assertIn("<matter ", message)
        self.assertIn("Die Verrechnung AW: Verrechnung November.", message)
        self.assertFalse(Proposal.objects.exists())
        results = matters.results(self.matter)
        stand = matters.latest_summary(self.matter, results)
        self.assertEqual(stand["open_points"], ["Betrag klären"])
        self.assertEqual(stand["newer"], 0)
        item = MatterItem.objects.get(matter=self.matter, urn=str(self.other.urn))
        matters.decide(self.matter, item.pk, accept=True, by_user=self.user)
        stand = matters.latest_summary(self.matter, matters.results(self.matter))
        self.assertEqual(stand["newer"], 1)

    def test_advice_keeps_only_offered_options(self, _async):
        task = matters.start_skill(self.matter, "matter-advice", by_user=self.user)
        self.run_one(
            "matter-advice",
            task.inputs,
            envelope(
                {
                    "summary": "Frau G. wartet.",
                    "options": [
                        {"key": "pay", "reason": "erfunden"},
                        {"key": "reply", "reason": "Antwort fällig"},
                        {"key": "reply", "reason": "doppelt"},
                        {"key": "nothing", "reason": "x"},
                    ],
                }
            ),
            task,
        )
        (row,) = matters.results(self.matter)
        self.assertEqual([o["key"] for o in row["options"]], ["reply", "nothing"])

    def test_reply_target_comes_from_the_matters_mail(self, _async):
        task = matters.start_skill(
            self.matter, "matter-reply-draft", mail_urn=str(self.first.urn), by_user=self.user
        )
        run, message = self.run_one(
            "matter-reply-draft",
            task.inputs,
            envelope({"text": "Guten Tag Frau Gotschall, …", "purpose": "Antwort"}),
            task,
        )
        self.assertIn("<mail>", message)
        self.assertIn("(Steht oben in einem eigenen Abschnitt.)", message)
        proposal = Proposal.objects.get()
        self.assertEqual(proposal.category, "C")
        (action,) = proposal.actions
        self.assertEqual(action["tool"], "draft_reply")
        self.assertEqual(action["arguments"]["mail_urn"], str(self.first.urn))
        self.assertEqual(matters.results(self.matter)[0]["proposal"], proposal)

    def test_todo_is_attached(self, _async):
        todo = matters.to_todo(self.matter, by_user=self.user)
        self.assertEqual(self.states(self.matter)[str(todo.urn)], MatterItem.State.ATTACHED)


class LintTests(TestCase):
    def test_matter_skill_must_accept_the_matter(self):
        meta = {
            "label": "X",
            "suggest_for": ["matter"],
            "input_schema": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        }
        problems = []
        from jeeves.skills.definition import lint_offer

        lint_offer(meta, problems)
        self.assertTrue(any("matter_urn" in p for p in problems))
        self.assertTrue(callable(lint))


@mock.patch("jeeves.orchestration.service.async_task")
class PageTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_create_find_attach_and_view(self, _async):
        response = self.client.post(
            reverse("web:matter_create"),
            {"title": "Verrechnung Gotschall", "contexts": "privat, perculasoft", "notes": ""},
        )
        matter = Matter.objects.get()
        self.assertRedirects(response, reverse("web:matter", args=[matter.pk]))
        self.assertEqual(matter.contexts, ["privat", "perculasoft"])
        page = self.client.get(reverse("web:matter", args=[matter.pk]), {"finden": "Belege"})
        self.assertContains(page, "Belege Dezember")
        self.client.post(
            reverse("web:matter_action", args=[matter.pk, "zuordnen"]),
            {"urn": [str(self.other.urn)]},
        )
        page = self.client.get(reverse("web:matter", args=[matter.pk]))
        self.assertContains(page, "Belege Dezember")
        self.assertContains(page, "Stand zusammenfassen")
        self.assertContains(page, "Antwort mit Kontext entwerfen")
        self.assertContains(page, "Zeitleiste")
        listing = self.client.get(reverse("web:matters"))
        self.assertContains(listing, "Verrechnung Gotschall")
        self.assertContains(listing, "1 × Mail")

    def test_source_page_attaches_to_a_new_matter(self, _async):
        source_url = reverse("web:source", args=[str(self.first.urn)])
        self.assertContains(self.client.get(source_url), "Einem Vorgang zuordnen")
        response = self.client.post(
            reverse("web:matter_attach_source"),
            {"urn": str(self.first.urn), "new_title": "Verrechnung Gotschall", "next": source_url},
        )
        matter = Matter.objects.get()
        self.assertRedirects(response, reverse("web:matter", args=[matter.pk]))
        page = self.client.get(source_url)
        self.assertContains(page, reverse("web:matter", args=[matter.pk]))
        other = self.client.get(reverse("web:source", args=[str(self.other.urn)]))
        self.assertContains(other, "Passt vielleicht zu")

    def test_source_page_attach_form_passes_the_csrf_check(self, _async):
        """The panel is included with `only`; the token must be handed through explicitly."""
        import re

        from django.test import Client

        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.user)
        source_url = reverse("web:source", args=[str(self.first.urn)])
        page = browser.get(source_url).content.decode()
        start = page.index(reverse("web:matter_attach_source"))
        form = page[start : page.index("</form>", start)]
        token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', form)
        self.assertIsNotNone(token, "the attach form carries no CSRF token")
        response = browser.post(
            reverse("web:matter_attach_source"),
            {
                "csrfmiddlewaretoken": token.group(1),
                "urn": str(self.first.urn),
                "new_title": "Verrechnung GDS",
                "next": source_url,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Matter.objects.filter(title="Verrechnung GDS").exists())

    def test_actions(self, _async):
        matter = matters.create("Verrechnung Gotschall", by_user=self.user)
        matters.attach(matter, str(self.first.urn), by_user=self.user)
        url = lambda action: reverse("web:matter_action", args=[matter.pk, action])  # noqa: E731
        self.client.post(url("skill"), {"skill": "matter-summary", "hint": "kurz"})
        task = Task.objects.get(name="matter-summary")
        self.assertEqual(task.inputs["hint"], "kurz")
        self.client.post(url("skill"), {"skill": "matter-reply-draft", "mail": str(self.first.urn)})
        self.assertEqual(
            Task.objects.get(name="matter-reply-draft").inputs["mail_urn"], str(self.first.urn)
        )
        self.client.post(url("status"), {"status": "waiting"})
        matter.refresh_from_db()
        self.assertEqual(matter.status, Matter.Status.WAITING)
        self.client.post(
            url("verweis"),
            {"urn": "agira:item:815", "title": "Issue 815", "url": "https://agira.example.org/815"},
        )
        self.assertTrue(matter.items.filter(urn="agira:item:815", kind="reference").exists())
        self.client.post(url("bearbeiten"), {"title": "Gotschall", "notes": "neu", "contexts": ""})
        matter.refresh_from_db()
        self.assertEqual((matter.title, matter.notes), ("Gotschall", "neu"))
        item = matter.items.get(urn=str(self.reply.urn))
        self.client.post(url("entfernen"), {"item": item.pk})
        item.refresh_from_db()
        self.assertEqual(item.state, MatterItem.State.DISMISSED)
        response = self.client.get(reverse("web:matter", args=[matter.pk]), {"q": "November"})
        self.assertContains(response, "Verrechnung November")

    def test_other_users_matter_is_not_found(self, _async):
        stranger = get_user_model().objects.create_user("x", password="pw")
        matter = matters.create("Fremd", by_user=stranger)
        self.assertEqual(self.client.get(reverse("web:matter", args=[matter.pk])).status_code, 404)

    def test_login_required(self, _async):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("web:matters")).status_code, 302)


PROJECTS = [
    {"id": 25, "name": "Jeeves", "status": "Working"},
    {"id": 4, "name": "Agira", "status": "Working"},
]


@mock.patch("jeeves.orchestration.service.async_task")
class FilesAndAgiraTests(Base):
    """Files uploaded on the matter and the matter's Agira project (ADR 0084)."""

    def setUp(self):
        super().setUp()
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.media = override_settings(
            STORAGES={
                "default": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {"location": self.tmp.name},
                },
                "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
            }
        )
        self.media.enable()
        self.matter = matters.create(
            "Verrechnung Gotschall", contexts=["privat"], by_user=self.user
        )
        self.client.force_login(self.user)

    def tearDown(self):
        self.media.disable()
        self.tmp.cleanup()

    def post_files(self, *files):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse("web:matter_action", args=[self.matter.pk, "dateien"]),
                {"files": list(files)},
                follow=True,
            )

    def file(self, name, content=b"Abrechnung November", content_type="text/plain"):
        from django.core.files.uploadedfile import SimpleUploadedFile

        return SimpleUploadedFile(name, content, content_type)

    def test_files_are_stored_indexed_attached_and_announced(self, _async):
        from jeeves.orchestration.models import Event
        from jeeves.orchestration.service import JOB_INDEX_UPLOAD
        from jeeves.storage.models import Upload

        response = self.post_files(self.file("a.txt"), self.file("b.txt", b"Belege Dezember"))
        self.assertContains(response, "Am Vorgang und im Kontext: a.txt, b.txt")
        uploads = list(Upload.objects.order_by("pk"))
        self.assertEqual(len(uploads), 2)
        urns = {str(u.urn) for u in uploads}
        self.assertEqual(
            set(
                self.matter.items.filter(state=MatterItem.State.ATTACHED).values_list(
                    "urn", flat=True
                )
            ),
            urns,
        )
        indexed = [c.args[1] for c in _async.call_args_list if c.args[0] == JOB_INDEX_UPLOAD]
        self.assertEqual(sorted(indexed), sorted(u.pk for u in uploads))
        events = Event.objects.filter(type="upload.received")
        self.assertEqual(events.count(), 2)
        self.assertEqual(events.first().payload["matter"], str(self.matter.urn))
        page = self.client.get(reverse("web:matter", args=[self.matter.pk]))
        self.assertContains(page, "a.txt")
        self.assertContains(page, "Dateien hochladen")

    def test_known_file_is_attached_without_a_second_event(self, _async):
        from jeeves.orchestration.models import Event
        from jeeves.storage import service as storage

        upload, _ = storage.store(self.file("alt.txt"), uploaded_by=self.user)
        response = self.post_files(self.file("alt-kopie.txt"))
        self.assertContains(response, "alt.txt")
        self.assertTrue(self.matter.items.filter(urn=str(upload.urn)).exists())
        self.assertFalse(Event.objects.filter(type="upload.received").exists())

    def test_file_removed_from_context_stays_removed(self, _async):
        from jeeves.context.models import Source
        from jeeves.orchestration.service import JOB_INDEX_UPLOAD
        from jeeves.storage import service as storage

        upload, _ = storage.store(self.file("weg.txt"), uploaded_by=self.user)
        source = context.index_text(
            str(upload.urn), kind="upload", title="weg.txt", text="x", embed=False
        )
        Source.objects.filter(pk=source.pk).update(status=Source.Status.REMOVED)
        response = self.post_files(self.file("weg.txt"))
        self.assertContains(response, "aus dem Kontext entfernt: weg.txt")
        self.assertTrue(self.matter.items.filter(urn=str(upload.urn)).exists())
        self.assertFalse([c for c in _async.call_args_list if c.args[0] == JOB_INDEX_UPLOAD])
        self.assertEqual(Source.objects.get(pk=source.pk).status, Source.Status.REMOVED)

    def test_empty_file_is_refused_others_go_through(self, _async):
        response = self.post_files(self.file("leer.txt", b""), self.file("voll.txt"))
        self.assertContains(response, "leer.txt nicht abgelegt: leer")
        self.assertContains(response, "voll.txt")
        self.assertEqual(self.matter.items.count(), 1)

    def test_no_file_is_a_form_error(self, _async):
        response = self.client.post(reverse("web:matter_action", args=[self.matter.pk, "dateien"]))
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "mindestens eine Datei", status_code=400)

    def test_agira_project_picked_from_the_list(self, _async):
        with mock.patch("jeeves.orchestration.matters.agira_project_list", return_value=PROJECTS):
            picker = self.client.get(reverse("web:matter_agira_projects", args=[self.matter.pk]))
            self.assertContains(picker, "#25 Jeeves")
            self.client.post(
                reverse("web:matter_action", args=[self.matter.pk, "agira"]),
                {"agira_project": "25"},
            )
            self.matter.refresh_from_db()
            self.assertEqual(
                (self.matter.agira_project, self.matter.agira_project_name), (25, "Jeeves")
            )
            self.assertTrue(
                AuditEntry.objects.filter(action="orchestration.matter_agira_project_set").exists()
            )
            response = self.client.post(
                reverse("web:matter_action", args=[self.matter.pk, "agira"]),
                {"agira_project": "99"},
                follow=True,
            )
            self.assertContains(response, "Dieses Agira-Projekt kenne ich nicht.")
            self.matter.refresh_from_db()
            self.assertEqual(self.matter.agira_project, 25)
        page = self.client.get(reverse("web:matter", args=[self.matter.pk]))
        self.assertContains(page, "Agira #25 Jeeves")
        section = reading.prompt_section(str(self.matter.urn))
        self.assertIn('agira_project="#25 Jeeves"', section)
        self.client.post(
            reverse("web:matter_action", args=[self.matter.pk, "agira"]), {"agira_project": ""}
        )
        self.matter.refresh_from_db()
        self.assertIsNone(self.matter.agira_project)

    def test_agira_unavailable_is_said_and_nothing_changes(self, _async):
        reason = "nicht verfügbar (agira/list_projects fehlt oder ist nicht als lesend eingestuft)"
        with mock.patch("jeeves.orchestration.matters.agira_project_list", return_value=reason):
            picker = self.client.get(reverse("web:matter_agira_projects", args=[self.matter.pk]))
            self.assertContains(picker, "nicht verfügbar")
            response = self.client.post(
                reverse("web:matter_action", args=[self.matter.pk, "agira"]),
                {"agira_project": "25"},
                follow=True,
            )
        self.assertContains(response, "nicht erreichbar")
        self.matter.refresh_from_db()
        self.assertIsNone(self.matter.agira_project)

    def test_matter_page_never_calls_agira(self, _async):
        with mock.patch("jeeves.orchestration.matters.agira_project_list") as listing:
            self.client.get(reverse("web:matter", args=[self.matter.pk]))
        listing.assert_not_called()

    def test_project_list_reads_only_valid_entries(self, _async):
        from jeeves.connections.mcp_client import ToolResult
        from jeeves.skills import sources

        result = ToolResult(
            texts=[],
            structured={"result": [{"id": 25, "name": " Jeeves "}, {"id": "x", "name": "kaputt"}]},
            is_error=False,
        )
        with mock.patch.object(sources, "_call", return_value=result):
            self.assertEqual(
                sources.agira_project_list(self.user),
                [{"id": 25, "name": "Jeeves", "status": "", "github_repo": ""}],
            )
