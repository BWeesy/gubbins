# SPDX-License-Identifier: MIT
"""Text normalisation, shared by parsing and the strategy layer."""

from __future__ import annotations

import re

_WHITESPACE = re.compile(r"\s+")


def normalise(text: str) -> str:
    """Collapse whitespace and upper-case, for stable matching and dedup. Bank
    descriptions pad with runs of spaces, so this must flatten them or the same
    payee compares differently across rows."""
    return _WHITESPACE.sub(" ", text).strip().upper()


def normalise_match(text: str) -> str:
    """Normalise a rule's match text the way descriptions are normalised --
    whitespace runs collapsed to one space, upper-cased -- but WITHOUT trimming
    the ends. A leading or trailing space is part of what the rule means:
    ``"ESSO "`` matches ``ESSO TOWNHOUSE`` but not ``PROCESSOR``. Callers reject
    text that is empty or only whitespace."""
    return _WHITESPACE.sub(" ", str(text)).upper()
