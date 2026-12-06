"""Fictional graphic groups, including clipping, transforms and unsafe descendants."""
import copy
from io import BytesIO
from unittest.mock import patch

from django.test import SimpleTestCase
from PIL import Image
import pypdfium2 as pdfium
from pypdfium2 import raw
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from documents.recognition.evidence import RecognitionError
from documents.recognition.layout import validate_layout
from documents.recognition.tesseract import file_hash
from tests import test_pdf_layout


def grouped_pdf(depth=1, child='paths', clipped=False, cover=None):
    stream=BytesIO();canvas=Canvas(stream,pagesize=(300,400),invariant=1,pageCompression=0)
    canvas.beginForm('group-1',0,0,60,45)
    canvas.setFillColorRGB(.1,.6,.3);canvas.rect(0,0,50,30,fill=1,stroke=0)
    if child=='text':
        canvas.setFillColorRGB(0,0,0);canvas.drawString(2,32,'NESTED TEXT')
    elif child=='text-clip':
        text=canvas.beginText(2,10);text.setTextRenderMode(7);text.textOut('CLIP TEXT');canvas.drawText(text)
        canvas.rect(0,0,60,45,fill=1,stroke=0)
    elif child=='image':
        canvas.drawImage(ImageReader(Image.new('RGB',(2,2),'red')),2,32,10,10)
    canvas.endForm()
    for level in range(2,depth+1):
        canvas.beginForm(f'group-{level}',0,0,120,90)
        canvas.saveState();canvas.translate(2,1);canvas.doForm(f'group-{level-1}');canvas.restoreState()
        canvas.endForm()
    canvas.setFillColorRGB(0,0,0);canvas.setFont('Helvetica',12);canvas.drawString(30,350,'Total 123.59')
    canvas.saveState()
    if clipped:
        path=canvas.beginPath();path.rect(70,180,40,65);canvas.clipPath(path,stroke=0)
    canvas.translate(80,200);canvas.rotate(20);canvas.scale(1.5,.8);canvas.doForm(f'group-{depth}')
    canvas.restoreState()
    if cover:
        l,b,r,t=cover
        canvas.beginForm('cover',0,0,r-l+.2,t-b+.2)
        canvas.setFillColorRGB(1,1,1);canvas.rect(0,0,r-l+.2,t-b+.2,fill=1,stroke=0);canvas.endForm()
        canvas.saveState();canvas.translate(l-.1,b-.1);canvas.doForm('cover');canvas.restoreState()
    canvas.showPage();canvas.save();return stream.getvalue()


class NativeGraphicFormTests(SimpleTestCase):
    setUp=test_pdf_layout.NativePdfLayoutTests.setUp
    build=test_pdf_layout.NativePdfLayoutTests.build

    def test_transformed_and_clipped_vector_groups_retain_exact_source_artwork_and_searchable_text(self):
        for depth,clipped in ((1,False),(3,False),(3,True),(8,False)):
            with self.subTest(depth=depth,clipped=clipped):
                layout=self.build(grouped_pdf(depth=depth,clipped=clipped))
                self.assertEqual(layout['state'],'NATIVE',layout['reason'])
                self.assertEqual([run['text'] for run in layout['runs']],['Total 123.59'])
                self.assertEqual(file_hash(self.source),self.source_identity['sha256'])
                self.assertEqual(layout['schema_version'],3)
                proof=layout['verification']['graphic_forms'][0]
                self.assertEqual((proof['forms'],proof['paths'],proof['maximum_depth']),(depth,1,depth))
                with Image.open(self.raster) as source,Image.open(self.artwork) as artwork:
                    region=(0,140,600,800)
                    self.assertEqual(source.crop(region).tobytes(),artwork.crop(region).tobytes())
                    self.assertEqual(artwork.crop((55,70,210,105)).getextrema(),((255,255),)*3)

    def test_nested_text_image_and_overdeep_forms_keep_explicit_fallback(self):
        for source in (grouped_pdf(child='text'),grouped_pdf(depth=3,child='text'),
                       grouped_pdf(child='text-clip'),grouped_pdf(child='image'),grouped_pdf(depth=9)):
            with self.subTest(size=len(source)):
                layout=self.build(source)
                self.assertEqual((layout['state'],layout['reason']),('OCR_ONLY','complex_pdf'))
                self.assertFalse(self.artwork.exists())

    def test_vector_group_cannot_cover_a_digit_and_pass_native_visibility(self):
        self.build(grouped_pdf())
        with pdfium.PdfDocument(self.source) as pdf:
            page=pdf[0];text=page.get_textpage()
            index=next(i for i in range(text.count_chars()) if text.get_text_range(i,1)=='9')
            box=text.get_charbox(index);text.close();page.close()
        layout=self.build(grouped_pdf(cover=box))
        self.assertEqual(layout['state'],'OCR_ONLY')
        self.assertIn(layout['reason'],('text_visibility','render_mismatch'))
        self.assertFalse(self.artwork.exists())

    def test_graphic_proof_is_validated_and_v2_layouts_remain_readable(self):
        layout=self.build(grouped_pdf(depth=2))
        self.assertEqual(layout['state'],'NATIVE',layout['reason'])
        for mutate in (
                lambda x:x['verification'].update(top_level_objects=True),
                lambda x:x['verification']['graphic_forms'][0].update(paths=0),
                lambda x:x['verification']['graphic_forms'][0].update(maximum_depth=9),
                lambda x:x['verification']['graphic_forms'][0].update(object_index=-1),
                lambda x:x['verification']['graphic_forms'].append(copy.deepcopy(x['verification']['graphic_forms'][0]))):
            bad=copy.deepcopy(layout);mutate(bad)
            with self.assertRaises(RecognitionError):validate_layout(bad,self.identity,self.source_identity)
        plain=self.build()
        legacy=copy.deepcopy(plain);legacy.update(schema_version=2,profile='native-text-and-artwork/v2')
        legacy['verification'].update(method='native-character-visibility/v2')
        legacy['verification'].pop('graphic_forms');legacy['verification'].pop('top_level_objects')
        validate_layout(legacy,self.identity,self.source_identity)

    def test_invalid_child_count_and_cycles_decline_without_unbounded_iteration(self):
        self.build(grouped_pdf())
        from documents.recognition.forms import FormProofError,prove_vector_forms
        with pdfium.PdfDocument(self.source) as pdf:
            page=pdf[0]
            try:
                objects=list(page.get_objects(max_depth=0))
                form=next(obj for obj in objects if obj.type==raw.FPDF_PAGEOBJ_FORM)
                with patch.object(raw,'FPDFFormObj_CountObjects',return_value=20_001),patch.object(raw,'FPDFFormObj_GetObject') as get:
                    with self.assertRaises(FormProofError):prove_vector_forms(objects)
                    get.assert_not_called()
                with patch.object(raw,'FPDFFormObj_CountObjects',return_value=1),patch.object(raw,'FPDFFormObj_GetObject',return_value=form.raw):
                    with self.assertRaises(FormProofError):prove_vector_forms(objects)
                with patch.object(raw,'FPDFFormObj_CountObjects',return_value=-1):
                    with self.assertRaises(FormProofError):prove_vector_forms(objects)
                with patch.object(raw,'FPDFFormObj_GetObject',return_value=None):
                    with self.assertRaises(FormProofError):prove_vector_forms(objects)
            finally:page.close()
