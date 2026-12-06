"""Source-bound consent, one queued call, and fenced unreviewed publication."""
import copy
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid

from django.conf import settings
from django.core import signing
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from documents.duplicates import reconcile, touch_collection
from documents.llm.config import (PROFILE, RESPONSE_BYTES, ProviderError, canonical, digest, load_configuration,
                                  read_private, strict_json, write_private)
from documents.llm.schema import PROMPT_VERSION, SCHEMA_SHA256, SYSTEM, input_text, request_body, validate_candidates
from documents.llm.transport import parse_message
from documents.models import Asset, Document, ProcessingAttempt, ProviderCall, RecordRevision, ReviewEvent
from documents.recognition.evidence import RecognitionError, validate_outputs
from documents.review import current_document, editable, verify_assets
from documents.services import WorkflowError
from documents.storage import controlled_path, make_directory, open_verified
from documents.worker import ERRORS, still_claimed, stop_child

SALT = "bidoc.hosted-consent.v1"
CONSENT_SECONDS = 600


def configuration_for(owner):
    try:
        return load_configuration(settings.BIDOC_DATA_DIR, owner.pk)
    except ProviderError as exc:
        raise WorkflowError(ERRORS[exc.code]) from None


def source_input(document):
    verify_assets(document)
    refs = document.current_revision.payload["recognition"]
    contents, assets = {}, {}
    for role, name, limit in (("OCR_JSON", "evidence_asset_id", settings.BIDOC_OCR_MAX_JSON_BYTES),
                              ("OCR_TEXT", "text_asset_id", settings.BIDOC_OCR_MAX_TEXT_BYTES),
                              ("OCR_TSV", "tsv_asset_id", settings.BIDOC_OCR_MAX_TSV_BYTES)):
        asset = document.assets.filter(pk=refs[name], role=role).first()
        if not asset or asset.byte_count > limit:
            raise WorkflowError(ERRORS["LLM_INPUT_CHANGED"])
        try:
            with open_verified(asset) as handle:
                contents[role] = handle.read().decode("utf-8")
        except (OSError, UnicodeError):
            raise WorkflowError(ERRORS["LLM_INPUT_CHANGED"]) from None
        assets[role] = asset
    try:
        evidence = strict_json(contents["OCR_JSON"])
        raster = document.assets.get(pk=refs["raster_id"], role="RASTER")
        tokens = validate_outputs(contents["OCR_TEXT"], contents["OCR_TSV"], raster.width, raster.height, settings.BIDOC_OCR_MAX_WORDS)
        if (canonical(evidence["tokens"]) != canonical(tokens) or evidence["raster"]["id"] != str(raster.id)
                or evidence["raster"]["sha256"] != raster.sha256):
            raise ProviderError("LLM_INPUT_CHANGED")
        text = input_text(evidence)
        body = request_body(text)
    except (ProviderError, RecognitionError, KeyError, ValueError, TypeError, Asset.DoesNotExist) as exc:
        raise WorkflowError(ERRORS.get(getattr(exc, "code", ""), ERRORS["LLM_INPUT_CHANGED"])) from None
    return evidence, assets["OCR_JSON"], text, body


def consent_state(document, profile, evidence_asset, text, body):
    return {"owner": document.owner_id, "document": str(document.id), "version": document.lock_version,
            "base_revision": str(document.current_revision_id), "source_sha256": document.source_sha256,
            "evidence_asset": str(evidence_asset.id), "evidence_sha256": evidence_asset.sha256,
            "input_sha256": digest(text.encode()), "request_sha256": digest(body),
            "configuration_fingerprint": profile.fingerprint, "schema_sha256": SCHEMA_SHA256,
            "prompt_version": PROMPT_VERSION, "prompt_sha256": digest(SYSTEM.encode())}


def preview(document_id, owner):
    document = current_document(document_id, owner)
    editable(document, document.lock_version)
    profile = configuration_for(owner)
    _, asset, text, body = source_input(document)
    state = consent_state(document, profile, asset, text, body)
    token = signing.dumps({"state": state, "nonce": str(uuid.uuid4())}, salt=SALT, compress=True)
    lines = {}
    for item in strict_json(text)["tokens"]:
        lines.setdefault(item["line_id"], []).append(item["text"])
    return {"document": document, "profile": profile.public(), "input_text": text, "request_body": body.decode(),
            "display_lines": [{"id": identity, "text": " ".join(words)} for identity, words in lines.items()],
            "input_bytes": len(text.encode()), "token": token}


def confirm(document_id, owner, token, consent):
    if consent is not True:
        raise WorkflowError("Confirm this one hosted call, its input/destination and possible provider charges.")
    try:
        signed = signing.loads(token, salt=SALT, max_age=CONSENT_SECONDS)
        state, nonce = signed["state"], uuid.UUID(signed["nonce"])
        if state["owner"] != owner.pk or state["document"] != str(document_id):
            raise ValueError
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        raise WorkflowError("This hosted confirmation is invalid or expired. Open a fresh confirmation.") from None
    prior = ProviderCall.objects.filter(consent_nonce=nonce, attempt__document_id=document_id,
                                       attempt__document__owner=owner, attempt__document__lifecycle="ACTIVE").first()
    if prior:
        return prior.attempt
    document = current_document(document_id, owner)
    editable(document, state["version"], uuid.UUID(state["base_revision"]))
    profile = configuration_for(owner)
    _, asset, text, body = source_input(document)
    expected = consent_state(document, profile, asset, text, body)
    if canonical(expected) != canonical(state):
        raise WorkflowError("The input, saved revision or provider configuration changed. Open a fresh confirmation.")
    identity = uuid.uuid4()
    relative = f"attempts/{document.id}/{identity}/input"
    directory = make_directory(relative)
    try:
        write_private(directory, "request.json", body)
        with transaction.atomic():
            document = current_document(document_id, owner)
            editable(document, state["version"], uuid.UUID(state["base_revision"]))
            if document.source_sha256 != state["source_sha256"]:
                raise WorkflowError(ERRORS["LLM_INPUT_CHANGED"])
            sequence = (document.attempts.aggregate(value=Max("sequence"))["value"] or 0)+1
            attempt = ProcessingAttempt.objects.create(id=identity, document=document, sequence=sequence, kind="LLM_EXTRACTION",
                source_sha256=document.source_sha256, input_asset=asset, base_revision=document.current_revision,
                configuration={**state, "provider": profile.public()})
            ProviderCall.objects.create(attempt=attempt, consent_nonce=nonce, consent={**state, "provider": profile.public(),
                "one_call_authorised": True, "possible_charges_acknowledged": True, "previous_saved_work_retained": True})
            Asset.objects.create(document=document, attempt=attempt, role="LLM_IN", relative_path=relative+"/request.json",
                                 byte_count=len(body), sha256=digest(body), mime_type="application/json")
            if document.reviewed_revision_id:
                ReviewEvent.objects.create(document=document, revision=document.reviewed_revision, actor=owner, kind="APPROVAL_CLEARED",
                                           reason="Hosted assistance was explicitly requested; the previous saved draft remains in history.")
            document.reviewed_revision = None
            document.lock_version += 1
            document.save(update_fields=["reviewed_revision", "lock_version", "updated_at"])
            touch_collection(owner.pk)
    except BaseException as exc:
        shutil.rmtree(directory.parent, ignore_errors=True)
        if isinstance(exc, IntegrityError):
            prior = ProviderCall.objects.filter(consent_nonce=nonce, attempt__document_id=document_id,
                attempt__document__owner=owner, attempt__document__lifecycle="ACTIVE").first()
            if prior:
                return prior.attempt
        raise
    return attempt


def safe_metadata(metadata):
    if type(metadata) is not dict:
        raise ProviderError("LLM_PROTOCOL")
    result = {}
    for name in ("http_status", "duration_ms"):
        if name in metadata:
            value = metadata[name]
            if type(value) is not int or not 0 <= value <= (599 if name == "http_status" else 65000):
                raise ProviderError("LLM_PROTOCOL")
            result[name] = value
    for name in ("request_sent", "request_may_have_been_sent", "response_redacted"):
        if name in metadata and type(metadata[name]) is bool:
            result[name] = metadata[name]
    if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", metadata.get("request_id", "")):
        result["request_id"] = metadata["request_id"]
    return result


def publish(attempt, record, report, assets, provenance, failure):
    with transaction.atomic():
        if not still_claimed(attempt):
            return False, failure or "INTERRUPTED"
        document = Document.objects.select_related("current_revision").get(pk=attempt.document_id)
        if document.current_revision_id != attempt.base_revision_id:
            failure = "STALE_DRAFT"
        for asset in assets:
            asset.save(force_insert=True)
        if not failure:
            payload = {**record, "recognition": copy.deepcopy(document.current_revision.payload["recognition"]),
                       "hosted": {"attempt_id": str(attempt.id), **provenance}}
            number = (document.revisions.aggregate(value=Max("revision_number"))["value"] or 0)+1
            revision = RecordRevision.objects.create(document=document, revision_number=number, parent=document.current_revision,
                attempt=attempt, actor="LLM", payload=payload, check_report=report)
            document.current_revision, document.reviewed_revision = revision, None
            ReviewEvent.objects.create(document=document, revision=revision, kind="SAVED", reason="Consented hosted suggestions created an unreviewed draft.")
        document.lock_version += 1
        document.save(update_fields=["current_revision", "reviewed_revision", "lock_version", "updated_at"])
        attempt.status, attempt.error_code = ("FAILED", failure) if failure else ("SUCCEEDED", "")
        attempt.claim_token, attempt.finished_at = None, timezone.now()
        attempt.save(update_fields=["status", "error_code", "claim_token", "finished_at"])
        ProviderCall.objects.filter(attempt=attempt).update(provenance={**provenance, "outcome": failure or "SUCCEEDED"})
        if not failure:
            reconcile(document)
        else:
            touch_collection(document.owner_id)
    return True, failure


def run_hosted(attempt, should_stop=lambda: False):
    relative = f"attempts/{attempt.document_id}/{attempt.id}/{attempt.claim_token}"
    workspace = make_directory(relative)
    failure, record, report, assets, child = None, None, None, [], None
    provenance = {"protocol": PROFILE, "configuration": attempt.configuration.get("provider", {}),
                  "input_sha256": attempt.configuration.get("input_sha256"), "request_sha256": attempt.configuration.get("request_sha256"),
                  "schema_sha256": SCHEMA_SHA256, "prompt_version": PROMPT_VERSION, "prompt_sha256": digest(SYSTEM.encode()),
                  "remote_processing_may_continue": True, "monetary_cost": "unknown"}
    try:
        document = Document.objects.select_related("current_revision").get(pk=attempt.document_id)
        profile = load_configuration(settings.BIDOC_DATA_DIR, document.owner_id)
        if profile.fingerprint != attempt.configuration["configuration_fingerprint"]:
            raise ProviderError("LLM_CONFIG_CHANGED")
        evidence, evidence_asset, text, body = source_input(document)
        if (document.current_revision_id != attempt.base_revision_id or digest(body) != attempt.configuration["request_sha256"]
                or str(evidence_asset.id) != attempt.configuration["evidence_asset"]):
            raise ProviderError("LLM_INPUT_CHANGED")
        input_asset = attempt.assets.get(role="LLM_IN")
        with open_verified(input_asset) as handle:
            if handle.read() != body:
                raise ProviderError("LLM_INPUT_CHANGED")
        if not still_claimed(attempt):
            raise ProviderError("INTERRUPTED")
        task = {"data_dir": str(settings.BIDOC_DATA_DIR), "account_id": document.owner_id,
                "configuration_fingerprint": profile.fingerprint, "schema_sha256": SCHEMA_SHA256, "prompt_version": PROMPT_VERSION,
                "request_path": input_asset.relative_path, "request_sha256": input_asset.sha256, "deadline": attempt.deadline_at.timestamp()}
        write_private(workspace, "task.json", canonical(task))
        child = subprocess.Popen([sys.executable, "-m", "documents.llm.run", str(workspace/"task.json"), str(workspace)], cwd=settings.BASE_DIR,
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        while child.poll() is None:
            if should_stop() or not still_claimed(attempt):
                failure = "INTERRUPTED"
                break
            if timezone.now() >= attempt.deadline_at:
                failure = "LLM_TIMEOUT"
                break
            if load_configuration(settings.BIDOC_DATA_DIR, document.owner_id).fingerprint != profile.fingerprint:
                failure = "LLM_CONFIG_CHANGED"
                break
            time.sleep(.1)
        else:
            if child.returncode:
                failure = "LLM_TIMEOUT" if child.returncode in (-signal.SIGALRM, -signal.SIGXCPU) else "LLM_PROVIDER"
        if child:
            stop_child(child)
            child = None
        if not failure:
            result = strict_json(read_private(workspace, "result.json", 8192))
            provenance.update(safe_metadata(result["metadata"]))
            failure = result.get("error") if result.get("status") == "FAILED" else None
            if (result.get("status") not in ("FAILED", "SUCCEEDED") or (result.get("status") == "FAILED" and failure not in ERRORS)
                    or (result.get("status") == "SUCCEEDED" and result.get("error") != "")):
                raise ProviderError("LLM_PROTOCOL")
            if "response" in result:
                metadata = result["response"]
                if type(metadata["bytes"]) is not int or not 0 < metadata["bytes"] <= RESPONSE_BYTES:
                    raise ProviderError("LLM_RESPONSE_LIMIT")
                asset = Asset(document_id=attempt.document_id, attempt=attempt, role="LLM_OUT", relative_path=relative+"/response.json",
                              byte_count=metadata["bytes"], sha256=metadata["sha256"], mime_type="application/json")
                with open_verified(asset) as handle:
                    raw = handle.read()
                assets.append(asset)
                provenance["response_sha256"] = asset.sha256
                if provenance.get("http_status") == 200:
                    parsed, model_metadata, message_failure = parse_message(raw)
                    provenance.update(model_metadata)
                    if not failure:
                        failure = message_failure
                    if not failure:
                        record, report = validate_candidates(parsed, evidence)
            elif not failure:
                raise ProviderError("LLM_PROTOCOL")
            if not failure and (record is None or provenance.get("http_status") != 200):
                raise ProviderError("LLM_PROTOCOL")
    except ProviderError as exc:
        failure = exc.code
        provenance.update(exc.metadata)
    except WorkflowError:
        failure = "LLM_INPUT_CHANGED"
    except (OSError, ValueError, KeyError, TypeError, AttributeError, Asset.DoesNotExist, Document.DoesNotExist):
        failure = "LLM_PROTOCOL"
    finally:
        if child:
            stop_child(child)
    # Safe provenance is retained for success and failure, outside the write lock.
    provenance["provider_result"] = failure or "VALIDATED_UNREVIEWED"
    try:
        raw = canonical(provenance)
        write_private(workspace, "provenance.json", raw)
        assets.append(Asset(document_id=attempt.document_id, attempt=attempt, role="LLM_META", relative_path=relative+"/provenance.json",
                            byte_count=len(raw), sha256=digest(raw), mime_type="application/json"))
    except OSError:
        failure = "LLM_PROVIDER"
    published, failure = publish(attempt, record, report, assets, provenance, failure)
    if not published:
        ProcessingAttempt.objects.filter(pk=attempt.pk, status="CANCELLED", finished_at__isnull=True).update(finished_at=timezone.now())
        shutil.rmtree(workspace, ignore_errors=True)
    return published and not failure
