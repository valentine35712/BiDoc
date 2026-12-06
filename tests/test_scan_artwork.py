import copy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase
from PIL import Image,ImageDraw,ImageFont

from documents.recognition.presentation import FONT_PATH
from documents.reconstruction.analyze import analyze
from documents.reconstruction.scan_artwork import build_artwork
from documents.reconstruction.schema import LayoutError,run_box,sha256,validate,validate_scan_evidence
from tests.test_extraction import evidence_for


class ScanArtworkTests(SimpleTestCase):
    def setUp(self):
        self.font=ImageFont.truetype(str(FONT_PATH),22)

    def word(self,image,text,x,y,identity,padding=0,fill='#14213d'):
        draw=ImageDraw.Draw(image);draw.text((x,y),text,font=self.font,fill=fill)
        l,t,r,b=draw.textbbox((x,y),text,font=self.font)
        return {'id':identity,'text':text,'quad':[[l*1000,(t-padding)*1000],[r*1000,(t-padding)*1000],
                [r*1000,(b+padding)*1000],[l*1000,(b+padding)*1000]],'origin':'OCR','source_ids':[identity]}

    def analyze(self,image,evidence,root):
        raster=root/'source.png';image.save(raster);width,height=image.size
        evidence['raster'].update(width=width,height=height,sha256=sha256(raster.read_bytes()))
        identities={'source':{'id':'source','sha256':sha256(raster.read_bytes()),'mime_type':'image/png'},
                    'raster':evidence['raster'],'recognition':{'attempt_id':'ocr','evidence_asset_id':'evidence',
                        'evidence_sha256':'b'*64,'native_asset_sha256':None}}
        with patch('documents.reconstruction.analyze.table_candidates',return_value=[]):
            return analyze(raster,raster,evidence,None,None,FONT_PATH,root,identities)

    def test_many_coloured_words_remain_text_and_source_logo_pixels_survive(self):
        image=Image.new('RGB',(800,1000),'white');draw=ImageDraw.Draw(image)
        draw.rounded_rectangle((650,30,729,109),radius=12,fill='#14213d')
        draw.text((670,54),'AC',font=self.font,fill='white')
        draw.line((20,140,780,140),fill='#eeeeee',width=1)
        runs=[self.word(image,'Word',25+column*125,200+row*65,f'w-{row}-{column}') for row in range(8) for column in range(6)]
        original=sha256(image.tobytes())
        with TemporaryDirectory() as temporary:
            selected,artifact,metadata,reasons=build_artwork(image,runs,image,1,Path(temporary),'a'*64)
            self.assertEqual([run['text'] for run in selected],['Word']*48)
            self.assertEqual(artifact['kind'],'SCANNED_ARTWORK')
            self.assertEqual(len(metadata['masked_runs']),48)
            with Image.open(Path(temporary)/artifact['file']) as saved:
                self.assertEqual(saved.crop((650,30,730,110)).tobytes(),image.crop((650,30,730,110)).tobytes())
                self.assertEqual(saved.getpixel((400,140)),(238,238,238))
            self.assertEqual(sha256(image.tobytes()),original)

    def test_white_heading_uses_its_source_ink_height_and_keeps_original_box(self):
        image=Image.new('RGB',(800,1000),'white');ImageDraw.Draw(image).rectangle((20,300,780,360),fill='#14213d')
        run=self.word(image,'RATE',450,310,'rate',padding=8,fill='white')
        with TemporaryDirectory() as temporary:
            selected,_,metadata,_=build_artwork(image,[run],image,1,Path(temporary),'a'*64)
            self.assertEqual(len(selected),1)
            self.assertEqual(selected[0]['fill'],'#ffffff')
            self.assertLess(run_box(selected[0])[3],run_box(run)[3]-12_000)
            self.assertEqual(metadata['masked_runs'][0]['source_box'],run_box(run))
            self.assertGreater(run_box(selected[0])[2]/run_box(selected[0])[3],2)

    def test_unrecognised_text_and_tall_labels_are_preserved_with_partial_status(self):
        image=Image.new('RGB',(600,800),'white');draw=ImageDraw.Draw(image)
        draw.text((30,200),'HELLO',font=self.font,fill='black')
        draw.text((30,260),'MISSING',font=self.font,fill='black')
        draw.rectangle((450,250,460,350),fill='black')
        evidence=evidence_for([(200,[(30,'HELLO')]),(250,[(450,'RECEIPT')])])
        evidence['tokens'][1]['box']=[450,250,11,101]
        with TemporaryDirectory() as temporary:
            root=Path(temporary);data=self.analyze(image,evidence,root)
            self.assertIn(data['status'],('PARTIAL','UNSUPPORTED'))
            self.assertIn('rotated_or_tall_ocr_region_preserved_as_source',[reason['code'] for reason in data['reasons']])
            self.assertTrue(data['scan_artwork']['unclassified_regions'])
            with Image.open(root/'patch-000.png') as saved:
                self.assertEqual(saved.crop((30,260,150,290)).tobytes(),image.crop((30,260,150,290)).tobytes())
                self.assertEqual(saved.getpixel((455,300)),(0,0,0))

    def test_blank_source_does_not_render_hallucinated_ocr_and_forged_boxes_fail(self):
        evidence=evidence_for([(200,[(30,'HELLO')])]);image=Image.new('RGB',(600,800),'white')
        with TemporaryDirectory() as temporary:
            data=self.analyze(image,evidence,Path(temporary))
            self.assertEqual(data['word_units'],[])
            self.assertIn('recognised_word_has_no_source_ink',[reason['code'] for reason in data['reasons']])
        ImageDraw.Draw(image).text((30,200),'HELLO',font=self.font,fill='black')
        with TemporaryDirectory() as temporary:
            data=self.analyze(image,evidence,Path(temporary));validate(data);validate_scan_evidence(data,evidence)
            forged=copy.deepcopy(data);forged['scan_artwork']['source_raster_sha256']='f'*64
            with self.assertRaises(LayoutError):validate(forged)
            forged=copy.deepcopy(data);forged['scan_artwork']['masked_runs'][0]['source_box'][2]+=1000
            with self.assertRaises(LayoutError):validate_scan_evidence(forged,evidence)
            forged=copy.deepcopy(data);forged['runs'][0]['text']='OTHER'
            with self.assertRaises(LayoutError):validate_scan_evidence(forged,evidence)
