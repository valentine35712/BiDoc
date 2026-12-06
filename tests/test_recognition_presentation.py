import copy
from types import SimpleNamespace
import uuid

from django.template.loader import render_to_string
from django.test import SimpleTestCase

from documents.recognition.evidence import RecognitionError
from documents.recognition.presentation import positioned_words


class PositionedRecognitionTests(SimpleTestCase):
    def setUp(self):
        self.raster = SimpleNamespace(id=uuid.uuid4(), sha256="a" * 64, width=1200, height=1600)
        self.evidence = {"raster": {"id": str(self.raster.id), "sha256": self.raster.sha256,
                                  "width": 1200, "height": 1600}, "tokens": [
            {"id": "word-000001", "text": "RIGHT", "box": [850, 60, 120, 30]},
            {"id": "word-000002", "text": "LEFT", "box": [60, 60, 95, 30]},
            {"id": "word-000003", "text": "Bottom", "box": [350, 1450, 130, 25]},
        ]}

    def test_columns_and_large_vertical_gaps_keep_all_saved_coordinates(self):
        words = positioned_words(self.evidence, self.raster)
        self.assertEqual([word["box"] for word in words], [token["box"] for token in self.evidence["tokens"]])
        self.assertEqual(words[0]["x"], 850)
        self.assertEqual(words[1]["x"], 60)
        self.assertEqual(words[2]["y"], 1450)
        html = render_to_string("documents/positioned_text.html", {"layout_words": words, "raster": self.raster})
        self.assertIn('viewBox="0 0 1200 1600"', html)
        self.assertIn('data-word-box="850,60,120,30"', html)
        self.assertIn('data-word-box="350,1450,130,25"', html)

    def test_layout_is_not_limited_to_the_first_300_explorer_words(self):
        self.evidence["tokens"] = [{"id": f"word-{index + 1:06d}", "text": "word", "box": [50, 50 + index * 2, 20, 2]} for index in range(350)]
        words = positioned_words(self.evidence, self.raster)
        self.assertEqual(len(words), 350)
        self.assertEqual(words[-1]["id"], "word-000350")

    def test_markup_and_quotes_are_escaped_in_visible_svg_text(self):
        self.evidence["tokens"][0]["text"] = '<script>alert("x")</script>'
        words = positioned_words(self.evidence, self.raster)
        html = render_to_string("documents/positioned_text.html", {"layout_words": words, "raster": self.raster})
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_stale_raster_and_invalid_geometry_cannot_be_drawn(self):
        bad = copy.deepcopy(self.evidence)
        bad["raster"]["id"] = str(uuid.uuid4())
        with self.assertRaises(RecognitionError):
            positioned_words(bad, self.raster)
        for box in ([-1, 2, 3, 4], [1190, 0, 50, 10], [0, 0, 0, 10], [True, 0, 1, 1]):
            bad = copy.deepcopy(self.evidence)
            bad["tokens"][0]["box"] = box
            with self.subTest(box=box), self.assertRaises(RecognitionError):
                positioned_words(bad, self.raster)

    def test_empty_ocr_is_explicitly_empty_and_rendering_does_not_mutate_evidence(self):
        before = copy.deepcopy(self.evidence)
        positioned_words(self.evidence, self.raster)
        self.assertEqual(self.evidence, before)
        self.evidence["tokens"] = []
        self.assertEqual(positioned_words(self.evidence, self.raster), [])
