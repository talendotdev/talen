"""
Slack-style public IDs, used in URLs instead of database ids (which are sequential and reveal
how many rows exist):

- Conversations: a type letter and 10 random characters, for example C0C1FUU45RC (channels)
  or D…  (DMs).
- Canvases and drawings: F and 10 random characters, like Slack's file IDs (F07ABC…).
- Messages: a timestamp, "1763800000.123456" (seconds and microseconds), unique within their
  conversation, like Slack's `ts`. URLs write it Slack's permalink way, without the dot:
  /<conversation>/p1763800000123456/.
"""

import secrets
import string
import threading
import time

ALPHABET = string.digits + string.ascii_uppercase
RANDOM_LENGTH = 10
PREFIXES = {"channel": "C", "dm": "D"}
FILE_PREFIX = "F"
LENGTH = 1 + RANDOM_LENGTH
TS_LENGTH = 17  # "1763800000.123456"


def random_part() -> str:
    # 36**10 ≈ 3.7e15 combinations. Unique constraints on the public_id fields are the backstop.
    return "".join(secrets.choice(ALPHABET) for _ in range(RANDOM_LENGTH))


def new_conversation_id(kind: str) -> str:
    return PREFIXES[kind] + random_part()


def new_file_id() -> str:
    return FILE_PREFIX + random_part()


_ts_lock = threading.Lock()
_last_ts = 0


def new_message_ts() -> str:
    """
    Now, as a message timestamp. Strictly increasing within the process, so two messages created
    in the same microsecond (bulk_create, a busy channel) still differ. The (conversation, ts)
    unique constraint covers other processes.
    """
    global _last_ts
    with _ts_lock:
        _last_ts = max(time.time_ns() // 1000, _last_ts + 1)
        micros = _last_ts
    return format_ts(micros)


def format_ts(micros: int) -> str:
    return f"{micros // 1_000_000}.{micros % 1_000_000:06d}"


class ConversationIdConverter:
    """URL converter `<cid:conversation_id>`. Matches IDs only, so it can't swallow paths like `channels/`."""

    regex = f"[{''.join(PREFIXES.values())}][0-9A-Z]{{{RANDOM_LENGTH}}}"

    def to_python(self, value: str) -> str:
        return value

    def to_url(self, value: str) -> str:
        return value


class FileIdConverter(ConversationIdConverter):
    """URL converter `<fid:doc_id>` for canvases and drawings."""

    regex = f"{FILE_PREFIX}[0-9A-Z]{{{RANDOM_LENGTH}}}"


class MessageTsConverter:
    """URL converter `p<ts:message_ts>`: 16 digits in the URL, "1763800000.123456" in the view."""

    regex = r"[0-9]{16}"

    def to_python(self, value: str) -> str:
        return f"{value[:10]}.{value[10:]}"

    def to_url(self, value: str) -> str:
        return value.replace(".", "")
