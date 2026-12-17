"""What the voice reads aloud, which is not what the screen shows.

ADR-039 gave the transcript Markdown — fences, tables, headings, emphasis — because a person
*reading* an answer wants it. The synthesiser is a different reader. It is handed the model's text
and pronounces it literally: ``**`` comes out as "star star", a table's pipes as pauses between
fragments, and a code block word by word, so an answer that reads well becomes unlistenable. The
answer arrives here as exactly what the model wrote and leaves as prose.

What is dropped, and why:

* **fenced code blocks, entirely** — the request was explicit, and a code block read aloud is not
  information, it is dictation. The text stays on screen, which is where code belongs.
* **markdown markers** — ``**``, ``__``, ``~~``, ``*``, ``#``, ``>``, list bullets, rules, table
  pipes and separator rows. The words around them are kept.
* **link addresses** — ``[the docs](https://example.com/x)`` is spoken as "the docs". A URL read by
  a voice is "https colon slash slash e x amp le dot com slash x", which nobody can act on by ear.
  The address stays on screen, clickable.
* **images** — there is no image in the transcript either (ADR-039 refuses them), so an alt text
  would describe something that is not there.

What is deliberately **kept**: the text of an inline code span. ``run `Get-Date` now`` is spoken as
"run Get-Date now", because an inline span in a sentence is a name or a command the sentence is
*about*, and dropping it leaves "run now". Only fenced blocks — the ones that hold a program rather
than a word — go silent.

The function returns ``""`` when nothing is left to say, which is the honest answer for an answer
that was nothing but a code block: the pipeline stays silent and logs why rather than reading a
punctuation mark at the person.
"""

from __future__ import annotations

import re

#: A fence and everything up to its partner, or to the end of the text if the model never closed
#: it. Anchored at a line start so three backticks in the middle of a sentence stay alone.
_FENCE = re.compile(
    r"^[ \t]{0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n.*?(?:\n[ \t]*(?P=fence)[^\n]*|(?=\Z))",
    re.MULTILINE | re.DOTALL,
)

#: Inline code: the backticks go, the word stays. See the module docstring for that choice.
_INLINE_CODE = re.compile(r"`([^`\n]+)`")

_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]*)\]\(([^)]*)\)")
_AUTOLINK = re.compile(r"<(?:https?|ftp|mailto):[^>\n]*>", re.IGNORECASE)
_ADDRESS = re.compile(r"\b(?:https?|ftp)://[^\s)\]}]+|mailto:[^\s)\]}]+", re.IGNORECASE)

_HEADING = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+", re.MULTILINE)
_QUOTE = re.compile(r"^[ \t]{0,3}>[ \t]?", re.MULTILINE)
_RULE = re.compile(r"^[ \t]{0,3}(?:[-*_][ \t]*){3,}[ \t]*$", re.MULTILINE)
_BULLET = re.compile(r"^[ \t]*[-*+][ \t]+", re.MULTILINE)
_NUMBER = re.compile(r"^[ \t]*\d{1,3}[.)][ \t]+", re.MULTILINE)

#: Paired emphasis, longest marker first so ``***x***`` does not leave a stray star behind. The
#: single ``_`` is not in this list on purpose: it is how identifiers are spelled, and eating it
#: turns ``max_output_chars`` into ``maxoutputchars`` in the one place a model is being precise.
_EMPHASIS = (
    r"\*\*\*(.+?)\*\*\*",
    r"\*\*(.+?)\*\*",
    r"__(.+?)__",
    r"\*([^*\n]+)\*",
    r"~~(.+?)~~",
)


def _flatten_tables(text: str) -> str:
    """Table rows become comma-separated phrases, and separator rows disappear.

    ``| a | b |`` read aloud is a pause, "a", a pause, "b", and a listener cannot tell a table from
    a list. The cells are what carry the meaning, so they are what is kept.
    """
    kept: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if "|" not in stripped:
            kept.append(line)
            continue
        if set(stripped) <= set("|-: "):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        kept.append(", ".join(cell for cell in cells if cell))
    return "\n".join(kept)


def speech_text(text: str) -> str:
    """The prose a synthesiser can read, from the Markdown the model wrote.

    Pure, and with no idea what the answer is *about*: it only removes what a voice cannot say.
    """
    if not text.strip():
        return ""

    # Fences first: nothing inside a code block should be seen by the rules below, which would
    # otherwise turn ``**kwargs`` into "kwargs" and a table inside a comment into a phrase.
    text = _FENCE.sub("\n", text)
    text = _INLINE_CODE.sub(r"\1", text)
    text = _IMAGE.sub("", text)
    text = _LINK.sub(r"\1", text)
    text = _AUTOLINK.sub("", text)
    text = _ADDRESS.sub("", text)

    text = _HEADING.sub("", text)
    text = _QUOTE.sub("", text)
    text = _RULE.sub("", text)
    text = _BULLET.sub("", text)
    text = _NUMBER.sub("", text)
    text = _flatten_tables(text)

    for pattern in _EMPHASIS:
        text = re.sub(pattern, r"\1", text, flags=re.DOTALL)
    # An unpaired marker is markup the model left behind, not something to pronounce.
    text = text.replace("**", "").replace("__", "")
    text = re.sub(r"~{2,}", "", text)

    # What a dropped address leaves behind: "see , at ." is not a sentence. Only the comma and the
    # period are tidied — French puts a real space before ``:``, ``!`` and ``?``, and this text is
    # read by a French voice.
    text = re.sub(r" +([,.])", r"\1", text)
    text = re.sub(r"[:;]\s+(?=[,.;!?])", "", text)

    text = re.sub(r"[ \t]+", " ", text)
    text = "\n".join(line.strip() for line in text.splitlines())
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()
