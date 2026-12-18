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


class LiteralHitRanksAboveSimilarContract(SimpleTestCase):
    """CLAUDE.md / ADR 0064: relevance is computed by code, and a literal hit always ranks above
    one that is only similar, whatever floor and ceiling are configured."""

    def test_for_any_calibration(self):
        for floor, ceiling in ((0.35, 0.75), (0.0, 1.0), (0.6, 0.65)):
            with self.settings(
                JEEVES_SEARCH_SIMILARITY_FLOOR=floor, JEEVES_SEARCH_SIMILARITY_CEILING=ceiling
            ):
                best_similar = service.relevance(1.0, keyword=True, exact=False)
                worst_literal = service.relevance(None, keyword=False, exact=True)
                self.assertLess(best_similar, worst_literal)


class RelevanceTests(SimpleTestCase):
    """ADR 0064: relevance is computed by code from what the search measured."""

    def test_query_words_drop_quotes_punctuation_and_single_letters(self):
        self.assertEqual(service.query_words(" „RE0061“, a Rechnung! "), ["re0061", "rechnung"])

    def test_exact_needs_every_word_also_inside_longer_words(self):
        words = service.query_words("RE0061 rechnung")
        self.assertTrue(service.is_exact(words, "Ausgang", "* [Rechnung_RE0061_03.11.2026.pdf]"))
        self.assertFalse(service.is_exact(words, "Ausgang", "Rechnung RE0062"))
        self.assertFalse(service.is_exact([], "egal"))

    @override_settings(JEEVES_SEARCH_SIMILARITY_FLOOR=0.35, JEEVES_SEARCH_SIMILARITY_CEILING=0.75)
    def test_scale_orders_literal_before_keyword_before_similar(self):
        rel = service.relevance
        self.assertEqual(rel(0.75, keyword=False, exact=False), 85)
        self.assertEqual(rel(0.30, keyword=False, exact=False), 0)
        self.assertEqual(rel(0.51, keyword=False, exact=False), 34)
        self.assertEqual(rel(None, keyword=True, exact=False), 50)
        self.assertEqual(rel(0.95, keyword=True, exact=False), 85)
        self.assertEqual(rel(None, keyword=False, exact=True), 90)
        self.assertEqual(rel(0.75, keyword=True, exact=True), 100)
        # Even the best "only similar" hit stays below the weakest literal one.
        self.assertLess(rel(1.0, keyword=False, exact=False), rel(0.0, keyword=False, exact=True))

    @override_settings(JEEVES_SEARCH_WEAK_BELOW=40)
    def test_weak_below_the_configured_line(self):
        hit = service.SourceHit(source=None, passages=[], score=0, relevance=39)
        self.assertTrue(hit.weak)
        self.assertFalse(service.SourceHit(source=None, passages=[], score=0, relevance=40).weak)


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

    def test_search_sources_rates_and_orders_by_relevance(self):
        self.index("jeeves:note:1", "Rechnungen", "Liste: Rechnung_RE0061_03.11.2026.pdf, Hetzner.")
        self.index("jeeves:note:2", "Hetzner", "Rechnung von Hetzner über 41,20 Euro.")
        self.index("jeeves:note:3", "Urlaub", "Urlaub im Allgäu, Auto mitnehmen.")
        with override_provider("embeddings", VectorProvider()):
            hits = service.search("RE0061 Hetzner")
            sources = service.search_sources("RE0061 Hetzner")
        by_urn = {h.source_urn: h for h in hits}
        # The literal leg finds RE0061 inside the file name, which the German parser keeps
        # as one token; the full-text query needs both words, so note 2 is only similar.
        self.assertTrue(by_urn["jeeves:note:1"].keyword)
        self.assertFalse(by_urn["jeeves:note:2"].keyword)
        self.assertIsNotNone(by_urn["jeeves:note:2"].similarity)
        # ts_rank gives 1e-20 to a chunk that does not match: it must not count as a keyword hit.
        self.assertFalse(by_urn["jeeves:note:3"].keyword)
        self.assertEqual(sources[0].source.urn, "jeeves:note:1")
        self.assertEqual(sources[0].match, service.Match.EXACT)
        self.assertGreaterEqual(sources[0].relevance, 90)
        rated = {s.source.urn: s for s in sources}
        self.assertEqual(rated["jeeves:note:2"].match, service.Match.SIMILAR)
        self.assertLess(rated["jeeves:note:2"].relevance, 90)
        self.assertEqual(rated["jeeves:note:3"].match, service.Match.SIMILAR)
        self.assertTrue(rated["jeeves:note:3"].weak)
        relevances = [s.relevance for s in sources]
        self.assertEqual(relevances, sorted(relevances, reverse=True))

    def test_a_question_finds_what_it_is_about_literally(self):
        # ADR 0095: PostgreSQL keeps "tun" as a word, so the full-text leg found nothing for
        # the whole question; the keyword legs now look for "allianz" only.
        self.index("jeeves:note:1", "Kfz", "Beitragsrechnung der Allianz für das Auto.")
        self.index("jeeves:note:2", "Hetzner", "Rechnung von Hetzner über 41,20 Euro.")
        with override_provider("embeddings", VectorProvider()):
            hits = service.search("Was habe ich mit der Allianz zu tun?")
            sources = service.search_sources("Was habe ich mit der Allianz zu tun?")
        self.assertTrue({h.source_urn: h for h in hits}["jeeves:note:1"].keyword)
        self.assertEqual(sources[0].source.urn, "jeeves:note:1")
        self.assertEqual(sources[0].match, service.Match.EXACT)
        self.assertGreaterEqual(sources[0].relevance, 90)

    def test_search_sources_without_embeddings_still_rates_keywords(self):
        down = VectorProvider(error=ProviderError("down", error_type="connection"))
        self.index("jeeves:note:1", "Hetzner", "Rechnung von Hetzner.", down)
        with override_provider("embeddings", down):
            sources = service.search_sources("Hetzner")
        self.assertEqual([s.source.urn for s in sources], ["jeeves:note:1"])
        self.assertEqual((sources[0].match, sources[0].relevance), (service.Match.EXACT, 90))
        self.assertIsNone(sources[0].similarity)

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

    def test_reindex_commits_batch_by_batch(self):

        text = "\n\n".join(f"Rechnung Absatz {i}. " + "x " * 700 for i in range(20))
        source = self.index(
            "jeeves:note:7",
            "Lang",
            text,
            provider=VectorProvider(ProviderError("down", error_type="connection")),
        )
        chunks = Chunk.objects.filter(source=source).count()
        self.assertGreater(chunks, service.EMBED_BATCH)

        # The first run stops after one batch (host fails): what it embedded stays embedded.
        class OneBatchThenDown(VectorProvider):
            def embed(self, *, model, texts):
                if self.calls:
                    raise ProviderError("down", error_type="connection")
                return super().embed(model=model, texts=texts)

        with (
            override_provider("embeddings", OneBatchThenDown()),
            self.assertLogs("jeeves.context.service", "WARNING") as logs,
        ):
            self.assertEqual(service.reindex_pending(budget_seconds=60), 0)
        # The stop is visible in the worker log, with the error type (ADR 0081).
        self.assertTrue(any("connection" in line for line in logs.output))
        self.assertTrue(any("Reindex stopped" in line for line in logs.output))
        self.assertEqual(service.pending_embeddings(), chunks - service.EMBED_BATCH)
        with override_provider("embeddings", VectorProvider()):
            self.assertEqual(service.reindex_pending(budget_seconds=60), 1)
        source.refresh_from_db()
        self.assertEqual((source.status, service.pending_embeddings()), ("indexed", 0))

    def test_check_embeddings_reports_the_error_type(self):
        with override_provider("embeddings", VectorProvider()):
            self.assertEqual(service.check_embeddings(), "")
        with override_provider(
            "embeddings", VectorProvider(ProviderError("down", error_type="connection"))
        ):
            self.assertEqual(service.check_embeddings(), "connection")

    def test_reindex_command_embeds_everything(self):
        from io import StringIO

        from django.core.management import call_command

        self.index(
            "jeeves:note:8",
            "A",
            "Rechnung Hetzner",
            provider=VectorProvider(ProviderError("down", error_type="connection")),
        )
        out = StringIO()
        with override_provider("embeddings", VectorProvider()):
            call_command("reindex_context", stdout=out)
        self.assertIn("All chunks embedded.", out.getvalue())
        self.assertEqual(service.pending_embeddings(), 0)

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


class FakeOutline:
    base_url = "https://out.example"

    def __init__(self, docs, error=None):
        self.docs = docs
        self.error = error
        self.listed = 0

    def documents(self, *, collection_id=""):
        if self.error:
            raise self.error
        for doc in sorted(self.docs, key=lambda d: d["updatedAt"], reverse=True):
            if collection_id and doc["collectionId"] != collection_id:
                continue
            self.listed += 1
            yield doc

    def document_text(self, document_id):
        return "nachgeladen"


def doc(i, updated, text="Text", collection="c1"):
    return {
        "id": f"d{i}",
        "title": f"Dok {i}",
        "text": text,
        "url": f"/doc/d{i}",
        "collectionId": collection,
        "updatedAt": updated,
    }


class OutlineSyncTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model

        from jeeves.connections.models import Connection

        get_user_model().objects.create_user("christian")
        self.conn = Connection.objects.create(
            name="Outline",
            slug="outline",
            kind="outline",
            config={"url": "https://out.example", "contexts": ["perculasoft"]},
        )

    def sync(self, docs, **kw):
        from jeeves.context import outline

        client = kw.pop("client", None) or FakeOutline(docs)
        return outline.sync(self.conn, client=client, **kw), client

    def test_first_sync_indexes_everything_for_keywords_and_defers_embeddings(self):
        state, _ = self.sync([doc(1, "2026-12-01T10:00:00Z"), doc(2, "2026-12-02T10:00:00Z")])
        source = Source.objects.get(urn="outline:document:d1")
        self.assertEqual(source.status, Source.Status.KEYWORDS_ONLY)
        self.assertEqual(source.error_type, "embedding_pending")
        self.assertEqual(source.contexts, ["perculasoft"])
        self.assertEqual(source.metadata["url"], "https://out.example/doc/d1")
        self.assertEqual(state.documents, 2)
        self.assertEqual(state.cursor.isoformat(), "2026-12-02T10:00:00+00:00")
        self.assertFalse(AiCall.objects.exists())
        self.assertEqual([h.source_urn for h in service.search("Text")][:1] != [], True)

    def test_incremental_sync_stops_at_the_cursor(self):
        docs = [doc(1, "2026-12-01T10:00:00Z"), doc(2, "2026-12-02T10:00:00Z")]
        self.sync(docs)
        docs.append(doc(3, "2026-12-03T10:00:00Z", text="Neu"))
        state, client = self.sync(docs)
        self.assertEqual(client.listed, 2)  # d3, then d2 hits the cursor
        self.assertTrue(Source.objects.filter(urn="outline:document:d3").exists())
        self.assertEqual(state.cursor.isoformat(), "2026-12-03T10:00:00+00:00")

    def test_full_sync_removes_documents_that_are_gone(self):
        self.sync([doc(1, "2026-12-01T10:00:00Z"), doc(2, "2026-12-02T10:00:00Z")])
        Source.objects.create(urn="jeeves:note:9", kind="note", title="fremd")
        state, _ = self.sync([doc(2, "2026-12-02T10:00:00Z")], full=True)
        self.assertFalse(Source.objects.filter(urn="outline:document:d1").exists())
        self.assertTrue(Source.objects.filter(urn="jeeves:note:9").exists())
        self.assertEqual(state.documents, 1)

    def test_configured_collections_limit_the_sync(self):
        self.conn.config = {**self.conn.config, "collections": ["c2"]}
        self.conn.save()
        self.sync([doc(1, "2026-12-01T10:00:00Z"), doc(2, "2026-12-02T10:00:00Z", collection="c2")])
        self.assertEqual(
            list(Source.objects.values_list("urn", flat=True)), ["outline:document:d2"]
        )

    def test_missing_text_is_fetched(self):
        d = doc(1, "2026-12-01T10:00:00Z")
        d["text"] = None
        self.sync([d])
        self.assertIn("nachgeladen", service.text_for("outline:document:d1"))

    def test_error_is_recorded_and_nothing_is_removed(self):
        from jeeves.audit.models import AuditEntry
        from jeeves.connections.outline import OutlineError

        self.sync([doc(1, "2026-12-01T10:00:00Z")])
        broken = FakeOutline([], error=OutlineError("down", reason="unreachable"))
        state, _ = self.sync([], client=broken, full=True)
        self.assertEqual(state.error_type, "unreachable")
        self.assertTrue(Source.objects.filter(urn="outline:document:d1").exists())
        entry = AuditEntry.objects.filter(action="context.outline_synced").first()
        self.assertEqual(entry.outcome, AuditEntry.Outcome.FAILED)

    def test_reindex_respects_its_time_budget(self):
        self.sync([doc(1, "2026-12-01T10:00:00Z")])
        self.assertEqual(service.reindex_pending(budget_seconds=0), 0)


class ReindexFitsTheClusterTimeoutContract(SimpleTestCase):
    """The scheduled reindex job runs with the short cluster timeout; its budget plus one
    embedding batch must end before it, or the job is killed mid-batch (ADR 0029)."""

    def test_budget_plus_one_batch_fits(self):
        from django.conf import settings

        self.assertLess(
            settings.JEEVES_REINDEX_BUDGET_SECONDS + settings.JEEVES_EMBEDDINGS_HTTP_TIMEOUT,
            settings.Q_CLUSTER["timeout"],
        )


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


class PersonLabelsStayContract(TestCase):
    """Labels a person set on a source survive every later index_text (ADR 0099)."""

    def test_a_reindex_keeps_the_persons_labels(self):
        urn = "outline:document:labels"
        service.index_text(urn, kind="outline", title="t", text="a", contexts=["perculasoft"])
        service.set_contexts(urn, ["privat"])
        source = service.index_text(
            urn, kind="outline", title="t", text="b", contexts=["perculasoft"], embed=False
        )
        self.assertEqual(source.contexts, ["privat"])
        source = service.index_text(
            urn, kind="outline", title="t2", text="b", contexts=["gds"], embed=False
        )
        self.assertEqual(source.contexts, ["privat"])
