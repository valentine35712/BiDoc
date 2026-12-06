"""Short durable transitions; decoding and filesystem cleanup stay outside transactions."""
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import time
import uuid

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from documents.models import Asset, Document, ProcessingAttempt, ReviewEvent
from documents.storage import controlled_path, make_directory
from documents.recognition.config import recognition_config


class WorkflowError(Exception):
    pass


def preparation_config():
    return {"version": 1, "max_pixels": settings.BIDOC_MAX_PIXELS,
            "deadline_seconds": settings.BIDOC_JOB_SECONDS, "pdf_dpi": 144,
            "max_artifact_bytes": settings.BIDOC_MAX_ARTIFACT_BYTES}


def ingest(owner, upload):
    name = Path(upload.name.replace("\\", "/")).name[:255]
    suffix = Path(name).suffix.lower()
    types = {".png": (b"\x89PNG\r\n\x1a\n", "image/png"), ".jpg": (b"\xff\xd8\xff", "image/jpeg"),
             ".jpeg": (b"\xff\xd8\xff", "image/jpeg"), ".pdf": (b"%PDF-", "application/pdf")}
    if suffix not in types:
        raise WorkflowError("Choose a PNG, JPEG or single-page PDF.")
    identity = uuid.uuid4()
    relative = f"sources/{identity}/original{suffix}"
    directory = make_directory(f"sources/{identity}")
    fd, staging = tempfile.mkstemp(dir=settings.BIDOC_DATA_DIR / "staging")
    committed = False
    try:
        digest, count, prefix = hashlib.sha256(), 0, b""
        with os.fdopen(fd, "wb") as output:
            for chunk in upload.chunks(64 * 1024):
                count += len(chunk)
                if count > settings.BIDOC_MAX_SOURCE_BYTES:
                    raise WorkflowError("The file exceeds the 10 MiB upload limit.")
                prefix = (prefix + chunk)[:16] if len(prefix) < 16 else prefix
                digest.update(chunk)
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        if not count or not prefix.startswith(types[suffix][0]):
            raise WorkflowError("The file contents do not match its PNG, JPEG or PDF extension.")
        os.replace(staging, controlled_path(relative))
        with transaction.atomic():
            document = Document.objects.create(id=identity, owner=owner, original_filename=name, source_sha256=digest.hexdigest())
            Asset.objects.create(document=document, role=Asset.Role.SOURCE, relative_path=relative,
                                 byte_count=count, sha256=digest.hexdigest(), mime_type=types[suffix][1])
            ProcessingAttempt.objects.create(document=document, sequence=1, source_sha256=digest.hexdigest(), configuration=preparation_config())
            from documents.duplicates import reconcile
            reconcile(document)
        committed = True
        return document
    finally:
        Path(staging).unlink(missing_ok=True)
        if not committed:
            shutil.rmtree(directory)


def retry(document_id, owner, version):
    with transaction.atomic():
        document = Document.objects.filter(id=document_id, owner=owner, lifecycle=Document.Lifecycle.ACTIVE).first()
        if document is None:
            raise WorkflowError("The document is no longer available.")
        latest = document.attempts.first()
        if document.lock_version != version:
            raise WorkflowError("This document changed. Reload it before retrying.")
        if not latest or latest.status != ProcessingAttempt.Status.FAILED or document.source_state == "REJECTED":
            raise WorkflowError("This source cannot be retried in its current state.")
        if latest.kind == "LLM_EXTRACTION":
            raise WorkflowError("A hosted retry requires a fresh input/provider confirmation. Use Hosted assistance.")
        if latest.kind in ("LAYOUT_RECONSTRUCTION","LAYOUT_REBUILD"):
            raise WorkflowError("Use the reconstruction or saved-copy rebuild action to start a fresh bounded layout attempt.")
        if latest.retry_index >= 2:
            if latest.kind == "DOCUMENT_EXTRACTION":
                raise WorkflowError("Two retries have been used. Start an explicit new OCR run with the Read text action.")
            raise WorkflowError("The initial attempt and two retries have been used. Delete and upload a corrected source.")
        ProcessingAttempt.objects.create(document=document, sequence=latest.sequence + 1,
                                         kind=latest.kind, retry_index=latest.retry_index + 1,
                                         input_asset=latest.input_asset, base_revision=document.current_revision,
                                         source_sha256=document.source_sha256,
                                         configuration=preparation_config() if latest.kind == "SOURCE_PREPARATION" else recognition_config())
        if document.reviewed_revision_id:
            ReviewEvent.objects.create(document=document, revision=document.reviewed_revision, actor=owner,
                                       kind="APPROVAL_CLEARED", reason="Processing was retried.")
        document.reviewed_revision = None
        document.lock_version += 1
        document.save(update_fields=["lock_version", "reviewed_revision", "updated_at"])
        from documents.duplicates import touch_collection
        touch_collection(owner.id)


def enqueue_recognition(document, raster, sequence):
    """Caller owns a short write transaction; nothing is decoded or read here."""
    if raster.document_id != document.id or raster.role != "RASTER":
        raise WorkflowError("The preview does not belong to this document.")
    return ProcessingAttempt.objects.create(document=document, sequence=sequence, kind="DOCUMENT_EXTRACTION",
                                            input_asset=raster, base_revision=document.current_revision,
                                            source_sha256=document.source_sha256, configuration=recognition_config())


def request_recognition(document_id, owner, version, confirmed=False):
    with transaction.atomic():
        document = Document.objects.filter(id=document_id, owner=owner, lifecycle="ACTIVE", source_state="VALID").first()
        if document is None:
            raise WorkflowError("A verified source preview is required before reading text.")
        if document.lock_version != version:
            raise WorkflowError("This document changed. Reload it before reading text again.")
        if document.current_revision_id and (document.current_revision.actor == "USER" or document.reviewed_revision_id) and not confirmed:
            raise WorkflowError("Confirm that a fresh extraction creates a new unreviewed draft while keeping your saved corrections in history.")
        latest = document.attempts.first()
        if latest and latest.status in ("QUEUED", "RUNNING"):
            raise WorkflowError("This document is already being processed.")
        raster = document.assets.filter(role="RASTER", attempt__status="SUCCEEDED").order_by("-attempt__sequence").first()
        if raster is None:
            raise WorkflowError("The verified preview is unavailable. Upload the source again.")
        attempt = enqueue_recognition(document, raster, latest.sequence + 1 if latest else 1)
        if document.reviewed_revision_id:
            ReviewEvent.objects.create(document=document, revision=document.reviewed_revision, actor=owner,
                                       kind="APPROVAL_CLEARED", reason="A fresh extraction was requested.")
        document.reviewed_revision = None
        document.lock_version += 1
        document.save(update_fields=["reviewed_revision", "lock_version", "updated_at"])
        from documents.duplicates import touch_collection
        touch_collection(owner.id)
        return attempt


def request_deletion(document_id, owner, version):
    with transaction.atomic():
        document = Document.objects.filter(id=document_id, owner=owner, lifecycle=Document.Lifecycle.ACTIVE).first()
        if document is None:
            raise WorkflowError("The document is no longer available.")
        if document.lock_version != version:
            raise WorkflowError("This document changed. Reload it before deleting.")
        document.lifecycle = Document.Lifecycle.DELETING
        document.reviewed_revision = None
        document.lock_version += 1
        document.save(update_fields=["lifecycle", "reviewed_revision", "lock_version", "updated_at"])
        from documents.duplicates import reconcile
        reconcile(document)
        from documents.exports import revoke_for_document
        revoke_for_document(document)
        document.attempts.filter(status="QUEUED").update(status="CANCELLED", claim_token=None, finished_at=timezone.now())
        # Running children must be stopped or outlive their hard deadline before unlinking.
        document.attempts.filter(status="RUNNING").update(status="CANCELLED", claim_token=None)


def finish_deletions():
    for document in Document.objects.filter(lifecycle="DELETING"):
        if document.attempts.filter(started_at__isnull=False, finished_at__isnull=True).exists():
            continue
        try:
            from documents.exports import purge_for_document
            purge_for_document(document)
            for relative in (f"sources/{document.id}", f"attempts/{document.id}"):
                path = controlled_path(relative)
                if path.exists():
                    shutil.rmtree(path)
        except OSError:
            continue  # Access stays revoked; the worker retries cleanup next pass.
        with transaction.atomic():
            Document.objects.filter(id=document.id, lifecycle="DELETING").delete()


def purge_rejected_sources():
    for asset in Asset.objects.filter(role="SOURCE", document__source_state="REJECTED"):
        try:
            controlled_path(asset.relative_path).unlink(missing_ok=True)
        except OSError:
            pass  # Keep inaccessible and retry after restart/unlink failure.


def cleanup_orphans():
    """Conservative 24-hour grace for interrupted uploads and unpublished workspaces."""
    cutoff = time.time() - 24 * 60 * 60
    from documents.exports import recover_exports
    recover_exports()
    for directory in (settings.BIDOC_DATA_DIR / "staging").iterdir():
        if directory.is_file() and not directory.is_symlink() and directory.stat().st_mtime < cutoff:
            directory.unlink()
    for category in ("sources", "attempts"):
        for directory in (settings.BIDOC_DATA_DIR / category).iterdir():
            try:
                identity = uuid.UUID(directory.name)
            except ValueError:
                continue
            if directory.is_symlink() or not directory.is_dir():
                continue
            if not Document.objects.filter(id=identity).exists() and directory.stat().st_mtime < cutoff:
                shutil.rmtree(controlled_path(f"{category}/{identity}"))
    # A result may exist even though the worker never committed its asset row.
    for attempt in ProcessingAttempt.objects.exclude(status__in=["QUEUED", "RUNNING"]):
        if not attempt.finished_at or attempt.finished_at.timestamp() >= cutoff:
            continue
        parent = controlled_path(f"attempts/{attempt.document_id}/{attempt.id}")
        if not parent.is_dir():
            continue
        retained = set(attempt.assets.values_list("relative_path", flat=True))
        for workspace in parent.iterdir():
            relative = workspace.relative_to(settings.BIDOC_DATA_DIR).as_posix()
            if not any(path.startswith(relative + "/") for path in retained):
                shutil.rmtree(controlled_path(relative))
