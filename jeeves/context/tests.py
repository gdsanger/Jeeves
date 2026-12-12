import tempfile
from io import BytesIO

from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase, override_settings
from pypdf import PdfWriter

from jeeves.ai.models import AiCall, ModelPrice
from jeeves.ai.providers import override_provider
from jeeves.ai.providers.base import ProviderError
from jeeves.context import service
from jeeves.context.chunking import MAX_CHARS, chunk_text
from jeeves.context.extraction import ExtractionError, extract
from jeeves.context.models import Chunk, Source


class VectorProvider:
    """Embeds by keyword buckets so similar words land close together."""

    name = "embeddings"
    WORDS = ("rechnung", "hetzner", "urlaub", "auto", "versicherung")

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
            vec = [float(low.count(w)) for w in self.WORDS] + [0.01] * (1024 - len(self.WORDS))
            vectors.append(vec)
        return Embeddings(vectors=vectors, usage=Usage(input_tokens=10), model=model)

    def complete(self, request):
        raise ProviderError("no", error_type="unsupported")


class ChunkingTests(SimpleTestCase):
    def test_short_text_is_one_chunk(self):
        self.assertEqual(chunk_text("Hallo Welt."), ["Hallo Welt."])

    def test_long_text_splits_with_overlap_and_bounded_size(self):
        text = "\n\n".join(f"Absatz {i}. " + "Wort " * 120 for i in range(12))
        chunks = chunk_text(text)
        self.assertGreater(len(chunks), 3)
        self.assertTrue(all(len(c) <= MAX_CHARS + 300 for c in chunks))
        self.assertIn("Absatz 11.", chunks[-1])

    def test_table_rows_stay_together(self):
        table = "\n".join(f"| Wert {i} | {i} € |" for i in range(5))
        chunks = chunk_text("Einleitung.\n\n" + table + "\n\nSchluss.")
        self.assertTrue(any(table in c for c in chunks))

    def test_huge_single_line_is_cut(self):
        chunks = chunk_text("x" * (MAX_CHARS * 3))
        self.assertTrue(all(len(c) <= MAX_CHARS for c in chunks))


class ExtractionTests(SimpleTestCase):
    def test_text_formats(self):
        self.assertEqual(extract(b"Hallo", "text/plain"), "Hallo")
        self.assertEqual(extract(b'{"a": 1}', "application/octet-stream", "x.json"), '{"a": 1}')
        self.assertEqual(extract(b"\x89PNG", "image/png"), "")

    def test_pdf_without_text_layer_is_empty_and_broken_pdf_raises(self):
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        buffer = BytesIO()
        writer.write(buffer)
        self.assertEqual(extract(buffer.getvalue(), "application/pdf"), "")
        with self.assertRaises(ExtractionError):
            extract(b"%PDF-1.4 kaputt", "application/pdf")


class IndexTests(TestCase):
    def setUp(self):
        ModelPrice.objects.create(
            provider="embeddings",
            model="bge-m3",
            valid_from="2026-01-01",
            currency="EUR",
            input_per_mtok=0,
            output_per_mtok=0,
        )

    def index(self, urn, title, text, provider=None, **kw):
        with override_provider("embeddings", provider or VectorProvider()):
            return service.index_text(urn, kind="note", title=title, text=text, **kw)

    def test_index_and_hybrid_search(self):
        self.index("jeeves:note:1", "Hetzner", "Rechnung von Hetzner über 41,20 Euro.")
        self.index(
            "jeeves:note:2", "Urlaub", "Urlaub im Allgäu, Auto mitnehmen.", contexts=["privat"]
        )
        source = Source.objects.get(urn="jeeves:note:1")
        self.assertEqual((source.status, source.embedding_model), ("indexed", "bge-m3"))
        self.assertIsNotNone(Chunk.objects.filter(source=source).first().embedding)
        with override_provider("embeddings", VectorProvider()):
            hits = service.search("hetzner rechnung")
        self.assertEqual(hits[0].source_urn, "jeeves:note:1")
        with override_provider("embeddings", VectorProvider()):
            hits = service.search("Urlaub", contexts=["privat"])
            none = service.search("Hetzner", contexts=["perculasoft"])
        self.assertEqual([h.source_urn for h in hits], ["jeeves:note:2"])
        self.assertEqual(none, [])
        self.assertTrue(AiCall.objects.filter(kind="embed", status="ok").exists())

    def test_unchanged_text_is_not_embedded_again(self):
        provider = VectorProvider()
        self.index("jeeves:note:1", "A", "Rechnung", provider)
        self.index("jeeves:note:1", "A neu", "Rechnung", provider)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(Source.objects.get().title, "A neu")
        self.index("jeeves:note:1", "A", "Rechnung geändert", provider)
        self.assertEqual(provider.calls, 2)
        self.assertEqual(Chunk.objects.count(), 1)

    def test_embedding_host_down_keeps_keywords_and_reindexes_later(self):
        down = VectorProvider(error=ProviderError("down", error_type="connection"))
        self.index("jeeves:note:1", "Hetzner", "Rechnung von Hetzner", down)
        source = Source.objects.get()
        self.assertEqual((source.status, source.error_type), ("keywords", "embedding_failed"))
        with override_provider("embeddings", down):
            hits = service.search("Hetzner")
        self.assertEqual(hits[0].source_urn, "jeeves:note:1")
        with override_provider("embeddings", VectorProvider()):
            self.assertEqual(service.reindex_pending(), 1)
        source.refresh_from_db()
        self.assertEqual(source.status, "indexed")
        self.assertIsNotNone(Chunk.objects.get().embedding)

    @override_settings(JEEVES_EMBEDDINGS_MODEL="bge-m3-v2")
    def test_model_change_triggers_reindex(self):
        ModelPrice.objects.create(
            provider="embeddings",
            model="bge-m3-v2",
            valid_from="2026-01-01",
            currency="EUR",
            input_per_mtok=0,
            output_per_mtok=0,
        )
        Source.objects.create(
            urn="jeeves:note:9", kind="note", status="indexed", embedding_model="bge-m3"
        )
        Chunk.objects.create(
            source=Source.objects.get(), index=0, text="Auto", embedding_model="bge-m3"
        )
        with override_provider("embeddings", VectorProvider()):
            self.assertEqual(service.reindex_pending(), 1)
        self.assertEqual(Chunk.objects.get().embedding_model, "bge-m3-v2")

    def test_empty_text_and_remove(self):
        source = self.index("jeeves:note:3", "Leer", "   ")
        self.assertEqual(source.status, "empty")
        service.remove("jeeves:note:3")
        self.assertFalse(Source.objects.exists())
        self.assertEqual(service.search(""), [])

    def test_text_for_reads_unindexed_uploads_and_truncates(self):
        from django.contrib.auth import get_user_model

        from jeeves.storage.models import Upload

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        storages = {
            "default": {
                "BACKEND": "django.core.files.storage.FileSystemStorage",
                "OPTIONS": {"location": tmp.name},
            },
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }
        with override_settings(STORAGES=storages, JEEVES_CONTEXT_TEXT_MAX_CHARS=10):
            user = get_user_model().objects.create_user("christian")
            upload = Upload(
                sha256="c" * 64,
                original_name="n.txt",
                content_type="text/plain",
                size=20,
                uploaded_by=user,
            )
            upload.file.save("n.txt", ContentFile(b"Rechnung Hetzner 41,20"), save=True)
            self.assertEqual(service.text_for(str(upload.urn)), "Rechnung H\n\n[…]")
            with override_provider("embeddings", VectorProvider()):
                source = service.index_upload(upload)
            self.assertEqual(source.status, "indexed")
            self.assertTrue(service.text_for(str(upload.urn)).startswith("Rechnung H"))
        self.assertEqual(service.text_for("jeeves:note:404"), "")


class ChunksOnlyThroughContextContract(SimpleTestCase):
    """No code outside ``jeeves.context`` touches ``Chunk`` (CLAUDE.md, single entry points)."""

    def test_chunk_is_only_used_in_context(self):
        import re
        from pathlib import Path

        from django.conf import settings

        root = Path(settings.BASE_DIR) / "jeeves"
        offenders = [
            str(path.relative_to(root))
            for path in root.rglob("*.py")
            if path.relative_to(root).parts[0] != "context"
            and re.search(r"\bChunk\b", path.read_text(encoding="utf-8"))
        ]
        self.assertEqual(offenders, [])
