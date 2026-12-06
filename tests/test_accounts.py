from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings

from documents.models import Document

PASSWORD = "New-private-workspace-829!"


@override_settings(STORAGES={"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class AccountTests(TestCase):
    def test_signup_creates_nonprivileged_account_and_signs_in(self):
        self.assertContains(self.client.get("/signup/"), "Create your account")
        response = self.client.post("/signup/", {"username": "new-owner", "password1": PASSWORD, "password2": PASSWORD})
        self.assertRedirects(response, "/documents/", fetch_redirect_response=False)
        user = get_user_model().objects.get(username="new-owner")
        self.assertTrue(user.check_password(PASSWORD))
        self.assertFalse(user.is_staff or user.is_superuser)
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.id)
        self.assertContains(self.client.get("/documents/"), "No documents yet")

    def test_signup_is_available_with_existing_accounts_and_documents_remain_private(self):
        original = get_user_model().objects.create_user("existing", password=PASSWORD)
        document = Document.objects.create(owner=original, original_filename="other-private-source.pdf", source_sha256="a" * 64)
        self.client.post("/signup/", {"username": "second", "password1": PASSWORD, "password2": PASSWORD})
        self.assertEqual(get_user_model().objects.count(), 2)
        self.assertNotContains(self.client.get("/documents/"), "other-private-source.pdf")
        self.assertEqual(self.client.get(f"/documents/{document.id}/").status_code, 404)

    def test_weak_mismatched_and_duplicate_password_or_username_errors_do_not_create_accounts(self):
        get_user_model().objects.create_user("taken", password=PASSWORD)
        for name, first, second in (("new", "short", "short"), ("new", PASSWORD, "mismatch"), ("taken", PASSWORD, PASSWORD)):
            with self.subTest(name=name, length=len(first)):
                response = self.client.post("/signup/", {"username": name, "password1": first, "password2": second})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(get_user_model().objects.count(), 1)
                self.assertNotContains(response, f'value="{first}"', status_code=400)

    def test_signup_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.get("/signup/")
        body = {"username": "new-owner", "password1": PASSWORD, "password2": PASSWORD}
        self.assertEqual(client.post("/signup/", body).status_code, 403)
        body["csrfmiddlewaretoken"] = client.cookies["csrftoken"].value
        self.assertEqual(client.post("/signup/", body).status_code, 302)

    def test_login_and_signup_rate_limits_are_enforced(self):
        get_user_model().objects.create_user("owner", password=PASSWORD)
        for _ in range(8):
            self.client.post("/login/", {"username": "owner", "password": "wrong"})
        self.assertEqual(self.client.post("/login/", {"username": "owner", "password": PASSWORD}).status_code, 429)
        for index in range(5):
            self.client.post("/signup/", {"username": f"new{index}", "password1": "short", "password2": "short"})
        self.assertEqual(self.client.post("/signup/", {"username": "allowed", "password1": PASSWORD, "password2": PASSWORD}).status_code, 429)
        self.assertFalse(get_user_model().objects.filter(username="allowed").exists())

    def test_login_copy_explains_product_and_signup_link_is_real(self):
        response = self.client.get("/login/")
        self.assertContains(response, "A clearer home for")
        self.assertContains(response, "read the text beside your original")
        self.assertContains(response, 'href="/signup/"')
        self.assertNotContains(response, "command line")
        self.assertNotContains(response, "local owner account")
