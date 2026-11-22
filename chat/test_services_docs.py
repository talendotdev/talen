"""
The task, document, tab and upload services (chat.services.tasks, .documents, .tabs, .uploads),
called directly, without a request: the rules the HTML views and the agent API both rely on.
"""

import io
import tempfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image

from chat.models import (
    GENERAL_CHANNEL,
    Conversation,
    ConversationMember,
    Message,
    Tab,
    Task,
    TaskEvent,
    Upload,
)
from chat.services import documents, tabs, tasks, uploads
from chat.services.errors import Conflict, Forbidden, Invalid, NotFound
from workspaces.models import Member
from workspaces.services import create_workspace

User = get_user_model()


class DocsTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = User.objects.create_user("alice", first_name="Alice")
        cls.workspace = create_workspace(user=cls.alice, name="Acme")
        cls.admin = cls.workspace.members.get(user=cls.alice)
        cls.bob = Member.objects.create(workspace=cls.workspace, kind=Member.Kind.HUMAN, user=User.objects.create_user("bob"), display_name="Bob")
        cls.scout = Member.objects.create(workspace=cls.workspace, kind=Member.Kind.AGENT, display_name="Scout")
        cls.general = Conversation.objects.select_related("workspace").get(workspace=cls.workspace, name=GENERAL_CHANNEL)
        for member in (cls.bob, cls.scout):
            ConversationMember.objects.get_or_create(conversation=cls.general, member=member)
        # Public, with only the admin in it: bob and scout can read it but not change it.
        cls.lounge = Conversation.objects.create(workspace=cls.workspace, kind=Conversation.Kind.CHANNEL, name="lounge", created_by=cls.admin)
        ConversationMember.objects.create(conversation=cls.lounge, member=cls.admin)
        cls.secret = Conversation.objects.create(
            workspace=cls.workspace, kind=Conversation.Kind.CHANNEL, name="secret", is_private=True, created_by=cls.admin
        )
        ConversationMember.objects.create(conversation=cls.secret, member=cls.admin)

    async def new_list(self, actor=None, conversation=None, **kwargs):
        return await tasks.create_list(actor=actor or self.bob, title="Work", conversation=conversation, **kwargs)

    async def new_task(self, task_list, title="Do it", actor=None, **kwargs):
        return await tasks.create_task(actor=actor or self.bob, task_list=task_list, title=title, **kwargs)


class TaskTests(DocsTestCase):
    async def test_create_task_cleans_title_labels_and_dependencies(self):
        task_list = await self.new_list()
        first = await self.new_task(task_list, "  First  \n\n\n\nmore ")
        self.assertEqual(first.title, "First\n\nmore")
        second = await self.new_task(task_list, "Second", labels=[" urgent ", "urgent", "kind=bug"], depends_on=[first.number])
        self.assertEqual(second.labels, ["urgent", "kind=bug"])
        self.assertEqual(second.status, Task.Status.BLOCKED)
        self.assertEqual(second.number, 2)
        with self.assertRaises(Invalid) as caught:
            await self.new_task(task_list, "Third", depends_on=[99])
        self.assertEqual(caught.exception.code, "unknown_dependency")
        with self.assertRaises(Invalid):
            await self.new_task(task_list, "   ")

    async def test_dependencies_cannot_form_a_cycle(self):
        task_list = await self.new_list()
        a = await self.new_task(task_list, "A")
        b = await self.new_task(task_list, "B", depends_on=[a.number])
        with self.assertRaises(Invalid) as caught:
            await tasks.add_dependency(actor=self.bob, task_list=task_list, number=a.number, on=b.number)
        self.assertEqual(caught.exception.code, "dependency_cycle")
        with self.assertRaises(Invalid):
            await tasks.edit_task(actor=self.bob, task_list=task_list, number=a.number, depends_on=[a.number])
        done = await tasks.edit_task(actor=self.bob, task_list=task_list, number=b.number, depends_on=[], title="B2", labels=["x"])
        self.assertEqual((done.status, done.title, done.labels), (Task.Status.READY, "B2", ["x"]))

    async def test_a_live_claim_blocks_other_members(self):
        task_list = await self.new_list()
        task = await self.new_task(task_list)
        claimed = await tasks.claim_task(actor=self.bob, task_list=task_list, number=task.number, minutes=30)
        self.assertEqual((claimed.status, claimed.claimed_by_id), (Task.Status.CLAIMED, self.bob.pk))
        with self.assertRaises(Conflict) as caught:
            await tasks.claim_task(actor=self.scout, task_list=task_list, number=task.number)
        self.assertEqual(caught.exception.code, "already_claimed")
        await tasks.claim_task(actor=self.bob, task_list=task_list, number=task.number, minutes=240)  # Restarts the lease.
        released = await tasks.release_task(actor=self.bob, task_list=task_list, number=task.number)
        self.assertEqual(released.status, Task.Status.READY)
        again = await tasks.claim_task(actor=self.scout, task_list=task_list, number=task.number)
        self.assertEqual(again.claimed_by_id, self.scout.pk)

    async def test_an_expired_lease_lapses(self):
        task_list = await self.new_list()
        task = await self.new_task(task_list)
        await tasks.claim_task(actor=self.bob, task_list=task_list, number=task.number)
        await Task.objects.filter(pk=task.pk).aupdate(lease_until=task.created_at)
        taken = await tasks.claim_task(actor=self.scout, task_list=task_list, number=task.number)
        self.assertEqual(taken.claimed_by_id, self.scout.pk)

    async def test_only_the_holder_renews_or_releases(self):
        task_list = await self.new_list()
        task = await self.new_task(task_list)
        for action in (tasks.renew_task, tasks.release_task):
            with self.assertRaises(Invalid) as caught:  # Nobody holds it yet.
                await action(actor=self.bob, task_list=task_list, number=task.number)
            self.assertEqual(caught.exception.code, "not_your_claim")
        await tasks.claim_task(actor=self.bob, task_list=task_list, number=task.number)
        with self.assertRaises(Invalid) as caught:
            await tasks.release_task(actor=self.scout, task_list=task_list, number=task.number)
        self.assertEqual(caught.exception.code, "not_your_claim")
        renewed = await tasks.renew_task(actor=self.bob, task_list=task_list, number=task.number, minutes=1440)
        self.assertTrue(renewed.is_claimed)

    async def test_blocked_and_done_tasks_cannot_be_claimed(self):
        task_list = await self.new_list()
        a = await self.new_task(task_list, "A")
        b = await self.new_task(task_list, "B", depends_on=[a.number])
        with self.assertRaises(Invalid) as caught:
            await tasks.claim_task(actor=self.bob, task_list=task_list, number=b.number)
        self.assertEqual(caught.exception.code, "blocked")
        await tasks.complete_task(actor=self.bob, task_list=task_list, number=a.number)
        self.assertEqual((await tasks.get_task(task_list, b.number)).status, Task.Status.READY)
        with self.assertRaises(Invalid) as caught:
            await tasks.claim_task(actor=self.bob, task_list=task_list, number=a.number)
        self.assertEqual(caught.exception.code, "done")
        reopened = await tasks.reopen_task(actor=self.bob, task_list=task_list, number=a.number)
        self.assertEqual(reopened.status, Task.Status.READY)
        kinds = [k async for k in TaskEvent.objects.filter(task_id=a.pk).values_list("kind", flat=True)]
        self.assertEqual(kinds, [TaskEvent.Kind.CREATED, TaskEvent.Kind.COMPLETED, TaskEvent.Kind.REOPENED])

    async def test_filters(self):
        task_list = await self.new_list()
        mine = await self.new_task(task_list, "Mine", labels=["urgent"])
        await self.new_task(task_list, "Other", labels=["later"])
        await tasks.claim_task(actor=self.bob, task_list=task_list, number=mine.number)
        listed = await tasks.list_tasks(actor=self.bob, task_list=task_list.public_id, mine=True)
        self.assertEqual([t.title for t in listed], ["Mine"])
        self.assertEqual([t.title for t in await tasks.list_tasks(actor=self.scout, task_list=task_list.public_id, mine=True)], [])
        self.assertEqual([t.title for t in await tasks.list_tasks(actor=self.bob, task_list=task_list, label="later")], ["Other"])
        self.assertEqual([t.title for t in await tasks.list_tasks(actor=self.bob, task_list=task_list, status="ready")], ["Other"])
        with self.assertRaises(Invalid):
            await tasks.list_tasks(actor=self.bob, task_list=task_list, status="nonsense")

    async def test_replies_are_comment_events_and_deleted_by_author_or_admin(self):
        task_list = await self.new_list()
        task = await self.new_task(task_list)
        event = await tasks.reply_to_task(actor=self.bob, task_list=task_list, number=task.number, body="  on it  ")
        self.assertEqual((event.kind, event.body, event.actor_id), (TaskEvent.Kind.COMMENTED, "on it", self.bob.pk))
        with self.assertRaises(Invalid):
            await tasks.reply_to_task(actor=self.bob, task_list=task_list, number=task.number, body=" ")
        with self.assertRaises(Forbidden) as caught:
            await tasks.delete_reply(actor=self.scout, task_list=task_list, number=task.number, event_id=event.pk)
        self.assertEqual(caught.exception.code, "not_your_reply")
        await tasks.delete_reply(actor=self.admin, task_list=task_list, number=task.number, event_id=event.pk)
        self.assertFalse(await TaskEvent.objects.filter(pk=event.pk).aexists())

    async def test_readers_see_a_list_but_cannot_change_it(self):
        task_list = await self.new_list(actor=self.admin, conversation=self.lounge.public_id)
        task = await self.new_task(task_list, actor=self.admin)
        self.assertEqual(len(await tasks.list_tasks(actor=self.bob, task_list=task_list.public_id)), 1)  # Public channel.
        for call in (
            tasks.claim_task(actor=self.bob, task_list=task_list.public_id, number=task.number),
            tasks.create_task(actor=self.bob, task_list=task_list.public_id, title="Nope"),
            tasks.reply_to_task(actor=self.bob, task_list=task_list.public_id, number=task.number, body="hi"),
        ):
            with self.assertRaises(Forbidden):
                await call

    async def test_private_lists_are_hidden_from_outsiders(self):
        task_list = await self.new_list(actor=self.admin, conversation=self.secret.public_id)
        with self.assertRaises(NotFound):
            await tasks.get_list(self.bob, task_list.public_id)
        with self.assertRaises(NotFound):
            await tasks.list_tasks(actor=self.bob, task_list=task_list.public_id)

    async def test_changes_bump_the_version_and_announce_with_the_origin(self):
        task_list = await self.new_list()
        with mock.patch("chat.services.documents.emit") as emit:
            task = await self.new_task(task_list, origin="page-7")
            await tasks.claim_task(actor=self.bob, task_list=task_list, number=task.number, origin="page-7")
        self.assertEqual(emit.call_count, 2)
        args, kwargs = emit.call_args
        self.assertEqual(args[1], "doc.updated")
        self.assertEqual(kwargs["origin"], "page-7")
        self.assertEqual(kwargs["payload"], {"kind": "list", "id": task_list.public_id, "version": 3, "by": "Bob"})


class DocumentTests(DocsTestCase):
    async def test_canvas_save_detects_a_stale_version(self):
        canvas = await documents.create_document(actor=self.bob, kind="canvas", title="Notes", body="# One")
        self.assertEqual((canvas.version, canvas.body), (1, "# One"))
        mine = await documents.get_document(self.bob, "canvas", canvas.public_id)
        theirs = await documents.get_document(self.scout, "canvas", canvas.public_id)
        await documents.save_canvas(actor=self.bob, doc=mine, body="bob's", version=1)
        with self.assertRaises(Conflict) as caught:
            await documents.save_canvas(actor=self.scout, doc=theirs, body="scout's", version=1)
        self.assertEqual(caught.exception.code, "stale_version")
        self.assertEqual(caught.exception.data, {"version": 2, "body": "bob's"})
        # Forcing keeps the later save; a fresh version works as well.
        forced = await documents.save_canvas(actor=self.scout, doc=theirs, body="scout's", version=1, force=True)
        self.assertEqual((forced.version, (await documents.get_document(self.bob, "canvas", canvas.public_id)).body), (3, "scout's"))

    async def test_canvas_save_announces_with_origin_and_rejects_huge_bodies(self):
        canvas = await documents.create_document(actor=self.bob, kind="canvas")
        with mock.patch("chat.services.documents.emit") as emit:
            await documents.save_canvas(actor=self.bob, doc=canvas, body="x", version=1, origin="page-1")
        self.assertEqual(emit.call_args.kwargs["origin"], "page-1")
        self.assertEqual(emit.call_args.kwargs["payload"]["version"], 2)
        with self.assertRaises(Invalid):
            await documents.save_canvas(actor=self.bob, doc=canvas, body="x" * 200_001, version=2)

    async def test_readers_cannot_edit_and_outsiders_cannot_read(self):
        canvas = await documents.create_document(actor=self.admin, kind="canvas", conversation=self.lounge.public_id)
        reader = await documents.get_document(self.bob, "canvas", canvas.public_id)
        self.assertFalse(reader.can_edit)
        with self.assertRaises(Forbidden):
            await documents.save_canvas(actor=self.bob, doc=reader, body="x", version=1)
        hidden = await documents.create_document(actor=self.admin, kind="canvas", conversation=self.secret.public_id)
        with self.assertRaises(NotFound):
            await documents.get_document(self.bob, "canvas", hidden.public_id)
        with self.assertRaises(NotFound):
            await documents.get_document(self.bob, "canvas", "nope")

    async def test_creating_in_a_conversation_needs_membership(self):
        with self.assertRaises(Forbidden):
            await documents.create_document(actor=self.bob, kind="canvas", conversation=self.lounge.public_id)
        with self.assertRaises(Forbidden):
            await documents.create_document(actor=self.bob, kind="canvas", conversation="missing")
        with self.assertRaises(Invalid):
            await documents.create_document(actor=self.bob, kind="spreadsheet")

    async def test_creating_with_pin_adds_a_tab_and_announces_it(self):
        with mock.patch("chat.services.tabs.emit") as emit:
            canvas = await documents.create_document(
                actor=self.bob, kind="canvas", conversation=self.general.public_id, pin=True, origin="page-2"
            )
        tab = await Tab.objects.aget(conversation=self.general, canvas=canvas)
        self.assertEqual(tab.kind, Tab.Kind.CANVAS)
        args, kwargs = emit.call_args
        self.assertEqual((args[1], kwargs["origin"], kwargs["payload"]), ("tabs.changed", "page-2", {"conversation": self.general.public_id}))

    async def test_drawing_elements_merge_by_version(self):
        def element(id, version, nonce, **extra):
            return {"id": id, "version": version, "versionNonce": nonce, **extra}

        drawing = await documents.create_document(actor=self.bob, kind="drawing", elements=[element("a", 1, 5, x=1)])
        self.assertEqual(drawing.elements[0]["x"], 1)
        version = await documents.save_drawing(actor=self.bob, doc=drawing, elements=[element("a", 2, 9, x=2), element("b", 1, 1)])
        self.assertEqual(version, 2)
        # An older element and a tie with a higher nonce both lose; a tie with a lower nonce wins.
        drawing = await documents.get_document(self.scout, "drawing", drawing.public_id)
        self.assertEqual(await documents.save_drawing(actor=self.scout, doc=drawing, elements=[element("a", 1, 0, x=9), element("a", 2, 10, x=9)]), 2)
        self.assertEqual(await documents.save_drawing(actor=self.scout, doc=drawing, elements=[element("a", 2, 3, x=3)]), 3)
        drawing = await documents.get_document(self.scout, "drawing", drawing.public_id)
        self.assertEqual(sorted((e["id"], e.get("x")) for e in drawing.elements), [("a", 3), ("b", None)])

    async def test_drawing_validation_and_preview(self):
        drawing = await documents.create_document(actor=self.bob, kind="drawing")
        for bad in ([{"id": "a"}], [{"id": "", "version": 1, "versionNonce": 1}], "nope"):
            with self.assertRaises(Invalid) as caught:
                await documents.save_drawing(actor=self.bob, doc=drawing, elements=bad)
            self.assertEqual(caught.exception.code, "invalid_elements")
        with mock.patch("chat.services.documents.MAX_ELEMENTS", 1), self.assertRaises(Invalid) as caught:
            await documents.save_drawing(
                actor=self.bob, doc=drawing, elements=[{"id": "a", "version": 1, "versionNonce": 1}, {"id": "b", "version": 1, "versionNonce": 1}]
            )
        self.assertEqual(caught.exception.code, "too_many_elements")
        # A preview alone doesn't bump the version.
        self.assertEqual(await documents.save_drawing(actor=self.bob, doc=drawing, elements=[], preview="<svg></svg>"), 1)
        await drawing.arefresh_from_db()
        self.assertEqual(drawing.preview_svg, "<svg></svg>")

    async def test_rename_and_delete_permissions(self):
        canvas = await documents.create_document(actor=self.bob, kind="canvas", title="Old")
        doc = await documents.get_document(self.scout, "canvas", canvas.public_id)
        self.assertEqual(await documents.rename_document(actor=self.scout, doc=doc, title="  "), "Untitled canvas")
        with self.assertRaises(Forbidden):  # Anyone may edit a standalone canvas, only its creator or an admin deletes it.
            await documents.delete_document(actor=self.scout, doc=doc)
        await documents.delete_document(actor=self.admin, doc=await documents.get_document(self.admin, "canvas", canvas.public_id))
        with self.assertRaises(NotFound):
            await documents.get_document(self.bob, "canvas", canvas.public_id)

    async def test_deleting_a_pinned_document_tells_the_tab_bars(self):
        canvas = await documents.create_document(actor=self.bob, kind="canvas", conversation=self.general.public_id, pin=True)
        with mock.patch("chat.services.tabs.emit") as emit:
            await documents.delete_document(actor=self.bob, doc=canvas, origin="page-3")
        self.assertEqual(emit.call_args.kwargs["origin"], "page-3")
        self.assertFalse(await Tab.objects.filter(conversation=self.general).aexists())

    async def test_share_posts_a_link_through_send_message(self):
        canvas = await documents.create_document(actor=self.bob, kind="canvas")
        message = await documents.share_document(
            actor=self.bob, doc=canvas, conversation=self.general, note="Look", base_url="http://tether.test", origin="page-4"
        )
        stored = await Message.objects.aget(pk=message.pk)
        self.assertEqual(stored.body, f"Look\nhttp://tether.test{canvas.get_absolute_url()}")
        with self.assertRaises(Invalid):
            await documents.share_document(actor=self.bob, doc=canvas, conversation=self.secret)
        with self.assertRaises(Invalid):
            await documents.share_document(actor=self.bob, doc=canvas, conversation="missing")


class TabTests(DocsTestCase):
    async def test_links_and_folders(self):
        link = await tabs.add_link(actor=self.bob, conversation=self.general.public_id, url="www.example.com/x", emoji="not emoji")
        self.assertEqual((link.url, link.title, link.emoji), ("https://www.example.com/x", "example.com", ""))
        folder = await tabs.add_folder(actor=self.bob, conversation=self.general, title=" Planning ")
        inside = await tabs.add_link(actor=self.bob, conversation=self.general, url="https://a.test", title="A", folder_id=folder.pk)
        self.assertEqual((inside.folder_id, inside.position), (folder.pk, 0))
        listed = await tabs.list_tabs(actor=self.scout, conversation=self.general.public_id)
        self.assertEqual([t.title for t in listed], ["example.com", "Planning"])
        self.assertEqual([c.title for c in listed[1].children], ["A"])
        with self.assertRaises(Invalid) as caught:
            await tabs.add_link(actor=self.bob, conversation=self.general, url="javascript:alert(1)")
        self.assertEqual(caught.exception.code, "invalid_url")
        with self.assertRaises(Invalid):
            await tabs.add_folder(actor=self.bob, conversation=self.general, title="Nested", folder_id=folder.pk)

    async def test_only_members_change_tabs_and_only_readers_list_them(self):
        with self.assertRaises(Forbidden):
            await tabs.add_link(actor=self.bob, conversation=self.lounge.public_id, url="https://a.test")
        self.assertEqual(await tabs.list_tabs(actor=self.bob, conversation=self.lounge.public_id), [])
        with self.assertRaises(NotFound):
            await tabs.list_tabs(actor=self.bob, conversation=self.secret.public_id)
        with self.assertRaises(NotFound):
            await tabs.add_link(actor=self.bob, conversation=self.secret.public_id, url="https://a.test")
        await Conversation.objects.filter(pk=self.general.pk).aupdate(archived_at=self.general.created_at)
        with self.assertRaises(Forbidden):
            await tabs.add_link(actor=self.bob, conversation=self.general.public_id, url="https://a.test")

    async def test_edit_move_reorder_remove(self):
        a = await tabs.add_link(actor=self.bob, conversation=self.general, url="https://a.test", title="A")
        b = await tabs.add_link(actor=self.bob, conversation=self.general, url="https://b.test", title="B")
        folder = await tabs.add_folder(actor=self.bob, conversation=self.general, title="F")
        edited = await tabs.edit_tab(actor=self.bob, conversation=self.general, tab_id=a.pk, title="", url="c.test")
        self.assertEqual((edited.url, edited.title), ("https://c.test", "c.test"))
        order = await tabs.reorder_tabs(actor=self.bob, conversation=self.general, tab_ids=[folder.pk, b.pk, a.pk])
        self.assertEqual([t.pk for t in order], [folder.pk, b.pk, a.pk])
        with self.assertRaises(Invalid):
            await tabs.reorder_tabs(actor=self.bob, conversation=self.general, tab_ids=[b.pk, a.pk])
        await tabs.shift_tab(actor=self.bob, conversation=self.general, tab_id=a.pk, direction="left")
        self.assertEqual([t.pk async for t in Tab.objects.filter(conversation=self.general)], [folder.pk, a.pk, b.pk])
        moved = await tabs.move_tab(actor=self.bob, conversation=self.general, tab_id=a.pk, folder_id=folder.pk)
        self.assertEqual(moved.folder_id, folder.pk)
        with self.assertRaises(Invalid):
            await tabs.move_tab(actor=self.bob, conversation=self.general, tab_id=folder.pk, folder_id=folder.pk)
        out = await tabs.move_tab(actor=self.bob, conversation=self.general, tab_id=a.pk)
        self.assertIsNone(out.folder_id)
        await tabs.remove_tab(actor=self.bob, conversation=self.general, tab_id=folder.pk)
        with self.assertRaises(NotFound):
            await tabs.remove_tab(actor=self.bob, conversation=self.general, tab_id=folder.pk)

    async def test_pin_and_unpin_documents(self):
        canvas = await documents.create_document(actor=self.bob, kind="canvas", conversation=self.general)
        self.assertFalse(await Tab.objects.filter(conversation=self.general).aexists())
        with mock.patch("chat.services.tabs.emit") as emit:
            await tabs.pin_document(actor=self.bob, conversation=self.general, kind="canvas", doc_id=canvas.public_id, origin="page-5")
            await tabs.pin_document(actor=self.bob, conversation=self.general, kind="canvas", doc_id=canvas.public_id)  # Twice is fine.
        self.assertEqual(emit.call_count, 1)
        self.assertEqual(emit.call_args.kwargs["origin"], "page-5")
        self.assertEqual(await Tab.objects.filter(conversation=self.general).acount(), 1)
        await tabs.unpin_document(actor=self.bob, conversation=self.general, kind="canvas", doc_id=canvas.public_id)
        self.assertEqual(await Tab.objects.filter(conversation=self.general).acount(), 0)
        with self.assertRaises(NotFound):  # Documents of other conversations can't be pinned here.
            await tabs.pin_document(actor=self.bob, conversation=self.general, kind="canvas", doc_id="nope")
        with self.assertRaises(Invalid):
            await tabs.pin_document(actor=self.bob, conversation=self.general, kind="link", doc_id=canvas.public_id)

    async def test_the_tab_limit(self):
        with mock.patch("chat.services.tabs.MAX_TABS", 1):
            await tabs.add_folder(actor=self.bob, conversation=self.general, title="One")
            with self.assertRaises(Invalid) as caught:
                await tabs.add_folder(actor=self.bob, conversation=self.general, title="Two")
        self.assertEqual(caught.exception.code, "too_many_tabs")


def png(width=3, height=2) -> SimpleUploadedFile:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height)).save(buffer, "PNG")
    return SimpleUploadedFile("../pic.png", buffer.getvalue(), "image/png")


class UploadTests(DocsTestCase):
    def setUp(self):
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        override = override_settings(MEDIA_ROOT=media.name)
        override.enable()
        self.addCleanup(override.disable)

    async def test_image_and_other_files(self):
        image = await uploads.create_upload(actor=self.bob, file=png(), conversation=self.general.public_id)
        self.assertEqual((image.name, image.content_type, image.width, image.height, image.uploaded_by_id), ("pic.png", "image/png", 3, 2, self.bob.pk))
        text = await uploads.create_upload(actor=self.bob, file=SimpleUploadedFile("<notes>.txt", b"hello"), conversation=self.general)
        self.assertEqual((text.content_type, text.width, text.size), ("text/plain", None, 5))
        handle = await uploads.open_upload(text)
        self.assertEqual(handle.read(), b"hello")
        handle.close()

    async def test_where_a_file_goes_and_how_big(self):
        with self.assertRaises(Invalid) as caught:
            await uploads.create_upload(actor=self.bob, file=None, conversation=self.general)
        self.assertEqual(caught.exception.code, "no_file")
        with self.assertRaises(Invalid) as caught:
            await uploads.create_upload(actor=self.bob, file=png())
        self.assertEqual(caught.exception.code, "no_target")
        with self.assertRaises(Forbidden):  # Not in the conversation.
            await uploads.create_upload(actor=self.bob, file=png(), conversation=self.lounge.public_id)
        with override_settings(MAX_UPLOAD_BYTES=10), self.assertRaises(Invalid) as caught:
            await uploads.create_upload(actor=self.bob, file=SimpleUploadedFile("big.bin", b"x" * 11), conversation=self.general)
        self.assertEqual(caught.exception.code, "too_large")

    async def test_canvas_uploads_need_edit_rights(self):
        canvas = await documents.create_document(actor=self.admin, kind="canvas", conversation=self.lounge)
        with self.assertRaises(Forbidden):
            await uploads.create_upload(actor=self.bob, file=png(), canvas_id=canvas.public_id)
        upload = await uploads.create_upload(actor=self.admin, file=png(), canvas_id=canvas.public_id)
        self.assertEqual(upload.canvas_id, canvas.pk)
        self.assertTrue(await uploads.can_see(self.bob, upload))  # The lounge is public.

    async def test_visibility_follows_the_message_and_its_private_channel(self):
        pending = await uploads.create_upload(actor=self.admin, file=png(), conversation=self.secret)
        self.assertTrue(await uploads.can_see(self.admin, pending))
        self.assertFalse(await uploads.can_see(self.bob, pending))  # Unsent: only its uploader.
        message = await Message.objects.acreate(conversation=self.secret, author=self.admin, body="here")
        await Upload.objects.filter(pk=pending.pk).aupdate(message=message)
        pending = await Upload.objects.aget(pk=pending.pk)
        self.assertTrue(await uploads.can_see(self.admin, pending))
        self.assertFalse(await uploads.can_see(self.bob, pending))
        with self.assertRaises(NotFound):
            await uploads.get_upload(self.bob, pending.pk)
        public = await Upload.objects.acreate(
            workspace=self.workspace, uploaded_by=self.admin, message=await Message.objects.acreate(conversation=self.lounge, author=self.admin, body="hi"),
            name="a", content_type="text/plain", size=1, file="x",
        )
        self.assertTrue(await uploads.can_see(self.bob, public))
        self.assertEqual((await uploads.get_upload(self.bob, public.pk)).pk, public.pk)

    async def test_delete_needs_the_uploader_or_an_admin_and_updates_the_message(self):
        message = await Message.objects.acreate(conversation=self.general, author=self.bob, body="caption")
        first = await uploads.create_upload(actor=self.bob, file=png(), conversation=self.general)
        second = await uploads.create_upload(actor=self.bob, file=png(), conversation=self.general)
        await Upload.objects.filter(pk__in=[first.pk, second.pk]).aupdate(message=message)
        with self.assertRaises(Forbidden):
            await uploads.delete_upload(actor=self.scout, upload_id=first.pk)
        with mock.patch("chat.services.uploads.emit") as emit:
            await uploads.delete_upload(actor=self.bob, upload_id=first.pk, origin="page-6")
        args, kwargs = emit.call_args
        self.assertEqual((args[1], kwargs["message_id"], kwargs["conversation_id"], kwargs["origin"]), ("message.updated", message.pk, self.general.pk, "page-6"))
        # With no text and no files left, the message goes too.
        await Message.objects.filter(pk=message.pk).aupdate(body="")
        with mock.patch("chat.services.uploads.emit") as emit:
            await uploads.delete_upload(actor=self.admin, upload_id=second.pk, origin="page-6")
        self.assertEqual(emit.call_args.args[1], "message.deleted")
        self.assertFalse(await Message.objects.filter(pk=message.pk).aexists())
        with self.assertRaises(NotFound):
            await uploads.delete_upload(actor=self.bob, upload_id=second.pk)
