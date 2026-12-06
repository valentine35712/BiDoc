from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import OperationalError
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_POST

from documents.forms import HostedConsentForm
from documents.llm.config import ProviderError, load_configuration, read_private, strict_json
from documents.llm.workflow import confirm, preview
from documents.services import WorkflowError
from documents.views import owned_document


@login_required
@require_GET
def connection_status(request):
    profile, diagnostic = None, None
    try:
        configuration = load_configuration(settings.BIDOC_DATA_DIR, request.user.pk)
        profile = configuration.public()
        try:
            result = strict_json(read_private(settings.BIDOC_DATA_DIR, "llm/diagnostic.json", 8192))
            if result.get("configuration_fingerprint") == configuration.fingerprint:
                diagnostic = {key: result.get(key) for key in ("tested_at", "outcome", "usage", "contract_validated")}
        except ProviderError:
            pass
    except ProviderError:
        pass
    return render(request, "documents/llm_status.html", {"profile": profile, "diagnostic": diagnostic, "state_filter": "hosted"})


@login_required
@require_GET
def consent_preview(request, document_id):
    owned_document(request, document_id)
    try:
        context = preview(document_id, request.user)
    except WorkflowError as exc:
        return render(request, "documents/llm_error.html", {"error": str(exc), "document_id": document_id, "state_filter": "hosted"}, status=409)
    except OperationalError:
        return render(request, "documents/llm_error.html", {"error": "The workspace is busy. Try preparing the confirmation again.", "document_id": document_id, "state_filter": "hosted"}, status=503)
    return render(request, "documents/llm_consent.html", {**context, "form": HostedConsentForm(initial={"token": context["token"]}), "state_filter": "hosted"})


@login_required
@require_POST
def consent_confirm(request, document_id):
    owned_document(request, document_id)
    form = HostedConsentForm(request.POST)
    try:
        if not form.is_valid():
            raise WorkflowError("Confirm the input, destination and possible charges before requesting one hosted call.")
        confirm(document_id, request.user, **form.cleaned_data)
    except WorkflowError as exc:
        return render(request, "documents/llm_error.html", {"error": str(exc), "document_id": document_id, "state_filter": "hosted"}, status=409)
    except (OperationalError, OSError):
        return render(request, "documents/llm_error.html", {"error": "The request could not be queued. Check storage and try a fresh confirmation.", "document_id": document_id, "state_filter": "hosted"}, status=503)
    return redirect("documents:detail", document_id=document_id)
