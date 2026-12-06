from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image

from documents.models import LayoutSnapshot
from documents.reconstruction.workflow import request_reconstruction,snapshot_assets
from documents.services import ingest
from documents.storage import controlled_path,open_verified
from documents.worker import claim_next,run_attempt
from tests.test_review import ReviewFixture


class NativeBrandingTests(ReviewFixture):
    def test_large_split_glyph_heading_remains_searchable_and_brand_pixels_remain_exact(self):
        source=(Path(__file__).parent/'fixtures/split-glyph-invoice.pdf').read_bytes()
        document=ingest(self.owner,SimpleUploadedFile('document.pdf',source))
        for expected in ('SOURCE_PREPARATION','DOCUMENT_EXTRACTION'):
            attempt=claim_next();self.assertEqual(attempt.document_id,document.id);self.assertEqual(attempt.kind,expected)
            self.assertTrue(run_attempt(attempt))
        document.refresh_from_db();revision=document.current_revision_id
        request_reconstruction(document.id,self.owner,document.lock_version)
        attempt=claim_next();self.assertTrue(run_attempt(attempt))
        snapshot=LayoutSnapshot.objects.get(attempt=attempt);assets=snapshot_assets(snapshot)
        self.assertIn('Invoice',[word['text'] for word in snapshot.payload['word_units']],
                      'The large o/e glyphs were incorrectly converted into source artwork.')
        logo=(70,70,155,155);matched=False
        raster=document.assets.get(role='RASTER')
        with Image.open(controlled_path(raster.relative_path)) as image:expected_pixels=image.convert('RGB').crop(logo).tobytes()
        for patch in snapshot.payload['patches']:
            if patch['kind']!='SOURCE_REGION':continue
            x,y,w,h=[value//1000 for value in patch['box']]
            if x<=logo[0] and y<=logo[1] and x+w>=logo[2] and y+h>=logo[3]:
                with Image.open(controlled_path(assets[patch['file']].relative_path)) as image:
                    self.assertEqual(image.convert('RGB').crop((logo[0]-x,logo[1]-y,logo[2]-x,logo[3]-y)).tobytes(),expected_pixels)
                matched=True
        self.assertTrue(matched,'The actual compact logo was not retained from the source.')
        with open_verified(document.assets.get(role='SOURCE')) as handle:self.assertEqual(handle.read(),source)
        document.refresh_from_db();self.assertEqual(document.current_revision_id,revision)
