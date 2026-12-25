"""Language detection in code (no model call).

Order of decision:
1. Any Tamil letter      -> "ta"
2. Any Devanagari letter -> "hi"
3. Latin text with a romanised-Hindi word -> "hinglish"
4. Latin text with clear English wording  -> "en"
5. Otherwise (short or neutral text: "ok", "STOP", digits, an address made of
   names and numbers) -> keep `current`, or "en" when nothing is known yet.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Optional

from app.engine.types import Language

# Letters only: digits (U+0966-096F, U+0BE6-0BEF) and the danda (U+0964/5) do not decide.
_TAMIL_LETTER = re.compile(r"[\u0b82-\u0be5\u0bf0-\u0bff]")
_DEVANAGARI_LETTER = re.compile(r"[\u0900-\u0963\u0970-\u097f]")
_LATIN_WORD = re.compile(r"[a-z]+")

# Romanised-Hindi words. Words that are also common English ("main", "to", "hi", "the",
# "is", "do", "me", "par", "log", "band", "mat", "ho", "le", "pin") are left out on purpose.
HINGLISH_WORDS: frozenset[str] = frozenset(
    """
    hai hain hoon hun hu tha thi nahi nahin nhi kal parso parson aaj subah shaam dopahar
    theek thik haan hanji ji galat sahi paas chahiye karo kar karna kya kyun kyu kyon
    mein pe ghar bhej bhejo bhejna bhejiye wapas wapis tum aap mera meri mere mujhe maine
    hum humne baje tarikh din baad abhi phir pehle toh lunga lungi karta karti sakta sakti
    jao aao aana bhaiya bhai kaun kab kahan kaise jeeta ek accha acha batao pagal bekaar
    bekar dimaag khao baar kiya liya diya dena dedo lena lelo ka ki ke ko se aur ya lekin
    magar bhi nahi abhi kuch koi yeh ye woh wo isko usko hoga hogi raha rahi rahe gaya gayi
    paisa paise rupaye chalega bilkul zaroor jaldi der wala wali samne nazdeek pata
    sham subha dopeher dopehar thoda milega milegi kam rakh dunga dungi deta deti zaroorat
    zarurat mangwaya yaar bahut kitna naya likho kharab mausam teen peeche saamne aage
    """.split()
)

# Words that never change the language on their own.
NEUTRAL_WORDS: frozenset[str] = frozenset(
    """
    ok okay yes no stop sorry hi hello thanks thank correct pin pincode landmark near
    flat house plot sector block road street lane cross nagar colony apartments apartment
    upi link online cash cancel order address phone discount refund unsubscribe
    """.split()
)

# Common English words. Two or more of these are needed to move a conversation to "en".
ENGLISH_WORDS: frozenset[str] = frozenset(
    """
    the a an is are was were am be been it its this that these those i you we they he she
    my your our me us them and or but if so not never dont didnt cant wont will would can
    could should shall may please want need have has had do does did give send deliver
    delivery come bring take return back again tomorrow today day after before in on at
    to for of from with by what when where which who why how there here now then later
    morning afternoon evening night works work good bad wrong right missing full instead
    pay paid payment score recommend people time wasting company worst go hell anymore
    ordered travelling missed call any some all only just also very much more about get
    got accept still out home was out of town
    """.split()
)


def _latin_words(text: str) -> list[str]:
    lowered = unicodedata.normalize("NFKC", text).lower().replace("'", "").replace("\u2019", "")
    return _LATIN_WORD.findall(lowered)


def detect_language(text: str, current: Optional[Language]) -> Language:
    """Return the language of `text`; keep `current` when the text gives no clear signal."""
    if _TAMIL_LETTER.search(text):
        return "ta"
    if _DEVANAGARI_LETTER.search(text):
        return "hi"

    words = _latin_words(text)
    if any(w in HINGLISH_WORDS for w in words):
        return "hinglish"

    english_hits = sum(1 for w in words if w in ENGLISH_WORDS and w not in NEUTRAL_WORDS)
    if current is None:
        return "en"
    if english_hits >= 2:
        return "en"
    return current
