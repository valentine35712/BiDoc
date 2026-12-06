import copy
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import uuid

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import Client, TestCase, override_settings
from django.core.management import call_command
from io import StringIO

from documents.duplicates import decide, reconcile
from documents.forms import CorrectionForm, LineItemFormSet
from documents.models import Document, DuplicateCase, RecordRevision, ReviewEvent
from documents.review import acknowledge, form_initial, mark_reviewed, review_state, save_corrections
from documents.services import WorkflowError, finish_deletions, ingest, request_deletion, request_recognition
from documents.storage import controlled_path
from documents.worker import claim_next, run_attempt
from tests.pdf_fixtures import financial_pdf


@override_settings(BIDOC_AUTO_OCR=True, STORAGES={"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class ReviewFixture(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.seed = TemporaryDirectory(prefix="bidoc-review-seed-")
        cls.addClassCleanup(cls.seed.cleanup)
        cls.seed_path = Path(cls.seed.name)
        for folder in ("sources", "attempts", "staging"):
            (cls.seed_path/folder).mkdir(mode=0o700)
        cls.owner = get_user_model().objects.create_user("review-owner", password="Fixture-passphrase-185!")
        with override_settings(BIDOC_DATA_DIR=cls.seed_path, FILE_UPLOAD_TEMP_DIR=cls.seed_path/"staging"):
            cls.document = ingest(cls.owner, SimpleUploadedFile("unrelated.pdf", financial_pdf()))
            for expected in ('SOURCE_PREPARATION','DOCUMENT_EXTRACTION'):
                attempt=claim_next()
                if attempt is None:raise AssertionError(f'Fixture did not queue {expected}.')
                if attempt.document_id!=cls.document.id or attempt.kind!=expected:
                    raise AssertionError(f'Fixture claimed unexpected job {attempt.kind}.')
                run_attempt(attempt);attempt.refresh_from_db()
                if attempt.status!='SUCCEEDED':
                    raise AssertionError(f'Fixture {expected} failed: {attempt.status} / {attempt.error_code}.')
            cls.document.refresh_from_db()
            assert cls.document.current_revision_id

    def setUp(self):
        self.temp = TemporaryDirectory(prefix="bidoc-review-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        shutil.copytree(self.seed_path, self.root, dirs_exist_ok=True)
        self.override = override_settings(BIDOC_DATA_DIR=self.root, FILE_UPLOAD_TEMP_DIR=self.root/"staging")
        self.override.enable(); self.addCleanup(self.override.disable)
        self.client.force_login(self.owner)
        self.document.refresh_from_db()

    def post_data(self, changes=None):
        self.document.refresh_from_db()
        initial, rows = form_initial(self.document)
        initial.update(date_confirmed=True, currency_confirmed=True, tax_confirmed=True, rows_confirmed=True,
                       notes="Checked the fictional source.")
        data = {key: "on" if value is True else "" if value is False or value is None else str(value) for key, value in initial.items()}
        data.update({"rows-TOTAL_FORMS": str(len(rows)), "rows-INITIAL_FORMS": str(len(rows)),
                     "rows-MAX_NUM_FORMS": "10", "rows-MIN_NUM_FORMS": "0"})
        for index, row in enumerate(rows):
            data.update({f"rows-{index}-{key}": str(value) for key, value in row.items()})
        if changes: data.update(changes)
        return data

    def save(self, changes=None):
        data = self.post_data(changes)
        form, rows = CorrectionForm(data), LineItemFormSet(data, prefix="rows")
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(rows.is_valid(), rows.errors)
        revision = save_corrections(self.document.id, self.owner, form.cleaned_data, rows.cleaned_data)
        self.document.refresh_from_db()
        return revision

    def reviewed(self):
        self.save()
        self.assertEqual(review_state(self.document)["blockers"], [])
        mark_reviewed(self.document.id, self.owner, self.document.lock_version)
        self.document.refresh_from_db()

    def peer(self, content=None):
        peer = ingest(self.owner, SimpleUploadedFile("other.pdf", content or financial_pdf()))
        run_attempt(claim_next()); run_attempt(claim_next())
        peer.refresh_from_db(); self.document.refresh_from_db()
        return peer

    def decision(self, case, decision="SEPARATE"):
        case = DuplicateCase.objects.select_related("left", "right").get(pk=case.pk)
        decide(case.id, self.owner, case.left.lock_version, case.right.lock_version, case.fingerprint,
               decision, "Different fictional development records were checked.")
        self.document.refresh_from_db(); case.refresh_from_db()
        return case

    def replace_record(self, **fields):
        parent = self.document.current_revision
        record = copy.deepcopy(parent.payload)
        for name, values in fields.items(): record["fields"][name].update(values)
        revision = RecordRevision.objects.create(document=self.document, revision_number=parent.revision_number+1,
            parent=parent, attempt=parent.attempt, payload=record, check_report=parent.check_report)
        Document.objects.filter(pk=self.document.id).update(current_revision=revision, reviewed_revision=None)
        self.document.refresh_from_db()


class ReviewWorkflowTests(ReviewFixture):
    def test_save_review_and_correction_keep_original_layout_and_immutable_history(self):
        parent = self.document.current_revision
        original = controlled_path(self.document.assets.get(role="SOURCE").relative_path).read_bytes()
        self.reviewed()
        self.assertEqual(self.document.reviewed_revision_id, self.document.current_revision_id)
        reviewed = self.document.current_revision
        self.assertEqual(reviewed.actor, "USER")
        self.assertEqual(reviewed.payload["recognition"], parent.payload["recognition"])
        self.assertEqual(controlled_path(self.document.assets.get(role="SOURCE").relative_path).read_bytes(), original)
        changed = self.save({"supplier": "Corrected company name"})
        self.assertIsNone(self.document.reviewed_revision_id)
        self.assertEqual(changed.parent_id, reviewed.id)
        self.assertEqual(RecordRevision.objects.get(id=reviewed.id).payload["fields"]["supplier"]["value"], "North Star Traders")
        event = self.document.review_events.filter(kind="REVIEWED").first()
        with self.assertRaises(IntegrityError), transaction.atomic():
            ReviewEvent.objects.filter(pk=event.pk).update(reason="rewritten")

    def test_stale_tab_preserves_its_submitted_values_without_overwriting(self):
        first = self.post_data({"supplier": "First writer"})
        second = {**first, "supplier": "Second writer"}
        self.assertEqual(self.client.post(f"/documents/{self.document.id}/save/", first).status_code, 302)
        response = self.client.post(f"/documents/{self.document.id}/save/", second)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "Second writer", status_code=409)
        self.document.refresh_from_db()
        self.assertEqual(self.document.current_revision.payload["fields"]["supplier"]["value"], "First writer")
        self.assertEqual(self.document.revisions.count(), 2)

    def test_unparseable_values_are_saved_unresolved_and_cannot_be_reviewed(self):
        revision = self.save({"total": "NaN", "document_date": "unclear date"})
        self.assertEqual(revision.payload["fields"]["total"]["state"], "INVALID")
        self.assertIsNone(revision.payload["fields"]["total"]["value"])
        self.assertEqual(revision.payload["fields"]["total"]["raw"], "NaN")
        with self.assertRaises(WorkflowError): mark_reviewed(self.document.id, self.owner, self.document.lock_version)

    def test_dollar_only_currency_requires_a_user_declaration_reason(self):
        self.replace_record(currency={"raw": "$", "value": None, "state": "AMBIGUOUS"})
        revision = self.save({"currency": "USD"})
        self.assertEqual(revision.payload["fields"]["currency"]["origin"], "USER_DECLARED")
        self.assertTrue(any("currency declaration" in reason for reason in review_state(self.document)["blockers"]))
        self.save({"currency_reason": "The fictional supplier confirmed USD."})
        mark_reviewed(self.document.id, self.owner, self.document.lock_version)
        self.document.refresh_from_db()
        self.assertEqual(self.document.reviewed_revision_id, self.document.current_revision_id)

    def test_numeric_date_interpretation_keeps_raw_text_and_requires_reason(self):
        self.replace_record(document_date={"raw": "03/04/2026", "value": None, "state": "AMBIGUOUS"})
        self.save({"confirmed_date": "2026-04-03"})
        self.assertTrue(any("date declaration" in reason for reason in review_state(self.document)["blockers"]))
        revision = self.save({"confirmed_date": "2026-04-03", "date_reason": "The fictional source uses day/month order."})
        self.assertEqual(revision.payload["fields"]["document_date"]["raw"], "03/04/2026")
        self.assertEqual(revision.payload["fields"]["document_date"]["value"], "2026-04-03")
        mark_reviewed(self.document.id, self.owner, self.document.lock_version)

    def test_clearing_date_interpretation_restores_unresolved_raw_date(self):
        self.replace_record(document_date={"raw": "03/04/2026", "value": None, "state": "AMBIGUOUS"})
        self.save({"confirmed_date": "2026-04-03", "date_reason": "Fictional day/month declaration."})
        revision = self.save({"confirmed_date": ""})
        self.assertIsNone(revision.payload["fields"]["document_date"]["value"])
        self.assertEqual(revision.payload["fields"]["document_date"]["state"], "AMBIGUOUS")
        with self.assertRaises(WorkflowError): mark_reviewed(self.document.id, self.owner, self.document.lock_version)

    def test_acknowledgment_is_revision_and_fingerprint_specific_and_never_repairs_total(self):
        revision = self.save({"total": "18.80"})
        finding = review_state(self.document)["findings"][0]
        with self.assertRaises(WorkflowError): mark_reviewed(self.document.id, self.owner, self.document.lock_version)
        acknowledge(self.document.id, self.owner, self.document.lock_version, finding["fingerprint"], "The printed discrepancy was checked and retained.")
        self.document.refresh_from_db()
        mark_reviewed(self.document.id, self.owner, self.document.lock_version)
        self.assertEqual(RecordRevision.objects.get(pk=revision.pk).payload["fields"]["total"]["value"], 1880)
        self.save({"total": "18.80", "notes": "A later saved revision needs its own decision."})
        self.assertFalse(review_state(self.document)["findings"][0]["acknowledged"])

    def test_add_delete_and_correct_rows_keep_stable_ids_and_manual_origin(self):
        old_ids = [row["id"] for row in self.document.current_revision.payload["rows"]]
        revision = self.save({"rows-TOTAL_FORMS": "3", "rows-0-DELETE": "on", "rows-2-id": "",
            "rows-2-description": "Archive folders", "rows-2-quantity": "1", "rows-2-unit_price": "7.00", "rows-2-amount": "7.00"})
        rows = revision.payload["rows"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["id"], old_ids[1])
        self.assertNotIn(rows[1]["id"], old_ids)
        self.assertEqual(rows[1]["description"]["origin"], "USER")
        self.assertEqual(rows[1]["evidence"], [])
        self.assertEqual(review_state(self.document)["blockers"], [])

    def test_foreign_row_ids_and_excess_forms_are_rejected_without_saving(self):
        response = self.client.post(f"/documents/{self.document.id}/save/", self.post_data({"rows-0-id": str(uuid.uuid4())}))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.document.revisions.count(), 1)
        response = self.client.post(f"/documents/{self.document.id}/save/", self.post_data({"rows-TOTAL_FORMS": "1000"}))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.document.revisions.count(), 1)

    def test_processing_and_reprocess_confirmation_protect_saved_human_work(self):
        self.reviewed()
        revision = self.document.current_revision
        with self.assertRaises(WorkflowError): request_recognition(self.document.id, self.owner, self.document.lock_version)
        request_recognition(self.document.id, self.owner, self.document.lock_version, confirmed=True)
        self.document.refresh_from_db()
        self.assertIsNone(self.document.reviewed_revision_id)
        with self.assertRaises(WorkflowError): self.save()
        attempt = claim_next()
        with override_settings(BIDOC_TESSERACT_LIBRARY=self.root/"missing-library"):
            run_attempt(attempt)
        self.document.refresh_from_db()
        self.assertEqual(self.document.current_revision_id, revision.id)
        self.assertEqual(self.document.current_revision.actor, "USER")

    def test_source_tampering_blocks_approval(self):
        self.save()
        path = controlled_path(self.document.assets.get(role="SOURCE").relative_path)
        raw = bytearray(path.read_bytes()); raw[-1] ^= 1; path.write_bytes(raw)
        with self.assertRaises(WorkflowError): mark_reviewed(self.document.id, self.owner, self.document.lock_version)

    def test_owner_checks_and_csrf_cover_new_mutations(self):
        data = self.post_data()
        outsider = get_user_model().objects.create_user("other-reviewer")
        self.client.force_login(outsider)
        for action in ("save", "review", "acknowledge"):
            self.assertEqual(self.client.post(f"/documents/{self.document.id}/{action}/", data).status_code, 404)
        csrf_client = Client(enforce_csrf_checks=True); csrf_client.force_login(self.owner)
        self.assertEqual(csrf_client.post(f"/documents/{self.document.id}/save/", data).status_code, 403)

    def test_exact_file_duplicate_invalidates_review_and_requires_a_reasoned_decision(self):
        self.reviewed()
        peer = self.peer()
        self.document.refresh_from_db()
        self.assertIsNone(self.document.reviewed_revision_id)
        case = DuplicateCase.objects.get(active=True)
        self.assertIn("EXACT_SOURCE", case.rules)
        self.assertTrue(any("duplicate" in reason for reason in review_state(self.document)["blockers"]))
        case = self.decision(case)
        self.assertEqual(case.decision, "SEPARATE")
        self.assertEqual(Document.objects.filter(pk__in=[self.document.id, peer.id]).count(), 2)
        mark_reviewed(self.document.id, self.owner, self.document.lock_version)

    def test_identifier_duplicates_include_conflicting_totals_and_reopen_on_basis_change(self):
        self.save()
        self.peer(financial_pdf().replace(b"13.80", b"14.80"))
        case = DuplicateCase.objects.get(active=True)
        self.assertEqual(case.rules, ["SUPPLIER_IDENTIFIER"])
        case = self.decision(case)
        prior = case.fingerprint
        self.save({"notes": "Only an unrelated note changed."})
        case.refresh_from_db()
        self.assertEqual(case.fingerprint, prior)
        self.assertEqual(case.decision, "SEPARATE")
        self.save({"total": "15.80"})
        case.refresh_from_db()
        self.assertNotEqual(case.fingerprint, prior)
        self.assertEqual(case.decision, "PENDING")

    def test_stale_duplicate_decisions_and_peer_deletion_do_not_restore_old_review(self):
        self.reviewed()
        peer = self.peer()
        case = DuplicateCase.objects.select_related("left", "right").get(active=True)
        versions = case.left.lock_version, case.right.lock_version
        self.save({"notes": "Version changed."})
        with self.assertRaises(WorkflowError):
            decide(case.id, self.owner, *versions, case.fingerprint, "SEPARATE", "Stale decision")
        self.decision(case)
        peer.refresh_from_db()
        request_deletion(peer.id, self.owner, peer.lock_version)
        finish_deletions()
        self.document.refresh_from_db()
        self.assertIsNone(self.document.reviewed_revision_id)
        self.assertFalse(DuplicateCase.objects.exists())
        self.assertFalse(ReviewEvent.objects.filter(duplicate_case_id=case.id).exists())
        self.assertFalse((self.root/"sources"/str(peer.id)).exists())

    def test_receipt_candidate_needs_explicit_currency_and_preserves_zero_totals(self):
        self.save({"document_kind": "RECEIPT", "document_number": "", "total": "0.00",
                   "optional_absences_confirmed": "on", "absence_reason": "Identifier unavailable in this test record."})
        first = self.document
        peer = self.peer(financial_pdf().replace(b"A-052", b"B-091"))
        self.document = peer
        self.save({"document_kind": "RECEIPT", "document_number": "", "total": "0.00",
                   "optional_absences_confirmed": "on", "absence_reason": "Identifier unavailable in this test record."})
        case = DuplicateCase.objects.get(active=True)
        self.assertEqual(case.rules, ["RECEIPT_TRANSACTION"])
        self.save({"currency": ""})
        case.refresh_from_db()
        self.assertFalse(case.active)
        self.document = first

    def test_profile_rebuild_preserves_unchanged_decisions_and_owner_isolation(self):
        peer = self.peer()
        case = self.decision(DuplicateCase.objects.get(active=True))
        digest = case.fingerprint
        Document.objects.update(match_supplier="", match_number="", match_receipt="")
        call_command("reconcile_records", stdout=StringIO())
        case.refresh_from_db()
        self.assertEqual(case.fingerprint, digest)
        self.assertEqual(case.decision, "SEPARATE")
        outsider = get_user_model().objects.create_user("different-collection")
        original = self.owner
        self.owner = outsider
        self.peer()
        self.owner = original
        self.assertEqual(DuplicateCase.objects.count(), 1)

    def test_collection_filters_reflect_review_and_pending_duplicates(self):
        self.reviewed()
        response = self.client.get("/documents/")
        self.assertContains(response, "Reviewed")
        response = self.client.get("/documents/?state=drafts")
        self.assertNotContains(response, "unrelated.pdf")
        self.peer()
        response = self.client.get("/documents/?state=attention")
        self.assertContains(response, "unrelated.pdf")
        self.assertContains(response, "Possible duplicate")
