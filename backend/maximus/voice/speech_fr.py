"""What a FRENCH voice should READ where the screen shows DIGITS (ADR-190).

The sibling of ``speech_text.py``, and it wears the same law: the voice reads a
projection, the conversation keeps the original. This module turns written French
notation into the words a French speaker says — ``16h30`` becomes *seize heures
trente*, ``14/07/2026`` becomes *quatorze juillet deux mille vingt-six*, ``19,99 €``
becomes *dix-neuf euros quatre-vingt-dix-neuf centimes* — and nothing else. It runs
only when the pipeline's language gate says the conversation is French, on text
``speech_text`` has already reduced to prose, one whole answer at a time, before any
synthesiser sees it.

Three laws hold it in shape:

* **Protect first.** A URL, an email, an IP address, a file name, a Windows path or a
  version number is masked with a private placeholder before any digit rule runs and
  restored byte-identical at the end. A synthesiser that used to read ``3.5.1`` its own
  way still reads it its own way; this layer's opinion is never added to an identifier.
  (Identifiers the model put in code spans never reach here at all — ``speech_text``
  drops code before this layer is ever asked.)
* **Idempotence.** The rules write words and never digits, so feeding the output back
  produces the same output — a sentence can never be normalized twice into nonsense.
* **The letter-adjacency law.** A digit glued to a letter (``16x9``, ``24h``, ``1080p``,
  an invalid ``25h99``) is left exactly as written: the number words are for numbers the
  text presents as numbers, and Piper's own frontend still reads the rest.

No config, no I/O, no state — the gate that decides *whether* this runs lives in
``pipeline.py``, next to the language it reads. The baseline the person supplied spelled
its numbers with ``num2words``; that dependency is not this project's to take (it drags
``docutils`` into the core for number words), so the French number system is spelled
here directly — up to 999 999 999 999, and the tricky bands (soixante-dix,
quatre-vingts' plural, invariable *mille*, the *et un* numbers) are pinned in
``tests/test_speech_fr.py`` the way everything else in this house is.
"""

import calendar
import re
from collections.abc import Callable

__all__ = ["french_speech"]

#: The spaces French text really uses. ``speech_text``'s own comment says the French
#: spacing before ``:`` ``!`` ``?`` is deliberate because a French voice reads it, and a
#: model writing French puts a no-break space before ``%`` and inside ``1 250``; every
#: pattern that expects a space accepts all four.
# The escapes are written out, not the characters: U+00A0 and U+202F are invisible
# in a diff, and a rule that lost one by eye would lose the `25 %` form without saying so.
_SP = " \t\u00a0\u202f"

_UNITS = (
    "zéro", "un", "deux", "trois", "quatre", "cinq", "six", "sept", "huit", "neuf",
    "dix", "onze", "douze", "treize", "quatorze", "quinze", "seize",
)
_TENS = {2: "vingt", 3: "trente", 4: "quarante", 5: "cinquante", 6: "soixante"}
_MONTHS = (
    "janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
    "septembre", "octobre", "novembre", "décembre",
)


def _below_100(n: int, final: bool = True) -> str:
    """One to ninety-nine. ``final`` says whether this chunk ends the whole number:
    *quatre-vingts* takes its plural s only when nothing follows it."""
    if n < 17:
        return _UNITS[n]
    if n < 20:
        return f"dix-{_UNITS[n - 10]}"
    if n < 70:
        t, u = divmod(n, 10)
        base = _TENS[t]
        if u == 0:
            return base
        if u == 1:
            return f"{base} et un"
        return f"{base}-{_UNITS[u]}"
    if n == 70:
        return "soixante-dix"
    if n == 71:
        return "soixante et onze"
    if n < 80:
        # 72—79 end on 12—19, and 17—19 are not single-unit words — the tail is itself
        # a number below 20, so it is spelled by the same function that says dix-sept.
        return f"soixante-{_below_100(n - 60)}"
    if n == 80:
        return "quatre-vingts" if final else "quatre-vingt"
    # 90—99 end on 10—19: quatre-vingt-dix, quatre-vingt-onze, quatre-vingt-dix-sept.
    return f"quatre-vingt-{_below_100(n - 80)}"


def _below_1000(n: int, final: bool = True) -> str:
    h, r = divmod(n, 100)
    if h == 0:
        return _below_100(n, final)
    head = "cent" if h == 1 else _UNITS[h] + (" cents" if r == 0 and final else " cent")
    return head if r == 0 else f"{head} {_below_100(r, final)}"


def _cardinal(n: int, final: bool = True) -> str:
    """0 to 999 999 999 999, as a French speaker says it. Years fall out of the same
    function the way they fall out of speech: 2026 → *deux mille vingt-six*, 1992 →
    *mille neuf cent quatre-vingt-douze* — *mille* is never pluralised, and *cent* and
    *vingt* take their plural s only when the number ends on them."""
    if n < 0:
        return f"moins {_cardinal(-n, final)}"
    if n >= 10**12:
        return _digits(str(n))
    for scale, singular, plural in (
        (10**9, "milliard", "milliards"),
        (10**6, "million", "millions"),
    ):
        if n >= scale:
            q, r = divmod(n, scale)
            lead = f"un {singular}" if q == 1 else f"{_cardinal(q)} {plural}"
            return lead if r == 0 else f"{lead} {_cardinal(r, final)}"
    if n >= 1000:
        q, r = divmod(n, 1000)
        lead = "mille" if q == 1 else f"{_cardinal(q, final=False)} mille"
        return lead if r == 0 else f"{lead} {_cardinal(r, final)}"
    return _below_1000(n, final)


def _digits(number: str) -> str:
    """Digit by digit, for the digit strings that are not numbers: a phone pair, a
    decimal's fractional part, a leading-zero code."""
    return " ".join(_UNITS[int(c)] for c in number if c.isdigit())


def _ordinal(n: int) -> str:
    if n == 1:
        return "premier"
    words = _cardinal(n)
    if words.endswith("neuf"):
        return f"{words[:-4]}neuvième"
    if words.endswith("e"):
        return f"{words[:-1]}ième"
    return f"{words}ième"


def _decimal(int_text: str, frac_text: str) -> str:
    """*virgule*, then the fractional digits spoken one by one — *deux virgule cinq
    zéro* for 2,50, the way the zeros a price carries are actually said."""
    return f"{_cardinal(int(int_text))} virgule {_digits(frac_text)}"


# --------------------------------------------------------------- the placeholder mechanism

_SENTINEL = "\x00"


def _letters(index: int) -> str:
    """a, b, … z, aa, ab, … A sentinel's body is letters and nothing else, so no rule
    that reads digits, hyphens or dots can ever hit one by accident."""
    out = ""
    n = index
    while True:
        out = chr(ord("a") + n % 26) + out
        n = n // 26 - 1
        if n < 0:
            return out


class _Protector:
    """Mask the identifiers, hand the digit rules the text around them, restore."""

    def __init__(self) -> None:
        self._spans: dict[str, str] = {}

    def mask(self, span: str) -> str:
        token = f"{_SENTINEL}{_letters(len(self._spans))}{_SENTINEL}"
        self._spans[token] = span
        return token

    def restore(self, text: str) -> str:
        for token, span in self._spans.items():
            text = text.replace(token, span)
        return text


# The protect patterns run first and in this order: a scheme URL before a mail address,
# an IPv4 before the generic dotted version (four groups of digits would otherwise read
# as a version), a Windows path before anything that reads its drive letter as a
# single-digit number. A bare domain is last and narrow on purpose: only a known TLD, so
# a French sentence ending ``.`` never looks like a host.
_PROTECT: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:https?://|www\.)\S+"),
    re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),
    re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])"),
    re.compile(r"(?<![\w:])(?:[0-9a-fA-F]{1,4}:){2,7}[0-9a-fA-F]{1,4}(?![\w:])"),
    re.compile(r"(?<!\w)[A-Za-z]:[\\/][^\s\"'<>]*"),
    # At least one letter in the first segment: without it `14/07/2026` reads as a path.
    re.compile(r"(?<!\w)[A-Za-z0-9_.-]*[A-Za-z][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_.-]+){2,}"),
    re.compile(
        r"\b[\w-]+\.(?:pdf|png|jpe?g|gif|svg|py|ps1|cmd|bat|exe|msi|dll|json|ya?ml|toml|md|html?"
        r"|css|js|tsx?|zip|tar|gz|onnx|wav|mp3|m4a|txt|csv|docx?|xlsx?|pptx?)\b"
    ),
    re.compile(r"\b[\w-]+\.(?:com|fr|org|net|io|dev|gov|edu)(?:/\S*)?\b"),
    re.compile(r"(?<!\w)v\d+(?:\.\d+)+(?:[-+][\w.]+)?"),
)

_VERSION = re.compile(r"(?<![\w.])(\d+(?:\.\d+){2,}(?:[-+][\w.]+)?)(?![\w.])")


def _is_count(token: str) -> bool:
    """`1.234.567` is the French thousands notation; `2.0.1` and `1.2.3` are versions.
    The tell is the groups: a leading group of one to three digits, then groups of
    exactly three, none of them leading a zero."""
    core = re.split(r"[-+]", token, maxsplit=1)[0].split(".")
    return len(core) >= 3 and len(core[0]) <= 3 and all(
        len(part) == 3 and not part.startswith("0") for part in core[1:]
    )


def _mask_identifiers(text: str, protector: _Protector) -> str:
    for pattern in _PROTECT:
        text = pattern.sub(lambda m: protector.mask(m.group(0)), text)
    return _VERSION.sub(
        lambda m: m.group(1) if _is_count(m.group(1)) else protector.mask(m.group(1)), text
    )


# ---------------------------------------------------------------------------- the rules

# Times: `16h30`, `16 h 30`, `9h`, `16:30`. A second pair after the minutes
# (`12:34:56`, a timestamp the voice should not prose-ify) blocks the match at both
# ends, and an out-of-range hour leaves its text standing: `25h99` stays `25h99`, and
# the letter-adjacency law in the digit rules below keeps the digits inside it glued.
_H = re.compile(rf"(?<!\w)(\d{{1,2}})[{_SP}]*[h:](?:[{_SP}]*(\d{{1,2}}))?(?![{_SP}]*[\d:])")
# Dates: `14/07/2026` (day/month/year, the French order) and `2026-11-14` (the ISO form
# an answer copies out of a file). Both validate against the real calendar, including
# February: `31/02/2025` gets no month name.
_DATE = re.compile(r"(?<!\d)(\d{1,2})/(\d{1,2})/(\d{2,4})(?!\d)")
_ISO = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
_AMOUNT = rf"\d{{1,3}}(?:[{_SP}.]\d{{3}})*(?:,\d{{1,2}})?"
_MONEY = re.compile(rf"(?<![\d.,])({_AMOUNT})[{_SP}]*(€|\$|£)")
_PERCENT = re.compile(rf"(?<![\d.,])({_AMOUNT})[{_SP}]*%")
_TEMP = re.compile(rf"(?<![\w.])(-?)({_AMOUNT})[{_SP}]*(°C|°F)")
# Units, longest alternative first so `km/h` and `mm` win over `km` and `m`; the number
# pattern carries the French groupings so `1.234 km/h` is read as one quantity.
_UNIT_WORDS: dict[str, tuple[str, str]] = {
    "km/h": ("kilomètre par heure", "kilomètres par heure"),
    "km": ("kilomètre", "kilomètres"),
    "cm": ("centimètre", "centimètres"),
    "mm": ("millimètre", "millimètres"),
    "mg": ("milligramme", "milligrammes"),
    "kg": ("kilogramme", "kilogrammes"),
    "m²": ("mètre carré", "mètres carrés"),
    "m³": ("mètre cube", "mètres cubes"),
    "min": ("minute", "minutes"),
    "To": ("téraoctet", "téraoctets"),
    "Go": ("gigaoctet", "gigaoctets"),
    "GB": ("gigaoctet", "gigaoctets"),
    "Mo": ("mégaoctet", "mégaoctets"),
    "MB": ("mégaoctet", "mégaoctets"),
    "Ko": ("kilo-octet", "kilo-octets"),
    "kB": ("kilo-octet", "kilo-octets"),
    "m": ("mètre", "mètres"),
    "g": ("gramme", "grammes"),
    "l": ("litre", "litres"),
}
_UNIT = re.compile(
    rf"(?<![\w.,])({_AMOUNT})[{_SP}]*({'|'.join(re.escape(unit) for unit in _UNIT_WORDS)})"
    r"(?![\w'²³])"
)
# Phone: `+33` then nine digits, or a leading `01`—`09` then eight more, each digit
# optionally separated — the forms French answers write numbers in.
_PHONE = re.compile(rf"(?<![\w.])(\+33|0[1-9])((?:[{_SP}.\-]?\d){{8,9}})(?![\w\d])")
_ORDINAL = re.compile(r"(?<!\w)(\d{1,3})\s*(ère|er|re|e)(?![\w])")
_ABBREV = re.compile(r"(?<!\w)(Mlle|Mme|M\.|Dr\.|Dr|Pr\.|Pr|etc\.)(?!\w)")
_ABBREV_WORDS = {
    "Mlle": "Mademoiselle",
    "Mme": "Madame",
    "M.": "Monsieur",
    "Dr.": "Docteur",
    "Dr": "Docteur",
    "Pr.": "Professeur",
    "Pr": "Professeur",
    "etc.": "et cetera",
}
_THOUSANDS = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d{3})+)(?![\w.])")
# The space-grouped form French money and counts use — `1 250`, `80 000`. Narrow on
# purpose: groups of exactly three, so a list of small numbers never groups.
_THOUSANDS_SP = re.compile(
    rf"(?<![\w])(\d{{1,3}}(?:[{_SP}]\d{{3}})+)(?![{_SP}]*\d{{3}})(?![\w.,])"
)
_DECIMAL = re.compile(r"(?<![\w.,])(\d+),(\d{1,2})(?![\d])")
# A comma after the number only blocks it when a digit follows (the decimal `19,99`);
# a list written `100, 101, 200` is every member read aloud.
_INTEGER = re.compile(r"(?<![\w.,])(\d{1,12})(?![\w.])(?!,\d)")


def _separators(text: str) -> str:
    return re.sub(rf"[{_SP}.]", "", text)


def _number_words(amount: str) -> str:
    """A number written with French separators (spaces/dots grouping thousands, a comma
    decimal), spoken: `1 250,50` → *mille deux cent cinquante virgule cinq zéro*."""
    int_part, comma, frac = amount.partition(",")
    words = _cardinal(int(_separators(int_part) or "0"))
    return words if not comma else f"{words} virgule {_digits(frac)}"


def _is_one(amount: str) -> bool:
    return _separators(amount) == "1" and "," not in amount


def _valid_day(day: int, month: int, year: int) -> bool:
    return 1 <= month <= 12 and 1 <= day <= calendar.monthrange(year, month)[1]


def _time(match: re.Match[str]) -> str:
    hh, mm = int(match.group(1)), match.group(2)
    if hh > 23 or (mm is not None and int(mm) > 59):
        return match.group(0)
    minutes = 0 if mm is None else int(mm)
    if hh == 0:
        return "minuit" if minutes == 0 else f"minuit {_cardinal(minutes)}"
    hours = f"{_cardinal(hh)} heures"
    return hours if minutes == 0 else f"{hours} {_cardinal(minutes)}"


def _date(match: re.Match[str]) -> str:
    day, month = int(match.group(1)), int(match.group(2))
    year = int(match.group(3))
    if not _valid_day(day, month, year if year >= 100 else year + 2000):
        return match.group(0)
    return f"{_cardinal(day)} {_MONTHS[month - 1]} {_cardinal(year)}"


def _iso(match: re.Match[str]) -> str:
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    if not _valid_day(day, month, year):
        return match.group(0)
    return f"{_cardinal(day)} {_MONTHS[month - 1]} {_cardinal(year)}"


def _money(match: re.Match[str]) -> str:
    amount, symbol = match.group(1), match.group(2)
    int_part, comma, frac = amount.partition(",")
    value = int(_separators(int_part) or "0")
    singular, plural = {
        "€": ("euro", "euros"),
        "$": ("dollar", "dollars"),
        "£": ("livre sterling", "livres sterling"),
    }[symbol]
    if symbol == "€" and comma and frac:
        cents = int(frac) * (10 if len(frac) == 1 else 1)
        if cents == 0:
            return f"{_cardinal(value)} {singular if value == 1 else plural}"
        tail = f"{_cardinal(cents)} {'centime' if cents == 1 else 'centimes'}"
        if value == 0:
            return tail
        euros = f"{_cardinal(value)} {singular if value == 1 else plural}"
        return f"{euros} {tail}"
    return f"{_number_words(amount)} {singular if _is_one(amount) else plural}"


def _percent(match: re.Match[str]) -> str:
    return f"{_number_words(match.group(1))} pour cent"


def _temperature(match: re.Match[str]) -> str:
    sign, value, unit = match.groups()
    word = "degrés Celsius" if unit == "°C" else "degrés Fahrenheit"
    return f"{'moins ' if sign else ''}{_number_words(value)} {word}"


def _unit(match: re.Match[str]) -> str:
    value, unit = match.group(1), match.group(2)
    singular, plural = _UNIT_WORDS[unit]
    return f"{_number_words(value)} {singular if _is_one(value) else plural}"


def _phone(match: re.Match[str]) -> str:
    # A French number is said in pairs: `06 12 34 56 78` is *zéro six / douze /
    # trente-quatre / cinquante-six / soixante-dix-huit*, and `+33` is spoken *zéro zéro*.
    prefix = match.group(1)
    digits = re.sub(rf"[{_SP}.\-]", "", match.group(2))
    tokens: list[str] = []
    if prefix == "+33":
        tokens.append("zéro zéro")
        tokens.append(_cardinal(int(digits[:1])))
        body = digits[1:]
    else:
        # The leading `06`/`01` is itself said as *zéro six* — a pair, digit by digit.
        tokens.append(_digits(prefix))
        body = digits
    for i in range(0, len(body), 2):
        pair = body[i : i + 2]
        if len(pair) == 1 or pair.startswith("0"):
            tokens.append(_digits(pair))
        else:
            tokens.append(_cardinal(int(pair)))
    return " ".join(tokens)


def _ordinal_rule(match: re.Match[str]) -> str:
    n = int(match.group(1))
    if n == 1:
        return "première" if match.group(2) in ("ère", "re") else "premier"
    return _ordinal(n)


def _integer(match: re.Match[str]) -> str:
    digits = match.group(1)
    if len(digits) > 1 and digits[0] == "0":
        return _digits(digits)  # a code, a reference, a padded number: read digit by digit
    return _cardinal(int(digits))


# Fixed order, and the order matters: protect, then the rules that consume a whole
# notation (times, dates, money, percent, temperature, units, phones — each grabs its
# own digits before anything can read them bare), then the rules that read the digits
# that remain (ordinals, abbreviations, thousands, decimals, integers), then cleanup.
# Every pattern is compiled once, here, at import — the per-sentence cost is running
# precompiled patterns and nothing more.
_RULES: tuple[tuple[re.Pattern[str], Callable[[re.Match[str]], str]], ...] = (
    (_H, _time),
    (_DATE, _date),
    (_ISO, _iso),
    (_MONEY, _money),
    (_PERCENT, _percent),
    (_TEMP, _temperature),
    (_UNIT, _unit),
    (_PHONE, _phone),
    (_ORDINAL, _ordinal_rule),
    (_ABBREV, lambda m: _ABBREV_WORDS[m.group(0)]),
    (_THOUSANDS, lambda m: _cardinal(int(m.group(1).replace(".", "")))),
    (_THOUSANDS_SP, lambda m: _cardinal(int(re.sub(rf"[{_SP}]", "", m.group(1))))),
    (_DECIMAL, lambda m: _decimal(m.group(1), m.group(2))),
    (_INTEGER, _integer),
)

_COLLAPSE = re.compile(rf"[{_SP}]+")
_LEFTOVER = re.compile(rf"{_SENTINEL}[a-z]+{_SENTINEL}")


def french_speech(text: str) -> str:
    """The text a French voice should read, from the text the screen shows. Pure:
    same in, same out, and the out fed back in answers the same again."""
    if not text.strip():
        return ""
    protector = _Protector()
    working = _mask_identifiers(text, protector)
    for pattern, rule in _RULES:
        working = pattern.sub(rule, working)
    out = protector.restore(working)
    # Defensive: a sentinel that never got its span back (it cannot happen — the map is
    # the only writer and the restore is unconditional) is stripped rather than spoken
    # as its letters.
    out = _LEFTOVER.sub("", out)
    return _COLLAPSE.sub(" ", out).strip()
