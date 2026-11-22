"""
Build chat/static/chat/emoji.json, the emoji picker's data and the set of emoji the server
accepts as reactions (chat.emoji).

    curl -o /tmp/emoji-test.txt https://www.unicode.org/Public/emoji/latest/emoji-test.txt
    uv run --with emoji python scripts/build_emoji.py /tmp/emoji-test.txt

Groups and order come from Unicode's emoji-test.txt. Shortcodes (`:tada:`) come from the `emoji`
package, which isn't a project dependency: it's only needed here.
"""

import json
import re
import sys
from pathlib import Path

import emoji

OUTPUT = Path(__file__).resolve().parent.parent / "chat" / "static" / "chat" / "emoji.json"
# Newer emoji often render as empty boxes on systems with older emoji fonts.
MAX_VERSION = 15.0
LINE = re.compile(r"^[0-9A-F ]+;\s*fully-qualified\s*#\s*(\S+)\s+E(\d+\.\d+)\s+(.+)$")
ICONS = {
    "Smileys & Emotion": "😀",
    "People & Body": "👋",
    "Animals & Nature": "🐻",
    "Food & Drink": "🍔",
    "Travel & Places": "🚗",
    "Activities": "⚽",
    "Objects": "💡",
    "Symbols": "🔣",
    "Flags": "🏁",
}


def shortcodes(char: str) -> list[str]:
    data = emoji.EMOJI_DATA.get(char) or emoji.EMOJI_DATA.get(char.replace("️", ""))
    if not data:
        return []
    # Slack's names are usually the alias (`:tada:`), so list aliases first.
    names = [*data.get("alias", []), data["en"]]
    return list(dict.fromkeys(n.strip(":").lower() for n in names))


def main(source: str) -> None:
    groups: list[dict] = []
    group = None
    for line in Path(source).read_text().splitlines():
        if line.startswith("# group:"):
            name = line.split(":", 1)[1].strip()
            group = {"name": name, "icon": ICONS.get(name), "emoji": []} if name in ICONS else None
            if group:
                groups.append(group)
            continue
        match = LINE.match(line)
        if not match or group is None:
            continue
        char, version, name = match.groups()
        if float(version) > MAX_VERSION or "skin tone" in name:
            continue
        group["emoji"].append([char, name, " ".join(shortcodes(char))])
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps({"groups": groups}, ensure_ascii=False, separators=(",", ":")))
    total = sum(len(g["emoji"]) for g in groups)
    print(f"Wrote {total} emoji in {len(groups)} groups to {OUTPUT}")


if __name__ == "__main__":
    main(sys.argv[1])
