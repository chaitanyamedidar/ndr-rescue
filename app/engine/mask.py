"""PII mask applied before any text reaches the LLM or a log line.

mask()   replaces the known name, phone, address line and pincode, and every run of 5 or more
         digits (also runs split by single spaces, e.g. "560 038"), with tokens.
unmask() puts the originals back exactly.

Short numbers stay ("2 din baad", "5 baje") because the parser needs them.
"""
from __future__ import annotations

import re

from app.engine.types import KnownPii

_TOKEN = re.compile(r"<(?:NAME|PHONE|ADDR|PIN|N)(?:_?\d+)?>")
# Digit groups joined by single spaces or hyphens; masked when they hold 5 or more digits in total.
_DIGIT_RUN = re.compile(r"\d+(?:[ -]\d+)*")


def _digits(value: str) -> str:
    """ASCII digits of a value (Devanagari and Tamil digits are converted)."""
    return "".join(str(int(ch)) for ch in value if ch.isdigit())


def _digit_pattern(digits: str, sep: str) -> str:
    return sep.join(digits)


def _known_patterns(known: KnownPii) -> list[tuple[str, re.Pattern[str]]]:
    """(label, pattern) pairs, most specific first."""
    out: list[tuple[str, re.Pattern[str]]] = []

    if known.phone:
        d = _digits(known.phone)[-10:]
        if len(d) >= 7:
            body = _digit_pattern(d, r"[\s\-]?")
            out.append(("PHONE", re.compile(r"(?<!\d)(?:\+?91[\s\-]?|0)?" + body + r"(?!\d)")))

    if known.address_line1 and known.address_line1.strip():
        parts = [re.escape(p) for p in re.split(r"[\s,]+", known.address_line1.strip()) if p]
        if parts:
            out.append(("ADDR", re.compile(r"[\s,]+".join(parts), re.IGNORECASE)))

    if known.pincode:
        d = _digits(known.pincode)
        if d:
            out.append(("PIN", re.compile(r"(?<!\d)" + _digit_pattern(d, r"\s?") + r"(?!\d)")))

    if known.name and known.name.strip():
        words = [w for w in re.split(r"\s+", known.name.strip()) if w]
        full = r"\s+".join(re.escape(w) for w in words)
        out.append(("NAME", re.compile(r"(?<!\w)" + full + r"(?!\w)", re.IGNORECASE)))
        for w in words:
            if len(w) >= 3:  # single name parts; very short parts would hit ordinary words
                out.append(("NAME", re.compile(r"(?<!\w)" + re.escape(w) + r"(?!\w)", re.IGNORECASE)))
    return out


class _Tokens:
    """Hands out tokens; the same original text always gets the same token."""

    def __init__(self, taken: set[str]) -> None:
        self._taken = set(taken)
        self.mapping: dict[str, str] = {}
        self._by_original: dict[tuple[str, str], str] = {}
        self._count: dict[str, int] = {}

    def token_for(self, label: str, original: str) -> str:
        key = (label, original)
        if key in self._by_original:
            return self._by_original[key]
        while True:
            n = self._count.get(label, 0) + 1
            self._count[label] = n
            if label == "N":
                token = f"<N{n}>"
            else:
                token = f"<{label}>" if n == 1 else f"<{label}_{n}>"
            if token not in self._taken:
                break
        self._taken.add(token)
        self._by_original[key] = token
        self.mapping[token] = original
        return token


def mask(text: str, known: KnownPii) -> tuple[str, dict[str, str]]:
    """Return (masked text, token -> original)."""
    tokens = _Tokens(set(_TOKEN.findall(text)))

    # Pieces are (string, is_token). Tokens are never searched again.
    pieces: list[tuple[str, bool]] = [(text, False)]

    def apply(label: str, pattern: re.Pattern[str], keep) -> None:
        nonlocal pieces
        new: list[tuple[str, bool]] = []
        for chunk, is_token in pieces:
            if is_token:
                new.append((chunk, True))
                continue
            pos = 0
            for m in pattern.finditer(chunk):
                if m.end() == m.start() or not keep(m.group(0)):
                    continue
                if m.start() > pos:
                    new.append((chunk[pos:m.start()], False))
                new.append((tokens.token_for(label, m.group(0)), True))
                pos = m.end()
            if pos < len(chunk):
                new.append((chunk[pos:], False))
        pieces = new

    for label, pattern in _known_patterns(known):
        apply(label, pattern, lambda s: True)
    apply("N", _DIGIT_RUN, lambda s: sum(ch.isdigit() for ch in s) >= 5)

    return "".join(chunk for chunk, _ in pieces), tokens.mapping


def unmask(text: str, mapping: dict[str, str]) -> str:
    """Put the originals back. One pass, so a restored value is never replaced again."""
    if not mapping:
        return text
    pattern = re.compile("|".join(re.escape(t) for t in sorted(mapping, key=len, reverse=True)))
    return pattern.sub(lambda m: mapping[m.group(0)], text)
