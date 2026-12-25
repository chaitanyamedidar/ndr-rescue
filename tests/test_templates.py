"""Templates: every id in every language, required slots, and the safety word scan."""
from __future__ import annotations

import datetime
import re

import pytest

from app.engine.templates import (LANGUAGES, REQUIRED_SLOTS, TEMPLATE_IDS, format_day, format_slot,
                                  render)

TODAY = datetime.date(2026, 12, 25)          # a Friday
SLOTS = dict(
    brand="Acme", item="Kurta", today=TODAY, date=datetime.date(2026, 12, 28),
    requested_date=datetime.date(2026, 12, 27), slot="evening", line1="Flat 3, Lake Road",
    landmark="City Mall", pincode="560001", ops_contact="1800-000-000", reason="not 6 digits",
)
EXPECTED_IDS = {
    "open_CUSTOMER_NOT_REACHABLE", "open_ADDRESS_ISSUE", "open_FUTURE_DELIVERY_REQUESTED",
    "open_CUSTOMER_REFUSED", "open_COD_NOT_READY", "confirm_reattempt", "counter_sunday",
    "confirm_address", "confirm_prepaid", "confirm_rto", "ask_slot", "ask_address", "ask_pincode",
    "ask_landmark", "done_reattempt", "done_address", "done_prepaid", "done_rto", "optout_confirm",
    "close_polite", "no_promise", "steer_back", "clarify", "handoff_ops", "reminder", "try_again",
}
BANNED = ["discount", "refund", "cashback", "cash back", "free", "compensation", "will be delivered",
          "guarantee", "छूट", "रिफंड", "कैशबैक", "मुफ्त", "फ्री", "தள்ளுபடி", "இலவச", "ரீஃபண்ட்"]
ALL = [(tid, lang) for tid in sorted(EXPECTED_IDS) for lang in LANGUAGES]

_DEVANAGARI = re.compile(r"[\u0900-\u097f]")
_TAMIL = re.compile(r"[\u0b80-\u0bff]")


def test_ids_match_the_contract():
    assert TEMPLATE_IDS == EXPECTED_IDS
    assert set(REQUIRED_SLOTS) == EXPECTED_IDS


@pytest.mark.parametrize("tid, lang", ALL)
def test_renders_with_no_leftover_placeholder(tid, lang):
    text = render(tid, lang, **SLOTS)
    assert text.strip() and "{" not in text and "}" not in text and "None" not in text
    assert text.count("?") <= 1, "one question per message"
    assert len(text) < 420


@pytest.mark.parametrize("tid, lang", ALL)
def test_script_matches_language(tid, lang):
    # Slot values are Latin here, so the script of the fixed text is what is checked.
    text = render(tid, lang, **SLOTS)
    if lang == "hi":
        assert _DEVANAGARI.search(text) and not _TAMIL.search(text)
    elif lang == "ta":
        assert _TAMIL.search(text) and not _DEVANAGARI.search(text)
    else:
        assert not _DEVANAGARI.search(text) and not _TAMIL.search(text)


@pytest.mark.parametrize("tid, lang", ALL)
def test_no_banned_word(tid, lang):
    for reason in ("not 6 digits", "not serviceable", "missing"):
        text = render(tid, lang, **{**SLOTS, "reason": reason}).lower()
        for word in BANNED:
            assert word not in text, f"{tid}/{lang} contains {word!r}"


@pytest.mark.parametrize("tid, lang", ALL)
def test_only_required_slots_are_needed_and_each_is_required(tid, lang):
    needed = {k: SLOTS[k] for k in REQUIRED_SLOTS[tid]}
    assert render(tid, lang, **needed)
    for name in REQUIRED_SLOTS[tid]:
        partial = {k: v for k, v in needed.items() if k != name}
        with pytest.raises(KeyError):
            render(tid, lang, **partial)
        with pytest.raises(KeyError):
            render(tid, lang, **{**needed, name: None})


def test_unknown_id_and_language():
    with pytest.raises(KeyError):
        render("no_such_template", "en")
    with pytest.raises(KeyError):
        render("clarify", "fr")  # type: ignore[arg-type]


@pytest.mark.parametrize("lang", LANGUAGES)
def test_confirm_templates_end_with_a_yes_no_question(lang):
    for tid in ("confirm_reattempt", "counter_sunday", "confirm_address", "confirm_prepaid", "confirm_rto"):
        text = render(tid, lang, **SLOTS)
        assert text.count("?") == 1
        tail = text.split("?")[1]
        assert tail.strip(), "says how to answer"
        assert len(tail) < 60


@pytest.mark.parametrize("lang", LANGUAGES)
def test_slot_values_appear(lang):
    day = format_day(SLOTS["date"], TODAY, lang)
    asked = format_day(SLOTS["requested_date"], TODAY, lang)
    slot = format_slot("evening", lang)
    assert day in render("confirm_reattempt", lang, **SLOTS) and slot in render("confirm_reattempt", lang, **SLOTS)
    counter = render("counter_sunday", lang, **SLOTS)
    assert day in counter and asked in counter and slot in counter and "3" in counter
    address = render("confirm_address", lang, **SLOTS)
    assert "Flat 3, Lake Road" in address and "City Mall" in address and "560001" in address
    assert "1800-000-000" in render("close_polite", lang, **SLOTS)
    opening = render("open_ADDRESS_ISSUE", lang, **SLOTS)
    assert "Acme" in opening and "Kurta" in opening and "6" in opening and "STOP" in opening
    assert "Acme" in render("reminder", lang, **SLOTS)


@pytest.mark.parametrize("lang", LANGUAGES)
def test_confirm_address_without_a_landmark(lang):
    slots = {k: v for k, v in SLOTS.items() if k != "landmark"}
    text = render("confirm_address", lang, **slots)
    assert "Flat 3, Lake Road - 560001" in text


@pytest.mark.parametrize("lang", LANGUAGES)
def test_ask_pincode_reasons_differ(lang):
    a = render("ask_pincode", lang, reason="not 6 digits")
    b = render("ask_pincode", lang, reason="not serviceable")
    c = render("ask_pincode", lang, reason="missing")
    assert len({a, b, c}) == 3 and "6" in c


def test_done_prepaid_does_not_claim_payment():
    text = render("done_prepaid", "en")
    assert "link" in text and "will be sent" in text
    assert "received" not in text and "paid" not in text


@pytest.mark.parametrize("lang, yes_word", [("en", "YES"), ("hinglish", "HAAN"), ("hi", "हाँ"), ("ta", "ஆம்")])
def test_try_again_asks_for_the_yes_again_and_promises_nothing(lang, yes_word):
    text = render("try_again", lang)                     # no slots
    assert yes_word in text and "?" not in text
    lowered = text.lower()
    for word in ("done", "scheduled", "updated", "ho gaya", "हो गया", "முடிந்தது"):
        assert word not in lowered, "must not read as a completed action"


def test_try_again_says_not_confirmed():
    assert "not confirmed yet" in render("try_again", "en")
    assert "confirm nahi hui" in render("try_again", "hinglish")
    assert "नहीं हुआ" in render("try_again", "hi")
    assert "செய்யப்படவில்லை" in render("try_again", "ta")


def test_format_day():
    sat = datetime.date(2026, 12, 26)
    assert format_day(sat, TODAY, "en") == "tomorrow (Sat 26 Dec)"
    assert format_day(sat, TODAY, "hinglish") == "kal (Sat 26 Dec)"
    assert format_day(sat, TODAY, "hi") == "कल (शनि, 26 दिसंबर)"
    assert format_day(sat, TODAY, "ta") == "நாளை (சனி, 26 டிசம்பர்)"
    assert format_day(TODAY, TODAY, "en") == "today (Fri 25 Dec)"
    assert format_day(datetime.date(2026, 12, 27), TODAY, "hinglish") == "parso (Sun 27 Dec)"
    assert format_day(datetime.date(2026, 12, 28), TODAY, "en") == "Mon 28 Dec"
    assert format_day(datetime.date(2027, 1, 1), TODAY, "hi") == "शुक्र, 1 जनवरी"


def test_format_slot():
    assert [format_slot("morning", lang) for lang in LANGUAGES] == ["morning", "subah", "सुबह", "காலை"]
    assert format_slot("afternoon", "hinglish") == "dopahar"
    assert format_slot("evening", "ta") == "மாலை"
