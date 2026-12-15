"""A mail's attachments travel with the mail to every skill (ADR 0092)."""

from __future__ import annotations

from unittest import mock

from django.core.files.base import ContentFile
from django.urls import reverse

from jeeves.agents.tests import SequenceProvider
from jeeves.ai.providers import override_provider
from jeeves.context import service as context
from jeeves.orchestration import service, sources
from jeeves.orchestration.models import Suggestion
from jeeves.orchestration.test_sources import Base, envelope
from jeeves.orchestration.test_vision import pdf
from jeeves.skills import runner
from jeeves.storage.service import store

ADVICE = envelope({"summary": "Ein Beleg.", "options": [{"key": "nothing", "reason": "Ablegen."}]})


class SectionTests(Base):
    def ask(self, skill, inputs):
        provider = SequenceProvider([ADVICE])
        with override_provider("anthropic", provider):
            runner.run_skill(skill, inputs, on_behalf_of=self.user, task_urn="jeeves:task:1")
        return provider.requests[0].messages[0]

    def advice_inputs(self):
        return {
            **sources.skill_inputs(self.mail_source),
            "options": [{"key": "nothing", "label": "Nichts tun"}],
        }

    def scan(self, name="20261215130053_001.pdf", pages=1):
        upload, _new = store(ContentFile(pdf(pages), name=name), uploaded_by=self.user)
        context.index_upload(upload, embed=False)
        return upload

    def test_attachment_text_follows_the_mail_in_its_own_section(self):
        message = self.ask("source-advice", self.advice_inputs())
        text = message.content
        self.assertIn("<mail>", text)
        self.assertIn('<file name="beleg.pdf" from="mail">\nQuittung Porto\n</file>', text)
        self.assertLess(text.index("</mail>"), text.index('from="mail"'))
        self.assertEqual(message.attachments, ())

    def test_removed_attachment_and_one_the_inputs_name_are_left_out(self):
        self.assertEqual(
            runner._mail_attachments(
                {"mail_urn": str(self.mail.urn), "upload_urn": str(self.upload.urn)}
            ),
            [],
        )
        context.remove_from_index(str(self.upload.urn))
        text = self.ask("source-advice", self.advice_inputs()).content
        self.assertNotIn('from="mail"', text)

    def test_scan_without_text_travels_as_pdf(self):
        scan = self.scan()
        self.mail.attachments = [{"urn": str(scan.urn), "name": scan.original_name}]
        self.mail.save()
        message = self.ask("source-advice", self.advice_inputs())
        self.assertEqual(len(message.attachments), 1)
        self.assertEqual(message.attachments[0].media_type, "application/pdf")
        self.assertIn('<file name="20261215130053_001.pdf" from="mail">', message.content)
        self.assertIn("als Bild bzw. PDF beigefügt", message.content)
        # Once vision has read it, the text replaces the file.
        context.index_reading(str(scan.urn), text="Rechnung Stadtwerke 120,00 EUR", description="")
        message = self.ask("source-advice", self.advice_inputs())
        self.assertEqual(message.attachments, ())
        self.assertIn("Rechnung Stadtwerke 120,00 EUR", message.content)

    def test_attachments_are_bounded(self):
        scans = [self.scan(f"scan-{i}.pdf", pages=i + 1) for i in range(3)]
        texts = []
        for i in range(4):
            upload, _new = store(
                ContentFile(f"Text {i}".encode(), name=f"t{i}.txt"), uploaded_by=self.user
            )
            context.index_upload(upload, embed=False)
            texts.append(upload)
        self.mail.attachments = [
            {"urn": str(u.urn), "name": u.original_name} for u in [*scans, *texts]
        ]
        self.mail.save()
        message = self.ask("source-advice", self.advice_inputs())
        self.assertEqual(len(message.attachments), runner.MAIL_ATTACHMENTS_SENT_MAX)
        self.assertEqual(message.content.count('from="mail"'), runner.MAIL_ATTACHMENTS_MAX)
        self.assertIn("(Weitere 2 Anhänge nicht gezeigt.)", message.content)
        self.assertIn("(Kein lesbarer Text im Anhang.)", message.content)


@mock.patch("jeeves.orchestration.service.async_task")
class OfferTests(Base):
    def test_offers_on_a_mail_include_the_upload_skills_for_its_files(self, _async):
        other, _new = store(ContentFile(b"%PDF-1.4 x", name="anderes.pdf"), uploaded_by=self.user)
        service.offer_for_upload(other, by_user=self.user)
        self.assertTrue(Suggestion.objects.filter(source_urn=str(other.urn)).exists())

        sources.offer_skills(self.mail_source, by_user=self.user)
        offered = Suggestion.objects.filter(status=Suggestion.Status.OFFERED)
        mail_names = set(
            offered.filter(source_urn=str(self.mail.urn)).values_list("name", flat=True)
        )
        file_names = set(
            offered.filter(source_urn=str(self.upload.urn)).values_list("name", flat=True)
        )
        self.assertTrue(mail_names)
        self.assertEqual(file_names, {s.name for s in service.upload_candidates()})
        # Offering a mail's files leaves the offers for other uploads open.
        self.assertTrue(offered.filter(source_urn=str(other.urn)).exists())

        self.client.force_login(self.user)
        page = self.client.get(reverse("web:source", args=[str(self.mail.urn)]))
        self.assertContains(page, "für Anhang beleg.pdf")

    def test_removed_attachment_gets_no_offers(self, _async):
        context.remove_from_index(str(self.upload.urn))
        self.assertEqual(sources.attachment_uploads(self.mail_source), [])
