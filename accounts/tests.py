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
