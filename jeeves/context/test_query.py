"""What a search query is about (ADR 0095)."""

from django.test import SimpleTestCase

from jeeves.context import query


class FocusTermsTests(SimpleTestCase):
    def test_question_words_are_dropped(self):
        self.assertEqual(query.focus_terms("Was habe ich mit der Allianz zu tun?"), ["allianz"])
        self.assertEqual(
            query.focus_terms("Zeig mir alles zur Kfz-Versicherung vom Auto"),
            ["kfz-versicherung", "auto"],
        )

    def test_keywords_stay_as_typed_and_once(self):
        self.assertEqual(query.focus_terms("RE0061 Hetzner hetzner"), ["re0061", "hetzner"])

    def test_only_filler_words_keep_all_words(self):
        self.assertEqual(query.focus_terms("Was ist das"), ["was", "ist", "das"])
        self.assertEqual(query.focus_terms(""), [])

    def test_keyword_query_keeps_search_syntax(self):
        self.assertEqual(query.keyword_query("Was habe ich mit der Allianz zu tun"), "allianz")
        self.assertEqual(query.keyword_query('"mit der Allianz"'), '"mit der Allianz"')
        self.assertEqual(query.keyword_query("Allianz -Werbung"), "Allianz -Werbung")
        self.assertEqual(query.keyword_query("Allianz or HUK"), "Allianz or HUK")
