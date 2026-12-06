from io import StringIO
import logging
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command, CommandError
from django.test import Client, SimpleTestCase, TestCase, override_settings

from config.middleware import SafeHTTPLogFilter
from config.runtime import local_secret, prepare_runtime
from documents.models import Document

PASSWORD = "Test-local-passphrase-314!"


@override_settings(STORAGES={"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class AuthenticationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user("owner", password=PASSWORD)

    def test_anonymous_list_requires_login_and_private_pages_are_not_cached(self):
        response = self.client.get("/documents/")
        self.assertRedirects(response, "/login/?next=/documents/", fetch_redirect_response=False)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertContains(self.client.get("/login/"), "Sign in")

    def test_csrf_protected_login_and_post_only_logout(self):
        client = Client(enforce_csrf_checks=True)
        response = client.get("/login/")
        token = client.cookies["csrftoken"].value
        credentials = {"username": "owner", "password": PASSWORD}
        self.assertEqual(client.post("/login/", credentials).status_code, 403)
        response = client.post("/login/", {**credentials, "csrfmiddlewaretoken": token})
        self.assertRedirects(response, "/documents/", fetch_redirect_response=False)
        response = client.get("/documents/")
        self.assertContains(response, "No documents yet")
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertTrue(client.cookies["sessionid"]["httponly"])
        self.assertEqual(client.cookies["sessionid"]["samesite"], "Lax")
        self.assertEqual(client.get("/logout/").status_code, 405)
        self.assertEqual(client.post("/logout/").status_code, 403)
        token = client.cookies["csrftoken"].value
        self.assertRedirects(client.post("/logout/", {"csrfmiddlewaretoken": token}), "/login/", fetch_redirect_response=False)
        self.assertEqual(client.get("/documents/").status_code, 302)

    def test_wrong_password_and_unsafe_next_cannot_authenticate_or_redirect_offsite(self):
        response = self.client.post("/login/", {"username": "owner", "password": "wrong"})
        self.assertContains(response, "Sign-in failed")
        self.assertNotIn("_auth_user_id", self.client.session)
        response = self.client.post("/login/", {"username": "owner", "password": PASSWORD, "next": "https://example.com/"})
        self.assertRedirects(response, "/documents/", fetch_redirect_response=False)

    def test_document_list_filters_owners_and_escapes_display_names(self):
        other = get_user_model().objects.create_user("other")
        Document.objects.create(owner=other, original_filename="private-other.pdf", source_sha256="a" * 64)
        Document.objects.create(owner=self.owner, original_filename="<script>alert(1)</script>.png", source_sha256="a" * 64)
        self.client.force_login(self.owner)
        response = self.client.get("/documents/")
        self.assertContains(response, "&lt;script&gt;")
        self.assertNotContains(response, "<script>")
        self.assertNotContains(response, "private-other.pdf")

    @override_settings(ALLOWED_HOSTS=["127.0.0.1", "localhost"])
    def test_host_boundary_and_no_private_or_admin_routes(self):
        self.assertEqual(self.client.get("/login/", HTTP_HOST="evil.example").status_code, 400)
        self.client.force_login(self.owner)
        for path in ("/admin/", "/var/bidoc/secret.key", "/static/secret.key", "/media/db.sqlite3"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path, HTTP_HOST="localhost").status_code, 404)


class OwnerSetupTests(TestCase):
    def test_owner_is_created_without_admin_privileges_and_cannot_be_duplicated(self):
        with patch("documents.management.commands.createowner.getpass", side_effect=[PASSWORD, PASSWORD]):
            call_command("createowner", "owner", stdout=StringIO())
        owner = get_user_model().objects.get()
        self.assertTrue(owner.check_password(PASSWORD))
        self.assertFalse(owner.is_staff)
        self.assertFalse(owner.is_superuser)
        with self.assertRaisesMessage(CommandError, "already exists"):
            call_command("createowner", "second", stdout=StringIO())
        self.assertEqual(get_user_model().objects.count(), 1)

    def test_bad_passwords_do_not_create_an_owner(self):
        for values in (["short", "short"], [PASSWORD, "mismatch"]):
            with self.subTest(values_length=len(values[0])):
                with patch("documents.management.commands.createowner.getpass", side_effect=values):
                    with self.assertRaises(CommandError):
                        call_command("createowner", "owner", stdout=StringIO())
                self.assertFalse(get_user_model().objects.exists())


class RuntimeTests(SimpleTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="bidoc-foundation-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name) / "project"
        self.base.mkdir()

    def test_private_modes_and_secret_survive_restart(self):
        root = prepare_runtime(self.base)
        first = local_secret(root)
        self.assertEqual(first, local_secret(prepare_runtime(self.base)))
        self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((root / "secret.key").stat().st_mode), 0o600)

    def test_public_and_broad_paths_are_rejected_before_writing(self):
        for path in (self.base, self.base.parent, self.base / "static" / "private", Path("relative")):
            with self.subTest(path=str(path)):
                with self.assertRaises(ImproperlyConfigured):
                    prepare_runtime(self.base, str(path))
        self.assertFalse((self.base / "static").exists())

    def test_shared_permissions_and_symlinked_secret_are_rejected(self):
        root = prepare_runtime(self.base)
        root.chmod(0o755)
        with self.assertRaises(ImproperlyConfigured):
            prepare_runtime(self.base)
        root.chmod(0o700)
        target = self.base / "external-key"
        target.write_text("external-test-key")
        (root / "secret.key").symlink_to(target)
        with self.assertRaises(ImproperlyConfigured):
            local_secret(root)
        self.assertEqual(target.read_text(), "external-test-key")

    def test_symlinked_directory_is_rejected(self):
        actual = self.base / "actual"
        actual.mkdir(mode=0o700)
        link = self.base / "link"
        link.symlink_to(actual, target_is_directory=True)
        with self.assertRaises(ImproperlyConfigured):
            prepare_runtime(self.base, str(link))

    def test_database_is_checked_before_sqlite_can_open_a_shared_or_symlinked_file(self):
        root = prepare_runtime(self.base)
        database = root / "db.sqlite3"
        database.touch(mode=0o644)
        database.chmod(0o644)
        with self.assertRaises(ImproperlyConfigured):
            prepare_runtime(self.base)
        database.unlink()
        external = self.base / "other-database"
        external.touch(mode=0o600)
        database.symlink_to(external)
        with self.assertRaises(ImproperlyConfigured):
            prepare_runtime(self.base)

    def test_http_logs_remove_sensitive_text_and_exception_details(self):
        record = logging.LogRecord("django.request", logging.ERROR, "", 0, "secret financial text %s", ("credential",), (ValueError, ValueError("secret"), None))
        record.status_code = 500
        SafeHTTPLogFilter().filter(record)
        self.assertEqual(record.getMessage(), "HTTP request rejected or failed (status 500).")
        self.assertIsNone(record.exc_info)

