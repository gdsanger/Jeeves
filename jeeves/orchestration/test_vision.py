"""Reading images and scans with vision (ADR 0047)."""

import base64
import io
import json
import tempfile

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase, override_settings
from PIL import Image
from pypdf import PdfWriter

from jeeves.agents.tests import SequenceProvider, TempDefinitions
from jeeves.ai import gateway
from jeeves.ai.models import AiCall, ModelPrice
from jeeves.ai.providers import override_provider
from jeeves.ai.providers.anthropic import AnthropicProvider
from jeeves.ai.providers.base import Attachment, CompletionRequest, Message
from jeeves.audit.models import AuditEntry
from jeeves.context import service as context
from jeeves.context import visual
from jeeves.context.models import Source
from jeeves.orchestration import jobs, service
from jeeves.orchestration.models import Suggestion, Task
from jeeves.orchestration.test_suggestions import offering_skill
from jeeves.orchestration.tests import Jobs
from jeeves.skills.definition import load as load_skill
from jeeves.skills.runner import _attachments, _user_message
from jeeves.skills.tests import write_skill
from jeeves.storage.models import Upload

READ_RESULT = {
    "type": "object",
    "properties": {
        "description": {"type": "string"},
        "text": {"type": "string"},
        "document_type": {"type": "string"},
    },
    "required": ["description", "text", "document_type"],
}
RECEIPT = {
    "description": "Tankbeleg vom 12.12.2026, 48,3 l Super E10, 82,14 EUR.",
    "text": "ARAL Landshut\nSuper E10 48,30 l\nSumme EUR 82,14",
    "document_type": "beleg",
}


def png(width=3000, height=2000, mode="RGBA") -> bytes:
    out = io.BytesIO()
    Image.new(mode, (width, height), (200, 10, 10, 128) if mode == "RGBA" else 0).save(
        out, format="PNG"
    )
    return out.getvalue()


def pdf(pages=1) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def envelope(result, status="ok"):
    return json.dumps(
        {"status": status, "result": result, "confidence": 0.9, "reasoning": "", "title": "Bild"}
    )


class PrepareTests(SimpleTestCase):
    def test_kind_from_type_and_name(self):
        self.assertEqual(visual.kind("image/jpeg"), "image")
        self.assertEqual(visual.kind("application/octet-stream", "IMG_0616.JPEG"), "image")
        self.assertEqual(visual.kind("application/pdf"), "pdf")
        self.assertEqual(visual.kind("text/plain", "a.txt"), "")

    def test_image_is_scaled_down_flattened_and_sent_as_jpeg(self):
        attachment = visual.prepare(png(), "image/png", "screenshot.png")
        self.assertEqual(attachment.media_type, "image/jpeg")
        with Image.open(io.BytesIO(attachment.data)) as image:
            self.assertEqual(max(image.size), 1568)
            self.assertEqual(image.mode, "RGB")

    def test_unreadable_image_raises_with_reason(self):
        with self.assertRaises(visual.VisualError) as caught:
            visual.prepare(b"not an image", "image/heic", "IMG.heic")
        self.assertEqual(caught.exception.reason, "image_unreadable")

    @override_settings(JEEVES_VISION_MAX_PDF_PAGES=2)
    def test_pdf_goes_as_is_up_to_the_page_limit(self):
        data = pdf(2)
        self.assertEqual(
            visual.prepare(data, "application/pdf"), Attachment("application/pdf", data)
        )
        with self.assertRaises(visual.VisualError) as caught:
            visual.prepare(pdf(3), "application/pdf")
        self.assertEqual(caught.exception.reason, "too_many_pages")


class ProviderAndGatewayTests(TestCase):
    def test_anthropic_puts_attachments_before_the_text(self):
        request = CompletionRequest(
            model="claude-sonnet-5-5",
            system="s",
            messages=[
                Message(
                    "user",
                    "Lies das.",
                    attachments=(
                        Attachment("image/jpeg", b"\xff\xd8jpeg"),
                        Attachment("application/pdf", b"%PDF"),
                    ),
                ),
                Message("user", "ohne Anhang"),
            ],
        )
        first, second = AnthropicProvider().build_params(request)["messages"]
        image, document, text = first["content"]
        self.assertEqual(image["type"], "image")
        self.assertEqual(image["source"]["media_type"], "image/jpeg")
        self.assertEqual(base64.b64decode(image["source"]["data"]), b"\xff\xd8jpeg")
        self.assertEqual(document["type"], "document")
        self.assertEqual(text, {"type": "text", "text": "Lies das."})
        self.assertEqual(second, {"role": "user", "content": "ohne Anhang"})

    def test_gateway_refuses_unknown_attachment_types_before_booking(self):
        ModelPrice.objects.create(
            provider="fake",
            model="fake-model",
            valid_from="2026-01-01",
            currency="EUR",
            input_per_mtok=1,
        )
        message = gateway.Message("user", "x", attachments=(Attachment("image/heic", b"x"),))
        with self.assertRaises(gateway.GatewayError) as caught:
            gateway.complete(
                gateway.ModelChoice("fake", "fake-model"), system="", messages=[message]
            )
        self.assertEqual(caught.exception.error_type, "unsupported_attachment")
        self.assertFalse(AiCall.objects.exists())


class ReadImageSkillTests(SimpleTestCase):
    def test_repository_skill_reads_and_never_writes(self):
        skill = load_skill("read-image")
        self.assertEqual((skill.category, skill.vision, skill.actions), ("A", True, ()))


@override_settings(
    JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()],
    JEEVES_VISION_SKILL="reader",
    JEEVES_SUGGESTION_SKILL="",
)
class VisionBase(TempDefinitions):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        storage = override_settings(
            STORAGES={
                "default": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {"location": tmp.name},
                },
                "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
            }
        )
        storage.enable()
        self.addCleanup(storage.disable)
        self.user = get_user_model().objects.create_user("christian")
        ModelPrice.objects.create(
            provider="fake",
            model="fake-model",
            valid_from="2026-01-01",
            currency="EUR",
            input_per_mtok=1,
            output_per_mtok=1,
        )
        write_skill(
            self.root / "skills",
            name="reader",
            meta={
                "category": "A",
                "model": {"provider": "fake", "model": "fake-model"},
                "vision": True,
                "input_schema": {"type": "object"},
                "result_schema": READ_RESULT,
            },
            front={"name": "reader", "description": "Liest Bilder."},
        )

    def upload(self, data, name="IMG_0616.jpeg", content_type="image/jpeg", sha="d"):
        upload = Upload(
            sha256=sha * 64,
            original_name=name,
            content_type=content_type,
            size=len(data),
            uploaded_by=self.user,
        )
        upload.file.save(name, ContentFile(data), save=True)
        return upload

    def index(self, q, upload):
        with self.captureOnCommitCallbacks(execute=True):
            jobs.index_upload(upload.pk)
        return Source.objects.get(urn=str(upload.urn))


class VisionFlowTests(VisionBase):
    def test_photo_is_read_and_indexed_as_text(self):
        upload = self.upload(png(mode="RGB"))
        provider = SequenceProvider([envelope(RECEIPT)])
        with Jobs(self) as q, override_provider("fake", provider):
            source = self.index(q, upload)
            self.assertEqual(source.status, Source.Status.READING)
            task = Task.objects.get(followup=Task.Followup.READ_UPLOAD)
            self.assertEqual(
                (task.name, task.origin, task.origin_urn), ("reader", "event", source.urn)
            )
            q.drain()
        (request,) = provider.requests
        (attachment,) = request.messages[0].attachments
        self.assertEqual(attachment.media_type, "image/jpeg")
        self.assertIn("als Bild bzw. PDF beigefügt", request.messages[0].content)
        source.refresh_from_db()
        self.assertIn(source.status, (Source.Status.INDEXED, Source.Status.KEYWORDS_ONLY))
        self.assertEqual(source.metadata["read_by"], "vision")
        self.assertEqual(source.metadata["document_type"], "beleg")
        text = context.text_for(source.urn)
        self.assertIn("Bildbeschreibung: Tankbeleg", text)
        self.assertIn("Summe EUR 82,14", text)
        self.assertTrue(context.search("Tankbeleg"))
        self.assertTrue(AuditEntry.objects.filter(action="context.upload_read").exists())
        # The same file uploaded again keeps what was read; no second model call.
        with Jobs(self) as q, override_provider("fake", provider):
            self.index(q, upload)
            q.drain()
        self.assertEqual(len(provider.requests), 1)
        self.assertIn("Summe EUR 82,14", context.text_for(source.urn))

    def test_scanned_pdf_is_sent_as_document(self):
        upload = self.upload(pdf(2), name="scan.pdf", content_type="application/pdf")
        provider = SequenceProvider([envelope(RECEIPT)])
        with Jobs(self) as q, override_provider("fake", provider):
            self.index(q, upload)
            q.drain()
        (attachment,) = provider.requests[0].messages[0].attachments
        self.assertEqual(attachment.media_type, "application/pdf")

    def test_unclear_reading_leaves_the_upload_without_text(self):
        upload = self.upload(png(mode="RGB"))
        with (
            Jobs(self) as q,
            override_provider("fake", SequenceProvider([envelope({}, "unclear")])),
        ):
            source = self.index(q, upload)
            q.drain()
        source.refresh_from_db()
        self.assertEqual((source.status, source.error_type), ("empty", "vision_unclear"))

    @override_settings(JEEVES_SUGGESTION_SKILL="ranker")
    def test_a_failed_reading_still_ranks_with_the_file_attached(self):
        offering_skill(self.root / "skills", "ranker", "Sortieren")
        offering_skill(self.root / "skills", "a", "A", suggest_for=["upload"])
        offering_skill(self.root / "skills", "b", "B", suggest_for=["upload"])
        upload = self.upload(png(mode="RGB"))
        with (
            Jobs(self) as q,
            override_provider("fake", SequenceProvider([envelope({}, "unclear")])),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                service.offer_for_upload(upload, by_user=self.user)
            self.index(q, upload)
            q.queue = [j for j in q.queue if j[1] == (Task.objects.get(followup="read_upload").pk,)]
            q.drain(limit=1)
        ranking = Task.objects.get(followup=Task.Followup.RANK_SUGGESTIONS)
        self.assertEqual(ranking.status, Task.Status.QUEUED)
        self.assertEqual(list(service.uploads_being_read(self.user)), [str(upload.urn)])

    def test_unreadable_format_costs_no_model_call(self):
        upload = self.upload(b"heic bytes", name="IMG.heic", content_type="image/heic")
        with Jobs(self) as q:
            source = self.index(q, upload)
        self.assertEqual((source.status, source.error_type), ("empty", "vision_unsupported"))
        self.assertFalse(Task.objects.exists())

    def test_text_files_and_switched_off_vision_queue_nothing(self):
        text = self.upload(b"Rechnung", name="a.txt", content_type="text/plain", sha="e")
        with Jobs(self) as q:
            self.assertNotEqual(self.index(q, text).status, Source.Status.READING)
            with override_settings(JEEVES_VISION_SKILL=""):
                photo = self.index(q, self.upload(png(mode="RGB")))
        self.assertEqual(photo.status, Source.Status.EMPTY)
        self.assertFalse(Task.objects.exists())

    def test_reading_while_paused_is_held(self):
        from jeeves.orchestration.models import Autonomy

        Autonomy.objects.update_or_create(pk=1, defaults={"paused": True})
        upload = self.upload(png(mode="RGB"))
        with Jobs(self) as q:
            self.index(q, upload)
        self.assertEqual(Task.objects.get().status, Task.Status.HELD)

    def test_other_skills_see_the_image_until_its_text_exists(self):
        offering_skill(self.root / "skills", "to-kigis", "Als Beleg nach KiGis")
        skill = load_skill("to-kigis")
        upload = self.upload(png(mode="RGB"))
        inputs = {"upload_urn": str(upload.urn), "filename": upload.original_name}
        (attachment,) = _attachments(skill, inputs)
        self.assertEqual(attachment.media_type, "image/jpeg")
        with Jobs(self) as q, override_provider("fake", SequenceProvider([envelope(RECEIPT)])):
            self.index(q, upload)
            q.drain()
        self.assertEqual(_attachments(skill, inputs), ())
        message = _user_message(inputs)
        self.assertIn("Summe EUR 82,14", message)
        self.assertNotIn("beigefügt", message)
        self.assertEqual(len(_attachments(load_skill("reader"), inputs)), 1)

    @override_settings(JEEVES_SUGGESTION_SKILL="ranker")
    def test_offers_are_ranked_once_the_image_is_read_not_before(self):
        offering_skill(self.root / "skills", "ranker", "Sortieren")
        offering_skill(self.root / "skills", "a", "A", suggest_for=["upload"])
        offering_skill(self.root / "skills", "b", "B", suggest_for=["upload"])
        upload = self.upload(png(mode="RGB"))
        provider = SequenceProvider([envelope(RECEIPT)])
        reranks = Task.objects.filter(followup=Task.Followup.RANK_SUGGESTIONS)
        with Jobs(self) as q, override_provider("fake", provider):
            with self.captureOnCommitCallbacks(execute=True):
                service.offer_for_upload(upload, by_user=self.user)
            self.index(q, upload)
            # ADR 0094: no ranking on a file name; the dock says it is looking.
            self.assertEqual(reranks.count(), 0)
            self.assertEqual(list(service.uploads_being_read(self.user)), [str(upload.urn)])
            self.assertEqual(service.offered_suggestions(self.user), [])
            q.queue = [j for j in q.queue if j[1] == (Task.objects.get(followup="read_upload").pk,)]
            q.drain(limit=1)
        self.assertEqual(reranks.count(), 1)
        latest = reranks.order_by("-pk").first()
        self.assertEqual({c["skill"] for c in latest.inputs["candidates"]}, {"a", "b"})
        self.assertNotIn("instruction", latest.inputs)
        self.assertEqual(Suggestion.objects.filter(status="offered").count(), 2)
