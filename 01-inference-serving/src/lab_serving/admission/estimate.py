"""Cheap token counts for admission, computed without a tokenizer.

Admission runs before the request reaches the engine, so it can't afford to run
the model's tokenizer on every prompt. It estimates instead, and charges the
request for its whole possible output up front.
"""

from lab_serving.backends.base import GenerateRequest

BYTES_PER_TOKEN = 4


def estimate_prompt_tokens(text: str) -> int:
    """Approximate the token count of text as ceil(UTF-8 bytes / 4).

    This is an approximation, not a tokenizer count. It counts encoded bytes, not
    characters, so multi-byte text (CJK, emoji) is charged more per character,
    as byte-level BPE tokenizers do.
    """
    return -(-len(text.encode()) // BYTES_PER_TOKEN)


def estimate_tokens(request: GenerateRequest) -> int:
    """Estimated prompt tokens plus max_tokens: the most a request can occupy."""
    return estimate_prompt_tokens(request.prompt) + request.max_tokens
