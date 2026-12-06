"""Reviewed point-in-time CSV captures; no file I/O inside write transactions."""
import csv
from datetime import timedelta
import hashlib
from io import BytesIO, StringIO
import json
import os
import shutil
import tempfile
import time
import unicodedata
import uuid
from zipfile import ZIP_DEFLATED, ZipFile

from django.conf import settings
from django.core import signing
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from documents.duplicates import fingerprint
from documents.extraction_presentation import minor_text
from documents.models import CollectionState, Document, DuplicateCase, ExportItem, ExportRun
from documents.review import finding_fingerprint, review_state, verify_assets
from documents.services import WorkflowError
from documents.storage import controlled_path, make_directory

SCHEMA = "bidoc-csv/v1"
SALT = "bidoc.reviewed-export.v1"
PREVIEW_SECONDS = 600
MAX_RECORDS = 100
MAX_DUPLICATE_CONTEXT = 1000
MAX_BYTES = 10 * 1024 * 1024
RECORD_COLUMNS = (
    "record_id", "revision_id", "revision", "source_sha256", "document_kind", "document_number",
    "supplier", "document_date", "currency", "subtotal", "tax", "total", "reviewed_at",
    "tax_presentation", "row_status", "exported_row_count", "document_number_state", "subtotal_state", "tax_state",
)
ROW_COLUMNS = ("record_id", "revision_id", "row_id", "description", "quantity", "unit_price", "amount")

IMPORT_GUIDE = """BiDoc reviewed CSV bundle — schema bidoc-csv/v1

This is a snapshot of reviewed financial data at capture time. It contains no
receipt images, reconstructed receipts or source/history files. Original source
bytes remain separate. Review does not establish tax validity or OCR accuracy.

Extract this ZIP before importing either CSV. In LibreOffice Calc Text Import:
  1. Choose UTF-8, separated by comma, text delimiter double quote, from row 1.
  2. Select ALL columns in the preview and set Column type to Text.
  3. Disable Evaluate formulas, Detect special numbers, Detect scientific notation
     and Trim spaces. Enable Format quoted field as text.
  4. Check the preview, then import. Save as ODS to retain these text types.
     Reopening the original CSV requires the same import settings every time.

All columns as Text preserves leading-zero identifiers, ISO dates, exact decimal
strings, 64-bit amounts and up to 24 significant digits. Convert only deliberate
working copies to numbers; spreadsheet precision can round large amounts. CSV
itself has no types. Double-click defaults, other spreadsheet products, and any
accounting-system import are outside this tested consumer contract.

Both CSVs have headers, UTF-8 without BOM, comma separation, CRLF record endings
and double-quoted cells. Amounts have exactly two decimal places, decimal point,
no grouping or currency symbol. Quantity/unit price are canonical decimals.
currency is explicitly USD or ZWG (ZiG); no exchange-rate conversion occurs.
Join line_items.csv to records.csv by record_id AND revision_id. Only COMPLETE
rows are exported. Other declarations are header-only, with zero exported rows;
manifest.json retains the declaration/reason and optional-field states/reasons.
Blank optional values are unresolved/absent, never zero. Numeric zero is 0.00.

Untrusted text beginning with formula-like characters (including after Unicode
normalisation/leading spaces), or containing control/format/separator characters,
is prefixed with visible text:. Controls and line separators are represented as
literal \\uXXXX escapes. Normal text is unchanged. Changed cells and the rule are
listed in manifest.json and the preview. The original remains in the saved record.
Do not remove text: and evaluate the result. This is a conservative transformation
for the named import workflow, not a universal spreadsheet-safety guarantee.

manifest.json records capture/selection, exclusions, duplicate inclusion, review
declarations, validation findings, schema/rules/extractor versions and CSV hashes.
Acknowledged discrepancies retain the printed/saved values; no amount is repaired.
Later edits never rewrite this bundle. Deleting an involved source revokes and
purges the retained server bundle. Downloaded copies/manual backups cannot be
recalled. Generated does not mean received, imported or accepted by an accountant.
"""


def safe_text(value):
    """Detect on a normalized copy; preserve ordinary text, visibly escape controls."""
    value = str(value)
    normalized = unicodedata.normalize("NFKC", value)
    leading = normalized.lstrip()
    controls = any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in value)
    dangerous = bool(leading and leading[0] in "=+-@")
    if not (controls or dangerous):
        return value, None
    escaped = "".join(f"\\u{ord(c):04x}" if unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") else c for c in value)
    return "text:" + escaped, "control_or_format" if controls else "formula_like_prefix"


def selection(values):
    if not values or len(values) > MAX_RECORDS:
        raise WorkflowError("Select between 1 and 100 documents for one CSV bundle.")
    try:
        ids = sorted({str(uuid.UUID(str(value))) for value in values})
    except (ValueError, TypeError, AttributeError):
        raise WorkflowError("Choose documents from your workspace.") from None
    if len(ids) != len(values):
        raise WorkflowError("Select each document only once.")
    return ids


def captured_record(document):
    revision = document.current_revision
    payload = revision.payload
    fields = payload["fields"]
    event = document.review_events.filter(revision=revision, kind="REVIEWED").first()
    acknowledgments = []
    for check in revision.check_report["checks"]:
        if check["status"] == "DISCREPANCY":
            accepted = document.review_events.filter(revision=revision, kind="ACKNOWLEDGED", fingerprint=finding_fingerprint(check)).first()
            if accepted:
                acknowledgments.append({"fingerprint": accepted.fingerprint, "reason": accepted.reason})
    record = {"record_id": str(document.id), "revision_id": str(revision.id), "revision": str(revision.revision_number),
              "source_sha256": document.source_sha256, "document_kind": payload.get("document_kind", "UNKNOWN"),
              "reviewed_at": event.created_at.isoformat() if event else "", "tax_presentation": payload["tax_presentation"],
              "row_status": payload["row_status"]}
    for name, field in fields.items():
        value = field["value"] if field["state"] == "PRESENT" else None
        record[name] = minor_text(value) if name in ("subtotal", "tax", "total") and value is not None else str(value) if value is not None else ""
    for name in ("document_number", "subtotal", "tax"):
        record[name+"_state"] = fields[name]["state"]
    rows = []
    if payload["row_status"] == "COMPLETE":
        for row in payload["rows"]:
            rows.append({"record_id": str(document.id), "revision_id": str(revision.id), "row_id": row["id"],
                         **{name: str(row[name]["value"]) for name in ("description", "quantity", "unit_price")},
                         "amount": minor_text(row["amount"]["value"])})
    record["exported_row_count"] = str(len(rows))
    context = {"record_id": str(document.id), "revision_id": str(revision.id),
               "extractor_version": payload.get("extraction_version", payload.get("extractor", "unknown")),
               "review": {"approved": True, "event_id": str(event.id), "reviewed_at": event.created_at.isoformat()},
               "checks": {key: revision.check_report[key] for key in ("version", "rounding", "tolerance_minor", "checks")},
               "row_reason": payload.get("row_reason", ""),
               "absence_reason": payload.get("absence_reason", ""),
               "optional_fields": {name: {key: fields[name].get(key) for key in ("state", "reason", "origin")}
                                   for name in ("document_number", "subtotal", "tax")},
               "confirmations": {name: payload.get(name+"_confirmation", {}) for name in ("date", "currency", "tax")},
               "field_origins": {name: field.get("origin", "UNKNOWN") for name, field in fields.items()},
               "hosted": payload.get("hosted"),
               "acknowledgments": acknowledgments}
    return {"record": record, "rows": rows, "context": context}


def database_context(owner, ids):
    """Caller holds a short transaction. Every selected identity must be owned."""
    documents = list(Document.objects.filter(owner=owner, id__in=ids, lifecycle="ACTIVE").select_related("current_revision").order_by("id"))
    if len(documents) != len(ids):
        raise WorkflowError("The selection is unavailable. Choose documents from your workspace again.")
    generation = CollectionState.objects.filter(owner=owner).values_list("generation", flat=True).first() or 0
    cases = list(DuplicateCase.objects.filter(owner=owner, active=True).filter(Q(left_id__in=ids) | Q(right_id__in=ids)).order_by("id").values(
        "id", "left_id", "right_id", "fingerprint", "decision", "reason", "rules")[:MAX_DUPLICATE_CONTEXT+1])
    if len(cases) > MAX_DUPLICATE_CONTEXT:
        raise WorkflowError("This selection has too many duplicate links for one bounded export. Select fewer records or resolve the collection first.")
    cases = [{**case, **{key: str(case[key]) for key in ("id", "left_id", "right_id")},
              "both_selected": str(case["left_id"]) in ids and str(case["right_id"]) in ids} for case in cases]
    entries = []
    for document in documents:
        blockers = []
        if document.lifecycle != "ACTIVE":
            blockers.append("Deletion is in progress; access is revoked.")
        if document.source_state != "VALID":
            blockers.append("A verified source is required.")
        state = review_state(document)
        if not state["reviewed"]:
            blockers.append("The current saved revision is not reviewed.")
        blockers.extend(state["blockers"])
        if not blockers and not document.review_events.filter(revision_id=document.current_revision_id, kind="REVIEWED").exists():
            blockers.append("The saved review event is unavailable.")
        entries.append({"id": str(document.id), "filename": document.original_filename, "version": document.lock_version,
                        "revision_id": str(document.current_revision_id) if document.current_revision_id else None,
                        "blockers": blockers, "data": captured_record(document) if not blockers else None})
    return {"generation": generation, "entries": entries, "cases": cases}, documents


def inspect_selection(owner, ids):
    with transaction.atomic():
        context, documents = database_context(owner, ids)
    database_digest = fingerprint(context)
    for entry, document in zip(context["entries"], documents):
        if entry["blockers"]:
            continue
        try:
            verify_assets(document)
        except WorkflowError as exc:
            entry["blockers"].append(str(exc))
            entry["data"] = None
    return context, database_digest


def csv_payload(entries):
    changes = []
    files = {}
    for filename, columns, is_rows in (("records.csv", RECORD_COLUMNS, False), ("line_items.csv", ROW_COLUMNS, True)):
        stream = StringIO(newline="")
        writer = csv.writer(stream, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
        writer.writerow(columns)
        for entry in entries:
            if entry["blockers"]:
                continue
            data = entry["data"]
            for row in data["rows"] if is_rows else [data["record"]]:
                values = []
                for column in columns:
                    value, reason = safe_text(row[column])
                    values.append(value)
                    if reason:
                        changes.append({"file": filename, "record_id": entry["id"], "row_id": row.get("row_id"),
                                        "column": column, "reason": reason, "exported_text": value})
                writer.writerow(values)
        files[filename] = stream.getvalue().encode("utf-8")
    return files, changes


def preview(owner, values):
    ids = selection(values)
    context, _ = inspect_selection(owner, ids)
    _, changes = csv_payload(context["entries"])
    token = signing.dumps({"owner": owner.pk, "ids": ids, "digest": fingerprint(context), "nonce": str(uuid.uuid4())}, salt=SALT, compress=True)
    return preview_display(context, token, changes)


def preview_display(context, token, changes):
    eligible = [entry for entry in context["entries"] if not entry["blockers"]]
    return {"context": context, "token": token, "changes": changes, "selected_count": len(context["entries"]),
            "eligible_count": len(eligible), "blocked_count": len(context["entries"])-len(eligible),
            "complete_count": sum(entry["data"]["record"]["row_status"] == "COMPLETE" for entry in eligible),
            "row_count": sum(len(entry["data"]["rows"]) for entry in eligible),
            "duplicates": [case for case in context["cases"] if case["decision"] == "DUPLICATE" and
                           any(entry["id"] in (case["left_id"], case["right_id"]) for entry in eligible)]}


def capture(owner, token, *, exclude_blocked=False, include_duplicates=False, duplicate_reason=""):
    try:
        signed = signing.loads(token, salt=SALT, max_age=PREVIEW_SECONDS)
        if signed["owner"] != owner.pk:
            raise ValueError
        ids = selection(signed["ids"])
        nonce = uuid.UUID(signed["nonce"])
    except (signing.BadSignature, KeyError, ValueError, TypeError):
        raise WorkflowError("This export preview is invalid or expired. Open a fresh preview.") from None
    # Expired tokens cannot be replayed; an identical accepted confirmation is idempotent.
    existing = ExportRun.objects.filter(owner=owner, preview_nonce=nonce).first()
    if existing:
        return existing
    context, database_digest = inspect_selection(owner, ids)
    if fingerprint(context) != signed["digest"]:
        raise WorkflowError("The selection or workspace changed. Open a fresh export preview.")
    files, changes = csv_payload(context["entries"])
    display = preview_display(context, token, changes)
    if not display["eligible_count"]:
        raise WorkflowError("No selected records are eligible. Review a record before exporting.")
    if display["blocked_count"] and not exclude_blocked:
        raise WorkflowError("Explicitly confirm exclusion of the blocked records, or change the selection.")
    if display["duplicates"] and (not include_duplicates or not duplicate_reason.strip() or len(duplicate_reason) > 1000):
        raise WorkflowError("Including confirmed duplicates requires an explicit confirmation and a reason.")
    identity = uuid.uuid4()
    # Create once, before capture. A deletion can remove this directory, and generation
    # never recreates it, so late output cannot resurrect a deleted bundle.
    try:
        make_directory(f"exports/{identity}")
    except OSError:
        raise WorkflowError("The private export directory is unavailable. No capture was created.") from None
    try:
        with transaction.atomic():
            current, documents = database_context(owner, ids)
            if fingerprint(current) != database_digest:
                raise WorkflowError("The selection changed during capture. Open a fresh export preview.")
            accepted = [entry for entry in context["entries"] if not entry["blockers"]]
            snapshot = {"schema": SCHEMA, "generation": context["generation"], "entries": accepted,
                        "excluded": [{"id": entry["id"], "filename": entry["filename"], "reasons": entry["blockers"]}
                                     for entry in context["entries"] if entry["blockers"]],
                        "duplicate_context": context["cases"], "include_duplicates": bool(display["duplicates"]),
                        "duplicate_reason": duplicate_reason.strip() if display["duplicates"] else "",
                        "text_transformations": changes}
            if len(json.dumps(snapshot, ensure_ascii=True).encode()) > MAX_BYTES:
                raise WorkflowError("This snapshot exceeds the export limit. Select fewer records.")
            run = ExportRun.objects.create(id=identity, owner=owner, preview_nonce=nonce, snapshot=snapshot)
            related_ids = set(ids)
            for case in context["cases"]:
                related_ids.update((case["left_id"], case["right_id"]))
            included_ids = {entry["id"] for entry in accepted}
            references = Document.objects.filter(owner=owner, id__in=related_ids)
            ExportItem.objects.bulk_create([ExportItem(run=run, document=doc, revision_id=doc.current_revision_id,
                                                      included=str(doc.id) in included_ids) for doc in references])
    except BaseException as exc:
        shutil.rmtree(controlled_path(f"exports/{identity}"), ignore_errors=True)
        if isinstance(exc, IntegrityError):
            existing = ExportRun.objects.filter(owner=owner, preview_nonce=nonce).first()
            if existing:
                return existing
        raise
    generate(run, files)
    try:
        run.refresh_from_db()
    except ExportRun.DoesNotExist:
        raise WorkflowError("The source was deleted during generation. This bundle is unavailable.") from None
    if run.status == "REVOKED":
        raise WorkflowError("An involved source is being deleted. This bundle is unavailable.")
    return run


def bundle_bytes(run, files):
    manifest = {"schema": SCHEMA, "export_id": str(run.id), "captured_at": run.captured_at.isoformat(),
                "collection_generation": run.snapshot["generation"], "rules": {"checks": "financial-checks/v1", "duplicates": "duplicates/v1"},
                "records": [entry["data"]["context"] for entry in run.snapshot["entries"]],
                "excluded": run.snapshot["excluded"], "duplicate_context": run.snapshot["duplicate_context"],
                "duplicate_inclusion": {"confirmed": run.snapshot["include_duplicates"], "reason": run.snapshot["duplicate_reason"]},
                "text_safety": {"rule": "visible-text-prefix/v1", "transformations": run.snapshot["text_transformations"]},
                "csv": {name: {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw), "columns": list(RECORD_COLUMNS if name == "records.csv" else ROW_COLUMNS)}
                        for name, raw in files.items()}, "import": {"consumer": "LibreOffice Calc", "column_types": "ALL TEXT", "guide": "IMPORT.txt"}}
    content = {**files, "manifest.json": json.dumps(manifest, ensure_ascii=True, indent=2).encode(), "IMPORT.txt": IMPORT_GUIDE.encode()}
    if sum(map(len, content.values())) > MAX_BYTES:
        raise ValueError("Export size limit")
    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        for name, raw in content.items():
            archive.writestr(name, raw)
    if output.tell() > MAX_BYTES:
        raise ValueError("Export size limit")
    return output.getvalue()


def generate(run, files):
    directory = controlled_path(f"exports/{run.id}")
    staging = None
    try:
        raw = bundle_bytes(run, files)
        fd, staging = tempfile.mkstemp(dir=directory)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        relative = f"exports/{run.id}/bundle.zip"
        os.replace(staging, controlled_path(relative))
        with transaction.atomic():
            # Capture remains valid after edits, but deletion revokes every related run.
            available = ExportRun.objects.filter(pk=run.pk, status="GENERATING").exists()
            deleting = ExportItem.objects.filter(run_id=run.pk).exclude(document__lifecycle="ACTIVE").exists()
            if available and not deleting:
                ExportRun.objects.filter(pk=run.pk, status="GENERATING").update(status="COMPLETE", relative_path=relative,
                    byte_count=len(raw), sha256=hashlib.sha256(raw).hexdigest(), finished_at=timezone.now())
                return
            if deleting:
                ExportRun.objects.filter(pk=run.pk).update(status="REVOKED")
    except (OSError, ValueError):
        ExportRun.objects.filter(pk=run.pk, status="GENERATING").update(status="FAILED", error_code="GENERATION_FAILED", finished_at=timezone.now())
    finally:
        if staging:
            try:
                os.unlink(staging)
            except OSError:
                pass
    shutil.rmtree(directory, ignore_errors=True)


def revoke_for_document(document):
    """Called inside the deletion transaction, before any file cleanup."""
    ExportRun.objects.filter(items__document=document).update(status="REVOKED")


def purge_for_document(document):
    revoke_for_document(document)
    for run in ExportRun.objects.filter(items__document=document):
        directory = controlled_path(f"exports/{run.id}")
        if directory.exists():
            shutil.rmtree(directory)
        # Remove the entire multi-record snapshot; surviving source records remain.
        ExportRun.objects.filter(pk=run.pk).delete()


def recover_exports():
    """An interrupted synchronous generator is never presented as a completed file."""
    cutoff = timezone.now() - timedelta(minutes=5)
    ExportRun.objects.filter(status="GENERATING", captured_at__lt=cutoff).update(status="FAILED", error_code="INTERRUPTED", finished_at=timezone.now())
    for run in ExportRun.objects.filter(status__in=["FAILED", "REVOKED"]):
        directory = controlled_path(f"exports/{run.id}")
        if directory.exists():
            shutil.rmtree(directory)
    root = settings.BIDOC_DATA_DIR / "exports"
    if root.exists():
        for directory in root.iterdir():
            try:
                identity = uuid.UUID(directory.name)
            except ValueError:
                continue
            if (not directory.is_symlink() and directory.is_dir() and directory.stat().st_mtime < time.time()-86400
                    and not ExportRun.objects.filter(pk=identity).exists()):
                shutil.rmtree(controlled_path(f"exports/{identity}"))
