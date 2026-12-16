"""The "Info" list: mails sorted as information, to tick off or follow up (ADR 0062)."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from jeeves.approvals.models import Proposal
from jeeves.audit.models import AuditEntry
from jeeves.connections.models import Connection, Mailbox, MailMessage
from jeeves.memory.models import Fact
from jeeves.orchestration import dashboard, info
from jeeves.orchestration.models import InfoAcknowledgement, Task, Todo
from jeeves.skills.definition import load
from jeeves.skills.models import SkillRun

KEY = Fernet.generate_key().decode()

EHEIM = {
    "kind": "info",
    "invoice_attachment_urn": "",
    "product": "",
    "contexts": ["privat"],
    "urgent": False,
    "summary": "Der EHEIM-Filter meldet Luft in der Pumpenkammer.",
    "suggested_step": "Keine Aktion nötig.",
    "action_hint": "Filter entlüften, die Pumpe meldet Luft in der Pumpenkammer.",
}


@override_settings(JEEVES_ENCRYPTION_KEYS=[KEY])
class InfoTestCase(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        patcher = mock.patch("jeeves.orchestration.service.async_task")
        patcher.start()
        self.addCleanup(patcher.stop)
        conn = Connection.objects.create(
            name="M365", slug="m365ca", kind=Connection.Kind.M365, config={}
        )
        self.mailbox = Mailbox.objects.create(
            connection=conn, address="ca@example.org", contexts=["privat"]
        )
        self.mail = self.make_mail("Luft in der Pumpenkammer", "noreply@eheim.example")
        self.triage = self.make_triage(self.mail, EHEIM)
        self.mark = self.make_mark(self.mail)

    def make_mail(self, subject, sender, minutes_ago=5):
        return MailMessage.objects.create(
            mailbox=self.mailbox,
            graph_id=subject,
            subject=subject,
            sender=sender,
            received_at=timezone.now() - timedelta(minutes=minutes_ago),
            status=MailMessage.Status.INGESTED,
        )

    def make_triage(self, mail, result, user=None):
        return SkillRun.objects.create(
            skill="triage-mail",
            status=SkillRun.Status.OK,
            inputs={"mail_urn": str(mail.urn)},
            result=result,
            contexts=["privat"],
            on_behalf_of=user or self.user,
        )

    def make_mark(self, mail):
        run = SkillRun.objects.create(
            skill="mark-mail",
            status=SkillRun.Status.OK,
            inputs={"mail_urn": str(mail.urn), "kind": "info", "proposed": False},
            on_behalf_of=self.user,
        )
        return Proposal.objects.create(
            skill="mark-mail",
            run_urn=str(run.urn),
            category="A",
            status=Proposal.Status.EXECUTED,
            title="EHEIM-Filter meldet Luft",
            fingerprint="f",
            contexts=["privat"],
            on_behalf_of=self.user,
        )

    def item(self, mail=None):
        return info.get(self.user, (mail or self.mail).pk)


class InfoListTests(InfoTestCase):
    def test_an_info_mail_is_listed_with_its_hint(self):
        items = info.open_items(self.user)
        self.assertEqual([i.mail for i in items], [self.mail])
        self.assertEqual(items[0].hint, EHEIM["action_hint"])
        self.assertEqual(items[0].proposal, self.mark)

    def test_other_kinds_are_not_info(self):
        other = self.make_mail("Rechnung 42", "billing@example.org")
        self.make_triage(other, {**EHEIM, "kind": "invoice", "action_hint": ""})
        self.assertEqual([i.mail for i in info.open_items(self.user)], [self.mail])

    def test_the_latest_triage_decides(self):
        self.make_triage(self.mail, {**EHEIM, "kind": "issue", "action_hint": ""})
        self.assertEqual(info.open_items(self.user), [])

    def test_a_request_is_listed_with_its_suggested_step_as_hint(self):
        # ADR 0069: the butler hands requests to no KiGis task; they wait here for a todo.
        request = self.make_mail("Verrechnungen", "fibu@example.org", minutes_ago=1)
        self.make_triage(
            request,
            {
                **EHEIM,
                "kind": "support",
                "suggested_step": "Beträge prüfen und antworten.",
                "action_hint": "",
            },
        )
        items = {i.mail: i for i in info.open_items(self.user)}
        self.assertEqual(items[request].kind, "support")
        self.assertEqual(items[request].hint, "Beträge prüfen und antworten.")
        self.assertEqual(items[self.mail].kind, "info")

    def test_a_request_is_tagged_and_offers_a_todo(self):
        request = self.make_mail("Verrechnungen", "fibu@example.org", minutes_ago=1)
        self.make_triage(
            request,
            {**EHEIM, "kind": "support", "suggested_step": "Beträge prüfen.", "action_hint": ""},
        )
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:info"))
        self.assertContains(page, "Anfrage")
        self.assertContains(page, reverse("web:info_action", args=[request.pk, "aufgabe"]))
        self.assertContains(page, "Zu Vorgang")

    def test_the_detail_page_offers_a_matter(self):
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:info_detail", args=[self.mail.pk]))
        self.assertContains(page, 'id="vorgang"')
        self.assertContains(page, reverse("web:matter_attach_source"))
        self.assertContains(page, str(self.mail.urn))

    def test_runs_without_a_hint_still_count_and_come_after_hints(self):
        plain = self.make_mail("Versandbestätigung", "shop@example.org", minutes_ago=1)
        result = {k: v for k, v in EHEIM.items() if k != "action_hint"}
        self.make_triage(plain, result)
        items = info.open_items(self.user)
        self.assertEqual([i.mail for i in items], [self.mail, plain])
        self.assertEqual(items[1].hint, "")

    def test_old_mails_and_other_users_are_left_out(self):
        SkillRun.objects.filter(pk=self.triage.pk).update(
            started_at=timezone.now() - timedelta(days=30)
        )
        self.assertEqual(info.open_items(self.user), [])
        stranger = get_user_model().objects.create_user("fremd")
        self.make_triage(self.mail, EHEIM, user=stranger)
        self.assertEqual(info.open_items(self.user), [])
        self.assertIsNone(info.get(self.user, 99999))

    def test_a_mail_corrected_another_way_drops_out(self):
        Task.objects.create(
            kind=Task.Kind.SKILL,
            name="mail-to-agira-issue",
            origin=Task.Origin.USER,
            origin_urn=str(self.mail.urn),
            status=Task.Status.QUEUED,
            on_behalf_of=self.user,
        )
        self.assertEqual(info.open_items(self.user), [])

    def test_the_triage_declares_the_hint(self):
        skill = load("triage-mail")
        self.assertIn("action_hint", skill.result_schema["properties"])
        self.assertIn("action_hint", skill.result_schema["required"])


class InfoIsNeverNeedsYouAndNeverATodoByItselfContract(InfoTestCase):
    """ADR 0062: info is a list to look over; a hint never becomes a todo without a click."""

    def test_info_never_counts_towards_needs_you(self):
        self.assertEqual(dashboard.core(self.user)["needs"], 0)
        self.assertEqual(info.board(self.user)["count"], 1)

    def test_listing_creates_no_todo(self):
        info.open_items(self.user)
        info.board(self.user)
        self.assertFalse(Todo.objects.exists())


class AcknowledgeTests(InfoTestCase):
    def test_taking_note_removes_it_once_and_is_audited(self):
        item = self.item()
        info.acknowledge(item, by_user=self.user)
        info.acknowledge(item, by_user=self.user)
        self.assertEqual(info.open_items(self.user), [])
        self.assertEqual(InfoAcknowledgement.objects.count(), 1)
        entries = AuditEntry.objects.filter(action="orchestration.info_acknowledged")
        self.assertEqual(entries.count(), 1)
        self.assertEqual(entries.get().object_urn, str(self.mail.urn))
        self.assertEqual([i.mail for i in info.recently_acknowledged(self.user)], [self.mail])

    def test_reopen_puts_it_back(self):
        item = self.item()
        info.acknowledge(item, by_user=self.user)
        info.reopen(item, by_user=self.user)
        self.assertEqual(len(info.open_items(self.user)), 1)
        self.assertTrue(AuditEntry.objects.filter(action="orchestration.info_reopened").exists())

    def test_all_at_once(self):
        self.make_triage(self.make_mail("Zweite", "a@example.org"), EHEIM)
        self.assertEqual(info.acknowledge_all(self.user), 2)
        self.assertEqual(info.open_items(self.user), [])

    def test_a_todo_from_the_hint_takes_note_of_the_mail(self):
        item = self.item()
        text = info.todo_text(item)
        self.assertTrue(text.startswith(EHEIM["action_hint"]))
        self.assertIn(str(self.mail.urn), text)
        todo = info.create_todo(item, text, by_user=self.user)
        self.assertEqual(todo.text, text)
        ack = InfoAcknowledgement.objects.get()
        self.assertEqual(ack.outcome, InfoAcknowledgement.Outcome.TODO)
        self.assertEqual(ack.follow_up_urn, str(todo.urn))
        self.assertEqual(info.open_items(self.user), [])

    def test_a_follow_up_after_seen_refines_the_acknowledgement(self):
        item = self.item()
        info.acknowledge(item, by_user=self.user)
        info.create_todo(item, "Filter entlüften", by_user=self.user)
        self.assertEqual(InfoAcknowledgement.objects.get().outcome, "todo")

    def test_another_skill_runs_through_reclassify(self):
        item = self.item()
        self.assertIn("mail:mail-to-agira-issue", [o.key for o in item.options])
        outcome = info.follow_up(item, "mail:mail-to-agira-issue", by_user=self.user)
        self.assertEqual(outcome.task.name, "mail-to-agira-issue")
        self.assertEqual(outcome.task.origin_urn, str(self.mail.urn))
        # The Outlook label is corrected as for every reclassification.
        self.assertEqual(outcome.marked.name, "mark-mail")
        ack = InfoAcknowledgement.objects.get()
        self.assertEqual(ack.outcome, InfoAcknowledgement.Outcome.RECLASSIFIED)
        self.assertEqual(ack.follow_up_urn, str(outcome.task.urn))

    def test_without_a_proposal_only_todo_and_seen_are_offered(self):
        Proposal.objects.all().delete()
        item = self.item()
        self.assertEqual(item.options, [])
        with self.assertRaises(info.OfferError):
            info.follow_up(item, "mail:mail-to-agira-issue", by_user=self.user)


class InfoPageTests(InfoTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def post(self, action, **data):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("web:info_action", args=[self.mail.pk, action]), data)

    def test_dashboard_card_and_pages(self):
        home = self.client.get(reverse("web:home"))
        self.assertContains(home, 'id="info"')
        self.assertContains(home, "Luft in der Pumpenkammer")
        self.assertContains(home, "Aufgabe anlegen?")
        self.assertContains(self.client.get(reverse("web:live_info")), "Möglicher Handlungsbedarf")
        self.assertContains(self.client.get(reverse("web:info")), "Alle zur Kenntnis genommen")
        detail = self.client.get(reverse("web:info_detail", args=[self.mail.pk]))
        self.assertContains(detail, "Als Issue nach Agira")
        self.assertContains(detail, EHEIM["action_hint"])

    def test_seen_from_home(self):
        response = self.post("gesehen", next="home")
        self.assertRedirects(response, reverse("web:home"))
        self.assertNotContains(self.client.get(reverse("web:home")), "Aufgabe anlegen?")

    def htmx_post(self, action, mail=None, **data):
        url = reverse("web:info_action", args=[(mail or self.mail).pk, action])
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(url, data, headers={"HX-Request": "true"})

    def test_the_tick_is_an_htmx_swap_with_a_plain_fallback(self):
        for page, target in (
            ("web:home", 'hx-target="#info"'),
            ("web:info", 'hx-target="#info-list"'),
        ):
            self.assertContains(self.client.get(reverse(page)), target)

    def test_seen_by_htmx_on_home_swaps_the_card_without_redirect(self):
        other = self.make_mail("Danke für die Lieferung", "kunde@example.org")
        self.make_triage(other, {**EHEIM, "summary": "Ein Kunde bedankt sich.", "action_hint": ""})
        response = self.htmx_post("gesehen", next="home")
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "web/_info.html")
        self.assertNotContains(response, "Luft in der Pumpenkammer")
        self.assertContains(response, "Danke für die Lieferung")
        self.assertContains(response, 'id="info"')
        self.assertIsNotNone(self.item().acknowledgement)

    def test_seen_and_back_by_htmx_on_the_list_swap_the_list(self):
        response = self.htmx_post("gesehen", next="list")
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "web/_info_list.html")
        self.assertContains(response, 'id="info-list"')
        self.assertContains(response, "Zuletzt zur Kenntnis genommen")
        self.assertNotContains(response, "Aufgabe anlegen?")
        response = self.htmx_post("zurueck", next="list")
        self.assertContains(response, "Aufgabe anlegen?")
        # No flash message is left behind for the next full page load.
        page = self.client.get(reverse("web:info"))
        self.assertEqual(list(get_messages(page.wsgi_request)), [])

    def test_todo_with_the_edited_text(self):
        response = self.post("aufgabe", text="EHEIM entlüften", next="list")
        self.assertRedirects(response, reverse("web:info"))
        self.assertEqual(Todo.objects.get().text, "EHEIM entlüften")

    def test_reclassify_with_a_fact(self):
        self.post(
            "umordnen",
            option="mail:mail-to-kigis-task",
            learn="1",
            remember=info.suggested_fact(self.item()),
        )
        self.assertTrue(Task.objects.filter(name="mail-to-kigis-task").exists())
        self.assertTrue(Fact.objects.filter(status=Fact.Status.CONFIRMED).exists())

    def test_unknown_action_and_foreign_mail(self):
        self.assertEqual(self.post("loeschen").status_code, 404)
        other = self.make_mail("Fremd", "x@example.org")
        response = self.client.post(reverse("web:info_action", args=[other.pk, "gesehen"]))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            self.client.get(reverse("web:info_action", args=[self.mail.pk, "gesehen"])).status_code,
            405,
        )
