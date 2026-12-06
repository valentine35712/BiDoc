"""Local Ubuntu configuration. Public hosting requires a separate deployment design."""
import os
from pathlib import Path

from config.runtime import local_secret, prepare_runtime

BASE_DIR = Path(__file__).resolve().parent.parent
BIDOC_DATA_DIR = prepare_runtime(BASE_DIR, os.environ.get("BIDOC_DATA_DIR"))
SECRET_KEY = local_secret(BIDOC_DATA_DIR)
DEBUG = False
ALLOWED_HOSTS = ["127.0.0.1", "localhost", "[::1]"]

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.staticfiles",
    "documents.apps.DocumentsConfig",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "config.middleware.PrivateResponseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [BASE_DIR / "templates"],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
    ]},
}]
DATABASES = {"default": {
    "ENGINE": "django.db.backends.sqlite3",
    "NAME": BIDOC_DATA_DIR / "db.sqlite3",
    "OPTIONS": {"timeout": 5, "transaction_mode": "IMMEDIATE"},
}}
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 12}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "documents:list"
LOGOUT_REDIRECT_URL = "login"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
CSRF_COOKIE_SAMESITE = "Lax"
CSRF_FAILURE_VIEW = "config.views.csrf_failure"
# The supported service is loopback HTTP. Secure cookies require HTTPS hosting.
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"
LANGUAGE_CODE = "en-gb"
TIME_ZONE = "Africa/Harare"
USE_I18N = True
USE_TZ = True
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "static_collected"
STATICFILES_DIRS = [BASE_DIR / "static"]
STORAGES = {
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
WHITENOISE_USE_FINDERS = False
WHITENOISE_AUTOREFRESH = False
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
FILE_UPLOAD_PERMISSIONS = 0o600
FILE_UPLOAD_DIRECTORY_PERMISSIONS = 0o700
DATA_UPLOAD_MAX_MEMORY_SIZE = 1024 * 1024
DATA_UPLOAD_MAX_NUMBER_FILES = 1
DATA_UPLOAD_MAX_NUMBER_FIELDS = 256
FILE_UPLOAD_TEMP_DIR = BIDOC_DATA_DIR / "staging"
FILE_UPLOAD_HANDLERS = ["documents.uploads.BoundedUploadHandler"]
BIDOC_MAX_SOURCE_BYTES = 10 * 1024 * 1024
BIDOC_MAX_PIXELS = 20_000_000
BIDOC_JOB_SECONDS = 60
BIDOC_MAX_ARTIFACT_BYTES = 80 * 1024 * 1024
BIDOC_AUTO_OCR = True
BIDOC_TESSERACT_LIBRARY = Path(os.environ.get("BIDOC_TESSERACT_LIBRARY", "/usr/lib/x86_64-linux-gnu/libtesseract.so.5"))
BIDOC_TESSDATA_DIR = Path(os.environ.get("BIDOC_TESSDATA_DIR", str(BASE_DIR / "models" / "ocr")))
BIDOC_OCR_MAX_TEXT_BYTES = 1024 * 1024
BIDOC_OCR_MAX_TSV_BYTES = 4 * 1024 * 1024
BIDOC_OCR_MAX_JSON_BYTES = 8 * 1024 * 1024
BIDOC_OCR_MAX_WORDS = 20_000
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"safe_http": {"()": "config.middleware.SafeHTTPLogFilter"}},
    "handlers": {"safe_console": {
        "class": "logging.StreamHandler", "filters": ["safe_http"],
    }},
    "loggers": {
        "django.request": {"handlers": ["safe_console"], "propagate": False},
        "django.security": {"handlers": ["safe_console"], "propagate": False},
    },
}

