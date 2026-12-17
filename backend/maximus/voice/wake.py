"""Which words arm the microphone, and which ones put it back to sleep.

Kept apart from the pipeline because it is the only part of the wake word that is a *decision*
rather than a state machine, and a decision this small should be testable against every shape a
recogniser can produce without opening a microphone, spawning a host or waiting on a clock.

What it is not: an acoustic wake-word engine. There is no such thing in this build, and nothing
here pretends to spot a voiceprint in a stream of samples. The recogniser has already turned the
audio into text by the time this module is asked, which means two things a reader should hold at
once — the check is exact and explainable, and it costs one recogniser pass per utterance the
room produces, because a word cannot be matched before it has been heard.

Matching is done on *words*, not on the raw string, and the surface form of the utterance is kept
so that a command handed to the model still has its accents. Normalising the whole transcript and
slicing that would send "allume la lumiere" to the model instead of "allume la lumière", which is
a different sentence in the only language this machine is configured to speak.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

#: What the matcher decided about one utterance.
MatchKind = Literal["wake", "sleep", "none"]

#: A word is a run of letters. Digits and punctuation are not part of any phrase, and the
#: apostrophe in ``aujourd'hui`` splits the same way on both sides of the comparison, so a phrase
#: typed with an apostrophe still matches what the recogniser wrote with one.
_TOKEN = re.compile(r"[^\W\d_]+", re.UNICODE)

#: Punctuation trimmed off the ends of a remainder. Written as a character class of "not a word
#: character" rather than as a list of punctuation, because the recogniser's guesses about
#: intonation are not a fixed alphabet — "Maximus ! allume la lumière." leaves a stray "!" where the
#: command starts, and a transcript that opens with a quote mark leaves that. Accented letters are
#: word characters under UNICODE, so this never eats the start of a French word.
_EDGE = re.compile(r"^[\W_]+|[\W_]+$", re.UNICODE)


def _normalise_word(word: str) -> str:
    """One word, lowercased and with its accents taken out.

    Decomposed first (NFD) and then stripped of combining marks, because that is the form where
    ``é`` is ``e`` plus a mark: dropping the marks is one filter rather than a table of accented
    letters, and it covers the ones nobody typed into the config file.
    """
    decomposed = unicodedata.normalize("NFD", word.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def normalise(text: str) -> str:
    """The words of an utterance, accent-free and lowercase, in order.

    This is what the matcher compares, and it is worth a log line rather than being kept private:
    when the wake word does not wake anything, the useful question is which words the recogniser
    thought it heard.
    """
    return " ".join(_normalise_word(surface) for surface, _, _ in _scan(text))


def _scan(text: str) -> list[tuple[str, int, int]]:
    """The words of an utterance with the offsets they sit at, so the original can be sliced."""
    return [(found.group(), found.start(), found.end()) for found in _TOKEN.finditer(text)]


def _one_edit_apart(a: str, b: str) -> bool:
    """Are these two words the same word with one letter added, removed or changed?

    Used for a log line and for nothing else — it never wakes anything. A recogniser that hears
    "maximeus" for "maximus" is the failure a person experiences as "the wake word never works", and
    the fix is to add the alias they are actually getting, which they cannot do without being told
    what arrived. Guessing on their behalf would let a word one letter from the wake word start a
    conversation in a room where someone else is talking.

    Measured on 2026-10-24, reading this build's own recogniser back over audio spoken by this
    machine's own French voice: Whisper `tiny` wrote "Maximeus" — one edit, so this line fires —
    while `base` wrote "Maximose" and "maximo" for the same two sentences, which are two edits away
    and produce nothing. The diagnostic is therefore a floor rather than a net: it catches the
    closest mis-hearing and stays silent for the rest, and a person whose microphone never answers
    has to be told that by the transcript, not by this line.

    Substitution is its own branch rather than a suffix comparison. The first version of this
    function tried to cover all three edits with one suffix test and answered "no" for
    ``maximum``/``maximus`` — the exact case the function exists for — because a substitution leaves
    both words the same length with the tails still offset by one.
    """
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a  # `a` is the shorter of the two
    if len(a) == len(b):
        # Same length: one edit means exactly one position differs. Zero means the same word,
        # which is not a near miss, and two is a different word.
        return sum(1 for x, y in zip(a, b, strict=True) if x != y) == 1
    # One letter apart in length: from the first difference on, the shorter word has to be the
    # rest of the longer one. The difference may sit at either end.
    index = 0
    while index < len(a) and a[index] == b[index]:
        index += 1
    return a[index:] == b[index + 1 :]  # fmt: skip


@dataclass(frozen=True)
class Match:
    """One utterance, decided.

    ``command`` is the *surface* text of the utterance with the matched phrase cut out, not a
    normalised remainder — it is what gets handed to the model, and it keeps its accents and its
    capitalisation. Punctuation at the cut is trimmed from both ends (see ``_EDGE``); punctuation
    *inside* the request is kept, because that is the person's sentence. It is empty when the
    whole utterance was the phrase.

    ``phrase`` is the configured phrase that answered, spelled the way the configuration spells
    it, so the log and the chip can quote the person's own words rather than a normalised echo.

    ``near`` is set when a word sat one edit away from a wake phrase and was not treated as one.
    """

    kind: MatchKind
    command: str = ""
    phrase: str = ""
    near: str = ""


@dataclass(frozen=True)
class _Phrase:
    """One configured phrase: the words as written, and the words as compared."""

    written: str
    words: tuple[str, ...]


class WakeMatcher:
    """Given what the recogniser heard, say whether it was the wake word or the stop phrase.

    Two rules, and the asymmetry between them is the whole design:

    * **The wake word comes first in its utterance** ("maximus", or "maximus allume la lumière").
      A room sentence that merely contains the name — "va chez maximus" — is a sentence, not an
      invocation. Standby is the state where the microphone is open and nobody has asked for
      anything yet, so the cost of getting it wrong is a conversation started by accident.
    * **The stop phrase may come last** ("merci maximus", or "allume la lumière merci maximus").
      The person thanks the assistant at the end of the exchange, and the command in front of the
      thanks is still a command that has to run. Here the cost of getting it wrong is a microphone
      that stays open one utterance longer, which is the cheaper direction to be wrong in.
    """

    def __init__(self, *, wake_words: Sequence[str], sleep_words: Sequence[str]) -> None:
        # Blank and duplicate entries are dropped rather than kept: an empty phrase would match
        # every utterance, and a list that matches everything is a microphone that never sleeps.
        self.wake: tuple[_Phrase, ...] = _phrases(wake_words)
        self.sleep: tuple[_Phrase, ...] = _phrases(sleep_words)

    def wake_phrases(self) -> tuple[str, ...]:
        """The wake phrases as the person wrote them — what a chip has to print."""
        return tuple(p.written for p in self.wake)

    def sleep_phrases(self) -> tuple[str, ...]:
        return tuple(p.written for p in self.sleep)

    def match(self, text: str, *, armed: bool) -> Match:
        """Decide one utterance.

        ``armed`` says which half of the exchange this utterance sits in, because the same words
        mean different things on either side: while the microphone is armed, the wake word is not
        an invocation, it is a word inside a request.
        """
        spans = _scan(text)
        if not spans:
            return Match("none")
        said = tuple(_normalise_word(surface) for surface, _, _ in spans)

        if not armed:
            for phrase in self.wake:
                if said == phrase.words:
                    return Match("wake", phrase=phrase.written)
                if len(said) > len(phrase.words) and said[: len(phrase.words)] == phrase.words:
                    rest = _EDGE.sub("", text[spans[len(phrase.words) - 1][2] :])
                    return Match("wake", command=rest, phrase=phrase.written)
            return Match("none", near=self._near(said))

        for phrase in self.sleep:
            if said == phrase.words:
                return Match("sleep", phrase=phrase.written)
            tail = phrase.words
            if len(said) > len(tail) and said[-len(tail) :] == tail:  # fmt: skip
                head = _EDGE.sub("", text[: spans[-len(tail)][1]])
                return Match("sleep", command=head, phrase=phrase.written)
        # A bare wake word while already armed is not a request. The pipeline treats it as a
        # refresh rather than submitting the name to the model as a question.
        for phrase in self.wake:
            if said == phrase.words:
                return Match("wake", phrase=phrase.written)
        return Match("none", near=self._near(said))

    def _near(self, said: tuple[str, ...]) -> str:
        """The first word that sat one edit from a single-word wake phrase, or an empty string."""
        for word in said:
            for phrase in self.wake:
                if len(phrase.words) != 1:
                    continue
                target = phrase.words[0]
                if len(target) >= 4 and _one_edit_apart(word, target):
                    return f"{word!r} is one letter from {phrase.written!r}"
        return ""


def _phrases(values: Sequence[str]) -> tuple[_Phrase, ...]:
    """Configure a list of phrases, dropping blanks and repeats, keeping the first spelling."""
    seen: dict[tuple[str, ...], _Phrase] = {}
    for written in values:
        words = tuple(_normalise_word(surface) for surface, _, _ in _scan(written))
        if words and words not in seen:
            seen[words] = _Phrase(written=written.strip(), words=words)
    return tuple(seen.values())
