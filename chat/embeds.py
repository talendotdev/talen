"""
Link embeds, Slack's unfurls: a card under a message for each web page it links to (up to
MAX_PER_MESSAGE), with the page's site name, title, description and image. YouTube links
play in place once clicked; links to images show the image.

How it fits together:
- Sending or editing a message calls `sync`, which matches the message's `Embed` rows to the
  links in its body (chat.markdown.link_urls), one `LinkPreview` per URL. A preview that's
  never been fetched, or is stale, is fetched in the background (`start`); when that's done,
  a `message.updated` event re-renders the message on every open page, the sender's too.
- Links to Tether itself are never fetched: they get cards of their own (chat.links).
- The author can remove a card (`embed_remove`); it stays removed through edits.

Fetching is the dangerous part: the server requests URLs that anyone in a workspace typed.
`pinned_request` only connects to public IP addresses on ports 80 and 443, checks every
redirect again, and connects to the address it checked (with the original Host and TLS
name), so a DNS answer that changes between the check and the connection can't reach the
internal network. Bodies are capped, and everything has a deadline.

Images are copied and resized (Pillow) and served by Tether (`embed_image`) to whoever can
read the message, never hot-linked: viewers' browsers don't contact the linked site until
someone clicks.
"""

import asyncio
import hashlib
import io
import ipaddress
import json
import logging
import re
import socket
from datetime import timedelta
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, urljoin, urlsplit

import httpx
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.files.base import ContentFile
from django.http import (
    Http404,
    HttpResponse,
    StreamingHttpResponse,
)
from django.utils import timezone
from django.views.decorators.http import require_POST

from chat.access import can_read, is_participant
from chat.links import is_own_host
from chat.events import emit
from chat.markdown import link_urls
from chat.models import Conversation, Embed, LinkPreview, Message
from chat.services.errors import NotFound, ServiceError, as_response
from tether.db import release_db
from tether.http import WorkspaceRequest
from workspaces.access import workspace_view
from workspaces.models import Member

logger = logging.getLogger(__name__)

MAX_PER_MESSAGE = 3
MAX_URL = 2000
MAX_REDIRECTS = 5
PORTS = {80, 443}
TIMEOUT = httpx.Timeout(5.0)
DEADLINE = 15  # Seconds for everything about one URL: the page, then its image.
MAX_PAGE = 1024 * 1024  # The <head> is near the start; the rest isn't read.
MAX_IMAGE = 8 * 1024 * 1024
MAX_PIXELS = 40_000_000
IMAGE_BOX = (720, 720)  # Shown at up to 360px wide, so this is sharp on 2x screens.
IMAGE_FORMATS = {"PNG", "JPEG", "GIF", "WEBP"}
REFRESH_AFTER = timedelta(days=7)
RETRY_AFTER = timedelta(hours=1)
CONCURRENCY = 4
USER_AGENT = "Mozilla/5.0 (compatible; TetherBot/1.0; +link previews)"
# A generic client name only: no workspace, user or host goes to the sites we fetch.

# Set in tests to an httpx.MockTransport.
TRANSPORT: httpx.AsyncBaseTransport | None = None


class FetchError(Exception):
    pass


# Which links get a card ------------------------------------------------------------------------


def normalize(url: str) -> str:
    """The URL a preview is fetched from and keyed by: the fragment never reaches the server."""
    return url.split("#", 1)[0]


def url_hash(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()


def embeddable(url: str) -> bool:
    if len(url) > MAX_URL:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    # Tether's own links have cards of their own (chat.links), and fetching ourselves is pointless.
    return not is_own_host(parts.hostname)


def embed_urls(body: str) -> list[str]:
    """The links in a message body that get a card, in order, at most MAX_PER_MESSAGE."""
    seen, urls = set(), []
    for url in link_urls(body):
        key = normalize(url)
        if embeddable(url) and key not in seen:
            seen.add(key)
            urls.append(url)
    return urls[:MAX_PER_MESSAGE]


# Keeping a message's embeds in step with its body ----------------------------------------------


def needs_fetch(preview: LinkPreview) -> bool:
    if preview.status == LinkPreview.Status.PENDING or preview.fetched_at is None:
        return True
    age = timezone.now() - preview.fetched_at
    return age > (RETRY_AFTER if preview.status == LinkPreview.Status.FAILED else REFRESH_AFTER)


async def sync(message: Message, conversation: Conversation) -> None:
    """Match the message's embeds to the links in its body, and fetch the previews it needs."""
    urls = embed_urls(message.body) if not message.deleted_at else []
    hashes = [url_hash(normalize(u)) for u in urls]
    await Embed.objects.filter(message=message).exclude(preview__url_hash__in=hashes).adelete()
    for position, (url, key) in enumerate(zip(urls, hashes, strict=True)):
        preview, _ = await LinkPreview.objects.aget_or_create(url_hash=key, defaults={"url": normalize(url)})
        await Embed.objects.aupdate_or_create(message=message, preview=preview, defaults={"url": url, "position": position})
        if settings.LINK_PREVIEWS and needs_fetch(preview):
            start(preview, (conversation.workspace_id, conversation.pk, message.pk, message.parent_id))


async def attach_embeds(messages: list[Message]) -> None:
    """Set `link_embeds` on each message: its ready, not removed previews. One query."""
    by_id = {m.pk: m for m in messages}
    for m in messages:
        m.link_embeds = []
    if not by_id:
        return
    qs = Embed.objects.filter(message_id__in=by_id, dismissed=False, preview__status=LinkPreview.Status.READY)
    async for embed in qs.select_related("preview").order_by("position"):
        by_id[embed.message_id].link_embeds.append(embed)


# Background fetching ---------------------------------------------------------------------------

# url_hash -> the running fetch, and the messages to re-render when it's done. One process only,
# like chat.live.
_running: dict[str, asyncio.Task] = {}
_waiting: dict[str, set[tuple[int, int, int, int | None]]] = {}
_limit: asyncio.Semaphore | None = None


def start(preview: LinkPreview, message: tuple[int, int, int, int | None]) -> None:
    """Fetch `preview` in the background, then re-render `message` (workspace, conversation, message, parent ids)."""
    _waiting.setdefault(preview.url_hash, set()).add(message)
    if preview.url_hash in _running:
        return
    _running[preview.url_hash] = asyncio.get_running_loop().create_task(run(preview.pk, preview.url_hash))


async def run(preview_id: int, key: str) -> None:
    global _limit
    _limit = _limit or asyncio.Semaphore(CONCURRENCY)
    try:
        async with _limit:
            await refresh(preview_id)
    except Exception:
        logger.exception("Link preview %s failed", preview_id)
    finally:
        # The pops don't await, so a message that starts waiting afterwards either is notified
        # below or starts a fetch of its own. The announcements (log writes) come after.
        _running.pop(key, None)
        waiting = _waiting.pop(key, ())
        for workspace_id, conversation_id, message_id, parent_id in waiting:
            # No origin: the sender's page shows the card too.
            await emit(workspace_id, "message.updated", conversation_id=conversation_id, message_id=message_id, parent_id=parent_id)
        await release_db()  # This task isn't a request: nothing else would give the connection back.


async def refresh(preview_id: int) -> LinkPreview:
    """Fetch a preview now and save what was found (or that nothing was)."""
    preview = await LinkPreview.objects.aget(pk=preview_id)
    try:
        found = await asyncio.wait_for(fetch(preview.url), DEADLINE)
    except (FetchError, httpx.HTTPError, TimeoutError, UnicodeError, ValueError) as error:
        logger.info("No preview for %s: %s", preview.url, error)
        found = None
    preview.fetched_at = timezone.now()
    if found is None:
        preview.status = LinkPreview.Status.FAILED
        await preview.asave(update_fields=["status", "fetched_at"])
        return preview
    image = found.pop("image", None)
    if found.pop("image_missed", False):
        # The page names an image we couldn't get (often a rate limit): try again in an hour,
        # not in a week.
        preview.fetched_at -= REFRESH_AFTER - RETRY_AFTER
    if preview.image:
        await sync_to_async(preview.image.delete)(save=False)
    preview.image_width = preview.image_height = None
    if image is not None:
        data, extension, preview.image_width, preview.image_height = image
        await sync_to_async(preview.image.save)(f"preview.{extension}", ContentFile(data), save=False)
    for field, value in found.items():
        setattr(preview, field, value)
    preview.status = LinkPreview.Status.READY
    await preview.asave()
    return preview


# Fetching safely -------------------------------------------------------------------------------


def is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_global and not address.is_multicast


async def resolve(host: str, port: int) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """The host's addresses (patched in tests)."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [ipaddress.ip_address(info[4][0].split("%", 1)[0]) for info in infos]


async def pinned_request(client: httpx.AsyncClient, url: str) -> httpx.Request:
    """A GET for `url` that connects to an address checked to be public (see the module docstring)."""
    target = httpx.URL(url)
    if target.scheme not in ("http", "https") or target.userinfo:
        raise FetchError("Only plain http and https links.")
    host = target.raw_host.decode("ascii").lower()
    port = target.port or (443 if target.scheme == "https" else 80)
    if port not in PORTS or not host:
        raise FetchError("Only the standard ports.")
    try:
        addresses = [ipaddress.ip_address(host.strip("[]"))]
    except ValueError:
        try:
            addresses = await resolve(host, port)
        except OSError as error:
            raise FetchError(f"Can't resolve {host}.") from error
    if not addresses or not all(is_public(a) for a in addresses):
        raise FetchError(f"{host} isn't a public address.")
    host_header = host if target.port is None else f"{host}:{port}"
    return client.build_request(
        "GET",
        target.copy_with(host=str(addresses[0])),
        headers={"Host": host_header},
        extensions={"sni_hostname": host.strip("[]")},
    )


async def get(client: httpx.AsyncClient, url: str, limit: int, *, truncate: bool) -> tuple[httpx.Response, bytes, str]:
    """
    Follow up to MAX_REDIRECTS redirects to a 200 and read its body, up to `limit` bytes (cut
    short if `truncate`, else an error). Returns the response, the body and the final URL.
    """
    for _hop in range(MAX_REDIRECTS + 1):
        response = await client.send(await pinned_request(client, url), stream=True)
        try:
            if response.is_redirect and "location" in response.headers:
                url = urljoin(url, response.headers["location"])
                continue
            if response.status_code != 200:
                raise FetchError(f"HTTP {response.status_code}")
            declared = response.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > limit and not truncate:
                raise FetchError("Too big.")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > limit:
                    if not truncate:
                        raise FetchError("Too big.")
                    del body[limit:]
                    break
            return response, bytes(body), url
        finally:
            await response.aclose()
    raise FetchError("Too many redirects.")


async def fetch(url: str) -> dict | None:
    """What to show for a URL: the LinkPreview fields to set, with `image` as made by `shrink`. None for no card."""
    headers = {"User-Agent": USER_AGENT, "Accept-Language": "en"}
    async with httpx.AsyncClient(transport=TRANSPORT, timeout=TIMEOUT, headers=headers, follow_redirects=False) as client:
        if video := youtube_id(url):
            return await fetch_youtube(client, video)
        response, body, final_url = await get(client, url, MAX_PAGE, truncate=True)
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        site = site_of(final_url)
        if content_type.startswith("image/"):
            data = body if len(body) < MAX_PAGE else (await get(client, final_url, MAX_IMAGE, truncate=False))[1]
            image = await shrink(data)
            if image is None:
                return None
            name = urlsplit(final_url).path.rsplit("/", 1)[-1]
            return {"kind": LinkPreview.Kind.IMAGE, "title": clip(name, 300), "description": "", "site_name": site, "video_id": "", "image": image}
        if content_type not in ("text/html", "application/xhtml+xml"):
            return None
        page = parse_head(decode(body, response))
        meta = page.meta
        title = first(meta, "og:title", "twitter:title") or page.title
        description = first(meta, "og:description", "twitter:description", "description")
        image_url = first(meta, "og:image:secure_url", "og:image", "og:image:url", "twitter:image", "twitter:image:src")
        image, image_missed = None, False
        if image_url:
            try:
                _response, data, _url = await get(client, urljoin(final_url, image_url), MAX_IMAGE, truncate=False)
                image = await shrink(data)
            except (FetchError, httpx.HTTPError, ValueError) as error:
                logger.info("No image for %s: %s", url, error)
                image_missed = True
        if not (title or description):
            return None
        return {
            "image_missed": image_missed,
            "kind": LinkPreview.Kind.PAGE,
            "title": clip(title, 300),
            "description": clip(description, 1000),
            "site_name": clip(first(meta, "og:site_name", "application-name") or site, 200),
            "video_id": "",
            "image": image,
        }


YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def youtube_id(url: str) -> str | None:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    if host == "youtu.be":
        candidate = parts.path.strip("/").split("/", 1)[0]
    elif host in ("youtube.com", "youtube-nocookie.com", "music.youtube.com"):
        if parts.path == "/watch":
            candidate = parse_qs(parts.query).get("v", [""])[0]
        else:
            match = re.match(r"^/(?:shorts|embed|live)/([^/?#]+)", parts.path)
            candidate = match[1] if match else ""
    else:
        return None
    return candidate if YOUTUBE_ID_RE.match(candidate) else None


async def fetch_youtube(client: httpx.AsyncClient, video: str) -> dict | None:
    """YouTube's own pages are consent walls in some places; its oEmbed endpoint isn't."""
    watch = f"https://www.youtube.com/watch?v={video}"
    response, body, _url = await get(client, f"https://www.youtube.com/oembed?format=json&url={quote(watch, safe='')}", MAX_PAGE, truncate=False)
    info = json.loads(body.decode("utf-8", "replace"))
    image = None
    try:
        _response, data, _url = await get(client, f"https://i.ytimg.com/vi/{video}/hqdefault.jpg", MAX_IMAGE, truncate=False)
        image = await shrink(data)
    except (FetchError, httpx.HTTPError) as error:
        logger.info("No thumbnail for %s: %s", video, error)
    return {
        "kind": LinkPreview.Kind.VIDEO,
        "title": clip(str(info.get("title", "")), 300),
        "description": clip(str(info.get("author_name", "")), 1000),
        "site_name": "YouTube",
        "video_id": video,
        "image": image,
    }


# Reading pages ---------------------------------------------------------------------------------


class _EndOfHead(Exception):
    pass


class HeadParser(HTMLParser):
    """The <title> and <meta> tags of a page's <head>. Stops at <body>."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self._title: list[str] = []
        self._in_title = False
        self.title = ""

    def handle_starttag(self, tag, attrs) -> None:
        if tag == "meta":
            values = dict(attrs)
            key = (values.get("property") or values.get("name") or "").strip().lower()
            content = values.get("content")
            if key and content and key not in self.meta:
                self.meta[key] = content
        elif tag == "title":
            self._in_title = True
        elif tag == "body":
            raise _EndOfHead

    def handle_endtag(self, tag) -> None:
        if tag == "title":
            self._in_title = False
            self.title = self.title or "".join(self._title)
        elif tag == "head":
            raise _EndOfHead

    def handle_data(self, data) -> None:
        if self._in_title:
            self._title.append(data)


def parse_head(html: str) -> HeadParser:
    parser = HeadParser()
    try:
        parser.feed(html)
        parser.close()
    except _EndOfHead:
        pass
    parser.title = parser.title or "".join(parser._title)
    return parser


CHARSET_RE = re.compile(rb"""<meta[^>]+charset=["']?([A-Za-z0-9_.:-]+)""", re.I)


def decode(body: bytes, response: httpx.Response) -> str:
    charset = response.charset_encoding
    if not charset and (match := CHARSET_RE.search(body[:4096])):
        charset = match[1].decode("ascii")
    try:
        return body.decode(charset or "utf-8", "replace")
    except LookupError:
        return body.decode("utf-8", "replace")


def first(meta: dict[str, str], *keys: str) -> str:
    return next((meta[k].strip() for k in keys if meta.get(k, "").strip()), "")


def clip(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def site_of(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


async def shrink(data: bytes) -> tuple[bytes, str, int, int] | None:
    """An image's copy to serve: at most IMAGE_BOX, PNG if it has transparency, else JPEG. None if it isn't one."""
    return await asyncio.to_thread(_shrink, data)


def _shrink(data: bytes) -> tuple[bytes, str, int, int] | None:
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format not in IMAGE_FORMATS or image.width * image.height > MAX_PIXELS:
                return None
            if image.width < 32 or image.height < 32:
                return None  # Icons and tracking pixels.
            image.draft("RGB", IMAGE_BOX)
            image = ImageOps.exif_transpose(image)
            image.thumbnail(IMAGE_BOX)
            alpha = image.mode in ("RGBA", "LA", "PA") or (image.mode == "P" and "transparency" in image.info)
            image = image.convert("RGBA" if alpha else "RGB")
            out = io.BytesIO()
            if alpha:
                image.save(out, "PNG", optimize=True)
            else:
                image.save(out, "JPEG", quality=85, optimize=True, progressive=True)
            return out.getvalue(), "png" if alpha else "jpg", image.width, image.height
    except Exception:  # Broken, truncated, or a decompression bomb.
        return None


# Views -----------------------------------------------------------------------------------------


async def get_embed(member: Member, embed_id: int) -> Embed:
    """An embed under a message the member can read, or NotFound."""
    embed = await Embed.objects.select_related("preview", "message__conversation__workspace", "message__author").filter(pk=embed_id).afirst()
    if embed is None or not await can_read(member, embed.message.conversation):
        raise NotFound("No such preview.")
    return embed


@workspace_view
async def embed_image(request: WorkspaceRequest, embed_id: int) -> HttpResponse:
    """A preview's image, to whoever can read the message it's under."""
    try:
        embed = await get_embed(request.member, embed_id)
    except NotFound:
        raise Http404 from None
    return await embed_image_response(embed)


async def embed_image_response(embed: Embed) -> StreamingHttpResponse:
    """The preview's stored image, streamed (Http404 if it has none). Shared by the web app and the agent API."""
    image = embed.preview.image
    if not image:
        raise Http404
    try:
        handle = await sync_to_async(image.open)("rb")
    except FileNotFoundError:
        raise Http404 from None

    async def chunks():
        try:
            while chunk := await asyncio.to_thread(handle.read, 256 * 1024):
                yield chunk
        finally:
            await asyncio.to_thread(handle.close)

    response = StreamingHttpResponse(chunks(), content_type="image/png" if image.name.endswith(".png") else "image/jpeg")
    response["Cache-Control"] = "private, max-age=86400"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@require_POST
@workspace_view
async def embed_remove(request: WorkspaceRequest, embed_id: int) -> HttpResponse:
    """The author removes a card from their message. Replies with the message."""
    from chat.services.messages import remove_embed
    from chat.views import CLIENT_HEADER, decorate_one, render_message

    try:
        embed = await get_embed(request.member, embed_id)
        message = await remove_embed(actor=request.member, embed=embed, origin=request.headers.get(CLIENT_HEADER))
    except ServiceError as error:
        return as_response(error)
    conversation = message.conversation
    await decorate_one(message)
    conversation.is_member = await is_participant(request.member, conversation)
    return render_message(request, message, conversation, request.member)
