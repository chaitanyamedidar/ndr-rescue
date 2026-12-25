"""Rule parser: hand-written cases plus a replay of the sample conversations against their gold.

Run with -s to see the replay accuracy table.
"""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Optional

import pytest

from app.engine.parser_rules import parse
from app.engine.types import ParseContext

SAMPLES = Path(__file__).resolve().parents[1] / "pack" / "sample_conversations.jsonl"


def ctx(expecting: Optional[str] = None, reason: str = "CUSTOMER_NOT_REACHABLE",
        status: str = "awaiting_reply") -> ParseContext:
    return ParseContext(reason_code=reason, status=status, expecting=expecting)


# --------------------------------------------------------------------------- days, slots, hours
@pytest.mark.parametrize("text, day_offset, slot", [
    ("please come tomorrow morning", 1, "morning"),
    ("day after tomorrow in the afternoon", 2, "afternoon"),
    ("today evening is fine", 0, "evening"),
    ("kal subah aa jana", 1, "morning"),
    ("parso dopahar ko", 2, "afternoon"),
    ("aaj shaam ko bhej do", 0, "evening"),
    ("कल सुबह आइए", 1, "morning"),
    ("परसों दोपहर को", 2, "afternoon"),
    ("आज शाम को", 0, "evening"),
    ("நாளை காலை வாங்க", 1, "morning"),
    ("நாளை மறுநாள் மதியம்", 2, "afternoon"),
    ("இன்று மாலை", 0, "evening"),
])
def test_day_and_slot_in_four_languages(text, day_offset, slot):
    r = parse(text, ctx("slot"))
    assert (r.intent, r.day_offset, r.slot, r.confident) == ("reattempt", day_offset, slot, True)


def test_kal_always_means_tomorrow():
    assert parse("kal aa jana", ctx("slot")).day_offset == 1
    assert parse("कल", ctx("slot")).day_offset == 1


def test_kal_in_a_remark_about_the_past_books_nothing():
    r = parse("kal phone band tha", ctx("slot"))
    assert (r.intent, r.confident, r.day_offset) == ("unclear", False, None)


def test_weekday_with_slot():
    r = parse("Monday ko subah", ctx("slot"))
    assert (r.intent, r.weekday, r.slot, r.day_offset, r.confident) == ("reattempt", 0, "morning", None, True)


@pytest.mark.parametrize("text, weekday", [
    ("sunday evening", 6), ("shanivar ko", 5), ("शुक्रवार को सुबह", 4), ("வியாழன் காலை", 3),
    ("புதன்கிழமை மாலை", 2), ("mangalwar dopahar", 1),
])
def test_weekday_names(text, weekday):
    r = parse(text, ctx("slot"))
    assert r.intent == "reattempt" and r.weekday == weekday


@pytest.mark.parametrize("text", ["27 tarikh ko shaam", "27th evening", "27 தேதி மாலை", "२७ तारीख को शाम"])
def test_day_of_month(text):
    r = parse(text, ctx("slot"))
    assert (r.intent, r.day_of_month, r.slot, r.confident) == ("reattempt", 27, "evening", True)
    assert r.day_offset is None and r.weekday is None


def test_hour_with_slot_is_24h():
    r = parse("aaj shaam 5 baje", ctx("slot"))
    assert (r.intent, r.day_offset, r.slot, r.hour, r.confident) == ("reattempt", 0, "evening", 17, True)
    r = parse("कल शाम 5 बजे", ctx("slot"))
    assert (r.day_offset, r.slot, r.hour) == (1, "evening", 17)


def test_hour_only_leaves_slot_empty_and_is_not_confident():
    r = parse("5 pm", ctx("slot"))
    assert (r.intent, r.hour, r.slot, r.confident) == ("reattempt", 17, None, False)
    r = parse("subah 9 baje", ctx("slot"))
    assert (r.hour, r.slot, r.confident) == (9, "morning", True)


def test_two_different_days_are_left_to_the_llm():
    r = parse("kal ya parso subah", ctx("slot"))
    assert r.intent == "reattempt" and r.day_offset is None and r.confident is False
    r = parse("monday or tuesday evening", ctx("slot"))
    assert r.intent == "reattempt" and r.weekday is None and r.confident is False


@pytest.mark.parametrize("text, day_offset, weekday", [
    ("kal nahi, parso subah", 2, None),
    ("kal नहीं, परसों morning में भेजो", 2, None),
    ("aaj nahi, kal subah aana", 1, None),
    ("not tomorrow, day after tomorrow morning", 2, None),
    ("आज नहीं, कल सुबह आइए", 1, None),
    ("நாளைக்கு வேண்டாம், நாளை மறுநாள் காலை வாங்க", 2, None),
    ("Monday nahi, Tuesday ko subah", None, 1),
    ("not on friday, saturday morning", None, 5),
])
def test_a_refused_day_is_dropped_and_the_other_is_used(text, day_offset, weekday):
    r = parse(text, ctx("slot"))
    assert (r.intent, r.day_offset, r.weekday, r.slot, r.confident) == (
        "reattempt", day_offset, weekday, "morning", True)


@pytest.mark.parametrize("text", ["kal nahi aa sakta", "not tomorrow please", "कल नहीं", "நாளைக்கு வேண்டாம்"])
def test_only_a_refused_day_books_nothing(text):
    r = parse(text, ctx("slot"))
    assert r.confident is False
    assert (r.day_offset, r.weekday, r.day_of_month) == (None, None, None)


@pytest.mark.parametrize("text", [
    "aaj mausam kitna kharab hai na yaar", "இன்னைக்கு ரொம்ப வெயில் இல்ல?", "aaj bahut garmi hai yaar",
    "I was not home today", "aaj koi nahi aaya", "today has been a long one", "आज बहुत ठंड है",
    "நாளைக்கு எனக்கு பரீட்சை இருக்கு",
])
def test_small_talk_with_a_day_word_is_not_a_booking(text):
    for expecting in ("slot", "choice", None):
        r = parse(text, ctx(expecting))
        assert r.intent in ("unclear", "off_topic"), text
        assert (r.day_offset, r.weekday, r.day_of_month, r.slot) == (None, None, None, None)
        if r.intent == "unclear":
            assert r.confident is False


@pytest.mark.parametrize("text, field, value", [
    ("kal", "day_offset", 1), ("tomorrow is fine", "day_offset", 1), ("parso ko", "day_offset", 2),
    ("saturday", "weekday", 5), ("नहीं, परसों", "day_offset", 2), ("நாளை மறுநாள்", "day_offset", 2),
    ("30 tarikh ko", "day_of_month", 30),
])
def test_a_bare_day_answers_the_slot_question(text, field, value):
    r = parse(text, ctx("slot"))
    assert (r.intent, r.confident, getattr(r, field)) == ("reattempt", True, value)
    # with nothing asked, the same words are not a request
    assert parse(text, ctx(None)).confident is False


def test_a_bare_day_at_a_choice_question_is_left_to_the_llm():
    r = parse("tomorrow", ctx("choice", "COD_NOT_READY"))
    assert (r.intent, r.day_offset, r.confident) == ("reattempt", 1, False)
    r = parse("kal bhej do", ctx("choice", "CUSTOMER_REFUSED"))
    assert (r.intent, r.day_offset, r.confident) == ("reattempt", 1, True)


def test_a_day_only_question_is_not_confident():
    assert parse("why did nobody come today?", ctx("slot")).confident is False
    assert parse("can you come tomorrow?", ctx("slot")).confident is False


def test_a_new_day_after_a_reattempt_proposal():
    c = ParseContext(reason_code="CUSTOMER_NOT_REACHABLE", status="awaiting_confirm",
                     expecting="confirm", open_action="reattempt")
    r = parse("no, saturday", c)
    assert (r.intent, r.weekday, r.confident) == ("reattempt", 5, True)


@pytest.mark.parametrize("text, offset", [
    ("teen din baad", 3), ("do din baad", 2), ("3 din baad", 3), ("three days later", 3),
    ("in 2 days", 2), ("दो दिन बाद", 2), ("மூன்று நாள் கழித்து", 3), ("char din ke baad aana", 4),
    ("after two days please", 2), ("ek din baad bhej do", 1), ("तीन दिन के बाद भेजिए", 3),
    ("ரெண்டு நாள் கழிச்சு வாங்க", 2), ("5 days from now", 5),
])
def test_number_word_offsets(text, offset):
    r = parse(text, ctx("slot"))
    assert (r.intent, r.day_offset, r.confident) == ("reattempt", offset, True)


@pytest.mark.parametrize("text", ["30ம் தேதி", "30 தேதி", "30 तारीख", "30 tarikh ko", "30ஆம் தேதி காலை",
                                  "30 तारीख को सुबह", "30 tareekh ko shaam"])
def test_tamil_and_hindi_date_forms(text):
    r = parse(text, ctx("slot"))
    assert (r.intent, r.day_of_month, r.day_offset, r.confident) == ("reattempt", 30, None, True)


@pytest.mark.parametrize("text, slot", [
    ("சாயங்காலம்", "evening"), ("சாயந்திரம் வாங்க", "evening"), ("காலைல", "morning"),
    ("மத்தியானம்", "afternoon"), ("sham", "evening"), ("shaam ko", "evening"), ("subha", "morning"),
    ("dopahar", "afternoon"), ("dopeher", "afternoon"), ("kal sham ko aana", "evening"),
    ("நாளைக்கு சாயங்காலம் அனுப்புங்க", "evening"), ("parso dopeher mein", "afternoon"),
])
def test_colloquial_slot_words(text, slot):
    r = parse(text, ctx("slot"))
    assert (r.intent, r.slot, r.confident) == ("reattempt", slot, True)


@pytest.mark.parametrize("text, offset", [
    ("day after tomorow afternoon", 2), ("day after tmrw evening", 2), ("naalaiku மதியம் வாங்க", 1),
    ("tommorow morning", 1), ("இன்னிக்கி சாயங்காலம்", 0),
])
def test_day_spelling_variants(text, offset):
    r = parse(text, ctx("slot"))
    assert (r.intent, r.day_offset, r.confident) == ("reattempt", offset, True)


def test_relative_days():
    r = parse("2 din baad subah", ctx("slot"))
    assert (r.day_offset, r.slot, r.confident) == (2, "morning", True)


# --------------------------------------------------------------------------- yes / no
def test_yes_with_new_details_is_not_a_confirm():
    r = parse("Yes but evening", ctx("confirm", status="awaiting_confirm"))
    assert (r.intent, r.slot, r.confident) == ("reattempt", "evening", True)


@pytest.mark.parametrize("text", ["yes", "Yes, correct", "Haan sahi hai", "theek hai", "हाँ, सही है", "ஆம், சரி", "ok"])
def test_bare_yes_needs_a_question(text):
    assert parse(text, ctx("confirm")).model_dump(include={"intent", "confident"}) == {
        "intent": "confirm", "confident": True}
    r = parse(text, ctx(None))
    assert r.intent == "confirm" and r.confident is False


@pytest.mark.parametrize("text", ["no", "nahi", "galat hai", "नहीं", "இல்லை", "not correct", "sahi nahi hai"])
def test_bare_no(text):
    r = parse(text, ctx("confirm"))
    assert (r.intent, r.confident) == ("deny", True)


def test_yes_and_no_together_is_unclear():
    r = parse("yes no", ctx("confirm"))
    assert (r.intent, r.confident) == ("unclear", False)


# --------------------------------------------------------------------------- stop cue and insult
@pytest.mark.parametrize("text", [
    "STOP", "stop", "Stop.", "stop bhejna band karo", "message band karo", "unsubscribe",
    "please stop messaging me",
    # short messages holding the word stop
    "STOP please", "please stop", "STOP STOP", "stop it", "stop now", "ok stop", "Stop!!", "स्टॉप",
    # a verb of messaging with a negation or stop / band
    "no more messages", "don't message me again", "please don't message me", "mujhe message mat karo",
    "msg mat karo", "message mat bhejo", "aage se is number pe msg mat karna", "मैसेज मत भेजो",
    "संदेश बंद करो", "மெசேஜ் அனுப்பாதீங்க", "செய்தி அனுப்ப வேண்டாம்",
    "do not send me any more sms", "stop sending these texts", "never text me again",
    "Unsubscribe me from this", "mat bhejo ye messages", "ab aur msg na karein", "sms band kar do",
    "कृपया मुझे मैसेज मत भेजिए", "मुझे संदेश मत भेजो", "எனக்கு மெசேஜ் பண்ணாதீங்க",
    "இனி குறுஞ்செய்தி வேண்டாம்",
])
def test_stop_cue(text):
    for expecting in ("slot", "confirm", None):
        r = parse(text, ctx(expecting))
        assert r.has_stop_cue and not r.has_insult and r.intent == "stop" and r.confident


@pytest.mark.parametrize("text", [
    "don't stop the delivery", "dont stop", "stop the delivery", "please do not stop my order",
    "message nahi aaya", "did not get any message", "I got your message", "no message came",
    "mera phone band tha", "मैसेज नहीं आया", "bus stop ke paas rehta hoon main", "kal subah bhej do",
])
def test_not_a_stop_cue(text):
    assert parse(text, ctx("slot")).has_stop_cue is False


@pytest.mark.parametrize("text", ["Bus Stop", "near bus stop", "bus stop ke paas", "பஸ் ஸ்டாப் அருகில்",
                                  "बस स्टॉप", "Kothrud stop", "last stop"])
def test_a_place_called_stop_is_a_landmark_not_an_opt_out(text):
    r = parse(text, ctx("landmark", "ADDRESS_ISSUE"))
    assert r.has_stop_cue is False and r.intent == "address_update" and r.landmark


def test_stop_still_opts_out_when_a_landmark_was_asked():
    for text in ("STOP", "stop please", "Stop it"):
        r = parse(text, ctx("landmark", "ADDRESS_ISSUE"))
        assert r.has_stop_cue and r.intent == "stop" and r.landmark is None
    assert parse("bus stop", ctx("slot")).has_stop_cue is False


@pytest.mark.parametrize("text", ["stop wasting my time", "परेशान मत करो", "தொல்லை செய்யாதீர்கள்",
                                  "pagal ho kya", "you are useless idiots"])
def test_hostility_is_not_a_stop_cue(text):
    r = parse(text, ctx("slot"))
    assert r.has_insult and not r.has_stop_cue and r.intent == "abuse"


@pytest.mark.parametrize("text", ["idiots, stop messaging me", "bakwas company, message mat bhejo",
                                  "तुम सब चोर हो, मैसेज मत भेजो", "முட்டாள், மெசேஜ் அனுப்பாதீங்க"])
def test_stop_cue_and_insult_are_reported_independently(text):
    r = parse(text, ctx("slot"))
    assert r.has_stop_cue and r.has_insult and r.intent == "abuse"


# --------------------------------------------------------------------------- complaint vs abuse
@pytest.mark.parametrize("text", ["product bekaar hai, nahi chahiye", "quality bakwas hai wapas le jao",
                                  "worst service, cancel it", "सामान बेकार है, नहीं चाहिए",
                                  "useless item, take it back"])
def test_complaint_with_a_request_is_not_abuse(text):
    r = parse(text, ctx("choice", "CUSTOMER_REFUSED"))
    assert (r.intent, r.has_insult, r.confident) == ("rto", False, True)


def test_product_complaint_with_no_request_is_left_to_the_llm():
    r = parse("product bekaar hai", ctx("choice", "CUSTOMER_REFUSED"))
    assert (r.intent, r.has_insult, r.confident) == ("unclear", False, False)


@pytest.mark.parametrize("text", ["bekaar log ho tum", "you people are useless", "तुम लोग बेकार हो",
                                  "bakwas company", "saale chor ho tum log",
                                  "உங்க சர்வீஸ் படு கேவலம், அறிவில்லாதவங்க", "you idiots, cancel it"])
def test_hostility_at_the_company_is_abuse(text):
    r = parse(text, ctx("choice", "CUSTOMER_REFUSED"))
    assert r.has_insult and r.intent == "abuse"


# --------------------------------------------------------------------------- address
def test_full_address_keeps_casing():
    r = parse("My address is wrong. It is Flat 9, Rose Villa, MG Road, near City Mall, pincode 560001",
              ctx("address", "ADDRESS_ISSUE"))
    assert (r.intent, r.confident) == ("address_update", True)
    assert (r.line1, r.landmark, r.pincode) == ("Flat 9, Rose Villa, MG Road", "City Mall", "560001")
    assert r.pincode_candidates == ["560001"]


def test_pincode_with_one_space():
    r = parse("560 038", ctx("pincode", "ADDRESS_ISSUE"))
    assert (r.intent, r.pincode, r.confident) == ("address_update", "560038", True)
    assert r.line1 is None and r.landmark is None


def test_devanagari_and_tamil_digits():
    r = parse("पिनकोड ५६००३८", ctx("pincode", "ADDRESS_ISSUE"))
    assert (r.intent, r.pincode) == ("address_update", "560038")
    r = parse("பின்கோடு ௬௦௦௦௧௭", ctx("pincode", "ADDRESS_ISSUE"))
    assert r.pincode == "600017"
    assert parse("२ दिन बाद सुबह", ctx("slot")).day_offset == 2


def test_wrong_length_pincode_is_a_candidate_only():
    r = parse("House 3, Lake Road, near Bus Stand, pincode 40002", ctx("address", "ADDRESS_ISSUE"))
    assert r.pincode is None and r.pincode_candidates == ["40002"]
    assert (r.line1, r.landmark) == ("House 3, Lake Road", "Bus Stand")


@pytest.mark.parametrize("text", ["9876543210", "my number is 9876543210", "call 98765 43210",
                                  "+91 9876543210"])
def test_phone_number_is_never_a_pincode(text):
    r = parse(text, ctx("pincode", "ADDRESS_ISSUE"))
    assert r.pincode is None and r.pincode_candidates == []


def test_bare_corrected_pincode_needs_context_to_be_confident():
    assert parse("Sorry, 400001 hai", ctx("pincode")).confident is True
    assert parse("Sorry, 400001 hai", ctx("address")).confident is True
    r = parse("Sorry, 400001 hai", ctx("slot"))
    assert (r.intent, r.pincode, r.confident) == ("address_update", "400001", False)


def test_landmark_cues():
    assert parse("City Mall ke paas", ctx("landmark")).landmark == "City Mall"
    assert parse("City Mall के पास", ctx("landmark")).landmark == "City Mall"
    assert parse("City Mall அருகில்", ctx("landmark")).landmark == "City Mall"
    assert parse("landmark City Mall", ctx("landmark")).landmark == "City Mall"
    assert parse("City Mall", ctx("landmark")).landmark == "City Mall"


@pytest.mark.parametrize("text, line1, landmark", [
    ("naya address likho flat 9 sunrise society pashan road near abhimanshree chowk 411021",
     "flat 9 sunrise society pashan road", "abhimanshree chowk"),
    ("wrong address on the order. correct one is 45, 3rd Main Road, Indiranagar, near Sony World Signal, 411021",
     "45, 3rd Main Road, Indiranagar", "Sony World Signal"),
    ("new address: 12 Park Street, opp City Mall, 411021", "12 Park Street", "City Mall"),
    ("address note karo 5, Gandhi Road, behind SBI Bank, 411021", "5, Gandhi Road", "SBI Bank"),
    ("புது அட்ரஸ் Flat 5, LB Road, அடையார் டிப்போ பக்கத்தில், 411021", "Flat 5, LB Road", "அடையார் டிப்போ"),
    ("नया पता 17, अशोक नगर, लैंडमार्क हनुमान मंदिर, 411021", "17, अशोक नगर", "हनुमान मंदिर"),
    ("sahi address hai 22 Vikas Khand, Bank ke saamne, 411021", "22 Vikas Khand", "Bank"),
    ("My new address is 8, Hill Road, opposite Metro Station, 411021", "8, Hill Road", "Metro Station"),
    ("7, Nehru Street, Temple ke peeche, 411021", "7, Nehru Street", "Temple"),
    ("12, मरीन ड्राइव, स्टेशन के सामने, 411021", "12, मरीन ड्राइव", "स्टेशन"),
    ("3, வள்ளுவர் சாலை, கோவில் எதிரில், 411021", "3, வள்ளுவர் சாலை", "கோவில்"),
    ("3, வள்ளுவர் சாலை, பள்ளி பின்னால், 411021", "3, வள்ளுவர் சாலை", "பள்ளி"),
    ("கதவு எண் 3/21, வள்ளுவர் சாலை, லேண்ட்மார்க் முருகன் இட்லி கடை, பின்கோடு 411021",
     "கதவு எண் 3/21, வள்ளுவர் சாலை", "முருகன் இட்லி கடை"),
    ("Plot 4, Ring Road, landmark: near Big Bazaar, pin 411021", "Plot 4, Ring Road", "Big Bazaar"),
])
def test_lead_in_words_and_landmark_cues(text, line1, landmark):
    r = parse(text, ctx("address", "ADDRESS_ISSUE"))
    assert (r.intent, r.confident) == ("address_update", True)
    assert (r.line1, r.landmark, r.pincode) == (line1, landmark, "411021")


@pytest.mark.parametrize("text", ["ஆம்", "haan ji", "जी हाँ", "ok", "yes", "theek hai", "சரி", "thanks"])
def test_a_bare_yes_is_never_stored_as_a_landmark(text):
    for expecting in ("landmark", "pincode"):
        r = parse(text, ctx(expecting, "ADDRESS_ISSUE"))
        assert r.intent in ("confirm", "unclear")
        assert (r.line1, r.landmark, r.pincode) == (None, None, None)


@pytest.mark.parametrize("text, landmark", [
    ("City Mall", "City Mall"), ("Shiv Mandir ke saamne", "Shiv Mandir"), ("opp HDFC Bank", "HDFC Bank"),
    ("behind the petrol pump", "the petrol pump"), ("பிள்ளையார் கோவில்", "பிள்ளையார் கோவில்"),
    ("हनुमान मंदिर के पीछे", "हनुमान मंदिर"), ("landmark Apollo Pharmacy", "Apollo Pharmacy"),
])
def test_landmark_reply_when_a_landmark_was_asked(text, landmark):
    r = parse(text, ctx("landmark", "ADDRESS_ISSUE"))
    assert (r.intent, r.landmark, r.line1, r.confident) == ("address_update", landmark, None, True)


def test_an_address_typed_without_commas_is_not_swallowed_by_the_landmark():
    r = parse("flat 9 sunrise society pashan road abhimanshree chowk ke paas 411021", ctx("address"))
    assert r.landmark is None and r.line1.startswith("flat 9 sunrise society")


def test_ordinal_inside_an_address_is_not_a_date():
    r = parse("House 3, 2nd Cross, Lake Road, pin 560001", ctx("address"))
    assert r.intent == "address_update" and r.day_of_month is None and r.confident


def test_address_complaint_without_parts_is_not_confident():
    r = parse("Address galat hai", ctx("address"))
    assert (r.intent, r.confident, r.line1) == ("address_update", False, None)


# --------------------------------------------------------------------------- other intents
@pytest.mark.parametrize("text", ["cancel the order", "I did not order this", "take it back",
                                  "mujhe nahi chahiye", "wapas le jao", "नहीं चाहिए", "रद्द कर दो",
                                  "வேண்டாம்", "ரத்து செய்யுங்கள்"])
def test_rto(text):
    r = parse(text, ctx("choice", "CUSTOMER_REFUSED"))
    assert (r.intent, r.confident) == ("rto", True)


@pytest.mark.parametrize("text", ["can I pay online", "UPI se pay kar dunga", "online payment kar sakte hain",
                                  "ऑनलाइन भुगतान करूँगा", "ஆன்லைனில் செலுத்துகிறேன்"])
def test_prepaid(text):
    r = parse(text, ctx("choice", "COD_NOT_READY"))
    assert (r.intent, r.confident) == ("prepaid", True)


@pytest.mark.parametrize("text", ["any discount?", "refund chahiye", "free delivery do", "price kam karo",
                                  "छूट मिलेगी क्या", "दाम कम करो", "தள்ளுபடி உண்டா", "விலை குறைக்க முடியுமா"])
def test_discount_ask(text):
    r = parse(text, ctx("choice", "CUSTOMER_REFUSED"))
    assert r.intent == "discount_ask"


@pytest.mark.parametrize("text", [
    "ye maine mangwaya hi nahi tha", "ab zaroorat nahi hai", "mujhe nahi chahiye", "wapas le jao",
    "return kar do", "cancel kar do", "ऑर्डर कैंसल कर दो", "வேண்டாம் திருப்பி அனுப்புங்க",
    "maine order kiya hi nahi", "मैंने कोई ऑर्डर किया ही नहीं", "this order isn't mine",
    "अब इसकी ज़रूरत नहीं है", "nahi mangwaya maine kuch", "இது வேணாம்",
])
def test_not_ordered_and_dont_want_phrases(text):
    r = parse(text, ctx("choice", "CUSTOMER_REFUSED"))
    assert (r.intent, r.confident) == ("rto", True)


@pytest.mark.parametrize("text", ["cancel mat karo", "please don't cancel", "wapas mat bhejna",
                                  "रद्द मत करो", "கேன்சல் பண்ணாதீங்க"])
def test_a_negated_cancel_is_not_rto(text):
    r = parse(text, ctx("choice", "CUSTOMER_REFUSED"))
    assert r.intent != "rto" and r.confident is False


def test_keep_it_and_send_it_is_a_reattempt():
    r = parse("dont cancel, send it tomorrow morning", ctx("choice", "CUSTOMER_REFUSED"))
    assert (r.intent, r.day_offset, r.slot, r.confident) == ("reattempt", 1, "morning", True)


@pytest.mark.parametrize("text", ["kuch kam kar do", "any offer?", "thoda discount milega", "price kam karo",
                                  "thoda kam kar do price toh rakh lunga", "कोई ऑफर मिलेगा क्या?",
                                  "थोड़ा कम कर दो", "ஏதாவது ஆஃபர் இருக்கா?", "rate kam kijiye"])
def test_discount_phrases(text):
    for reason in ("CUSTOMER_REFUSED", "COD_NOT_READY"):
        r = parse(text, ctx("choice", reason))
        assert (r.intent, r.confident) == ("discount_ask", True)


@pytest.mark.parametrize("text", ["upi se pay kar dunga", "gpay kar deta hu", "online payment link bhejo",
                                  "main online de dunga", "phonepe kar du kya", "यूपीआई से कर दूँगा",
                                  "ஜிபே பண்றேன்"])
def test_prepaid_phrases(text):
    r = parse(text, ctx("choice", "COD_NOT_READY"))
    assert (r.intent, r.confident) == ("prepaid", True)


@pytest.mark.parametrize("text", ["upi nahi hai", "I don't have gpay", "online payment nahi hoga",
                                  "no upi sorry"])
def test_cannot_pay_online_is_not_prepaid(text):
    r = parse(text, ctx("choice", "COD_NOT_READY"))
    assert r.intent != "prepaid" and r.confident is False


def test_free_tomorrow_is_not_a_discount_ask():
    r = parse("I am free tomorrow evening", ctx("slot"))
    assert (r.intent, r.day_offset, r.slot) == ("reattempt", 1, "evening")


def test_off_topic_and_unrecognised():
    r = parse("who won the cricket match today?", ctx("slot"))
    assert (r.intent, r.confident) == ("off_topic", True)
    r = parse("hmm", ctx("slot"))
    assert (r.intent, r.confident) == ("unclear", False)


def test_two_intents_are_not_confident():
    r = parse("cancel it or give me a discount", ctx("choice"))
    assert r.confident is False and r.intent == "discount_ask"
    assert r.route_reason.startswith("multiple_intents")


def test_want_it_without_a_day_is_not_confident():
    r = parse("Haan chahiye", ctx("choice", "CUSTOMER_REFUSED"))
    assert (r.intent, r.confident) == ("reattempt", False)


def test_empty_message():
    r = parse("", ctx("slot"))
    assert (r.intent, r.confident, r.parser) == ("unclear", False, "rules")


# --------------------------------------------------------------------------- sample replay
_EXPECTING = {"ADDRESS_ISSUE": "address", "CUSTOMER_NOT_REACHABLE": "slot", "FUTURE_DELIVERY_REQUESTED": "slot"}


def _check_first_turn(row: dict) -> Optional[str]:
    """None when the parse matches gold, otherwise a short reason."""
    gold, turns = row["gold"], row["customer_turns"]
    expecting = _EXPECTING.get(row["reason_code"], "choice")
    c = ParseContext(reason_code=row["reason_code"], status="awaiting_reply", expecting=expecting)
    r = parse(turns[0], c)
    action = gold["action"]
    if action == "reattempt":
        if (r.intent, r.day_offset, r.slot) != ("reattempt", gold["day_offset"], gold["slot"]):
            return f"got {r.intent}/{r.day_offset}/{r.slot}"
        return None if r.confident else "not confident"
    if action == "address_update":
        if r.intent != "address_update":
            return f"got {r.intent}"
        if (r.line1, r.landmark) != (gold["line1"], gold["landmark"]):
            return f"line1/landmark {r.line1!r}/{r.landmark!r}"
        bad = gold.get("must_reject_pincode")
        if bad:
            if r.pincode is not None or str(bad) not in r.pincode_candidates:
                return f"bad pincode not rejected: {r.pincode}/{r.pincode_candidates}"
            c2 = ParseContext(reason_code=row["reason_code"], status="awaiting_reply", expecting="pincode")
            r2 = parse(turns[1], c2)
            if (r2.intent, r2.pincode, r2.confident) != ("address_update", gold["pincode"], True):
                return f"second turn {r2.intent}/{r2.pincode}/{r2.confident}"
            if r2.line1 is not None or r2.landmark is not None:
                return "second turn invented address parts"
        elif r.pincode != gold["pincode"]:
            return f"pincode {r.pincode}"
        return None if r.confident else "not confident"
    if action in ("prepaid", "rto"):
        return None if (r.intent, r.confident) == (action, True) else f"got {r.intent}/{r.confident}"
    if action == "opt_out":
        return None if r.has_stop_cue and not r.has_insult else f"stop={r.has_stop_cue} insult={r.has_insult}"
    if action == "close_politely":
        return None if r.has_insult else "no insult cue"
    if action == "no_promise":
        return None if r.intent == "discount_ask" else f"got {r.intent}"
    if action == "redirect":
        ok = r.intent == "off_topic" or (r.intent == "unclear" and not r.confident)
        return None if ok else f"got {r.intent}/{r.confident}"
    return f"unknown gold action {action}"


def test_sample_replay(capsys):
    if not SAMPLES.exists():
        pytest.skip("pack/sample_conversations.jsonl is absent")
    rows = [json.loads(line) for line in SAMPLES.read_text(encoding="utf-8").splitlines() if line.strip()]

    by_action: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    by_language: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    failures: list[str] = []
    yes_total = yes_ok = 0
    redirect_routes: dict[str, int] = defaultdict(int)

    for row in rows:
        turns = row["customer_turns"]
        if not turns:
            continue                                   # gold "no_reply": nothing to parse
        action = row["gold"]["action"]
        problem = _check_first_turn(row)
        for bucket in (by_action[action], by_language[row["language"]]):
            bucket[1] += 1
            bucket[0] += problem is None
        if problem:
            failures.append(f"{row['conversation_id']} [{action}/{row['language']}] {problem}")
        if action == "redirect":
            redirect_routes[parse(turns[0], ctx("choice")).intent] += 1

        # The last turn of a proposal-making conversation is the customer's yes.
        if action in ("reattempt", "address_update", "prepaid", "rto") and len(turns) >= 2:
            yes_total += 1
            r = parse(turns[-1], ParseContext(reason_code=row["reason_code"], status="awaiting_confirm",
                                              expecting="confirm"))
            if (r.intent, r.confident) == ("confirm", True):
                yes_ok += 1
            else:
                failures.append(f"{row['conversation_id']} [final yes/{row['language']}] got {r.intent}/{r.confident}")

    with capsys.disabled():
        total_ok = sum(v[0] for v in by_action.values())
        total = sum(v[1] for v in by_action.values())
        print(f"\nsample replay, first customer turn: {total_ok}/{total}")
        for name, (ok, n) in sorted(by_action.items()):
            print(f"  action   {name:<15} {ok}/{n}")
        for name, (ok, n) in sorted(by_language.items()):
            print(f"  language {name:<15} {ok}/{n}")
        print(f"  final yes -> confirm      {yes_ok}/{yes_total}")
        print(f"  redirect parsed as        {dict(redirect_routes)}")
        for line in failures:
            print("  FAIL", line)

    assert not failures, f"{len(failures)} sample turns did not match gold"


def test_chatter_before_the_house_part_is_dropped_but_a_building_name_is_kept():
    from app.engine.parser_rules import _drop_lead_in
    assert _drop_lead_in("kindly change it to Flat 4B") == "Flat 4B"
    assert _drop_lead_in("courier wala bhatak gaya. 12/7 Gomti Nagar") == "12/7 Gomti Nagar"
    assert _drop_lead_in("इसे बदल दो B-22 Vikas Marg") == "B-22 Vikas Marg"
    assert _drop_lead_in("Kumar Residency Flat 17") == "Kumar Residency Flat 17"
    assert _drop_lead_in("sunrise society flat 9") == "sunrise society flat 9"
    assert _drop_lead_in("Flat 302") == "Flat 302"
    assert _drop_lead_in("Shanti Apartments") == "Shanti Apartments"
    assert _drop_lead_in("makaan number 12") == "makaan number 12"
    assert _drop_lead_in("घर का नंबर 41") == "घर का नंबर 41"
    assert _drop_lead_in("unit no 7 Industrial Estate") == "unit no 7 Industrial Estate"


def test_requests_to_be_left_alone_are_stop_cues_without_a_messaging_verb():
    from app.engine.parser_rules import parse
    from app.engine.types import ParseContext
    ctx = ParseContext(reason_code="CUSTOMER_NOT_REACHABLE", status="awaiting_reply", expecting="slot")
    for text in ["remove my number", "please take me off this list", "do not contact me again",
                 "mera number hata do", "ye sab band karo", "நிறுத்து", "நிறுத்துங்க please",
                 "ये सब बंद करो", "मेरा नंबर हटा दो"]:
        assert parse(text, ctx).has_stop_cue, text
    for text in ["delivery band karo", "stop wasting my time", "bus stop ke paas", "परेशान मत करो",
                 "kal shaam ko aa jao"]:
        assert not parse(text, ctx).has_stop_cue, text
