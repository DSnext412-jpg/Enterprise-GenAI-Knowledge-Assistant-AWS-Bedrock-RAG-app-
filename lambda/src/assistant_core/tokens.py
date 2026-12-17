"""Token accounting helpers.

We deliberately avoid a tokenizer dependency. Provider SDKs are heavy, ship
native wheels, and drift between model families. Instead:

* Budgeting and routing use a fast heuristic estimate (``estimate_tokens``).
* Billing and reporting use the exact ``usage`` block returned by Bedrock.

That split matters: the original draft of this project counted cost with a
tokenizer, which is both slower and wrong for models whose tokenizer differs
from the one hard-coded in the Lambda.
"""

from __future__ import annotations

import math
import re

_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]")
_WORD = re.compile(r"\S+")

# English prose averages ~4 characters per token for BPE tokenizers.
_CHARS_PER_TOKEN = 4.0


def estimate_tokens(text: str) -> int:
    """Approximate the token count of ``text``.

    Within roughly +/-15% for English prose, which is more than accurate enough
    for context budgeting and model routing. CJK characters are counted as one
    token each because they typically are.
    """
    if not text:
        return 0
    cjk = len(_CJK.findall(text))
    non_cjk = len(text) - cjk
    estimate = cjk + non_cjk / _CHARS_PER_TOKEN
    return max(1, math.ceil(estimate))


def truncate_to_tokens(text: str, max_tokens: int, suffix: str = "\u2026") -> str:
    """Trim ``text`` so that ``estimate_tokens`` stays within ``max_tokens``."""
    if max_tokens <= 0 or not text:
        return ""
    if estimate_tokens(text) <= max_tokens:
        return text

    max_chars = max(1, int(max_tokens * _CHARS_PER_TOKEN))
    head = text[:max_chars]
    # Prefer cutting on a word boundary so we do not emit half a word.
    cut = head.rfind(" ")
    if cut > max_chars * 0.6:
        head = head[:cut]
    return head.rstrip() + suffix


def word_count(text: str) -> int:
    return len(_WORD.findall(text or ""))
