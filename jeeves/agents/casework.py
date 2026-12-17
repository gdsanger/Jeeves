"""Case file for agents that work a case to its end (ADR 0101).

An agent with ``case_file: true`` gets more than "run a skill or finish": it keeps hypotheses,
judges after every step what that step brought, and may read the context itself (search it,
read one source). Code keeps the case file and the limits:

- **Attempts**: one step is one attempt, ``JEEVES_CASE_MAX_ATTEMPTS`` clamped to 5..10. When
  none are left the model may only finish; anything else ends the case as given up.
- **Stall**: two steps in a row that brought nothing end the case as given up. The same step
  with the same inputs is never run twice; it is recorded as skipped and counts as no finding.
- **Reads** go only through ``jeeves.context`` (search, text of one source). They write
  nothing, so they need no approval and are safe to repeat after a crash.

Everything here is code applying what the model judged; the model never writes, never sets a
target, and its hypotheses never touch approvals or categories.
"""

from __future__ import annotations

import json

from django.conf import settings

from jeeves.context import service as context
from jeeves.core.urn import URN, InvalidURN

ATTEMPTS_MIN, ATTEMPTS_MAX = 5, 10
HYPOTHESES_MAX = 6
STATEMENT_MAX = 300
EVIDENCE_MAX = 500
FINDING_MAX = 1000
QUERY_MAX = 300
SEARCH_HITS = 5
HIT_TEXT = 600
STALL_AFTER = 2

STATUSES = ("open", "confirmed", "rejected")
CONFIDENCES = ("low", "medium", "high")
OUTCOMES = ("solved", "partial", "gave_up")
READ_KINDS = ("search", "read")

CASE_RULES = """
## How you work a case (Jeeves)

You do not sort the case into a drawer and stop. You try to solve it, like someone working
on a problem: form hypotheses about what the case is and what it needs, test them with the
means you have, and keep what each step showed.

In every answer:
- "hypotheses": the full current list (at most six), each with a short "key" (H1, H2 …), the
  "statement", its "status" (open, confirmed, rejected), your "confidence" (low, medium, high)
  and the "evidence" that moved it. Keep keys stable between answers.
- "finding": what the previous step showed, in one or two German sentences ("" before the
  first step), and "last_step_useful": "yes" if it brought something new, "no" if not,
  "n/a" before the first step.

Then choose exactly one action:
- "run_skill": as described above. Skills that change something only *propose*; Christian
  approves whatever reaches the outside (a mail, an issue, a booking, deleting).
- "search_context": search Christian's context (mails, files, Outline, earlier cases) with
  "query". Use it to test a hypothesis: earlier mails from the sender, a known invoice, a
  known product, a similar case.
- "read_source": read one source from a search hit or the task by its "source_urn".
- "finish": with "outcome" "solved" (the case is solved or its solution is proposed),
  "partial" (part is proposed, say in the summary what is open) or "gave_up" (no hypothesis
  held; say in the summary what you tried). "summary" in German, two or three sentences.

Pick the step that best separates your hypotheses. Do not repeat a step with the same
inputs; it is not run again. When "attempts_left" is 0 you must finish. Two steps in a row
without anything new end the case. Hypotheses guide you, they never decide a recipient, a
project or whether something needs approval.
""".strip()

DECISION_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": ["run_skill", "search_context", "read_source", "finish"],
        },
        "skill": {"type": "string"},
        "inputs_json": {"type": "string"},
        "query": {"type": "string"},
        "source_urn": {"type": "string"},
        "hypotheses": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "statement": {"type": "string"},
                    "status": {"type": "string", "enum": list(STATUSES)},
                    "confidence": {"type": "string", "enum": list(CONFIDENCES)},
                    "evidence": {"type": "string"},
                },
                "required": ["key", "statement", "status", "confidence", "evidence"],
                "additionalProperties": False,
            },
        },
        "finding": {"type": "string"},
        "last_step_useful": {"type": "string", "enum": ["yes", "no", "n/a"]},
        "outcome": {"type": "string", "enum": [*OUTCOMES, ""]},
        "status": {"type": "string", "enum": ["ok", "unclear"]},
        "summary": {"type": "string"},
        "reasoning": {"type": "string"},
    },
    "required": [
        "action",
        "skill",
        "inputs_json",
        "query",
        "source_urn",
        "hypotheses",
        "finding",
        "last_step_useful",
        "outcome",
        "status",
        "summary",
        "reasoning",
    ],
    "additionalProperties": False,
}


def attempt_limit(max_steps: int) -> int:
    """Attempts per case: the setting, clamped to 5..10. ``max_steps`` of the agent counts only
    if the setting is missing."""
    value = getattr(settings, "JEEVES_CASE_MAX_ATTEMPTS", None) or max_steps
    return max(ATTEMPTS_MIN, min(ATTEMPTS_MAX, int(value)))


def _short(value, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def parse(data: dict) -> dict | None:
    """The case-specific part of a decision; ``None`` if unusable. Never raises."""
    action = data.get("action")
    if action == "search_context":
        query = _short(data.get("query"), QUERY_MAX)
        if not query:
            return None
        return {**data, "query": query}
    if action == "read_source":
        urn = str(data.get("source_urn") or "").strip()
        try:
            URN.parse(urn)
        except InvalidURN:
            return None
        return {**data, "source_urn": urn}
    if action == "finish" and data.get("outcome") not in OUTCOMES:
        # The model forgot the outcome: its status still says whether it solved the case.
        return {**data, "outcome": "solved" if data.get("status") == "ok" else "gave_up"}
    return data


def merge_hypotheses(current: list, proposed: list, *, step: int | None) -> list:
    """The model's list, with a history kept by code: every change of status or confidence is
    noted with the step that led to it. Bounded; unknown values are dropped."""
    by_key = {h.get("key"): h for h in current or [] if isinstance(h, dict)}
    merged = []
    for item in (proposed or [])[:HYPOTHESES_MAX]:
        if not isinstance(item, dict):
            continue
        key = _short(item.get("key"), 10)
        statement = _short(item.get("statement"), STATEMENT_MAX)
        status, confidence = item.get("status"), item.get("confidence")
        if not key or not statement or status not in STATUSES or confidence not in CONFIDENCES:
            continue
        before = by_key.get(key) or {}
        history = list(before.get("history") or [])
        if (before.get("status"), before.get("confidence")) != (status, confidence):
            history.append(
                {
                    "step": step,
                    "status": status,
                    "confidence": confidence,
                    "evidence": _short(item.get("evidence"), EVIDENCE_MAX),
                }
            )
        merged.append(
            {
                "key": key,
                "statement": statement,
                "status": status,
                "confidence": confidence,
                "history": history,
            }
        )
    return merged


def assess_last_step(steps: list, decision: dict) -> list:
    """Write the model's judgement of the previous step onto it. A step that failed or was
    skipped never counts as useful."""
    if not steps:
        return steps
    steps = list(steps)
    last = dict(steps[-1])
    if "useful" in last:
        return steps
    useful = decision.get("last_step_useful") == "yes"
    if last.get("status") in ("error", "skipped"):
        useful = False
    last["finding"] = _short(decision.get("finding"), FINDING_MAX)
    last["useful"] = useful
    steps[-1] = last
    return steps


def stalled(steps: list) -> bool:
    """Two judged steps in a row without anything new."""
    judged = [s for s in steps if "useful" in s]
    return len(judged) >= STALL_AFTER and not any(s["useful"] for s in judged[-STALL_AFTER:])


def signature(step: dict) -> str:
    """What makes two steps the same attempt."""
    kind = step.get("kind", "skill")
    if kind == "search":
        return f"search:{step.get('query', '').casefold()}"
    if kind == "read":
        return f"read:{step.get('source_urn', '')}"
    return "skill:{}:{}".format(
        step.get("skill", ""), json.dumps(step.get("inputs") or {}, sort_keys=True)
    )


def is_repeat(steps: list, step: dict) -> bool:
    mark = signature(step)
    return any(signature(s) == mark for s in steps if s.get("status") != "skipped")


def read(step: dict, *, run_urn) -> tuple[str, dict]:
    """Run a read step through the context service. Returns ``(status, result)``."""
    if step.get("kind") == "search":
        hits = context.search(step["query"], limit=SEARCH_HITS, run_urn=run_urn)
        return (
            "ok" if hits else "empty",
            {
                "hits": [
                    {
                        "source_urn": hit.source_urn,
                        "title": hit.title,
                        "kind": hit.kind,
                        "text": _short(hit.text, HIT_TEXT),
                    }
                    for hit in hits
                ]
            },
        )
    urn = step["source_urn"]
    text = context.text_for(urn, max_chars=settings.JEEVES_CASE_READ_MAX_CHARS)
    if not text:
        return "empty", {"source_urn": urn, "text": ""}
    return "ok", {"source_urn": urn, "title": context.title_for(urn), "text": text}


def observation(step: dict) -> dict:
    keys = (
        "index",
        "kind",
        "skill",
        "inputs",
        "query",
        "source_urn",
        "status",
        "result",
        "reasoning",
        "proposal",
        "finding",
        "useful",
    )
    return {k: step[k] for k in keys if k in step}


def hypotheses_for_model(hypotheses: list) -> list:
    return [{k: h.get(k) for k in ("key", "statement", "status", "confidence")} for h in hypotheses]
