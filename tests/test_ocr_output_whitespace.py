"""C-API text/TSV consistency: tolerate token-edge spaces, never repair words."""
from django.test import SimpleTestCase

from documents.recognition.evidence import HEADER, RecognitionError, validate_outputs


def evidence(*words):
    rows=[HEADER,'1\t1\t0\t0\t0\t0\t0\t0\t200\t80\t-1\t']
    rows.extend(f'5\t1\t1\t1\t1\t{i}\t{10+(i-1)*60}\t10\t50\t15\t92.1\t{word}'
                for i,word in enumerate(words,1))
    return '\n'.join(rows)+'\n'


class OutputWhitespaceTests(SimpleTestCase):
    def test_engine_edge_spaces_do_not_discard_matching_word_geometry(self):
        # Real Tesseract output added a leading space to QAT-123456.
        tokens=validate_outputs('Vehicle QAT-123456\n',evidence('Vehicle',' QAT-123456 '),200,80)
        self.assertEqual(tokens[1]['text'],'QAT-123456')
        self.assertEqual(tokens[1]['box'],[70,10,50,15])
        self.assertEqual(tokens[1]['confidence'],'92.1')

    def test_same_characters_in_merged_word_box_are_still_rejected(self):
        with self.assertRaises(RecognitionError):
            validate_outputs('Total 10.00',evidence('Total 10.00'),200,80)

    def test_different_digit_or_letter_is_still_rejected(self):
        for text in (' USD00.00',' USD10.00',' USD0.O0',' USD０.00'):
            with self.subTest(text=text),self.assertRaises(RecognitionError):
                validate_outputs('USD0.00',evidence(text),200,80)

    def test_missing_duplicate_and_reordered_tokens_are_still_rejected(self):
        for words in (('Total',),('Total','10.00','10.00'),('10.00','Total')):
            with self.subTest(words=words),self.assertRaises(RecognitionError):
                validate_outputs('Total 10.00',evidence(*words),200,80)

    def test_token_edge_space_does_not_bypass_geometry_validation(self):
        tsv=evidence(' QAT-123456 ').replace('\t50\t15\t','\t500\t15\t')
        with self.assertRaises(RecognitionError):validate_outputs('QAT-123456',tsv,200,80)

    def test_original_raw_token_length_limit_is_still_applied(self):
        with self.assertRaises(RecognitionError) as error:
            validate_outputs('Invoice',evidence(' '*4096+'Invoice'),200,80)
        self.assertEqual(error.exception.code,'OCR_OUTPUT_LIMIT')

    def test_spaced_tsv_and_clean_tsv_have_identical_positioned_ink(self):
        from types import SimpleNamespace
        from documents.recognition.presentation import positioned_words
        raster=SimpleNamespace(id='test-raster',sha256='a'*64,width=200,height=80)
        page={'id':'test-raster','sha256':raster.sha256,'width':200,'height':80}
        clean=evidence('QAT-123456');spaced=evidence(' QAT-123456 ')
        views=[positioned_words({'raster':page,'tokens':validate_outputs('QAT-123456',tsv,200,80)},raster)
               for tsv in (clean,spaced)]
        self.assertEqual(views[0],views[1])
        self.assertIn('\t QAT-123456 \n',spaced)

    def test_parent_requires_normalized_child_token_and_transcript_to_agree(self):
        import hashlib
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import uuid
        from django.test import override_settings
        from documents.extraction import extract
        from documents.models import Asset,ProcessingAttempt
        from documents.recognition.config import ADAPTER_VERSION,MODEL_SHA256
        from documents.recognition.workflow import raster_identity,validate_artifacts

        tsv=evidence('Vehicle',' QAT-123456 ')
        tokens=validate_outputs('Vehicle QAT-123456\n',tsv,200,80)
        provenance={'adapter':ADAPTER_VERSION,'engine':'Tesseract','engine_version':'5.3.4',
                    'model_sha256':MODEL_SHA256,'library_sha256':'f'*64,'language':'eng',
                    'psm':3,'oem':1,'threads':1}
        attempt=ProcessingAttempt(id=uuid.uuid4(),document_id=uuid.uuid4())
        raster=Asset(id=uuid.uuid4(),attempt_id=uuid.uuid4(),width=200,height=80,sha256='e'*64)
        for tamper in (False,True):
            with self.subTest(tamper=tamper),TemporaryDirectory(prefix='bidoc-word-edge-') as temporary:
                root=Path(temporary);workspace=root/'artifacts';workspace.mkdir(mode=0o700)
                saved={'schema_version':1,'raster':raster_identity(raster),'tokens':[dict(t) for t in tokens],
                       'empty':False,'provenance':provenance}
                if tamper:saved['tokens'][1]['text']=' QAT-123456 '
                saved['extraction']=extract(saved)
                artifacts={}
                for name,text in {'text.txt':'Vehicle QAT-123456\n','words.tsv':tsv,'recognition.json':json.dumps(saved)}.items():
                    raw=text.encode();path=workspace/name;path.write_bytes(raw);path.chmod(0o600)
                    artifacts[name]={'bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()}
                with override_settings(BIDOC_DATA_DIR=root):
                    if tamper:
                        with self.assertRaises(RecognitionError):
                            validate_artifacts(attempt,workspace,'artifacts',{'artifacts':artifacts,'provenance':provenance},raster)
                    else:
                        _,checked=validate_artifacts(attempt,workspace,'artifacts',{'artifacts':artifacts,'provenance':provenance},raster)
                        self.assertEqual(checked['tokens'][1]['text'],'QAT-123456')
