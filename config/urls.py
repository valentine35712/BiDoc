from django.contrib.auth import views as auth_views
from django.urls import include, path
from django.views.generic import RedirectView
from documents.accounts import WorkspaceLoginView, sign_up

urlpatterns = [
    path("", RedirectView.as_view(pattern_name="documents:list", permanent=False)),
    path("login/", WorkspaceLoginView.as_view(), name="login"),
    path("signup/", sign_up, name="signup"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("documents/", include("documents.urls")),
]

