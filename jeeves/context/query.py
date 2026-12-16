"""What a search query is about, by code (ADR 0095).

A person types a question as often as a keyword: "Was habe ich mit der Allianz zu tun?". The
vector search takes the whole sentence (its meaning), but the keyword and literal legs would
require every word, and PostgreSQL's German stopword list keeps "tun" and "gibt": the question
above found no keyword hit at all. ``focus_terms`` drops question and filler words, so the
keyword legs look for "allianz". No model decides this; the list is plain German.

A query that consists only of such words keeps its words (someone may search for "Was ist
das" literally).
"""

from __future__ import annotations

import re

# Articles, pronouns, prepositions, auxiliaries, question and filler words. Lowercase, compared
# after case folding. Kept small on purpose: a word missing here costs a keyword hit at worst,
# a word wrongly listed here loses a search term.
STOPWORDS = frozenset(
    """
    a ab alle allem allen aller alles als also am an andere anderen auch auf aus bei beim bin
    bis bisher bist bitte da dabei dafür damit dann darauf darin darüber das dass davon dazu
    dein deine dem den denen denn der deren des dich die dies diese diesem diesen dieser dieses
    dir doch dort du durch ein eine einem einen einer eines einige einiges es etwa etwas euch
    euer eure für gab gibt gegeben gehabt geht gemacht gewesen gibt's hab habe haben hast hat
    hatte hätte hatten her hier hin hinter ich ihm ihn ihnen ihr ihre im immer in ins ist ja je
    jemals jetzt kann kannst kein keine können könnte man mal mein meine meinem meinen meiner
    meines mich mir mit muss musste nach nicht nichts noch nun nur ob oder ohne schon sehr sei
    seid sein seine sich sie sind so soll sollte sonst über um und uns unser unsere unter viel
    vom von vor war wäre waren warst warum was weil welche welchem welchen welcher welches wem
    wen wenn wer werde werden wie wieder will wir wird wo wobei woher wohin womit worum wozu
    wurde würde wurden zu zum zur zwischen
    tun tue tut getan machen mache macht zeig zeige zeigen finde finden such suche suchen
    gesucht gefunden infos info informationen thema themen bezug bezüglich betreffend
    zusammenhang sachen sache dinge ding irgendwas irgendetwas eigentlich genau bzw usw
    the of and or to in on for with about what who is are do does did have has my me i
    """.split()
)


def query_words(query: str) -> list[str]:
    """The words of a query: case folded, without surrounding quotes and punctuation, at least
    two characters."""
    words = (w.strip("\"'„“”‚‘’«»()[]{}.,;:!?").casefold() for w in (query or "").split())
    return [w for w in words if len(w) >= 2]


def focus_terms(query: str) -> list[str]:
    """The words a query is about: ``query_words`` without question and filler words, in their
    order, each once. Only filler words: all words."""
    words = query_words(query)
    focus = list(dict.fromkeys(w for w in words if w not in STOPWORDS))
    return focus or words


# Search syntax of ``websearch_to_tsquery`` a person may type on purpose: a phrase in quotes,
# an excluded word, an alternative. Such a query goes to the keyword leg as typed.
_SYNTAX = re.compile(r"[\"„“]|(^|\s)-\S|\sor\s", re.IGNORECASE)


def keyword_query(query: str) -> str:
    """The query the full-text leg searches for: the focus terms joined by spaces, or the query
    as typed if it uses search syntax (quotes, ``-word``, ``or``)."""
    if _SYNTAX.search(query or ""):
        return query.strip()
    return " ".join(focus_terms(query))
