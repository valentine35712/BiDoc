from datetime import timedelta
from io import BytesIO
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from unittest.mock import patch
import uuid

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from PIL import Image, ImageChops
import pypdfium2 as pdfium

from documents.models import Asset, Document, ProcessingAttempt
from documents.services import WorkflowError, cleanup_orphans, finish_deletions, ingest, request_deletion, retry
from documents.storage import controlled_path, open_verified
from documents.worker import claim_next, publish, recover_expired, run_attempt, worker_lock


def image_bytes(format="PNG", size=(120, 80), **kwargs):
    buffer = BytesIO()
    Image.new("RGB", size, "white").save(buffer, format=format, **kwargs)
    return buffer.getvalue()


def pdf_bytes(pages=1, encrypted=False):
    if encrypted:
        return (Path(__file__).parent / "fixtures" / "encrypted-one-page.pdf").read_bytes()
    buffer = BytesIO()
    with pdfium.PdfDocument.new() as pdf:
        for index in range(pages):
            page = pdf.new_page(300, 400)
            page.close()
        pdf.save(buffer)
    return buffer.getvalue()


@override_settings(BIDOC_AUTO_OCR=False, STORAGES={"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class SourceWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user("owner", password="Source-test-passphrase-314!")
        cls.other = get_user_model().objects.create_user("other")

    def setUp(self):
        self.temp = TemporaryDirectory(prefix="bidoc-sources-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.root.chmod(0o700)
        for folder in ("sources", "attempts", "staging"):
            (self.root / folder).mkdir(mode=0o700)
        self.override = override_settings(BIDOC_DATA_DIR=self.root, FILE_UPLOAD_TEMP_DIR=self.root / "staging")
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.client.force_login(self.owner)

    def upload(self, data=None, filename="invoice.png"):
        return ingest(self.owner, SimpleUploadedFile(filename, data if data is not None else image_bytes()))

    def prepare(self, document):
        attempt = claim_next()
        self.assertEqual(attempt.document_id, document.id)
        run_attempt(attempt)
        attempt.refresh_from_db()
        document.refresh_from_db()
        return attempt

    def test_image_upload_is_private_until_verified_and_original_bytes_survive(self):
        content = image_bytes()
        response = self.client.post("/documents/upload/", {"source": SimpleUploadedFile("receipt.png", content)})
        document = Document.objects.get()
        self.assertRedirects(response, f"/documents/{document.id}/", fetch_redirect_response=False)
        source = document.assets.get(role="SOURCE")
        url = f"/documents/{document.id}/assets/{source.id}/"
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(f"/documents/{document.id}/status/").json()["status"], "QUEUED")
        attempt = self.prepare(document)
        self.assertEqual(attempt.status, "SUCCEEDED", attempt.error_code)
        self.assertEqual(document.source_state, "VALID")
        response = self.client.get(url)
        self.assertEqual(b"".join(response.streaming_content), content)
        self.assertTrue(response["Content-Disposition"].startswith("attachment;"))
        self.assertIn("no-store", response["Cache-Control"])
        raster = document.assets.get(role="RASTER")
        response = self.client.get(f"/documents/{document.id}/assets/{raster.id}/")
        self.assertTrue(response["Content-Disposition"].startswith("inline;"))
        self.assertEqual(response["Content-Type"], "image/png")
        with Image.open(BytesIO(b"".join(response.streaming_content))) as page:
            self.assertEqual(page.size, (120, 80))
        ready = self.client.get(f"/documents/{document.id}/")
        self.assertContains(ready, "to create an extraction draft")
        self.assertNotContains(ready, "Mark reviewed")

    def test_jpeg_exif_rotation_and_metadata_stripping(self):
        exif = Image.Exif()
        exif[274] = 6
        exif[270] = "private image metadata"
        document = self.upload(image_bytes("JPEG", exif=exif), "photo.jpg")
        attempt = self.prepare(document)
        self.assertEqual(attempt.status, "SUCCEEDED", attempt.error_code)
        raster = document.assets.get(role="RASTER")
        self.assertEqual((raster.width, raster.height), (80, 120))
        with open_verified(raster) as handle, Image.open(handle) as image:
            self.assertFalse(image.getexif())
            self.assertNotIn("private image metadata", str(image.info))

    def test_native_text_pdf_has_visible_content_and_preserves_page_geometry(self):
        content = (Path(__file__).parent / "fixtures" / "native-one-page.pdf").read_bytes()
        document = self.upload(content, "native.pdf")
        self.assertEqual(self.prepare(document).status, "SUCCEEDED")
        with open_verified(document.assets.get(role="RASTER")) as handle, Image.open(handle) as image:
            self.assertEqual(image.size, (600, 800))
            self.assertIsNotNone(ImageChops.difference(image.convert("RGB"), Image.new("RGB", image.size, "white")).getbbox())

    def test_decoder_receives_no_application_credentials(self):
        document = self.upload()
        actual_popen = subprocess.Popen
        with patch.dict(os.environ, {"BIDOC_FAKE_CREDENTIAL": "private-test-value"}), patch("documents.worker.subprocess.Popen", wraps=actual_popen) as popen:
            self.assertEqual(self.prepare(document).status, "SUCCEEDED")
        self.assertNotIn("BIDOC_FAKE_CREDENTIAL", popen.call_args.kwargs["env"])

    def test_single_page_pdf_renders_and_multipage_or_encrypted_pdf_is_purged(self):
        for count, encrypted, expected in ((1, False, "SUCCEEDED"), (2, False, "PAGE_LIMIT"), (1, True, "ENCRYPTED_PDF")):
            with self.subTest(pages=count, encrypted=encrypted):
                document = self.upload(pdf_bytes(count, encrypted), "invoice.pdf")
                attempt = self.prepare(document)
                if expected == "SUCCEEDED":
                    self.assertEqual(attempt.status, expected, attempt.error_code)
                    raster = document.assets.get(role="RASTER")
                    self.assertEqual((raster.width, raster.height), (600, 800))
                else:
                    self.assertEqual(attempt.error_code, expected)
                    self.assertEqual(document.source_state, "REJECTED")
                    self.assertFalse(controlled_path(document.assets.get(role="SOURCE").relative_path).exists())

    def test_corrupt_and_excessive_pixel_sources_fail_without_preview(self):
        for content, expected in ((b"\x89PNG\r\n\x1a\ncorrupt", "CORRUPT_SOURCE"), (image_bytes(size=(101, 100)), "PIXEL_LIMIT")):
            with self.subTest(expected=expected), override_settings(BIDOC_MAX_PIXELS=10_000):
                document = self.upload(content)
                attempt = self.prepare(document)
                self.assertEqual(attempt.error_code, expected)
                self.assertFalse(document.assets.filter(role="RASTER").exists())
                self.assertEqual(document.source_state, "REJECTED")

    def test_signature_extension_and_actual_stream_bytes_are_checked(self):
        for filename, content in (("invoice.svg", b"<svg/>"), ("invoice.png", b"<html>active</html>"), ("invoice.pdf", image_bytes())):
            with self.subTest(filename=filename):
                with self.assertRaises(WorkflowError):
                    self.upload(content, filename)
        class LyingUpload:
            name, size = "invoice.png", 1
            def chunks(self, chunk_size):
                yield b"\x89PNG\r\n\x1a\n"
                yield b"x" * 65
        with override_settings(BIDOC_MAX_SOURCE_BYTES=64), self.assertRaises(WorkflowError):
            ingest(self.owner, LyingUpload())
        self.assertFalse(Document.objects.exists())
        self.assertFalse(list((self.root / "sources").iterdir()))
        self.assertFalse(list((self.root / "staging").iterdir()))
        with override_settings(BIDOC_MAX_SOURCE_BYTES=64):
            response = self.client.post("/documents/upload/", {"source": SimpleUploadedFile("image.png", b"\x89PNG\r\n\x1a\n" + b"x" * 1000)})
            self.assertContains(response, "upload limit", status_code=400)
        self.assertFalse(Document.objects.exists())
        self.assertFalse(list((self.root / "staging").iterdir()))

    def test_access_is_owner_scoped_for_detail_status_assets_and_actions(self):
        document = self.upload()
        self.prepare(document)
        asset = document.assets.get(role="SOURCE")
        self.client.force_login(self.other)
        for path in (f"/documents/{document.id}/", f"/documents/{document.id}/delete/", f"/documents/{document.id}/status/", f"/documents/{document.id}/assets/{asset.id}/"):
            self.assertEqual(self.client.get(path).status_code, 404)
        for action in ("retry", "delete"):
            self.assertEqual(self.client.post(f"/documents/{document.id}/{action}/", {"version": 0, "confirm": True}).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(f"/documents/{document.id}/status/").status_code, 302)

    def test_csrf_and_post_only_mutations(self):
        document = self.upload()
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        for path in ("/documents/upload/", f"/documents/{document.id}/retry/"):
            self.assertEqual(client.get(path).status_code, 405)
            self.assertEqual(client.post(path).status_code, 403)
        self.assertEqual(client.get(f"/documents/{document.id}/delete/").status_code, 200)
        self.assertEqual(client.post(f"/documents/{document.id}/delete/", {"version": 0, "confirm": True}).status_code, 403)

    def test_changed_or_symlinked_assets_are_never_served(self):
        document = self.upload()
        self.prepare(document)
        asset = document.assets.get(role="SOURCE")
        path = controlled_path(asset.relative_path)
        content = path.read_bytes()
        path.write_bytes(content[:-1] + bytes([content[-1] ^ 1]))
        self.assertEqual(self.client.get(f"/documents/{document.id}/assets/{asset.id}/").status_code, 409)
        path.unlink()
        outside = self.root / "outside.png"
        outside.write_bytes(content)
        path.symlink_to(outside)
        with self.assertRaises(OSError):
            open_verified(asset)
        asset.relative_path = "../outside.png"
        with self.assertRaises(OSError):
            open_verified(asset)

    def test_retry_creates_new_attempts_and_rejects_stale_and_excess_requests(self):
        document = self.upload()
        first = claim_next()
        publish(first, {"status": "FAILED", "error": "TIMEOUT"}, "unused")
        document.refresh_from_db()
        with self.assertRaises(WorkflowError):
            retry(document.id, self.owner, 0)
        retry(document.id, self.owner, document.lock_version)
        with self.assertRaises(WorkflowError):
            retry(document.id, self.owner, document.lock_version + 1)
        for sequence in (2, 3):
            attempt = claim_next()
            self.assertEqual(attempt.sequence, sequence)
            publish(attempt, {"status": "FAILED", "error": "TIMEOUT"}, "unused")
            document.refresh_from_db()
            if sequence == 2:
                retry(document.id, self.owner, document.lock_version)
        with self.assertRaises(WorkflowError):
            retry(document.id, self.owner, document.lock_version)
        self.assertEqual(document.attempts.count(), 3)

    def test_delete_revokes_reads_fences_late_publish_and_waits_for_child_deadline(self):
        document = self.upload()
        running = claim_next()
        request_deletion(document.id, self.owner, 0)
        self.assertEqual(self.client.get(f"/documents/{document.id}/").status_code, 404)
        self.assertFalse(publish(running, {"status": "FAILED", "error": "DECODE_FAILED"}, "unused"))
        finish_deletions()
        self.assertTrue(Document.objects.filter(id=document.id).exists())
        ProcessingAttempt.objects.filter(id=running.id).update(deadline_at=timezone.now() - timedelta(seconds=6))
        recover_expired()
        finish_deletions()
        self.assertFalse(Document.objects.filter(id=document.id).exists())
        self.assertFalse((self.root / "sources" / str(document.id)).exists())
        self.assertFalse(Asset.objects.exists())

    def test_queued_delete_and_failed_unlink_are_retryable(self):
        document = self.upload()
        request_deletion(document.id, self.owner, 0)
        with patch("documents.services.shutil.rmtree", side_effect=PermissionError):
            finish_deletions()
        document.refresh_from_db()
        self.assertEqual(document.lifecycle, "DELETING")
        finish_deletions()
        self.assertFalse(Document.objects.filter(id=document.id).exists())

    def test_deletion_requires_confirmation_and_current_version(self):
        document = self.upload()
        url = f"/documents/{document.id}/delete/"
        invalid = self.client.post(url, {"version": 0})
        self.assertTemplateUsed(invalid, "documents/delete_confirm.html")
        self.assertContains(invalid, "Nothing was deleted", status_code=400)
        self.assertIn("confirm", invalid.context["delete_form"].errors)
        stale = self.client.post(url, {"version": 999, "confirm": True})
        self.assertContains(stale, "This document changed", status_code=409)
        self.assertEqual(stale.context["delete_form"]["version"].value(), "999")
        self.assertContains(stale, "Reload confirmation", status_code=409)
        document.refresh_from_db()
        self.assertEqual(document.lifecycle, "ACTIVE")
        self.assertEqual(document.lock_version, 0)
        self.assertEqual(self.client.post(url, {"version": 0, "confirm": True}).status_code, 302)
        self.assertEqual(self.client.get(f"/documents/{document.id}/status/").status_code, 404)

    def test_delete_confirmation_is_read_only_and_discoverable(self):
        document = self.upload(filename="my receipt.png")
        original = document.assets.get(role="SOURCE")
        before = controlled_path(original.relative_path).read_bytes()
        url = f"/documents/{document.id}/delete/"
        response = self.client.get(url)
        self.assertTemplateUsed(response, "documents/delete_confirm.html")
        self.assertContains(response, "my receipt.png")
        self.assertContains(response, "Shared CSV bundles are removed too")
        self.assertEqual(response.context["delete_form"]["version"].value(), 0)
        document.refresh_from_db()
        self.assertEqual(document.lifecycle, "ACTIVE")
        self.assertEqual(document.lock_version, 0)
        self.assertEqual(controlled_path(original.relative_path).read_bytes(), before)
        self.assertContains(self.client.get("/documents/"), f'href="{url}" aria-label="Delete my receipt.png"')
        self.assertContains(self.client.get(f"/documents/{document.id}/"), f'href="{url}"')
        self.client.logout()
        self.assertRedirects(self.client.get(url), f"/login/?next={url}", fetch_redirect_response=False)

    def test_confirmation_handles_rejected_sources_escaped_names_and_busy_workspace(self):
        document = self.upload(filename="<receipt>.png")
        Document.objects.filter(pk=document.pk).update(source_state="REJECTED", lock_version=2)
        url = f"/documents/{document.id}/delete/"
        response = self.client.get(url)
        self.assertContains(response, "&lt;receipt&gt;.png")
        self.assertEqual(response.context["delete_form"]["version"].value(), 2)
        from django.db import OperationalError
        with patch("documents.views.request_deletion", side_effect=OperationalError):
            response = self.client.post(url, {"version": 2, "confirm": True})
        self.assertContains(response, "Deletion was not started", status_code=503)
        self.assertEqual(response.context["delete_form"]["version"].value(), "2")
        self.assertEqual(Document.objects.get(pk=document.pk).lifecycle, "ACTIVE")

    def test_old_claim_and_missing_output_cannot_publish_success(self):
        document = self.upload()
        attempt = claim_next()
        ProcessingAttempt.objects.filter(id=attempt.id).update(deadline_at=timezone.now() - timedelta(seconds=6))
        recover_expired()
        self.assertFalse(publish(attempt, {"status": "READY"}, "unused"))
        document.refresh_from_db()
        retry(document.id, self.owner, document.lock_version)
        attempt = claim_next()
        with patch("documents.worker.subprocess.Popen") as fake:
            child = fake.return_value
            child.poll.return_value = 0
            child.returncode = 0
            child.pid = 99999999
            run_attempt(attempt)
        attempt.refresh_from_db()
        self.assertEqual(attempt.error_code, "OUTPUT_MISSING")
        self.assertFalse(document.assets.filter(role="RASTER").exists())

    def test_only_one_worker_and_active_attempt_are_allowed(self):
        document = self.upload()
        with worker_lock():
            with self.assertRaisesRegex(RuntimeError, "already running"):
                with worker_lock():
                    pass
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProcessingAttempt.objects.create(document=document, sequence=2, source_sha256=document.source_sha256)

    def test_orphan_cleanup_preserves_recent_and_referenced_sources(self):
        document = self.upload()
        recent = self.root / "sources" / str(uuid.uuid4())
        recent.mkdir(mode=0o700)
        orphan = self.root / "sources" / str(uuid.uuid4())
        orphan.mkdir(mode=0o700)
        (orphan / "original.png").write_bytes(image_bytes())
        old = time.time() - 25 * 60 * 60
        os.utime(orphan, (old, old))
        referenced = self.root / "sources" / str(document.id)
        os.utime(referenced, (old, old))
        cleanup_orphans()
        self.assertTrue(recent.exists())
        self.assertTrue(referenced.exists())
        self.assertFalse(orphan.exists())


class DecoderDeadlineTests(SimpleTestCase):
    def test_decoder_hard_alarm_bounds_a_blocked_native_read(self):
        with TemporaryDirectory(prefix="bidoc-decoder-deadline-") as temporary:
            root = Path(temporary)
            source = root / "blocked.png"
            os.mkfifo(source, 0o600)
            result = subprocess.run([sys.executable, str(settings.BASE_DIR / "documents/prepare_source.py"),
                                     str(source), str(root), "1", "20000000", "83886080"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            self.assertEqual(result.returncode, -signal.SIGALRM)
