"""German time words to a date, by code (ADR 0120). The model only copies the words.

``resolve(expression, message_at)`` returns ``(day, state)``: ``state`` is ``none`` (no time
words), ``resolved`` or ``ambiguous``. Relative words count from the mail's date in
Europe/Berlin, never from today. Anything not clearly one day is ambiguous and goes to the
person ("demnächst", "nächste Woche", a weekday on that same weekday).
"""

from __future__ import annotations

import calendar
import re
from datetime import date, timedelta

from django.utils import timezone

NONE, RESOLVED, AMBIGUOUS = "none", "resolved", "ambiguous"

WEEKDAYS = {
    "montag": 0,
    "dienstag": 1,
    "mittwoch": 2,
    "donnerstag": 3,
    "freitag": 4,
    "samstag": 5,
    "sonntag": 6,
}
NUMBERS = {"einem": 1, "einen": 1, "einer": 1, "zwei": 2, "drei": 3, "vier": 4, "fünf": 5}
VAGUE = (
    "demnächst",
    "bald",
    "zeitnah",
    "zeitig",
    "baldmöglichst",
    "asap",
    "sobald",
    "in kürze",
    "kürze",
    "später",
    "irgendwann",
    "nächste woche",
    "nächsten woche",
    "kommende woche",
    "kommenden woche",
    "nächsten tagen",
    "kommenden tagen",
)


def _message_day(message_at) -> date:
    if message_at is None:
        return timezone.localdate()
    if isinstance(message_at, date) and not hasattr(message_at, "hour"):
        return message_at
    return timezone.localtime(message_at).date()


def _explicit(text: str, base: date) -> date | None | str:
    match = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", text)
    if match:
        year, month, day = (int(g) for g in match.groups())
    else:
        match = re.search(r"\b(\d{1,2})\.\s?(\d{1,2})\.(\d{2,4})?", text)
        if not match:
            return None
        day, month = int(match.group(1)), int(match.group(2))
        year_text = match.group(3)
        if year_text:
            year = int(year_text) + (2000 if len(year_text) == 2 else 0)
        else:
            year = base.year
            try:
                if date(year, month, day) < base:
                    year += 1  # "am 5.1." written in December
            except ValueError:
                return AMBIGUOUS
    try:
        return date(year, month, day)
    except ValueError:
        return AMBIGUOUS


def resolve(expression: str, message_at) -> tuple[date | None, str]:
    text = " ".join(str(expression or "").lower().split())
    if not text:
        return None, NONE
    base = _message_day(message_at)
    explicit = _explicit(text, base)
    if explicit == AMBIGUOUS:
        return None, AMBIGUOUS
    if isinstance(explicit, date):
        return explicit, RESOLVED
    if "übermorgen" in text:
        return base + timedelta(days=2), RESOLVED
    if "morgen" in text and "morgens" not in text:
        return base + timedelta(days=1), RESOLVED
    if re.search(r"\bheute\b", text):
        return base, RESOLVED
    match = re.search(
        r"\bin (\d+|einem|einen|einer|zwei|drei|vier|fünf) (tag|tagen|woche|wochen)\b", text
    )
    if match:
        count = match.group(1)
        number = int(count) if count.isdigit() else NUMBERS[count]
        days = number * (7 if match.group(2).startswith("woche") else 1)
        return base + timedelta(days=days), RESOLVED
    if "ende der woche" in text or "ende dieser woche" in text or "wochenende" in text:
        friday = base + timedelta(days=(4 - base.weekday()) % 7)
        return (friday, RESOLVED) if friday >= base else (None, AMBIGUOUS)
    if "ende nächster woche" in text or "ende der nächsten woche" in text:
        friday = base + timedelta(days=(4 - base.weekday()) % 7 + 7)
        return friday, RESOLVED
    if "monatsende" in text or "ende des monats" in text or "ende dieses monats" in text:
        return date(base.year, base.month, calendar.monthrange(base.year, base.month)[1]), RESOLVED
    if any(word in text for word in VAGUE):
        return None, AMBIGUOUS
    for name, weekday in WEEKDAYS.items():
        if re.search(rf"\b{name}\b", text):
            ahead = (weekday - base.weekday()) % 7
            if ahead == 0:
                return None, AMBIGUOUS  # "bis Freitag" written on a Friday: today or next week?
            if "nächsten" in text or "kommenden" in text:
                ahead += 7 if ahead < 3 else 0
            return base + timedelta(days=ahead), RESOLVED
    return None, AMBIGUOUS
