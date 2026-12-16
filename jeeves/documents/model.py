"""The document model: the one structure between text and an Office file (ADR 0089).

Plain JSON so a skill can deliver it later (stage D2) and code can check it. A document is::

    {"version": 1, "kind": "bericht", "title": "...", "subtitle": "...", "date": "15.12.2026",
     "blocks": [...]}

A letter (``kind: brief``) adds ``recipient`` (address lines) and ``signature``; its ``title`` is
the subject line.

Blocks: ``heading`` (``level`` 1–3, ``text``), ``paragraph`` (``text``), ``list`` (``ordered``,
``items`` of ``{"level": 0|1, "text"}``), ``table`` (``header``, ``rows`` of cells), ``quote``
(``text``), ``code`` (``code``: plain string) and ``page_break``. ``text`` is a list of runs
``{"text", "bold", "italic", "code", "url"}``; ``url`` is kept only for ``https://``. Table
cells are runs too. Everything is text: a renderer never interprets it.
"""

from __future__ import annotations

import re

import jsonschema

VERSION = 1
KINDS = ("bericht", "brief")
MAX_BLOCKS = 3000
MAX_CHARS = 250_000
MAX_TABLE_ROWS = 500
MAX_TABLE_COLUMNS = 12

_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")

_RUN = {
    "type": "object",
    "properties": {
        "text": {"type": "string", "maxLength": 20000},
        "bold": {"type": "boolean"},
        "italic": {"type": "boolean"},
        "code": {"type": "boolean"},
        "url": {"type": "string", "maxLength": 2000},
    },
    "required": ["text"],
    "additionalProperties": False,
}
_RUNS = {"type": "array", "items": _RUN, "maxItems": 500}

SCHEMA = {
    "type": "object",
    "properties": {
        "version": {"const": VERSION},
        "kind": {"enum": list(KINDS)},
        "title": {"type": "string", "minLength": 1, "maxLength": 300},
        "subtitle": {"type": "string", "maxLength": 600},
        "date": {"type": "string", "maxLength": 40},
        # Letters only: the address block and the name under the greeting. The sender, its
        # letterhead and footer come from the brand, never from the document.
        "recipient": {
            "type": "array",
            "maxItems": 10,
            "items": {"type": "string", "maxLength": 200},
        },
        "signature": {"type": "string", "maxLength": 200},
        "blocks": {
            "type": "array",
            "maxItems": MAX_BLOCKS,
            "items": {
                "oneOf": [
                    {
                        "type": "object",
                        "properties": {
                            "type": {"const": "heading"},
                            "level": {"enum": [1, 2, 3]},
                            "text": _RUNS,
                        },
                        "required": ["type", "level", "text"],
                        "additionalProperties": False,
                    },
                    {
                        "type": "object",
                        "properties": {"type": {"enum": ["paragraph", "quote"]}, "text": _RUNS},
                        "required": ["type", "text"],
                        "additionalProperties": False,
                    },
                    {
                        "type": "object",
                        "properties": {
                            "type": {"const": "list"},
                            "ordered": {"type": "boolean"},
                            "items": {
                                "type": "array",
                                "maxItems": 500,
                                "items": {
                                    "type": "object",
                                    "properties": {"level": {"enum": [0, 1]}, "text": _RUNS},
                                    "required": ["level", "text"],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["type", "ordered", "items"],
                        "additionalProperties": False,
                    },
                    {
                        "type": "object",
                        "properties": {
                            "type": {"const": "table"},
                            "header": {
                                "type": "array",
                                "maxItems": MAX_TABLE_COLUMNS,
                                "items": _RUNS,
                            },
                            "rows": {
                                "type": "array",
                                "maxItems": MAX_TABLE_ROWS,
                                "items": {
                                    "type": "array",
                                    "maxItems": MAX_TABLE_COLUMNS,
                                    "items": _RUNS,
                                },
                            },
                        },
                        "required": ["type", "header", "rows"],
                        "additionalProperties": False,
                    },
                    {
                        "type": "object",
                        "properties": {
                            "type": {"const": "code"},
                            "code": {"type": "string", "maxLength": 20000},
                        },
                        "required": ["type", "code"],
                        "additionalProperties": False,
                    },
                    {
                        "type": "object",
                        "properties": {"type": {"const": "page_break"}},
                        "required": ["type"],
                        "additionalProperties": False,
                    },
                ]
            },
        },
    },
    "required": ["version", "kind", "title", "blocks"],
    "additionalProperties": False,
}


class DocumentInvalid(ValueError):
    """The structure does not fit the document model; the message names the first problem."""


def clean_text(text: str) -> str:
    """Characters an Office file cannot hold (control characters) are dropped."""
    return _INVALID_XML.sub("", text)


def safe_url(url: str) -> str:
    """Only ``https://`` survives as a link target; everything else is dropped."""
    url = (url or "").strip()
    return url if url.lower().startswith("https://") and " " not in url else ""


def plain(runs: list[dict]) -> str:
    return "".join(run.get("text", "") for run in runs)


def _chars(value) -> int:
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        return sum(_chars(v) for v in value.values())
    if isinstance(value, list):
        return sum(_chars(v) for v in value)
    return 0


def validate(document: dict) -> dict:
    """Check a document against the schema and the size limits; returns it unchanged."""
    try:
        jsonschema.validate(document, SCHEMA)
    except jsonschema.ValidationError as exc:
        path = "/".join(str(p) for p in exc.absolute_path)
        raise DocumentInvalid(f"{path or 'document'}: {exc.message[:200]}") from None
    if _chars(document) > MAX_CHARS:
        raise DocumentInvalid("document: too much text")
    return document
