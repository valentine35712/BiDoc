from datetime import timedelta
import hashlib

from django.conf import settings
from django.contrib.auth import login
from django.contrib.auth.views import LoginView
from django.db import IntegrityError, OperationalError, transaction
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from documents.forms import SignUpForm
from documents.models import AuthWindow


def rate_key(request, action):
    # Trust the direct peer address only; proxy headers are not identity.
    user = request.POST.get("username", "")[:150].casefold() if action == "login" else ""
    raw = f"{action}:{request.META.get('REMOTE_ADDR', '')}:{user}:{settings.SECRET_KEY}"
    return hashlib.sha256(raw.encode()).hexdigest()


def consume_attempt(request, action, limit, seconds):
    key, now = rate_key(request, action), timezone.now()
    with transaction.atomic():
        AuthWindow.objects.filter(started_at__lt=now - timedelta(days=1)).delete()
        window, _ = AuthWindow.objects.get_or_create(key=key, defaults={"started_at": now})
        if now - window.started_at >= timedelta(seconds=seconds):
            window.started_at, window.count = now, 0
        if window.count >= limit:
            return False
        window.count += 1
        window.save(update_fields=["started_at", "count"])
    return True


class WorkspaceLoginView(LoginView):
    redirect_authenticated_user = True

    def post(self, request, *args, **kwargs):
        try:
            allowed = consume_attempt(request, "login", 8, 900)
        except OperationalError:
            form = self.get_form_class()(request, data={"username": request.POST.get("username", "")[:150]})
            form.add_error(None, "The workspace is busy. Please try again shortly.")
            return self.render_to_response(self.get_context_data(form=form), status=503)
        if not allowed:
            # Never validate another password once this bucket is throttled.
            form = self.get_form_class()(request, data={"username": request.POST.get("username", "")[:150]})
            form.add_error(None, "Too many sign-in attempts. Please try again in 15 minutes.")
            response = self.render_to_response(self.get_context_data(form=form), status=429)
            response["Retry-After"] = "900"
            return response
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        AuthWindow.objects.filter(key=rate_key(self.request, "login")).delete()
        return super().form_valid(form)


@require_http_methods(["GET", "POST"])
def sign_up(request):
    if request.user.is_authenticated:
        return redirect("documents:list")
    form, status = SignUpForm(request.POST if request.method == "POST" else None), 200
    if request.method == "POST":
        try:
            allowed = consume_attempt(request, "signup", 5, 3600)
            if not allowed:
                form.add_error(None, "Too many account requests. Please try again in an hour.")
                status = 429
            elif form.is_valid():
                with transaction.atomic():
                    user = form.save()
                login(request, user)
                return redirect("documents:list")
            else:
                status = 400
        except IntegrityError:
            form.add_error("username", "This username is already taken. Choose another.")
            status = 400
        except OperationalError:
            form.add_error(None, "The workspace is busy. Your account was not created; please try again shortly.")
            status = 503
    response = render(request, "registration/signup.html", {"form": form}, status=status)
    if status == 429:
        response["Retry-After"] = "3600"
    return response
