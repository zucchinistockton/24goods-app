"""How much a short text says, for the minimum length of a reason (owner 2026-12-31).

One Chinese, Japanese or Korean character says about as much as two Latin letters, so it counts as
two. Counting characters asked support for 12 Chinese characters where 6 say the same. The console
uses the same ranges (``packages/shared/src/textWeight.ts``); a maximum still counts characters.
"""

from __future__ import annotations

import re

_WIDE = re.compile(
    "[\u1100-\u115f\u2e80-\ua4cf\uac00-\ud7a3\uf900-\ufaff\ufe30-\ufe6f\uff00-\uff60\uffe0-\uffe6"
    "\U00020000-\U0003ffff]"
)


def text_weight(text: str | None) -> int:
    s = (text or "").strip()
    return len(s) + len(_WIDE.findall(s))


def at_least(text: str, minimum: int) -> str:
    """The stripped text, or ``ValueError`` (a 422 in a request body) when it says too little."""
    s = text.strip()
    if text_weight(s) < minimum:
        raise ValueError(f"at least {minimum} characters (a Chinese character counts as two)")
    return s
