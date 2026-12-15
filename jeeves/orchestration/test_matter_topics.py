"""New mails suggested to matters by topic, and the dashboard card "Vorgänge" (ADR 0076)."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from jeeves.ai.models import ModelPrice
from jeeves.ai.providers import override_provider
from jeeves.ai.providers.base import ProviderError
from jeeves.audit.models import AuditEntry
from jeeves.connections.models import MailMessage
from jeeves.context import service as context
from jeeves.context.models import Matter, MatterItem, Source
from jeeves.orchestration import jobs, matters, service
from jeeves.orchestration.schedules import SYSTEM
from jeeves.orchestration.test_matters import Base
from jeeves.storage.models import Upload


class TopicProvider:
    """Embeds by word buckets, so texts about the same topic land close together."""

    name = "embeddings"
    WORDS = ("verrechnung", "gotschall", "urlaub", "server", "versicherung", "von", "betreff")

    def __init__(self, error=None):
        self.error = error
        self.calls = 0

    def embed(self, *, model, texts):
        from jeeves.ai.providers.base import Embeddings, Usage

        self.calls += 1
        if self.error:
            raise self.error
        vectors = []
        for text in texts:
            low = text.lower()
            vec = [float(low.count(w)) for w in self.WORDS]
            vectors.append(vec + [0.01] * (1024 - len(vec)))
        return Embeddings(vectors=vectors, usage=Usage(input_tokens=10), model=model)

    def complete(self, request):
        raise ProviderError("no", error_type="unsupported")


@override_settings(JEEVES_MATTER_TOPIC_DELAY_MINUTES=0)
class TopicBase(Base):
    def setUp(self):
        super().setUp()
        ModelPrice.objects.create(
            provider="embeddings",
            model=settings.JEEVES_EMBEDDINGS_MODEL,
            valid_from="2026-01-01",
            currency="EUR",
            input_per_mtok=0,
            output_per_mtok=0,
        )
        self.matter = matters.create("Verrechnung Gotschall", by_user=self.user)
        self.holiday = matters.create("Urlaub Sommer", by_user=self.user)
        for matter, mail in ((self.matter, self.first), (self.holiday, self.stranger)):
            MatterItem.objects.create(
                matter=matter,
                urn=str(mail.urn),
                kind="mail",
                state=MatterItem.State.ATTACHED,
                via="person",
            )
        context.index_text(
            str(self.stranger.urn),
            kind="mail",
            title="Newsletter",
            text="Von: news@example.org\nBetreff: Urlaub\n\nUrlaub am Meer, Urlaub im Sommer.",
            embed=False,
        )
        # Every existing mail counts as checked; only the new mails of a test are compared.
        MailMessage.objects.update(topic_checked_at=self.now)

    def new_mail(self, graph_id, subject, body, *, sender="kunde@example.org", conversation=""):
        text = f"Von: {sender}\nAn: ca@example.org\nBetreff: {subject}\n\n{body}"
        return self.mail(graph_id, subject, sender, conversation or f"conv-{graph_id}", 0, text)

    def run_check(self, provider=None):
        provider = provider or TopicProvider()
        with override_provider("embeddings", provider):
            context.reindex_pending(budget_seconds=60)
            return matters.check_topics(budget_seconds=60)

    def item(self, matter, mail):
        return MatterItem.objects.filter(matter=matter, urn=str(mail.urn)).first()


@override_settings(JEEVES_MATTER_TOPIC_DELAY_MINUTES=0)
class TopicTests(TopicBase):
    def test_similar_mail_is_suggested_with_its_similarity_never_attached(self):
        mail = self.new_mail("t1", "Frage zur Verrechnung", "Die Verrechnung Gotschall passt so.")
        self.assertEqual(self.run_check(), 1)
        item = self.item(self.matter, mail)
        self.assertEqual((item.state, item.via), (MatterItem.State.SUGGESTED, "topic"))
        self.assertGreaterEqual(item.similarity, settings.JEEVES_MATTER_TOPIC_MIN_SIMILARITY)
        self.assertIsNone(self.item(self.holiday, mail))
        mail.refresh_from_db()
        self.assertIsNotNone(mail.topic_checked_at)
        entry = AuditEntry.objects.filter(action="orchestration.matter_item_suggested").last()
        self.assertEqual(entry.details["via"], "topic")

    def test_unrelated_mail_and_done_matter_get_nothing(self):
        unrelated = self.new_mail("t2", "Server", "Der Server ist neu gestartet.")
        matters.set_status(self.holiday, Matter.Status.DONE, by_user=self.user)
        holiday = self.new_mail("t3", "Urlaub", "Urlaub im Sommer am Meer.")
        self.assertEqual(self.run_check(), 0)
        self.assertFalse(MatterItem.objects.filter(urn=str(unrelated.urn)).exists())
        self.assertFalse(MatterItem.objects.filter(urn=str(holiday.urn)).exists())

    def test_header_lines_alone_do_not_make_mails_alike(self):
        mail = self.new_mail("t4", "Server", "Von Betreff Von Betreff Server")
        self.assertEqual(self.run_check(), 0)
        self.assertFalse(MatterItem.objects.filter(urn=str(mail.urn)).exists())

    def test_mail_of_a_known_thread_is_left_to_the_thread_rule(self):
        mail = self.new_mail(
            "t5", "AW: Verrechnung", "Verrechnung Gotschall", conversation="conv-a"
        )
        self.assertEqual(matters.mail_arrived(mail), (1, 0))
        self.assertEqual(self.run_check(), 0)
        self.assertEqual(self.item(self.matter, mail).via, "thread")

    def test_dismissed_topic_suggestion_never_comes_back(self):
        mail = self.new_mail("t6", "Verrechnung", "Verrechnung Gotschall, bitte prüfen.")
        self.run_check()
        matters.decide(
            self.matter, self.item(self.matter, mail).pk, accept=False, by_user=self.user
        )
        MailMessage.objects.filter(pk=mail.pk).update(topic_checked_at=None)
        self.assertEqual(self.run_check(), 0)
        self.assertEqual(self.item(self.matter, mail).state, MatterItem.State.DISMISSED)

    def test_accepting_attaches(self):
        mail = self.new_mail("t7", "Verrechnung", "Verrechnung Gotschall, bitte prüfen.")
        self.run_check()
        matters.decide(self.matter, self.item(self.matter, mail).pk, accept=True, by_user=self.user)
        self.assertEqual(self.item(self.matter, mail).state, MatterItem.State.ATTACHED)

    def test_host_down_leaves_the_mail_for_the_next_run(self):
        mail = self.new_mail("t8", "Verrechnung", "Verrechnung Gotschall")
        with override_provider("embeddings", TopicProvider()):
            context.reindex_pending(budget_seconds=60)
        down = TopicProvider(ProviderError("down", error_type="connection"))
        with override_provider("embeddings", down):
            self.assertEqual(matters.check_topics(budget_seconds=60), 0)
        mail.refresh_from_db()
        self.assertIsNone(mail.topic_checked_at)
        self.assertEqual(self.run_check(), 1)

    def test_hidden_mail_old_mail_and_fresh_mail_are_not_compared(self):
        hidden = self.new_mail("t9", "Verrechnung", "Verrechnung Gotschall")
        old = self.new_mail("t10", "Verrechnung", "Verrechnung Gotschall")
        MailMessage.objects.filter(pk=old.pk).update(
            received_at=self.now - timedelta(days=settings.JEEVES_MATTER_TOPIC_DAYS + 1)
        )
        with override_provider("embeddings", TopicProvider()):
            context.reindex_pending(budget_seconds=60)
        context.exclude(str(hidden.urn), reason=Source.Exclusion.values[0])
        with override_settings(JEEVES_MATTER_TOPIC_DELAY_MINUTES=60):
            self.assertEqual(self.run_check(), 0)
            hidden.refresh_from_db()
            self.assertIsNone(hidden.topic_checked_at)  # too fresh: the triage goes first
        self.assertEqual(self.run_check(), 0)
        self.assertFalse(MatterItem.objects.filter(urn__in=[str(hidden.urn), str(old.urn)]))
        old.refresh_from_db()
        self.assertIsNone(old.topic_checked_at)

    @override_settings(JEEVES_MATTER_TOPIC_SUGGESTIONS=1, JEEVES_MATTER_TOPIC_MIN_SIMILARITY=0.1)
    def test_only_the_closest_matters_get_it(self):
        mail = self.new_mail("t11", "Verrechnung", "Verrechnung Gotschall und Urlaub")
        self.assertEqual(self.run_check(), 1)
        self.assertIsNotNone(self.item(self.matter, mail))
        self.assertIsNone(self.item(self.holiday, mail))

    def test_budget_and_http_timeout_stay_below_the_cluster_timeout(self):
        self.assertLess(
            settings.JEEVES_MATTER_TOPIC_BUDGET_SECONDS + settings.JEEVES_EMBEDDINGS_HTTP_TIMEOUT,
            settings.Q_CLUSTER["timeout"],
        )
        self.assertEqual(
            SYSTEM["jeeves:matter-topics"]["func"], "jeeves.orchestration.jobs.matter_topics"
        )


@override_settings(JEEVES_MATTER_TOPIC_DELAY_MINUTES=0)
@mock.patch("jeeves.orchestration.service.async_task")
class BoardTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.matter = matters.create("Verrechnung Gotschall", by_user=self.user)
        self.suggestion = MatterItem.objects.create(
            matter=self.matter,
            urn=str(self.other.urn),
            kind="mail",
            state=MatterItem.State.SUGGESTED,
            via="topic",
            similarity=0.72,
        )
        self.threaded = MatterItem.objects.create(
            matter=self.matter,
            urn=str(self.reply.urn),
            kind="mail",
            state=MatterItem.State.ATTACHED,
            via="thread",
        )

    def test_board_lists_suggestions_and_thread_attachments(self, _async):
        board = matters.board(self.user)
        self.assertEqual([r["item"] for r in board["suggested"]], [self.suggestion])
        self.assertEqual(
            board["suggested"][0]["percent"], context.relevance(0.72, keyword=False, exact=False)
        )
        self.assertEqual([r["item"] for r in board["attached"]], [self.threaded])
        MatterItem.objects.filter(pk=self.threaded.pk).update(
            added_at=timezone.now() - timedelta(days=settings.JEEVES_MATTER_BOARD_DAYS + 1)
        )
        self.assertEqual(matters.board(self.user)["attached"], [])

    def test_hidden_mail_and_done_matter_leave_the_board(self, _async):
        context.exclude(str(self.other.urn), reason=Source.Exclusion.values[0])
        self.assertEqual(matters.board(self.user)["suggested"], [])
        matters.set_status(self.matter, Matter.Status.DONE, by_user=self.user)
        self.assertEqual(matters.board(self.user)["attached"], [])

    def test_dashboard_card_decides_with_one_click_and_stays_home(self, _async):
        home = self.client.get(reverse("web:home"))
        self.assertContains(home, "Belege Dezember")
        self.assertContains(home, "Ähnliches Thema")
        self.assertContains(home, "AW: Verrechnung November")
        response = self.client.post(
            reverse("web:matter_action", args=[self.matter.pk, "annehmen"]),
            {"item": self.suggestion.pk, "next": "home"},
        )
        self.assertRedirects(response, reverse("web:home"))
        self.suggestion.refresh_from_db()
        self.assertEqual(self.suggestion.state, MatterItem.State.ATTACHED)
        live = self.client.get(reverse("web:live_matters"))
        self.assertNotContains(live, "Belege Dezember")
        self.assertContains(live, "AW: Verrechnung November")

    def test_source_panel_shows_the_similarity(self, _async):
        page = self.client.get(reverse("web:source", args=[str(self.other.urn)]))
        self.assertContains(page, "Verrechnung Gotschall")
        self.assertContains(page, "% ähnlich")


@override_settings(JEEVES_SUGGESTION_SKILL="")
class UploadTopicTests(TopicBase):
    """ADR 0094: a file uploaded through the dock is compared with the open matters once it is
    read, like a new mail, and offered in the dock next to the skills."""

    def upload(self, name, text, *, offer=True):
        upload = Upload.objects.create(
            file=f"uploads/{name}",
            sha256=(name * 64)[:64],
            original_name=name,
            content_type="text/plain",
            size=len(text),
            uploaded_by=self.user,
        )
        context.index_text(str(upload.urn), kind="upload", title=name, text=text, embed=False)
        if offer:
            service.offer_for_upload(upload, by_user=self.user)
        return upload

    def look(self, upload):
        with override_provider("embeddings", TopicProvider()):
            context.reindex_pending(budget_seconds=60)
            jobs.looked_at(upload)

    def test_read_upload_is_suggested_to_its_matter_never_attached(self):
        upload = self.upload("20260829123823_001.pdf", "Verrechnung Gotschall, Stand November.")
        self.look(upload)
        item = MatterItem.objects.get(urn=str(upload.urn))
        self.assertEqual((item.matter, item.state, item.via), (self.matter, "suggested", "topic"))
        self.assertEqual([i.pk for i in matters.upload_suggestions([str(upload.urn)])], [item.pk])

    def test_unrelated_upload_and_upload_without_offer_get_nothing(self):
        self.look(self.upload("server.txt", "Der Server ist neu gestartet."))
        quiet = self.upload("anhang.txt", "Verrechnung Gotschall", offer=False)
        self.look(quiet)
        self.assertFalse(MatterItem.objects.filter(urn__startswith="jeeves:upload:").exists())

    def test_dock_offers_the_matter_and_one_click_attaches(self):
        self.client.force_login(self.user)
        upload = self.upload("scan.pdf", "Verrechnung Gotschall, bitte prüfen.")
        self.look(upload)
        live = self.client.get(reverse("web:live_assist"))
        self.assertContains(live, "Zum Vorgang „Verrechnung Gotschall“")
        self.assertContains(live, "Nur ablegen")
        item = MatterItem.objects.get(urn=str(upload.urn))
        response = self.client.post(
            reverse("web:matter_action", args=[self.matter.pk, "annehmen"]),
            {"item": item.pk, "next": "home"},
        )
        self.assertRedirects(response, reverse("web:home"))
        item.refresh_from_db()
        self.assertEqual(item.state, MatterItem.State.ATTACHED)
