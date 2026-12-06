from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import OperationalError
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from documents.forms import CorrectionForm, DeleteForm, DuplicateDecisionForm, FindingForm, LineItemFormSet, UploadForm, VersionForm
from documents.models import Asset, Document, DuplicateCase, ProcessingAttempt, ProviderCall
from documents.services import WorkflowError, ingest, request_deletion, request_recognition, retry
from documents.storage import open_verified
from documents.worker import ERRORS
from documents.recognition.evidence import RecognitionError
from documents.recognition.presentation import native_layout_words, positioned_words
from documents.recognition.layout import layout_plain_text, validate_layout
from documents.recognition.workflow import raster_identity, source_identity
from documents.extraction_presentation import financial_context
from documents.review import acknowledge, form_initial, mark_reviewed, review_state, save_corrections
from documents.duplicates import decide


@login_required
@require_GET
def document_list(request):
    return render_list(request, UploadForm())


def render_list(request, form, status=200):
    from urllib.parse import urlencode
    latest = ProcessingAttempt.objects.filter(document_id=OuterRef("pk")).order_by("-sequence")
    pending = DuplicateCase.objects.filter(Q(left_id=OuterRef("pk")) | Q(right_id=OuterRef("pk")), owner=request.user, active=True, decision="PENDING")
    records = Document.objects.filter(owner=request.user).annotate(latest_status=Subquery(latest.values("status")[:1]), pending_duplicate=Exists(pending))
    unreviewed = Q(reviewed_revision__isnull=True) | ~Q(reviewed_revision=F("current_revision"))
    stats = records.aggregate(total=Count("id", filter=Q(lifecycle="ACTIVE")),
        processing=Count("id", filter=Q(lifecycle="ACTIVE", latest_status__in=["QUEUED", "RUNNING"])),
        drafts=Count("id", filter=Q(lifecycle="ACTIVE", current_revision__isnull=False) & unreviewed),
        attention=Count("id", filter=Q(latest_status="FAILED") | Q(lifecycle="DELETING") | Q(pending_duplicate=True)))
    state = request.GET.get("state", "")
    if state == "processing":
        records = records.filter(lifecycle="ACTIVE", latest_status__in=["QUEUED", "RUNNING"])
    elif state == "drafts":
        records = records.filter(lifecycle="ACTIVE", current_revision__isnull=False).filter(unreviewed)
    elif state == "attention":
        records = records.filter(Q(latest_status="FAILED") | Q(lifecycle="DELETING") | Q(pending_duplicate=True))
    else:
        state = ""
    query = request.GET.get("q", "").strip()[:120]
    if query:
        records = records.filter(original_filename__icontains=query)
    page = Paginator(records.prefetch_related("attempts"), 25).get_page(request.GET.get("page"))
    return render(request, "documents/list.html", {"page_obj": page, "upload_form": form, "stats": stats,
        "state_filter": state, "search_query": query, "pagination_query": urlencode({"q": query, "state": state}),
        "page_title": {"processing": "Processing", "drafts": "OCR drafts", "attention": "Needs attention"}.get(state, "Documents")}, status=status)


def owned_document(request, document_id):
    return get_object_or_404(Document, id=document_id, owner=request.user, lifecycle="ACTIVE")


def detail_response(request, document, error=None, status=200, correction_form=None, row_formset=None):
    attempt = document.attempts.first()
    assets = list(document.assets.select_related("attempt")) if document.source_state == "VALID" else []
    revision = document.current_revision
    if request.GET.get("revision"):
        import uuid
        try:
            revision_id = uuid.UUID(request.GET["revision"])
        except ValueError:
            raise Http404 from None
        revision = get_object_or_404(document.revisions, id=revision_id)
    raster = next((a for a in sorted(assets, key=lambda a: a.attempt.sequence if a.attempt else 0, reverse=True) if a.role == "RASTER"), None)
    text, evidence, draft_assets, draft_error, layout_words = "", None, {}, None, []
    layout, artwork, layout_text_asset, layout_error = None, None, None, None
    if revision:
        try:
            references = revision.payload["recognition"]
            raster = next(a for a in assets if str(a.id) == references["raster_id"] and a.role == "RASTER")
            if raster.sha256 != references["raster_sha256"]:
                raise ValueError("Changed evidence identity")
            for role, field in (("OCR_TEXT", "text_asset_id"), ("OCR_TSV", "tsv_asset_id"), ("OCR_JSON", "evidence_asset_id")):
                asset = next(a for a in assets if str(a.id) == references[field] and a.role == role and str(a.attempt_id) == references["attempt_id"])
                draft_assets[role] = asset
            with open_verified(draft_assets["OCR_TEXT"]) as handle:
                text = handle.read().decode("utf-8")
            import json
            with open_verified(draft_assets["OCR_JSON"]) as handle:
                evidence = json.load(handle)
            if evidence["raster"]["id"] != str(raster.id) or evidence["raster"]["sha256"] != raster.sha256:
                raise ValueError("Changed raster identity")
            layout_words = positioned_words(evidence, raster)
        except (OSError, KeyError, ValueError, StopIteration, RecognitionError):
            text, evidence, draft_assets, layout_words = "", None, {}, []
            draft_error = "This draft's evidence is missing or changed. Restore a verified backup or read the source again."
    if evidence and references.get("layout_asset_id"):
        try:
            import json
            source = next(a for a in assets if a.role == "SOURCE" and a.sha256 == references["source_sha256"])
            layout_asset = next(a for a in assets if str(a.id) == references["layout_asset_id"]
                                and a.role == "LAY_JSON" and str(a.attempt_id) == references["attempt_id"])
            with open_verified(layout_asset) as handle:
                layout = validate_layout(json.load(handle), raster_identity(raster), source_identity(source))
            if layout["state"] == "NATIVE":
                artwork = next(a for a in assets if str(a.id) == references["graphics_asset_id"]
                               and a.role == "LAY_GFX" and str(a.attempt_id) == references["attempt_id"]
                               and a.sha256 == layout["graphics"]["sha256"]
                               and (a.width, a.height) == (raster.width, raster.height))
                with open_verified(artwork):
                    pass
                layout_text_asset = next(a for a in assets if str(a.id) == references["layout_text_asset_id"]
                                        and a.role == "LAY_TEXT" and str(a.attempt_id) == references["attempt_id"])
                with open_verified(layout_text_asset) as handle:
                    layout_text = handle.read().decode("utf-8")
                if layout_text != layout_plain_text(layout):
                    raise RecognitionError("OCR_INVALID_OUTPUT")
                layout_words = native_layout_words(layout)
                text = layout_text
        except (OSError, KeyError, ValueError, TypeError, AttributeError, StopIteration, RecognitionError):
            layout, artwork, layout_text_asset = None, None, None
            layout_error = "The derived layout is unavailable or changed. The saved OCR view is shown instead."
    tokens = evidence["tokens"][:300] if evidence else []
    if artwork:
        tokens = []
        for run in layout["runs"][:300]:
            xs, ys = zip(*run["quad"])
            tokens.append({"text": run["text"], "box": [min(xs), min(ys), max(xs)-min(xs), max(ys)-min(ys)]})
    financial, financial_error = None, None
    if revision and evidence:
        try:
            financial = financial_context(revision.payload, revision.check_report, evidence, raster)
        except (KeyError, TypeError, ValueError, RecognitionError):
            financial_error = "The financial candidates could not be verified. Read the source again to create a new draft."
    historical = bool(revision and revision.id != document.current_revision_id)
    busy = bool(attempt and attempt.status in ("QUEUED", "RUNNING"))
    editing_allowed = bool(revision and evidence and financial and not historical and not busy)
    review = review_state(document) if revision and not historical else None
    if review:
        if not evidence:
            review["blockers"].append("The source evidence is unavailable or changed.")
        from documents.extraction_presentation import minor_text
        for finding in review["findings"]:
            finding["form"] = FindingForm(initial={"version": document.lock_version, "fingerprint": finding["fingerprint"]},
                                           auto_id="ack_"+finding["fingerprint"][:12]+"_%s")
            finding["expected"] = minor_text(finding["check"]["expected_minor"])
            finding["printed"] = minor_text(finding["check"]["printed_minor"])
    if editing_allowed and correction_form is None:
        initial, rows = form_initial(document)
        correction_form = CorrectionForm(initial=initial, auto_id="correction_%s")
        row_formset = LineItemFormSet(initial=rows, prefix="rows")
    duplicate_cases = []
    if not historical:
        from django.db.models import Q
        cases = DuplicateCase.objects.filter(Q(left=document) | Q(right=document), owner=request.user, active=True).select_related("left", "right")
        for case in cases:
            peer = case.right if case.left_id == document.id else case.left
            from documents.duplicates import basis
            from documents.extraction_presentation import minor_text
            comparison = basis(peer)
            peer_total = minor_text(comparison["total"]) if type(comparison["total"]) is int else "Unresolved"
            duplicate_cases.append({"case": case, "peer": peer, "basis": ", ".join({"EXACT_SOURCE": "Identical source file", "SUPPLIER_IDENTIFIER": "Same supplier and document number", "RECEIPT_TRANSACTION": "Same supplier, date, currency and total"}[rule] for rule in case.rules),
                "comparison": {"date": comparison["date"] or "Unresolved", "currency": comparison["currency"] or "Unresolved", "total": peer_total},
                "form": DuplicateDecisionForm(initial={"left_version": case.left.lock_version, "right_version": case.right.lock_version,
                    "fingerprint": case.fingerprint, "decision": case.decision if case.decision != "PENDING" else "SEPARATE", "reason": case.reason}, auto_id="duplicate_"+case.id.hex+"_%s")})
    provider_history = [{"call": call, "assets": [asset for asset in assets if asset.attempt_id == call.attempt_id and asset.role in ("LLM_IN", "LLM_OUT", "LLM_META")]}
                        for call in ProviderCall.objects.filter(attempt__document=document).select_related("attempt").order_by("-attempt__sequence")[:50]]
    return render(request, "documents/detail.html", {
        "document": document, "attempt": attempt, "attempts": document.attempts.all(),
        "source": next((a for a in assets if a.role == "SOURCE"), None),
        "raster": raster, "revision": revision, "revisions": document.revisions.all(),
        "historical": historical,
        "recognised_text": text[:20_000], "text_preview_shortened": len(text) > 20_000,
        "evidence": evidence, "tokens": tokens,
        "layout_words": layout_words,
        "native_layout": bool(layout and layout["state"] == "NATIVE"), "artwork": artwork,
        "layout_error": layout_error,
        "financial": financial, "financial_error": financial_error,
        "correction_form": correction_form, "row_formset": row_formset, "editing_allowed": editing_allowed,
        "review_state": review, "duplicate_cases": duplicate_cases,
        "review_events": document.review_events.select_related("revision").all()[:100],
        "provider_history": provider_history,
        "layout_snapshots":document.layout_snapshots.all()[:20],"layout_busy":busy,
        "draft_text": layout_text_asset or draft_assets.get("OCR_TEXT"), "raw_ocr_text": draft_assets.get("OCR_TEXT"), "draft_tsv": draft_assets.get("OCR_TSV"),
        "draft_json": draft_assets.get("OCR_JSON"), "draft_error": draft_error,
        "can_extract": bool(not historical and document.source_state == "VALID" and not busy),
        "failure": ERRORS.get(attempt.error_code, "Source preparation failed.") if attempt and attempt.error_code else None,
        "can_retry": bool(attempt and attempt.kind in ("SOURCE_PREPARATION","DOCUMENT_EXTRACTION") and attempt.status == "FAILED" and attempt.retry_index < 2 and document.source_state != "REJECTED"),
        "delete_form": DeleteForm(initial={"version": document.lock_version}), "error": error,
    }, status=status)


@login_required
@require_POST
def upload_document(request):
    form = UploadForm(request.POST, request.FILES)
    if getattr(request, "upload_limit_exceeded", False):
        form.add_error(None, "The file exceeds the 10 MiB upload limit.")
    if form.is_valid():
        try:
            document = ingest(request.user, form.cleaned_data["source"])
        except WorkflowError as exc:
            form.add_error("source", str(exc))
        except (OperationalError, OSError):
            form.add_error(None, "The upload was not saved. Check storage and retry when the workspace is available.")
        else:
            return redirect("documents:detail", document_id=document.id)
    return render_list(request, form, status=400)


@login_required
@require_GET
def document_detail(request, document_id):
    return detail_response(request, owned_document(request, document_id))


@login_required
@require_GET
def document_status(request, document_id):
    document = owned_document(request, document_id)
    attempt = document.attempts.first()
    return JsonResponse({"status": attempt.status if attempt else "UNAVAILABLE", "label": attempt.display_status if attempt else "Unavailable",
                         "error": ERRORS.get(attempt.error_code, "") if attempt else "", "version": document.lock_version})


@login_required
@require_GET
def asset_download(request, document_id, asset_id):
    document = owned_document(request, document_id)
    if document.source_state != "VALID":
        raise Http404
    asset = get_object_or_404(Asset, id=asset_id, document=document)
    terminal_hosted = asset.role in ("LLM_IN", "LLM_OUT", "LLM_META") and asset.attempt and asset.attempt.kind == "LLM_EXTRACTION" and asset.attempt.status in ("FAILED", "SUCCEEDED")
    if asset.role != "SOURCE" and not terminal_hosted and (not asset.attempt or asset.attempt.status != "SUCCEEDED"):
        raise Http404
    try:
        handle = open_verified(asset)
    except OSError:
        return render(request, "documents/asset_unavailable.html", status=409)
    extension = {"image/png": ".png", "image/jpeg": ".jpg", "application/pdf": ".pdf", "text/plain": ".txt", "text/tab-separated-values": ".tsv", "application/json": ".json","font/ttf":".ttf"}[asset.mime_type]
    response = FileResponse(handle, content_type=asset.mime_type, as_attachment=asset.role not in ("RASTER", "LAY_GFX","REC_PNG","REC_GFX","REC_FONT"),
                            filename=f"bidoc-{document.id}-{asset.role.lower()}{extension}")
    response["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response


@login_required
@require_POST
def retry_document(request, document_id):
    document = owned_document(request, document_id)
    form = VersionForm(request.POST)
    if not form.is_valid():
        return detail_response(request, document, "The retry request was invalid. Reload this page.", 400)
    try:
        retry(document.id, request.user, form.cleaned_data["version"])
    except WorkflowError as exc:
        return detail_response(request, document, str(exc), 409)
    except OperationalError:
        return detail_response(request, document, "The workspace is busy. Retry shortly.", 503)
    return redirect("documents:detail", document_id=document.id)


@login_required
@require_POST
def extract_document(request, document_id):
    document = owned_document(request, document_id)
    form = VersionForm(request.POST)
    if not form.is_valid():
        return detail_response(request, document, "Reload this page before reading text again.", 400)
    try:
        request_recognition(document.id, request.user, form.cleaned_data["version"], confirmed=request.POST.get("confirm_reprocess") == "on")
    except WorkflowError as exc:
        return detail_response(request, document, str(exc), 409)
    except OperationalError:
        return detail_response(request, document, "The workspace is busy. Please retry shortly.", 503)
    return redirect("documents:detail", document_id=document.id)


@login_required
@require_http_methods(["GET", "POST"])
def delete_document(request, document_id):
    document = owned_document(request, document_id)
    def confirmation(form, error=None, status=200):
        return render(request, "documents/delete_confirm.html", {
            "document": document, "delete_form": form, "error": error,
        }, status=status)

    if request.method == "GET":
        return confirmation(DeleteForm(initial={"version": document.lock_version}))
    form = DeleteForm(request.POST)
    if not form.is_valid():
        return confirmation(form, "Nothing was deleted. Check the confirmation below.", 400)
    try:
        request_deletion(document.id, request.user, form.cleaned_data["version"])
    except WorkflowError as exc:
        return confirmation(form, str(exc), 409)
    except OperationalError:
        return confirmation(form, "The workspace is busy. Deletion was not started. Retry shortly.", 503)
    return redirect("documents:list")


@login_required
@require_POST
def save_document(request, document_id):
    document = owned_document(request, document_id)
    form = CorrectionForm(request.POST, auto_id="correction_%s")
    rows = LineItemFormSet(request.POST, prefix="rows")
    if not (form.is_valid() and rows.is_valid()):
        return detail_response(request, document, "Nothing was saved. Check the form errors below.", 400, form, rows)
    try:
        save_corrections(document.id, request.user, form.cleaned_data, rows.cleaned_data)
    except WorkflowError as exc:
        document.refresh_from_db()
        return detail_response(request, document, str(exc), 409, form, rows)
    except OperationalError:
        return detail_response(request, document, "The workspace is busy. Your submitted values are not saved; retry shortly.", 503, form, rows)
    return redirect("documents:detail", document_id=document.id)


@login_required
@require_POST
def review_document(request, document_id):
    document = owned_document(request, document_id)
    form = VersionForm(request.POST)
    if not form.is_valid():
        return detail_response(request, document, "Reload the saved record before reviewing.", 400)
    try:
        mark_reviewed(document.id, request.user, form.cleaned_data["version"])
    except WorkflowError as exc:
        document.refresh_from_db()
        return detail_response(request, document, str(exc), 409)
    except OperationalError:
        return detail_response(request, document, "The workspace is busy. Review was not approved; retry shortly.", 503)
    return redirect("documents:detail", document_id=document.id)


@login_required
@require_POST
def acknowledge_finding(request, document_id):
    document = owned_document(request, document_id)
    form = FindingForm(request.POST)
    if not form.is_valid():
        return detail_response(request, document, "Give a reason for the current amount discrepancy. Nothing was acknowledged.", 400)
    try:
        acknowledge(document.id, request.user, form.cleaned_data["version"], form.cleaned_data["fingerprint"], form.cleaned_data["reason"])
    except WorkflowError as exc:
        document.refresh_from_db()
        return detail_response(request, document, str(exc), 409)
    except OperationalError:
        return detail_response(request, document, "The workspace is busy. The finding was not acknowledged.", 503)
    return redirect("documents:detail", document_id=document.id)


@login_required
@require_POST
def decide_duplicate(request, document_id, case_id):
    document = owned_document(request, document_id)
    get_object_or_404(DuplicateCase.objects.filter(Q(left=document) | Q(right=document)), pk=case_id, owner=request.user, active=True)
    form = DuplicateDecisionForm(request.POST)
    if not form.is_valid():
        return detail_response(request, document, "Choose a duplicate decision and give a reason. Nothing was changed.", 400)
    try:
        data = form.cleaned_data
        decide(case_id, request.user, data["left_version"], data["right_version"], data["fingerprint"], data["decision"], data["reason"])
    except WorkflowError as exc:
        document.refresh_from_db()
        return detail_response(request, document, str(exc), 409)
    except OperationalError:
        return detail_response(request, document, "The workspace is busy. The duplicate decision was not saved.", 503)
    return redirect("documents:detail", document_id=document.id)

