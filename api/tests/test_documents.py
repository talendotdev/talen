import shutil
from unittest import mock, skipUnless

from asgiref.sync import sync_to_async
from chat import drawing_export
from chat.models import GENERAL_CHANNEL, Canvas, Conversation, Drawing, Message, Tab
from chat.services import channels
from django.conf import settings
from django.test import override_settings

from api.tests.base import ApiTestCase

SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="20"><rect width="40" height="20" fill="red"/></svg>'


def box(id="box1", version=1, nonce=5, **extra):
    return {"type": "rectangle", "id": id, "x": 0, "y": 0, "width": 100, "height": 50, "version": version, "versionNonce": nonce, **extra}


class DocumentTestCase(ApiTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.general = Conversation.objects.get(workspace=cls.workspace, name=GENERAL_CHANNEL)

    async def delete(self, path, raw=None):
        return await self.async_client.delete(f"/api/v1{path}", headers=self.auth(raw))

    async def make_channel(self, name, private=False, members=()):
        return await channels.new_channel(actor=self.bob_member, name=name, is_private=private, member_ids=[m.pk for m in members])

    async def make_canvas(self, **fields):
        return await Canvas.objects.acreate(workspace=self.workspace, created_by=self.bob_member, updated_by=self.bob_member, **fields)


class CanvasTests(DocumentTestCase):
    async def test_create_read_and_list(self):
        response = await self.post("/canvases", {"title": "Plan", "body": "# Plan\n- [ ] one", "conversation": self.general.public_id, "pin": True})
        self.assertEqual(response.status_code, 201, response.content)
        made = response.json()
        self.assertEqual((made["title"], made["body"], made["version"], made["can_edit"]), ("Plan", "# Plan\n- [ ] one", 1, True))
        self.assertEqual((made["conversation"], made["created_by"]["id"]), (self.general.public_id, self.agent.pk))
        self.assertTrue(made["url"].startswith("http://testserver/w/acme/"))
        self.assertEqual(await Tab.objects.filter(conversation=self.general, canvas__public_id=made["id"]).acount(), 1)

        read = (await self.get(f"/canvases/{made['id']}")).json()
        self.assertEqual(read["body"], "# Plan\n- [ ] one")
        listed = (await self.get(f"/canvases?conversation={self.general.public_id}")).json()
        self.assertEqual([c["id"] for c in listed["items"]], [made["id"]])
        self.assertNotIn("body", listed["items"][0])
        self.assertEqual((await self.get("/canvases?conversation=C0000000000")).json()["items"], [])

    async def test_standalone_canvas_is_editable_by_everyone(self):
        made = (await self.post("/canvases", {"title": "Shared"})).json()
        self.assertIsNone(made["conversation"])
        self.assertTrue((await self.get(f"/canvases/{made['id']}")).json()["can_edit"])

    async def test_pagination(self):
        for i in range(3):
            await self.make_canvas(title=f"c{i}")
        first = (await self.get("/canvases?limit=2")).json()
        self.assertEqual([c["title"] for c in first["items"]], ["c2", "c1"])
        second = (await self.get(f"/canvases?limit=2&cursor={first['next_cursor']}")).json()
        self.assertEqual([c["title"] for c in second["items"]], ["c0"])
        self.assertIsNone(second["next_cursor"])

    async def test_save_and_stale_version(self):
        canvas = (await self.post("/canvases", {"title": "Doc", "body": "one"})).json()
        saved = await self.put(f"/canvases/{canvas['id']}", {"body": "two", "version": 1})
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual((saved.json()["body"], saved.json()["version"]), ("two", 2))
        stale = await self.put(f"/canvases/{canvas['id']}", {"body": "three", "version": 1})
        error = self.error(stale, 409, "stale_version")
        self.assertEqual((error["version"], error["body"]), (2, "two"))
        self.assertEqual((await Canvas.objects.aget(public_id=canvas["id"])).body, "two")
        # Retrying with the version from the error works.
        self.assertEqual((await self.put(f"/canvases/{canvas['id']}", {"body": "three", "version": error["version"]})).status_code, 200)

    async def test_rename_and_delete(self):
        canvas = (await self.post("/canvases", {"title": "Old"})).json()
        self.assertEqual((await self.patch(f"/canvases/{canvas['id']}", {"title": "New"})).json()["title"], "New")
        self.assertEqual((await self.patch(f"/canvases/{canvas['id']}", {"title": ""})).json()["title"], "Untitled canvas")
        self.assertEqual((await self.delete(f"/canvases/{canvas['id']}")).status_code, 204)
        self.error(await self.get(f"/canvases/{canvas['id']}"), 404, "not_found")

    async def test_only_creator_and_admins_delete(self):
        canvas = await self.make_canvas(title="Bob's")
        self.error(await self.delete(f"/canvases/{canvas.public_id}"), 403, "forbidden")
        self.assertTrue(await Canvas.objects.filter(pk=canvas.pk).aexists())

    async def test_private_channel_canvas_is_404_to_outsiders(self):
        secret = await self.make_channel("secret", private=True)
        canvas = await self.make_canvas(title="Hidden", conversation=secret)
        self.error(await self.get(f"/canvases/{canvas.public_id}"), 404, "not_found")
        self.error(await self.put(f"/canvases/{canvas.public_id}", {"body": "x", "version": 1}), 404, "not_found")
        self.error(await self.patch(f"/canvases/{canvas.public_id}", {"title": "x"}), 404, "not_found")
        self.error(await self.delete(f"/canvases/{canvas.public_id}"), 404, "not_found")
        self.assertEqual((await self.get("/canvases")).json()["items"], [])
        self.error(await self.post("/canvases", {"title": "x", "conversation": secret.public_id}), 403, "not_a_member")

    async def test_read_only_in_a_public_channel_you_are_not_in(self):
        random = await self.make_channel("random")
        canvas = await self.make_canvas(title="Read me", conversation=random)
        read = (await self.get(f"/canvases/{canvas.public_id}")).json()
        self.assertFalse(read["can_edit"])
        self.error(await self.put(f"/canvases/{canvas.public_id}", {"body": "x", "version": 1}), 403, "read_only")
        self.error(await self.patch(f"/canvases/{canvas.public_id}", {"title": "x"}), 403, "read_only")

    async def test_other_workspaces_canvas_is_404(self):
        theirs = await Canvas.objects.acreate(workspace=self.other_workspace, title="Theirs")
        self.error(await self.get(f"/canvases/{theirs.public_id}"), 404, "not_found")

    async def test_validation(self):
        self.error(await self.post("/canvases", {"title": "x", "body": "a" * 200_001}), 400, "too_long")
        self.assertEqual((await self.send("put", "/canvases/Fxxxxxxxxxx", {"body": "x"})).status_code, 400)

    async def test_share_posts_a_link(self):
        canvas = (await self.post("/canvases", {"title": "Plan"})).json()
        response = await self.post(f"/canvases/{canvas['id']}/share", {"conversation": self.general.public_id, "note": "Look"})
        self.assertEqual(response.status_code, 201, response.content)
        shared = response.json()
        message = await Message.objects.aget(conversation=self.general, ts=shared["ts"])
        self.assertEqual(shared["conversation"], self.general.public_id)
        self.assertIn(shared["ts"].replace(".", ""), shared["permalink"])
        self.assertTrue(message.body.startswith("Look\nhttp://testserver/w/acme/"))
        self.assertEqual(message.author_id, self.agent.pk)
        # Not into a conversation you aren't in.
        secret = await self.make_channel("secret", private=True)
        self.error(await self.post(f"/canvases/{canvas['id']}/share", {"conversation": secret.public_id}), 400, "invalid_conversation")


class DrawingTests(DocumentTestCase):
    async def test_create_with_elements_and_read(self):
        made = await self.post("/drawings", {"title": "Map", "elements": [box()]})
        self.assertEqual(made.status_code, 201, made.content)
        drawing = made.json()
        self.assertEqual([e["id"] for e in drawing["elements"]], ["box1"])
        read = (await self.get(f"/drawings/{drawing['id']}")).json()
        self.assertEqual((read["title"], read["version"], read["can_edit"]), ("Map", 1, True))
        listed = (await self.get("/drawings")).json()["items"]
        self.assertEqual([d["id"] for d in listed], [drawing["id"]])
        self.assertNotIn("elements", listed[0])

    async def test_invalid_elements(self):
        self.error(await self.post("/drawings", {"elements": [{"id": "a"}]}), 400, "invalid_elements")
        drawing = (await self.post("/drawings", {})).json()
        self.error(await self.patch(f"/drawings/{drawing['id']}/elements", {"elements": [{"id": "a", "version": "x", "versionNonce": 1}]}), 400, "invalid_elements")
        self.assertEqual((await self.patch(f"/drawings/{drawing['id']}/elements", {})).status_code, 400)

    async def test_elements_merge_per_element(self):
        drawing = (await self.post("/drawings", {"elements": [box("a"), box("b", nonce=9)]})).json()
        url = f"/drawings/{drawing['id']}/elements"
        # A newer version wins, and untouched elements stay.
        saved = (await self.patch(url, {"elements": [box("a", version=2, nonce=1, x=50)]})).json()
        self.assertEqual((saved["version"], saved["changed"]), (2, True))
        elements = {e["id"]: e for e in (await self.get(f"/drawings/{drawing['id']}")).json()["elements"]}
        self.assertEqual((elements["a"]["x"], elements["b"]["x"]), (50, 0))
        # An older or equal version (with a higher nonce) is ignored, and the version doesn't move.
        ignored = (await self.patch(url, {"elements": [box("a", version=1, x=99), box("b", version=1, nonce=9, x=99)]})).json()
        self.assertEqual((ignored["version"], ignored["changed"]), (2, False))
        # An equal version with a lower nonce wins the tie.
        tie = (await self.patch(url, {"elements": [box("b", version=1, nonce=3, x=7)]})).json()
        self.assertEqual((tie["version"], tie["changed"]), (3, True))
        # Deleting is a tombstone with a higher version.
        await self.patch(url, {"elements": [box("a", version=3, nonce=2, isDeleted=True)]})
        shown = (await self.get(f"/drawings/{drawing['id']}")).json()["elements"]
        self.assertEqual([e["id"] for e in shown], ["b"])
        everything = (await self.get(f"/drawings/{drawing['id']}?include_deleted=true")).json()["elements"]
        self.assertEqual({e["id"] for e in everything}, {"a", "b"})

    async def test_text_in_a_shape(self):
        shape = box("box1", boundElements=[{"type": "text", "id": "label1"}])
        label = {"type": "text", "id": "label1", "x": 20, "y": 18, "text": "Hello", "fontSize": 20, "fontFamily": 5, "width": 60, "height": 25, "containerId": "box1", "version": 1, "versionNonce": 2}
        drawing = (await self.post("/drawings", {"elements": [shape, label]})).json()
        self.assertEqual({e["id"] for e in drawing["elements"]}, {"box1", "label1"})

    async def test_rename_delete_share(self):
        drawing = (await self.post("/drawings", {"title": "Old"})).json()
        self.assertEqual((await self.patch(f"/drawings/{drawing['id']}", {"title": "New"})).json()["title"], "New")
        shared = await self.post(f"/drawings/{drawing['id']}/share", {"conversation": self.general.public_id})
        self.assertEqual(shared.status_code, 201, shared.content)
        self.assertEqual((await self.delete(f"/drawings/{drawing['id']}")).status_code, 204)
        self.error(await self.get(f"/drawings/{drawing['id']}"), 404, "not_found")

    async def test_private_channel_drawing_is_404_and_read_only_without_membership(self):
        secret = await self.make_channel("secret", private=True)
        hidden = await Drawing.objects.acreate(workspace=self.workspace, conversation=secret, title="Hidden")
        self.error(await self.get(f"/drawings/{hidden.public_id}"), 404, "not_found")
        self.error(await self.patch(f"/drawings/{hidden.public_id}/elements", {"elements": [box()]}), 404, "not_found")
        self.error(await self.get(f"/drawings/{hidden.public_id}/export"), 404, "not_found")
        random = await self.make_channel("random")
        visible = await Drawing.objects.acreate(workspace=self.workspace, conversation=random, title="Visible")
        self.assertFalse((await self.get(f"/drawings/{visible.public_id}")).json()["can_edit"])
        self.error(await self.patch(f"/drawings/{visible.public_id}/elements", {"elements": [box()]}), 403, "read_only")

    @override_settings(DRAWING_PREVIEW_REFRESH=True)
    async def test_editing_refreshes_the_preview(self):
        with mock.patch.object(drawing_export, "render_svg", mock.AsyncMock(return_value=SVG)) as render:
            drawing = (await self.post("/drawings", {"elements": [box()]})).json()
            self.assertEqual((await Drawing.objects.aget(public_id=drawing["id"])).preview_svg, SVG)
            await self.patch(f"/drawings/{drawing['id']}/elements", {"elements": [box(version=2, nonce=1)]})
            self.assertEqual(render.await_count, 2)
            # A change that is ignored doesn't render again.
            await self.patch(f"/drawings/{drawing['id']}/elements", {"elements": [box(version=1)]})
            self.assertEqual(render.await_count, 2)
        stored = await Drawing.objects.aget(public_id=drawing["id"])
        self.assertEqual(stored.version, 2)  # Storing the preview doesn't bump the version.

    @override_settings(DRAWING_PREVIEW_REFRESH=True)
    async def test_a_failing_renderer_doesnt_fail_the_edit(self):
        broken = mock.AsyncMock(side_effect=drawing_export.ExportUnavailable("nope"))
        with mock.patch.object(drawing_export, "render_svg", broken):
            response = await self.post("/drawings", {"elements": [box()]})
        self.assertEqual(response.status_code, 201, response.content)


class ExportTests(DocumentTestCase):
    async def make_drawing(self):
        return (await self.post("/drawings", {"title": "Map", "elements": [box()]})).json()["id"]

    async def test_svg_export_renders_and_sets_safety_headers(self):
        drawing_id = await self.make_drawing()
        with mock.patch.object(drawing_export, "render_svg", mock.AsyncMock(return_value=SVG)) as render:
            response = await self.get(f"/drawings/{drawing_id}/export?format=svg&dark=true")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/svg+xml")
        self.assertEqual(response.content.decode(), SVG)
        self.assertIn("sandbox", response["Content-Security-Policy"])
        self.assertEqual((response["X-Content-Type-Options"], response["X-Export-Source"]), ("nosniff", "render"))
        self.assertEqual(render.await_args.kwargs, {"dark": True})
        self.assertEqual(render.await_args.args[0][0]["id"], "box1")

    async def test_png_export(self):
        drawing_id = await self.make_drawing()
        with mock.patch.object(drawing_export, "render_svg", mock.AsyncMock(return_value=SVG)):
            response = await self.get(f"/drawings/{drawing_id}/export?format=png&scale=2")
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertTrue(response.content.startswith(b"\x89PNG"))
        self.assertIn("sandbox", response["Content-Security-Policy"])

    async def test_png_size_limit(self):
        drawing_id = await self.make_drawing()
        huge = SVG.replace('width="40" height="20"', 'width="50000" height="50000"')
        with mock.patch.object(drawing_export, "render_svg", mock.AsyncMock(return_value=huge)):
            self.error(await self.get(f"/drawings/{drawing_id}/export?format=png"), 400, "export_too_large")

    async def test_falls_back_to_the_stored_preview(self):
        drawing_id = await self.make_drawing()
        await Drawing.objects.filter(public_id=drawing_id).aupdate(preview_svg=SVG)
        broken = mock.AsyncMock(side_effect=drawing_export.ExportUnavailable("nope"))
        with mock.patch.object(drawing_export, "render_svg", broken):
            response = await self.get(f"/drawings/{drawing_id}/export")
            self.assertEqual((response.status_code, response["X-Export-Source"], response.content.decode()), (200, "preview", SVG))
            self.error(await self.get(f"/drawings/{drawing_id}/export?dark=true"), 503, "export_unavailable")

    async def test_unavailable_without_a_preview(self):
        drawing_id = await self.make_drawing()
        broken = mock.AsyncMock(side_effect=drawing_export.ExportUnavailable("The drawing exporter isn't built."))
        with mock.patch.object(drawing_export, "render_svg", broken):
            self.error(await self.get(f"/drawings/{drawing_id}/export"), 503, "export_unavailable")

    async def test_bad_format(self):
        drawing_id = await self.make_drawing()
        self.assertEqual((await self.get(f"/drawings/{drawing_id}/export?format=gif")).status_code, 400)

    async def test_exporter_missing_or_failing_is_a_service_error(self):
        with override_settings(DRAWING_EXPORT_SCRIPT=settings.BASE_DIR / "nope.mjs"):
            with self.assertRaises(drawing_export.ExportUnavailable):
                await drawing_export.render_svg([])
        with override_settings(NODE_BINARY="/nonexistent/node"):
            with self.assertRaises(drawing_export.ExportUnavailable):
                await drawing_export.render_svg([])

    @skipUnless(shutil.which("node") and settings.DRAWING_EXPORT_SCRIPT.exists(), "needs Node and `npm run build` in frontend/excalidraw")
    async def test_the_real_exporter(self):
        text = {"type": "text", "id": "t", "x": 20, "y": 20, "text": "Hello", "version": 1, "versionNonce": 2}
        svg = await drawing_export.render_svg([box(), text, box("gone", isDeleted=True)])
        self.assertTrue(svg.startswith("<svg"))
        self.assertIn("Hello", svg)
        self.assertIn("@font-face", svg)  # Fonts are embedded.
        png = await drawing_export.render_png(svg)
        self.assertTrue(png.startswith(b"\x89PNG"))


class ListDocumentsTests(DocumentTestCase):
    async def test_every_kind_you_can_see(self):
        from chat.models import TaskList

        random = await self.make_channel("random")
        secret = await self.make_channel("secret", private=True)
        canvas = await self.make_canvas(title="Canvas", conversation=self.general)
        drawing = await Drawing.objects.acreate(workspace=self.workspace, title="Drawing")
        task_list = await TaskList.objects.acreate(workspace=self.workspace, title="List", conversation=random)
        await self.make_canvas(title="Hidden", conversation=secret)
        await Canvas.objects.acreate(workspace=self.other_workspace, title="Other workspace")
        items = (await self.get("/documents")).json()["items"]
        self.assertEqual(
            [(i["kind"], i["id"], i["title"], i["conversation"]) for i in items],
            [
                ("list", task_list.public_id, "List", random.public_id),
                ("drawing", drawing.public_id, "Drawing", None),
                ("canvas", canvas.public_id, "Canvas", self.general.public_id),
            ],
        )
        self.assertTrue(items[0]["updated_at"])
        only = (await self.get("/documents?kind=canvas")).json()["items"]
        self.assertEqual([i["id"] for i in only], [canvas.public_id])
        in_general = (await self.get(f"/documents?conversation={self.general.public_id}")).json()["items"]
        self.assertEqual([i["id"] for i in in_general], [canvas.public_id])

    async def test_pagination_across_kinds(self):
        for i in range(2):
            await self.make_canvas(title=f"c{i}")
            await Drawing.objects.acreate(workspace=self.workspace, title=f"d{i}")
        seen, cursor = [], ""
        for _ in range(5):
            page = (await self.get(f"/documents?limit=3&cursor={cursor}")).json()
            seen += [i["title"] for i in page["items"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
        self.assertEqual(seen, ["d1", "c1", "d0", "c0"])
        self.error(await self.get("/documents?cursor=garbage"), 400, "invalid_cursor")


class TabTests(DocumentTestCase):
    async def tabs(self, conversation=None):
        return (await self.get(f"/conversations/{(conversation or self.general).public_id}/tabs")).json()["items"]

    async def test_add_list_edit_remove(self):
        base = f"/conversations/{self.general.public_id}/tabs"
        link = await self.post(base, {"kind": "link", "url": "example.com/docs", "emoji": "📚"})
        self.assertEqual(link.status_code, 201, link.content)
        self.assertEqual((link.json()["url"], link.json()["title"], link.json()["emoji"]), ("https://example.com/docs", "example.com", "📚"))
        folder = (await self.post(base, {"kind": "folder", "title": "Docs"})).json()
        canvas = (await self.post("/canvases", {"title": "Plan", "conversation": self.general.public_id})).json()
        pinned = await self.post(base, {"kind": "canvas", "document": canvas["id"], "folder": folder["id"]})
        self.assertEqual(pinned.status_code, 201, pinned.content)
        self.assertEqual((pinned.json()["title"], pinned.json()["document"], pinned.json()["folder"]), ("Plan", canvas["id"], folder["id"]))
        tabs = await self.tabs()
        self.assertEqual([t["kind"] for t in tabs], ["link", "folder"])
        self.assertEqual([t["document"] for t in tabs[1]["items"]], [canvas["id"]])
        self.assertIsNone(tabs[0]["items"])

        edited = (await self.patch(f"{base}/{link.json()['id']}", {"title": "Docs site", "emoji": ""})).json()
        self.assertEqual((edited["title"], edited["emoji"], edited["url"]), ("Docs site", "", "https://example.com/docs"))
        moved = (await self.patch(f"{base}/{pinned.json()['id']}", {"folder": None})).json()
        self.assertIsNone(moved["folder"])
        self.assertEqual((await self.delete(f"{base}/{folder['id']}")).status_code, 204)
        self.assertEqual([t["kind"] for t in await self.tabs()], ["link", "canvas"])
        # Unpinning leaves the canvas.
        self.assertEqual((await self.delete(f"{base}/{pinned.json()['id']}")).status_code, 204)
        self.assertEqual((await self.get(f"/canvases/{canvas['id']}")).status_code, 200)

    async def test_pinning_is_idempotent(self):
        base = f"/conversations/{self.general.public_id}/tabs"
        canvas = (await self.post("/canvases", {"title": "Plan", "conversation": self.general.public_id})).json()
        first = (await self.post(base, {"kind": "canvas", "document": canvas["id"]})).json()
        again = (await self.post(base, {"kind": "canvas", "document": canvas["id"]})).json()
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(len(await self.tabs()), 1)

    async def test_order_and_shift(self):
        base = f"/conversations/{self.general.public_id}/tabs"
        ids = [(await self.post(base, {"kind": "folder", "title": name})).json()["id"] for name in "abc"]
        reordered = (await self.post(f"{base}/order", {"tab_ids": [ids[2], ids[0], ids[1]]})).json()["items"]
        self.assertEqual([t["id"] for t in reordered], [ids[2], ids[0], ids[1]])
        shifted = (await self.patch(f"{base}/{ids[2]}", {"shift": "right"})).json()
        self.assertEqual(shifted["position"], 1)
        self.assertEqual([t["id"] for t in await self.tabs()], [ids[0], ids[2], ids[1]])
        # Order must name every tab, once.
        self.error(await self.post(f"{base}/order", {"tab_ids": [ids[0], ids[1]]}), 400, "invalid_order")
        self.error(await self.post(f"{base}/order", {"tab_ids": [ids[0], ids[0], ids[1], ids[2]]}), 400, "invalid_order")
        self.error(await self.post(f"{base}/order", {"tab_ids": [ids[0], ids[1], ids[2], 99999]}), 400, "invalid_order")

    async def test_validation(self):
        base = f"/conversations/{self.general.public_id}/tabs"
        self.error(await self.post(base, {"kind": "link", "url": "not a url"}), 400, "invalid_url")
        self.error(await self.post(base, {"kind": "folder"}), 400, "title_required")
        self.error(await self.post(base, {"kind": "canvas"}), 400, "document_required")
        self.error(await self.post(base, {"kind": "canvas", "document": "Fnotthere00"}), 404, "not_found")
        self.assertEqual((await self.post(base, {"kind": "banana"})).status_code, 400)
        folder = (await self.post(base, {"kind": "folder", "title": "F"})).json()
        self.error(await self.post(base, {"kind": "folder", "title": "Inner", "folder": folder["id"]}), 400, "folder_in_folder")
        self.error(await self.patch(f"{base}/99999", {"title": "x"}), 404, "not_found")
        canvas = (await self.post("/canvases", {"title": "C", "conversation": self.general.public_id, "pin": True})).json()
        document_tab = (await self.tabs())[-1]
        self.assertEqual(document_tab["document"], canvas["id"])
        self.error(await self.patch(f"{base}/{document_tab['id']}", {"title": "x"}), 400, "not_editable")

    async def test_only_documents_of_this_conversation_can_be_pinned(self):
        random = await self.make_channel("random", members=[self.agent])
        canvas = await self.make_canvas(title="Elsewhere", conversation=random)
        self.error(await self.post(f"/conversations/{self.general.public_id}/tabs", {"kind": "canvas", "document": canvas.public_id}), 404, "not_found")

    async def test_permissions(self):
        random = await self.make_channel("random")  # The agent can read it but isn't in it.
        await sync_to_async(Tab.objects.create)(conversation=random, kind="link", url="https://example.com", title="Site")
        self.assertEqual([t["title"] for t in await self.tabs(random)], ["Site"])
        base = f"/conversations/{random.public_id}/tabs"
        self.error(await self.post(base, {"kind": "link", "url": "https://x.com"}), 403, "not_a_member")
        tab = await Tab.objects.aget(conversation=random)
        self.error(await self.delete(f"{base}/{tab.pk}"), 403, "not_a_member")
        # A private channel is invisible; so is an unknown one.
        secret = await self.make_channel("secret", private=True)
        self.error(await self.get(f"/conversations/{secret.public_id}/tabs"), 404, "not_found")
        self.error(await self.post(f"/conversations/{secret.public_id}/tabs", {"kind": "folder", "title": "x"}), 404, "not_found")
        self.error(await self.get("/conversations/C0000000000/tabs"), 404, "not_found")

    async def test_archived_conversation_is_read_only(self):
        await Conversation.objects.filter(pk=self.general.pk).aupdate(archived_at=self.general.created_at)
        self.error(await self.post(f"/conversations/{self.general.public_id}/tabs", {"kind": "folder", "title": "x"}), 403, "not_a_member")

