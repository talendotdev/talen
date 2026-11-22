"""
Message formatting. Bodies are stored as the Markdown people and agents type, and rendered to
HTML at display time (chat.templatetags.chat.message_body). Markdown rather than Slack's mrkdwn
because agents already write it.

Safe by construction: raw HTML in a message is escaped (`html: False`), and markdown-it's link
validation drops `javascript:` and similar URLs. Images are off so a message can't make every
viewer's browser fetch a remote URL.
"""

from markdown_it import MarkdownIt

_md = (
    MarkdownIt("commonmark", {"html": False, "linkify": True, "breaks": True})
    .enable(["strikethrough", "table", "linkify"])
    .disable(["image"])
)


def _link_open(self, tokens, idx, options, env):
    tokens[idx].attrSet("target", "_blank")
    tokens[idx].attrSet("rel", "noopener noreferrer nofollow")
    return self.renderToken(tokens, idx, options, env)


_md.add_render_rule("link_open", _link_open)


def render(text: str) -> str:
    return _md.render(text).strip()


def render_inline(text: str) -> str:
    """One line of Markdown (no paragraphs or blocks), for profile fields."""
    return _md.renderInline(text).strip()
