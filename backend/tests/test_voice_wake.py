"""Which words arm the microphone and which ones close it, tested as a decision.

Nothing here opens a microphone, spawns a host or waits on a timer. The matcher is a pure
function of "what the recogniser wrote" and "which half of the exchange we are in", and every
surprising thing the recogniser can do — drop an accent, hear "maximeus", put the name in the
middle of a sentence, add a comma where nobody paused — is a row in this file rather than a
story told after the fact.

The two rules these tests hold apart are the ones ADR-048 argues for: the wake word has to come
*first* in its utterance, and the stop phrase may come *last*. A sentence that merely contains
the name is a sentence.
"""

from __future__ import annotations

import pytest

from maximus.config import VoiceConfig
from maximus.voice.wake import WakeMatcher, normalise

#: The phrases the shipped configuration ships with, spelled the way ``config.py`` spells them.
#: A test that invented its own phrase would be testing a configuration nobody runs.
WAKE = VoiceConfig().wake_words
SLEEP = VoiceConfig().sleep_words


def matcher(
    *, wake_words: tuple[str, ...] = WAKE, sleep_words: tuple[str, ...] = SLEEP
) -> WakeMatcher:
    return WakeMatcher(wake_words=wake_words, sleep_words=sleep_words)


# --------------------------------------------------------------------------- the shipped phrases


def test_the_default_phrases_are_the_ones_that_were_asked_for() -> None:
    """One wake word, and the stop phrase in both languages.

    Both languages sit in one list on purpose: the recogniser answers in whichever language it
    guessed, and a stop phrase that only exists in the configured language stops working the
    moment it guesses wrong. This pin reads the shipped default and says what the default is;
    a person who says another phrase writes it in the panel, and the other pins in this file
    drive the matcher through written lists of their own.
    """
    assert WAKE == ("maximus",)
    assert SLEEP == ("merci maximus", "thank you maximus")
    assert matcher().wake_phrases() == ("maximus",)
    assert matcher().sleep_phrases() == ("merci maximus", "thank you maximus")


# ---------------------------------------------------------------------------- standby: waking


@pytest.mark.parametrize(
    "heard",
    [
        "maximus",
        "Maximus",
        "Maximus",
        "Maximus.",
        "Maximus !",
        "«maximus»",
        " Maximus ",
    ],
)
def test_the_name_alone_wakes_however_it_is_written_or_punctuated(heard: str) -> None:
    """Case, surrounding punctuation and spacing are not part of the word.

    The recogniser decides whether to capitalise a name and whether to end an utterance with a
    period, and neither of those is a thing the person at the microphone controls.
    """
    match = matcher().match(heard, armed=False)
    assert match.kind == "wake"
    assert match.command == "", "the whole utterance was the name, so there is nothing to run"
    assert match.phrase == "maximus", "quoted back as the configuration spells it"


def test_the_name_at_the_front_of_a_breath_wakes_and_keeps_the_request() -> None:
    """"maximus allume la lumière" is one invocation, not two utterances.

    The command is sliced out of the *surface* text, which is why the accents survive. Slicing
    the normalised form instead would hand the model "allume la lumiere" — a different sentence
    in the only language this machine is configured to speak.
    """
    match = matcher().match("Maximus allume la lumière.", armed=False)
    assert match.kind == "wake"
    assert match.command == "allume la lumière"
    assert "lumière" in match.command


def test_punctuation_at_the_cut_is_trimmed_and_punctuation_inside_is_kept() -> None:
    """The recogniser writes the pause after the name as punctuation, and both ends get trimmed.

    Handing the model a command that starts with "," or with a stray "!" is noise it has to work
    around, and a sentence-final "." is the recogniser's guess about intonation rather than
    something the person said. What sits *between* the words of the request is the person's own
    sentence and stays put.
    """
    match = matcher().match("Maximus, éteins la télé.", armed=False)
    assert match.kind == "wake"
    assert match.command == "éteins la télé"
    kept = matcher().match("Maximus allume la télé, puis éteins-la.", armed=False)
    assert kept.command == "allume la télé, puis éteins-la"


def test_a_sentence_that_merely_contains_the_name_does_not_wake() -> None:
    """The asymmetry, in the direction that costs a conversation.

    "va chez maximus" is somebody talking about a shop. Treating it as an invocation is the
    failure mode of a wake word that matches anywhere in the utterance, and it is the one this
    rule exists to prevent: standby is the state where nobody has asked for anything yet.
    """
    assert matcher().match("va chez maximus", armed=False).kind == "none"
    assert matcher().match("j'ai appelé maximus hier", armed=False).kind == "none"


def test_a_two_word_wake_phrase_has_to_arrive_first_too() -> None:
    """The leading rule is about the phrase, not about one word.

    A machine configured with a two-word wake phrase gets the same rule: the phrase at the front
    arms and hands over the rest, and the phrase in the middle of a sentence is a sentence.
    """
    m = matcher(wake_words=("bonjour maximus",))
    front = m.match("bonjour maximus ouvre le volet", armed=False)
    assert front.kind == "wake"
    assert front.command == "ouvre le volet"
    assert m.match("je ai dit bonjour maximus", armed=False).kind == "none"


# ----------------------------------------------------------------------- armed: going back to sleep


@pytest.mark.parametrize(
    "heard", ["merci maximus", "Merci Maximus !", "thank you maximus", "MERCI Maximus"]
)
def test_the_stop_phrase_sleeps_in_either_language(heard: str) -> None:
    match = matcher().match(heard, armed=True)
    assert match.kind == "sleep"
    assert match.command == ""


def test_a_command_in_front_of_the_thanks_still_runs() -> None:
    """The person thanks the assistant at the *end* of the exchange.

    "allume la lumière merci maximus" closes the conversation and still has a request in it, so
    the head is handed over and the tail is what sleeps. This is why the stop phrase is matched
    at the end rather than anywhere: the cheaper direction to be wrong in is a microphone that
    stays open one utterance longer.
    """
    match = matcher().match("allume la lumière merci maximus.", armed=True)
    assert match.kind == "sleep"
    assert match.command == "allume la lumière"
    assert match.phrase == "merci maximus"


def test_the_stop_phrase_at_the_front_of_a_breath_is_a_request_not_a_stop() -> None:
    """The other half of the asymmetry, written down rather than left to inference.

    "merci maximus allume la lumière" while armed is somebody being polite before a request. It
    is neither a stop nor a wake, so the pipeline submits the whole utterance.
    """
    assert matcher().match("merci maximus allume la lumière", armed=True).kind == "none"


def test_the_stop_phrase_does_not_sleep_a_microphone_that_is_not_armed() -> None:
    """Standby ignores the stop phrase: there is nothing to stop.

    Somebody saying "merci" to the room before they have ever said the name must not flip the
    state, and must not be treated as a wake either.
    """
    assert matcher().match("merci maximus", armed=False).kind == "none"


# ----------------------------------------------------------------------- armed: inside the exchange


def test_the_name_again_while_armed_is_a_refresh_not_a_request() -> None:
    """The bare name in an open exchange is somebody re-asserting that they are talking.

    Submitting it would spend a turn on a word the model can only answer with a question. The
    pipeline reads this kind as "push the deadline out"; the matcher's job is to tell it apart
    from a request.
    """
    match = matcher().match("Maximus.", armed=True)
    assert match.kind == "wake"
    assert match.command == ""


def test_an_ordinary_request_while_armed_is_a_request() -> None:
    match = matcher().match("et la température dehors", armed=True)
    assert match.kind == "none"
    assert match.near == ""


def test_the_name_in_the_middle_of_a_request_while_armed_is_still_a_request() -> None:
    """Once the exchange is open, the name is a word inside a sentence.

    "maximus encore" is not a refresh — only the bare name is — so the whole utterance goes to
    the model. Narrow on purpose: a matcher that stripped the name wherever it sat would rewrite
    requests the person actually said.
    """
    assert matcher().match("maximus encore", armed=True).kind == "none"


# ---------------------------------------------------------------------------- near misses


def test_a_word_one_letter_from_the_name_is_reported_and_does_not_wake() -> None:
    """The failure a person experiences as "the wake word never works".

    The word here is not invented: on 2026-10-24 the recogniser this build uses was read back over
    its own output for the new name and wrote "Maximeus" for "Maximus" (Whisper `tiny`, a sentence
    spoken by this machine's own French voice). The fix is to add the alias the person is actually
    getting — which they cannot do without being told what arrived. Guessing on their behalf would
    let a word one letter from the name start a conversation in a room where someone else is
    talking.
    """
    match = matcher().match("maximeus allume la lumière", armed=False)
    assert match.kind == "none", "a near miss never arms"
    assert "maximeus" in match.near
    assert "maximus" in match.near


def test_a_word_two_letters_from_the_name_is_not_even_reported() -> None:
    """The near-miss line is a diagnostic, not a second matcher.

    "garcon" is not a mis-heard name, and a log that fills up with words that happen to rhyme
    with the wake word stops being the thing that explains a silent microphone.
    """
    assert matcher().match("garcon", armed=False).near == ""


def test_a_near_miss_is_only_measured_against_single_word_phrases() -> None:
    """One edit from a two-word phrase is not one edit from a word.

    Comparing a whole utterance against a phrase of several words would report a near miss for
    almost any sentence, which is the opposite of a diagnostic.
    """
    m = matcher(wake_words=("bonjour maximus",))
    assert m.match("bonjour maximum", armed=False).near == ""


# ---------------------------------------------------------------------------- configuration shapes


def test_blank_and_repeated_phrases_are_dropped_and_the_first_spelling_wins() -> None:
    """An empty phrase would match every utterance.

    A list that matches everything is a microphone that never sleeps, so blanks are dropped
    before anything is compared. Repeats are dropped because the log and the chip would print
    the same phrase twice, and the spelling kept is the one the person wrote.
    """
    m = matcher(wake_words=("", "  ", "Maximus", "maximus", "J.A.R.V.I.S."), sleep_words=())
    assert m.wake_phrases() == ("Maximus", "J.A.R.V.I.S.")
    assert m.sleep_phrases() == ()


def test_no_wake_phrase_means_nothing_ever_wakes() -> None:
    """The switch is off in the pipeline, but a phrase list that is empty must not wake either.

    Both halves have to hold: a configuration that says "wake word on" with no words in it is a
    misconfiguration, and the safe reading of a misconfiguration is a microphone that answers
    nothing rather than one that answers everything.
    """
    m = matcher(wake_words=(), sleep_words=())
    assert m.match("maximus", armed=False).kind == "none"
    assert m.match("merci maximus", armed=True).kind == "none"


def test_a_phrase_typed_with_an_apostrophe_matches_the_same_apostrophe() -> None:
    """The word splitter is the same on both sides of the comparison.

    ``aujourd'hui`` splits into two words in the configuration and into two words in the
    transcript, so a phrase typed with an apostrophe still matches. It would stop matching the
    moment one side were tokenised differently from the other.
    """
    m = matcher(wake_words=("aujourd'hui maximus",))
    assert m.match("Aujourd'hui maximus ouvre la fenêtre", armed=False).kind == "wake"


def test_an_utterance_with_no_words_in_it_is_not_a_wake() -> None:
    """A recogniser that answers "..." or "!" produced no words, and no words wake nothing."""
    for heard in ("", "...", "!", "   ", "42"):
        assert matcher().match(heard, armed=False).kind == "none"


# ---------------------------------------------------------------------------- the words themselves


def test_normalise_drops_accents_and_case_and_keeps_word_order() -> None:
    """What the matcher compares, spelled out so a log line can quote it.

    When the wake word does not wake anything, the useful question is which words the recogniser
    thought it heard — which is why this is a function a log can call rather than a private one.
    """
    assert normalise("Allume la Lumière, j'ai dit NOËL") == "allume la lumiere j ai dit noel"
    assert normalise("J.A.R.V.I.S.") == "j a r v i s"


def test_the_same_word_written_two_ways_compares_equal() -> None:
    """Accents are stripped by decomposition, not by a table of letters somebody typed.

    ``É`` in the configuration and ``é`` in the transcript are the same word, and so is a
    combining-accent form the recogniser may hand back.
    """
    m = matcher(wake_words=("Ouvre La Fenêtre",))
    assert m.match("ouvre la fenêtre", armed=False).kind == "wake"
    assert m.match("ouvre la fenetre", armed=False).kind == "wake"
    assert m.match("ouvre la fen\xe9tre", armed=False).kind == "wake"
