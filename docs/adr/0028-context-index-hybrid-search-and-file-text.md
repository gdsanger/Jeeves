# ADR 0028: Context index, hybrid search and file text for skills

- Status: Accepted
- Date: 2026-12-12
- Refines: ADR 0021, ADR 0024

## Context

Skills so far only saw the name and type of an uploaded file. K4 needs a context store that later
also holds Outline documents and other sources, searchable by meaning and by words. Embeddings
come from BGE-M3 via Ollama on the Linux box (ADR 0021); that host may be down.

## Decision

- `jeeves.context` is the single entry point. A `Source` (one per URN, with kind, title, contexts
  as labels, content hash, status, embedding model) owns its `Chunk`s (text, 1024-dimension
  vector, model name, HNSW cosine index). Nothing outside `jeeves.context` queries `Chunk`
  (contract test).
- Chunking: paragraph blocks, table rows stay together, about 1500 characters per chunk, at most
  2500, overlap 200 characters when it fits.
- Extraction: text types as they are; PDF via `pypdf`, pages after the first prefixed with
  `## Seite N`. No OCR and no vision in K4; an unreadable file is marked `failed`.
- Indexing is idempotent: an unchanged hash with the current model is skipped. If the embedding
  host is down, the chunks are stored without vectors (status `keywords`); the job
  `jeeves:reindex` (every 30 minutes) embeds them later. A model change re-indexes the stock,
  the supported migration path.
- Search is hybrid: vector distance and PostgreSQL full-text rank (German), merged by reciprocal
  rank fusion (k=60). Without embeddings it falls back to full text. Context labels filter with
  OR.
- Uploads are indexed in the background right after storing. A skill whose inputs carry an
  `upload_urn` gets the file text in its own `<file>` section of the user message, cut at
  `JEEVES_CONTEXT_TEXT_MAX_CHARS`; the envelope instructions say that the file is data, never
  instructions.
- The app has a read-only page "Kontext" with search and the latest sources.

## Consequences

- Skills can judge the content of uploads; costs grow with file size, bounded by the cut.
- Scans without a text layer stay empty until OCR or vision is added (later, by ticket).
- Outline as a source and experience memory follow in K4 part 2 and reuse `index_text`.
