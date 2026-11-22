"""
Message formatting. Bodies are stored as Markdown and rendered to HTML at display time
(chat.templatetags.chat.message_html). The composer is WYSIWYG but serializes to Markdown
(theme/static/js/editor.js), and agents write Markdown directly.

On top of CommonMark (plus strikethrough, tables and bare links):
- Mentions, Slack-style: `<@123>` is member 123 (by database id, so renames don't break
  old messages), `<!channel>` and `<!here>` notify the conversation. See MENTION_RE.
- Channels, Slack-style: `<#C0123456789>` is a channel by its public id (the composer's
  "#" suggestions insert these), and plain `#name` text links too when a channel has that
  name. Both need `channels` (chat.links.load_channels) to resolve. A private channel's name
  shows in itself (`here`) and to its members (`viewer_id`), with a lock for the "#"; others
  see "🔒private-channel".
- `:shortcode:` becomes its emoji (`:tada:` is 🎉), outside code.
- `- [ ] item` and `- [x] item` are checklists (read-only checkboxes).

Safe by construction: raw HTML in a message is escaped (`html: False`), and markdown-it's link
validation drops `javascript:` and similar URLs. Images only show from Tether's own uploads
(`/w/<slug>/uploads/…`, chat.uploads), so a message can't make every viewer's browser fetch a
remote URL. Any other image is left as its alt text.
"""

import re
from dataclasses import dataclass

from django.utils.html import escape
from markdown_it import MarkdownIt
from mdit_py_plugins.tasklists import tasklists_plugin

from chat.emoji import shortcodes

MENTION_RE = re.compile(r"<(?:@(\d{1,18})|!(channel|here))>")
SHORTCODE_RE = re.compile(r":([a-z0-9_+\-]{1,60}):")
UPLOAD_SRC_RE = re.compile(r"^/w/[a-z0-9-]+/uploads/\d+/[^/?#]+$")
CHANNEL_ID_RE = re.compile(r"<#(C[0-9A-Z]{10})>")
CHANNEL_NAME = r"[a-z0-9][a-z0-9_-]{0,79}"
CHANNEL_NAME_RE = re.compile(rf"#({CHANNEL_NAME})", re.I)
# Text before a "#name" that keeps it from being a channel: inside a word, a path or a URL.
NOT_BEFORE_CHANNEL = "_#&/-"


@dataclass(frozen=True)
class ChannelRef:
    """What rendering needs to know about a channel (chat.links.load_channels)."""

    pk: int
    public_id: str
    name: str
    url: str
    is_private: bool
    members: frozenset[int] = frozenset()  # Private channels: who may see the name.

_md = (
    MarkdownIt("commonmark", {"html": False, "linkify": True, "breaks": True})
    .enable(["strikethrough", "table", "linkify"])
    .use(tasklists_plugin)  # "- [ ] item": checklists, mostly for canvases.
)


def _link_open(self, tokens, idx, options, env):
    tokens[idx].attrSet("target", "_blank")
    tokens[idx].attrSet("rel", "noopener noreferrer nofollow")
    return self.renderToken(tokens, idx, options, env)


def _image(self, tokens, idx, options, env):
    token = tokens[idx]
    src = token.attrGet("src") or ""
    alt = self.renderInlineAsText(token.children or [], options, env)
    if not UPLOAD_SRC_RE.match(src):
        return escape(alt)
    return f'<img src="{escape(src)}" alt="{escape(alt)}" loading="lazy" data-upload-image>'


def _mention_rule(state, silent):
    if state.src[state.pos] != "<":
        return False
    match = MENTION_RE.match(state.src, state.pos)
    if not match:
        return False
    if not silent:
        token = state.push("mention", "", 0)
        token.meta = {"member": int(match[1]) if match[1] else None, "special": match[2]}
    state.pos = match.end()
    return True


def _render_mention(self, tokens, idx, options, env):
    meta = tokens[idx].meta
    if meta["special"]:
        return f'<span class="mention mention-all" data-mention="{meta["special"]}">@{meta["special"]}</span>'
    member = (env.get("members") or {}).get(meta["member"])
    if member is None:
        return '<span class="mention">@unknown</span>'
    classes = "mention mention-self" if member.pk == env.get("viewer_id") else "mention"
    card = env.get("card_url", "").replace("/people/0/", f"/people/{member.pk}/")
    card_attr = f' data-profile-card="{escape(card)}"' if card else ""
    return f'<span class="{classes}" data-mention="{member.pk}"{card_attr}>@{escape(member.display_name)}</span>'


def _channel_id_rule(state, silent):
    if state.src[state.pos] != "<":
        return False
    match = CHANNEL_ID_RE.match(state.src, state.pos)
    if not match:
        return False
    if not silent:
        token = state.push("channel", "", 0)
        token.meta = {"id": match[1]}
    state.pos = match.end()
    return True


def _channel_name_rule(state, silent):
    if state.src[state.pos] != "#" or state.linkLevel > 0:
        return False
    if state.pos > 0 and (state.src[state.pos - 1].isalnum() or state.src[state.pos - 1] in NOT_BEFORE_CHANNEL):
        return False
    channels = (state.env.get("channels") or {}).get("names", {})
    match = CHANNEL_NAME_RE.match(state.src, state.pos)
    if not match or not channels:
        return False
    name = match[1].lower()
    ref = channels.get(name) or channels.get(name.rstrip("-_"))
    if ref is None or not _shown(ref, state.env):
        return False  # Left as text: no such channel, or not one to name here.
    if not silent:
        token = state.push("channel", "", 0)
        token.meta = {"id": ref.public_id}
    state.pos += 1 + len(ref.name)
    return True


def _shown(ref: ChannelRef, env) -> bool:
    """A private channel is named in itself and to its members; to others it's #private-channel."""
    return not ref.is_private or ref.pk == env.get("here") or env.get("viewer_id") in ref.members


# The same lock as templates/cotton/channel_icon.html, sized to the text around it.
LOCK = (
    '<svg viewBox="0 0 20 20" fill="currentColor" class="mention-lock" role="img" aria-label="Private channel">'
    '<path fill-rule="evenodd" d="M10 1a4.5 4.5 0 0 0-4.5 4.5V9H5a2 2 0 0 0-2 2v6a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-6a2 2 0 0 0-2-2h-.5V5.5A4.5 4.5 0 0 0 10 1Zm3 8V5.5a3 3 0 1 0-6 0V9h6Z" clip-rule="evenodd"/></svg>'
)


def _render_channel(self, tokens, idx, options, env):
    channel_id = escape(tokens[idx].meta["id"])
    channels = env.get("channels")
    if channels is None:
        return f'<span class="mention mention-channel" data-channel="{channel_id}">#channel</span>'
    ref = channels["ids"].get(tokens[idx].meta["id"])
    if ref is None:
        return f'<span class="mention mention-channel" data-channel="{channel_id}">#unknown-channel</span>'
    if not _shown(ref, env):
        return f'<span class="mention mention-channel" data-channel="{channel_id}">{LOCK}private-channel</span>'
    sign = LOCK if ref.is_private else "#"
    return f'<a href="{escape(ref.url)}" class="mention mention-channel" data-channel="{channel_id}">{sign}{escape(ref.name)}</a>'


def _shortcodes(state):
    codes = shortcodes()
    for block in state.tokens:
        if block.type != "inline" or not block.children:
            continue
        for child in block.children:
            if child.type == "text" and ":" in child.content:
                child.content = SHORTCODE_RE.sub(lambda m: codes.get(m[1], m[0]), child.content)


_md.inline.ruler.before("autolink", "mention", _mention_rule)
_md.inline.ruler.before("autolink", "channel_id", _channel_id_rule)
_md.inline.ruler.push("channel_name", _channel_name_rule)
_md.core.ruler.after("inline", "shortcodes", _shortcodes)
_md.add_render_rule("link_open", _link_open)
_md.add_render_rule("image", _image)
_md.add_render_rule("mention", _render_mention)
_md.add_render_rule("channel", _render_channel)


def render(text: str, *, members=None, viewer_id: int | None = None, card_url: str = "", channels=None, here: int | None = None) -> str:
    """
    `members` maps mentioned ids to Members (chat.views.attach_mentions). `card_url` is the
    profile card URL for member id 0, to link mentions to hover cards. `channels` is
    chat.links.load_channels' result, and `here` the id of the conversation the text is in
    (None for a standalone document), where its private channel may be named.
    """
    env = {"members": members or {}, "viewer_id": viewer_id, "card_url": card_url, "channels": channels, "here": here}
    return _md.render(text, env).strip()


def render_inline(text: str) -> str:
    """One line of Markdown (no paragraphs or blocks), for profile fields."""
    return _md.renderInline(text, {}).strip()


def without_links(html: str) -> str:
    """Rendered HTML with links turned into plain text and mentions' cards dropped, to go inside a link of its own."""
    html = re.sub(r"<a [^>]*>", '<span class="underline">', html).replace("</a>", "</span>")
    return re.sub(r' data-profile-card="[^"]*"', "", html)


def link_hrefs(text: str) -> list[str]:
    """Every link in a body, in order, without repeats: written links and bare ones, not code."""
    hrefs = []

    def walk(tokens):
        for token in tokens:
            if token.type == "link_open":
                href = token.attrGet("href") or ""
                if href and href not in hrefs:
                    hrefs.append(href)
            if token.children:
                walk(token.children)

    walk(_md.parse(text))
    return hrefs


def link_urls(text: str) -> list[str]:
    """The http(s) links in a body (see link_hrefs)."""
    return [h for h in link_hrefs(text) if h.startswith(("http://", "https://"))]


def mentioned_ids(text: str) -> tuple[set[int], set[str]]:
    """Member ids and specials ("channel", "here") mentioned in a body, ignoring code."""
    without_code = re.sub(r"```.*?```|`[^`\n]*`", "", text, flags=re.S)
    ids, specials = set(), set()
    for match in MENTION_RE.finditer(without_code):
        if match[1]:
            ids.add(int(match[1]))
        else:
            specials.add(match[2])
    return ids, specials


def mentioned_channels(text: str) -> tuple[set[str], set[str]]:
    """Channel ids (`<#C…>`) and lowercased `#names` in a body, ignoring code: what load_channels looks up."""
    without_code = re.sub(r"```.*?```|`[^`\n]*`", "", text, flags=re.S)
    ids = set(CHANNEL_ID_RE.findall(without_code))
    names = set()
    for match in CHANNEL_NAME_RE.finditer(without_code):
        before = without_code[match.start() - 1] if match.start() else " "
        if not before.isalnum() and before not in NOT_BEFORE_CHANNEL:
            name = match[1].lower()
            names.update({name, name.rstrip("-_")})
    return ids, names


def preview(text: str, members=None, channels=None, here: int | None = None, viewer_id: int | None = None) -> str:
    """A body as one line of plain text, for previews (the DMs tab, notifications)."""
    from html import unescape

    from django.utils.html import strip_tags

    html = render(text, members=members, channels=channels, here=here, viewer_id=viewer_id).replace(LOCK, "#")
    return re.sub(r"\s+", " ", unescape(strip_tags(html))).strip()
