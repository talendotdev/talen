"""
Slack-style public IDs for conversations: a type letter and 10 random characters,
for example C0C1FUU45RC. They go in URLs instead of database ids, which are
sequential and reveal how many conversations exist.
"""

import secrets
import string

ALPHABET = string.digits + string.ascii_uppercase
RANDOM_LENGTH = 10
PREFIXES = {"channel": "C", "dm": "D"}
LENGTH = 1 + RANDOM_LENGTH


def new_conversation_id(kind: str) -> str:
    # 36**10 ≈ 3.7e15 combinations. The unique constraint on Conversation.public_id is the backstop.
    return PREFIXES[kind] + "".join(secrets.choice(ALPHABET) for _ in range(RANDOM_LENGTH))


class ConversationIdConverter:
    """URL converter `<cid:conversation_id>`. Matches IDs only, so it can't swallow paths like `channels/`."""

    regex = f"[{''.join(PREFIXES.values())}][0-9A-Z]{{{RANDOM_LENGTH}}}"

    def to_python(self, value: str) -> str:
        return value

    def to_url(self, value: str) -> str:
        return value
