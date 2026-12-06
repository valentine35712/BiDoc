"""Immutable financial corrections and explicit, version-checked review actions."""
import copy
import uuid

from django.db import transaction
from django.db.models import Max, Q

from documents.duplicates import fingerprint, reconcile, touch_collection
from documents.extraction import VERSION
from documents.financial_checks import check_record
from documents.financial_values import date_value, decimal_value
from documents.models import Document, DuplicateCase, RecordRevision, ReviewEvent
from documents.services import WorkflowError
from documents.storage import open_verified


def current_document(document_id, owner):
    document = Document.objects.select_related("current_revision").filter(id=document_id, owner=owner).first()
    if not document:
        raise WorkflowError("The document is no longer available.")
    return document


def editable(document, version, revision=None):
    if document.lifecycle != "ACTIVE" or not document.current_revision_id:
        raise WorkflowError("A saved source and extraction draft are required.")
    if document.lock_version != version or (revision and document.current_revision_id != revision):
        raise WorkflowError("This record changed. Your submitted values are not saved; compare them with the current revision.")
    if document.attempts.filter(status__in=["QUEUED", "RUNNING"]).exists():
        raise WorkflowError("Processing is active. Your saved work is available; wait before editing or reviewing.")


def verify_assets(document):
    if document.source_state != "VALID" or not document.current_revision_id:
        raise WorkflowError("A verified source is required.")
    refs = document.current_revision.payload["recognition"]
    identities = [("SOURCE", None, document.source_sha256), ("RASTER", refs["raster_id"], refs["raster_sha256"]),
                  ("OCR_JSON", refs["evidence_asset_id"], None)]
    for role, identity, digest in identities:
        query = document.assets.filter(role=role)
        asset = query.filter(pk=identity).first() if identity else query.first()
        if not asset or (digest and asset.sha256 != digest):
            raise WorkflowError("The source evidence is missing or changed. Restore it before reviewing.")
        try:
            with open_verified(asset):
                pass
        except OSError:
            raise WorkflowError("The source evidence is missing or changed. Restore it before reviewing.") from None


def form_initial(document):
    payload = document.current_revision.payload
    result = {"version": document.lock_version, "revision": document.current_revision_id,
              "document_kind": payload.get("document_kind", "UNKNOWN"), "tax_presentation": payload.get("tax_presentation", "UNKNOWN"),
              "row_status": payload.get("row_status", "UNSUPPORTED"), "row_reason": payload.get("row_reason", ""),
              "rows_confirmed": payload.get("rows_confirmed", False), "notes": "",
              "optional_absences_confirmed": payload.get("optional_absences_confirmed", False),
              "absence_reason": payload.get("absence_reason", ""), "adjustments_present": payload.get("adjustments_detected", False)}
    for name, field in payload["fields"].items():
        if name == "currency":
            result[name] = field["value"] or ""
        else:
            result[name] = field.get("raw", "")
    for name in ("date", "currency", "tax"):
        confirmation = payload.get(name+"_confirmation", {})
        result[name+"_confirmed"] = confirmation.get("confirmed", False)
        result[name+"_reason"] = confirmation.get("reason", "")
    if payload.get("date_confirmation", {}).get("basis") == "USER_DECLARED":
        result["confirmed_date"] = payload["fields"]["document_date"]["value"]
    rows = [{"id": row["id"], **{name: row[name]["raw"] for name in ("description", "quantity", "unit_price", "amount")}}
            for row in payload["rows"]]
    return result, rows


def corrected_field(previous, raw, name, notes):
    if previous and raw == previous.get("raw", ""):
        return copy.deepcopy(previous)
    field = {"raw": raw, "value": None, "state": "MISSING", "origin": "USER",
             "evidence": copy.deepcopy(previous.get("evidence", [])), "candidates": [],
             "reason": notes or "Entered by the reviewer; original candidates remain in history."}
    if not raw:
        return field
    if name in ("subtotal", "tax", "total", "amount"):
        field["value"], field["state"], parse_reason = decimal_value(raw, 2, money=True)
    elif name in ("quantity", "unit_price"):
        field["value"], field["state"], parse_reason = decimal_value(raw, 3 if name == "quantity" else 4, allow_currency=name == "unit_price")
    elif name == "document_date":
        field["value"], field["state"], parse_reason = date_value(raw)
    else:
        field["value"], field["state"], parse_reason = raw, "PRESENT", ""
    if field["state"] != "PRESENT":
        field["reason"] = parse_reason
    return field


def save_corrections(document_id, owner, data, row_data):
    document = Document.objects.select_related("current_revision").filter(id=document_id, owner=owner).first()
    if not document:
        raise WorkflowError("This document is unavailable.")
    editable(document, data["version"], data["revision"])
    verify_assets(document)  # Hashing stays outside the write transaction.
    old = document.current_revision
    record = copy.deepcopy(old.payload)
    notes = data["notes"]
    for name in ("supplier", "document_number", "document_date", "subtotal", "tax", "total"):
        record["fields"][name] = corrected_field(old.payload["fields"][name], data[name].strip(), name, notes)
    original_currency = old.payload["fields"]["currency"]
    currency = copy.deepcopy(original_currency)
    chosen = data["currency"]
    basis = old.payload.get("currency_confirmation", {}).get("basis", "SOURCE")
    if chosen and (chosen != original_currency["value"] or original_currency.get("origin") == "USER_DECLARED"):
        currency = {**currency, "raw": chosen, "value": chosen, "state": "PRESENT", "origin": "USER_DECLARED",
                    "candidates": [], "reason": data["currency_reason"] or "Proposed user declaration; a reason is required for review."}
        basis = "USER_DECLARED"
    elif not chosen and original_currency["value"] is not None:
        currency = {**currency, "raw": "", "value": None, "state": "MISSING", "origin": "USER", "reason": "Currency left unresolved."}
        basis = "USER_DECLARED"
    record["fields"]["currency"] = currency
    record["currency_confirmation"] = {"confirmed": data["currency_confirmed"], "basis": basis, "reason": data["currency_reason"]}
    date_field = record["fields"]["document_date"]
    date_basis = old.payload.get("date_confirmation", {}).get("basis", "SOURCE")
    if data["confirmed_date"]:
        date_field.update(value=data["confirmed_date"].isoformat(), state="PRESENT", origin="USER_DECLARED",
                          reason=data["date_reason"] or "Proposed date interpretation; a reason is required for review.")
        date_basis = "USER_DECLARED"
    elif old.payload.get("date_confirmation", {}).get("basis") == "USER_DECLARED" and old.payload["fields"]["document_date"].get("origin") == "USER_DECLARED":
        value, state, reason = date_value(data["document_date"])
        date_field.update(value=value, state=state, origin="USER", reason=reason)
    elif date_field.get("origin") == "USER" and data["document_date"] != old.payload["fields"]["document_date"]["raw"]:
        date_basis = "USER_DECLARED"
    record["date_confirmation"] = {"confirmed": data["date_confirmed"], "basis": date_basis, "reason": data["date_reason"]}
    previous_rows = {row["id"]: row for row in old.payload["rows"]}
    rows, seen = [], set()
    for item in row_data:
        if not item or (not item.get("id") and not any(item.get(name) for name in ("description", "quantity", "unit_price", "amount"))):
            continue
        identity = str(item["id"]) if item.get("id") else str(uuid.uuid4())
        if identity in seen or (item.get("id") and identity not in previous_rows):
            raise WorkflowError("A line-item identity is duplicated or belongs to another revision. Nothing was saved.")
        seen.add(identity)
        if item.get("DELETE"):
            continue
        previous = previous_rows.get(identity, {})
        row = {"id": identity, "evidence": copy.deepcopy(previous.get("evidence", [])), "alignment_uncertain": False}
        for name in ("description", "quantity", "unit_price", "amount"):
            row[name] = corrected_field(previous.get(name, {}), item[name].strip(), name, notes)
        rows.append(row)
    if len(rows) > 10:
        raise WorkflowError("At most ten line items are supported. Nothing was saved.")
    record.update(rows=rows, row_status=data["row_status"], row_reason=data["row_reason"], rows_confirmed=data["rows_confirmed"],
                  document_kind=data["document_kind"], tax_presentation=data["tax_presentation"],
                  tax_presentation_origin=old.payload.get("tax_presentation_origin", "LOCAL_RULE") if data["tax_presentation"] == old.payload["tax_presentation"] else "USER",
                  tax_confirmation={"confirmed": data["tax_confirmed"], "reason": data["tax_reason"]},
                  adjustments_detected=data["adjustments_present"], optional_absences_confirmed=data["optional_absences_confirmed"],
                  absence_reason=data["absence_reason"], extraction_version=VERSION)
    report = check_record(record)
    with transaction.atomic():
        document = current_document(document_id, owner)
        editable(document, data["version"], old.id)
        number = (document.revisions.aggregate(number=Max("revision_number"))["number"] or 0)+1
        revision = RecordRevision.objects.create(document=document, revision_number=number, parent=old,
            attempt=old.attempt, actor="USER", payload=record, check_report=report)
        if document.reviewed_revision_id:
            ReviewEvent.objects.create(document=document, revision=document.reviewed_revision, actor=owner,
                                       kind="APPROVAL_CLEARED", reason="Financial corrections created a new draft.")
        document.current_revision, document.reviewed_revision = revision, None
        document.lock_version += 1
        document.save(update_fields=["current_revision", "reviewed_revision", "lock_version", "updated_at"])
        ReviewEvent.objects.create(document=document, revision=revision, actor=owner, kind="SAVED", reason=notes,
                                   details={"previous_revision": str(old.id)})
        reconcile(document)
    return revision


def finding_fingerprint(check):
    return fingerprint({"rules": "financial-checks/v1", "check": check})


def review_state(document):
    revision = document.current_revision
    if not revision:
        return {"blockers": ["No saved extraction draft."], "findings": [], "reviewed": False}
    payload, blockers = revision.payload, []
    if not isinstance(payload.get("fields"), dict) or any(name not in payload["fields"] for name in
            ("supplier", "document_number", "document_date", "currency", "subtotal", "tax", "total")):
        return {"blockers": ["This earlier draft has no financial fields. Read text again to create a current draft."],
                "findings": [], "reviewed": False}
    fields = payload["fields"]
    for name in ("supplier", "document_date", "currency", "total"):
        if fields[name]["state"] != "PRESENT" or fields[name]["value"] is None:
            blockers.append(f"Resolve {name.replace('_', ' ')}.")
    if fields["currency"]["value"] not in ("USD", "ZWG"):
        blockers.append("Choose a supported currency or leave this record as a draft.")
    for name in ("date", "currency"):
        confirmation = payload.get(name+"_confirmation", {})
        if not confirmation.get("confirmed"):
            blockers.append(f"Confirm the {name} against the source.")
        if confirmation.get("basis") == "USER_DECLARED" and not confirmation.get("reason", "").strip():
            blockers.append(f"Give a reason for the {name} declaration.")
    tax = payload.get("tax_confirmation", {})
    if not tax.get("confirmed"):
        blockers.append("Confirm the tax treatment, including if it is not applicable.")
    if payload["tax_presentation"] == "UNKNOWN" and fields["tax"]["state"] == "PRESENT" and not tax.get("reason", "").strip():
        blockers.append("Explain the unresolved tax treatment.")
    optional_missing = any(fields[name]["state"] != "PRESENT" for name in ("document_number", "subtotal", "tax"))
    if optional_missing and (not payload.get("optional_absences_confirmed") or not payload.get("absence_reason", "").strip()):
        blockers.append("Inspect and explain the missing optional fields.")
    if not payload.get("rows_confirmed"):
        blockers.append("Inspect and confirm the line-item declaration.")
    if payload["row_status"] == "COMPLETE":
        if not payload["rows"] or any(row[name]["state"] != "PRESENT" for row in payload["rows"] for name in ("description", "quantity", "unit_price", "amount")):
            blockers.append("Complete line items require every cell and at least one row.")
    elif not payload.get("row_reason", "").strip():
        blockers.append("Give a reason for header-only use of the record.")
    acknowledged = set(ReviewEvent.objects.filter(document=document, revision=revision, kind="ACKNOWLEDGED").values_list("fingerprint", flat=True))
    findings = []
    fresh_report = check_record(payload)
    if revision.check_report.get("version") != fresh_report["version"] or revision.check_report.get("checks") != fresh_report["checks"]:
        blockers.append("Save a new draft to refresh its validation rules.")
    for check in fresh_report["checks"]:
        digest = finding_fingerprint(check)
        if check["status"] == "DISCREPANCY":
            accepted = digest in acknowledged
            findings.append({"fingerprint": digest, "check": check, "acknowledged": accepted})
            if not accepted:
                blockers.append("Acknowledge or correct the amount discrepancy: "+check["id"].split(":")[0])
        if check["status"] == "NOT_CHECKABLE" and "integer range" in check["reason"] and payload["row_status"] == "COMPLETE":
            blockers.append("Line-item arithmetic exceeds the supported range; correct it or declare header-only use.")
    if DuplicateCase.objects.filter(Q(left=document) | Q(right=document), owner_id=document.owner_id, active=True, decision="PENDING").exists():
        blockers.append("Resolve the pending duplicate candidates.")
    if document.attempts.filter(status__in=["QUEUED", "RUNNING"]).exists():
        blockers.append("Wait for processing to finish.")
    return {"blockers": blockers, "findings": findings, "reviewed": document.reviewed_revision_id == revision.id}


def acknowledge(document_id, owner, version, expected_fingerprint, reason):
    if not reason.strip() or len(reason) > 1000:
        raise WorkflowError("A reason is required for the discrepancy acknowledgment.")
    with transaction.atomic():
        document = current_document(document_id, owner)
        editable(document, version)
        finding = next((x for x in review_state(document)["findings"] if x["fingerprint"] == expected_fingerprint), None)
        if not finding:
            raise WorkflowError("The amount finding changed. Reload the saved revision.")
        ReviewEvent.objects.create(document=document, revision=document.current_revision, actor=owner, kind="ACKNOWLEDGED",
                                   fingerprint=expected_fingerprint, reason=reason.strip(), details=finding["check"])
        document.reviewed_revision = None
        document.lock_version += 1
        document.save(update_fields=["reviewed_revision", "lock_version", "updated_at"])
        touch_collection(owner.id)


def mark_reviewed(document_id, owner, version):
    document = current_document(document_id, owner)
    editable(document, version)
    verify_assets(document)
    with transaction.atomic():
        document = current_document(document_id, owner)
        editable(document, version)
        state = review_state(document)
        if state["blockers"]:
            raise WorkflowError("Review was not approved: "+" ".join(state["blockers"]))
        document.reviewed_revision = document.current_revision
        document.lock_version += 1
        document.save(update_fields=["reviewed_revision", "lock_version", "updated_at"])
        ReviewEvent.objects.create(document=document, revision=document.current_revision, actor=owner, kind="REVIEWED",
                                   details={"checks_version": "financial-checks/v1", "duplicate_rules": "duplicates/v1"})
        touch_collection(owner.id)
