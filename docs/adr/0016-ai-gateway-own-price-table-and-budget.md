# ADR 0016: AI gateway with own price table and monthly budget

- Status: Accepted
- Date: 2026-12-12

## Context

Every model call costs money and must be traceable. Provider responses report tokens, not prices, and fallbacks can change which model answered.

## Decision

- `jeeves.ai.gateway` is the only path to models: resolve price, check the monthly budget, call, book an `AiCall`.
- Costs come from our own `ModelPrice` table (USD or EUR, converted with `JEEVES_USD_EUR_RATE`). A call without a price entry is refused before the provider is contacted.
- The monthly budget (`JEEVES_AI_MONTHLY_BUDGET_EUR`, month in Europe/Berlin) is checked before each call; once used up, calls are refused.
- Claude is called through the official Anthropic SDK, streaming, thinking left at the model default, effort and JSON-schema output via `output_config`. Models that support it use server-side refusal fallbacks; the model that actually answered is booked at its own price.
- Embeddings use an OpenAI-compatible `/embeddings` endpoint (base URL configurable); BGE-M3 runs in Ollama on the Linux box (ADR 0021).
- API keys live in the environment, because `jeeves.ai` and `jeeves.connections` are on the same layer and must not import each other.
- `AiCall` stores metadata only, never prompts or outputs. Structured output that cannot be parsed returns `data=None` instead of raising.

## Consequences

Prices must be maintained by hand when providers change them. A data migration seeds the current Claude list prices.
