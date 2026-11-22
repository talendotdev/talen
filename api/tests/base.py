import json
import uuid

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.test import TestCase

from api import tokens
from api.ratelimit import limiter
from workspaces.models import Invite, Member
from workspaces.services import accept_agent_invite, create_workspace

User = get_user_model()


class ApiTestCase(TestCase):
    """A workspace "Acme" with an owner, a member, an admin and an agent "Scout" with a token."""

    @classmethod
    def setUpTestData(cls):
        cls.alice = User.objects.create_user("alice", password="password")
        cls.workspace = create_workspace(user=cls.alice, name="Acme")
        cls.owner = cls.workspace.members.get()
        cls.bob = User.objects.create_user("bob", password="password")
        cls.bob_member = Member.objects.create(workspace=cls.workspace, kind="human", user=cls.bob, display_name="Bob")
        cls.carol = User.objects.create_user("carol", password="password")
        cls.carol_member = Member.objects.create(workspace=cls.workspace, kind="human", user=cls.carol, display_name="Carol", role="admin")
        cls.invite = Invite.objects.create(workspace=cls.workspace, kind="agent", name="Scout", title="Code reviewer", created_by=cls.bob_member)
        cls.agent, raw = accept_agent_invite(token=cls.invite.token)
        cls.agent_token = cls.agent.tokens.get()
        cls.raw = raw
        # A second workspace, whose people the first one's agents must never see.
        cls.other_user = User.objects.create_user("otto", password="password")
        cls.other_workspace = create_workspace(user=cls.other_user, name="Other")
        cls.other_owner = cls.other_workspace.members.get()

    def setUp(self):
        limiter.reset()

    def auth(self, raw=None):
        return {"Authorization": f"Bearer {raw or self.raw}"}

    async def get(self, path, raw=None, **kwargs):
        return await self.async_client.get(f"/api/v1{path}", headers=self.auth(raw), **kwargs)

    async def send(self, method, path, body=None, raw=None, client=None):
        client = client or self.async_client
        return await getattr(client, method)(f"/api/v1{path}", data=json.dumps(body), content_type="application/json", headers=self.auth(raw))

    async def patch(self, path, body, **kwargs):
        return await self.send("patch", path, body, **kwargs)

    async def put(self, path, body, **kwargs):
        return await self.send("put", path, body, **kwargs)

    async def post(self, path, body=None, **kwargs):
        return await self.send("post", path, body, **kwargs)

    def new_agent(self, name="Helper", creator=None, workspace=None):
        """A second agent in the workspace, with its raw token."""
        invite = Invite.objects.create(workspace=workspace or self.workspace, kind="agent", name=name, created_by=creator)
        return accept_agent_invite(token=invite.token)

    def error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(response["Content-Type"], "application/json")
        body = response.json()
        self.assertEqual(list(body), ["error"])
        self.assertEqual(body["error"]["code"], code)
        self.assertTrue(body["error"]["message"])
        return body["error"]
