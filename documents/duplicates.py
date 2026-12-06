"""Exact explainable candidate pairs; no automatic merge or deletion."""
import hashlib
import json

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from documents.models import CollectionState, Document, DuplicateCase, ReviewEvent

RULE_VERSION = "duplicates/v1"


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def touch_collection(owner_id):
    state, _ = CollectionState.objects.get_or_create(owner_id=owner_id)
    CollectionState.objects.filter(pk=state.pk).update(generation=F("generation")+1)


def normal(value):
    return " ".join(value.casefold().split()) if isinstance(value, str) else ""


def basis(document):
    payload = document.current_revision.payload if document.current_revision_id else {}
    fields = payload.get("fields", {})
    values = {name: field.get("value") if field.get("state") == "PRESENT" else None for name, field in fields.items()}
    return {"source": document.source_sha256, "supplier": normal(values.get("supplier")),
            "number": normal(values.get("document_number")), "date": values.get("document_date"),
            "currency": values.get("currency"), "total": values.get("total"), "kind": payload.get("document_kind")}


def clear_approval(document_id, case, reason):
    item = Document.objects.get(id=document_id)
    if item.reviewed_revision_id:
        ReviewEvent.objects.create(document=item, revision=item.reviewed_revision, kind="APPROVAL_CLEARED",
                                   duplicate_case=case, reason=reason)
    Document.objects.filter(pk=item.pk).update(reviewed_revision=None, lock_version=F("lock_version")+1)


def reconcile(document):
    """Caller holds an IMMEDIATE transaction; matches are indexed and owner-bound."""
    data = basis(document)
    receipt = fingerprint([data[k] for k in ("supplier", "date", "currency", "total")]) if (
        data["kind"] == "RECEIPT" and not data["number"] and data["supplier"] and data["date"]
        and data["currency"] in ("USD", "ZWG") and type(data["total"]) is int) else ""
    Document.objects.filter(pk=document.pk).update(match_supplier=data["supplier"], match_number=data["number"], match_receipt=receipt)
    matching = Q(source_sha256=document.source_sha256)
    if data["supplier"] and data["number"]:
        matching |= Q(match_supplier=data["supplier"], match_number=data["number"])
    if receipt:
        matching |= Q(match_receipt=receipt)
    peers = Document.objects.filter(owner_id=document.owner_id, lifecycle="ACTIVE").exclude(pk=document.pk).filter(matching).select_related("current_revision")
    retained = []
    if document.lifecycle == "ACTIVE":
        for peer in peers:
            other = basis(peer)
            rules = []
            if data["source"] == other["source"]:
                rules.append("EXACT_SOURCE")
            if data["supplier"] and data["number"] and (data["supplier"], data["number"]) == (other["supplier"], other["number"]):
                rules.append("SUPPLIER_IDENTIFIER")
            if receipt and peer.match_receipt == receipt:
                rules.append("RECEIPT_TRANSACTION")
            if not rules:
                continue
            left, right = sorted((document.id, peer.id), key=str)
            ordered = [data, other] if left == document.id else [other, data]
            digest = fingerprint({"version": RULE_VERSION, "rules": rules, "basis": ordered})
            case, created = DuplicateCase.objects.get_or_create(owner_id=document.owner_id, left_id=left, right_id=right,
                defaults={"rules": rules, "fingerprint": digest})
            reopened = created or not case.active or case.fingerprint != digest
            if reopened:
                case.active, case.rules, case.fingerprint = True, rules, digest
                case.decision, case.reason, case.decided_at = "PENDING", "", None
                case.save()
                for identity in (left, right):
                    clear_approval(identity, case, "A new or changed duplicate candidate needs a decision.")
            retained.append(case.id)
    DuplicateCase.objects.filter(Q(left=document) | Q(right=document), active=True).exclude(id__in=retained).update(active=False)
    touch_collection(document.owner_id)
    document.refresh_from_db()


def decide(case_id, owner, left_version, right_version, expected_fingerprint, decision, reason):
    from documents.services import WorkflowError
    if decision not in ("DUPLICATE", "SEPARATE") or not reason.strip() or len(reason) > 1000:
        raise WorkflowError("Choose a duplicate decision and give a reason.")
    with transaction.atomic():
        case = DuplicateCase.objects.select_related("left", "right").filter(id=case_id, owner=owner, active=True).first()
        if not case or case.left.lifecycle != "ACTIVE" or case.right.lifecycle != "ACTIVE":
            raise WorkflowError("This duplicate case is no longer available.")
        if (case.left.lock_version != left_version or case.right.lock_version != right_version
                or case.fingerprint != expected_fingerprint):
            raise WorkflowError("The duplicate context changed. Reload both records before deciding.")
        case.decision, case.reason, case.decided_at = decision, reason.strip(), timezone.now()
        case.save()
        for item in (case.left, case.right):
            clear_approval(item.id, case, "A duplicate decision changed the review context.")
            ReviewEvent.objects.create(document=item, revision=item.current_revision, actor=owner, kind="DUPLICATE_DECISION",
                duplicate_case=case, fingerprint=case.fingerprint, reason=reason.strip(), details={"decision": decision, "rules": case.rules})
        touch_collection(owner.id)
