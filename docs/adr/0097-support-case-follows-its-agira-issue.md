# ADR 0097: A support case follows its Agira issue

- Status: Accepted
- Date: 2026-12-16
- Refines: ADR 0053, ADR 0057, ADR 0078

## Context

A support case ends, from Jeeves' side, with the proposal "Issue in Agira vorschlagen" (ADR 0057).
After its approval the case did not know which issue it created, and nothing on the case showed
how far the issue got. To answer a customer ("ist das schon behoben?") Christian had to look the
issue up in Agira, and could not see whether it hung on a clarification, a running Agent Queue
job or a missing merge.

## Decision

- **Link by code.** `SupportCase.agira_issue` is the case's own Agira issue. Once the case's
  issue proposal ran, code reads the new item's id from the executed `create_item` action's
  output (`ActionExecution.output["id"]`) and links it (`jeeves.orchestration.support_agira`),
  at the next tracking run or when the case page is opened (a database read, no call). A model
  never names the item. The person may link an existing issue by its number or remove the link;
  removing it changes nothing in Agira. A case with its own issue offers no second issue proposal.
  A case started with an Agira reference (`agira_item`, ADR 0078) follows that item until it
  has its own (`tracked_item`).
- **Status only through Agira's read tool.** Schedule `jeeves:support-agira` (every 10 minutes)
  reads each followed item with `get_item`, only while that tool is classified *read*, and stores
  status, title and Agira's last change on the case. A change of status is appended to a short
  history with the time Jeeves saw it ("so seit"). A failed read keeps the last status and
  records only an error code. Open cases are followed, closed cases until their issue is closed
  in Agira (at most `JEEVES_SUPPORT_AGIRA_DAYS`). The run stops starting reads after its time
  budget; budget plus one read stays below the cluster timeout (contract test). "Jetzt abfragen"
  queues one read for the case; a page view never calls Agira.
- **Where it hangs is built by code at display time** from the stored status and the Agira board
  watches that already run (ADR 0053): a job of the item waiting under `agira-queue` ("Merge
  fehlt", "Überprüfen") means it waits for the person; a running or queued `agira-jobs` job means
  an agent has it; otherwise the status says it (Inbox, Backlog, In Arbeit, Klärung → waits for
  the person, Integriert, Umgesetzt, Bereit für Release, Geschlossen). The queue notice now keeps
  its item id and PR link in `Notice.data` for this. Once the issue is implemented or closed, an
  open case suggests answering the customer or closing the case; nothing happens by itself.
- **Approvals keep ids of large outputs.** A tool output above the stored size (e.g. a created
  item echoing a long description) keeps its short top-level values instead of being dropped, so
  the item id survives.
- The MCP tool `get_support_case` returns the same state (`agira`), read from the database.

## Consequences

- The case shows the issue's status, since when, who has the next move, the job and PR, and a
  link to Agira. The work list shows the status per case.
- One `get_item` call per followed case every 10 minutes. With few open cases this is cheap; the
  batch and budget bound it.
- Setup: classify Agira's `get_item` as *read* (it already is where the support case gathers
  related issues).
- Not done: writing anything to Agira from the case (comments, status), notifying the person on a
  status change (push or "Braucht dich"), and closing the case automatically when the issue
  closes. The person decides when a case is done.
