"""Rule parser: the first step of the rules-then-LLM cascade. Pure, synchronous, no I/O.

parse() turns one customer message into a ParsedTurn. `confident` is True only when exactly one
intent matched and the fields that intent needs are present; anything else is left for the LLM
step (the state machine decides whether the LLM may see the message).

Cue tables are word-level and per language (English, Hinglish, Hindi, Tamil). Matching is done on
a normalised token string, so Latin and Devanagari cues are whole-word matches. Tamil joins
suffixes to words, so Tamil cues are stems matched at the start of a word or anywhere in it.

Never computes a calendar date: day_offset, weekday and day_of_month are returned as said.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Iterable, Optional

from app.engine.types import ParseContext, ParsedTurn, Slot

RULES_VERSION = "rules-v2"

# ============================================================================ normalisation
_DIGIT_MAP = {ord(c): str(i) for i, c in enumerate("०१२३४५६७८९")}
_DIGIT_MAP.update({ord(c): str(i) for i, c in enumerate("௦௧௨௩௪௫௬௭௮௯")})
_TOKEN = re.compile(r"[a-z]+|\d+|[\u0900-\u0963\u0970-\u097f]+|[\u0b82-\u0be5\u0bf0-\u0bff]+")


def map_digits(text: str) -> str:
    """Devanagari and Tamil digits to ASCII. Length and casing are unchanged."""
    return text.translate(_DIGIT_MAP)


def normalise(text: str) -> str:
    """Lower-case Latin, ASCII digits, apostrophes removed, nukta and chandrabindu folded."""
    t = unicodedata.normalize("NFC", map_digits(text)).lower()
    t = t.replace("'", "").replace("\u2019", "").replace("\u2018", "")
    t = t.replace("\u093c", "")          # nukta: फ़ोन -> फोन, माफ़ -> माफ
    t = t.replace("\u0901", "\u0902")    # chandrabindu -> anusvara: हाँ -> हां
    return t


def _joined(text: str) -> str:
    """Tokens joined by single spaces, with a space at each end, so " word " is a whole-word test."""
    return " " + " ".join(_TOKEN.findall(normalise(text))) + " "


def _has(j: str, phrases: Iterable[str]) -> bool:
    """Whole word or whole phrase."""
    return any(f" {p} " in j for p in phrases)


def _starts(j: str, stems: Iterable[str]) -> bool:
    """A word that starts with the stem (Tamil suffixes)."""
    return any(f" {s}" in j for s in stems)


def _contains(j: str, stems: Iterable[str]) -> bool:
    return any(s in j for s in stems)


def _cut(j: str, phrases: Iterable[str], prefix: bool = False) -> tuple[str, bool]:
    """Remove the phrases from the token string; say whether any was there. Used for
    longest-match-first: "day after tomorrow" is removed before "tomorrow" is looked for."""
    found = False
    for p in phrases:
        pat = re.compile(" " + re.escape(p) + (r"\S* " if prefix else " "))
        while pat.search(j):
            j = pat.sub(" ", j, count=1)
            found = True
    return j, found


# ============================================================================ cue tables
# ---- stop cue: a request to stop messaging. "stop wasting my time" is hostility, not this.
# A stop cue is a verb of messaging next to a negation or "stop / band". Hostility with no
# messaging verb ("परेशान मत करो") is not one.
_MSG = r"(?:messages?|messaging|msgs?|texts?|texting|sms|smses|मैसेज|मेसेज|मैसेजेस|संदेश|संदेशों|एसएमएस)"
_MSG_TA = r"(?:செய்தி|மெசேஜ|மெஸேஜ|மேசேஜ|குறுஞ்செய்தி|எஸ்எம்எஸ்)\S*"
# Words allowed between the negation and the messaging verb ("dont send me any more messages").
_STOP_FILL = (r"(?:(?:send|sending|me|us|any|anymore|more|these|those|this|further|ever|again|the|"
              r"your|such|all|to|ye|yeh|mujhe|mujhko|hume|humko|aur|ab|please|pls) )")
_STOP_RE = [
    re.compile(r" (?:unsubscribe|unsubscribed|optout|opt out) "),
    re.compile(r" stop (bhejna|bhejo|bhejiye|messaging|messages?|msgs?|sms|texting|sending|"
               r"contacting) "),
    re.compile(r" (messages?|msgs?|sms|bhejna) (\S+ ){0,2}(band|stop|mat bhej\S*) "),
    re.compile(r" (dont|do not|never) (message|text|msg|contact) "),
    re.compile(rf" (?:stop|dont|do not|never|no more) {_STOP_FILL}{{0,4}}{_MSG} "),
    re.compile(rf" {_MSG} (?:(?:bhejna|karna|dena|aur|ab|bilkul|kabhi|dobara|phir) ){{0,2}}"
               r"(?:mat|band|bnd|na) (?:kar\S*|kr\S*|bhej\S*|kijiye|kariye|dena|dijiye) "),
    re.compile(rf" (?:mat|band) (?:kar\S*|bhej\S*|kijiye) (?:\S+ )?{_MSG} "),
    re.compile(r" (मैसेज|मेसेज|मैसेजेस|संदेश|संदेशों|एसएमएस) (\S+ ){0,2}(बंद|मत|ना) "),
    re.compile(r" (?:मत|बंद) (?:भेज\S*|कर\S*) (?:\S+ )?(?:मैसेज|मेसेज|मैसेजेस|संदेश|एसएमएस) "),
    re.compile(rf" {_MSG_TA} (\S+ ){{0,2}}(வேண்டாம்|வேணாம்|நிறுத்த|அனுப்பாத|பண்ணாத|செய்யாத)"),
    # Requests to be left off the list, with no messaging verb in them.
    re.compile(r" (?:remove|delete) (?:my|this|mera|apna) (?:number|no|contact|mobile) "),
    re.compile(r" take me off "),
    re.compile(r" (?:dont|do not|never|stop) (?:contact|call|text|ping)\S* (?:me|us) "),
    re.compile(r" (?:number|contact) (?:\S+ )?(?:hata|hatao|hataiye|nikal|nikalo|delete) "),
    re.compile(r" (?:contact|sampark) mat (?:kar\S*|kijiye) "),
    re.compile(r" (?:ye|yeh|ab) sab band (?:kar\S*|kijiye) | band (?:karo|kijiye|kar do) (?:ye|yeh) sab "),
    re.compile(r" नंबर (?:\S+ )?हटा| संपर्क मत | (?:ये|यह) सब बंद "),
    re.compile(r" தொடர்பு கொள்ள வேண்டாம்| எண்ணை நீக்க"),
]
# The word "stop" in a message of three tokens or fewer ("STOP please", "stop it") is a stop cue,
# unless one of these turns it into something else ("dont stop", "stop the delivery").
_STOP_WORDS = frozenset({"stop", "स्टॉप", "स्टाप", "ஸ்டாப்", "நிறுத்து", "நிறுத்துங்க", "நிறுத்துங்கள்"})
_STOP_BLOCK = frozenset({"dont", "not", "never", "mat", "nahi", "nahin", "nhi", "delivery",
                         "deliver", "delivering", "order", "parcel", "courier", "wasting", "waste",
                         # "bus stop", "பஸ் ஸ்டாப் அருகில்": a place, not a request
                         "bus", "auto", "metro", "near", "opp", "opposite", "behind", "paas", "ke",
                         "बस", "पास", "பஸ்", "அருகில்", "பக்கத்தில்"})
# When a landmark or address was asked for, only these may stand next to "stop".
_STOP_POLITE = frozenset({"please", "pls", "plz", "it", "now", "this", "ok", "okay", "karo", "kar",
                          "do", "kijiye", "sir", "bas", "just"})


def _stop_cue(j: str, expecting: Optional[str] = None) -> bool:
    tokens = j.split()
    if 0 < len(tokens) <= 3 and any(t in _STOP_WORDS for t in tokens):
        if expecting in ("landmark", "address"):
            if all(t in _STOP_WORDS or t in _STOP_POLITE for t in tokens):
                return True
        elif not any(t in _STOP_BLOCK for t in tokens):
            return True
    return any(rx.search(j) for rx in _STOP_RE)


# ---- insult / hostility. "Hard" words are aimed at a person or the company. "Soft" words judge
# quality ("bekaar", "worst"): next to a clear request they are a complaint, not abuse.
_INSULT_WORDS = {
    # en
    "idiot", "idiots", "stupid", "fool", "fools", "moron", "morons",
    "go to hell", "wasting my time", "waste my time", "waste of time", "shut up", "bloody",
    "bastard", "bastards", "cheater", "cheaters", "get lost", "fraud", "frauds", "thief",
    "thieves",
    # hinglish
    "pagal", "paagal", "dimaag mat khao",
    "dimag mat khao", "pareshan mat karo", "tang mat karo", "gadha", "gadhe", "kamine",
    "kamina", "nalayak", "bhaad mein jao", "chor", "nikamme", "nikamma", "kutte", "harami",
    # hi (nukta and chandrabindu already folded)
    "पागल", "परेशान मत करो", "परेशान मत कीजिए", "तंग मत करो",
    "दिमाग मत खाओ", "गधा", "गधे", "कमीने", "नालायक", "चोर", "भाड़ में जाओ", "निकम्मे",
    "निकम्मा", "कुत्ते", "हरामी",
}
_INSULT_TA = ("தொல்லை செய்யாத", "தொந்தரவு செய்யாத", "முட்டாள்", "மோசமான நிறுவன",
              "ஏமாற்று", "நாசமா", "அறிவில்லா", "அறிவுகெட்ட", "திருட்டு", "பொறுக்கி")
_INSULT_SOFT = {"useless", "worst", "nonsense", "rubbish", "pathetic", "bekaar", "bekar",
                "bakwas", "bakwaas", "ghatiya", "बेकार", "बकवास", "घटिया"}
_INSULT_SOFT_TA = ("பயனற்ற", "கேவல")
# What a soft word may be about without being hostility towards us.
_PRODUCT = {"product", "item", "quality", "saman", "samaan", "maal", "cheez", "piece",
            "material", "प्रोडक्ट", "सामान", "माल", "चीज", "क्वालिटी"}
_PRODUCT_TA = ("பொருள்", "ப்ராடக்ட்", "புராடக்ட்", "தரம்", "குவாலிட்டி")

# ---- rto: does not want it
_RTO_STRONG = {
    "cancel", "cancelled", "cancel it", "cancel karo", "cancel kar do", "never ordered",
    "not ordered", "did not order", "didnt order", "havent ordered", "have not ordered",
    "not my order", "return it", "return this", "send it back", "take it back", "take back",
    "rto", "wapas le jao", "wapas le lo", "wapas kar do", "wapas karo", "wapas bhej do",
    "wapas bhejo", "wapis le jao", "wapas", "wapis", "mangwaya nahi", "order nahi kiya",
    "order hi nahi kiya", "order nahin kiya", "order nhi kiya",
    "return kar do", "return kardo", "return karo", "return kar dijiye", "return kar dena",
    "isnt mine", "is not mine", "not mine",
    "रद्द", "कैंसल", "कैंसिल", "वापस", "वापिस", "ऑर्डर नहीं किया", "ऑर्डर ही नहीं किया",
    "आर्डर नहीं किया", "मंगवाया नहीं", "मंगाया नहीं", "रिटर्न",
}
_RTO_STRONG_TA = ("ரத்து", "கேன்சல்", "திருப்பி", "ஆர்டர் செய்யவில்லை", "ஆர்டர் பண்ணல",
                  "ஆர்டர் பண்ணவில்லை", "ரிட்டர்ன்")
_NEG_HI = r"(?:nahi|nahin|nhi|nai|नहीं|नही)"
_ORDERED = r"(?:mangwaya|mangvaya|mangaya|mangwayi|मंगवाया|मंगाया|मंगवाई)"
_RTO_STRONG_RE = [
    # "ye maine mangwaya hi nahi tha", "मैंने कोई ऑर्डर किया ही नहीं", "nahi mangwaya"
    re.compile(rf" {_ORDERED} (?:(?:hi|ही|tha|था|thi) )?{_NEG_HI} "),
    re.compile(rf" {_NEG_HI} {_ORDERED} "),
    re.compile(rf" (?:order|ऑर्डर|आर्डर) (?:kiya|kia|किया|करा) (?:(?:hi|ही) )?{_NEG_HI} "),
]
# "cancel mat karo", "dont return it": the customer wants to keep it. No rto cue at all.
_RTO_NEGATED_RE = [
    re.compile(r" (?:dont|do not|never|mat|मत) (?:\S+ )?(?:cancel|return|wapas|wapis|rto|रद्द|"
               r"कैंसल|कैंसिल|वापस|वापिस) "),
    re.compile(r" (?:cancel|return|wapas|wapis|rto|रद्द|कैंसल|कैंसिल|वापस|वापिस) (?:\S+ ){0,2}"
               r"(?:mat|मत) "),
    re.compile(r" (?:ரத்து|கேன்சல்|திருப்பி)\S* (?:\S+ ){0,2}(?:வேண்டாம்|வேணாம்|பண்ணாத|செய்யாத)"),
]
_RTO_WEAK = {
    "dont want", "do not want", "not want", "no longer want", "dont need", "do not need",
    "nahi chahiye", "nahin chahiye", "nhi chahiye", "nai chahiye", "nahi lena", "nahi chaiye",
    "zaroorat nahi", "zarurat nahi", "jarurat nahi", "zaroorat nahin", "zarurat nahin",
    "zaroorat nhi", "zarurat nhi",
    "नहीं चाहिए", "नही चाहिए", "नहीं चाहिये", "नहीं लेना", "जरूरत नहीं", "जरूरत नही",
}
_RTO_WEAK_TA = ("வேண்டாம்", "தேவையில்லை", "வேணாம்")

# ---- prepaid: wants to pay online
_PREPAID_DIRECT = {
    "upi", "gpay", "phonepe", "paytm", "google pay", "prepaid", "payment link", "pay link",
    "net banking", "netbanking", "card se", "यूपीआई", "पेमेंट लिंक", "भुगतान लिंक",
}
_PREPAID_DIRECT_TA = ("யுபிஐ", "யூபிஐ", "ஜிபே")
_ONLINE = {"online", "ऑनलाइन", "आनलाइन"}
_ONLINE_TA = ("ஆன்லைன",)
_PAY = {"pay", "paid", "payment", "paying", "bhugtan", "bhugtaan", "paisa", "paise",
        "de deta", "de deti", "de dunga", "de dungi", "de doonga", "de doongi",
        "भुगतान", "पेमेंट", "पे", "पैसे"}
_PAY_TA = ("செலுத்", "பேமெண்ட்", "கட்ட", "பணம்")
# "upi nahi hai", "no gpay", "online nahi hoga": the customer cannot or will not pay online.
_PAY_WORD = (r"(?:upi|gpay|phonepe|paytm|google pay|online|net banking|netbanking|card|यूपीआई|"
             r"ऑनलाइन|आनलाइन)")
_PREPAID_NEGATED_RE = [
    re.compile(rf" {_PAY_WORD} (?:(?:se|pe|par|payment|pay|से|पेमेंट|भुगतान) )?"
               r"(?:nahi|nahin|nhi|nai|mat|not|नहीं|नही|मत) "),
    re.compile(rf" (?:no|not|without|dont have|do not have|dont use|do not use) (?:\S+ )?{_PAY_WORD} "),
    re.compile(r" (?:யுபிஐ|யூபிஐ|ஜிபே|ஆன்லைன்)\S* (?:\S+ )?(?:இல்ல|வேண்டாம்|வேணாம்|முடியாது)"),
]

# ---- discount_ask: any ask for money off or money back
_DISCOUNT = {
    "discount", "discounts", "refund", "refunds", "cashback", "cash back", "coupon",
    "free delivery", "free shipping", "delivery free", "for free", "free of cost", "free me",
    "free mein", "voucher", "any offer", "koi offer", "offer do", "offer hai", "rebate", "price reduce", "reduce price", "reduce the price",
    "lower price", "lower the price", "price kam", "daam kam", "rate kam", "kam karo",
    "paise kam", "sasta", "muft", "compensation", "money back",
    "छूट", "डिस्काउंट", "रिफंड", "कैशबैक", "मुफ्त", "फ्री डिलीवरी", "फ्री में", "कूपन", "सस्ता",
    "दाम कम", "कीमत कम", "पैसे कम", "कम करो", "मुआवजा",
    "kam kar do", "kam kardo", "kam kar", "kam karoge", "kam kijiye", "kam karna", "kam kar dijiye",
    "offer milega", "offer chahiye", "kuch offer", "kya offer", "ऑफर", "आफर",
    "कम कर दो", "कम करोगे", "कम कीजिए", "कम कर दीजिए", "कम करें", "कम करिए",
}
_DISCOUNT_TA = ("தள்ளுபடி", "இலவச", "டிஸ்கவுண்ட்", "ரீஃபண்ட்", "ரீபண்ட்", "கேஷ்பேக்",
                "விலை குறை", "விலையை குறை", "விலையைக் குறை", "பணம் திரும்ப", "சலுகை",
                "ஆஃபர்", "ஆபர்", "ஆஃபர")

# ---- off_topic: clearly unrelated chatter
_OFFTOPIC = {
    "cricket", "match", "score", "scores", "ipl", "football", "movie", "movies", "weather", "mausam",
    "joke", "jokes", "song", "songs", "news", "election", "recipe", "recommend", "horoscope",
    "मैच", "क्रिकेट", "स्कोर", "आईपीएल", "फुटबॉल", "फिल्म", "मौसम", "चुटकुला", "गाना",
    "चुनाव",
}
_OFFTOPIC_TA = ("மேட்ச்", "கிரிக்கெட்", "ஸ்கோர்", "ஐபிஎல்", "வானிலை", "திரைப்பட", "பாடல்",
                "தேர்தல்")

# ---- reattempt verbs (weak: they say "deliver it", not when)
_WANT = {
    "want it", "want this", "want the", "need it", "need this", "i want", "still want",
    "deliver", "redeliver", "reattempt", "re attempt", "resend", "send it", "bring it",
    "deliver it", "try again", "come again", "chahiye", "chaiye", "bhej do", "bhej dena",
    "bhej dijiye", "bhejo", "de do", "le lunga", "le lungi", "aa jao", "aa jaiye", "dobara",
    "चाहिए", "चाहिये", "भेज दो", "भेज दीजिए", "भेज देना", "आ जाइए", "आ जाओ", "दोबारा",
    "ले लूंगा", "ले लूंगी",
}
_WANT_TA = ("வேண்டும்", "அனுப்புங்கள்", "வாருங்கள்", "கொண்டு வா", "டெலிவரி செய்")
# Verbs that ask for a delivery. A day word with none of these, no slot and no hour is not a
# request ("aaj mausam kharab hai").
_DELIVER = {
    "come", "send", "bring", "drop", "attempt", "aana", "aao", "aaiye", "aaiyega",
    "aa jana", "aa jaana", "aajao", "aajana", "bhejna", "bhejiye", "bhej", "bhijwa do", "le aao",
    "le aana", "de dena", "kar do", "kar dena", "kar dijiye",
    "आइए", "आना", "आओ", "आइएगा", "भेजो", "भेजिए", "भेजना", "भेज दें", "दे देना",
    "कर दो", "कर दीजिए",
}
_DELIVER_TA = ("வாங்க", "வரவும்", "வரலாம்", "அனுப்ப", "அனுப்பு", "டெலிவரி பண்ண", "கொண்டு வா")

# ---- days (longest match first; applied in this order)
_TOMORROW_EN = ("tomorrow", "tomorow", "tommorow", "tommorrow", "tomorro", "tmrw", "tmrow", "tmr",
                "tomo", "tom")
_DAY_2 = tuple("day after " + w for w in _TOMORROW_EN) + (
    "day after", "parso", "parson", "parsu", "परसों", "परसो", "naalai marunaal", "nalai marunal")
_DAY_2_TA = ("நாளை மறுநாள", "நாளைக்கு மறுநாள", "நாளன்னைக்கு", "நாளான்னிக்கு")
_DAY_1 = _TOMORROW_EN[:-1] + ("kal", "कल", "naalaiku", "naalaikku", "nalaiku", "nalaikku", "naalai")
_DAY_1_TA = ("நாளை", "நாளக்")
_DAY_0 = ("today", "aaj", "aj", "आज", "innaiku", "innaikku", "inniku", "innikku")
_DAY_0_TA = ("இன்று", "இன்னைக்", "இன்னிக்", "இன்னக்")

_NUM_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "ek": 1, "do": 2, "teen": 3, "tin": 3, "char": 4, "chaar": 4, "paanch": 5, "panch": 5,
    "chhe": 6, "cheh": 6, "saat": 7,
    "एक": 1, "दो": 2, "तीन": 3, "चार": 4, "पांच": 5, "छह": 6, "सात": 7,
    "ஒரு": 1, "இரண்டு": 2, "ரெண்டு": 2, "மூன்று": 3, "மூணு": 3, "நான்கு": 4, "நாலு": 4,
    "ஐந்து": 5, "அஞ்சு": 5, "ஆறு": 6, "ஏழு": 7,
}
_NUM = r"(\d{1,2}|" + "|".join(sorted(_NUM_WORDS, key=len, reverse=True)) + ")"
_REL_DAYS_RE = [
    re.compile(rf" {_NUM} (?:din|dino|dinon|days?|दिन|दिनों) "
               r"(?:baad|bad|later|ke baad|k baad|के बाद|बाद|from now|after) "),
    re.compile(rf" (?:after|in) {_NUM} days? "),
    re.compile(rf" {_NUM} (?:நாள்|நாட்கள்|நாள)\S* (?:கழித்து|கழிச்சு|பிறகு|அப்புறம்)"),
]
# A day that is said and refused: "kal nahi", "not tomorrow", "நாளைக்கு வேண்டாம்". The day words
# have been replaced by markers (@d1, @w0) by the time these run.
_DAY_NEG_AFTER = re.compile(
    r"(@[dw]\d+) (?:(?:ko|ke din|pe|par|to|toh|को|के दिन|तो) )?"
    r"(?:nahi|nahin|nhi|nai|mat|नहीं|नही|मत|வேண்டாம்|வேணாம்|இல்ல\S*|முடியாது) ")
_DAY_NEG_BEFORE = re.compile(r" (?:not|except|dont come|do not come) (?:on |for )?(@[dw]\d+) ")

_WEEKDAYS: list[tuple[int, tuple[str, ...], tuple[str, ...]]] = [
    # (weekday, whole words: en / hinglish / hi, Tamil stems)
    (0, ("monday", "mon", "somvar", "somwar", "सोमवार"), ("திங்கள்", "திங்கட்")),
    (1, ("tuesday", "tue", "tues", "mangalvar", "mangalwar", "मंगलवार"), ("செவ்வாய்",)),
    (2, ("wednesday", "wed", "budhvar", "budhwar", "बुधवार"), ("புதன்",)),
    (3, ("thursday", "thu", "thur", "thurs", "guruvar", "guruwar", "brihaspativar", "veervar",
         "गुरुवार", "बृहस्पतिवार", "वीरवार"), ("வியாழ",)),
    (4, ("friday", "fri", "shukravar", "shukrawar", "शुक्रवार"), ("வெள்ளி",)),
    (5, ("saturday", "shanivar", "shaniwar", "शनिवार"), ("சனி",)),
    (6, ("sunday", "ravivar", "raviwar", "itwar", "itvar", "रविवार", "इतवार"),
     ("ஞாயிறு", "ஞாயிற்று")),
]

_DOM_RE = [
    re.compile(r" (\d{1,2}) (?:st |nd |rd |th )?(?:tarikh|tareekh|taarikh|tarik|तारीख|ko|को) "),
    re.compile(r" (\d{1,2}) (?:ஆம் |ம் |ந் |வது )?(?:தேதி|தேதிக்கு|ந்தேதி)"),
    re.compile(r" (?:date|on the|on) (\d{1,2}) (?:st |nd |rd |th )?(?!\d|baje|bje|बजे|am |pm )"),
]
# "27th" alone; not "2nd Cross" or "4th Floor".
_ORDINAL_RE = re.compile(
    r" (\d{1,2}) (?:st|nd|rd|th) (?!cross|main|floor|street|lane|road|block|stage|phase|sector|"
    r"avenue|gali|crs|flr|st |rd )"
)

_HOUR_RE = re.compile(
    r" (\d{1,2})(?: (\d{2}))? (am|a m|pm|p m|baje|bje|bajey|oclock|o clock|बजे|மணி\S*) "
)
_NIGHT = {"night", "raat", "रात"}
_NIGHT_TA = ("இரவு",)

_SLOT_WORDS: list[tuple[Slot, tuple[str, ...], tuple[str, ...]]] = [
    ("morning", ("morning", "mrng", "subah", "subha", "subeh", "savere", "sawere", "savera",
                 "सुबह", "सवेरे"), ("காலை", "மார்னிங்")),
    ("afternoon", ("afternoon", "noon", "dopahar", "dopeher", "dopehar", "dophar", "dopahr",
                   "dupahar", "दोपहर"), ("மதிய", "மத்தியான", "மதியான")),
    ("evening", ("evening", "evng", "eve", "shaam", "sham", "शाम", "सायं"),
     ("மாலை", "சாயங்கால", "சாயந்திர", "சாயந்தர", "ஈவினிங்")),
]
# Words that may sit next to a bare day answer ("kal ko", "tomorrow is fine", "nahi, parso").
_DAY_FILLER = {"ko", "pe", "par", "on", "at", "for", "ke", "the", "is", "fine", "works", "work",
               "rahega", "chalega", "pls", "plz", "only", "bas", "then", "next", "this", "din",
               "day", "ho", "jayega", "को", "पर", "रहेगा", "चलेगा", "அன்று", "மட்டும்"}
_GREETINGS = ("good morning", "good afternoon", "good evening", "good night", "gm", "शुभ प्रभात",
              "காலை வணக்கம்", "மாலை வணக்கம்", "மதிய வணக்கம்")

# ---- yes / no
_YES_STRONG = {"yes", "yeah", "yep", "yup", "ya", "y", "haan", "han", "haa", "hanji", "ji",
               "हां", "हा", "जी"}
_YES_SOFT = {"ok", "okay", "k", "correct", "right", "sure", "fine", "confirm", "confirmed",
             "sahi", "theek", "thik", "tik", "bilkul", "done", "agreed", "zaroor", "zarur",
             "pakka", "definitely", "absolutely",
             "सही", "ठीक", "बिल्कुल", "बिलकुल", "जरूर", "पक्का", "ओके"}
_YES_STRONG_TA = ("ஆம்", "ஆமா")
_YES_SOFT_TA = ("சரி", "ஓகே")
_NO = {"no", "nope", "nah", "n", "not", "wrong", "incorrect", "nahi", "nahin", "nhi", "nai",
       "na", "galat", "mat", "नहीं", "नही", "ना", "गलत", "मत"}
_NO_TA = ("இல்லை", "வேண்டாம்", "தவறு")
_YESNO_FILLER = {"hai", "h", "it", "is", "its", "that", "thats", "this", "all", "good", "please",
                 "thanks", "thank", "you", "bhai", "bhaiya", "sir", "madam", "mam", "to", "toh",
                 "है", "हैं", "भाई", "तो", "நன்றி"}



def _prep(phrases: Iterable[str]) -> tuple[str, ...]:
    """Cue phrases in the same normal form as the text they are matched against."""
    return tuple(sorted({" ".join(_TOKEN.findall(normalise(p))) for p in phrases},
                        key=lambda p: (-len(p), p)))


for _name in (
    "_INSULT_WORDS", "_INSULT_TA", "_RTO_STRONG", "_RTO_STRONG_TA", "_RTO_WEAK", "_RTO_WEAK_TA",
    "_PREPAID_DIRECT", "_PREPAID_DIRECT_TA", "_ONLINE", "_ONLINE_TA", "_PAY", "_PAY_TA",
    "_DISCOUNT", "_DISCOUNT_TA", "_OFFTOPIC", "_OFFTOPIC_TA", "_WANT", "_WANT_TA",
    "_INSULT_SOFT", "_INSULT_SOFT_TA", "_PRODUCT", "_PRODUCT_TA", "_DELIVER", "_DELIVER_TA",
    "_DAY_2", "_DAY_2_TA", "_DAY_1", "_DAY_1_TA", "_DAY_0", "_DAY_0_TA", "_GREETINGS",
    "_NIGHT", "_NIGHT_TA", "_YES_STRONG_TA", "_YES_SOFT_TA", "_NO_TA",
):
    globals()[_name] = _prep(globals()[_name])
_YES_STRONG = frozenset(_prep(_YES_STRONG))
_YES_SOFT = frozenset(_prep(_YES_SOFT))
_NO = frozenset(_prep(_NO))
_YESNO_FILLER = frozenset(_prep(_YESNO_FILLER))
_DAY_FILLER = frozenset(_prep(_DAY_FILLER)) | _YESNO_FILLER | _YES_STRONG | _YES_SOFT | _NO

# ============================================================================ address
_PIN_KW = (r"(?:pin\s?-?\s?code|pincode|pin|zip(?:\s?code)?|postal\s?code|पिन\s?कोड|पिन|"
           r"பின்\s?கோடு|பின்கோட்|பின்)")
_PIN_RUN = r"(?<!\d)(?:(?<!\d{3} )(\d{3} \d{3})(?! \d)|(\d{4,7}))(?!\d)"
_PIN_KW_RE = re.compile(
    r"(?<![a-z])" + _PIN_KW + r"\s*(?:no\.?|number|is|hai|है|:|-|=)?\s*" + _PIN_RUN, re.IGNORECASE
)
_PIN_RUN_RE = re.compile(_PIN_RUN)
_HOUSE_BEFORE = re.compile(
    r"(?:flat|house|plot|door|room|shop|no|number|block|sector|h\.?\s?no|#|मकान|फ्लैट|घर|"
    r"நம்பர்|எண்)\W{0,3}$", re.IGNORECASE
)
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?91[\s\-]?|0)?[6-9]\d{4}[\s\-]?\d{5}(?!\d)|\d{8,}")
_VALID_PIN = re.compile(r"[1-9]\d{5}")

# Words that mark a complaint about the address; a leading sentence holding one is a lead-in.
_ADDR_COMPLAINT = {"wrong", "incorrect", "missing", "incomplete", "galat", "galti", "adhura",
                   "change", "update", "badal", "गलत", "अधूरा", "बदल"}
_ADDR_COMPLAINT_TA = ("தவறு", "தவறான", "மாற்ற")
_ADDR_WORDS = {"address", "addr", "adress", "addres", "अड्रेस", "mera pata", "naya pata", "sahi pata",
               "pata galat", "pata badal", "मेरा पता", "नया पता", "सही पता", "पता गलत",
               "पता बदल", "एड्रेस", "house no", "house number",
               "flat no", "flat number", "ghar ka number", "makaan number", "मकान नंबर",
               "landmark", "लैंडमार्क", "pincode", "pin code", "पिनकोड", "पिन कोड"}
_ADDR_WORDS_TA = ("முகவரி", "அட்ரஸ்", "அட்ரெஸ்", "லேண்ட்மார்க்", "பின்கோடு", "பின் கோடு", "வீட்டு எண்")
_LOCALITY = {"flat", "house", "plot", "apartment", "apartments", "apt", "nagar", "colony",
             "road", "street", "lane", "cross", "sector", "block", "floor", "park", "extension",
             "layout", "society", "tower", "towers", "phase", "gali", "mohalla", "chowk", "vihar",
             "enclave", "residency", "villa", "building", "bldg", "door", "main", "marg",
             "puram", "pet", "stage", "मकान", "गली", "नगर", "कॉलोनी", "रोड", "தெரு", "நகர்"}
# Words that introduce an address and are never part of it: "naya address likho ...",
# "correct one is ...", "புது அட்ரஸ் ...".
_LEAD_ADJ = (r"(?:my|the|new|full|correct|complete|right|actual|updated|sahi|naya|nayi|nya|poora|"
             r"pura|mera|mere|hamara|apna|नया|नई|सही|मेरा|पूरा|புது|புதிய|சரியான|என்|என்னுடைய)")
_LEAD_NOUN = (r"(?:it\s+is|it's|its|one\s+is|address|addr|adress|addres|पता|एड्रेस|अड्रेस|முகவரி|"
              r"அட்ரஸ்|அட்ரெஸ்)")
_LEAD_VERB = (r"(?:is|hai|h|yeh\s+hai|ye\s+hai|yah\s+hai|likho|likh\s+lo|likhiye|likh\s+lijiye|"
              r"note\s+karo|note\s+kar\s+lo|note\s+kijiye|note\s+kar\s+lijiye|note\s+down)(?![a-z])"
              r"|(?:है|यह\s+है|लिखो|लिखिए|लिख\s+लो|नोट\s+करो|नोट\s+कीजिए)")
_LEAD_PHRASE = re.compile(
    rf"^\s*(?:{_LEAD_ADJ}\s+)*{_LEAD_NOUN}(?![a-z])\s*(?:(?:{_LEAD_VERB})\s*)?[:\-]?\s*",
    re.IGNORECASE,
)
_LEAD_SENTENCE = re.compile(r"^\s*([^.।!?\d,]{2,60})[.।!?]\s+")
_SEG_FILLER = {"sorry", "it", "is", "its", "hai", "h", "my", "the", "correct", "sahi", "actual",
               "new", "code", "number", "no", "yes", "haan", "ok", "okay", "please", "and", "aur",
               "pin", "pincode", "thanks", "है", "माफ", "कीजिए", "कीजिये", "क्षमा", "करें",
               "सही", "और", "மன்னிக்கவும்", "சரியான"}

# Landmark cues. The cue word is dropped and the place name is kept: "opp City Mall" -> "City Mall".
_LM_WORD = (r"(?:landmark|land\s?mark|लैंडमार्क|लैण्डमार्क|लैंड\s?मार्क|லேண்ட்மார்க்|லேன்ட்மார்க்|"
            r"லாண்ட்மார்க்|அடையாளம்)")
_LM_REL = (r"(?:near(?:\s+to|\s+by)?|nearby|opp(?:osite)?\.?(?:\s+to)?|behind|beside|next\s+to|"
           r"in\s+front\s+of)")
_LM_PREFIX = re.compile(
    rf"^(?:{_LM_REL}|{_LM_WORD}(?:\s+is|\s+hai|\s+है)?)(?![a-z])\s*[:\-]?\s*(.+)$", re.IGNORECASE)
_LM_SUFFIX = [
    re.compile(r"^(.+?)\s+(?:ke|k|kay)\s+(?:paas|pass|pas|samne|saamne|samney|nazdeek|nazdik|"
               r"peeche|piche|pichhe|peechhe|bagal\s+mein|bagal\s+me|baju\s+mein|baju\s+me)"
               r"(?:\s+(?:hai|h))?$", re.IGNORECASE),
    re.compile("^(.+?)\\s+के\\s+(?:पास|सामने|नज\u093c?दीक|पीछे|बगल\\s+में|बाजू\\s+में)(?:\\s+है)?$"),
    re.compile(r"^(.+?)\s*(?:அருகில்|அருகே|பக்கத்தில்|பக்கத்துல|எதிரில்|எதிரே|எதிர்புறம்|"
               r"பின்னால்|பின்புறம்)$"),
]
_LM_INFIX = re.compile(
    rf"^(.*?\S)\s+(?:near|opp(?:osite)?\.?|behind|{_LM_WORD})(?![a-z])\s*[:\-]?\s+(.+)$", re.IGNORECASE)
_TRIM = " \t\r\n.,;:!?।-"

_ADDR_COMPLAINT = frozenset(_prep(_ADDR_COMPLAINT))
_ADDR_COMPLAINT_TA = _prep(_ADDR_COMPLAINT_TA)
_ADDR_WORDS = _prep(_ADDR_WORDS)
_ADDR_WORDS_TA = _prep(_ADDR_WORDS_TA)
_LOCALITY = frozenset(_prep(_LOCALITY))
_SEG_FILLER = frozenset(_prep(_SEG_FILLER))


class _Address:
    def __init__(self) -> None:
        self.line1: Optional[str] = None
        self.landmark: Optional[str] = None
        self.pincode: Optional[str] = None
        self.candidates: list[str] = []
        self.keyword_pin = False      # a pincode word was followed by digits
        self.landmark_cue = False     # "near X", "X ke paas", ...
        self.address_word = False     # the message talks about the address


def _only_filler(segment: str) -> bool:
    """True when a segment holds nothing but filler, complaint or address words."""
    sj = _joined(segment)
    sj, _ = _cut(sj, _ADDR_WORDS)
    for stem in _ADDR_COMPLAINT_TA + _ADDR_WORDS_TA:
        sj, _ = _cut(sj, (stem,), prefix=True)
    return all(t in _SEG_FILLER or t in _ADDR_COMPLAINT for t in sj.split())


def _run_digits(m: re.Match[str]) -> str:
    return (m.group(1) or m.group(2)).replace(" ", "")


_HOUSE_ANCHOR = re.compile(
    r"^(?:flat|plot|house|door|hno|h\.?no\.?|no\.?|#|block|shop|room|villa|bungalow|"
    r"फ्लैट|मकान|प्लॉट|கதவு|பிளாட்|வீடு|எண்)$", re.IGNORECASE)


_HOUSE_LEAD = {"makan", "makaan", "ghar", "house", "home", "flat", "plot", "door", "shop", "room", "building",
               "tower", "wing", "floor", "घर", "मकान", "फ्लैट", "प्लॉट", "नंबर", "வீடு", "வீட்டு", "கதவு", "எண்"}


def _drop_lead_in(segment: str) -> str:
    """Start line1 at the house part: "pls update to Flat 17, ..." -> "Flat 17, ...".

    The words before the first house word or number are dropped only when they look like chatter:
    lower-case Latin or non-Latin script, with no locality word among them. A building name such
    as "Kumar Residency Flat 17" or "sunrise society flat 9" is kept.
    """
    tokens = segment.split()
    for i, token in enumerate(tokens):
        bare = token.strip(_TRIM + "#")
        if i and (any(ch.isdigit() for ch in token) or _HOUSE_ANCHOR.match(bare or token)):
            if bare.lower() in ("no", "number", "नंबर", "எண்"):
                return segment                      # "<unit> no 4": the word before "no" names the unit
            lead = tokens[:i]
            if any(w.strip(_TRIM).lower() in _HOUSE_LEAD for w in lead):
                return segment                      # "makan no 5", "घर का नंबर 88": part of the address
            chatter = all(not w.isascii() or w == w.lower() for w in lead)
            if chatter and not _has(_joined(" ".join(lead)), _LOCALITY):
                return " ".join(tokens[i:])
            return segment
        if not i and (any(ch.isdigit() for ch in token) or _HOUSE_ANCHOR.match(bare or token)):
            return segment
    return segment


def _extract_address(text: str, expecting: Optional[str], j: str) -> _Address:
    """Pull pincode, landmark and line1 out of the original text (casing kept)."""
    out = _Address()
    t = map_digits(unicodedata.normalize("NFC", text))
    t = _PHONE_RE.sub(lambda m: " " * len(m.group(0)), t)   # a phone is never a pincode

    out.address_word = _has(j, _ADDR_WORDS) or _contains(j, _ADDR_WORDS_TA)

    # ---- pincode candidates
    remove: list[tuple[int, int]] = []
    kw_matches = list(_PIN_KW_RE.finditer(t))
    if kw_matches:
        out.keyword_pin = True
        for m in kw_matches:
            out.candidates.append(_run_digits(m))
            remove.append(m.span())
    else:
        for m in _PIN_RUN_RE.finditer(t):
            if _HOUSE_BEFORE.search(t[: m.start()]):
                continue                                   # "Flat 1204" is not a pincode
            out.candidates.append(_run_digits(m))
            remove.append(m.span())
    valid = [c for c in out.candidates if _VALID_PIN.fullmatch(c)]
    out.pincode = valid[-1] if valid else None
    for start, end in sorted(remove, reverse=True):
        t = t[:start] + " " + t[end:]

    # ---- lead-ins: "The address is wrong. It is ...", "Full address: ..."
    for _ in range(3):
        m = _LEAD_SENTENCE.match(t)
        if m:
            sj = _joined(m.group(1))
            if (_has(sj, _ADDR_COMPLAINT) or _contains(sj, _ADDR_COMPLAINT_TA)
                    or _has(sj, _ADDR_WORDS) or _contains(sj, _ADDR_WORDS_TA)):
                out.address_word = True
                t = t[m.end():]
                continue
        m = _LEAD_PHRASE.match(t)
        if m and m.end() > 0 and m.group(0).strip():
            t = t[m.end():]
            continue
        break

    # ---- segments
    line1_parts: list[str] = []
    for raw in re.split(r"[,;\n]", t):
        seg = re.sub(r"\s+", " ", raw).strip(_TRIM)
        if not seg or _only_filler(seg):
            continue
        if re.fullmatch(r"\d{4,7}|\d{3} \d{3}", seg):
            continue                                       # a bare (wrong) pincode
        if out.landmark is None:
            m = _LM_PREFIX.match(seg)
            if m:
                name = m.group(1).strip(_TRIM)
                again = _LM_PREFIX.match(name)             # "landmark: near City Mall"
                if again:
                    name = again.group(1).strip(_TRIM)
                suffixed = next((s for s in (p.match(name) for p in _LM_SUFFIX) if s), None)
                if suffixed:                               # "landmark City Mall ke paas"
                    name = suffixed.group(1).strip(_TRIM)
                out.landmark, out.landmark_cue = name, True
                continue
            hit = next((m for m in (p.match(seg) for p in _LM_SUFFIX) if m), None)
            # A long run with a number before the cue is a whole address typed without commas
            # ("flat 9 sunrise society pashan road chowk ke paas"): it cannot be split safely.
            if hit and not (len(hit.group(1).split()) > 5 and re.search(r"\d", hit.group(1))):
                out.landmark, out.landmark_cue = hit.group(1).strip(_TRIM), True
                continue
            m = _LM_INFIX.match(seg)
            if m:
                out.landmark, out.landmark_cue = m.group(2).strip(_TRIM), True
                line1_parts.append(m.group(1).strip(_TRIM))
                continue
        line1_parts.append(seg)

    if line1_parts:
        line1_parts[0] = _drop_lead_in(line1_parts[0])
        lj = _joined(" ".join(line1_parts))
        looks_like_address = bool(re.search(r"\d", lj)) or _has(lj, _LOCALITY)
        refusal = "?" in text or _has(lj, _NO) or _starts(lj, _NO_TA)
        if expecting == "landmark" and out.landmark is None and not looks_like_address:
            # A bare "yes" / "ok" / "ஆம்" answers nothing here: it is never stored as a landmark.
            if not refusal and len(lj.split()) <= 8 and not _yes_no(lj)[1]:
                out.landmark = ", ".join(line1_parts)      # a bare place name
        elif looks_like_address or (expecting == "address" and len(line1_parts) >= 2):
            out.line1 = ", ".join(line1_parts)
    out.landmark = out.landmark or None
    return out


# ============================================================================ day, time, slot
class _When:
    def __init__(self) -> None:
        self.day_offset: Optional[int] = None
        self.weekday: Optional[int] = None
        self.day_of_month: Optional[int] = None
        self.hour: Optional[int] = None
        self.slot: Optional[Slot] = None
        self.ambiguous = False        # two different days or slots were named
        self.ordinal_only = False     # day_of_month came from a bare "27th"
        self.negated_only = False     # the only day named was refused ("kal nahi")
        self.refused = False          # some day was refused ("kal nahi, parso")
        self.rest: list[str] = []     # tokens left once day words are taken out

    @property
    def has_day(self) -> bool:
        return (self.day_offset is not None or self.weekday is not None
                or self.day_of_month is not None)

    @property
    def any(self) -> bool:
        return (self.has_day or self.hour is not None or self.slot is not None or self.ambiguous
                or self.negated_only)


def _mark(j: str, phrases: Iterable[str], marker: str, prefix: bool = False) -> str:
    """Replace each phrase (or each word starting with it) by a marker token such as "@d1"."""
    for p in phrases:
        j = re.sub(" " + re.escape(p) + (r"\S* " if prefix else " "), f" {marker} ", j)
        j = re.sub(" " + re.escape(p) + (r"\S* " if prefix else " "), f" {marker} ", j)  # overlaps
    return j


def _extract_when(j: str) -> _When:
    out = _When()
    j, _ = _cut(j, _GREETINGS)

    # ---- relative days: "3 din baad", "teen din baad", "in 2 days"
    offsets: set[int] = set()
    for rx in _REL_DAYS_RE:
        for m in rx.finditer(j):
            raw = m.group(1)
            n = int(raw) if raw.isdigit() else _NUM_WORDS[raw]
            if 0 <= n <= 14:
                offsets.add(n)
        j = rx.sub(" ", j)

    # ---- day words and weekday names become markers, longest phrase first
    for value, words, stems in ((2, _DAY_2, _DAY_2_TA), (1, _DAY_1, _DAY_1_TA), (0, _DAY_0, _DAY_0_TA)):
        j = _mark(j, words, f"@d{value}")
        j = _mark(j, stems, f"@d{value}", prefix=True)
    for wd, words, stems in _WEEKDAYS:
        j = _mark(j, words, f"@w{wd}")
        j = _mark(j, stems, f"@w{wd}", prefix=True)

    # ---- a refused day ("kal nahi, parso") is dropped; the other day stands
    refused = {m.group(1) for rx in (_DAY_NEG_AFTER, _DAY_NEG_BEFORE) for m in rx.finditer(j)}
    said = set(re.findall(r"@[dw]\d+", j))
    wanted = said - refused
    offsets |= {int(t[2:]) for t in wanted if t[1] == "d"}
    weekdays = {int(t[2:]) for t in wanted if t[1] == "w"}
    out.refused = bool(refused)
    out.negated_only = out.refused and not offsets and not weekdays
    if len(offsets) == 1:
        out.day_offset = offsets.pop()
    elif len(offsets) > 1:
        out.ambiguous = True
    if len(weekdays) == 1:
        out.weekday = weekdays.pop()
    elif len(weekdays) > 1:
        out.ambiguous = True
    j = re.sub(r"@[dw]\d+ ", "", j)

    # ---- slot
    slots = [s for s, words, stems in _SLOT_WORDS if _has(j, words) or _contains(j, stems)]
    if len(slots) == 1:
        out.slot = slots[0]
    elif len(slots) > 1:
        out.ambiguous = True

    # ---- hour (24 h)
    m = _HOUR_RE.search(j)
    if m:
        h, unit = int(m.group(1)), m.group(3)
        night = _has(j, _NIGHT) or _contains(j, _NIGHT_TA)
        if unit in ("pm", "p m"):
            h = h % 12 + 12 if h <= 12 else h
        elif unit in ("am", "a m"):
            h = h % 12 if h <= 12 else h
        elif h < 12:
            if out.slot in ("afternoon", "evening") or night:
                h += 12
            elif out.slot is None and 1 <= h <= 7:
                h += 12          # "5 baje" with no slot: couriers do not come at 5 in the morning
        if 0 <= h <= 23:
            out.hour = h
        j = j[: m.start()] + " " + j[m.end():]

    # ---- day of month
    for rx in _DOM_RE:
        m = rx.search(j)
        if m and 1 <= int(m.group(1)) <= 31:
            out.day_of_month = int(m.group(1))
            j = j[: m.start()] + " " + j[m.end():]
            break
    if out.day_of_month is None:
        m = _ORDINAL_RE.search(j)
        if m and 1 <= int(m.group(1)) <= 31:
            out.day_of_month = int(m.group(1))
            out.ordinal_only = True
            j = j[: m.start()] + " " + j[m.end():]
    out.rest = j.split()
    return out


# ============================================================================ yes / no
def _yes_no(j: str) -> tuple[Optional[str], bool]:
    """(intent or None, bare). `bare` is True when the message holds nothing but the yes/no."""
    tokens = j.split()
    if not tokens:
        return None, False

    def kind(tok: str) -> str:
        if tok in _NO or any(tok.startswith(s) for s in _NO_TA):
            return "no"
        if tok in _YES_STRONG or any(tok.startswith(s) for s in _YES_STRONG_TA):
            return "yes"
        if tok in _YES_SOFT or any(tok.startswith(s) for s in _YES_SOFT_TA):
            return "soft"
        if tok in _YESNO_FILLER:
            return "filler"
        return "other"

    kinds = [kind(t) for t in tokens]
    bare = "other" not in kinds
    if "no" in kinds:
        if "yes" in kinds:
            return None, False                 # "no ... yes": cannot tell
        return "deny", bare                    # "not correct", "sahi nahi hai", "nahi"
    if "yes" in kinds or "soft" in kinds:
        return "confirm", bare
    return None, False


# ============================================================================ parse
_PRIORITY = ["discount_ask", "rto", "prepaid", "address_update", "reattempt", "off_topic"]


def parse(text: str, context: ParseContext) -> ParsedTurn:
    """Rules for one customer message. See the module docstring for what `confident` means."""
    expecting = context.expecting
    j = _joined(text)

    # ---- cues that are always reported
    has_stop = _stop_cue(j, expecting)
    hard_insult = _has(j, _INSULT_WORDS) or _contains(j, _INSULT_TA)
    soft_insult = _has(j, _INSULT_SOFT) or _contains(j, _INSULT_SOFT_TA)

    # ---- intents other than address
    when = _extract_when(j)
    discount = _has(j, _DISCOUNT) or _contains(j, _DISCOUNT_TA)
    rto_negated = any(rx.search(j) for rx in _RTO_NEGATED_RE)
    rto_strong = (not rto_negated and (_has(j, _RTO_STRONG) or _contains(j, _RTO_STRONG_TA)
                                       or any(rx.search(j) for rx in _RTO_STRONG_RE)))
    rto_weak = not rto_negated and (_has(j, _RTO_WEAK) or _starts(j, _RTO_WEAK_TA))
    if rto_weak and not rto_strong and when.refused and when.has_day:
        rto_weak = False      # "நாளைக்கு வேண்டாம், நாளை மறுநாள் வாங்க": the day is refused, not the order
    prepaid = (
        _has(j, _PREPAID_DIRECT) or _contains(j, _PREPAID_DIRECT_TA)
        or ((_has(j, _ONLINE) or _contains(j, _ONLINE_TA)) and (_has(j, _PAY) or _contains(j, _PAY_TA)))
    )
    prepaid_negated = prepaid and any(rx.search(j) for rx in _PREPAID_NEGATED_RE)
    off_topic = _has(j, _OFFTOPIC) or _contains(j, _OFFTOPIC_TA)
    want = (_has(j, _WANT) or _starts(j, _WANT_TA)) and not (rto_strong or rto_weak)
    deliver = want or _has(j, _DELIVER) or _starts(j, _DELIVER_TA)

    # ---- a day word alone is a request only as a short answer to "which day?"
    day_only = when.has_day and when.slot is None and when.hour is None and not when.ambiguous
    small_talk_day = False
    if day_only and not deliver:
        leftover = [t for t in when.rest if t not in _DAY_FILLER]
        asked = expecting == "slot" or context.open_action == "reattempt"
        if not ((asked and len(leftover) <= 1) or (expecting == "choice" and not leftover)):
            small_talk_day = True              # "aaj mausam kitna kharab hai": books nothing
            when.day_offset = when.weekday = when.day_of_month = None
            when.ordinal_only = False

    # ---- complaint or abuse: a quality word next to a clear request is a complaint
    has_request = rto_strong or rto_weak or (prepaid and not prepaid_negated) or when.has_day \
        or when.slot is not None
    about_product = _has(j, _PRODUCT) or _contains(j, _PRODUCT_TA)
    has_insult = hard_insult or (soft_insult and not has_request and not about_product)
    product_complaint = soft_insult and not hard_insult and not has_request and about_product

    # ---- address
    addr = _extract_address(text, expecting, j)
    expects_address = expecting in ("address", "pincode", "landmark")
    address_signal = (
        addr.keyword_pin or addr.landmark_cue or addr.address_word or addr.pincode is not None
        or (expects_address and bool(addr.candidates))
    )
    other_intent = discount or rto_strong or rto_weak or prepaid or off_topic or has_stop or has_insult
    if not address_signal and expects_address and not other_intent and not when.any:
        # A free-text reply to "send your address" / "send a landmark".
        address_signal = addr.line1 is not None or addr.landmark is not None
    if address_signal and when.ordinal_only:
        when.day_of_month, when.ordinal_only = None, False   # "2nd", "4th" inside an address

    matched: list[str] = []
    if discount:
        matched.append("discount_ask")
    if rto_strong or rto_weak:
        matched.append("rto")
    if prepaid and not prepaid_negated:
        matched.append("prepaid")
    if address_signal:
        matched.append("address_update")
    if when.any:
        matched.append("reattempt")
    if off_topic:
        matched.append("off_topic")
    # "What is the score today?" names a day but asks for nothing: off-topic only.
    if off_topic and "reattempt" in matched and when.slot is None and when.hour is None and not deliver:
        matched.remove("reattempt")

    result = ParsedTurn(
        has_stop_cue=bool(has_stop),
        has_insult=bool(has_insult),
        parser="rules",
        prompt_version=RULES_VERSION,
    )

    def fill_when() -> None:
        result.day_offset, result.weekday = when.day_offset, when.weekday
        result.day_of_month, result.hour, result.slot = when.day_of_month, when.hour, when.slot

    def fill_address() -> None:
        result.line1, result.landmark, result.pincode = addr.line1, addr.landmark, addr.pincode
        result.pincode_candidates = list(addr.candidates)

    if "reattempt" in matched:
        fill_when()
    if "address_update" in matched:
        fill_address()

    # ---- hostility and opt-out come first
    if has_insult:
        result.intent, result.confident, result.route_reason = "abuse", True, "insult_cue"
        return result
    if has_stop:
        result.intent, result.confident, result.route_reason = "stop", True, "stop_cue"
        return result

    if len(matched) > 1:
        result.intent = next(i for i in _PRIORITY if i in matched)   # type: ignore[assignment]
        result.confident = False
        result.route_reason = "multiple_intents:" + "+".join(matched)
        return result

    if len(matched) == 1:
        intent = matched[0]
        result.intent = intent   # type: ignore[assignment]
        if intent == "reattempt":
            ok = (when.has_day or when.slot is not None) and not when.ambiguous and not when.negated_only
            reason = "reattempt_fields" if ok else (
                "reattempt_ambiguous_day_or_slot" if when.ambiguous else
                "reattempt_day_refused" if when.negated_only else "reattempt_hour_only")
            if ok and day_only and ("?" in text or (expecting == "choice" and not deliver)):
                ok, reason = False, "reattempt_day_only_unsure"
            result.confident = ok
            result.route_reason = reason
        elif intent == "address_update":
            has_part = bool(addr.line1 or addr.landmark or addr.pincode)
            lone_number = not (addr.line1 or addr.landmark or addr.keyword_pin)
            if has_part and lone_number:
                ok = expecting in ("pincode", "address")     # "Sorry, 411021 hai"
            elif has_part:
                ok = True
            else:
                # Only a wrong-length number: clear enough when a pincode was asked for.
                ok = bool(addr.candidates) and expecting in ("pincode", "address")
            result.confident = ok
            result.route_reason = "address_parts" if ok else "address_no_parts"
        elif intent == "rto":
            # "nahi chahiye" right after a yes/no question may only reject the proposal.
            ok = rto_strong or expecting != "confirm"
            result.confident = ok
            result.route_reason = "rto_cue" if ok else "rto_weak_cue_at_confirm"
        else:
            result.confident = True
            result.route_reason = intent + "_cue"
        return result

    # ---- cues that were seen and set aside: nothing is guessed, the LLM step decides
    for seen, why in ((small_talk_day, "day_word_without_request"),
                      (product_complaint, "product_complaint_without_request"),
                      (prepaid_negated, "prepaid_negated"), (rto_negated, "rto_negated")):
        if seen:
            result.intent, result.confident, result.route_reason = "unclear", False, why
            return result

    # ---- nothing but yes / no / "I want it"
    yn, bare = _yes_no(j)
    if yn and (expecting == "confirm" or not want):
        result.intent = yn   # type: ignore[assignment]
        result.confident = bare and expecting is not None
        result.route_reason = "bare_yes_no" if bare else "yes_no_with_other_words"
        if bare and expecting is None:
            result.route_reason = "yes_no_without_question"
        return result
    if want:
        result.intent, result.confident = "reattempt", False
        result.route_reason = "reattempt_no_day_or_slot"
        return result

    result.intent, result.confident, result.route_reason = "unclear", False, "no_rule_matched"
    return result
