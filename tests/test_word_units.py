import copy
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from PIL import ImageFont

from documents.recognition.presentation import FONT_PATH
from documents.reconstruction.words import units_for
from documents.reconstruction.presentation import semantic_nodes
from documents.reconstruction.schema import LayoutError,validate
from documents.reconstruction.workflow import request_reconstruction,snapshot_assets
from documents.models import LayoutSnapshot
from documents.services import ingest
from documents.storage import open_verified
from documents.worker import claim_next,run_attempt
from tests.test_review import ReviewFixture


class WordUnitTests(SimpleTestCase):
    def test_generated_space_boundaries_group_letters_without_mutating_glyphs(self):
        runs=[]
        for position,(char,index) in enumerate(zip('ItemPrice',[0,1,2,3,5,6,7,8,9])):
            x=position*12_000
            runs.append({'id':f'run-{position}','text':char,'quad':[[x,0],[x+10_000,0],[x+10_000,20_000],[x,20_000]],
                         'fill':'#000000','origin':'NATIVE','source_ids':[f'native-{position:06d}:{index}:{index}']})
        original=copy.deepcopy(runs);units,limited=units_for(runs,ImageFont.truetype(str(FONT_PATH),1000))
        self.assertEqual([unit['text'] for unit in units],['Item','Price'])
        self.assertFalse(limited);self.assertEqual(runs,original)
        self.assertEqual(units[0]['run_ids'],['run-0','run-1','run-2','run-3'])


class WordUnitWorkflowTests(ReviewFixture):
    def test_character_objects_become_whole_pdf_words_and_semantic_text(self):
        from reportlab.pdfgen.canvas import Canvas
        from reportlab.pdfbase.pdfmetrics import stringWidth
        stream=BytesIO();pdf=Canvas(stream,pagesize=(400,300),invariant=1);pdf.setFont('Helvetica',30);x=30
        for char in 'WORD NEXT':
            pdf.drawString(x,200,char);x+=stringWidth(char,'Helvetica',30)
        pdf.showPage();pdf.save()
        doc=ingest(self.owner,SimpleUploadedFile('opaque.pdf',stream.getvalue()))
        self.assertTrue(run_attempt(claim_next()));self.assertTrue(run_attempt(claim_next()));doc.refresh_from_db()
        request_reconstruction(doc.id,self.owner,doc.lock_version);attempt=claim_next();success=run_attempt(attempt);attempt.refresh_from_db()
        self.assertTrue(success,attempt.error_code)
        snapshot=LayoutSnapshot.objects.get(attempt=attempt);data=snapshot.payload
        self.assertEqual(data['schema_version'],3)
        self.assertEqual([word['text'] for word in data['word_units']],['WORD','NEXT'])
        self.assertGreater(len(data['runs']),len(data['word_units']))
        self.assertIn('WORD NEXT',' '.join(node.get('text','') for node in semantic_nodes(data)))
        import pypdfium2 as pdfium
        with open_verified(snapshot_assets(snapshot)['reconstructed.pdf']) as handle,pdfium.PdfDocument(handle.read()) as document:
            page=document[0];textpage=page.get_textpage()
            try:self.assertIn('WORD NEXT',textpage.get_text_range())
            finally:textpage.close();page.close()
        bad=copy.deepcopy(data);bad['word_units'][0]['text']='invented text'
        with self.assertRaises(LayoutError):validate(bad)
        bad=copy.deepcopy(data)
        for point in bad['word_units'][0]['quad']:point[0]+=1000
        bad['word_units'][0]['box'][0]+=1000
        with self.assertRaises(LayoutError):validate(bad)
