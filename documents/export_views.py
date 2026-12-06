from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import OperationalError
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from documents.exports import capture, preview
from documents.forms import ExportConfirmForm
from documents.models import ExportRun
from documents.services import WorkflowError
from documents.storage import open_verified


@login_required
@require_GET
def export_list(request):
    page = Paginator(ExportRun.objects.filter(owner=request.user).exclude(status="REVOKED"), 25).get_page(request.GET.get("page"))
    return render(request, "documents/exports.html", {"page_obj": page, "state_filter": "exports"})


@login_required
@require_POST
def export_preview(request):
    try:
        result = preview(request.user, request.POST.getlist("documents"))
    except WorkflowError as exc:
        return render(request, "documents/export_error.html", {"error": str(exc), "state_filter": "exports"}, status=400)
    except OperationalError:
        return render(request, "documents/export_error.html", {"error": "The workspace is busy. Try opening the preview again.", "state_filter": "exports"}, status=503)
    return render(request, "documents/export_preview.html", {**result, "form": ExportConfirmForm(initial={"token": result["token"]}), "state_filter": "exports"})


@login_required
@require_POST
def export_capture(request):
    form = ExportConfirmForm(request.POST)
    try:
        if not form.is_valid():
            raise WorkflowError("The confirmation is incomplete. Open a fresh preview and check the selections.")
        run = capture(request.user, **form.cleaned_data)
    except WorkflowError as exc:
        return render(request, "documents/export_error.html", {"error": str(exc), "state_filter": "exports"}, status=409)
    except OperationalError:
        return render(request, "documents/export_error.html", {"error": "The workspace is busy. No new download was reported as ready. Try again.", "state_filter": "exports"}, status=503)
    return redirect("documents:export-detail", run_id=run.id)


@login_required
@require_GET
def export_detail(request, run_id):
    run = get_object_or_404(ExportRun, pk=run_id, owner=request.user)
    if run.status == "REVOKED":
        raise Http404
    return render(request, "documents/export_detail.html", {"run": run, "state_filter": "exports"})


@login_required
@require_GET
def export_download(request, run_id):
    run = get_object_or_404(ExportRun, pk=run_id, owner=request.user, status="COMPLETE")
    if run.items.exclude(document__lifecycle="ACTIVE").exists():
        raise Http404
    try:
        handle = open_verified(run)
    except OSError:
        ExportRun.objects.filter(pk=run.pk, status="COMPLETE").update(status="FAILED", error_code="BUNDLE_INTEGRITY")
        return render(request, "documents/export_error.html", {"error": "The retained bundle is missing or changed. Create a fresh export from the reviewed records.", "state_filter": "exports"}, status=409)
    # Recheck after hashing; a concurrent deletion revokes new authorisations.
    if not ExportRun.objects.filter(pk=run.pk, owner=request.user, status="COMPLETE").exists():
        handle.close()
        raise Http404
    response = FileResponse(handle, as_attachment=True, filename=f"bidoc-reviewed-{run.id}.zip", content_type="application/zip")
    response["X-Content-Type-Options"] = "nosniff"
    return response
