"""
The emoji Tether knows: every fully-qualified Unicode emoji up to the version in
scripts/build_emoji.py, minus skin-tone variants. The picker (theme/static/js/tether.js) loads the
same file, so anything it offers is accepted as a reaction.
"""

import json
from functools import cache
from pathlib import Path

DATA_FILE = Path(__file__).resolve().parent / "static" / "chat" / "emoji.json"

# One click in the message toolbar, as in Slack.
QUICK_REACTIONS = ["✅", "👀", "🙌"]


@cache
def all_emoji() -> frozenset[str]:
    groups = json.loads(DATA_FILE.read_text())["groups"]
    return frozenset(entry[0] for group in groups for entry in group["emoji"])


def is_emoji(value: str) -> bool:
    return value in all_emoji()


@cache
def shortcodes() -> dict[str, str]:
    """Every shortcode (`tada`, `party_popper`) to its emoji, for rendering `:tada:` in messages."""
    groups = json.loads(DATA_FILE.read_text())["groups"]
    codes: dict[str, str] = {}
    for group in groups:
        for char, _name, names in group["emoji"]:
            for code in names.split():
                codes.setdefault(code, char)
    return codes
