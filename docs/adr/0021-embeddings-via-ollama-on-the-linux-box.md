# ADR 0021: Embeddings via Ollama on the Linux box

- Status: Accepted
- Date: 2026-12-12
- Refines: ADR 0010, ADR 0016

## Context

ADR 0010 chose BGE-M3; ADR 0016 left the host open. ADR 0011 rules out local models for judging and classifying.

## Decision

BGE-M3 runs in Ollama on the Linux box and is reached through Ollama's OpenAI-compatible endpoint (`JEEVES_EMBEDDINGS_BASE_URL=http://<host>:11434/v1`, provider `embeddings`, model `bge-m3`). Only embeddings run locally; judging and classifying stay with Claude, so ADR 0011 still holds. The price table books it at 0 EUR so the gateway's "no price, no call" rule keeps working.

## Consequences

Ollama returns dense vectors only (1024 dimensions), not BGE-M3's sparse output. Keyword search uses PostgreSQL full-text search next to pgvector. Changing the model or host later means a re-index.
