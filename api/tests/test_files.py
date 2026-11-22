import tempfile
from io import BytesIO

from asgiref.sync import sync_to_async
from chat.models import Embed, LinkPreview, Message, Upload
from chat.services import channels, get_or_create_dm
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from PIL import Image

from api.tests.test_messages import MessageTestCase


def png(width=40, height=20) -> bytes:
    out = BytesIO()
    Image.new("RGB", (width, height), "red").save(out, "PNG")
    return out.getvalue()


class FileTestCase(MessageTestCase):
    def setUp(self):
        super().setUp()
        self.media = tempfile.TemporaryDirectory()
        self.override = override_settings(MEDIA_ROOT=self.media.name)
        self.override.enable()
        self.addCleanup(self.media.cleanup)
        self.addCleanup(self.override.disable)

    async def upload(self, name, content, raw=None, **target):
        return await self.async_client.post("/api/v1/files", {"file": SimpleUploadedFile(name, content), **target}, headers=self.auth(raw))


class UploadTests(FileTestCase):
    async def test_upload_attach_and_download(self):
        channel, url = await self.setUp_channel()
        response = await self.upload("plot.png", png(), conversation=channel.public_id)
        self.assertEqual(response.status_code, 201, response.content)
        file = response.json()
        self.assertEqual((file["name"], file["content_type"], file["width"], file["height"]), ("plot.png", "image/png", 40, 20))
        self.assertEqual((file["conversation"], file["canvas"], file["message_ts"], file["uploaded_by"]), (channel.public_id, None, None, self.agent.pk))
        self.assertEqual(file["url"], f"http://testserver/api/v1/files/{file['id']}/content")
        sent = (await self.post(url, {"body": "", "files": [file["id"]]})).json()
        self.assertEqual([(f["id"], f["name"], f["content_type"]) for f in sent["files"]], [(file["id"], "plot.png", "image/png")])
        self.assertEqual(sent["files"][0]["url"], file["url"])
        details = (await self.get(f"/files/{file['id']}")).json()
        self.assertEqual((details["message_ts"], details["conversation"]), (sent["ts"], channel.public_id))
        content = await self.get(f"/files/{file['id']}/content")
        self.assertEqual(content.status_code, 200)
        self.assertEqual(content["Content-Type"], "image/png")
        self.assertEqual(content["Content-Disposition"], 'inline; filename="plot.png"')
        self.assertEqual(content["X-Content-Type-Options"], "nosniff")
        self.assertIn("sandbox", content["Content-Security-Policy"])
        self.assertEqual(b"".join([chunk async for chunk in content.streaming_content]), png())
        download = await self.get(f"/files/{file['id']}/content?download=true")
        self.assertTrue(download["Content-Disposition"].startswith("attachment"))
        self.assertEqual(download["Content-Type"], "application/octet-stream")

    async def test_other_files_are_never_inline(self):
        channel, url = await self.setUp_channel()
        file = (await self.upload("page.html", b"<script>alert(1)</script>", conversation=channel.public_id)).json()
        content = await self.get(f"/files/{file['id']}/content")
        self.assertEqual(content["Content-Type"], "application/octet-stream")
        self.assertTrue(content["Content-Disposition"].startswith("attachment"))

    async def test_upload_validation(self):
        channel, url = await self.setUp_channel()
        self.error(await self.async_client.post("/api/v1/files", {"conversation": channel.public_id}, headers=self.auth()), 400, "invalid")
        self.error(await self.upload("a.txt", b"x"), 400, "no_target")
        public = await self.make_channel("elsewhere")
        self.error(await self.upload("a.txt", b"x", conversation=public.public_id), 403, "not_a_member")
        self.error(await self.upload("a.txt", b"x", conversation="CNOSUCHONE0"), 403, "not_a_member")
        with override_settings(MAX_UPLOAD_BYTES=10):
            self.error(await self.upload("a.txt", b"x" * 11, conversation=channel.public_id), 400, "too_large")

    async def test_private_channel_upload_does_not_leak(self):
        private = await self.make_channel("secret", private=True, members=[self.owner])
        self.error(await self.upload("a.txt", b"x", conversation=private.public_id), 403, "not_a_member")

    async def test_unsent_files_belong_to_the_uploader(self):
        channel, url = await self.setUp_channel()
        file = (await self.upload("a.txt", b"x", conversation=channel.public_id)).json()
        other, token = await sync_to_async(self.new_agent)("Peeker")
        await channels.join_channel(actor=other, channel=channel)
        self.error(await self.get(f"/files/{file['id']}", raw=token), 404, "not_found")
        self.error(await self.get(f"/files/{file['id']}/content", raw=token), 404, "not_found")
        # Nor can it be attached to someone else's message.
        self.error(await self.post(url, {"body": "stolen", "files": [file["id"]]}, raw=token), 400, "bad_upload")

    async def test_access_follows_the_message(self):
        private = await self.make_channel("secret", private=True, members=[self.agent])
        file = (await self.upload("a.txt", b"secret", conversation=private.public_id)).json()
        await self.post(f"/conversations/{private.public_id}/messages", {"body": "", "files": [file["id"]]})
        outsider, token = await sync_to_async(self.new_agent)("Outsider")
        for path in (f"/files/{file['id']}", f"/files/{file['id']}/content"):
            self.error(await self.get(path, raw=token), 404, "not_found")
        self.error(await self.send("delete", f"/files/{file['id']}", raw=token), 404, "not_found")
        # Another workspace's agent can't see it either.
        foreign, foreign_token = await sync_to_async(self.new_agent)("Foreign", workspace=self.other_workspace)
        self.error(await self.get(f"/files/{file['id']}/content", raw=foreign_token), 404, "not_found")
        # Members can, and so can admins (who may read every private channel).
        self.assertEqual((await self.get(f"/files/{file['id']}/content")).status_code, 200)

    async def test_dm_files_are_for_the_two_people(self):
        dm = await sync_to_async(get_or_create_dm)(self.agent, self.bob_member)
        file = (await self.upload("a.txt", b"hi", conversation=dm.public_id)).json()
        await self.post(f"/conversations/{dm.public_id}/messages", {"body": "", "files": [file["id"]]})
        outsider, token = await sync_to_async(self.new_agent)("Outsider")
        self.error(await self.get(f"/files/{file['id']}/content", raw=token), 404, "not_found")

    async def test_delete(self):
        channel, url = await self.setUp_channel()
        file = (await self.upload("a.txt", b"x", conversation=channel.public_id)).json()
        sent = (await self.post(url, {"body": "", "files": [file["id"]]})).json()
        theirs = await self.say(channel, "bob's")
        bobs = await Upload.objects.acreate(workspace=self.workspace, message=theirs, uploaded_by=self.bob_member, name="b.txt", content_type="text/plain", size=1)
        await sync_to_async(bobs.file.save)("b.txt", ContentFile(b"b"))
        self.error(await self.send("delete", f"/files/{bobs.pk}"), 403, "forbidden")
        self.assertEqual((await self.send("delete", f"/files/{file['id']}")).status_code, 204)
        self.error(await self.get(f"/files/{file['id']}"), 404, "not_found")
        # The message had only that file, so it went too.
        self.error(await self.get(f"{url}/{sent['ts']}"), 404, "not_found")

    async def test_canvas_upload_needs_a_canvas(self):
        self.error(await self.upload("a.png", png(), canvas="FNOSUCHCANV"), 404, "not_found")


class EmbedImageTests(FileTestCase):
    async def make_embed(self, channel, image=True):
        message = await self.say(channel, "link")
        preview = await LinkPreview.objects.acreate(url_hash="c" * 64, url="https://example.com/", status="ready", title="Example")
        if image:
            await sync_to_async(preview.image.save)("x.png", ContentFile(png()))
            preview.image_width, preview.image_height = 40, 20
            await preview.asave()
        return message, await Embed.objects.acreate(message=message, preview=preview, url="https://example.com/")

    async def test_image_is_served_to_readers_only(self):
        channel, url = await self.setUp_channel()
        message, embed = await self.make_embed(channel)
        shown = (await self.get(f"{url}/{message.ts}")).json()["embeds"][0]
        self.assertEqual(shown["image"], {"url": f"http://testserver/api/v1/embeds/{embed.pk}/image", "width": 40, "height": 20})
        response = await self.get(f"/embeds/{embed.pk}/image")
        self.assertEqual((response.status_code, response["Content-Type"], response["X-Content-Type-Options"]), (200, "image/png", "nosniff"))
        self.assertEqual(b"".join([c async for c in response.streaming_content]), png())

    async def test_private_embed_images_do_not_leak(self):
        private = await self.make_channel("secret", private=True, members=[self.owner])
        message, embed = await self.make_embed(private)
        self.error(await self.get(f"/embeds/{embed.pk}/image"), 404, "not_found")

    async def test_embed_without_an_image(self):
        channel, url = await self.setUp_channel()
        message, embed = await self.make_embed(channel, image=False)
        self.assertIsNone((await self.get(f"{url}/{message.ts}")).json()["embeds"][0]["image"])
        self.error(await self.get(f"/embeds/{embed.pk}/image"), 404, "not_found")
