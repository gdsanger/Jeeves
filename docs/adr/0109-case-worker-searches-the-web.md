# ADR 0109: The case worker searches the web through research rounds

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0101, ADR 0102, ADR 0087, ADR 0088

## Context

A case about a software subscription (agent run 354, a refund for an annual plan) ended
without an answer: whether the vendor refunds depended on its published terms, and the case
worker could only read Christian's context and the business applications. ADR 0102 left the
web tools out on purpose, because their rules (ADR 0087) say a page is fetched only from the
task's own ledger and ADR 0088 keeps raw web pages and Christian's data out of the same
prompt. Christian asked for the web in the case worker; both tools only read and need no
approval.

## Decision

- **The case worker gets the skill `web-research-round`**, the same skill the web research
  agent uses. It does not get `web_search` or `fetch_page` as tools: `call_tool` still offers
  only MCP connections (ADR 0102).
- **Pages never reach the case worker.** The round reads the pages in its own prompt (the
  `web` context source, no memory, no facts, no actions); the case worker sees only the
  round's result: findings with source URL and quote, open questions, next queries and
  promising URLs. The case's mail, file and findings never share a prompt with a raw page;
  only the question and queries the case worker writes do, and its instructions say to search
  for the public topic and never put names, addresses, numbers or amounts from the case into
  them.
- **Ledger as in ADR 0087, per case task.** A page is fetched only if a search of the same
  case task found it, or Christian typed its https address into the case's `hint`. A link in
  the mail or the file is never fetched; a URL the model invents is refused. Searches are
  priced and booked on the skill run, so the case's cost limit sees them.
- **Rounds are capped by code**: `JEEVES_CASE_WEB_ROUNDS` per case (default 2, 0 switches it
  off). Code recognises a case task by `subject_urn` in its own inputs. A round beyond the
  limit is an error step (`web_limit`) without a model call; every round is one attempt.
- **Findings are data.** They can tell what a vendor's terms say; they never set a recipient,
  project or amount. When the case worker proposes an answer it passes the finding with its
  source through the skill's `hint`. The case file lists the step as "Im Web gesucht" with its
  queries and the pages the case read, as https links from the ledger.

## Consequences

- Cases that hinge on public facts (terms, how-tos, known scams) can be answered with sources.
- A web round costs a search fee and a model call; two rounds per case keep it small.
- A page could still try to steer the round's result; the round is told to flag such pages,
  and every write the case worker proposes goes through rules and approval as before.
