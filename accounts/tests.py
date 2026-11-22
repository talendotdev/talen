from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

User = get_user_model()


class AuthTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("alice", password="correct-horse-battery")

    async def test_anonymous_requests_redirect_to_login(self):
        response = await self.async_client.get("/w/anything/")
        self.assertRedirects(response, "/login/?next=/w/anything/", fetch_redirect_response=False)

    async def test_health_is_public(self):
        response = await self.async_client.get(reverse("health"))
        self.assertEqual(response.status_code, 200)

    async def test_login_redirects_to_next(self):
        response = await self.async_client.post(
            reverse("accounts:login"),
            {"username": "alice", "password": "correct-horse-battery", "next": "/workspaces/"},
        )
        self.assertRedirects(response, "/workspaces/", fetch_redirect_response=False)
        self.assertEqual(await self.async_client.session.aget("_auth_user_id"), str(self.user.pk))

    async def test_login_ignores_offsite_next(self):
        response = await self.async_client.post(
            reverse("accounts:login"),
            {"username": "alice", "password": "correct-horse-battery", "next": "https://evil.example/"},
        )
        self.assertRedirects(response, "/", fetch_redirect_response=False)

    async def test_login_with_wrong_password_shows_error(self):
        response = await self.async_client.post(
            reverse("accounts:login"), {"username": "alice", "password": "nope"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Please enter a correct username and password")

    async def test_signup_creates_user_and_logs_in(self):
        response = await self.async_client.post(
            reverse("accounts:signup"),
            {"username": "bob", "password1": "a-long-passphrase-1", "password2": "a-long-passphrase-1"},
        )
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        bob = await User.objects.aget(username="bob")
        self.assertEqual(await self.async_client.session.aget("_auth_user_id"), str(bob.pk))

    async def test_signup_rejects_taken_username(self):
        response = await self.async_client.post(
            reverse("accounts:signup"),
            {"username": "alice", "password1": "a-long-passphrase-1", "password2": "a-long-passphrase-1"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already exists")

    async def test_logged_in_user_skips_login_page(self):
        await self.async_client.aforce_login(self.user)
        response = await self.async_client.get(reverse("accounts:login"))
        self.assertRedirects(response, "/", fetch_redirect_response=False)

    async def test_logout_requires_post(self):
        await self.async_client.aforce_login(self.user)
        self.assertEqual((await self.async_client.get(reverse("accounts:logout"))).status_code, 405)
        response = await self.async_client.post(reverse("accounts:logout"))
        self.assertRedirects(response, reverse("accounts:login"), fetch_redirect_response=False)
        self.assertIsNone(await self.async_client.session.aget("_auth_user_id"))


class ThemeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("theo", password="pw")
        self.client.force_login(self.user)

    def test_dark_by_default_and_cookie_picks_the_theme(self):
        page = self.client.get(reverse("workspaces:new"))
        self.assertContains(page, '<html lang="en" data-theme="dark" data-scheme="dark" data-theme-choice="dark">')
        self.client.cookies["theme"] = "light"
        self.assertContains(self.client.get(reverse("workspaces:new")), 'data-theme="light" data-scheme="light"')
        self.client.cookies["theme"] = "system"  # Resolved in the browser; renders dark until then.
        self.assertContains(self.client.get(reverse("workspaces:new")), 'data-theme="dark" data-scheme="dark" data-theme-choice="system"')
        self.client.cookies["theme"] = "<nope>"
        self.assertContains(self.client.get(reverse("workspaces:new")), 'data-theme-choice="dark"')

    def test_preferences_modal(self):
        self.client.cookies["theme"] = "midnight"
        response = self.client.get(reverse("accounts:preferences"), headers={"HX-Request": "true"})
        self.assertContains(response, "<dialog data-modal")
        self.assertContains(response, 'value="midnight" data-theme-option data-scheme="dark" checked')
