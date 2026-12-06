import copy
from pathlib import Path
from tempfile import TemporaryDirectory

from django.test import SimpleTestCase
from PIL import Image
import pypdfium2 as pdfium

from documents.recognition.evidence import RecognitionError
from documents.recognition.layout import build_pdf_layout, validate_layout
from documents.recognition.presentation import native_layout_words
from documents.recognition.tesseract import file_hash
from tests.pdf_fixtures import LAYOUT_CONTENT, make_pdf


class NativePdfLayoutTests(SimpleTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="bidoc-native-layout-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def build(self, content=None):
        self.source, self.raster, self.artwork = [self.root / name for name in ("source.pdf", "raster.png", "artwork.png")]
        self.source.write_bytes(content or make_pdf())
        with pdfium.PdfDocument(self.source) as pdf:
            page = pdf[0]
            bitmap = page.render(scale=2, fill_color=(255, 255, 255, 255))
            image = bitmap.to_pil().convert("RGB")
            image.save(self.raster)
            bitmap.close(); page.close()
        self.identity = {"id": "raster", "sha256": file_hash(self.raster), "width": image.width, "height": image.height}
        self.source_identity = {"id": "source", "sha256": file_hash(self.source), "mime_type": "application/pdf"}
        return build_pdf_layout(self.source, self.raster, self.identity, self.source_identity,
                                {"max_pixels": 20_000_000, "max_words": 20_000}, self.artwork)

    def test_both_vertical_directions_and_colours_are_retained_without_rotating_the_page(self):
        layout = self.build()
        self.assertEqual(layout["state"], "NATIVE", layout["reason"])
        runs = {r["text"]: r for r in layout["runs"]}
        left, right = [runs[name] for name in ("VERTICAL LEFT", "RIGHT LABEL")]
        self.assertLess(left["quad"][1][1], left["quad"][0][1])
        self.assertGreater(right["quad"][1][1], right["quad"][0][1])
        self.assertEqual(left["fill"], "#666666")
        self.assertTrue(all("matrix(" in word["transform"] for word in native_layout_words(layout)))
        self.assertEqual(file_hash(self.source), self.source_identity["sha256"])

    def test_artwork_pixels_match_both_vector_and_bitmap_regions_and_native_text_is_removed(self):
        layout = self.build()
        self.assertEqual(layout["state"], "NATIVE")
        with Image.open(self.raster) as source, Image.open(self.artwork) as artwork:
            region = (375, 155, 505, 265)
            self.assertEqual(source.crop(region).tobytes(), artwork.crop(region).tobytes())
            # Native heading is reconstructed separately; no source text is
            # being hidden behind a second OCR text layer.
            self.assertEqual(artwork.crop((50, 65, 510, 110)).getextrema(), ((255, 255),) * 3)
            self.assertNotEqual(source.crop((50, 65, 510, 110)).getextrema(), ((255, 255),) * 3)

    def test_crop_box_and_page_rotation_map_to_the_normalised_raster(self):
        original = self.build()
        unrotated = next(r for r in original["runs"] if r["text"] == "FICTIONAL ARCHIVE")
        layout = self.build(make_pdf(rotation=90, crop=(10, 20, 290, 380)))
        self.assertEqual(layout["state"], "NATIVE", layout["reason"])
        self.assertEqual((self.identity["width"], self.identity["height"]), (720, 560))
        run = next(r for r in layout["runs"] if r["text"] == "FICTIONAL ARCHIVE")
        # In a clockwise-rotated cropped page, left-to-right text runs down.
        self.assertGreater(run["quad"][1][1], run["quad"][0][1])
        for original_point, rotated_point in zip(unrotated["quad"], run["quad"]):
            self.assertAlmostEqual(rotated_point[0], 760-original_point[1], delta=.001)
            self.assertAlmostEqual(rotated_point[1], original_point[0]-20, delta=.001)

    def test_hidden_covered_clipped_and_image_only_pages_have_explicit_fallback(self):
        for content in (make_pdf(LAYOUT_CONTENT + b"BT /F1 12 Tf 3 Tr 30 40 Td (HIDDEN) Tj ET"),
                        make_pdf(LAYOUT_CONTENT + b"1 1 1 rg 25 340 260 40 re f"),
                        make_pdf(b"q 25 25 10 10 re W n " + LAYOUT_CONTENT + b" Q"),
                        make_pdf(image_only=True)):
            with self.subTest(content_bytes=len(content)):
                layout = self.build(content)
                self.assertEqual(layout["state"], "OCR_ONLY")
                self.assertFalse(self.artwork.exists())

    def test_layout_rejects_changed_source_raster_and_invalid_quadrilaterals(self):
        layout = self.build()
        for mutate in (lambda x: x["source"].update(sha256="f" * 64),
                       lambda x: x["raster"].update(id="another-raster"),
                       lambda x: x["runs"][0].update(quad=[[0, 0]] * 4),
                       lambda x: x["runs"][0].update(quad=[[float("nan"), 0]] * 4),
                       lambda x: x["runs"][0].update(fill='red; display:none')):
            bad = copy.deepcopy(layout)
            mutate(bad)
            with self.assertRaises(RecognitionError):
                validate_layout(bad, self.identity, self.source_identity)

    def test_enclosing_rectangle_and_subpixel_fringe_keep_proven_native_text(self):
        content=b'BT /F1 12 Tf 1 0 0 1 30 200 Tm (8) Tj ET'
        plain=self.build(make_pdf(content));right=plain['runs'][0]['quad'][1][0]/2
        for edge in (right+5,right-.3):
            clipped=f'q 20 190 {edge-20:.6f} 30 re W n '.encode()+content+b' Q'
            layout=self.build(make_pdf(clipped))
            self.assertEqual(layout['state'],'NATIVE',layout['reason'])
            self.assertEqual(layout['runs'][0]['text'],'8')
            verification=layout['verification'];self.assertEqual(verification['verified_characters'],1)
            # PDFium discards an enclosing rectangle as redundant. The fringe
            # case retains a clip and must carry its actual pixel proof.
            self.assertEqual(len(verification['clip_proofs']),int(edge<right))
            if edge<right:
                self.assertGreater(verification['clip_proofs'][0]['solid_ink_pixels'],0)
                self.assertGreater(verification['clip_proofs'][0]['antialias_coverage_changed_pixels'],0)
            self.assertEqual(file_hash(self.source),self.source_identity['sha256'])

    def test_clipped_suffix_punctuation_nonrectangular_and_text_clips_fall_back(self):
        label=b'BT /F1 12 Tf 1 0 0 1 30 200 Tm (120.50) Tj ET'
        contents=[b'q 20 190 24 30 re W n '+label+b' Q',
                  b'q 20 190 m 80 190 l 20 230 l h W n '+label+b' Q',
                  b'q 20 190 60 40 re 40 195 10 20 re W* n '+label+b' Q',
                  b'q BT /F1 12 Tf 7 Tr 30 200 Td (1) Tj ET '+label+b' Q']
        for content in contents:
            with self.subTest(content=content[:35]):
                layout=self.build(make_pdf(content))
                self.assertEqual(layout['state'],'OCR_ONLY')
                self.assertFalse(self.artwork.exists())

    def test_single_covered_character_does_not_hide_inside_page_error_allowance(self):
        content=b''.join(f'BT /F1 9 Tf 30 {100+i*12} Td (PUBLIC DOCUMENT RECORD) Tj ET\n'.encode() for i in range(22))
        content+=b'BT /F1 12 Tf 30 50 Td (Total 1234.59) Tj ET\n'
        self.build(make_pdf(content))
        with pdfium.PdfDocument(self.source) as pdf:
            page=pdf[0];text=page.get_textpage()
            index=next(i for i in range(text.count_chars()) if text.get_text_range(i,1)=='9')
            l,b,r,t=text.get_charbox(index);text.close();page.close()
        covered=content+f'1 1 1 rg {l-.1} {b-.1} {r-l+.2} {t-b+.2} re f'.encode()
        layout=self.build(make_pdf(covered))
        self.assertEqual(layout['state'],'OCR_ONLY')
        self.assertFalse(self.artwork.exists())

    def test_duplicate_overprinted_text_is_not_published_twice_as_visible_native_text(self):
        text=b'BT /F1 12 Tf 30 200 Td (8) Tj ET\n'
        layout=self.build(make_pdf(text*2))
        # PDFium may discard an exact duplicate during parsing. Keeping that
        # single visible character or declining native extraction is safe.
        self.assertIn(layout['state'],('NATIVE','OCR_ONLY'))
        if layout['state']=='NATIVE':self.assertEqual(''.join(run['text'] for run in layout['runs']),'8')

    def test_visibility_proof_validation_and_legacy_layout_compatibility(self):
        layout=self.build();self.assertEqual(layout['state'],'NATIVE')
        legacy=copy.deepcopy(layout);legacy.update(schema_version=1,profile='native-text-and-artwork/v1')
        legacy['verification']={'method':'native-layer-recomposition/v1','text_ink_pixels':100,'different_pixels_over_16':0}
        validate_layout(legacy,self.identity,self.source_identity)
        for mutate in (lambda data:data['verification'].update(verified_characters=True),
                       lambda data:data['verification'].update(verified_characters=0),
                       lambda data:data['verification'].update(method='unverified'),
                       lambda data:data['verification'].update(clip_proofs=[{}])):
            bad=copy.deepcopy(layout);mutate(bad)
            with self.assertRaises(RecognitionError):validate_layout(bad,self.identity,self.source_identity)
