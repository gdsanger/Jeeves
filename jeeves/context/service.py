"""The context service: the only way to write or query the index (ADR 0028).

Text is chunked, embedded with BGE-M3 through the AI gateway and stored with the embedding
model. If the embedding host is unreachable, chunks are still stored and found by keywords;
``reindex_pending`` embeds them later. Search combines vector similarity and PostgreSQL
full-text search (German) by reciprocal rank fusion.

Images and scans carry no text layer. They are read by a skill through the AI gateway (ADR
0047); this module only hands out the prepared file (``attachment_for``) and indexes what the
skill's result says (``index_reading``), as text like any other source.

A person can take a source out of the index (``remove_from_index``, ADR 0056): its chunks are
deleted and the row stays as a tombstone, so a sync or a repeated upload does not index it
again until ``restore`` lifts it. The original (mailbox, Outline, storage) is never touched.

Mail that carries nothing worth finding later (advertising, spam, a routine notice) is hidden
from the context (``exclude``, ADR 0072): its embeddings go and no search returns it, but its
text stays readable by URN, because Jeeves' own skills still work on the mail (the mail butler,
"Falsch eingeordnet?"). A person can keep it (``keep``); code never hides it again.

A person can set a source's context labels by hand (``set_contexts``, ADR 0099); from then on
``index_text`` keeps them instead of the labels its caller derived (mailbox, sync).

An upload carries the date of its document (``set_document_date``, ADR 0147), read by code from
its text, by the vision or archive skill, or set by a person, whose date always stays.

A private upload can be archived (``archive_source``, ADR 0061): labels, a neutral title and the
fields its skill read; the file stays where ``jeeves.storage`` put it.
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import date

from django.conf import settings
from django.contrib.postgres.search import SearchQuery, SearchRank, SearchVector
from django.db import transaction
from django.db.models import Min, Q
from django.utils import timezone
from pgvector.django import CosineDistance

from jeeves.ai import gateway
from jeeves.core.urn import URN
from jeeves.storage.models import Upload

from . import document_dates, mailfiles, visual
from . import query as query_terms
from .chunking import chunk_text
from .extraction import ExtractionError, extract, readable_by_code
from .models import Chunk, Source

EMBED_BATCH = 8
# Statuses whose chunks hold the source's text (a hidden source included, ADR 0072).
READABLE = (Source.Status.INDEXED, Source.Status.KEYWORDS_ONLY, Source.Status.EXCLUDED)
# What code may hide: a source with text or without, never one a person removed or that is
# still being read.
EXCLUDABLE = (Source.Status.INDEXED, Source.Status.KEYWORDS_ONLY, Source.Status.EMPTY)
RRF_K = 60
# A literal substring search runs for short queries only (document numbers, names).
LITERAL_MAX_WORDS = 4

logger = logging.getLogger(__name__)


class SourceGone(Exception):
    """The source is not in the index (unknown URN or removed)."""


@dataclass(frozen=True)
class Hit:
    source_urn: str
    title: str
    kind: str
    chunk_index: int
    text: str
    score: float
    # Cosine similarity to the query's embedding; None if the chunk was found by keywords only
    # or the embedding host is down.
    similarity: float | None = None
    # Found by the full-text search (German stemming), not only by the vector search.
    keyword: bool = False


def _choice() -> gateway.ModelChoice:
    return gateway.ModelChoice("embeddings", settings.JEEVES_EMBEDDINGS_MODEL)


def _embed(texts: list[str], *, run_urn=None) -> list[list[float]] | None:
    """Embed texts in batches; ``None`` if the gateway refuses or the host fails."""
    vectors = []
    try:
        for start in range(0, len(texts), EMBED_BATCH):
            result = gateway.embed(
                _choice(), texts[start : start + EMBED_BATCH], skill="context", run_urn=run_urn
            )
            vectors.extend(result.vectors)
    except gateway.GatewayError as exc:
        # Visible in the worker log (ADR 0081); the caller keeps the text for keyword search.
        logger.warning("Embedding failed: %s", exc.error_type or type(exc).__name__)
        return None
    if len(vectors) != len(texts):
        logger.warning("Embedding failed: %d vectors for %d texts", len(vectors), len(texts))
        return None
    return vectors


def index_text(
    urn: str,
    *,
    kind: str,
    title: str,
    text: str,
    contexts=(),
    metadata: dict | None = None,
    embed: bool = True,
) -> Source:
    """Index (or re-index) one source. Unchanged text with the current model is skipped.

    ``embed=False`` stores the chunks for keyword search only and leaves the embeddings to
    ``reindex_pending``; bulk sources use it so a sync job stays short."""
    URN.parse(str(urn))
    text = (text or "").strip()
    content_hash = hashlib.sha256(text.encode()).hexdigest()
    model = settings.JEEVES_EMBEDDINGS_MODEL
    source = Source.objects.filter(urn=str(urn)).first()
    if source is not None and source.status == Source.Status.REMOVED:
        return source  # a person removed it; only ``restore`` brings it back (ADR 0056)
    if source is not None and source.contexts_set_at is not None:
        contexts = source.contexts  # a person's labels win over the caller's (ADR 0099)
    # A hidden source keeps its text for skills, never embeddings (ADR 0072).
    excluded = source is not None and source.status == Source.Status.EXCLUDED
    if (
        source is not None
        and source.content_hash == content_hash
        and (
            excluded or (source.status == Source.Status.INDEXED and source.embedding_model == model)
        )
    ):
        if (title[:300], list(contexts), metadata or {}) != (
            source.title,
            source.contexts,
            source.metadata,
        ):
            source.title, source.contexts = title[:300], list(contexts)
            source.metadata = metadata or {}
            source.save(update_fields=["title", "contexts", "metadata", "updated_at"])
        return source

    pieces = chunk_text(text) if text else []
    embed = embed and not excluded
    vectors = (_embed(pieces) if embed else None) if pieces else []
    with transaction.atomic():
        current = Source.objects.select_for_update().filter(urn=str(urn)).first()
        archived = (current.metadata or {}).get("archive") if current is not None else None
        if archived and "archive" not in (metadata or {}):
            # Archived while this text was read or embedded: title and labels stay (ADR 0144).
            title, contexts = current.title, current.contexts
            metadata = {**(metadata or {}), "archive": archived}
        source, _ = Source.objects.update_or_create(
            urn=str(urn),
            defaults={
                "kind": kind,
                "title": title[:300],
                "contexts": list(contexts),
                "metadata": metadata or {},
                "content_hash": content_hash,
                "status": (
                    Source.Status.EXCLUDED
                    if excluded
                    else Source.Status.EMPTY
                    if not pieces
                    else Source.Status.INDEXED
                    if vectors is not None
                    else Source.Status.KEYWORDS_ONLY
                ),
                "error_type": ""
                if vectors is not None or excluded
                else "embedding_failed"
                if embed
                else "embedding_pending",
                "embedding_model": model if pieces and vectors and not excluded else "",
                "indexed_at": timezone.now(),
            },
        )
        source.chunks.all().delete()
        Chunk.objects.bulk_create(
            Chunk(
                source=source,
                index=i,
                text=piece,
                embedding=vectors[i] if vectors else None,
                embedding_model=model if vectors else "",
            )
            for i, piece in enumerate(pieces)
        )
    return source


def remove(urn: str) -> None:
    Source.objects.filter(urn=str(urn)).delete()


def _upload_from_urn(urn: str) -> Upload | None:
    parsed = URN.parse(str(urn))
    if (parsed.system, parsed.type) != ("jeeves", "upload") or not parsed.id.isdigit():
        return None
    return Upload.objects.filter(pk=int(parsed.id)).first()


def _read_upload_text(upload: Upload) -> str:
    with upload.file.open("rb") as handle:
        data = handle.read()
    return extract(data, upload.content_type, upload.original_name)


def index_upload(upload: Upload, *, embed: bool = True) -> Source:
    """Extract and index an upload. A file without readable text becomes ``empty``; whether it
    is then read by vision is the orchestrator's decision (``needs_reading``). ``embed=False``
    leaves the embeddings to the reindex job (bulk re-extraction)."""
    existing = Source.objects.filter(urn=str(upload.urn)).first()
    if existing is not None and existing.status == Source.Status.REMOVED:
        return existing
    if existing is not None and (existing.metadata or {}).get("read_by") == "vision":
        # Uploads are content-addressed: the file cannot have changed, keep what was read.
        return existing
    archive = (existing.metadata or {}).get("archive") if existing is not None else None
    try:
        text = _read_upload_text(upload)
        error = ""
    except (ExtractionError, OSError) as exc:
        text, error = "", getattr(exc, "reason", "read_failed")
    metadata = {"content_type": upload.content_type, "size": upload.size}
    if archive:
        # An archived upload keeps its neutral title and labels when the file comes again.
        metadata["archive"] = archive
    source = index_text(
        str(upload.urn),
        kind="upload",
        title=existing.title if archive else upload.original_name,
        text=text,
        contexts=existing.contexts if archive else (),
        metadata=metadata,
        embed=embed,
    )
    if error:
        source.status, source.error_type = Source.Status.FAILED, error
        source.save(update_fields=["status", "error_type", "updated_at"])
    _date_from_text(source, upload, text)
    return source


# Whose date wins (ADR 0147); an equal reader replaces its own earlier date.
_DATE_RANK = {
    "": 0,
    Source.DateBy.TEXT: 1,
    Source.DateBy.VISION: 2,
    Source.DateBy.ARCHIVE: 3,
    Source.DateBy.PERSON: 4,
}


def set_document_date(urn: str, value: date | None, *, by: str) -> bool:
    """Set the date an uploaded document carries. Code gives a date only if it is plausible
    (not after the upload day) and never over a stronger reader or the person; the person may
    set any date or clear it (``None``: the upload day counts again)."""
    person = by == Source.DateBy.PERSON
    upload = _upload_from_urn(urn)
    if upload is None:
        return False
    uploaded_on = timezone.localdate(upload.created_at)
    if not person and not document_dates.plausible(value, uploaded_on=uploaded_on):
        return False
    with transaction.atomic():
        source = Source.objects.select_for_update().filter(urn=str(urn)).first()
        if source is None or source.status == Source.Status.REMOVED:
            return False
        if _DATE_RANK[by] < _DATE_RANK.get(source.document_date_by, 0):
            return False
        source.document_date, source.document_date_by = value, by
        source.save(update_fields=["document_date", "document_date_by", "updated_at"])
    return True


def _date_from_text(source: Source, upload: Upload, text: str) -> bool:
    found = document_dates.find(
        text,
        uploaded_on=timezone.localdate(upload.created_at),
        mail_file=bool(mailfiles.kind(upload.content_type, upload.original_name)),
    )
    return found is not None and set_document_date(source.urn, found, by=Source.DateBy.TEXT)


def backfill_document_dates() -> tuple[int, int]:
    """Date uploads that have no document date yet (stored before ADR 0147). Returns how many
    were looked at and how many got a date."""
    looked = dated = 0
    for source in Source.objects.filter(kind="upload", document_date_by="").exclude(
        status=Source.Status.REMOVED
    ):
        upload = _upload_from_urn(source.urn)
        if upload is None:
            continue
        looked += 1
        archived = (source.metadata or {}).get("archive") or {}
        read = document_dates.parse_iso(archived.get("document_date"))
        dated += set_document_date(source.urn, read, by=Source.DateBy.ARCHIVE) or _date_from_text(
            source, upload, full_text(source.urn)
        )
    return looked, dated


def ensure_indexed(urn: str) -> None:
    """Index an upload now if the index job has not come to it yet; its embeddings are left to
    that job. Nothing for a known source or an unknown upload."""
    if Source.objects.filter(urn=str(urn)).exists():
        return
    upload = _upload_from_urn(urn)
    if upload is not None:
        index_upload(upload, embed=False)


def reextract_candidates():
    """Uploads that are indexed without text although their format is now readable
    (spreadsheets ADR 0066, mail files ADR 0071). Removed sources and vision readings are
    left alone."""
    unread = Source.objects.filter(
        kind="upload", status__in=(Source.Status.EMPTY, Source.Status.FAILED)
    ).values_list("urn", flat=True)
    ids = [int(u.rsplit(":", 1)[1]) for u in unread if u.rsplit(":", 1)[1].isdigit()]
    for upload in Upload.objects.filter(pk__in=ids).order_by("pk"):
        if readable_by_code(upload.content_type, upload.original_name):
            yield upload


def needs_reading(upload: Upload) -> bool:
    """An image, or a PDF without a text layer, that has no text in the index yet."""
    source = Source.objects.filter(urn=str(upload.urn)).first()
    if source is None or source.status not in (Source.Status.EMPTY, Source.Status.READING):
        return False
    return bool(visual.kind(upload.content_type, upload.original_name))


def is_visual(urn: str) -> bool:
    """Whether ``urn`` names an upload that is an image or a PDF (no file is read)."""
    upload = _upload_from_urn(urn)
    return upload is not None and bool(visual.kind(upload.content_type, upload.original_name))


def attachment_for(urn: str) -> gateway.Attachment | None:
    """The upload behind ``urn`` as an image or PDF for a model, or ``None`` if it is neither
    or cannot be prepared (too many pages, unreadable image format)."""
    upload = _upload_from_urn(urn)
    if upload is None or not visual.kind(upload.content_type, upload.original_name):
        return None
    try:
        with upload.file.open("rb") as handle:
            data = handle.read()
        return visual.prepare(data, upload.content_type, upload.original_name)
    except (visual.VisualError, OSError):
        return None


def mark_reading(urn: str) -> None:
    """The upload is queued for vision; the "Kontext" page shows it as "Wird erkannt"."""
    Source.objects.filter(urn=str(urn), status=Source.Status.EMPTY).update(
        status=Source.Status.READING, error_type="", updated_at=timezone.now()
    )


def reading_failed(urn: str, reason: str) -> None:
    """Vision gave no usable result (or cannot read the file): ``empty``, with the reason."""
    Source.objects.filter(
        urn=str(urn), status__in=(Source.Status.READING, Source.Status.EMPTY)
    ).update(status=Source.Status.EMPTY, error_type=reason[:100], updated_at=timezone.now())


def index_reading(
    urn: str,
    *,
    description: str,
    text: str,
    document_type: str = "",
    document_date: str = "",
    run_urn: str = "",
) -> Source | None:
    """Index what vision read from an upload: a short description and the text it shows.

    Code writes this; the skill only returned it. Returns ``None`` if the upload is gone or got
    a text layer in the meantime (nothing is overwritten)."""
    source = Source.objects.filter(urn=str(urn)).first()
    if source is None or source.status not in (Source.Status.EMPTY, Source.Status.READING):
        return None
    description, text = (description or "").strip(), (text or "").strip()
    parts = []
    if description:
        parts.append(f"Bildbeschreibung: {description}")
    if text:
        parts.append(f"Erkannter Text:\n{text}")
    metadata = {
        **(source.metadata or {}),
        "read_by": "vision",
        "document_type": document_type[:40],
        "reading_run": run_urn,
    }
    indexed = index_text(
        source.urn,
        kind=source.kind,
        title=source.title,
        text="\n\n".join(parts),
        contexts=source.contexts,
        metadata=metadata,
    )
    read = document_dates.parse_iso(document_date)
    if not set_document_date(source.urn, read, by=Source.DateBy.VISION):
        upload = _upload_from_urn(source.urn)
        if upload is not None:
            _date_from_text(source, upload, text)
    return indexed


LABEL_MAX_CHARS = 40
LABELS_MAX = 10


def clean_labels(values) -> list[str]:
    """Context labels as code stores them: lower case, single spaces, no duplicates."""
    labels: list[str] = []
    for value in values or []:
        label = " ".join(str(value).split()).lower()[:LABEL_MAX_CHARS]
        if label and label not in labels:
            labels.append(label)
    return labels[:LABELS_MAX]


def set_contexts(urn: str, contexts) -> tuple[Source, list[str]] | None:
    """A person sets the source's context labels (ADR 0099). They stay through every later
    sync, re-index or re-read. Returns the source and its labels before, or ``None`` for an
    unknown or removed source. Text and chunks are not touched."""
    with transaction.atomic():
        source = Source.objects.select_for_update().filter(urn=str(urn)).first()
        if source is None or source.status == Source.Status.REMOVED:
            return None
        before = list(source.contexts or [])
        source.contexts = clean_labels(contexts)
        source.contexts_set_at = timezone.now()
        source.save(update_fields=["contexts", "contexts_set_at", "updated_at"])
    return source, before


def person_contexts(urn: str) -> list[str] | None:
    """The labels a person set on the source, or ``None`` if nobody did."""
    source = (
        Source.objects.filter(urn=str(urn), contexts_set_at__isnull=False).only("contexts").first()
    )
    return list(source.contexts or []) if source is not None else None


ARCHIVE_CONTEXTS = ("aufbewahren",)


def archive_source(
    urn: str, *, title: str, fields: dict, run_urn: str = "", labels=ARCHIVE_CONTEXTS
) -> Source | None:
    """Archive an indexed upload (ADR 0061).

    Code writes this; the archive skill only returned the fields. The source gets a neutral
    title, the labels (default ``aufbewahren``; added to the ones it has) and the fields
    under ``metadata["archive"]``.
    Its text and chunks are not touched, so the search finds it as before. Returns ``None``
    for an unknown or removed source."""
    with transaction.atomic():
        source = Source.objects.select_for_update().filter(urn=str(urn)).first()
        if source is None or source.status == Source.Status.REMOVED:
            return None
        contexts = list(source.contexts or [])
        contexts += [c for c in labels if c not in contexts]
        source.title = title[:300]
        source.contexts = contexts
        source.metadata = {
            **(source.metadata or {}),
            "archive": {**fields, "archived_at": timezone.now().isoformat(), "run": run_urn},
        }
        source.save(update_fields=["title", "contexts", "metadata", "updated_at"])
        read = document_dates.parse_iso(fields.get("document_date"))
        set_document_date(urn, read, by=Source.DateBy.ARCHIVE)
    return source


def title_for(urn: str) -> str:
    """Title of a source (an upload's file name if it is not indexed yet), or ``""``."""
    source = Source.objects.filter(urn=str(urn)).first()
    if source is not None and source.title:
        return source.title
    upload = _upload_from_urn(urn)
    return upload.original_name if upload is not None else ""


def is_removed(urn: str) -> bool:
    """Whether a person took ``urn`` out of the context (ADR 0056)."""
    return Source.objects.filter(urn=str(urn), status=Source.Status.REMOVED).exists()


def text_for(urn: str, *, max_chars: int | None = None) -> str:
    """Full text of a source, from the index or, for an upload not indexed yet, read now."""
    source = Source.objects.filter(urn=str(urn)).first()
    if source is not None and source.status == Source.Status.REMOVED:
        return ""
    if source is not None and source.status in READABLE:
        text = _join(list(source.chunks.values_list("text", flat=True)))
    else:
        upload = _upload_from_urn(urn)
        if upload is None:
            return ""
        try:
            text = _read_upload_text(upload)
        except (ExtractionError, OSError):
            return ""
    limit = max_chars or settings.JEEVES_CONTEXT_TEXT_MAX_CHARS
    return text if len(text) <= limit else text[:limit] + "\n\n[…]"


def _join(chunks: list[str]) -> str:
    """Rebuild text from overlapping chunks.

    ``chunk_text`` starts a chunk with the end of the previous one followed by a blank line;
    that repeated head is dropped. A chunk without such a head (a table, a cut sentence) is
    appended as it is."""
    if not chunks:
        return ""
    parts = [chunks[0]]
    for previous, chunk in zip(chunks, chunks[1:], strict=False):
        start = 0
        position = chunk.find("\n\n")
        while position != -1:
            head = chunk[:position]
            if head and previous.endswith(head):
                start = position + 2
                break
            position = chunk.find("\n\n", position + 2)
        parts.append(chunk[start:])
    return "\n\n".join(parts)


def full_text(urn: str) -> str:
    """The whole indexed text of a source, without the chunk overlap and without a limit.
    Empty for an unknown or removed source (for the source page; prompts use ``text_for``)."""
    source = Source.objects.filter(urn=str(urn)).first()
    if source is None or source.status == Source.Status.REMOVED:
        return ""
    return _join(list(source.chunks.order_by("index").values_list("text", flat=True)))


def remove_from_index(urn: str) -> Source:
    """Take a source out of the index: its chunks go, the row stays as a tombstone (ADR 0056).

    Only the index changes; the mail in Outlook, the Outline document and a stored file stay
    where they are. Raises ``SourceGone`` for an unknown URN."""
    with transaction.atomic():
        source = Source.objects.select_for_update().filter(urn=str(urn)).first()
        if source is None:
            raise SourceGone(str(urn))
        source.chunks.all().delete()
        source.status = Source.Status.REMOVED
        source.content_hash, source.embedding_model, source.error_type = "", "", ""
        source.removed_at = timezone.now()
        source.save()
    return source


def exclude(urn: str, *, reason: str) -> Source | None:
    """Hide a source from the context (ADR 0072): embeddings are dropped, the text stays for
    skills that read the source by URN, no search returns it. Does nothing (``None``) for an
    unknown, removed or already hidden source and for one a person kept."""
    if reason not in Source.Exclusion.values:
        raise ValueError(f"unknown exclusion {reason!r}")
    with transaction.atomic():
        source = (
            Source.objects.select_for_update()
            .filter(urn=str(urn), status__in=EXCLUDABLE, kept_at__isnull=True)
            .first()
        )
        if source is None:
            return None
        source.chunks.update(embedding=None, embedding_model="")
        source.status, source.excluded_as = Source.Status.EXCLUDED, reason
        source.embedding_model, source.error_type = "", ""
        source.excluded_at = timezone.now()
        source.save()
    return source


def keep(urn: str) -> bool:
    """A person keeps the source in the context: a hidden one becomes searchable again
    (``reindex_pending`` embeds it), and code never hides it again. ``True`` if a hidden
    source came back."""
    with transaction.atomic():
        source = Source.objects.select_for_update().filter(urn=str(urn)).first()
        if source is None or source.status == Source.Status.REMOVED:
            return False
        back = source.status == Source.Status.EXCLUDED
        if back:
            has_text = source.chunks.exists()
            source.status = Source.Status.KEYWORDS_ONLY if has_text else Source.Status.EMPTY
            source.error_type = "embedding_pending" if has_text else ""
            source.excluded_as, source.excluded_at = "", None
        source.kept_at = source.kept_at or timezone.now()
        source.save()
    return back


def restore(urn: str) -> None:
    """Lift the tombstone: the source can be indexed again by its owner (mail intake, upload,
    sync). Does nothing for a source that is not removed."""
    Source.objects.filter(urn=str(urn), status=Source.Status.REMOVED).delete()


class Match:
    """How a search hit matches the query, strongest first (ADR 0064)."""

    EXACT = "exact"  # every word of the query stands literally in the title or the passage
    KEYWORD = "keyword"  # the full-text search found it (word stems)
    SIMILAR = "similar"  # only the vector search found it (meaning)


@dataclass(frozen=True)
class SourceHit:
    """A search result per source: its best passages, best first.

    ``relevance`` (0–100) is computed by code from what the search measured, never by a model;
    ``score`` is the rank fusion value the order of ``search`` is built from."""

    source: Source
    passages: list[str]
    score: float
    relevance: int = 0
    match: str = Match.SIMILAR
    similarity: float | None = None

    @property
    def weak(self) -> bool:
        return self.relevance < settings.JEEVES_SEARCH_WEAK_BELOW


def query_words(query: str) -> list[str]:
    """The words of a query for the literal match: case folded, without surrounding quotes and
    punctuation, at least two characters."""
    return query_terms.query_words(query)


def is_exact(words: list[str], *texts: str) -> bool:
    """Whether every query word stands literally (case folded, also inside a longer word such
    as ``Rechnung_RE0061_03.11.2026.pdf``) in one of the texts."""
    if not words:
        return False
    haystack = "\n".join(t for t in texts if t).casefold()
    return all(w in haystack for w in words)


def relevance(similarity: float | None, *, keyword: bool, exact: bool) -> int:
    """Relevance of a hit in percent, from what the search measured (ADR 0064).

    The cosine similarity is stretched between the configured floor and ceiling. A keyword hit
    is worth at least 50 %, a literal hit at least 90 %; a hit that is only similar in meaning
    stays below 90 %, so a literal one always ranks first."""
    floor = settings.JEEVES_SEARCH_SIMILARITY_FLOOR
    ceiling = settings.JEEVES_SEARCH_SIMILARITY_CEILING
    semantic = 0.0
    if similarity is not None and ceiling > floor:
        semantic = min(max((similarity - floor) / (ceiling - floor), 0.0), 1.0)
    if exact:
        value = 0.9 + 0.1 * semantic
    elif keyword:
        value = 0.5 + 0.35 * semantic
    else:
        value = 0.85 * semantic
    return round(value * 100)


def _rate(hit: Hit, words: list[str]) -> tuple[int, str]:
    exact = is_exact(words, hit.title, hit.text)
    match = Match.EXACT if exact else Match.KEYWORD if hit.keyword else Match.SIMILAR
    return relevance(hit.similarity, keyword=hit.keyword, exact=exact), match


def search_sources(
    query: str,
    *,
    contexts: list[str] | None = None,
    kinds: list[str] | None = None,
    limit: int = 20,
    passages: int = 2,
    urns: list[str] | None = None,
) -> list[SourceHit]:
    """Hybrid search grouped by source, for the app's search page, ordered by relevance
    (ADR 0064): a source counts with its best passage, and passages are shown best first.
    With ``urns`` only those sources are searched (the items of a matter, ADR 0065)."""
    hits = search(query, contexts=contexts, kinds=kinds, limit=limit * 3, urns=urns)
    # A hit is literal if the words the query is about stand in the text (ADR 0095).
    words = query_terms.focus_terms(query)
    grouped: dict[str, list[tuple[int, str, Hit]]] = {}
    for hit in hits:
        value, match = _rate(hit, words)
        grouped.setdefault(hit.source_urn, []).append((value, match, hit))
    sources = {s.urn: s for s in Source.objects.filter(urn__in=list(grouped))}
    results = []
    for urn, group in grouped.items():
        if urn not in sources:
            continue
        group.sort(key=lambda item: (item[0], item[2].score), reverse=True)
        value, match, best = group[0]
        similarities = [h.similarity for _, _, h in group if h.similarity is not None]
        results.append(
            SourceHit(
                source=sources[urn],
                passages=[h.text for _, _, h in group[:passages]],
                score=max(h.score for _, _, h in group),
                relevance=value,
                match=match,
                similarity=max(similarities) if similarities else None,
            )
        )
    results.sort(key=lambda r: (r.relevance, r.score), reverse=True)
    return results[:limit]


def facets() -> dict:
    """Kinds and context labels present in the index (for the search filters)."""
    kinds = sorted(set(Source.objects.values_list("kind", flat=True).distinct()))
    labels: set[str] = set()
    for value in Source.objects.exclude(contexts=[]).values_list("contexts", flat=True):
        labels.update(v for v in value or [] if isinstance(v, str))
    return {"kinds": kinds, "contexts": sorted(labels)}


def sources(
    *,
    kinds: list[str] | None = None,
    contexts: list[str] | None = None,
    removed: bool = False,
    excluded: bool = False,
):
    """Indexed sources, newest first; with ``removed`` only the removed ones, with
    ``excluded`` only the hidden ones (ADR 0072)."""
    qs = Source.objects.all()
    if removed:
        qs = qs.filter(status=Source.Status.REMOVED)
    elif excluded:
        qs = qs.filter(status=Source.Status.EXCLUDED)
    else:
        qs = qs.exclude(status__in=[Source.Status.REMOVED, Source.Status.EXCLUDED])
    if kinds:
        qs = qs.filter(kind__in=kinds)
    if contexts:
        condition = Q()
        for ctx in contexts:
            condition |= Q(contexts__contains=[ctx])
        qs = qs.filter(condition)
    return qs


def search(
    query: str,
    *,
    contexts: list[str] | None = None,
    kinds: list[str] | None = None,
    limit: int = 8,
    run_urn=None,
    urns: list[str] | None = None,
) -> list[Hit]:
    """Hybrid search. Without embeddings (host down) it falls back to keywords only. With
    ``urns`` (also an empty list) only those sources are searched."""
    query = (query or "").strip()
    if not query or urns == []:
        return []
    # Hidden sources are never a hit, also not inside a matter (ADR 0072).
    base = Chunk.objects.select_related("source").exclude(source__status=Source.Status.EXCLUDED)
    if urns is not None:
        base = base.filter(source__urn__in=list(urns))
    if kinds:
        base = base.filter(source__kind__in=kinds)
    if contexts:
        base = base.filter(_contexts_filter(contexts))
    pool = limit * 4

    ranked: dict[int, float] = {}
    chunks: dict[int, Chunk] = {}
    similarity: dict[int, float] = {}
    keyword: set[int] = set()
    vectors = _embed([query], run_urn=run_urn)
    if vectors:
        by_vector = (
            base.filter(embedding__isnull=False, embedding_model=settings.JEEVES_EMBEDDINGS_MODEL)
            .annotate(distance=CosineDistance("embedding", vectors[0]))
            .order_by("distance")[:pool]
        )
        for rank, chunk in enumerate(by_vector):
            chunks[chunk.pk] = chunk
            similarity[chunk.pk] = 1 - float(chunk.distance)
            ranked[chunk.pk] = ranked.get(chunk.pk, 0) + 1 / (RRF_K + rank + 1)
    # The keyword legs look for what the query is about, without question and filler words; the
    # vector leg above takes the whole sentence (ADR 0095).
    ts_query = SearchQuery(
        query_terms.keyword_query(query), config="german", search_type="websearch"
    )
    vector = SearchVector("text", config="german")
    # Filter on the match itself: ``ts_rank`` gives 1e-20, not 0, to a chunk that does not match,
    # so ``rank > 0`` would let every chunk in as a keyword hit (ADR 0064).
    by_text = (
        base.annotate(document=vector, rank=SearchRank(vector, ts_query))
        .filter(document=ts_query)
        .order_by("-rank")[:pool]
    )
    for rank, chunk in enumerate(by_text):
        chunks.setdefault(chunk.pk, chunk)
        keyword.add(chunk.pk)
        ranked[chunk.pk] = ranked.get(chunk.pk, 0) + 1 / (RRF_K + rank + 1)
    # Literal leg: the German parser keeps ``Rechnung_RE0061_03.11.2026.pdf`` as one token, so a
    # document number inside a file name or URL is found only by a substring match.
    words = query_terms.focus_terms(query)
    if words and len(words) <= LITERAL_MAX_WORDS:
        literal = base
        for word in words:
            literal = literal.filter(text__icontains=word)
        for rank, chunk in enumerate(literal.order_by("-source__indexed_at", "index")[:pool]):
            chunks.setdefault(chunk.pk, chunk)
            keyword.add(chunk.pk)
            ranked[chunk.pk] = ranked.get(chunk.pk, 0) + 1 / (RRF_K + rank + 1)

    best = sorted(ranked.items(), key=lambda item: item[1], reverse=True)[:limit]
    return [
        Hit(
            source_urn=chunks[pk].source.urn,
            title=chunks[pk].source.title,
            kind=chunks[pk].source.kind,
            chunk_index=chunks[pk].index,
            text=chunks[pk].text,
            score=score,
            similarity=similarity.get(pk),
            keyword=pk in keyword,
        )
        for pk, score in best
    ]


def similarity_to(text: str, urns: list[str]) -> dict[str, float] | None:
    """How close ``text`` is in meaning to each of the sources ``urns``: per source the cosine
    similarity of its closest chunk (ADR 0076). Measured by code, no model judges it.

    Hidden and removed sources and chunks without a current embedding take no part. ``None`` if
    the embedding host is down (the caller tries again later), ``{}`` if nothing compares."""
    text = (text or "").strip()
    if not text or not urns:
        return {}
    vectors = _embed([text])
    if not vectors:
        return None
    rows = (
        Chunk.objects.filter(
            source__urn__in=list(urns),
            source__status__in=[Source.Status.INDEXED, Source.Status.KEYWORDS_ONLY],
            embedding__isnull=False,
            embedding_model=settings.JEEVES_EMBEDDINGS_MODEL,
        )
        .values("source__urn")
        .annotate(distance=Min(CosineDistance("embedding", vectors[0])))
    )
    return {row["source__urn"]: 1 - float(row["distance"]) for row in rows}


def _contexts_filter(contexts: list[str]) -> Q:
    """A source matches if it carries any of the contexts."""
    condition = Q()
    for ctx in contexts:
        condition |= Q(source__contexts__contains=[ctx])
    return condition


def reindex_pending(budget_seconds: float | None = None) -> int:
    """Embed chunks stored without embeddings or with an older model, one batch at a time.

    Every batch is committed on its own, so a large document can never block the queue: a job
    that is cut off keeps what it has done and the next run continues with the remaining
    chunks. Stops once the time budget is spent or the host fails. Returns the number of
    sources that became fully indexed."""
    model = settings.JEEVES_EMBEDDINGS_MODEL
    budget = settings.JEEVES_REINDEX_BUDGET_SECONDS if budget_seconds is None else budget_seconds
    deadline = time.monotonic() + budget
    pending = (
        Chunk.objects.filter(
            source__status__in=[Source.Status.KEYWORDS_ONLY, Source.Status.INDEXED]
        )
        .exclude(embedding_model=model)
        .order_by("source_id", "index")
    )
    completed = 0
    while time.monotonic() < deadline:
        batch = list(pending[:EMBED_BATCH])
        if not batch:
            break
        vectors = _embed([c.text for c in batch])
        if vectors is None:
            logger.warning(
                "Reindex stopped: embedding host failed, %d chunks wait", pending.count()
            )
            break
        with transaction.atomic():
            for chunk, vector in zip(batch, vectors, strict=True):
                chunk.embedding, chunk.embedding_model = vector, model
            Chunk.objects.bulk_update(batch, ["embedding", "embedding_model"])
            for source in Source.objects.filter(pk__in={c.source_id for c in batch}):
                if source.chunks.exclude(embedding_model=model).exists():
                    continue
                source.status, source.error_type, source.embedding_model = (
                    Source.Status.INDEXED,
                    "",
                    model,
                )
                source.save(update_fields=["status", "error_type", "embedding_model", "updated_at"])
                completed += 1
    return completed


def check_embeddings() -> str:
    """Embed one short text. Returns ``""`` if the host answers, else the error type."""
    try:
        gateway.embed(_choice(), ["Jeeves"], skill="context")
    except gateway.GatewayError as exc:
        return exc.error_type or "error"
    return ""


def pending_embeddings() -> int:
    """Chunks still waiting for an embedding with the current model."""
    return (
        Chunk.objects.filter(
            source__status__in=[Source.Status.KEYWORDS_ONLY, Source.Status.INDEXED]
        )
        .exclude(embedding_model=settings.JEEVES_EMBEDDINGS_MODEL)
        .count()
    )


def sync_sources(*, full: bool = False) -> int:
    """Sync every enabled Outline connection. Returns the number synced."""
    from jeeves.connections.models import Connection

    from . import outline

    count = 0
    for connection in Connection.objects.filter(enabled=True, kind=Connection.Kind.OUTLINE):
        outline.sync(connection, full=full)
        count += 1
    return count


def sync_github(*, full: bool = False) -> int:
    """Sync wiki pages and issues of every enabled GitHub connection that names repositories
    (ADR 0105). A connection without ``repos`` is only the code research's token and is left
    alone. Returns the number synced."""
    from jeeves.connections.models import Connection

    from . import github

    count = 0
    for connection in Connection.objects.filter(enabled=True, kind=Connection.Kind.GITHUB):
        if not github.repos(connection):
            continue
        github.sync(connection, full=full)
        count += 1
    return count
