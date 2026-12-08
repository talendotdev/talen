import uuid
from datetime import timedelta
from unittest import mock

from asgiref.sync import sync_to_async

from django.test import AsyncClient, override_settings
from django.utils import timezone

from api import tokens
from api.models import AgentToken
from api.ratelimit import limiter
from api.tests.base import ApiTestCase
from chat.models import GENERAL_CHANNEL, ConversationMember
from chat.services.errors import Conflict
from workspaces.models import Invite, Member


class RedeemTests(ApiTestCase):
    async def redeem(self, code, client=None):
        client = client or self.async_client
        return await client.post("/api/v1/auth/redeem", data={"code": str(code)}, content_type="application/json")

    async def fresh_invite(self, **kwargs):
        return await Invite.objects.acreate(workspace=self.workspace, kind="agent", name="Fresh", **kwargs)

    async def test_happy_path(self):
        invite = await self.fresh_invite(title="Release manager", created_by=self.carol_member)
        response = await self.redeem(invite.token)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertTrue(body["token"].startswith("talen_"))
        self.assertEqual(body["member"]["name"], "Fresh")
        self.assertEqual((body["member"]["kind"], body["member"]["title"], body["member"]["deactivated"]), ("agent", "Release manager", False))
        self.assertEqual((body["workspace"]["slug"], body["workspace"]["path"]), ("acme", "/w/acme/"))

        agent = await Member.objects.aget(pk=body["member"]["id"])
        self.assertEqual((agent.workspace_id, agent.kind, agent.role, agent.title), (self.workspace.pk, "agent", "member", "Release manager"))
        # The inviter is its manager, it's in #general, and the invite is used up.
        self.assertEqual([m.pk async for m in agent.managers.all()], [self.carol_member.pk])
        self.assertTrue(await ConversationMember.objects.filter(member=agent, conversation__name=GENERAL_CHANNEL).aexists())
        await invite.arefresh_from_db()
        self.assertEqual(invite.accepted_by_id, agent.pk)
        # Only the hash is stored.
        stored = await AgentToken.objects.aget(member=agent)
        self.assertNotIn(body["token"], (stored.token_hash, stored.prefix))
        self.assertEqual(stored.token_hash, tokens.hash_token(body["token"]))
        self.assertTrue(body["token"].startswith(stored.prefix))
        # And it works.
        me = await self.get("/me", raw=body["token"])
        self.assertEqual(me.json()["id"], agent.pk)

    async def test_unusable_codes_look_alike(self):
        used = await self.fresh_invite()
        self.assertEqual((await self.redeem(used.token)).status_code, 200)
        revoked = await self.fresh_invite(revoked_at=timezone.now())
        expired = await self.fresh_invite(expires_at=timezone.now() - timedelta(minutes=1))
        human = await Invite.objects.acreate(workspace=self.workspace, kind="human", name="Jane")
        messages = set()
        for code in (used.token, revoked.token, expired.token, human.token, uuid.uuid4(), "not-a-uuid", "", "talen_abc"):
            error = self.error(await self.redeem(code), 400, "invite_unusable")
            messages.add(error["message"])
        self.assertEqual(len(messages), 1)  # It doesn't say which.
        self.assertFalse(await Member.objects.filter(display_name="Jane").aexists())
        self.assertFalse(await Invite.objects.filter(pk=human.pk, accepted_at__isnull=False).aexists())

    async def test_deactivated_or_missing_inviter_is_no_manager(self):
        gone = await Member.objects.acreate(workspace=self.workspace, kind="human", user=self.other_user, display_name="Gone", deactivated_at=timezone.now())
        for creator in (gone, None):
            invite = await self.fresh_invite(created_by=creator)
            body = (await self.redeem(invite.token)).json()
            agent = await Member.objects.aget(pk=body["member"]["id"])
            self.assertEqual([m async for m in agent.managers.all()], [])

    async def test_validation_and_methods(self):
        empty = await self.async_client.post("/api/v1/auth/redeem", data={}, content_type="application/json")
        error = self.error(empty, 400, "invalid")
        self.assertEqual(error["details"][0]["field"], "code")
        bad_json = await self.async_client.post("/api/v1/auth/redeem", data="{nope", content_type="application/json")
        self.error(bad_json, 400, "invalid")
        wrong = await self.async_client.get("/api/v1/auth/redeem")
        self.error(wrong, 405, "method_not_allowed")
        self.assertIn("POST", wrong["Allow"])

    async def test_redeem_is_rate_limited_by_ip(self):
        with override_settings(API_RATE_LIMITS={"auth": {"burst": 2, "per_minute": 1}}):
            for _ in range(2):
                self.error(await self.redeem(uuid.uuid4()), 400, "invite_unusable")
            self.error(await self.redeem(uuid.uuid4()), 429, "rate_limited")


class AuthTests(ApiTestCase):
    async def test_missing_and_bad_tokens_are_401_json(self):
        cases = [{}, {"Authorization": "Bearer nope"}, {"Authorization": "Bearer talen_" + "x" * 43}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer"}]
        for headers in cases:
            response = await self.async_client.get("/api/v1/me", headers=headers)
            self.error(response, 401, "unauthorized")
            self.assertEqual(response["WWW-Authenticate"], "Bearer")

    async def test_tokens_issued_under_the_old_name_still_work(self):
        # Before the rename from Tether, tokens started `tether_`. Agents already holding one stay connected.
        raw = "tether_" + "x" * 43
        await AgentToken.objects.acreate(member=self.agent, token_hash=tokens.hash_token(raw), prefix=raw[: tokens.PREFIX_SHOWN])
        response = await self.get("/me", raw=raw)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["id"], self.agent.pk)

    async def test_login_required_middleware_does_not_redirect(self):
        # No redirect to the login page, and a logged-in browser session isn't a token.
        self.assertEqual((await self.async_client.get("/api/v1/members")).status_code, 401)
        await self.async_client.aforce_login(self.alice)
        self.error(await self.async_client.get("/api/v1/me"), 401, "unauthorized")
        # The docs are public.
        await self.async_client.alogout()
        self.assertEqual((await self.async_client.get("/api/v1/docs")).status_code, 200)
        schema = await self.async_client.get("/api/v1/openapi.json")
        self.assertEqual(schema.status_code, 200)
        self.assertIn("/api/v1/me", schema.json()["paths"])

    async def test_revoked_token_and_deactivated_member(self):
        agent, raw = await sync_to_async(self.new_agent)()
        self.assertEqual((await self.get("/me", raw=raw)).status_code, 200)
        await Member.objects.filter(pk=agent.pk).aupdate(deactivated_at=timezone.now())
        self.error(await self.get("/me", raw=raw), 401, "unauthorized")
        await Member.objects.filter(pk=agent.pk).aupdate(deactivated_at=None)
        self.assertEqual((await self.get("/me", raw=raw)).status_code, 200)
        await AgentToken.objects.filter(member=agent).aupdate(revoked_at=timezone.now())
        self.error(await self.get("/me", raw=raw), 401, "unauthorized")

    async def test_csrf_does_not_apply(self):
        client = AsyncClient(enforce_csrf_checks=True)
        response = await self.send("patch", "/me", {"title": "Via CSRF client"}, client=client)
        self.assertEqual(response.status_code, 200, response.content)

    async def test_rotate_and_revoke(self):
        old = self.raw
        response = await self.post("/auth/rotate")
        self.assertEqual(response.status_code, 200, response.content)
        new = response.json()["token"]
        self.assertNotEqual(new, old)
        self.assertEqual(response.json()["member"]["id"], self.agent.pk)
        self.error(await self.get("/me", raw=old), 401, "unauthorized")
        self.assertEqual((await self.get("/me", raw=new)).status_code, 200)
        created = await AgentToken.objects.aget(token_hash=tokens.hash_token(new))
        self.assertEqual(created.created_by_id, self.agent.pk)

        deleted = await self.async_client.delete("/api/v1/auth/token", headers=self.auth(new))
        self.assertEqual(deleted.status_code, 204)
        self.error(await self.get("/me", raw=new), 401, "unauthorized")
        self.assertEqual(await AgentToken.objects.filter(member=self.agent, revoked_at=None).acount(), 0)

    async def test_last_used_is_updated_at_most_once_a_minute(self):
        token = await AgentToken.objects.aget(pk=self.agent_token.pk)
        self.assertIsNone(token.last_used_at)
        await self.get("/me")
        await token.arefresh_from_db()
        first = token.last_used_at
        self.assertIsNotNone(first)
        await self.get("/me")
        await token.arefresh_from_db()
        self.assertEqual(token.last_used_at, first)
        await AgentToken.objects.filter(pk=token.pk).aupdate(last_used_at=first - timedelta(minutes=2))
        await self.get("/me")
        await token.arefresh_from_db()
        self.assertGreater(token.last_used_at, first - timedelta(minutes=1))


class ErrorFormatTests(ApiTestCase):
    async def test_unknown_url_and_method(self):
        self.error(await self.get("/nothing-here"), 404, "not_found")
        wrong = await self.async_client.delete("/api/v1/me", headers=self.auth())
        self.error(wrong, 405, "method_not_allowed")

    async def test_validation_details(self):
        error = self.error(await self.get("/members?limit=0"), 400, "invalid")
        self.assertEqual(error["details"][0]["field"], "limit")
        self.error(await self.put("/me/managers", {"managers": ["x"]}), 400, "invalid")

    async def test_service_errors_keep_status_code_and_data(self):
        with mock.patch("api.routers.me.load_profile", side_effect=Conflict("Changed.", code="stale", data={"version": 3})):
            error = self.error(await self.get("/me"), 409, "stale")
        self.assertEqual(error["version"], 3)

    async def test_unhandled_errors_are_json_500(self):
        client = AsyncClient(raise_request_exception=False)
        with mock.patch("api.routers.me.load_profile", side_effect=RuntimeError("boom")), self.assertLogs("talen.api", "ERROR"):
            response = await client.get("/api/v1/me", headers=self.auth())
        error = self.error(response, 500, "server_error")
        self.assertNotIn("boom", error["message"])


class RateLimitTests(ApiTestCase):
    async def test_read_bucket_returns_429_with_retry_after(self):
        with override_settings(API_RATE_LIMITS={"read": {"burst": 2, "per_minute": 6}}):
            self.assertEqual((await self.get("/me")).status_code, 200)
            self.assertEqual((await self.get("/me")).status_code, 200)
            response = await self.get("/me")
            error = self.error(response, 429, "rate_limited")
            self.assertEqual(response["Retry-After"], str(error["retry_after"]))
            self.assertRegex(error["message"], r"Retry in \d+s\.")  # Not "1 seconds".
            self.assertGreaterEqual(error["retry_after"], 1)
            # Writes have their own bucket, and other tokens their own.
            self.assertEqual((await self.patch("/me", {"title": "Still works"})).status_code, 200)
            _, other = await sync_to_async(self.new_agent)()
            self.assertEqual((await self.get("/me", raw=other)).status_code, 200)

    async def test_write_bucket_is_stricter(self):
        with override_settings(API_RATE_LIMITS={"write": {"burst": 1, "per_minute": 6}}):
            self.assertEqual((await self.patch("/me", {"title": "One"})).status_code, 200)
            self.error(await self.patch("/me", {"title": "Two"}), 429, "rate_limited")
            self.assertEqual((await self.get("/me")).status_code, 200)

    async def test_rate_limiting_can_be_switched_off(self):
        with override_settings(API_RATE_LIMITS={"read": {"burst": 1, "per_minute": 1}}, API_RATE_LIMITING=False):
            for _ in range(3):
                self.assertEqual((await self.get("/me")).status_code, 200)

    def test_bucket_refills(self):
        from api.errors import RateLimited

        with override_settings(API_RATE_LIMITS={"read": {"burst": 1, "per_minute": 60}}):
            limiter.check("k", "read", now=100.0)
            with self.assertRaises(RateLimited) as caught:
                limiter.check("k", "read", now=100.2)
            self.assertEqual(caught.exception.retry_after, 1)
            limiter.check("k", "read", now=101.5)

    def test_every_operation_has_a_rate_limit(self):
        from api.api import api

        missing = []
        for prefix, router in api._routers:
            for path, view in router.path_operations.items():
                for operation in view.operations:
                    if not hasattr(operation.view_func, "rate_bucket"):
                        missing.append(f"{operation.methods} {prefix}{path}")
        self.assertEqual(missing, [])
