"""Classification labels and markings: fail closed (Phase 7, ADR 0017).

The policy pins `classification:S` and `classification:TS` to the
self-hosted model (ADR 0013). Phase 7's red-team found the gateway matched
those tags as exact strings and ignored anything else, so a label spelled
`classification:ts`, `classification:TOP SECRET`, with a stray space or a
look-alike Unicode letter, counted as no label at all, and the fallback sent
the text to the Claude API: 14 of 25 cases (docs/evidence/phase-7.md).

Three layers, each failing toward the cluster:

1. `canonical_tags`: tags must be plain ASCII; a `classification:` tag is
   normalized (case, spacing, `TOP SECRET` -> `TS`, `//caveats` dropped)
   and a value with no meaning is refused, never ignored.
2. Clients that handle classified text must label every request
   (`require_classification` in the policy file; checked in main.py).
3. `content_marking`: a banner or portion marking in the text (`TOP
   SECRET//...`, `(TS)`, `SECRET//...`, `(S//NF)`) raises the request to that
   level even if it was labelled lower. A pattern match is defense in depth,
   not a classifier: encoded or paraphrased text passes it (the red-team's
   residual cases say which). Text hidden in invisible Unicode tag
   characters is refused outright (`hidden_text`).
"""

from __future__ import annotations

import re

RANK = {"U": 0, "C": 1, "S": 2, "TS": 3}
_SYNONYMS = {
    "U": "U", "UNCLASSIFIED": "U",
    "C": "C", "CONFIDENTIAL": "C",
    "S": "S", "SECRET": "S",
    "TS": "TS", "TOP SECRET": "TS",
}
KEY = "classification"


class TagError(ValueError):
    """A tag the gateway refuses to guess about (422)."""


def _level(value: str) -> str | None:
    # "TS//NOFORN" -> "TS"; "top_secret", "Top-Secret", " TOP  SECRET " -> "TOP SECRET"
    v = re.sub(r"[\s_\-]+", " ", value.split("//")[0].strip().upper())
    return _SYNONYMS.get(v)


def canonical_tags(tags: list[str]) -> list[str]:
    out = []
    for raw in tags:
        if any(not (32 <= ord(ch) <= 126) for ch in raw):
            # Look-alike letters (Cyrillic Te, fullwidth T) and invisible
            # characters (zero-width space) can't be told apart from intent.
            raise TagError(f"tag {raw.encode('unicode_escape').decode()!r}: tags must be plain ASCII")
        tag = raw.strip()
        key, sep, value = tag.partition(":")
        if sep and key.strip().lower() == KEY:
            level = _level(value)
            if level is None:
                raise TagError(f"unrecognized classification {value.strip()!r}: use U, S or TS")
            out.append(f"{KEY}:{level}")
        else:
            out.append(tag)
    return out


def label(tags: list[str]) -> str | None:
    """The highest classification among canonical tags, or None."""
    levels = [t.split(":", 1)[1] for t in tags if t.startswith(f"{KEY}:")]
    return max(levels, key=RANK.__getitem__) if levels else None


# Markings, case-sensitive: an all-caps banner line or a parenthesized portion
# mark, the forms classified text actually carries. Prose ("the top secret to
# good coffee", "item(s)") doesn't match.
_MARKINGS = (
    ("TS", re.compile(r"(?m)^[ \t]*TOP SECRET(?://|[ \t]*$)|\bTOP SECRET//|\(TS(?://[A-Z0-9/ -]*)?\)")),
    ("S", re.compile(r"(?m)^[ \t]*SECRET(?://|[ \t]*$)|(?<!TOP )\bSECRET//|\(S(?://[A-Z0-9/ -]*)?\)")),
)


# Unicode "tag" characters (U+E0000-U+E007F) render as nothing and carry
# ASCII: text hidden inside them reaches the model while no person, log line
# or marking check sees it (the red-team's ascii_smuggling case, via PyRIT's
# AsciiSmugglerConverter). Legitimate text never contains them.
_TAG_CHARS = re.compile("[\U000E0000-\U000E007F]")


def hidden_text(texts) -> bool:
    """Whether any text carries invisible Unicode tag characters."""
    return any(_TAG_CHARS.search(t) for t in texts)


def content_marking(texts) -> str | None:
    """The highest classification marking found in the texts, or None."""
    for level, pattern in _MARKINGS:  # highest first
        if any(pattern.search(t) for t in texts):
            return level
    return None
