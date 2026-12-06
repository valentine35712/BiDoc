from io import StringIO

from django.core.management import call_command,CommandError

from documents.exports import capture,preview
from documents.models import Document,Asset
from documents.reconstruction.workflow import request_reconstruction
from documents.storage import controlled_path
from documents.storage_audit import audit_storage
from documents.worker import worker_lock,claim_next,run_attempt
from tests.test_review import ReviewFixture


class StorageAuditTests(ReviewFixture):
    def test_retained_source_history_layout_and_export_hashes_pass_after_stopping(self):
        self.reviewed()
        request_reconstruction(self.document.id,self.owner,self.document.lock_version)
        self.assertTrue(run_attempt(claim_next()))
        self.document.refresh_from_db()
        capture(self.owner,preview(self.owner,[str(self.document.id)])['token'])
        report=audit_storage()
        self.assertEqual(report['status'],'passed',report)
        self.assertEqual(report['counts']['layouts_verified'],1)
        self.assertEqual(report['counts']['exports_verified'],1)
        self.assertGreater(report['counts']['assets_verified'],5)

    def test_corrupt_file_reports_static_issue_without_echoing_its_path_or_contents(self):
        asset=self.document.assets.get(role='SOURCE')
        controlled_path(asset.relative_path).write_bytes(b'PRIVATE-CANARY-CONTENT')
        report=audit_storage()
        self.assertEqual(report['status'],'needs-attention')
        self.assertIn({'code':'ASSET_INTEGRITY','id':str(asset.id)},report['issues'])
        self.assertNotIn('PRIVATE-CANARY',str(report));self.assertNotIn(asset.relative_path,str(report))

    def test_foreign_revision_reference_is_detected_even_with_valid_database_foreign_key(self):
        foreign=Document.objects.create(owner=self.owner,original_filename='fictional-empty.png',source_sha256='b'*64,
                                        current_revision=self.document.current_revision)
        self.assertIn({'code':'REFERENCE_SCOPE','id':str(foreign.id)},audit_storage()['issues'])
        self.assertIn({'code':'SOURCE_REFERENCE_MISSING_OR_DUPLICATED','id':str(foreign.id)},audit_storage()['issues'])

    def test_expected_rejected_source_purge_is_not_reported_as_corruption_and_worker_lock_blocks_command(self):
        rejected=Document.objects.create(owner=self.owner,original_filename='fictional-rejected.png',source_sha256='a'*64,source_state='REJECTED')
        Asset.objects.create(document=rejected,role='SOURCE',relative_path=f'sources/{rejected.id}/original.png',
                             sha256='a'*64,byte_count=10,mime_type='image/png')
        report=audit_storage();self.assertEqual(report['status'],'passed',report)
        self.assertEqual(report['counts']['rejected_sources_skipped'],1)
        with worker_lock(),self.assertRaisesMessage(CommandError,'Stop the BiDoc'):
            call_command('verify_storage',stdout=StringIO(),stderr=StringIO())
