"""Every hand-written ``<input>`` in a template names its type.

The app stylesheet styles text fields by ``type``; an input without one used to
render as a white browser default (commitments, improvement tracking).
"""

import re
from pathlib import Path

from django.test import SimpleTestCase

TEMPLATES = Path(__file__).parent / "templates"
INPUT = re.compile(r"<input\b[^>]*>", re.S)


class TemplateInputTypeTests(SimpleTestCase):
    def test_every_input_has_a_type(self):
        missing = [
            f"{path.relative_to(TEMPLATES)}: {tag[:80]}"
            for path in sorted(TEMPLATES.rglob("*.html"))
            for tag in INPUT.findall(path.read_text(encoding="utf-8"))
            if not re.search(r"\btype=", tag)
        ]
        self.assertEqual(missing, [])

    def test_stylesheet_covers_untyped_inputs(self):
        css = (Path(__file__).parent / "static" / "jeeves" / "app.css").read_text()
        self.assertIn("input:not([type])", css)
