"""Text canonicalisation shared by the embedding cache, the seed and the retriever (CC7)."""

from __future__ import annotations

import unicodedata


def canonical_text(text: str) -> str:
    """Return the canonical form of a text: Unicode NFC, LF line endings, trimmed.

    Embedding cache keys hash this form, so every producer and consumer must call this one
    function. Lone CR line endings are converted too, after CRLF.
    """
    normalised = unicodedata.normalize("NFC", text)
    return normalised.replace("\r\n", "\n").replace("\r", "\n").strip()
