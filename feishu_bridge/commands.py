"""Parse commands only at the start, after an optional Feishu mention prefix."""

from __future__ import annotations

import re
from collections.abc import Iterable

RETRY_WORDS = {"重试", "/retry", "/重试"}


def strip_mention(content: str, tokens: Iterable[str] = ()) -> str:
    """Remove the leading bot mention(s).

    `tokens` are the bot's own mention renderings from the event (``@<name>``, ``@_user_N``). When they
    are known only they are stripped, so a leading mention of another user stays part of the message.
    Without them, fall back to Feishu placeholders or one rendered ``@name`` (optionally ``@name CLI``).
    """
    text = content.strip()
    known = sorted({token for token in tokens if token}, key=len, reverse=True)
    if known:
        stripped = True
        while stripped:
            stripped = False
            for token in known:
                if text.startswith(token):
                    text = text[len(token) :].lstrip()
                    stripped = True
                    break
        return text
    text = re.sub(r"^(?:@_user_\d+\s*)+", "", text)
    text = re.sub(r"^@[^\s]+(?:\s+CLI)?(?:\s+|$)", "", text)
    return text.strip()


def parse_command(text: str) -> tuple[str, str] | None:
    """Split already mention-stripped text into a lower-cased command name and its argument."""
    if not text.startswith("/"):
        return None
    parts = text.split(maxsplit=1)
    return parts[0].lower(), parts[1].strip() if len(parts) == 2 else ""


def is_retry_text(text: str) -> bool:
    return text.strip().lower() in RETRY_WORDS


def is_retry_command(content: str, tokens: Iterable[str] = ()) -> bool:
    return is_retry_text(strip_mention(content, tokens))


def extract_command(content: str, tokens: Iterable[str] = ()) -> tuple[str, str] | None:
    return parse_command(strip_mention(content, tokens))
