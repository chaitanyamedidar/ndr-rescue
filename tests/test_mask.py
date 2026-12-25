"""PII mask: known values and long digit runs never survive; unmask restores exactly."""
from __future__ import annotations

import re

import pytest

from app.engine.mask import mask, unmask
from app.engine.types import KnownPii

KNOWN = KnownPii(name="Asha Verma", phone="9812345678", address_line1="12, Lake View Road", pincode="560001")


@pytest.mark.parametrize("text", [
    "my number is 9812345678",
    "call me on +91 98123 45678 or 09812345678",
    "pincode 560001",
    "pin is 560 001",
    "new pin 411 021 and phone 9000011111",
    "I am Asha Verma, send to 12, Lake View Road",
    "asha here, address 12 lake view road 560001",
    "फ़ोन ९८१२३४५६७८ पिन ५६०००१",
    "order 123456789012",
])
def test_nothing_sensitive_survives_and_round_trips(text):
    masked, mapping = mask(text, KNOWN)
    assert not re.search(r"\d{5,}", masked)
    assert not re.search(r"\d{3} \d{3}", masked)
    low = masked.lower()
    for secret in ("9812345678", "560001", "asha", "verma", "lake view"):
        assert secret not in low
    assert unmask(masked, mapping) == text


def test_tokens_used():
    masked, mapping = mask("Asha Verma 9812345678 lives at 12, Lake View Road 560001, alt 411021", KNOWN)
    assert masked == "<NAME> <PHONE> lives at <ADDR> <PIN>, alt <N1>"
    assert mapping == {"<NAME>": "Asha Verma", "<PHONE>": "9812345678", "<ADDR>": "12, Lake View Road",
                       "<PIN>": "560001", "<N1>": "411021"}


@pytest.mark.parametrize("text", ["2 din baad", "5 baje", "aaj shaam 5 baje", "27 tarikh ko", "Flat 302", ""])
def test_short_numbers_stay(text):
    masked, mapping = mask(text, KNOWN)
    assert masked == text and mapping == {}


def test_case_insensitive_and_repeated_values():
    text = "ASHA VERMA and asha verma, 560001 and 560001"
    masked, mapping = mask(text, KNOWN)
    assert "560001" not in masked and "asha" not in masked.lower()
    assert unmask(masked, mapping) == text


def test_no_known_values():
    masked, mapping = mask("pin 560038, phone 9876543210, 2 din baad", KnownPii())
    assert masked == "pin <N1>, phone <N2>, 2 din baad"
    assert unmask(masked, mapping) == "pin 560038, phone 9876543210, 2 din baad"


def test_text_that_already_holds_a_token_round_trips():
    text = "<N1> and 123456"
    masked, mapping = mask(text, KnownPii())
    assert "123456" not in masked
    assert unmask(masked, mapping) == text


def test_unmask_with_empty_mapping():
    assert unmask("kal subah", {}) == "kal subah"
