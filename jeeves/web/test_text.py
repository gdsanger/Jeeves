from django.test import SimpleTestCase

from jeeves.web.templatetags.jeeves_text import render_markdown, result_fields


class MarkdownTests(SimpleTestCase):
    def test_subset_is_rendered(self):
        html = render_markdown(
            "## Fehler\n\nText mit `code` und **fett**.\n\n- eins\n- zwei\n\n"
            "1. a\n\n```\nx < y\n```"
        )
        self.assertIn("<h4>Fehler</h4>", html)
        self.assertIn("<code>code</code>", html)
        self.assertIn("<strong>fett</strong>", html)
        self.assertIn("<ul>\n<li>eins</li>\n<li>zwei</li>\n</ul>", html)
        self.assertIn("<ol>\n<li>a</li>\n</ol>", html)
        self.assertIn("<pre>x &lt; y</pre>", html)

    def test_model_output_cannot_inject_markup(self):
        html = render_markdown('<script>alert(1)</script>\n## <img src=x onerror="y">')
        self.assertNotIn("<script>", html)
        self.assertNotIn("<img", html)
        self.assertIn("&lt;script&gt;", html)

    def test_result_rows(self):
        rows = result_fields({"title": "Kurz", "description": "## A\nB", "n": 3})
        self.assertEqual([r["label"] for r in rows], ["Titel", "Beschreibung", "n"])
        self.assertEqual([r["long"] for r in rows], [False, True, False])
        self.assertEqual(rows[2]["value"], "3")
        self.assertEqual(result_fields(None), [])
