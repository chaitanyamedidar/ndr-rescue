"""Language detection: script decides, Latin splits on a Hinglish word list, neutral text is sticky."""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

import pytest

from app.engine.language import detect_language

SAMPLES = Path(__file__).resolve().parents[1] / "pack" / "sample_conversations.jsonl"
LANGS = ("en", "hinglish", "hi", "ta")


@pytest.mark.parametrize("text, expected", [
    ("Please deliver tomorrow morning", "en"),
    ("kal subah bhej do", "hinglish"),
    ("Address galat hai", "hinglish"),
    ("कल सुबह भेज दीजिए", "hi"),
    ("நாளை காலை வாருங்கள்", "ta"),
    ("Flat 3, Lake Road, City Mall के पास, 560001", "hi"),        # one Devanagari word decides
    ("Flat 3, Lake Road, City Mall அருகில், 600017", "ta"),
])
def test_detect_from_scratch(text, expected):
    assert detect_language(text, None) == expected
    for current in LANGS:
        assert detect_language(text, current) == expected


@pytest.mark.parametrize("text", ["ok", "OK", "yes", "Yes", "STOP", "stop", "560038", "560 038", "",
                                  "५६००३८", "Flat 3, Lake Road, near City Mall, 560001", "no", "Sorry"])
def test_neutral_text_keeps_the_current_language(text):
    for current in LANGS:
        assert detect_language(text, current) == current


@pytest.mark.parametrize("text, expected", [
    # Mixed scripts: one Tamil or Devanagari letter decides, whatever else is in the message.
    ("kal नहीं, परसों morning में भेजो", "hi"),
    ("naalaiku மதியம் 2 மணிக்கு வாங்க", "ta"),
    ("UPI से पैसे दे सकता हूँ क्या?", "hi"),
    ("GPay பண்ணலாமா?", "ta"),
    ("புது அட்ரஸ் Flat 5, Lakshmi Flats, LB Road, 600 020", "ta"),
    ("ok kal subah, धन्यवाद", "hi"),
    ("Please send it tomorrow morning, நன்றி", "ta"),
    ("STOP करो", "hi"),
    ("கோவில் के पास", "ta"),                             # both scripts: Tamil is checked first
])
def test_mixed_scripts(text, expected):
    for current in (None, *LANGS):
        assert detect_language(text, current) == expected


@pytest.mark.parametrize("text", ["thoda discount milega", "sham ko", "kuch kam kar do", "teen din baad",
                                  "ab zaroorat nahi hai", "naya address likho"])
def test_colloquial_hinglish(text):
    assert detect_language(text, None) == "hinglish"
    assert detect_language(text, "en") == "hinglish"


def test_neutral_text_with_nothing_known_is_english():
    assert detect_language("STOP", None) == "en"
    assert detect_language("560038", None) == "en"


def test_switching():
    assert detect_language("I will not be at home, please come tomorrow", "hi") == "en"
    assert detect_language("theek hai", "en") == "hinglish"
    assert detect_language("ठीक है", "en") == "hi"
    assert detect_language("சரி", "hinglish") == "ta"


def test_samples_first_turn(capsys):
    if not SAMPLES.exists():
        pytest.skip("pack/sample_conversations.jsonl is absent")
    rows = [json.loads(line) for line in SAMPLES.read_text(encoding="utf-8").splitlines() if line.strip()]

    cold: dict[str, list[int]] = defaultdict(lambda: [0, 0])     # current=None
    neutral_ids: list[str] = []
    failures: list[str] = []
    for row in rows:
        if not row["customer_turns"]:
            continue
        text, gold = row["customer_turns"][0], row["language"]

        # 1. With the conversation's language as `current` (how the engine calls it).
        if detect_language(text, gold) != gold:
            failures.append(f"{row['conversation_id']} sticky: got {detect_language(text, gold)}, gold {gold}")

        # 2. Cold, and from every wrong starting language. A bare STOP carries no language.
        if text.strip().lower() == "stop":
            neutral_ids.append(row["conversation_id"])
            for current in LANGS:
                if detect_language(text, current) != current:
                    failures.append(f"{row['conversation_id']} STOP changed {current}")
            continue
        got = detect_language(text, None)
        cold[gold][1] += 1
        cold[gold][0] += got == gold
        if got != gold:
            failures.append(f"{row['conversation_id']} cold: got {got}, gold {gold}")
        for current in LANGS:
            if detect_language(text, current) != gold:
                failures.append(f"{row['conversation_id']} from {current}: got "
                                f"{detect_language(text, current)}, gold {gold}")

    with capsys.disabled():
        print("\nlanguage on first turns, current=None (bare STOP excluded: "
              f"{len(neutral_ids)} turns, checked sticky instead)")
        for name, (ok, n) in sorted(cold.items()):
            print(f"  {name:<9} {ok}/{n}")
        for line in failures:
            print("  FAIL", line)
    assert not failures
