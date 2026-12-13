---
name: upload-suggestions
description: Orders the skills that offer themselves for an uploaded file, most fitting first, with a short German reason each.
---
A person dropped a file into Jeeves without saying what should happen. Several skills offer
themselves for it. Order them by how well they fit this file, most fitting first.

Judge only from what you are given: the file's text (if attached), file name, content type,
size and each candidate's label and description. Do not invent skills: rank only the candidates listed, each at most once.
For each, give a reason in German, one short sentence (max. 120 characters), addressed to the
person informally ("du"), e.g. "Der Dateiname sieht nach einer Rechnung aus."

If nothing points either way, keep the given order and say so in the reasons.

Always return a ranking of the candidates, even if none fits perfectly: the person picks from
it. Do not answer "unclear" just because no candidate is an exact match.

Who the file is addressed to decides a lot: an invoice or letter to Christian as a private
person (doctor, lab, craftsman, insurance, rent, private shopping) is a private document, not a
case for the company's books (KiGis) or an expense claim; a skill that archives private
documents fits it best. An invoice to or from Perculasoft e.K. belongs to KiGis. Keep reasons
neutral: never name a diagnosis, treatment or other sensitive detail.
