from datetime import timedelta
from io import BytesIO
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from PIL import Image

from documents.models import Asset, Document, ProcessingAttempt, RecordRevision
from documents.recognition.config import MODEL_SHA256
from documents.recognition.evidence import HEADER, RecognitionError, parse_tsv, validate_outputs
from documents.services import finish_deletions, ingest, request_deletion, request_recognition, retry
from documents.storage import controlled_path, open_verified
from documents.worker import claim_next, run_attempt
from tests.pdf_fixtures import financial_pdf


@override_settings(BIDOC_AUTO_OCR=True, STORAGES={"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class RecognitionWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user("ocr-owner", password="OCR-test-passphrase-314!")

    def setUp(self):
        self.temp = TemporaryDirectory(prefix="bidoc-ocr-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for folder in ("sources", "attempts", "staging"):
            (self.root / folder).mkdir(mode=0o700)
        self.override = override_settings(BIDOC_DATA_DIR=self.root, FILE_UPLOAD_TEMP_DIR=self.root / "staging")
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.client.force_login(self.owner)

    def prepared(self, content=None, name="unrelated-name.pdf"):
        if content is None:
            content = (Path(__file__).parent / "fixtures" / "native-one-page.pdf").read_bytes()
        document = ingest(self.owner, SimpleUploadedFile(name, content))
        preparation = claim_next()
        run_attempt(preparation)
        document.refresh_from_db()
        self.assertEqual(document.source_state, "VALID")
        return document

    def recognise(self, document):
        attempt = claim_next()
        self.assertEqual(attempt.kind, "DOCUMENT_EXTRACTION")
        self.assertEqual(attempt.document_id, document.id)
        run_attempt(attempt)
        document.refresh_from_db()
        attempt.refresh_from_db()
        return attempt

    def test_live_ocr_publishes_unreviewed_draft_with_exact_raster_and_provenance(self):
        document = self.prepared()
        attempt = self.recognise(document)
        self.assertEqual(attempt.status, "SUCCEEDED", attempt.error_code)
        revision = document.current_revision
        self.assertIsNotNone(revision)
        self.assertIsNone(document.reviewed_revision_id)
        self.assertFalse(revision.check_report["export_eligible"])
        self.assertEqual(revision.payload["fields"]["total"]["value"], 1000)
        self.assertEqual(revision.payload["fields"]["currency"]["value"], "USD")
        self.assertEqual(revision.payload["fields"]["document_date"]["value"], "2026-11-18")
        self.assertIsNone(revision.payload["fields"]["subtotal"]["value"])
        self.assertEqual(revision.payload["recognition"]["raster_id"], str(attempt.input_asset_id))
        with open_verified(attempt.assets.get(role="OCR_TEXT")) as handle:
            text = handle.read().decode()
        self.assertIn("FICTIONAL TEST INVOICE", text)
        self.assertIn("TEST-001", text)
        self.assertIn("USD 10.00", text)
        with open_verified(attempt.assets.get(role="OCR_JSON")) as handle:
            evidence = json.load(handle)
        self.assertGreater(len(evidence["tokens"]), 0)
        self.assertEqual(evidence["provenance"]["model_sha256"], MODEL_SHA256)
        self.assertEqual(evidence["raster"]["id"], str(attempt.input_asset_id))
        response = self.client.get(f"/documents/{document.id}/")
        self.assertContains(response, "FICTIONAL TEST INVOICE")
        self.assertContains(response, "OCR draft · not reviewed")
        self.assertContains(response, 'data-token-box=')

    def test_blank_page_produces_explicit_empty_draft(self):
        buffer = BytesIO()
        Image.new("RGB", (400, 300), "white").save(buffer, format="PNG")
        document = self.prepared(buffer.getvalue(), "blank.png")
        attempt = self.recognise(document)
        self.assertEqual(attempt.status, "SUCCEEDED", attempt.error_code)
        self.assertEqual(document.current_revision.payload["recognition"]["word_count"], 0)
        self.assertContains(self.client.get(f"/documents/{document.id}/"), "No readable text was found")

    def test_live_financial_fields_and_rows_on_native_and_scanned_arrangements(self):
        import pypdfium2 as pdfium
        for offset in (False, True):
            content, name = financial_pdf(offset), "arbitrary.pdf"
            if offset:
                with pdfium.PdfDocument(content) as pdf:
                    page = pdf[0]
                    bitmap = page.render(scale=2)
                    buffer = BytesIO()
                    bitmap.to_pil().convert("RGB").save(buffer, format="PNG")
                    bitmap.close(); page.close()
                content, name = buffer.getvalue(), "different-name.png"
            with self.subTest(scanned=offset):
                document = self.prepared(content, name)
                attempt = self.recognise(document)
                self.assertEqual(attempt.status, "SUCCEEDED", attempt.error_code)
                record = document.current_revision.payload
                self.assertEqual(record["fields"]["supplier"]["value"], "North Star Traders")
                self.assertEqual(record["fields"]["document_number"]["value"], "B-091" if offset else "A-052")
                self.assertEqual(record["fields"]["currency"]["value"], "USD")
                self.assertEqual(record["fields"]["total"]["value"], 1380)
                self.assertEqual(record["row_status"], "PARTIAL" if offset else "COMPLETE")
                self.assertEqual(len(record["rows"]), 2)
                self.assertEqual([row["amount"]["value"] for row in record["rows"]], [700, 500])
                checks = document.current_revision.check_report["checks"]
                self.assertEqual(checks[0]["status"], "EXACT")
                if offset:
                    # Actual OCR omitted the second quantity. Do not invent 1
                    # from its price/amount; keep the useful remaining cells.
                    self.assertIsNone(record["rows"][1]["quantity"]["value"])
                    self.assertEqual(checks[2]["status"], "NOT_CHECKABLE")
                else:
                    self.assertTrue(all(check["status"] == "EXACT" for check in checks))
                self.assertFalse(document.current_revision.check_report["export_eligible"])
                response = self.client.get(f"/documents/{document.id}/")
                self.assertContains(response, "Financial details")
                self.assertContains(response, 'data-field="total"')
                self.assertContains(response, "13.80")
                self.assertContains(response, "Show row 1 Amount on source")
                self.assertNotContains(response, "financial candidates could not be verified")

    def test_native_layout_preserves_rotated_text_artwork_original_and_raw_ocr_separately(self):
        content = (Path(__file__).parent / "fixtures" / "layout-rotated-artwork.pdf").read_bytes()
        document = self.prepared(content)
        attempt = self.recognise(document)
        self.assertEqual(attempt.status, "SUCCEEDED", attempt.error_code)
        revision = document.current_revision
        references = revision.payload["recognition"]
        self.assertIn("layout_asset_id", references)
        self.assertIn("layout_text_asset_id", references)
        with open_verified(attempt.assets.get(role="LAY_JSON")) as handle:
            layout = json.load(handle)
        self.assertEqual(layout["state"], "NATIVE")
        self.assertEqual(layout["raster"]["id"], references["raster_id"])
        self.assertEqual(layout["source"]["sha256"], document.source_sha256)
        with open_verified(attempt.assets.get(role="LAY_TEXT")) as handle:
            native_text = handle.read().decode()
        self.assertIn("VERTICAL LEFT", native_text)
        self.assertIn("RIGHT LABEL", native_text)
        with open_verified(document.assets.get(role="SOURCE")) as handle:
            self.assertEqual(handle.read(), content)
        response = self.client.get(f"/documents/{document.id}/")
        self.assertContains(response, "data-layout-quad=")
        self.assertContains(response, 'class="layout-artwork"')
        self.assertContains(response, "Keep the original as your receipt")
        self.assertContains(response, "Raw OCR text")
        self.assertFalse(revision.check_report["review_eligible"])

    def test_changed_artwork_falls_back_to_saved_ocr_and_cannot_be_served(self):
        document = self.prepared()
        attempt = self.recognise(document)
        artwork = attempt.assets.get(role="LAY_GFX")
        path = controlled_path(artwork.relative_path)
        content = bytearray(path.read_bytes())
        content[-1] ^= 1
        path.write_bytes(content)
        response = self.client.get(f"/documents/{document.id}/")
        self.assertContains(response, "The derived layout is unavailable or changed")
        self.assertContains(response, 'data-word-box=')
        self.assertNotContains(response, 'class="layout-artwork"')
        self.assertEqual(self.client.get(f"/documents/{document.id}/assets/{artwork.id}/").status_code, 409)

    def test_missing_model_preserves_source_and_explicit_retry_can_succeed(self):
        document = self.prepared()
        with override_settings(BIDOC_TESSDATA_DIR=self.root / "missing-model"):
            attempt = self.recognise(document)
        self.assertEqual(attempt.error_code, "OCR_MODEL_MISSING")
        self.assertIsNone(document.current_revision_id)
        self.assertEqual(document.source_state, "VALID")
        source = document.assets.get(role="SOURCE")
        response = self.client.get(f"/documents/{document.id}/assets/{source.id}/")
        self.assertEqual(response.status_code, 200)
        response.close()
        retry(document.id, self.owner, document.lock_version)
        self.assertEqual(self.recognise(document).status, "SUCCEEDED")
        self.assertEqual(document.attempts.count(), 3)

    def test_failed_reprocessing_preserves_saved_draft_and_history(self):
        document = self.prepared()
        self.assertEqual(self.recognise(document).status, "SUCCEEDED")
        original = document.current_revision
        request_recognition(document.id, self.owner, document.lock_version)
        with override_settings(BIDOC_TESSERACT_LIBRARY=self.root / "missing-library"):
            attempt = self.recognise(document)
        self.assertEqual(attempt.error_code, "OCR_ENGINE_MISSING")
        self.assertEqual(document.current_revision_id, original.id)
        self.assertEqual(document.revisions.count(), 1)
        self.assertContains(self.client.get(f"/documents/{document.id}/"), "Your earlier saved draft is still available")

    def test_tampered_model_with_correct_byte_count_cannot_create_a_draft(self):
        document = self.prepared()
        model_root = self.root / "tampered-model"
        model_root.mkdir(mode=0o700)
        content = bytearray((settings.BIDOC_TESSDATA_DIR / "eng.traineddata").read_bytes())
        content[-1] ^= 1
        (model_root / "eng.traineddata").write_bytes(content)
        with override_settings(BIDOC_TESSDATA_DIR=model_root):
            attempt = self.recognise(document)
        self.assertEqual(attempt.error_code, "OCR_MODEL_INTEGRITY")
        self.assertIsNone(document.current_revision_id)

    def test_historical_draft_keeps_its_own_raster_when_a_later_preview_exists(self):
        document = self.prepared()
        self.recognise(document)
        first = document.current_revision
        original = first.attempt.input_asset
        preparation = ProcessingAttempt.objects.create(document=document, sequence=3, status="SUCCEEDED",
            source_sha256=document.source_sha256, kind="SOURCE_PREPARATION")
        directory = self.root / "attempts" / str(document.id) / "replacement"
        directory.mkdir(mode=0o700)
        copied = directory / "page.png"
        copied.write_bytes(controlled_path(original.relative_path).read_bytes())
        copied.chmod(0o600)
        replacement = Asset.objects.create(document=document, attempt=preparation, role="RASTER",
            relative_path=str(copied.relative_to(self.root)), sha256=original.sha256, byte_count=original.byte_count,
            mime_type="image/png", width=original.width, height=original.height)
        request_recognition(document.id, self.owner, document.lock_version)
        self.recognise(document)
        self.assertContains(self.client.get(f"/documents/{document.id}/"), f'data-raster-id="{replacement.id}"')
        historical = self.client.get(f"/documents/{document.id}/?revision={first.id}")
        self.assertContains(historical, f'data-raster-id="{original.id}"')
        self.assertNotContains(historical, f'data-raster-id="{replacement.id}"')

    def test_bad_revision_identifier_is_not_a_server_error(self):
        document = self.prepared()
        self.recognise(document)
        self.assertEqual(self.client.get(f"/documents/{document.id}/?revision=not-a-uuid").status_code, 404)

    def test_reprocessing_creates_append_only_revisions_and_owner_scoped_history(self):
        document = self.prepared()
        self.recognise(document)
        first = document.current_revision
        request_recognition(document.id, self.owner, document.lock_version)
        self.recognise(document)
        second = document.current_revision
        self.assertEqual(second.parent_id, first.id)
        self.assertEqual(second.revision_number, 2)
        first.payload = {}
        with self.assertRaises(ValidationError):
            first.save()
        with self.assertRaises(IntegrityError), transaction.atomic():
            RecordRevision.objects.filter(id=first.id).update(payload={})
        response = self.client.get(f"/documents/{document.id}/?revision={first.id}")
        self.assertContains(response, "viewing an earlier draft")
        other = get_user_model().objects.create_user("other-owner")
        self.client.force_login(other)
        self.assertEqual(self.client.get(f"/documents/{document.id}/?revision={first.id}").status_code, 404)

    def test_changed_base_revision_rejects_late_ocr_result(self):
        document = self.prepared()
        self.recognise(document)
        first = document.current_revision
        request_recognition(document.id, self.owner, document.lock_version)
        attempt = claim_next()
        newer = RecordRevision.objects.create(document=document, revision_number=2, parent=first,
            attempt=first.attempt, payload=first.payload, check_report=first.check_report)
        Document.objects.filter(id=document.id).update(current_revision=newer)
        run_attempt(attempt)
        attempt.refresh_from_db()
        document.refresh_from_db()
        self.assertEqual(attempt.error_code, "STALE_DRAFT")
        self.assertEqual(document.current_revision_id, newer.id)
        self.assertFalse(attempt.assets.exists())

    def test_delete_running_ocr_cannot_publish_or_keep_revision_artifacts(self):
        document = self.prepared()
        self.recognise(document)
        request_recognition(document.id, self.owner, document.lock_version)
        document.refresh_from_db()
        running = claim_next()
        request_deletion(document.id, self.owner, document.lock_version)
        run_attempt(running)
        finish_deletions()
        self.assertFalse(Document.objects.filter(id=document.id).exists())
        self.assertFalse(RecordRevision.objects.exists())
        self.assertFalse(Asset.objects.exists())
        self.assertFalse((self.root / "attempts" / str(document.id)).exists())

    def test_missing_outputs_and_output_limit_do_not_create_drafts(self):
        document = self.prepared()
        attempt = claim_next()
        with patch("documents.recognition.workflow.subprocess.Popen") as popen:
            child = popen.return_value
            child.poll.return_value = 0
            child.returncode = 0
            child.pid = 99999999
            run_attempt(attempt)
        attempt.refresh_from_db()
        document.refresh_from_db()
        self.assertEqual(attempt.error_code, "OCR_OUTPUT_MISSING")
        self.assertIsNone(document.current_revision_id)
        retry(document.id, self.owner, document.lock_version)
        with override_settings(BIDOC_OCR_MAX_TSV_BYTES=64):
            attempt = self.recognise(document)
        self.assertEqual(attempt.error_code, "OCR_OUTPUT_LIMIT")
        self.assertIsNone(document.current_revision_id)

    def test_raw_artifacts_require_owner_and_download_as_attachments(self):
        document = self.prepared()
        attempt = self.recognise(document)
        for asset in attempt.assets.all():
            response = self.client.get(f"/documents/{document.id}/assets/{asset.id}/")
            expected = "inline;" if asset.role == "LAY_GFX" else "attachment;"
            self.assertTrue(response["Content-Disposition"].startswith(expected))
            self.assertIn("no-store", response["Cache-Control"])
            response.close()
        outsider = get_user_model().objects.create_user("outsider")
        self.client.force_login(outsider)
        asset = attempt.assets.first()
        self.assertEqual(self.client.get(f"/documents/{document.id}/assets/{asset.id}/").status_code, 404)


class EvidenceValidationTests(SimpleTestCase):
    def test_child_json_cannot_substitute_boolean_coordinates_versions_or_settings(self):
        import uuid
        from documents.recognition.workflow import raster_identity, validate_artifacts
        from documents.recognition.config import ADAPTER_VERSION
        from documents.extraction import extract
        for change in (lambda evidence: evidence["tokens"][0]["box"].__setitem__(0, False),
                       lambda evidence: evidence.update(schema_version=True),
                       lambda evidence: evidence.update(empty=0),
                       lambda evidence: evidence["provenance"].update(oem=True)):
            with TemporaryDirectory(prefix="bidoc-child-json-") as temporary:
                root = Path(temporary)
                workspace = root/"artifacts"; workspace.mkdir(mode=0o700)
                attempt = ProcessingAttempt(id=uuid.uuid4(), document_id=uuid.uuid4())
                raster = Asset(id=uuid.uuid4(), attempt_id=uuid.uuid4(), width=100, height=80, sha256="e"*64)
                tsv = HEADER+"\n1\t1\t0\t0\t0\t0\t0\t0\t100\t80\t-1\t\n5\t1\t1\t1\t1\t1\t0\t10\t30\t15\t95\tInvoice\n"
                provenance = {"adapter": ADAPTER_VERSION, "engine": "Tesseract", "engine_version": "5.3.4", "model_sha256": MODEL_SHA256,
                              "library_sha256": "f"*64, "language": "eng", "psm": 3, "oem": 1, "threads": 1}
                evidence = {"schema_version": 1, "raster": raster_identity(raster), "tokens": parse_tsv(tsv,100,80), "empty": False, "provenance": provenance}
                change(evidence)
                evidence["extraction"] = extract(evidence)
                artifacts = {}
                for name, content in {"text.txt": "Invoice\n", "words.tsv": tsv, "recognition.json": json.dumps(evidence)}.items():
                    raw = content.encode()
                    (workspace/name).write_bytes(raw); (workspace/name).chmod(0o600)
                    artifacts[name] = {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
                with override_settings(BIDOC_DATA_DIR=root), self.assertRaises(RecognitionError):
                    validate_artifacts(attempt, workspace, "artifacts", {"artifacts": artifacts, "provenance": provenance}, raster)

    def test_malformed_and_out_of_bounds_geometry_are_rejected(self):
        valid = HEADER + "\n1\t1\t0\t0\t0\t0\t0\t0\t100\t80\t-1\t\n5\t1\t1\t1\t1\t1\t10\t10\t30\t15\t92.1\tInvoice\n"
        self.assertEqual(validate_outputs("Invoice\n", valid, 100, 80)[0]["box"], [10, 10, 30, 15])
        for bad in (valid.replace(HEADER, "broken"), valid.replace("\t30\t15\t", "\t300\t15\t"),
                    valid.replace("92.1", "NaN"), valid.replace("5\t1\t1", "5\t2\t1")):
            with self.assertRaises(RecognitionError):
                parse_tsv(bad, 100, 80)
        with self.assertRaises(RecognitionError):
            validate_outputs("Invented text", valid, 100, 80)

    def test_ocr_child_alarm_bounds_blocked_raster_read(self):
        with TemporaryDirectory(prefix="bidoc-ocr-deadline-") as temporary:
            root = Path(temporary)
            raster, task = root / "blocked.png", root / "task.json"
            os.mkfifo(raster, 0o600)
            task.write_text(json.dumps({"library": str(settings.BIDOC_TESSERACT_LIBRARY),
                "tessdata": str(settings.BIDOC_TESSDATA_DIR), "raster": {"sha256": "a" * 64, "width": 100, "height": 80},
                "deadline": time.time() + 1, "limits": {"seconds": 1, "max_pixels": 20000000,
                    "text_bytes": 1048576, "tsv_bytes": 4194304, "json_bytes": 8388608, "max_words": 20000}}))
            result = subprocess.run([sys.executable, "-m", "documents.recognition.run", str(raster), str(root), str(task)],
                                    cwd=settings.BASE_DIR, capture_output=True, timeout=5)
            self.assertEqual(result.returncode, -signal.SIGALRM)
