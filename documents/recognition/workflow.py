"""Recognition orchestration; all file/engine work happens before atomic publish."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

from django.conf import settings
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from documents.models import Asset, Document, ProcessingAttempt, RecordRevision, ReviewEvent
from documents.recognition.config import ADAPTER_VERSION, MODEL_SHA256
from documents.recognition.evidence import RecognitionError, validate_outputs
from documents.extraction import validate_extraction
from documents.recognition.layout import layout_plain_text, validate_layout
from documents.storage import controlled_path, make_directory, open_verified
from documents.worker import ERRORS, still_claimed, stop_child

OUTPUTS = {"text.txt": ("OCR_TEXT", "text/plain", "BIDOC_OCR_MAX_TEXT_BYTES"),
           "words.tsv": ("OCR_TSV", "text/tab-separated-values", "BIDOC_OCR_MAX_TSV_BYTES"),
           "recognition.json": ("OCR_JSON", "application/json", "BIDOC_OCR_MAX_JSON_BYTES")}
LAYOUT_OUTPUTS = {"layout.json": ("LAY_JSON", "application/json", "BIDOC_OCR_MAX_JSON_BYTES"),
                  "layout.txt": ("LAY_TEXT", "text/plain", "BIDOC_OCR_MAX_TEXT_BYTES"),
                  "graphics.png": ("LAY_GFX", "image/png", "BIDOC_MAX_ARTIFACT_BYTES")}


def raster_identity(asset):
    return {"id": str(asset.id), "attempt_id": str(asset.attempt_id), "sha256": asset.sha256,
            "width": asset.width, "height": asset.height, "page": 1}


def source_identity(asset):
    return {"id": str(asset.id), "sha256": asset.sha256, "mime_type": asset.mime_type}


def canonical_json(value):
    try:
        return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError):
        raise RecognitionError("OCR_INVALID_OUTPUT") from None


def validate_artifacts(attempt, workspace, relative, result, raster):
    filenames = set(result["artifacts"])
    if not set(OUTPUTS) <= filenames or filenames - (set(OUTPUTS) | set(LAYOUT_OUTPUTS)):
        raise RecognitionError("OCR_OUTPUT_MISSING")
    assets, contents = [], {}
    for filename, (role, mime, limit_name) in (OUTPUTS | LAYOUT_OUTPUTS).items():
        if filename not in filenames:
            continue
        metadata = result["artifacts"][filename]
        count = metadata["bytes"]
        if type(count) is not int or not 0 <= count <= getattr(settings, limit_name):
            raise RecognitionError("OCR_OUTPUT_LIMIT")
        asset = Asset(document_id=attempt.document_id, attempt=attempt, role=role,
                      relative_path=relative + "/" + filename, byte_count=count,
                      sha256=metadata["sha256"], mime_type=mime)
        with open_verified(asset) as handle:
            if filename == "graphics.png":
                import struct
                header = handle.read(24)
                if (len(header) != 24 or header[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
                        or struct.unpack(">II", header[16:24]) != (raster.width, raster.height)):
                    raise RecognitionError("OCR_INVALID_OUTPUT")
                asset.width, asset.height = raster.width, raster.height
            else:
                contents[filename] = handle.read().decode("utf-8", errors="strict")
        assets.append(asset)
    evidence = json.loads(contents["recognition.json"])
    tokens = validate_outputs(contents["text.txt"], contents["words.tsv"], raster.width, raster.height, settings.BIDOC_OCR_MAX_WORDS)
    if (type(evidence["schema_version"]) is not int or evidence["schema_version"] != 1
            or canonical_json(evidence["raster"]) != canonical_json(raster_identity(raster))
            or canonical_json(evidence["tokens"]) != canonical_json(tokens)
            or type(evidence["empty"]) is not bool or evidence["empty"] != (not bool(tokens))):
        raise RecognitionError("OCR_INVALID_OUTPUT")
    provenance = evidence["provenance"]
    if (provenance != result["provenance"] or provenance["adapter"] != ADAPTER_VERSION
            or provenance["engine"] != "Tesseract" or not provenance["engine_version"].startswith("5.")
            or provenance["model_sha256"] != MODEL_SHA256 or provenance["language"] != "eng"
            or any(type(provenance[name]) is not int for name in ("psm", "oem", "threads"))
            or provenance["psm"] != 3 or provenance["oem"] != 1 or provenance["threads"] != 1
            or len(provenance["library_sha256"]) != 64):
        raise RecognitionError("OCR_INVALID_OUTPUT")
    validate_extraction(evidence["extraction"], evidence)
    if "layout.json" in contents:
        source = Asset.objects.get(document_id=attempt.document_id, role="SOURCE")
        if source.sha256 != attempt.source_sha256:
            raise RecognitionError("SOURCE_INTEGRITY")
        layout = validate_layout(json.loads(contents["layout.json"]), raster_identity(raster), source_identity(source), settings.BIDOC_OCR_MAX_WORDS)
        graphic = next((a for a in assets if a.role == "LAY_GFX"), None)
        if bool(graphic) != (layout["state"] == "NATIVE") or (graphic and graphic.sha256 != layout["graphics"]["sha256"]):
            raise RecognitionError("OCR_INVALID_OUTPUT")
        if (("layout.txt" in contents) != (layout["state"] == "NATIVE")
                or (layout["state"] == "NATIVE" and contents["layout.txt"] != layout_plain_text(layout))):
            raise RecognitionError("OCR_INVALID_OUTPUT")
    elif filenames & {"graphics.png", "layout.txt"}:
        raise RecognitionError("OCR_INVALID_OUTPUT")
    return assets, evidence


def publish_recognition(attempt, assets, evidence, failure=None):
    with transaction.atomic():
        if not still_claimed(attempt):
            return False
        document = Document.objects.get(id=attempt.document_id)
        if document.current_revision_id != attempt.base_revision_id:
            failure = "STALE_DRAFT"
        if not failure:
            raster = Asset.objects.filter(id=attempt.input_asset_id, document=document, role="RASTER").first()
            if not raster or evidence["raster"] != raster_identity(raster) or document.source_state != "VALID":
                failure = "SOURCE_INTEGRITY"
        if not failure:
            for asset in assets:
                asset.save(force_insert=True)
            references = {asset.role: str(asset.id) for asset in assets}
            recognition = {"attempt_id": str(attempt.id), "source_sha256": attempt.source_sha256,
                           "raster_id": str(raster.id), "raster_sha256": raster.sha256,
                           "text_asset_id": references["OCR_TEXT"], "tsv_asset_id": references["OCR_TSV"],
                           "evidence_asset_id": references["OCR_JSON"], "word_count": len(evidence["tokens"])}
            if "LAY_JSON" in references:
                recognition["layout_asset_id"] = references["LAY_JSON"]
            if "LAY_GFX" in references:
                recognition["graphics_asset_id"] = references["LAY_GFX"]
            if "LAY_TEXT" in references:
                recognition["layout_text_asset_id"] = references["LAY_TEXT"]
            number = (document.revisions.aggregate(number=Max("revision_number"))["number"] or 0) + 1
            revision = RecordRevision.objects.create(document=document, revision_number=number,
                parent=document.current_revision, attempt=attempt,
                payload={**evidence["extraction"]["record"], "recognition": recognition},
                check_report=evidence["extraction"]["check_report"])
            document.current_revision = revision
            document.reviewed_revision = None
            attempt.status, attempt.error_code = "SUCCEEDED", ""
            attempt.configuration = {**attempt.configuration, "provenance": evidence["provenance"]}
        else:
            attempt.status = "FAILED"
            attempt.error_code = failure if failure in ERRORS else "OCR_FAILED"
        document.lock_version += 1
        document.save(update_fields=["current_revision", "reviewed_revision", "lock_version", "updated_at"])
        attempt.claim_token, attempt.finished_at = None, timezone.now()
        attempt.save(update_fields=["status", "error_code", "claim_token", "finished_at", "configuration"])
        if not failure:
            ReviewEvent.objects.create(document=document, revision=revision, kind="SAVED", reason="Local extraction created an unreviewed draft.")
            from documents.duplicates import reconcile
            reconcile(document)
    return not bool(failure)


def run_recognition(attempt, should_stop=lambda: False):
    relative = f"attempts/{attempt.document_id}/{attempt.id}/{attempt.claim_token}"
    workspace = make_directory(relative)
    child, assets, evidence, failure = None, [], None, "OCR_FAILED"
    try:
        raster = Asset.objects.get(id=attempt.input_asset_id, document_id=attempt.document_id, role="RASTER", attempt__status="SUCCEEDED")
        source = Asset.objects.get(document_id=attempt.document_id, role="SOURCE", sha256=attempt.source_sha256)
        with open_verified(raster):
            pass
        with open_verified(source):
            pass
    except (Asset.DoesNotExist, OSError):
        failure = "SOURCE_INTEGRITY"
    else:
        task = {"library": str(settings.BIDOC_TESSERACT_LIBRARY), "tessdata": str(settings.BIDOC_TESSDATA_DIR),
                "raster": raster_identity(raster), "source": source_identity(source),
                "source_path": str(controlled_path(source.relative_path)), "deadline": attempt.deadline_at.timestamp(),
                "limits": {"max_pixels": settings.BIDOC_MAX_PIXELS, "seconds": settings.BIDOC_JOB_SECONDS,
                           "text_bytes": settings.BIDOC_OCR_MAX_TEXT_BYTES, "tsv_bytes": settings.BIDOC_OCR_MAX_TSV_BYTES,
                           "json_bytes": settings.BIDOC_OCR_MAX_JSON_BYTES, "max_words": settings.BIDOC_OCR_MAX_WORDS,
                           "graphics_bytes": settings.BIDOC_MAX_ARTIFACT_BYTES}}
        specification = workspace / "task.json"
        fd = os.open(specification, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            json.dump(task, handle)
        try:
            child = subprocess.Popen([sys.executable, "-m", "documents.recognition.run", str(controlled_path(raster.relative_path)),
                                      str(workspace), str(specification)], cwd=settings.BASE_DIR,
                env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "OMP_THREAD_LIMIT": "1", "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"},
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            until = time.monotonic() + max(0, (attempt.deadline_at - timezone.now()).total_seconds())
            while child.poll() is None:
                if should_stop() or not still_claimed(attempt):
                    failure = "INTERRUPTED"
                    break
                if time.monotonic() >= until:
                    failure = "TIMEOUT"
                    break
                time.sleep(0.1)
            else:
                if child.returncode in (-signal.SIGALRM, -signal.SIGXCPU):
                    failure = "TIMEOUT"
                elif child.returncode:
                    failure = "RESOURCE_LIMIT" if child.returncode in (-signal.SIGKILL, -signal.SIGXFSZ) else "OCR_FAILED"
                else:
                    manifest = workspace / "result.json"
                    if not manifest.is_file() or manifest.stat().st_size > 4096:
                        raise RecognitionError("OCR_OUTPUT_MISSING")
                    result = json.loads(manifest.read_text(encoding="ascii"))
                    if result["status"] == "FAILED":
                        failure = result["error"] if result["error"] in ERRORS else "OCR_FAILED"
                    elif result["status"] == "RECOGNISED":
                        assets, evidence = validate_artifacts(attempt, workspace, relative, result, raster)
                        failure = None
                    else:
                        raise RecognitionError("OCR_INVALID_OUTPUT")
        except RecognitionError as exc:
            failure = exc.code
        except (OSError, UnicodeError, ValueError, KeyError, TypeError, AttributeError):
            failure = "OCR_OUTPUT_MISSING"
        finally:
            if child is not None:
                stop_child(child)
    published = publish_recognition(attempt, assets, evidence, failure)
    if not published:
        ProcessingAttempt.objects.filter(id=attempt.id, status="CANCELLED", finished_at__isnull=True).update(finished_at=timezone.now())
        try:
            shutil.rmtree(workspace)
        except OSError:
            pass
    return published
