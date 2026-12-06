"""A single local worker, fenced publication and independently bounded decoding."""
from contextlib import contextmanager
from datetime import timedelta
import fcntl
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import time
import uuid

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from documents.models import Asset, Document, ProcessingAttempt
from documents.storage import controlled_path, make_directory, open_verified

ERRORS = {
    "CORRUPT_SOURCE": "The source could not be decoded. Upload an intact PNG, JPEG or PDF.",
    "ENCRYPTED_PDF": "Password-protected PDFs are unsupported. Upload an unencrypted copy.",
    "PAGE_LIMIT": "Only one page is supported. Upload a single-page document.",
    "PIXEL_LIMIT": "The page exceeds the 20 megapixel limit. Upload a smaller image or PDF page.",
    "OUTPUT_LIMIT": "The generated preview exceeds the output limit.",
    "DECODE_FAILED": "Source preparation failed. Retry or upload another copy.",
    "RESOURCE_LIMIT": "Processing reached its memory, CPU or output limit.",
    "TIMEOUT": "Processing reached its time limit. You can retry.",
    "INTERRUPTED": "Processing was interrupted. You can retry.",
    "SOURCE_INTEGRITY": "The stored source is missing or changed. Restore a verified backup or upload again.",
    "OUTPUT_MISSING": "No verified preview was produced. You can retry.",
    "OCR_ENGINE_MISSING": "The local Tesseract library is unavailable. Check the OCR setup, then retry.",
    "OCR_MODEL_MISSING": "The English OCR model is missing. Run setup_ocr, then retry.",
    "OCR_MODEL_INTEGRITY": "The English OCR model failed verification. Restore the pinned model, then retry.",
    "OCR_INVALID_OUTPUT": "OCR did not produce consistent text and word geometry. No new draft was saved.",
    "OCR_OUTPUT_LIMIT": "The recognised text or word geometry exceeded its output limit. No new draft was saved.",
    "OCR_FAILED": "Text recognition failed. Your source and any earlier draft remain available.",
    "OCR_OUTPUT_MISSING": "OCR outputs are missing or changed. No new draft was saved.",
    "STALE_DRAFT": "The saved draft changed while OCR was running. The older result was discarded.",
    "LLM_CONFIG": "Hosted assistance is disabled or its private configuration is unavailable.",
    "LLM_UNAVAILABLE": "Hosted assistance is not enabled for this account.",
    "LLM_CONFIG_CHANGED": "The provider configuration changed. Open a fresh confirmation before trying again.",
    "LLM_EMPTY_INPUT": "This OCR contains no readable words to send.",
    "LLM_INPUT_LIMIT": "The OCR input exceeds the 64 KiB hosted-input limit. It was not truncated or sent.",
    "LLM_INPUT_CHANGED": "The consented OCR input is missing or changed. No new draft was saved.",
    "LLM_INVALID_OUTPUT": "The provider response did not meet the bounded extraction contract. The saved draft was retained.",
    "LLM_EVIDENCE": "The suggestions did not match the consented OCR evidence. The saved draft was retained.",
    "LLM_NETWORK": "The provider connection failed. No automatic resend was made; charges may still apply.",
    "LLM_DESTINATION": "The provider destination failed its public-network check. No request was sent.",
    "LLM_TIMEOUT": "The hosted call reached its time limit. No automatic resend was made; provider processing or charges may continue.",
    "LLM_AUTH": "The provider rejected authentication or access. Check the operator's private configuration.",
    "LLM_RATE_LIMIT": "The provider reported a rate or spending limit. No automatic retry was made.",
    "LLM_CONTEXT": "The provider rejected the input size/context. The saved draft was retained.",
    "LLM_PROVIDER": "The provider rejected or failed the request. The private response is retained when available.",
    "LLM_REDIRECT": "The provider returned a redirect. It was not followed.",
    "LLM_PROTOCOL": "The provider returned an unsupported response. No new draft was saved.",
    "LLM_RESPONSE_LIMIT": "The provider response exceeded the 32 KiB limit. No new draft was saved.",
    "LLM_REFUSAL": "The provider declined the extraction. No new draft was saved; usage may still be billed.",
    "LLM_TRUNCATED": "The provider reached the output-token limit. No partial JSON was accepted or automatically retried.",
    "LLM_SECRET_ECHO": "The response contained credential material and was redacted. No new draft was saved.",
    "RECON_INVALID":"The layout output did not meet its geometry/resource contract. Your source and saved work remain available.",
    "RECON_LIMIT":"Layout analysis exceeded a bounded element/output limit. The source and saved work remain available.",
    "RECON_FAILED":"Reconstruction did not complete. No earlier saved copy was replaced.",
    "RECON_RENDERER_CHANGED":"The saved font/renderer profile is unavailable or changed. The retained PDF remains available; restore the pinned environment before rebuilding.",
    "RECON_REPLAY_MISMATCH":"Rebuilt bytes did not match the retained PDF/preview. No saved snapshot was changed.",
}


@contextmanager
def worker_lock():
    fd = os.open(controlled_path("worker.lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError("The worker lock must be a private regular file.")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another BiDoc worker is already running for this workspace.") from exc
        yield
    finally:
        os.close(fd)


def recover_expired():
    # A vanished parent's child has its own OS alarm. Allow exit/reaping grace.
    cutoff = timezone.now() - timedelta(seconds=5)
    with transaction.atomic():
        stale = ProcessingAttempt.objects.filter(deadline_at__lt=cutoff, finished_at__isnull=True)
        for attempt in stale.filter(status__in=["RUNNING", "CANCELLED"]):
            if attempt.status == "RUNNING":
                attempt.status, attempt.error_code = "FAILED", "INTERRUPTED"
            attempt.claim_token = None
            attempt.finished_at = timezone.now()
            attempt.save(update_fields=["status", "error_code", "claim_token", "finished_at"])
            Document.objects.filter(id=attempt.document_id).update(lock_version=F("lock_version") + 1)


def claim_next():
    with transaction.atomic():
        attempt = ProcessingAttempt.objects.filter(status="QUEUED", document__lifecycle="ACTIVE").order_by("created_at", "id").first()
        if attempt is None:
            return None
        attempt.status, attempt.claim_token = "RUNNING", uuid.uuid4()
        attempt.started_at = timezone.now()
        attempt.deadline_at = attempt.started_at + timedelta(seconds=settings.BIDOC_JOB_SECONDS)
        attempt.save(update_fields=["status", "claim_token", "started_at", "deadline_at"])
        return attempt


def still_claimed(attempt):
    return ProcessingAttempt.objects.filter(id=attempt.id, status="RUNNING", claim_token=attempt.claim_token,
                                           source_sha256=attempt.source_sha256, document__lifecycle="ACTIVE",
                                           document__source_sha256=attempt.source_sha256).exists()


def stop_child(child):
    # Always address the whole group, including any future decoder descendants.
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        child.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    child.wait(timeout=2)


def publish(attempt, result, relative):
    with transaction.atomic():
        if not still_claimed(attempt):
            return False
        document = Document.objects.get(id=attempt.document_id)
        if result["status"] == "READY":
            raster = Asset.objects.create(document=document, attempt=attempt, role="RASTER", relative_path=relative + "/page.png",
                                 byte_count=result["bytes"], sha256=result["sha256"], mime_type="image/png",
                                 width=result["width"], height=result["height"])
            document.source_state = "VALID"
            attempt.status, attempt.error_code = "SUCCEEDED", ""
            attempt.configuration = {**attempt.configuration, "decoder_versions": {
                key: result[key] for key in ("pillow", "pdfium", "pypdfium2")}}
        else:
            attempt.status = "FAILED"
            attempt.error_code = result["error"] if result["error"] in ERRORS else "DECODE_FAILED"
            if result["status"] == "REJECTED":
                document.source_state = "REJECTED"
        document.lock_version += 1
        document.save(update_fields=["source_state", "lock_version", "updated_at"])
        attempt.claim_token, attempt.finished_at = None, timezone.now()
        attempt.save(update_fields=["status", "error_code", "claim_token", "finished_at", "configuration"])
        if result["status"] == "READY" and settings.BIDOC_AUTO_OCR:
            from documents.services import enqueue_recognition
            enqueue_recognition(document, raster, attempt.sequence + 1)
    return True


def run_attempt(attempt, should_stop=lambda: False):
    if attempt.kind in (ProcessingAttempt.Kind.LAYOUT_RECONSTRUCTION,ProcessingAttempt.Kind.LAYOUT_REBUILD):
        from documents.reconstruction.workflow import run_reconstruction
        return run_reconstruction(attempt,should_stop)
    if attempt.kind == ProcessingAttempt.Kind.LLM_EXTRACTION:
        from documents.llm.workflow import run_hosted
        return run_hosted(attempt, should_stop)
    if attempt.kind == ProcessingAttempt.Kind.DOCUMENT_EXTRACTION:
        from documents.recognition.workflow import run_recognition
        return run_recognition(attempt, should_stop)
    relative = f"attempts/{attempt.document_id}/{attempt.id}/{attempt.claim_token}"
    workspace = make_directory(relative)
    child = None
    result = {"status": "FAILED", "error": "DECODE_FAILED"}
    try:
        source = Asset.objects.get(document_id=attempt.document_id, role="SOURCE")
        if source.sha256 != attempt.source_sha256:
            raise OSError("Source identity changed")
        with open_verified(source):
            pass
    except (Asset.DoesNotExist, OSError):
        result["error"] = "SOURCE_INTEGRITY"
    else:
        try:
            child = subprocess.Popen([
                sys.executable, str(Path(__file__).with_name("prepare_source.py")),
                str(controlled_path(source.relative_path)), str(workspace),
                str(settings.BIDOC_JOB_SECONDS), str(settings.BIDOC_MAX_PIXELS), str(settings.BIDOC_MAX_ARTIFACT_BYTES),
                str(attempt.deadline_at.timestamp()),
            ], env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"},
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            until = time.monotonic() + max(0, (attempt.deadline_at - timezone.now()).total_seconds())
            while child.poll() is None:
                if should_stop() or not still_claimed(attempt):
                    result["error"] = "INTERRUPTED"
                    break
                if time.monotonic() >= until:
                    result["error"] = "TIMEOUT"
                    break
                time.sleep(0.1)
            else:
                if child.returncode in (-signal.SIGALRM, -signal.SIGXCPU):
                    result["error"] = "TIMEOUT"
                elif child.returncode:
                    result["error"] = "RESOURCE_LIMIT" if child.returncode in (-signal.SIGKILL, -signal.SIGXFSZ) else "DECODE_FAILED"
                else:
                    manifest = workspace / "result.json"
                    if not manifest.is_file() or manifest.stat().st_size > 4096:
                        raise ValueError("Missing bounded manifest")
                    result = json.loads(manifest.read_text(encoding="ascii"))
                    if result.get("status") not in ("READY", "FAILED", "REJECTED"):
                        raise ValueError("Invalid result status")
                    if result["status"] == "READY":
                        width, height, count = result["width"], result["height"], result["bytes"]
                        if (type(width) is not int or type(height) is not int or min(width, height) < 1
                                or width * height > settings.BIDOC_MAX_PIXELS
                                or type(count) is not int or not 0 < count <= settings.BIDOC_MAX_ARTIFACT_BYTES):
                            raise ValueError("Invalid output bounds")
                        candidate = Asset(relative_path=relative + "/page.png", byte_count=count, sha256=result["sha256"])
                        with open_verified(candidate) as raster:
                            if raster.read(8) != b"\x89PNG\r\n\x1a\n":
                                raise ValueError("Invalid raster signature")
        except (OSError, ValueError, KeyError, TypeError):
            result = {"status": "FAILED", "error": "OUTPUT_MISSING"}
        finally:
            if child is not None:
                stop_child(child)
    published = publish(attempt, result, relative)
    # A deletion revoked the claim. Child termination above makes cleanup safe now.
    if not published:
        ProcessingAttempt.objects.filter(id=attempt.id, status="CANCELLED", finished_at__isnull=True).update(finished_at=timezone.now())
    if published and result["status"] == "REJECTED":
        try:
            controlled_path(source.relative_path).unlink(missing_ok=True)
        except OSError:
            pass  # Remains inaccessible; the next housekeeping pass retries.
    if not published or result["status"] != "READY":
        import shutil
        try:
            shutil.rmtree(workspace)
        except OSError:
            pass  # Private leftovers are reconciled on a later startup.
    return published
