import csv
from datetime import timedelta
import hashlib
from io import BytesIO, StringIO
import json
from unittest.mock import patch
import uuid
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db import connection
from django.test import Client, SimpleTestCase
from django.utils import timezone

from documents.exports import RECORD_COLUMNS, ROW_COLUMNS, capture, preview, recover_exports, safe_text
from documents.models import Document, DuplicateCase, ExportItem, ExportRun, RecordRevision
from documents.review import mark_reviewed
from documents.services import WorkflowError, finish_deletions, request_deletion, request_recognition
from documents.storage import controlled_path, open_verified
from tests.pdf_fixtures import financial_pdf
from tests.test_review import ReviewFixture


class TextSafetyTests(SimpleTestCase):
    def test_formula_control_unicode_and_literal_text_contract(self):
        for raw in ('=1+1', ' +SUM(A1:A2)', '-10', '@name', '\t=1', '\ufeff=1', '\u200b@name',
                    '\u202e=1', '\u3000\uff1d1+1', 'line\n=1', 'hello\x00world', 'line\u2028break', '\ud800'):
            with self.subTest(raw=repr(raw)):
                value, reason = safe_text(raw)
                self.assertTrue(value.startswith('text:'))
                self.assertIsNotNone(reason)
                self.assertFalse(any(ord(c) < 32 for c in value))
        for raw in ('000123', 'North Star, "Retail"', 'Café — Harare', '0.00', '92233720368547758.07', 'text:=1', ''):
            self.assertEqual(safe_text(raw), (raw, None))


class ExportWorkflowTests(ReviewFixture):
    def token(self, documents=None):
        result = preview(self.owner, [str(doc.id) for doc in (documents or [self.document])])
        return result['token']

    def archive(self, run):
        with open_verified(run) as handle:
            raw = handle.read()
        archive = ZipFile(BytesIO(raw))
        return archive, list(csv.DictReader(StringIO(archive.read('records.csv').decode()))), list(csv.DictReader(StringIO(archive.read('line_items.csv').decode())))

    def test_capture_contains_reviewed_headers_complete_rows_manifest_and_hashes(self):
        self.reviewed()
        token = self.token()
        run = capture(self.owner, token)
        self.assertEqual(run.status, 'COMPLETE')
        archive, records, rows = self.archive(run)
        self.assertEqual(set(archive.namelist()), {'records.csv', 'line_items.csv', 'manifest.json', 'IMPORT.txt'})
        self.assertEqual(tuple(records[0]), RECORD_COLUMNS)
        self.assertEqual(tuple(rows[0]), ROW_COLUMNS)
        self.assertEqual(records[0]['total'], '13.80')
        self.assertEqual(records[0]['currency'], 'USD')
        self.assertEqual(len(rows), 2)
        self.assertEqual({row['revision_id'] for row in rows}, {records[0]['revision_id']})
        self.assertEqual(run.items.filter(included=True).count(), 1)
        manifest = json.loads(archive.read('manifest.json'))
        self.assertEqual(manifest['records'][0]['extractor_version'], 'geometry-labels/v3')
        self.assertEqual(manifest['csv']['records.csv']['sha256'], hashlib.sha256(archive.read('records.csv')).hexdigest())
        self.assertIn(b'ALL columns', archive.read('IMPORT.txt'))
        self.assertEqual(capture(self.owner, token).id, run.id)
        self.assertEqual(ExportRun.objects.count(), 1)

    def test_preview_requires_review_and_never_silently_drops_blocked_records(self):
        blocked = preview(self.owner, [str(self.document.id)])
        self.assertEqual(blocked['eligible_count'], 0)
        with self.assertRaises(WorkflowError): capture(self.owner, blocked['token'])
        self.reviewed()
        peer = self.peer(financial_pdf().replace(b'A-052', b'B-091'))
        result = preview(self.owner, [str(self.document.id), str(peer.id)])
        self.assertEqual((result['eligible_count'], result['blocked_count']), (1, 1))
        with self.assertRaises(WorkflowError): capture(self.owner, result['token'])
        run = capture(self.owner, result['token'], exclude_blocked=True)
        _, records, _ = self.archive(run)
        self.assertEqual(len(records), 1)
        self.assertEqual(run.snapshot['excluded'][0]['id'], str(peer.id))
        self.assertEqual(run.items.count(), 2)

    def test_partial_line_items_are_header_only_with_optional_states_and_reason(self):
        self.save({'row_status': 'PARTIAL', 'row_reason': 'One cell is unreadable; use header only.', 'document_number': '',
                   'optional_absences_confirmed': 'on', 'absence_reason': 'No identifier printed.'})
        mark_reviewed(self.document.id, self.owner, self.document.lock_version)
        self.document.refresh_from_db()
        run = capture(self.owner, self.token())
        archive, records, rows = self.archive(run)
        self.assertEqual(rows, [])
        self.assertEqual(records[0]['exported_row_count'], '0')
        self.assertEqual(records[0]['document_number'], '')
        self.assertEqual(records[0]['document_number_state'], 'MISSING')
        self.assertIn('unreadable', json.loads(archive.read('manifest.json'))['records'][0]['row_reason'])

    def test_preview_discloses_safe_text_and_keeps_original_record(self):
        self.save({'supplier': '=1+1', 'document_number': '000123', 'rows-0-description': '@account'})
        mark_reviewed(self.document.id, self.owner, self.document.lock_version)
        self.document.refresh_from_db()
        result = preview(self.owner, [str(self.document.id)])
        self.assertEqual({change['column'] for change in result['changes']}, {'supplier', 'description'})
        run = capture(self.owner, result['token'])
        _, records, rows = self.archive(run)
        self.assertEqual(records[0]['supplier'], 'text:=1+1')
        self.assertEqual(records[0]['document_number'], '000123')
        self.assertEqual(rows[0]['description'], 'text:@account')
        self.assertEqual(self.document.current_revision.payload['fields']['supplier']['value'], '=1+1')

    def test_snapshot_is_immutable_and_later_edits_leave_its_bytes_unchanged(self):
        self.reviewed()
        run = capture(self.owner, self.token())
        old_hash = run.sha256
        self.save({'supplier': 'A later saved supplier'})
        run.refresh_from_db()
        self.assertEqual(run.sha256, old_hash)
        _, records, _ = self.archive(run)
        self.assertEqual(records[0]['supplier'], 'North Star Traders')
        with self.assertRaises(IntegrityError), transaction.atomic():
            ExportRun.objects.filter(pk=run.pk).update(snapshot={})
        with self.assertRaises(IntegrityError), transaction.atomic():
            ExportItem.objects.filter(run=run).update(included=False)

    def test_stale_revision_collection_reprocess_and_deleted_selection_reject_capture(self):
        self.reviewed()
        token = self.token()
        self.save({'notes': 'Changed after preview'})
        with self.assertRaises(WorkflowError): capture(self.owner, token)
        mark_reviewed(self.document.id, self.owner, self.document.lock_version)
        self.document.refresh_from_db()
        token = self.token()
        self.peer(financial_pdf().replace(b'A-052', b'B-091'))
        with self.assertRaises(WorkflowError): capture(self.owner, token)
        token = self.token()
        request_recognition(self.document.id, self.owner, self.document.lock_version, confirmed=True)
        with self.assertRaises(WorkflowError): capture(self.owner, token)
        self.document.refresh_from_db()
        token = self.token()
        request_deletion(self.document.id, self.owner, self.document.lock_version)
        with self.assertRaises(WorkflowError): capture(self.owner, token)
        self.assertFalse(ExportRun.objects.exists())

    def test_new_duplicate_and_decision_changes_invalidate_preview(self):
        self.reviewed()
        token = self.token()
        self.peer()
        with self.assertRaises(WorkflowError): capture(self.owner, token)
        token = self.token()
        self.decision(DuplicateCase.objects.get(active=True))
        with self.assertRaises(WorkflowError): capture(self.owner, token)

    def test_confirmed_duplicate_requires_inclusion_even_when_peer_not_selected(self):
        self.reviewed()
        peer = self.peer()
        self.decision(DuplicateCase.objects.get(active=True), 'DUPLICATE')
        mark_reviewed(self.document.id, self.owner, self.document.lock_version)
        self.document.refresh_from_db()
        result = preview(self.owner, [str(self.document.id)])
        self.assertEqual(len(result['duplicates']), 1)
        self.assertFalse(result['duplicates'][0]['both_selected'])
        for kwargs in ({}, {'include_duplicates': True}, {'duplicate_reason': 'Checked'}):
            with self.assertRaises(WorkflowError): capture(self.owner, result['token'], **kwargs)
        run = capture(self.owner, result['token'], include_duplicates=True, duplicate_reason='Explicitly retained for this fictional comparison.')
        self.assertTrue(run.snapshot['include_duplicates'])
        self.assertTrue(run.items.filter(document=peer, included=False).exists())
        peer.refresh_from_db()
        request_deletion(peer.id, self.owner, peer.lock_version)
        run.refresh_from_db()
        self.assertEqual(run.status, 'REVOKED')
        self.assertEqual(self.client.get(f'/documents/exports/{run.id}/download/').status_code, 404)
        finish_deletions()
        self.assertFalse(ExportRun.objects.exists())

    def test_owner_unknown_duplicate_selection_limits_signature_expiry_and_csrf(self):
        self.reviewed()
        token = self.token()
        outsider = get_user_model().objects.create_user('export-outsider')
        for values in ([], [str(uuid.uuid4())], [str(self.document.id)]*2, [str(uuid.uuid4()) for _ in range(101)]):
            with self.assertRaises(WorkflowError): preview(self.owner, values)
        with self.assertRaises(WorkflowError): preview(outsider, [str(self.document.id)])
        with self.assertRaises(WorkflowError): capture(outsider, token)
        with self.assertRaises(WorkflowError): capture(self.owner, token+'tampered')
        with patch('django.core.signing.time.time', return_value=timezone.now().timestamp()+601):
            with self.assertRaises(WorkflowError): capture(self.owner, token)
        csrf = Client(enforce_csrf_checks=True); csrf.force_login(self.owner)
        for url in ('preview', 'capture'):
            self.assertEqual(csrf.post(f'/documents/exports/{url}/', {'documents': self.document.id, 'token': token}).status_code, 403)
        run = capture(self.owner, token)
        self.client.force_login(outsider)
        for url in (f'/documents/exports/{run.id}/', f'/documents/exports/{run.id}/download/'):
            self.assertEqual(self.client.get(url).status_code, 404)
        self.assertNotContains(self.client.get('/documents/exports/'), str(run.id))

    def test_source_tampering_and_bundle_tampering_block_download_or_capture(self):
        self.reviewed()
        token = self.token()
        run = capture(self.owner, token)
        path = controlled_path(run.relative_path)
        path.write_bytes(b'invalid file')
        response = self.client.get(f'/documents/exports/{run.id}/download/')
        self.assertEqual(response.status_code, 409)
        run.refresh_from_db()
        self.assertEqual((run.status, run.error_code), ('FAILED', 'BUNDLE_INTEGRITY'))
        token = self.token()
        source = controlled_path(self.document.assets.get(role='SOURCE').relative_path)
        original = source.read_bytes(); source.write_bytes(original+b'changed')
        with self.assertRaises(WorkflowError): capture(self.owner, token)

    def test_generation_failure_interruption_and_unlink_failure_never_claim_success(self):
        self.reviewed()
        with patch('documents.exports.bundle_bytes', side_effect=OSError('disk failure')):
            run = capture(self.owner, self.token())
        self.assertEqual(run.status, 'FAILED')
        self.assertFalse((self.root/'exports'/str(run.id)).exists())
        self.assertEqual(self.client.get(f'/documents/exports/{run.id}/download/').status_code, 404)
        with patch('documents.exports.generate'):
            interrupted = capture(self.owner, self.token())
        self.assertEqual(interrupted.status, 'GENERATING')
        with patch('documents.exports.timezone.now', return_value=timezone.now()+timedelta(minutes=6)):
            recover_exports()
        interrupted.refresh_from_db()
        self.assertEqual((interrupted.status, interrupted.error_code), ('FAILED', 'INTERRUPTED'))
        complete = capture(self.owner, self.token())
        request_deletion(self.document.id, self.owner, self.document.lock_version)
        with patch('documents.exports.shutil.rmtree', side_effect=OSError('unlink failure')):
            finish_deletions()
        self.assertTrue(Document.objects.filter(pk=self.document.pk, lifecycle='DELETING').exists())
        self.assertEqual(self.client.get(f'/documents/exports/{complete.id}/download/').status_code, 404)
        finish_deletions()
        self.assertFalse(ExportRun.objects.exists())
        self.assertFalse((self.root/'exports'/str(complete.id)).exists())

    def test_deletion_during_generation_cannot_publish_or_recreate_output(self):
        self.reviewed()
        from documents.exports import bundle_bytes
        def delete_during_generation(run, files):
            request_deletion(self.document.id, self.owner, self.document.lock_version)
            finish_deletions()
            return bundle_bytes(run, files)
        with patch('documents.exports.bundle_bytes', side_effect=delete_during_generation):
            with self.assertRaises(WorkflowError): capture(self.owner, self.token())
        self.assertFalse(ExportRun.objects.exists())
        self.assertFalse(list((self.root/'exports').iterdir()))

    def test_final_transaction_recheck_rejects_change_after_file_hashing(self):
        self.reviewed()
        token = self.token()
        from documents.exports import inspect_selection
        def mutate_after_inspection(owner, ids):
            result = inspect_selection(owner, ids)
            self.save({'notes': 'Concurrent writer after evidence verification'})
            return result
        with patch('documents.exports.inspect_selection', side_effect=mutate_after_inspection):
            with self.assertRaises(WorkflowError): capture(self.owner, token)
        self.assertFalse(ExportRun.objects.exists())
        self.assertFalse(list((self.root/'exports').iterdir()))

    def test_legacy_text_only_draft_is_blocked_without_breaking_selection(self):
        parent = self.document.current_revision
        revision = RecordRevision.objects.create(document=self.document, revision_number=2, parent=parent, attempt=parent.attempt,
            payload={'recognition': parent.payload['recognition']}, check_report={})
        Document.objects.filter(pk=self.document.pk).update(current_revision=revision)
        result = preview(self.owner, [str(self.document.id)])
        self.assertEqual(result['eligible_count'], 0)
        self.assertTrue(any('earlier draft' in reason for reason in result['context']['entries'][0]['blockers']))
        self.assertEqual(self.client.get(f'/documents/{self.document.id}/').status_code, 200)

    def test_deleting_record_cannot_enter_a_new_snapshot_as_an_exclusion(self):
        self.reviewed()
        peer = self.peer(financial_pdf().replace(b'A-052', b'B-091'))
        request_deletion(peer.id, self.owner, peer.lock_version)
        with self.assertRaises(WorkflowError): preview(self.owner, [str(self.document.id), str(peer.id)])
        self.assertFalse(ExportRun.objects.exists())
        finish_deletions()
        self.assertFalse(ExportItem.objects.exists())

    def test_snapshot_size_limit_fails_before_commit_or_file_publication(self):
        self.reviewed()
        with patch('documents.exports.MAX_BYTES', 100):
            with self.assertRaises(WorkflowError): capture(self.owner, self.token())
        self.assertFalse(ExportRun.objects.exists())
        self.assertFalse(list((self.root/'exports').iterdir()))

    def test_large_duplicate_context_is_bounded_before_preview_materialization(self):
        self.peer()
        with patch('documents.exports.MAX_DUPLICATE_CONTEXT', 0):
            with self.assertRaises(WorkflowError): self.token()

    def test_file_hashes_and_bundle_generation_are_outside_capture_transaction(self):
        self.reviewed()
        from documents.exports import bundle_bytes
        from documents.storage import open_verified as actual_open
        depth = len(connection.savepoint_ids)
        def verify_outside(asset):
            self.assertEqual(len(connection.savepoint_ids), depth)
            return actual_open(asset)
        def generate_outside(run, files):
            self.assertEqual(len(connection.savepoint_ids), depth)
            return bundle_bytes(run, files)
        with patch('documents.review.open_verified', side_effect=verify_outside), patch('documents.exports.bundle_bytes', side_effect=generate_outside):
            run = capture(self.owner, self.token())
        self.assertEqual(run.status, 'COMPLETE')

    def test_http_preview_capture_download_and_no_store(self):
        self.reviewed()
        response = self.client.post('/documents/exports/preview/', {'documents': [str(self.document.id)]})
        self.assertContains(response, '1 selected · 1 eligible · 0 blocked')
        token = response.context['token']
        response = self.client.post('/documents/exports/capture/', {'token': token})
        self.assertEqual(response.status_code, 302)
        run = ExportRun.objects.get()
        response = self.client.get(f'/documents/exports/{run.id}/download/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/zip')
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
        response.close()
