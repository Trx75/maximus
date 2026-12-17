"""The French voice layer: what a French voice should READ where the screen shows DIGITS.

ADR-190. The person's spec arrived with worked examples, and those examples are the
contract — every one of them is pinned here verbatim (`16h30` → seize heures trente,
`14/07/2026` → quatorze juillet deux mille vingt-six, and the rest). On top of the
person's examples sit the bands the French number system is actually tricky in: the
`et un` numbers, soixante-dix, quatre-vingts' plural, invariable `mille`, and the
protect law — a URL, an email, an IP or a version number reaches the voice exactly as
the screen shows it, because reading `https://example.com` as French prose is a worse
answer than reading it the way it was read before this layer existed.

The function under test is pure: text in, text out, no config and no I/O — the gate
that decides WHEN it runs lives in the pipeline and is pinned in `test_voice_pipeline.py`.
"""

from maximus.voice.speech_fr import french_speech

# ---------------------------------------------------------------- the person's own examples
# Every string here is the spec's, expected output included, verbatim from the prompt.


def test_the_hour_the_person_wrote_is_read_the_french_way() -> None:
    assert french_speech("16h30") == "seize heures trente"


def test_the_date_the_person_wrote_is_read_the_french_way() -> None:
    assert french_speech("le 14/07/2026") == "le quatorze juillet deux mille vingt-six"


def test_the_price_the_person_wrote_is_read_the_french_way() -> None:
    assert french_speech("19,99 €") == "dix-neuf euros quatre-vingt-dix-neuf centimes"


def test_the_percentage_the_person_wrote_is_read_the_french_way() -> None:
    assert french_speech("25 %") == "vingt-cinq pour cent"


def test_the_distance_the_person_wrote_is_read_the_french_way() -> None:
    assert french_speech("12 km") == "douze kilomètres"


def test_the_temperature_the_person_wrote_is_read_the_french_way() -> None:
    assert french_speech("35 °C") == "trente-cinq degrés Celsius"


# ------------------------------------------------------------------- the French number bands


def test_the_teens_and_the_et_un_band() -> None:
    assert french_speech("17 18 19") == "dix-sept dix-huit dix-neuf"
    assert french_speech("21 31 41 51 61") == (
        "vingt et un trente et un quarante et un cinquante et un soixante et un"
    )
    assert french_speech("22 30 62") == "vingt-deux trente soixante-deux"


def test_seventy_is_sixty_ten_and_the_et_onze_exception() -> None:
    assert french_speech("70 71 72 79") == (
        "soixante-dix soixante et onze soixante-douze soixante-dix-neuf"
    )


def test_eighty_takes_its_s_only_when_it_stands_last() -> None:
    assert french_speech("80") == "quatre-vingts"
    assert french_speech("81 89 90 91 97 99") == (
        "quatre-vingt-un quatre-vingt-neuf quatre-vingt-dix quatre-vingt-onze "
        "quatre-vingt-dix-sept quatre-vingt-dix-neuf"
    )
    # Before `mille` the s falls away; before the noun `millions` it stays.
    assert french_speech("80000") == "quatre-vingt mille"
    assert french_speech("80000000") == "quatre-vingts millions"


def test_hundreds_take_their_s_only_when_the_number_ends_with_them() -> None:
    # Commas, not bare spaces: `100 101 200` written with spaces IS one number in French
    # typography (the space-thousands law above), so a LIST wears its commas, like prose.
    assert french_speech("100, 101, 200, 201, 300 et 999") == (
        "cent, cent un, deux cents, deux cent un, trois cents et neuf cent quatre-vingt-dix-neuf"
    )
    assert french_speech("180, 181 et 190") == (
        "cent quatre-vingts, cent quatre-vingt-un et cent quatre-vingt-dix"
    )
    assert french_speech("200000") == "deux cent mille"


def test_mille_never_plurals_and_years_come_out_the_french_way() -> None:
    assert french_speech("1000 1001 2000") == "mille mille un deux mille"
    assert french_speech("2026") == "deux mille vingt-six"
    assert french_speech("en 1992") == "en mille neuf cent quatre-vingt-douze"


def test_the_million_scale() -> None:
    assert french_speech("1000000") == "un million"
    assert french_speech("2000000") == "deux millions"
    assert french_speech("1500000") == "un million cinq cent mille"
    assert french_speech("1234567") == (
        "un million deux cent trente-quatre mille cinq cent soixante-sept"
    )


def test_a_hyphenated_word_does_not_get_split_by_the_number_laws() -> None:
    # The French answer's own hyphens (the number words this layer itself writes, and
    # every word the model wrote) must survive the rules that key on hyphens.
    assert french_speech("quatre-vingt-dix-neuf") == "quatre-vingt-dix-neuf"
    assert french_speech("cinquante-six pompiers") == "cinquante-six pompiers"


# -------------------------------------------------------------------- times and calendars


def test_the_hour_forms_with_and_without_space_and_minutes() -> None:
    assert french_speech("à 9h et à 16 h") == "à neuf heures et à seize heures"
    assert french_speech("8h05") == "huit heures cinq"
    assert french_speech("16:30") == "seize heures trente"
    assert french_speech("à 16 h 30") == "à seize heures trente"


def test_midnight_says_minuit() -> None:
    assert french_speech("0h30") == "minuit trente"
    assert french_speech("0h00") == "minuit"


def test_an_invalid_time_is_left_as_written() -> None:
    spoken = french_speech("25h99")
    assert "heure" not in spoken


def test_the_slashed_date_and_the_iso_date_both_become_prose() -> None:
    assert french_speech("05/01/2024") == "cinq janvier deux mille vingt-quatre"
    assert french_speech("2026-11-14") == "quatorze novembre deux mille vingt-six"


def test_an_invalid_date_never_becomes_a_month_name() -> None:
    for raw in ("32/13/2026", "00/00/2026", "31/02/2025"):
        spoken = french_speech(raw)
        assert not any(
            month in spoken
            for month in (
                "janvier", "février", "mars", "avril", "mai", "juin", "juillet",
                "août", "septembre", "octobre", "novembre", "décembre",
            )
        ), f"{raw} became a date phrase: {spoken!r}"


# -------------------------------------------------------- money, percent, units, temperature


def test_the_price_forms() -> None:
    assert french_speech("1 €") == "un euro"
    assert french_speech("2€") == "deux euros"
    assert french_speech("19,05 €") == "dix-neuf euros cinq centimes"
    assert french_speech("1 250,50 €") == "mille deux cent cinquante euros cinquante centimes"
    assert french_speech("12 $") == "douze dollars"


def test_the_percent_forms_including_the_french_nbsp() -> None:
    assert french_speech("100%") == "cent pour cent"
    assert french_speech("2,5 %") == "deux virgule cinq pour cent"
    assert french_speech("25\u00a0%") == "vingt-cinq pour cent"  # the one French puts before %
    assert french_speech("25\u202f%") == "vingt-cinq pour cent"  # the thin one some models write


def test_the_unit_forms() -> None:
    assert french_speech("10 Go") == "dix gigaoctets"
    assert french_speech("500 Mo") == "cinq cents mégaoctets"
    assert french_speech("1,5 kg") == "un virgule cinq kilogrammes"
    assert french_speech("50 km/h") == "cinquante kilomètres par heure"
    assert french_speech("20 m²") == "vingt mètres carrés"
    assert french_speech("12km") == "douze kilomètres"  # the glued form a model really writes
    assert french_speech("5 min") == "cinq minutes"
    assert french_speech("1 km") == "un kilomètre"
    assert french_speech("2 m") == "deux mètres"


def test_the_temperature_forms_with_and_without_space_and_the_negative() -> None:
    assert french_speech("35°C") == "trente-cinq degrés Celsius"
    assert french_speech("-5 °C") == "moins cinq degrés Celsius"
    assert french_speech("68 °F") == "soixante-huit degrés Fahrenheit"


def test_the_decimal_says_virgule_and_reads_its_digits() -> None:
    assert french_speech("3,14") == "trois virgule un quatre"
    assert french_speech("2,50") == "deux virgule cinq zéro"


def test_the_french_thousands_point_and_the_dotted_versions_it_must_not_touch() -> None:
    assert french_speech("1.234") == "mille deux cent trente-quatre"
    assert french_speech("1.234.567") == (
        "un million deux cent trente-quatre mille cinq cent soixante-sept"
    )
    # A version number is not a French thousands-separated anything.
    assert french_speech("version 3.5.1") == "version 3.5.1"
    assert french_speech("2.0.1 sort demain") == "2.0.1 sort demain"


def test_the_space_separated_thousands_group_by_three() -> None:
    # The form a French answer writes money and counts in: groups of three, apart by a space
    # (a narrow pattern — a bare list of small numbers does not group).
    assert french_speech("80 000") == "quatre-vingt mille"
    assert french_speech("1 250 personnes") == "mille deux cent cinquante personnes"


# ------------------------------------------------------------------------- phone numbers


def test_a_french_phone_number_is_read_in_pairs_the_french_way() -> None:
    assert french_speech("06 12 34 56 78") == (
        "zéro six douze trente-quatre cinquante-six soixante-dix-huit"
    )
    assert french_speech("+33 1 23 45 67 89") == (
        "zéro zéro un vingt-trois quarante-cinq soixante-sept quatre-vingt-neuf"
    )


# ---------------------------------------------------------------------------- ordinals, words


def test_the_ordinals_the_baseline_named() -> None:
    assert french_speech("1er étage") == "premier étage"
    assert french_speech("1re fois") == "première fois"


def test_the_abbreviations_the_baseline_named() -> None:
    assert french_speech("M. Durand et Mme Dupont") == "Monsieur Durand et Madame Dupont"
    assert french_speech("le Dr Martin") == "le Docteur Martin"


# ----------------------------------------------------------------------- the protect law


def test_technical_identifiers_reach_the_voice_exactly_as_written() -> None:
    for raw in (
        "https://example.com/docs/api",
        "contact@exemple.fr",
        "192.168.1.10",
        "notes.pdf",
        "version 3.5.1",
    ):
        assert raw in french_speech(f"voir {raw} ici"), raw


def test_an_ip_address_is_not_read_as_french_thousands() -> None:
    spoken = french_speech("192.168.1.10")
    assert spoken == "192.168.1.10"


# ---------------------------------------------------------------------- idempotence and edges


CORPUS = [
    "Le train part à 16h30, le billet coûte 19,99 € (25 % de remise), soit 12 km et 35 °C.",
    "Réunion le 14/07/2026 à 9h, tel. 06 12 34 56 78.",
    "La version 3.5.1 corrige le bogue signalé sur https://example.com/bug?id=42.",
    "Il fait -5 °C, la vitesse est de 1.234 km/h sur 20 m², budget 1 250,50 €.",
    "Le 1er ministre a annoncé 70 mesures, 80 000 euros et 3,14 % de hausse.",
    "192.168.1.10 et contact@exemple.fr ne changent pas.",
    "2026-11-14 : 25 % de 12 km font 3 kilomètres.",
]


def test_normalizing_twice_changes_nothing_more_than_once() -> None:
    for raw in CORPUS:
        once = french_speech(raw)
        assert french_speech(once) == once, raw


def test_the_mixed_answer_comes_out_as_french_prose() -> None:
    spoken = french_speech(CORPUS[0])
    assert "seize heures trente" in spoken
    assert "dix-neuf euros quatre-vingt-dix-neuf centimes" in spoken
    assert "vingt-cinq pour cent" in spoken
    assert "douze kilomètres" in spoken
    assert "trente-cinq degrés Celsius" in spoken
    assert not any(c.isdigit() for c in spoken)


def test_empty_and_whitespace_only_text_answer_empty() -> None:
    assert french_speech("") == ""
    assert french_speech("   \n\t ") == ""


def test_text_without_digits_survives_untouched() -> None:
    raw = "Bonjour, comment allez-vous ? Voici le résultat :"
    assert french_speech(raw) == raw
