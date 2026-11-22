"""
Message formatting. Bodies are stored as Markdown and rendered to HTML at display time
(chat.templatetags.chat.message_html). The composer is WYSIWYG but serializes to Markdown
(theme/static/js/editor.js), and agents write Markdown directly.

On top of CommonMark (plus strikethrough, tables and bare links):
- Mentions, Slack-style: `<@123>` is member 123 (by database id, so renames don't break
  old messages), `<!channel>` and `<!here>` notify the conversation. See MENTION_RE.
- `:shortcode:` becomes its emoji (`:tada:` is 🎉), outside code.
- `- [ ] item` and `- [x] item` are checklists (read-only checkboxes).

Safe by construction: raw HTML in a message is escaped (`html: False`), and markdown-it's link
validation drops `javascript:` and similar URLs. Images only show from Tether's own uploads
(`/w/<slug>/uploads/…`, chat.uploads), so a message can't make every viewer's browser fetch a
remote URL. Any other image is left as its alt text.
"""

import re

from django.utils.html import escape
from markdown_it import MarkdownIt
from mdit_py_plugins.tasklists import tasklists_plugin

from chat.emoji import shortcodes

MENTION_RE = re.compile(r"<(?:@(\d{1,18})|!(channel|here))>")
SHORTCODE_RE = re.compile(r":([a-z0-9_+\-]{1,60}):")
UPLOAD_SRC_RE = re.compile(r"^/w/[a-z0-9-]+/uploads/\d+/[^/?#]+$")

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


def _shortcodes(state):
    codes = shortcodes()
    for block in state.tokens:
        if block.type != "inline" or not block.children:
            continue
        for child in block.children:
            if child.type == "text" and ":" in child.content:
                child.content = SHORTCODE_RE.sub(lambda m: codes.get(m[1], m[0]), child.content)


_md.inline.ruler.before("autolink", "mention", _mention_rule)
_md.core.ruler.after("inline", "shortcodes", _shortcodes)
_md.add_render_rule("link_open", _link_open)
_md.add_render_rule("image", _image)
_md.add_render_rule("mention", _render_mention)


def render(text: str, *, members=None, viewer_id: int | None = None, card_url: str = "") -> str:
    """
    `members` maps mentioned ids to Members (chat.views.attach_mentions). `card_url` is the
    profile card URL for member id 0, to link mentions to hover cards.
    """
    env = {"members": members or {}, "viewer_id": viewer_id, "card_url": card_url}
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


def preview(text: str, members=None) -> str:
    """A body as one line of plain text, for previews (the DMs tab, notifications)."""
    from html import unescape

    from django.utils.html import strip_tags

    html = render(text, members=members)
    return re.sub(r"\s+", " ", unescape(strip_tags(html))).strip()
