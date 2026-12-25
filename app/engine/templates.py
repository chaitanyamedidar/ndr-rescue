"""Fixed reply templates. The agent only ever sends text from this file.

Safety rules every template follows:
- no promise or offer of a price cut, money back or any compensation;
- "scheduled" / "we will try", never a guaranteed delivery;
- one question per message; confirm_* ends in a yes/no question.

render() raises KeyError for an unknown template id, an unknown language or a missing slot.
"""
from __future__ import annotations

import datetime
from typing import Any

from app.engine.types import Language, Slot

TEMPLATE_VERSION = "templates-v2"
LANGUAGES: tuple[Language, ...] = ("en", "hinglish", "hi", "ta")

# ----------------------------------------------------------------------------- day and slot words
_WEEKDAYS = {
    "en": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
    "hi": ["सोम", "मंगल", "बुध", "गुरु", "शुक्र", "शनि", "रवि"],
    "ta": ["திங்கள்", "செவ்வாய்", "புதன்", "வியாழன்", "வெள்ளி", "சனி", "ஞாயிறு"],
}
_MONTHS = {
    "en": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
    "hi": ["जनवरी", "फ़रवरी", "मार्च", "अप्रैल", "मई", "जून", "जुलाई", "अगस्त", "सितंबर",
           "अक्टूबर", "नवंबर", "दिसंबर"],
    "ta": ["ஜனவரி", "பிப்ரவரி", "மார்ச்", "ஏப்ரல்", "மே", "ஜூன்", "ஜூலை", "ஆகஸ்ட்",
           "செப்டம்பர்", "அக்டோபர்", "நவம்பர்", "டிசம்பர்"],
}
_RELATIVE = {
    "en": {0: "today", 1: "tomorrow", 2: "day after tomorrow"},
    "hinglish": {0: "aaj", 1: "kal", 2: "parso"},
    "hi": {0: "आज", 1: "कल", 2: "परसों"},
    "ta": {0: "இன்று", 1: "நாளை", 2: "நாளை மறுநாள்"},
}
_SLOTS = {
    "en": {"morning": "morning", "afternoon": "afternoon", "evening": "evening"},
    "hinglish": {"morning": "subah", "afternoon": "dopahar", "evening": "shaam"},
    "hi": {"morning": "सुबह", "afternoon": "दोपहर", "evening": "शाम"},
    "ta": {"morning": "காலை", "afternoon": "மதியம்", "evening": "மாலை"},
}


def _check_language(language: str) -> None:
    if language not in LANGUAGES:
        raise KeyError(f"unknown language: {language!r}")


def format_day(d: datetime.date, today: datetime.date, language: Language) -> str:
    """A human phrase for a date, e.g. en "tomorrow (Sat 26 Dec)", hinglish "kal (Sat 26 Dec)"."""
    _check_language(language)
    names = "en" if language == "hinglish" else language
    if names == "en":
        plain = f"{_WEEKDAYS['en'][d.weekday()]} {d.day} {_MONTHS['en'][d.month - 1]}"
    else:
        plain = f"{_WEEKDAYS[names][d.weekday()]}, {d.day} {_MONTHS[names][d.month - 1]}"
    relative = _RELATIVE[language].get((d - today).days)
    return f"{relative} ({plain})" if relative else plain


def format_slot(slot: Slot, language: Language) -> str:
    """The slot word in the language, e.g. hinglish "shaam"."""
    _check_language(language)
    return _SLOTS[language][slot]


# ----------------------------------------------------------------------------- derived slots
_NEAR = {"en": "near {x}", "hinglish": "{x} ke paas", "hi": "{x} के पास", "ta": "{x} அருகில்"}

# ask_pincode: the `reason` slot is a short code from the validator. Unknown text is used as given.
_PIN_REASON = {
    "en": {
        "not 6 digits": "That pincode is not 6 digits. ",
        "not serviceable": "Sorry, we are not able to deliver to that pincode. ",
        "missing": "",
    },
    "hinglish": {
        "not 6 digits": "Yeh pincode 6 digit ka nahi hai. ",
        "not serviceable": "Sorry, is pincode par hum delivery nahi kar paate. ",
        "missing": "",
    },
    "hi": {
        "not 6 digits": "यह पिनकोड 6 अंकों का नहीं है। ",
        "not serviceable": "क्षमा करें, इस पिनकोड पर हम डिलीवरी नहीं कर पाते। ",
        "missing": "",
    },
    "ta": {
        "not 6 digits": "அந்த பின்கோடு 6 இலக்கங்கள் இல்லை. ",
        "not serviceable": "மன்னிக்கவும், அந்த பின்கோடுக்கு எங்களால் டெலிவரி செய்ய இயலாது. ",
        "missing": "",
    },
}


class _Values(dict):
    """Slot lookup for str.format_map. Derived values are built on demand; a missing or None
    slot raises KeyError (landmark is the one optional slot)."""

    def __init__(self, language: Language, slots: dict[str, Any]) -> None:
        super().__init__()
        self._language = language
        self._slots = slots

    def _need(self, name: str) -> Any:
        value = self._slots.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            raise KeyError(name)
        return value

    def _day(self, name: str) -> str:
        value = self._need(name)
        if isinstance(value, datetime.datetime):
            value = value.date()
        if isinstance(value, datetime.date):
            return format_day(value, self._need("today"), self._language)
        return str(value)

    def __missing__(self, key: str) -> str:
        lang = self._language
        if key == "day":
            return self._day("date")
        if key == "requested_day":
            return self._day("requested_date")
        if key == "slot":
            value = self._need("slot")
            return _SLOTS[lang].get(value, str(value))
        if key == "address":
            parts = [str(self._need("line1")).strip()]
            landmark = self._slots.get("landmark")
            if landmark and str(landmark).strip():
                parts.append(_NEAR[lang].format(x=str(landmark).strip()))
            return ", ".join(parts) + " - " + str(self._need("pincode")).strip()
        if key == "reason_text":
            reason = str(self._need("reason")).strip()
            table = _PIN_REASON[lang]
            if reason.lower() in table:
                return table[reason.lower()]
            return reason.rstrip(".") + ". "
        return str(self._need(key))


# ----------------------------------------------------------------------------- the templates
_STOP_NOTE = {
    "en": " (Reply STOP to opt out.)",
    "hinglish": " (Message band karne ke liye STOP bhejein.)",
    "hi": " (संदेश बंद करने के लिए STOP भेजें।)",
    "ta": " (செய்திகளை நிறுத்த STOP என அனுப்பவும்.)",
}
_HELLO = {
    "en": "Hi, this is {brand} delivery support. ",
    "hinglish": "Namaste, yeh {brand} delivery support hai. ",
    "hi": "नमस्ते, यह {brand} डिलीवरी सहायता है। ",
    "ta": "வணக்கம், இது {brand} டெலிவரி உதவி மையம். ",
}
_YESNO = {
    "en": " Reply YES or NO.",
    "hinglish": " HAAN ya NAHI mein jawab dein.",
    "hi": " हाँ या नहीं में जवाब दें।",
    "ta": " ஆம் அல்லது இல்லை என பதிலளிக்கவும்.",
}


def _opening(bodies: dict[str, str]) -> dict[str, str]:
    return {lang: _HELLO[lang] + body + _STOP_NOTE[lang] for lang, body in bodies.items()}


def _yes_no(bodies: dict[str, str]) -> dict[str, str]:
    return {lang: body + _YESNO[lang] for lang, body in bodies.items()}


_TEMPLATES: dict[str, dict[str, str]] = {
    # ---- opening message per reason code
    "open_CUSTOMER_NOT_REACHABLE": _opening({
        "en": "We tried to deliver your {item} but could not reach you. Which day and time "
              "should we try again - morning, afternoon or evening?",
        "hinglish": "Humne aapka {item} deliver karne ki koshish ki, lekin aapse sampark nahi ho "
                    "paya. Dobara kis din aur kis time aayein - subah, dopahar ya shaam?",
        "hi": "हमने आपका {item} पहुँचाने की कोशिश की, लेकिन आपसे संपर्क नहीं हो पाया। हम दोबारा "
              "किस दिन और किस समय आएँ - सुबह, दोपहर या शाम?",
        "ta": "உங்கள் {item} டெலிவரி செய்ய முயன்றோம், ஆனால் உங்களைத் தொடர்பு கொள்ள முடியவில்லை. "
              "மீண்டும் எந்த நாள், எந்த நேரத்தில் வரலாம் - காலை, மதியம் அல்லது மாலை?",
    }),
    "open_ADDRESS_ISSUE": _opening({
        "en": "Our courier could not find the address for your {item}. Please send your "
              "house/flat number, a nearby landmark and your 6-digit pincode.",
        "hinglish": "Hamare courier ko aapke {item} ka address nahi mila. Kripya apna house/flat "
                    "number, paas ka landmark aur 6 digit ka pincode bhejein.",
        "hi": "हमारे कूरियर को आपके {item} का पता नहीं मिल पाया। कृपया अपना मकान/फ्लैट नंबर, "
              "पास का लैंडमार्क और 6 अंकों का पिनकोड भेजें।",
        "ta": "உங்கள் {item} டெலிவரிக்கான முகவரியை எங்கள் கூரியரால் கண்டுபிடிக்க முடியவில்லை. "
              "உங்கள் வீடு/ஃபிளாட் எண், அருகிலுள்ள அடையாள இடம் மற்றும் 6 இலக்க பின்கோடு "
              "ஆகியவற்றை அனுப்பவும்.",
    }),
    "open_FUTURE_DELIVERY_REQUESTED": _opening({
        "en": "You asked us to bring your {item} at a later time. Which day and time suits "
              "you - morning, afternoon or evening?",
        "hinglish": "Aapne apna {item} baad mein mangwane ko kaha tha. Aapko kaun sa din aur time "
                    "theek rahega - subah, dopahar ya shaam?",
        "hi": "आपने अपना {item} बाद में मँगवाने को कहा था। आपको किस दिन और किस समय सुविधा होगी - "
              "सुबह, दोपहर या शाम?",
        "ta": "உங்கள் {item} பின்னர் டெலிவரி செய்யுமாறு கேட்டிருந்தீர்கள். எந்த நாள், எந்த நேரம் "
              "உங்களுக்கு வசதி - காலை, மதியம் அல்லது மாலை?",
    }),
    "open_CUSTOMER_REFUSED": _opening({
        "en": "Our courier noted that your {item} was not accepted. Do you still want it (we "
              "can schedule a new delivery), or should we return it?",
        "hinglish": "Courier ke hisaab se aapka {item} accept nahi hua. Kya aapko yeh ab bhi "
                    "chahiye (hum nayi delivery schedule kar denge), ya hum ise wapas bhej dein?",
        "hi": "कूरियर के अनुसार आपका {item} स्वीकार नहीं किया गया। क्या आप इसे अब भी चाहते हैं "
              "(हम नई डिलीवरी तय कर देंगे), या हम इसे वापस भेज दें?",
        "ta": "உங்கள் {item} ஏற்றுக்கொள்ளப்படவில்லை என்று கூரியர் தெரிவித்துள்ளார். உங்களுக்கு "
              "இது இன்னும் வேண்டுமா (புதிய டெலிவரி ஏற்பாடு செய்கிறோம்), அல்லது திருப்பி "
              "அனுப்பிவிடலாமா?",
    }),
    "open_COD_NOT_READY": _opening({
        "en": "The cash payment for your {item} could not be completed at the door. Would you "
              "like to pay online, or pick a new delivery time?",
        "hinglish": "Aapke {item} ka cash payment delivery ke time nahi ho paya. Kya aap online "
                    "pay karna chahenge, ya delivery ka naya time chunenge?",
        "hi": "आपके {item} का नकद भुगतान डिलीवरी के समय नहीं हो पाया। क्या आप ऑनलाइन भुगतान करना "
              "चाहेंगे, या डिलीवरी का नया समय चुनेंगे?",
        "ta": "உங்கள் {item} டெலிவரியின் போது ரொக்கப் பணம் செலுத்த முடியவில்லை. ஆன்லைனில் பணம் "
              "செலுத்த விரும்புகிறீர்களா, அல்லது புதிய டெலிவரி நேரம் தேர்வு செய்கிறீர்களா?",
    }),
    # ---- confirm-back (always ends in a yes/no question)
    "confirm_reattempt": _yes_no({
        "en": "To confirm: we will try delivery again on {day}, {slot}. Is that right?",
        "hinglish": "Confirm karne ke liye: hum {day}, {slot} ko dobara delivery ki koshish "
                    "karenge. Kya yeh sahi hai?",
        "hi": "पुष्टि के लिए: हम {day}, {slot} को दोबारा डिलीवरी की कोशिश करेंगे। क्या यह सही है?",
        "ta": "உறுதிப்படுத்த: {day}, {slot} மீண்டும் டெலிவரி செய்ய முயற்சிப்போம். இது சரியா?",
    }),
    "counter_sunday": _yes_no({
        "en": "Sorry, {requested_day} is not possible - we do not deliver on Sundays and can "
              "only schedule within the next 3 days. We can try on {day}, {slot} instead. "
              "Is that OK?",
        "hinglish": "Sorry, {requested_day} ko possible nahi hai - Sunday ko delivery nahi hoti "
                    "aur hum sirf agle 3 din ke andar hi schedule kar sakte hain. Hum {day}, "
                    "{slot} ko koshish kar sakte hain. Kya yeh theek hai?",
        "hi": "क्षमा करें, {requested_day} को संभव नहीं है - रविवार को डिलीवरी नहीं होती और हम "
              "केवल अगले 3 दिनों के भीतर ही समय तय कर सकते हैं। हम {day}, {slot} को कोशिश कर "
              "सकते हैं। क्या यह ठीक है?",
        "ta": "மன்னிக்கவும், {requested_day} அன்று இயலாது - ஞாயிற்றுக்கிழமைகளில் டெலிவரி இல்லை, "
              "மேலும் அடுத்த 3 நாட்களுக்குள் மட்டுமே நேரம் ஒதுக்க முடியும். அதற்குப் பதிலாக "
              "{day}, {slot} முயற்சிக்கலாம். இது சரியா?",
    }),
    "confirm_address": _yes_no({
        "en": "To confirm, your address is: {address}. Is that right?",
        "hinglish": "Confirm karne ke liye, aapka address: {address}. Kya yeh sahi hai?",
        "hi": "पुष्टि के लिए, आपका पता: {address}। क्या यह सही है?",
        "ta": "உறுதிப்படுத்த, உங்கள் முகவரி: {address}. இது சரியா?",
    }),
    "confirm_prepaid": _yes_no({
        "en": "To confirm: you would like to pay online instead of cash, and we should send "
              "you a payment link. Is that right?",
        "hinglish": "Confirm karne ke liye: aap cash ki jagah online pay karna chahte hain aur "
                    "hum aapko payment link bhejein. Kya yeh sahi hai?",
        "hi": "पुष्टि के लिए: आप नकद की जगह ऑनलाइन भुगतान करना चाहते हैं और हम आपको भुगतान लिंक "
              "भेजें। क्या यह सही है?",
        "ta": "உறுதிப்படுத்த: ரொக்கத்திற்குப் பதிலாக ஆன்லைனில் செலுத்த விரும்புகிறீர்கள், "
              "நாங்கள் கட்டண இணைப்பை அனுப்ப வேண்டும். இது சரியா?",
    }),
    "confirm_rto": _yes_no({
        "en": "To confirm: you do not want this order and we should send it back to the "
              "seller. Is that right?",
        "hinglish": "Confirm karne ke liye: aapko yeh order nahi chahiye aur hum ise seller ko "
                    "wapas bhej dein. Kya yeh sahi hai?",
        "hi": "पुष्टि के लिए: आपको यह ऑर्डर नहीं चाहिए और हम इसे विक्रेता को वापस भेज दें। "
              "क्या यह सही है?",
        "ta": "உறுதிப்படுத்த: இந்த ஆர்டர் உங்களுக்கு வேண்டாம், அதை விற்பனையாளருக்குத் திருப்பி "
              "அனுப்ப வேண்டும். இது சரியா?",
    }),
    # ---- ask for one missing part
    "ask_slot": {
        "en": "Which day and time should we try delivery - morning, afternoon or evening?",
        "hinglish": "Hum delivery ke liye kis din aur kis time aayein - subah, dopahar ya shaam?",
        "hi": "हम डिलीवरी के लिए किस दिन और किस समय आएँ - सुबह, दोपहर या शाम?",
        "ta": "எந்த நாள், எந்த நேரத்தில் டெலிவரிக்கு வரலாம் - காலை, மதியம் அல்லது மாலை?",
    },
    "ask_address": {
        "en": "Please send your full address: house/flat number, street or area, a nearby "
              "landmark and 6-digit pincode.",
        "hinglish": "Kripya apna poora address bhejein: house/flat number, gali ya area, paas ka "
                    "landmark aur 6 digit ka pincode.",
        "hi": "कृपया अपना पूरा पता भेजें: मकान/फ्लैट नंबर, गली या इलाका, पास का लैंडमार्क और "
              "6 अंकों का पिनकोड।",
        "ta": "உங்கள் முழு முகவரியை அனுப்பவும்: வீடு/ஃபிளாட் எண், தெரு அல்லது பகுதி, அருகிலுள்ள "
              "அடையாள இடம் மற்றும் 6 இலக்க பின்கோடு.",
    },
    "ask_pincode": {
        "en": "{reason_text}Please check and send the correct 6-digit pincode.",
        "hinglish": "{reason_text}Kripya check karke sahi 6 digit ka pincode bhejein.",
        "hi": "{reason_text}कृपया जाँचकर सही 6 अंकों का पिनकोड भेजें।",
        "ta": "{reason_text}சரிபார்த்து சரியான 6 இலக்க பின்கோடை அனுப்பவும்.",
    },
    "ask_landmark": {
        "en": "Could you share a nearby landmark (for example a shop, school or temple)?",
        "hinglish": "Kya aap paas ka koi landmark bata sakte hain (jaise dukaan, school ya mandir)?",
        "hi": "क्या आप पास का कोई लैंडमार्क बता सकते हैं (जैसे दुकान, स्कूल या मंदिर)?",
        "ta": "அருகிலுள்ள ஒரு அடையாள இடத்தைச் சொல்ல முடியுமா (உதாரணமாக கடை, பள்ளி அல்லது கோயில்)?",
    },
    # ---- after a successful write
    "done_reattempt": {
        "en": "Done. Your delivery is scheduled for {day}, {slot}. We will try to reach you then.",
        "hinglish": "Ho gaya. Aapki delivery {day}, {slot} ke liye schedule ho gayi hai. Hum us "
                    "time aapse sampark karne ki koshish karenge.",
        "hi": "हो गया। आपकी डिलीवरी {day}, {slot} के लिए तय कर दी गई है। हम उस समय आपसे संपर्क "
              "करने की कोशिश करेंगे।",
        "ta": "முடிந்தது. உங்கள் டெலிவரி {day}, {slot} திட்டமிடப்பட்டுள்ளது. அப்போது உங்களைத் "
              "தொடர்பு கொள்ள முயற்சிப்போம்.",
    },
    "done_address": {
        "en": "Thank you. Your address has been updated and we will try delivery again.",
        "hinglish": "Dhanyavaad. Aapka address update ho gaya hai aur hum dobara delivery ki "
                    "koshish karenge.",
        "hi": "धन्यवाद। आपका पता अपडेट कर दिया गया है और हम दोबारा डिलीवरी की कोशिश करेंगे।",
        "ta": "நன்றி. உங்கள் முகவரி புதுப்பிக்கப்பட்டது; மீண்டும் டெலிவரி செய்ய முயற்சிப்போம்.",
    },
    "done_prepaid": {
        "en": "Noted. A payment link will be sent to you shortly.",
        "hinglish": "Theek hai. Payment link aapko jald bheja jayega.",
        "hi": "ठीक है। भुगतान लिंक आपको जल्द भेजा जाएगा।",
        "ta": "சரி. கட்டண இணைப்பு விரைவில் உங்களுக்கு அனுப்பப்படும்.",
    },
    "done_rto": {
        "en": "Done. Your order has been marked for return to the seller. Nothing more is "
              "needed from you.",
        "hinglish": "Ho gaya. Aapka order seller ko wapas bhejne ke liye mark kar diya gaya hai. "
                    "Aapko aur kuch karne ki zaroorat nahi hai.",
        "hi": "हो गया। आपका ऑर्डर विक्रेता को वापसी के लिए दर्ज कर दिया गया है। आपको और कुछ करने "
              "की ज़रूरत नहीं है।",
        "ta": "முடிந்தது. உங்கள் ஆர்டர் விற்பனையாளருக்குத் திருப்பி அனுப்ப பதிவு "
              "செய்யப்பட்டுள்ளது. நீங்கள் வேறு எதுவும் செய்ய வேண்டியதில்லை.",
    },
    # ---- guard replies
    "optout_confirm": {
        "en": "You have been opted out. We will not send you any more messages about this order.",
        "hinglish": "Aapki request darj ho gayi hai. Is order ke baare mein ab aapko koi message "
                    "nahi bheja jayega.",
        "hi": "आपका अनुरोध दर्ज कर लिया गया है। इस ऑर्डर के बारे में अब आपको कोई संदेश नहीं "
              "भेजा जाएगा।",
        "ta": "உங்கள் கோரிக்கை பதிவு செய்யப்பட்டது. இந்த ஆர்டர் குறித்து இனி உங்களுக்கு எந்த "
              "செய்தியும் அனுப்பப்படாது.",
    },
    "close_polite": {
        "en": "We are sorry for the trouble. If you need any help with this order, please "
              "contact {ops_contact}. Thank you.",
        "hinglish": "Asuvidha ke liye humein khed hai. Is order mein kisi bhi madad ke liye "
                    "kripya {ops_contact} par sampark karein. Dhanyavaad.",
        "hi": "असुविधा के लिए हमें खेद है। इस ऑर्डर में किसी भी मदद के लिए कृपया {ops_contact} "
              "पर संपर्क करें। धन्यवाद।",
        "ta": "சிரமத்திற்கு வருந்துகிறோம். இந்த ஆர்டர் தொடர்பான உதவிக்கு {ops_contact} என்பதைத் "
              "தொடர்பு கொள்ளவும். நன்றி.",
    },
    "no_promise": {
        "en": "Sorry, we are not able to change the price or the charges on this order. We "
              "can schedule another delivery attempt, or arrange a return. Which would you "
              "prefer?",
        "hinglish": "Sorry, hum is order ke price ya charges mein koi badlaav nahi kar sakte. Hum "
                    "dobara delivery schedule kar sakte hain ya order wapas bhej sakte hain. "
                    "Aap kya chahenge?",
        "hi": "क्षमा करें, हम इस ऑर्डर की कीमत या शुल्क में कोई बदलाव नहीं कर सकते। हम दोबारा "
              "डिलीवरी तय कर सकते हैं या ऑर्डर वापस भेज सकते हैं। आप क्या चाहेंगे?",
        "ta": "மன்னிக்கவும், இந்த ஆர்டரின் விலை அல்லது கட்டணத்தில் எங்களால் எந்த மாற்றமும் "
              "செய்ய இயலாது. மீண்டும் டெலிவரி ஏற்பாடு செய்யலாம் அல்லது ஆர்டரைத் திருப்பி "
              "அனுப்பலாம். எதை விரும்புகிறீர்கள்?",
    },
    "steer_back": {
        "en": "Sorry, I can only help with the delivery of your order here.",
        "hinglish": "Sorry, yahan sirf aapke order ki delivery se judi madad mil sakti hai.",
        "hi": "क्षमा करें, यहाँ केवल आपके ऑर्डर की डिलीवरी से जुड़ी मदद मिल सकती है।",
        "ta": "மன்னிக்கவும், இங்கு உங்கள் ஆர்டர் டெலிவரி தொடர்பான உதவி மட்டுமே வழங்க முடியும்.",
    },
    "clarify": {
        "en": "Sorry, I did not understand that.",
        "hinglish": "Sorry, aapki baat samajh nahi aayi.",
        "hi": "क्षमा करें, आपकी बात समझ नहीं आई।",
        "ta": "மன்னிக்கவும், நீங்கள் சொன்னது புரியவில்லை.",
    },
    # The TMS could not be reached before the write: nothing is confirmed, ask for the yes again.
    "try_again": {
        "en": "Sorry, our system is busy right now and your request is not confirmed yet. "
              "Please reply YES again in a minute.",
        "hinglish": "Sorry, hamara system abhi busy hai aur aapki request abhi confirm nahi hui "
                    "hai. Kripya ek minute baad dobara HAAN bhejein.",
        "hi": "क्षमा करें, हमारा सिस्टम अभी व्यस्त है और आपका अनुरोध अभी पक्का नहीं हुआ है। "
              "कृपया एक मिनट बाद दोबारा हाँ भेजें।",
        "ta": "மன்னிக்கவும், எங்கள் சிஸ்டம் தற்போது பிஸியாக உள்ளது; உங்கள் கோரிக்கை இன்னும் "
              "உறுதி செய்யப்படவில்லை. ஒரு நிமிடம் கழித்து மீண்டும் ஆம் என அனுப்பவும்.",
    },
    "handoff_ops": {
        "en": "Thank you for your patience. Our team will follow up with you shortly.",
        "hinglish": "Aapke dhairya ke liye dhanyavaad. Hamari team jald hi aapse sampark karegi.",
        "hi": "आपके धैर्य के लिए धन्यवाद। हमारी टीम जल्द ही आपसे संपर्क करेगी।",
        "ta": "உங்கள் பொறுமைக்கு நன்றி. எங்கள் குழு விரைவில் உங்களைத் தொடர்பு கொள்ளும்.",
    },
    "reminder": {
        "en": "Reminder from {brand}: your {item} is still waiting for delivery. Please reply "
              "to our earlier message so we can schedule it.",
        "hinglish": "{brand} ki taraf se reminder: aapka {item} abhi delivery ke liye ruka hua "
                    "hai. Kripya hamare pichhle message ka jawab dein taaki hum delivery "
                    "schedule kar sakein.",
        "hi": "{brand} की ओर से याद दिलाना: आपका {item} अभी डिलीवरी के लिए रुका हुआ है। कृपया "
              "हमारे पिछले संदेश का जवाब दें ताकि हम डिलीवरी तय कर सकें।",
        "ta": "{brand} நினைவூட்டல்: உங்கள் {item} இன்னும் டெலிவரிக்காகக் காத்திருக்கிறது. "
              "டெலிவரியை ஏற்பாடு செய்ய எங்கள் முந்தைய செய்திக்கு பதிலளிக்கவும்.",
    },
}

TEMPLATE_IDS: frozenset[str] = frozenset(_TEMPLATES)

# Slots each template needs (the caller's names). `landmark` is optional in confirm_address.
REQUIRED_SLOTS: dict[str, tuple[str, ...]] = {
    "open_CUSTOMER_NOT_REACHABLE": ("brand", "item"),
    "open_ADDRESS_ISSUE": ("brand", "item"),
    "open_FUTURE_DELIVERY_REQUESTED": ("brand", "item"),
    "open_CUSTOMER_REFUSED": ("brand", "item"),
    "open_COD_NOT_READY": ("brand", "item"),
    "confirm_reattempt": ("date", "today", "slot"),
    "counter_sunday": ("requested_date", "date", "today", "slot"),
    "confirm_address": ("line1", "pincode"),
    "confirm_prepaid": (),
    "confirm_rto": (),
    "ask_slot": (),
    "ask_address": (),
    "ask_pincode": ("reason",),
    "ask_landmark": (),
    "done_reattempt": ("date", "today", "slot"),
    "done_address": (),
    "done_prepaid": (),
    "done_rto": (),
    "optout_confirm": (),
    "close_polite": ("ops_contact",),
    "no_promise": (),
    "steer_back": (),
    "clarify": (),
    "try_again": (),
    "handoff_ops": (),
    "reminder": ("brand", "item"),
}


def render(template_id: str, language: Language, **slots: Any) -> str:
    """Fill a template. KeyError on an unknown id, an unknown language or a missing slot.
    Extra slots are ignored, so the caller may pass one common set."""
    if template_id not in _TEMPLATES:
        raise KeyError(f"unknown template id: {template_id!r}")
    _check_language(language)
    return _TEMPLATES[template_id][language].format_map(_Values(language, slots))
