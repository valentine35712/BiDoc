import copy
from pathlib import Path
import shutil
from unittest.mock import Mock,patch
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.db import IntegrityError,transaction
from django.test import Client,SimpleTestCase,override_settings
from PIL import Image,ImageDraw

from documents.models import Document,LayoutReplay,LayoutSnapshot
from documents.reconstruction.schema import LayoutError,canonical,sha256,validate
from documents.reconstruction.workflow import request_reconstruction,snapshot_assets
from documents.review import save_corrections
from documents.services import WorkflowError,finish_deletions,request_deletion
from documents.storage import controlled_path,open_verified
from documents.worker import claim_next,run_attempt
from tests.test_review import ReviewFixture
from tests.test_extraction import evidence_for


class LayoutAnalysisTests(SimpleTestCase):
    def test_explicit_table_accepts_ten_body_rows_and_flags_eleventh(self):
        from documents.reconstruction.analyze import explicit_table
        runs=[]
        for row in range(12):
            for column,value in enumerate(('Description','Qty','Unit price','Amount') if row==0 else ('Item','1','1.00','1.00')):
                x=20+column*140;y=30+row*30
                runs.append({'id':f'{row}-{column}','text':value,'quad':[[x*1000,y*1000],[(x+70)*1000,y*1000],[(x+70)*1000,(y+16)*1000],[x*1000,(y+16)*1000]]})
        self.assertEqual(explicit_table(runs[:44],600,800)['rows'],11)
        self.assertTrue(explicit_table(runs,600,800)['overflow'])

    def test_blank_graphics_only_and_complex_shaping_have_explicit_status(self):
        from documents.reconstruction.analyze import analyze
        from documents.recognition.presentation import FONT_PATH
        with TemporaryDirectory(prefix='bidoc-layout-status-') as directory:
            root=Path(directory)
            for name,content,expected in [('blank',None,'EMPTY'),('graphic',None,'UNSUPPORTED'),('shaping','مرحبا','UNSUPPORTED')]:
                image=Image.new('RGB',(600,800),'white')
                if name!='blank':ImageDraw.Draw(image).rectangle((100,100,200,200),fill='black')
                raster=root/'raster.png';image.save(raster)
                evidence=evidence_for([(200,[(30,content)])] if content else [])
                evidence['raster'].update(width=600,height=800,sha256=sha256(raster.read_bytes()),attempt_id='preparation',page=1)
                identities={'source':{'id':'source','sha256':'a'*64,'mime_type':'image/png'},'raster':evidence['raster'],
                            'recognition':{'attempt_id':'ocr','evidence_asset_id':'evidence','evidence_sha256':'b'*64,'native_asset_sha256':None}}
                out=root/name;out.mkdir()
                with patch('documents.reconstruction.analyze.table_candidates',return_value=[]):
                    data=analyze(raster,raster,evidence,None,None,FONT_PATH,out,identities)
                self.assertEqual(data['status'],expected,name)
                if name!='blank':self.assertTrue(data['reasons'])

    def test_two_columns_read_before_spanning_table_and_footer(self):
        from documents.reconstruction.analyze import reading_structure
        runs=[]
        def word(identity,text,x,y,w=120,h=15):
            runs.append({'id':identity,'text':text,'quad':[[x*1000,y*1000],[(x+w)*1000,y*1000],[(x+w)*1000,(y+h)*1000],[x*1000,(y+h)*1000]]})
        word('heading','HEADING',20,30,500)
        for row in range(8):word('left-'+str(row),'LEFT '+str(row),20,180+28*row);word('right-'+str(row),'RIGHT '+str(row),350,180+28*row)
        word('footer','FOOTER',20,750)
        word('cell-a','Item',20,500);word('cell-b','Value',350,500)
        table={'id':'table-001','box':[20_000,500_000,540_000,40_000],'cells':[{'run_ids':['cell-a']},{'run_ids':['cell-b']}]}
        reasons=[];columns,blocks,order=reading_structure(runs,[table],600,800,reasons)
        self.assertEqual(len(columns),2)
        block_map={block['id']:block for block in blocks}
        ids=[identity for node in order if node['type']=='block' for identity in block_map[node['id']]['run_ids']]
        self.assertEqual(ids,['heading']+['left-'+str(row) for row in range(8)]+['right-'+str(row) for row in range(8)]+['footer'])
        self.assertEqual(order[-2],{'type':'table','id':'table-001'})
        self.assertEqual(reasons,[])

    def test_scanned_colour_graphics_are_preserved_and_not_erased_as_thick_rules(self):
        from documents.reconstruction.analyze import analyze
        from documents.recognition.presentation import FONT_PATH
        with TemporaryDirectory(prefix='bidoc-graphic-test-') as directory:
            root=Path(directory);image=Image.new('RGB',(600,800),'white')
            draw=ImageDraw.Draw(image);draw.rectangle((450,60,540,110),fill=(235,145,25));draw.text((30,200),'HELLO',fill='black')
            raster=root/'raster.png';image.save(raster)
            evidence=evidence_for([(200,[(30,'HELLO')])]);evidence['raster'].update(width=600,height=800,sha256=sha256(raster.read_bytes()))
            identities={'source':{'id':'source','sha256':'a'*64,'mime_type':'image/png'},'raster':{**evidence['raster'],'attempt_id':'source-preparation','page':1},'recognition':{'attempt_id':'ocr','evidence_asset_id':'evidence','evidence_sha256':'b'*64,'native_asset_sha256':None}}
            data=analyze(raster,raster,evidence,None,None,FONT_PATH,root,identities)
            self.assertEqual(data['status'],'SUPPORTED')
            self.assertEqual([word['text'] for word in data['word_units']],['HELLO'])
            self.assertEqual(data['scan_artwork']['source_raster_sha256'],evidence['raster']['sha256'])
            self.assertTrue(data['scan_artwork']['masked_runs'])
            matched=False
            for patch in data['patches']:
                x,y,w,h=[value//1000 for value in patch['box']]
                if x<=450 and y<=60 and x+w>=540 and y+h>=110:
                    with Image.open(root/patch['file']) as cropped:self.assertEqual(cropped.getpixel((470-x,80-y)),(235,145,25))
                    matched=True
            self.assertTrue(matched,'The source logo region was removed by the rule mask.')

    def test_separate_totals_follow_table_before_lower_left_notes(self):
        from documents.reconstruction.analyze import reading_structure
        runs=[]
        def word(identity,x,y,w=120):
            runs.append({'id':identity,'text':identity,'quad':[[x*1000,y*1000],[(x+w)*1000,y*1000],
                [(x+w)*1000,(y+15)*1000],[x*1000,(y+15)*1000]]})
        for row in range(8):word('left-'+str(row),20,180+28*row);word('right-'+str(row),350,180+28*row)
        word('cell-a',20,450);word('cell-b',350,450)
        word('total',350,550);word('notes',20,620)
        table={'id':'table-001','box':[20_000,450_000,540_000,40_000],
               'cells':[{'run_ids':['cell-a']},{'run_ids':['cell-b']}]}
        columns,blocks,order=reading_structure(runs,[table],600,800,[])
        self.assertEqual(len(columns),2)
        by_id={block['id']:block for block in blocks}
        tail=[by_id[node['id']]['run_ids'] for node in order[-2:]]
        self.assertEqual(tail,[['total'],['notes']])


class ReconstructionWorkflowTests(ReviewFixture):
    def create(self):
        self.document.refresh_from_db()
        request_reconstruction(self.document.id,self.owner,self.document.lock_version)
        attempt=claim_next()
        result=run_attempt(attempt)
        attempt.refresh_from_db();self.document.refresh_from_db()
        self.assertTrue(result,attempt.error_code)
        self.assertEqual(attempt.status,'SUCCEEDED',attempt.error_code)
        return LayoutSnapshot.objects.get(attempt=attempt)

    def test_visible_snapshot_pdf_and_approval_are_separate_and_immutable(self):
        self.reviewed()
        financial=self.document.current_revision_id
        original=controlled_path(self.document.assets.get(role='SOURCE').relative_path).read_bytes()
        snapshot=self.create()
        self.assertEqual(self.document.current_revision_id,financial)
        self.assertEqual(self.document.reviewed_revision_id,financial)
        self.assertEqual(snapshot.payload['status'],'SUPPORTED')
        self.assertEqual(len(snapshot.payload['tables']),1)
        assets=snapshot_assets(snapshot)
        self.assertIn('reconstructed.pdf',assets)
        self.assertEqual(snapshot.layout_sha256,sha256(canonical(snapshot.payload)))
        with open_verified(assets['reconstructed.pdf']) as handle:self.assertTrue(handle.read(5).startswith(b'%PDF'))
        self.assertEqual(controlled_path(self.document.assets.get(role='SOURCE').relative_path).read_bytes(),original)
        with self.assertRaises(IntegrityError),transaction.atomic():LayoutSnapshot.objects.filter(pk=snapshot.pk).update(payload={})
        self.save({'supplier':'Later financial correction'})
        snapshot.refresh_from_db()
        self.assertNotIn('Later financial correction',str(snapshot.payload))

    def test_saved_layout_rebuild_has_identical_pdf_and_preview_without_recognition_inputs(self):
        snapshot=self.create()
        before=snapshot_assets(snapshot)
        request_reconstruction(self.document.id,self.owner,self.document.lock_version,snapshot=snapshot)
        attempt=claim_next()
        self.assertEqual(set(attempt.configuration['inputs']),{'layout.json','font.ttf',*[patch['file'] for patch in snapshot.payload['patches']]})
        success=run_attempt(attempt);attempt.refresh_from_db()
        self.assertTrue(success,attempt.error_code)
        replay=LayoutReplay.objects.get(attempt=attempt)
        self.assertEqual(replay.result,{'layout_equal':True,'pdf_equal':True,'preview_equal':True})
        for role,name in (('REC_PDF','reconstructed.pdf'),('REC_PNG','preview.png')):
            self.assertEqual(attempt.assets.get(role=role).sha256,before[name].sha256)
        self.assertEqual(LayoutSnapshot.objects.count(),1)
        with self.assertRaises(IntegrityError),transaction.atomic():LayoutReplay.objects.filter(pk=replay.pk).update(result={})

    def test_source_and_saved_resource_tampering_block_create_or_rebuild(self):
        snapshot=self.create()
        resource=snapshot_assets(snapshot)['font.ttf']
        controlled_path(resource.relative_path).write_bytes(b'changed font')
        with self.assertRaises((WorkflowError,OSError,LayoutError)):
            request_reconstruction(self.document.id,self.owner,self.document.lock_version,snapshot=snapshot)
        source=self.document.assets.get(role='SOURCE')
        controlled_path(source.relative_path).write_bytes(b'changed original')
        with self.assertRaises((WorkflowError,OSError,LayoutError)):
            request_reconstruction(self.document.id,self.owner,self.document.lock_version)

    def test_queued_create_and_rebuild_follow_relocated_private_workspace(self):
        self.document.refresh_from_db()
        request_reconstruction(self.document.id,self.owner,self.document.lock_version)
        self.assertNotIn('path',self.document.attempts.first().configuration['inputs']['source'])
        with TemporaryDirectory(prefix='bidoc-relocated-layout-') as temporary:
            relocated=Path(temporary)/'private';shutil.copytree(self.root,relocated)
            old=self.root.with_name(self.root.name+'-unavailable');self.root.rename(old)
            try:
                with override_settings(BIDOC_DATA_DIR=relocated,FILE_UPLOAD_TEMP_DIR=relocated/'staging'):
                    attempt=claim_next();success=run_attempt(attempt);attempt.refresh_from_db()
                    self.assertTrue(success,attempt.error_code)
                    snapshot=LayoutSnapshot.objects.get(attempt=attempt)
                    self.document.refresh_from_db()
                    request_reconstruction(self.document.id,self.owner,self.document.lock_version,snapshot=snapshot)
                    # Exercise legacy checkpoint jobs too: the old directory is
                    # deliberately unavailable, and must never be opened.
                    attempt=self.document.attempts.first()
                    config=copy.deepcopy(attempt.configuration)
                    for item in config['inputs'].values():
                        item['path']=str(self.root/item.pop('relative_path'));item.pop('asset_id')
                    attempt.configuration=config;attempt.save(update_fields=['configuration'])
                    replay=claim_next();success=run_attempt(replay);replay.refresh_from_db()
                    self.assertTrue(success,replay.error_code)
                    self.assertEqual(LayoutReplay.objects.get(attempt=replay).result,{'layout_equal':True,'pdf_equal':True,'preview_equal':True})
            finally:old.rename(self.root)

    def test_stale_version_and_foreign_owner_cannot_queue_layout(self):
        old_version=self.document.lock_version
        self.save({'notes':'Changed before reconstruction request'})
        with self.assertRaises(WorkflowError):request_reconstruction(self.document.id,self.owner,old_version)
        outsider=get_user_model().objects.create_user('layout-outsider')
        with self.assertRaises(WorkflowError):request_reconstruction(self.document.id,outsider,self.document.lock_version)

    def test_delete_during_reconstruction_waits_for_stop_and_removes_snapshots_and_files(self):
        snapshot=self.create()
        request_reconstruction(self.document.id,self.owner,self.document.lock_version,snapshot=snapshot)
        attempt=claim_next()
        child=Mock(pid=987654321,returncode=None);child.poll.return_value=None
        def cancel():
            self.document.refresh_from_db()
            request_deletion(self.document.id,self.owner,self.document.lock_version)
            finish_deletions();self.assertTrue(Document.objects.filter(pk=self.document.id).exists())
            return True
        with patch('documents.reconstruction.workflow.subprocess.Popen',return_value=child),patch('documents.reconstruction.workflow.stop_child'):
            self.assertFalse(run_attempt(attempt,cancel))
        finish_deletions()
        self.assertFalse(LayoutSnapshot.objects.exists())
        self.assertFalse((self.root/'attempts'/str(self.document.id)).exists())

    def test_layout_contract_rejects_boolean_geometry_foreign_identity_and_unknown_markup(self):
        snapshot=self.create()
        data=copy.deepcopy(snapshot.payload);data['runs'][0]['quad'][0][0]=True
        with self.assertRaises(LayoutError):validate(data)
        data=copy.deepcopy(snapshot.payload);data['script']='<script>alert(1)</script>'
        with self.assertRaises(LayoutError):validate(data)
        with self.assertRaises(LayoutError):validate(snapshot.payload,source={'id':'another source'})
        for field,value in [('cells',None),('cells',{}),('rows',True)]:
            data=copy.deepcopy(snapshot.payload);data['tables'][0][field]=value
            with self.subTest(field=field,value=value),self.assertRaises(LayoutError):validate(data)
        for field,value in [('run_ids',[[1]]),('run_ids','word'),('column',True)]:
            data=copy.deepcopy(snapshot.payload);data['tables'][0]['cells'][0][field]=value
            with self.subTest(field=field,value=value),self.assertRaises(LayoutError):validate(data)

    def test_renderer_version_change_fails_without_replacing_retained_pdf(self):
        from documents.reconstruction.render import render_pdf
        snapshot=self.create();assets=snapshot_assets(snapshot)
        original=controlled_path(assets['reconstructed.pdf'].relative_path).read_bytes()
        data=copy.deepcopy(snapshot.payload);data['versions']['renderer_sha256']='0'*64
        with self.assertRaises(LayoutError) as caught:
            render_pdf(data,controlled_path(assets['font.ttf'].relative_path).parent,self.root/'changed-renderer.pdf')
        self.assertEqual(caught.exception.code,'RECON_RENDERER_CHANGED')
        self.assertFalse((self.root/'changed-renderer.pdf').exists())
        self.assertEqual(controlled_path(assets['reconstructed.pdf'].relative_path).read_bytes(),original)

    def test_owner_csrf_snapshot_routes_and_saved_font_privacy(self):
        snapshot=self.create();assets=snapshot_assets(snapshot)
        url=f'/documents/{self.document.id}/reconstruction/{snapshot.id}/'
        self.assertContains(self.client.get(url),'Download reconstructed PDF')
        self.assertContains(self.client.get(url),'Text and tables')
        csrf=Client(enforce_csrf_checks=True);csrf.force_login(self.owner)
        self.assertEqual(csrf.post(f'/documents/{self.document.id}/reconstruction/',{'version':self.document.lock_version}).status_code,403)
        self.assertEqual(csrf.post(url+'rebuild/',{'version':self.document.lock_version}).status_code,403)
        outsider=get_user_model().objects.create_user('snapshot-outsider');self.client.force_login(outsider)
        self.assertEqual(self.client.get(url).status_code,404)
        self.assertEqual(self.client.get(f'/documents/{self.document.id}/assets/{assets["font.ttf"].id}/').status_code,404)
