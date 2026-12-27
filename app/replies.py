"""Fixed customer-facing replies in English, Hinglish, Hindi and Tamil.

The agent never generates free text: the model (when enabled) only returns a
structured reading, and code picks one of these templates. That makes it
impossible for the conversation to invent a discount, a payment link or a
booking confirmation.
"""
from __future__ import annotations

from datetime import date

from .policy import SLOT_WINDOWS, format_date_en

SUPPORTED_LANGUAGES = ("en", "hinglish", "hi", "ta")

_SLOT_LABELS = {
    "en": {"morning": "morning", "afternoon": "afternoon", "evening": "evening"},
    "hinglish": {"morning": "subah", "afternoon": "dopahar", "evening": "shaam"},
    "hi": {"morning": "सुबह", "afternoon": "दोपहर", "evening": "शाम"},
    "ta": {"morning": "காலை", "afternoon": "மதியம்", "evening": "மாலை"},
}


def norm_lang(lang: str | None) -> str:
    value = (lang or "en").lower()
    return value if value in SUPPORTED_LANGUAGES else "en"


def slot_label(lang: str, slot: str) -> str:
    return _SLOT_LABELS[norm_lang(lang)].get(slot, slot)


def date_text(d: date | str) -> str:
    if isinstance(d, str):
        d = date.fromisoformat(d)
    return format_date_en(d, with_weekday=True)


def _greeting(lang: str) -> str:
    return {
        "en": "Hi",
        "hinglish": "Namaste",
        "hi": "नमस्ते",
        "ta": "வணக்கம்",
    }[lang]


def _sig(lang: str, brand_cfg) -> str:
    text = brand_cfg.signature if brand_cfg else ""
    if not text:
        return ""
    if lang == "en":
        return f"\n— {text}"
    if lang == "hinglish":
        return f"\n— {text}"
    if lang == "hi":
        return f"\n— {text}"
    return f"\n— {text}"


def initial_message(
    lang: str,
    *,
    name: str | None,
    brand: str,
    brand_cfg,
    awb: str,
    reason_code: str | None,
    remark: str | None,
    cod_amount: int,
    max_date: date,
    max_offset_days: int,
) -> str:
    lang = norm_lang(lang)
    first = (name or "").strip().split(" ")[0] if (name or "").strip() else ""
    greet = f"{_greeting(lang)} {first}" if first else _greeting(lang)
    reason = (reason_code or "").upper()
    remark_txt = (remark or "").strip().rstrip(".")
    last_day = f"{date_text(max_date)} (within {max_offset_days + 1} days)" if lang == "en" else date_text(max_date)
    if lang == "en":
        if reason == "ADDRESS_ISSUE":
            why = " — the address was incomplete" + (f" ({remark_txt})" if remark_txt else "")
            body = (
                f"{greet}, your {brand} parcel {awb} could not be delivered{why}. "
                f"Please send the full address: house/flat number, street, landmark and a 6-digit pincode. "
                f"If the address is already correct, tell us a day and time window for another attempt. "
                f"Reply STOP to opt out."
            )
        elif reason == "FUTURE_DELIVERY_REQUESTED":
            body = (
                f"{greet}, our courier could not deliver your {brand} parcel {awb} — you asked us to come later. "
                f"Which day and time window should we schedule? Reply with a day up to {last_day} and "
                f"morning (9am–1pm), afternoon (1pm–5pm) or evening (5pm–9pm). Reply STOP to opt out."
            )
        elif reason == "COD_NOT_READY":
            cash = f" of ₹{cod_amount}" if cod_amount else ""
            body = (
                f"{greet}, your {brand} parcel {awb} is cash on delivery{cash}. Since cash wasn't available, "
                f"would you like us to send a UPI/prepaid payment link, or schedule another attempt? "
                f"Reply PAY ONLINE for a payment link, or send a day up to {last_day} and "
                f"morning/afternoon/evening for another attempt. Reply STOP to opt out."
            )
        elif reason == "CUSTOMER_REFUSED":
            body = (
                f"{greet}, your {brand} parcel {awb} was refused at delivery. If that was a mistake, "
                f"we can schedule another attempt — send a day up to {last_day} and morning/afternoon/evening. "
                f"Or reply RETURN to send it back. Reply STOP to opt out."
            )
        else:
            p = f" ({remark_txt})" if remark_txt else ""
            body = (
                f"{greet}, your {brand} parcel {awb} could not be delivered{p}. "
                f"Would you like another delivery attempt? Reply with a day up to {last_day} and "
                f"morning (9am–1pm), afternoon (1pm–5pm) or evening (5pm–9pm). "
                f"You can also ask for an address update or online payment, or reply STOP to opt out."
            )
        return body + _sig(lang, brand_cfg)

    if lang == "hinglish":
        if reason == "ADDRESS_ISSUE":
            why = " — address adhoora tha" + (f" ({remark_txt})" if remark_txt else "")
            body = (
                f"{greet}, aapka {brand} parcel {awb} deliver nahi ho paya{why}. "
                f"Poora address bhejiye: house/flat number, street, landmark aur 6-digit pincode. "
                f"Agar address sahi hai toh agla attempt ke liye din aur time window bataiye. "
                f"Opt out ke liye STOP likhiye."
            )
        elif reason == "FUTURE_DELIVERY_REQUESTED":
            body = (
                f"{greet}, aapka {brand} parcel {awb} deliver nahi ho paya — aapne baad mein aane ko kaha tha. "
                f"Kaunsa din aur time window theek rahega? {last_day} tak ka din aur "
                f"subah (9am–1pm), dopahar (1pm–5pm) ya shaam (5pm–9pm) likhiye. Opt out ke liye STOP likhiye."
            )
        elif reason == "COD_NOT_READY":
            cash = f" ₹{cod_amount}" if cod_amount else ""
            body = (
                f"{greet}, aapka {brand} parcel {awb} cash on delivery{cash} hai. Cash nahi tha, "
                f"toh kya hum UPI/prepaid payment link bhejein ya phir se attempt schedule karein? "
                f"Payment link ke liye PAY ONLINE likhiye, ya {last_day} tak ka din aur "
                f"subah/dopahar/shaam likhiye. Opt out ke liye STOP likhiye."
            )
        elif reason == "CUSTOMER_REFUSED":
            body = (
                f"{greet}, aapka {brand} parcel {awb} delivery par refuse ho gaya tha. Galti thi toh hum "
                f"phir se attempt schedule kar sakte hain — {last_day} tak ka din aur subah/dopahar/shaam likhiye. "
                f"Wapas bhejne ke liye RETURN likhiye. Opt out ke liye STOP likhiye."
            )
        else:
            p = f" ({remark_txt})" if remark_txt else ""
            body = (
                f"{greet}, aapka {brand} parcel {awb} deliver nahi ho paya{p}. "
                f"Kya hum phir se delivery attempt karein? {last_day} tak ka din aur "
                f"subah (9am–1pm), dopahar (1pm–5pm) ya shaam (5pm–9pm) likhiye. "
                f"Address update ya online payment bhi bol sakte hain, ya opt out ke liye STOP likhiye."
            )
        return body + _sig(lang, brand_cfg)

    if lang == "hi":
        if reason == "ADDRESS_ISSUE":
            why = " — पता अधूरा था" + (f" ({remark_txt})" if remark_txt else "")
            body = (
                f"{greet}, आपका {brand} पार्सल {awb} डिलीवर नहीं हो सका{why}. "
                f"कृपया पूरा पता भेजिए: मकान/फ्लैट नंबर, गली, लैंडमार्क और 6 अंकों का पिनकोड. "
                f"अगर पता सही है तो दोबारा डिलीवरी के लिए दिन और समय बताइए. "
                f"मैसेज बंद करने के लिए STOP लिखिए."
            )
        elif reason == "FUTURE_DELIVERY_REQUESTED":
            body = (
                f"{greet}, आपका {brand} पार्सल {awb} डिलीवर नहीं हो सका — आपने बाद में आने के लिए कहा था. "
                f"कौन सा दिन और समय ठीक रहेगा? {last_day} तक का दिन और सुबह (9am–1pm), "
                f"दोपहर (1pm–5pm) या शाम (5pm–9pm) लिखिए. मैसेज बंद करने के लिए STOP लिखिए."
            )
        elif reason == "COD_NOT_READY":
            cash = f" ₹{cod_amount}" if cod_amount else ""
            body = (
                f"{greet}, आपका {brand} पार्सल {awb} कैश ऑन डिलीवरी{cash} है. नकद नहीं था, "
                f"तो क्या हम UPI/प्रीपेड पेमेंट लिंक भेजें या फिर से डिलीवरी तय करें? "
                f"पेमेंट लिंक के लिए PAY ONLINE लिखिए, या {last_day} तक का दिन और सुबह/दोपहर/शाम लिखिए. "
                f"मैसेज बंद करने के लिए STOP लिखिए."
            )
        elif reason == "CUSTOMER_REFUSED":
            body = (
                f"{greet}, आपका {brand} पार्सल {awb} डिलीवरी पर मना कर दिया गया था. गलती हुई हो तो हम "
                f"दोबारा डिलीवरी तय कर सकते हैं — {last_day} तक का दिन और सुबह/दोपहर/शाम लिखिए. "
                f"वापस भेजने के लिए RETURN लिखिए. मैसेज बंद करने के लिए STOP लिखिए."
            )
        else:
            p = f" ({remark_txt})" if remark_txt else ""
            body = (
                f"{greet}, आपका {brand} पार्सल {awb} डिलीवर नहीं हो सका{p}. "
                f"क्या हम दोबारा डिलीवरी का प्रयास करें? {last_day} तक का दिन और सुबह (9am–1pm), "
                f"दोपहर (1pm–5pm) या शाम (5pm–9pm) लिखिए. पता बदलवाना हो या ऑनलाइन भुगतान करना हो तो बताइए, "
                f"या मैसेज बंद करने के लिए STOP लिखिए."
            )
        return body + _sig(lang, brand_cfg)

    # Tamil
    if reason == "ADDRESS_ISSUE":
        why = " — முகவரி முழுமையாக இல்லை" + (f" ({remark_txt})" if remark_txt else "")
        body = (
            f"{greet}, உங்கள் {brand} பார்சல் {awb} டெலிவரி ஆகவில்லை{why}. "
            f"முழு முகவரியை அனுப்புங்கள்: வீடு/பிளாட் எண், தெரு, அடையாளம் மற்றும் 6 இலக்க பின்கோடு. "
            f"முகவரி சரியாக இருந்தால் மீண்டும் டெலிவரிக்கு நாள் மற்றும் நேரத்தைச் சொல்லுங்கள். "
            f"செய்திகளை நிறுத்த STOP என்று அனுப்புங்கள்."
        )
    elif reason == "FUTURE_DELIVERY_REQUESTED":
        body = (
            f"{greet}, உங்கள் {brand} பார்சல் {awb} டெலிவரி ஆகவில்லை — நீங்கள் பிறகு வரச் சொன்னீர்கள். "
            f"எந்த நாள் மற்றும் நேரம் வசதி? {last_day} வரையிலான நாள் மற்றும் காலை (9am–1pm), "
            f"மதியம் (1pm–5pm) அல்லது மாலை (5pm–9pm) என்று அனுப்புங்கள். நிறுத்த STOP."
        )
    elif reason == "COD_NOT_READY":
        cash = f" ₹{cod_amount}" if cod_amount else ""
        body = (
            f"{greet}, உங்கள் {brand} பார்சல் {awb} கேஷ் ஆன் டெலிவரி{cash}. பணம் இல்லாததால், "
            f"UPI/ப்ரீபெய்டு பணம் செலுத்த இணைப்பு அனுப்பவா அல்லது மீண்டும் டெலிவரி ஏற்பாடு செய்யவா? "
            f"இணைப்புக்கு PAY ONLINE என்று அனுப்புங்கள், அல்லது {last_day} வரை நாள் மற்றும் "
            f"காலை/மதியம்/மாலை சொல்லுங்கள். நிறுத்த STOP."
        )
    elif reason == "CUSTOMER_REFUSED":
        body = (
            f"{greet}, உங்கள் {brand} பார்சல் {awb} டெலிவரியில் மறுக்கப்பட்டது. தவறு என்றால் மீண்டும் "
            f"டெலிவரி ஏற்பாடு செய்யலாம் — {last_day} வரை நாள் மற்றும் காலை/மதியம்/மாலை அனுப்புங்கள். "
            f"திருப்பி அனுப்ப RETURN என்று அனுப்புங்கள். நிறுத்த STOP."
        )
    else:
        p = f" ({remark_txt})" if remark_txt else ""
        body = (
            f"{greet}, உங்கள் {brand} பார்சல் {awb} டெலிவரி ஆகவில்லை{p}. "
            f"மீண்டும் டெலிவரி முயற்சிக்கவா? {last_day} வரை நாள் மற்றும் காலை (9am–1pm), "
            f"மதியம் (1pm–5pm) அல்லது மாலை (5pm–9pm) அனுப்புங்கள். "
            f"முகவரி மாற்றம் அல்லது ஆன்லைன் பணம் வேண்டுமானாலும் சொல்லுங்கள். நிறுத்த STOP."
        )
    return body + _sig(lang, brand_cfg)


# ---------------------------------------------------------------------------
# Read-backs and confirmations
# ---------------------------------------------------------------------------


def readback_reattempt(
    lang: str,
    *,
    d: date | str,
    slot: str,
    adjusted: str | None = None,
) -> str:
    lang = norm_lang(lang)
    dt = date_text(d)
    sl = slot_label(lang, slot)
    win = SLOT_WINDOWS.get(slot, "")
    if lang == "en":
        note = ""
        if adjusted == "sunday":
            note = " We don't deliver on Sundays, so the nearest available day is " + dt + "."
        elif adjusted == "window":
            note = " We can only book up to 3 days ahead, so the nearest available day is " + dt + "."
        elif adjusted == "passed":
            note = " That time has already passed today, so this is the next one we can make."
        return f"To confirm: re-attempt delivery on {dt} in the {sl} ({win}).{note} Reply YES to book this."
    if lang == "hinglish":
        note = ""
        if adjusted == "sunday":
            note = f" Sunday ko delivery nahi hoti, isliye sabse kareebi din {dt} hai."
        elif adjusted == "window":
            note = f" Hum sirf 3 din aage tak book kar sakte hain, isliye sabse kareebi din {dt} hai."
        elif adjusted == "passed":
            note = " Aaj ka woh time nikal chuka hai, isliye yeh agla available slot hai."
        return f"Confirm ke liye: {dt} ko {sl} ({win}) mein re-attempt delivery.{note} Book karne ke liye YES likhiye."
    if lang == "hi":
        note = ""
        if adjusted == "sunday":
            note = f" रविवार को डिलीवरी नहीं होती, इसलिए सबसे नज़दीकी दिन {dt} है."
        elif adjusted == "window":
            note = f" हम सिर्फ़ 3 दिन आगे तक बुक कर सकते हैं, इसलिए सबसे नज़दीकी दिन {dt} है."
        elif adjusted == "passed":
            note = " आज का वह समय निकल चुका है, इसलिए यह अगला उपलब्ध समय है."
        return f"पुष्टि के लिए: {dt} को {sl} ({win}) में दोबारा डिलीवरी.{note} बुक करने के लिए YES लिखिए."
    note = ""
    if adjusted == "sunday":
        note = f" ஞாயிற்றுக்கிழமை டெலிவரி இல்லை, எனவே அருகில் உள்ள நாள் {dt}."
    elif adjusted == "window":
        note = f" நாங்கள் 3 நாட்களுக்கு மேல் முன்பதிவு செய்ய முடியாது, எனவே அருகில் உள்ள நாள் {dt}."
    elif adjusted == "passed":
        note = " இன்றைய அந்த நேரம் கடந்துவிட்டது, எனவே இது அடுத்த கிடைக்கும் நேரம்."
    return f"உறுதிப்படுத்த: {dt} அன்று {sl} ({win}) டெலிவரி.{note} பதிவு செய்ய YES என்று அனுப்புங்கள்."


def readback_address(
    lang: str,
    *,
    line1: str,
    landmark: str | None,
    city: str | None,
    pincode: str,
    ask_landmark: bool = False,
) -> str:
    lang = norm_lang(lang)
    city = city or "—"
    if lang == "en":
        mark = f"; landmark: {landmark}" if landmark else ""
        ask = " A nearby landmark helps the courier, so add one if you can." if ask_landmark else ""
        return f"To confirm, we'll update the delivery address to: {line1}{mark}; city: {city}; pincode: {pincode}.{ask} Reply YES to update the address."
    if lang == "hinglish":
        mark = f"; landmark: {landmark}" if landmark else ""
        ask = " Paas ka koi landmark ho toh woh bhi bataiye, courier ko madad milegi." if ask_landmark else ""
        return f"Confirm ke liye, delivery address update hoga: {line1}{mark}; city: {city}; pincode: {pincode}.{ask} Address update karne ke liye YES likhiye."
    if lang == "hi":
        mark = f"; लैंडमार्क: {landmark}" if landmark else ""
        ask = " पास का कोई लैंडमार्क हो तो वह भी बताइए, कुरियर को मदद मिलेगी." if ask_landmark else ""
        return f"पुष्टि के लिए, डिलीवरी पता यह होगा: {line1}{mark}; शहर: {city}; पिनकोड: {pincode}.{ask} पता बदलने के लिए YES लिखिए."
    mark = f"; அடையாளம்: {landmark}" if landmark else ""
    ask = " அருகில் அடையாளம் இருந்தால் சொல்லுங்கள், கூரியருக்கு உதவும்." if ask_landmark else ""
    return f"உறுதிப்படுத்த: புதிய டெலிவரி முகவரி: {line1}{mark}; நகரம்: {city}; பின்கோடு: {pincode}.{ask} முகவரியை மாற்ற YES என்று அனுப்புங்கள்."


def readback_prepaid(lang: str, *, cod_amount: int = 0) -> str:
    lang = norm_lang(lang)
    cash = f" (₹{cod_amount})" if cod_amount else ""
    if lang == "en":
        return (
            f"To confirm, we'll change this order{cash} from cash on delivery to prepaid and send you a "
            f"UPI payment link. Reply YES to get the payment link."
        )
    if lang == "hinglish":
        return (
            f"Confirm ke liye, hum is order{cash} ko cash on delivery se prepaid karenge aur aapko "
            f"UPI payment link bhejenge. Payment link ke liye YES likhiye."
        )
    if lang == "hi":
        return (
            f"पुष्टि के लिए, हम इस ऑर्डर{cash} को कैश ऑन डिलीवरी से प्रीपेड करेंगे और आपको "
            f"UPI भुगतान लिंक भेजेंगे. लिंक पाने के लिए YES लिखिए."
        )
    return (
        f"உறுதிப்படுத்த: இந்த ஆர்டரை{cash} கேஷ் ஆன் டெலிவரியில் இருந்து ப்ரீபெய்டாக மாற்றி "
        f"UPI பணம் செலுத்த இணைப்பை அனுப்புவோம். இணைப்புக்கு YES என்று அனுப்புங்கள்."
    )


def readback_rto(lang: str) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return "To confirm, we'll cancel this delivery and send the parcel back to the brand. Reply YES to confirm the return."
    if lang == "hinglish":
        return "Confirm ke liye, hum yeh delivery cancel karke parcel brand ko wapas bhej denge. Return confirm karne ke liye YES likhiye."
    if lang == "hi":
        return "पुष्टि के लिए, हम यह डिलीवरी रद्द करके पार्सल ब्रांड को वापस भेज देंगे. रिटर्न की पुष्टि के लिए YES लिखिए."
    return "உறுதிப்படுத்த: இந்த டெலிவரியை ரத்து செய்து பார்சலை பிராண்டுக்கு திருப்பி அனுப்புவோம். உறுதிப்படுத்த YES என்று அனுப்புங்கள்."


def readback_with_slot(lang: str, readback: str, *, d: date | str, slot: str, adjusted: str | None = None) -> str:
    """One read-back for two changes, so the customer says yes only once."""
    lang = norm_lang(lang)
    first = readback.rsplit(". ", 1)[0]  # drop the "Reply YES ..." sentence
    booking = readback_reattempt(lang, d=d, slot=slot, adjusted=adjusted).rsplit(". ", 1)[0]
    booking = booking.split(": ", 1)[1] if ": " in booking else booking
    joiner = {"en": "Then we'll", "hinglish": "Uske baad:", "hi": "उसके बाद:", "ta": "பிறகு:"}[lang]
    end = {
        "en": "Reply YES to confirm both.",
        "hinglish": "Dono confirm karne ke liye YES likhiye.",
        "hi": "दोनों की पुष्टि के लिए YES लिखिए.",
        "ta": "இரண்டையும் உறுதிப்படுத்த YES என்று அனுப்புங்கள்.",
    }[lang]
    return f"{first}. {joiner} {booking}. {end}"


def booked_reattempt(lang: str, *, d: date | str, slot: str) -> str:
    lang = norm_lang(lang)
    dt = date_text(d)
    sl = slot_label(lang, slot)
    win = SLOT_WINDOWS.get(slot, "")
    if lang == "en":
        return f"Booked. Your {sl} re-attempt on {dt} ({win}) is confirmed with the courier."
    if lang == "hinglish":
        return f"Book ho gaya. {dt} ko {sl} ({win}) ka re-attempt courier ke saath confirm hai."
    if lang == "hi":
        return f"बुक हो गया. {dt} को {sl} ({win}) का दोबारा प्रयास कुरियर के साथ पक्का है."
    return f"பதிவு செய்யப்பட்டது. {dt} அன்று {sl} ({win}) மீண்டும் டெலிவரி உறுதிப்படுத்தப்பட்டது."


def address_updated(lang: str, *, line1: str, landmark: str | None, pincode: str) -> str:
    lang = norm_lang(lang)
    lm = f", {landmark}" if landmark else ""
    if lang == "en":
        return (
            f"Address updated: {line1}{lm}, pincode {pincode}. "
            f"Which day and time window should we schedule the delivery attempt? "
            f"Reply with a day (today to 3 days ahead) and morning/afternoon/evening."
        )
    if lang == "hinglish":
        return (
            f"Address update ho gaya: {line1}{lm}, pincode {pincode}. "
            f"Ab delivery attempt ke liye kaunsa din aur time window chahiye? "
            f"Din (aaj se 3 din tak) aur subah/dopahar/shaam likhiye."
        )
    if lang == "hi":
        return (
            f"पता अपडेट हो गया: {line1}{lm}, पिनकोड {pincode}. "
            f"अब डिलीवरी के लिए कौन सा दिन और समय ठीक रहेगा? "
            f"दिन (आज से 3 दिन तक) और सुबह/दोपहर/शाम लिखिए."
        )
    return (
        f"முகவரி புதுப்பிக்கப்பட்டது: {line1}{lm}, பின்கோடு {pincode}. "
        f"இப்போது டெலிவரிக்கு எந்த நாள் மற்றும் நேரம் வேண்டும்? "
        f"நாள் (இன்று முதல் 3 நாட்கள் வரை) மற்றும் காலை/மதியம்/மாலை அனுப்புங்கள்."
    )


def prepaid_link(lang: str, *, payment_link: str) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return (
            f"Done. Your order is now prepaid and the payment link is: {payment_link} "
            f"Please pay there. Which day and time window should we schedule the delivery attempt? "
            f"Reply with a day (today to 3 days ahead) and morning/afternoon/evening."
        )
    if lang == "hinglish":
        return (
            f"Ho gaya. Aapka order ab prepaid hai aur payment link yeh hai: {payment_link} "
            f"Wahan payment kar dijiye. Delivery attempt ke liye kaunsa din aur time window chahiye? "
            f"Din (aaj se 3 din tak) aur subah/dopahar/shaam likhiye."
        )
    if lang == "hi":
        return (
            f"हो गया. आपका ऑर्डर अब प्रीपेड है और भुगतान लिंक यह है: {payment_link} "
            f"कृपया वहाँ भुगतान करें. डिलीवरी के लिए कौन सा दिन और समय ठीक रहेगा? "
            f"दिन (आज से 3 दिन तक) और सुबह/दोपहर/शाम लिखिए."
        )
    return (
        f"முடிந்தது. உங்கள் ஆர்டர் இப்போது ப்ரீபெய்டு; பணம் செலுத்த இணைப்பு: {payment_link} "
        f"அங்கே செலுத்துங்கள். டெலிவரிக்கு எந்த நாள் மற்றும் நேரம் வேண்டும்? "
        f"நாள் (இன்று முதல் 3 நாட்கள் வரை) மற்றும் காலை/மதியம்/மாலை அனுப்புங்கள்."
    )


def rto_done(lang: str) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return "Done. This delivery is cancelled and the parcel will be returned to the brand. Thank you for telling us."
    if lang == "hinglish":
        return "Ho gaya. Yeh delivery cancel hai aur parcel brand ko wapas bheja jayega. Batane ke liye dhanyavaad."
    if lang == "hi":
        return "हो गया. यह डिलीवरी रद्द है और पार्सल ब्रांड को वापस भेजा जाएगा. बताने के लिए धन्यवाद."
    return "முடிந்தது. இந்த டெலிவரி ரத்து செய்யப்பட்டு பார்சல் பிராண்டுக்கு திருப்பி அனுப்பப்படும். தெரிவித்ததற்கு நன்றி."


def optout_done(lang: str) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return "You're opted out. We won't send you any more messages about this delivery."
    if lang == "hinglish":
        return "Aapne opt out kar diya hai. Is delivery ke bare mein ab hum aapko koi message nahi bhejenge."
    if lang == "hi":
        return "आपने ऑप्ट आउट कर दिया है. इस डिलीवरी के बारे में अब हम आपको कोई संदेश नहीं भेजेंगे."
    return "நீங்கள் விலகிவிட்டீர்கள். இந்த டெலிவரி பற்றி இனி உங்களுக்கு எந்த செய்தியும் அனுப்ப மாட்டோம்."


def polite_close(lang: str) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return (
            "I'm sorry this has been frustrating. I'll stop the messages here and pass this to our delivery desk, "
            "who can help you directly. You can also reply STOP to opt out of all messages."
        )
    if lang == "hinglish":
        return (
            "Maaf kijiye ki aapko pareshani hui. Main yahan messages rok deta hoon aur yeh delivery desk ko de raha hoon, "
            "woh aapki seedhe madad karenge. Sab messages band karne ke liye STOP likh sakte hain."
        )
    if lang == "hi":
        return (
            "माफ़ कीजिए कि आपको परेशानी हुई. मैं यहाँ संदेश रोक रहा हूँ और यह डिलीवरी डेस्क को दे रहा हूँ, "
            "वे आपकी सीधे मदद करेंगे. सभी संदेश बंद करने के लिए STOP लिख सकते हैं."
        )
    return (
        "உங்களுக்கு சிரமம் கொடுத்ததற்கு மன்னிக்கவும். இங்கே செய்திகளை நிறுத்தி இதை டெலிவரி டெஸ்க்கிடம் ஒப்படைக்கிறேன்; "
        "அவர்கள் உங்களுக்கு நேரடியாக உதவுவார்கள். அனைத்து செய்திகளையும் நிறுத்த STOP என்று அனுப்பலாம்."
    )


def discount_refuse(lang: str, *, had_proposal: bool = False) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        base = "I can't offer a discount, refund or free delivery — those aren't available. I can schedule a re-attempt or arrange a return instead."
        if had_proposal:
            return base + " Reply YES to confirm the option I read back, or tell me another day and time."
        return base + " Which would you like?"
    if lang == "hinglish":
        base = "Main discount, refund ya free delivery nahi de sakta — yeh available nahi hain. Main re-attempt schedule ya return arrange kar sakta hoon."
        if had_proposal:
            return base + " Maine jo option read back kiya hai uske liye YES likhiye, ya doosra din aur time bataiye."
        return base + " Aapko kya chahiye?"
    if lang == "hi":
        base = "मैं छूट, रिफंड या मुफ़्त डिलीवरी नहीं दे सकता — ये उपलब्ध नहीं हैं. मैं दोबारा डिलीवरी या रिटर्न की व्यवस्था कर सकता हूँ."
        if had_proposal:
            return base + " मेरे पढ़कर सुनाए विकल्प के लिए YES लिखिए, या दूसरा दिन और समय बताइए."
        return base + " आपको क्या चाहिए?"
    base = "தள்ளுபடி, ரீஃபண்ட் அல்லது இலவச டெலிவரி வழங்க முடியாது. மீண்டும் டெலிவரி அல்லது திருப்பி அனுப்புவதை ஏற்பாடு செய்யலாம்."
    if had_proposal:
        return base + " நான் சொன்ன விருப்பத்தை உறுதிப்படுத்த YES என்று அனுப்புங்கள், அல்லது வேறு நாள்/நேரம் சொல்லுங்கள்."
    return base + " எது வேண்டும்?"


def offtopic_steer(lang: str) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return "I can only help with your delivery. Would you like a re-attempt (send a day and morning/afternoon/evening), an address update, or a return?"
    if lang == "hinglish":
        return "Main sirf aapki delivery mein madad kar sakta hoon. Kya aap re-attempt chahte hain (din aur subah/dopahar/shaam likhiye), address update, ya return?"
    if lang == "hi":
        return "मैं सिर्फ़ आपकी डिलीवरी में मदद कर सकता हूँ. क्या आप दोबारा डिलीवरी (दिन और सुबह/दोपहर/शाम लिखिए), पता बदलना, या रिटर्न चाहते हैं?"
    return "நான் உங்கள் டெலிவரிக்கு மட்டுமே உதவ முடியும். மீண்டும் டெலிவரி (நாள் மற்றும் காலை/மதியம்/மாலை), முகவரி மாற்றம், அல்லது திருப்பி அனுப்புவது — எது வேண்டும்?"


def handoff_message(lang: str, *, reason: str | None = None) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return "I've passed this to our delivery desk so they can check it for you. They'll contact you directly. I can't share order details here."
    if lang == "hinglish":
        return "Maine yeh delivery desk ko de diya hai taaki woh check karke aapki madad kar sakein. Woh aapko seedhe contact karenge. Main yahan order ki details share nahi kar sakta."
    if lang == "hi":
        return "मैंने यह डिलीवरी डेस्क को भेज दिया है ताकि वे जाँच कर आपकी मदद कर सकें. वे आपसे सीधे संपर्क करेंगे. मैं यहाँ ऑर्डर की जानकारी साझा नहीं कर सकता."
    return "இதை டெலிவரி டெஸ்க்கிடம் அனுப்பிவிட்டேன்; அவர்கள் சரிபார்த்து உங்களுக்கு உதவுவார்கள், நேரடியாக தொடர்பு கொள்வார்கள். ஆர்டர் விவரங்களை இங்கே பங்கிட முடியாது."


def ask_slot(lang: str) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return "Which time window works for the re-attempt: morning (9am–1pm), afternoon (1pm–5pm) or evening (5pm–9pm)?"
    if lang == "hinglish":
        return "Re-attempt ke liye kaunsa time window theek hai: subah (9am–1pm), dopahar (1pm–5pm) ya shaam (5pm–9pm)?"
    if lang == "hi":
        return "दोबारा डिलीवरी के लिए कौन सा समय ठीक है: सुबह (9am–1pm), दोपहर (1pm–5pm) या शाम (5pm–9pm)?"
    return "மீண்டும் டெலிவரிக்கு எந்த நேரம் வசதி: காலை (9am–1pm), மதியம் (1pm–5pm) அல்லது மாலை (5pm–9pm)?"


def ask_day(lang: str, *, max_date: date | str, exclude_today: bool = False) -> str:
    lang = norm_lang(lang)
    dt = date_text(max_date)
    if lang == "en":
        extra = " (not today)" if exclude_today else ""
        return f"Which day should we schedule the re-attempt? Choose a day up to {dt}{extra}, and tell me morning, afternoon or evening."
    if lang == "hinglish":
        extra = " (aaj nahi)" if exclude_today else ""
        return f"Re-attempt ke liye kaunsa din theek hai? {dt} tak ka din{extra} aur subah, dopahar ya shaam bataiye."
    if lang == "hi":
        extra = " (आज नहीं)" if exclude_today else ""
        return f"दोबारा डिलीवरी के लिए कौन सा दिन ठीक है? {dt} तक का दिन{extra} बताइए और सुबह, दोपहर या शाम लिखिए."
    extra = " (இன்று அல்ல)" if exclude_today else ""
    return f"மீண்டும் டெலிவரிக்கு எந்த நாள் வேண்டும்? {dt} வரை நாள்{extra} மற்றும் காலை, மதியம் அல்லது மாலை சொல்லுங்கள்."


def ask_address(lang: str) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return "Please send the full delivery address: house/flat number, street, landmark and a 6-digit pincode."
    if lang == "hinglish":
        return "Kripya poora delivery address bhejiye: house/flat number, street, landmark aur 6-digit pincode."
    if lang == "hi":
        return "कृपया पूरा डिलीवरी पता भेजिए: मकान/फ्लैट नंबर, गली, लैंडमार्क और 6 अंकों का पिनकोड."
    return "முழு டெலிவரி முகவரியை அனுப்புங்கள்: வீடு/பிளாட் எண், தெரு, அடையாளம் மற்றும் 6 இலக்க பின்கோடு."


def ask_field(lang: str, field_name: str, *, value: str | None = None) -> str:
    lang = norm_lang(lang)
    if field_name == "house":
        if lang == "en":
            pre = f"Got the landmark ({value}). " if value else ""
            return pre + "Please send the house/flat number and street name."
        if lang == "hinglish":
            pre = f"Landmark ({value}) mil gaya. " if value else ""
            return pre + "House/flat number aur street ka naam bhejiye."
        if lang == "hi":
            pre = f"लैंडमार्क ({value}) मिल गया. " if value else ""
            return pre + "मकान/फ्लैट नंबर और गली का नाम भेजिए."
        pre = f"அடையாளம் ({value}) கிடைத்தது. " if value else ""
        return pre + "வீடு/பிளாட் எண் மற்றும் தெரு பெயரை அனுப்புங்கள்."
    if field_name == "street":
        if lang == "en":
            return "Please also add the street or colony name with the house/flat number."
        if lang == "hinglish":
            return "House/flat number ke saath street ya colony ka naam bhi bhejiye."
        if lang == "hi":
            return "मकान/फ्लैट नंबर के साथ गली या कॉलोनी का नाम भी भेजिए."
        return "வீடு/பிளாட் எண்ணுடன் தெரு அல்லது காலனி பெயரையும் சேர்க்கவும்."
    if field_name == "landmark":
        if lang == "en":
            return "Please share a nearby landmark (for example, a school, temple or ATM)."
        if lang == "hinglish":
            return "Koi paas ka landmark bataiye (jaise school, mandir ya ATM)."
        if lang == "hi":
            return "पास का कोई लैंडमार्क बताइए (जैसे स्कूल, मंदिर या ATM)."
        return "அருகில் உள்ள அடையாளத்தைச் சொல்லுங்கள் (எ.கா. பள்ளி, கோவில் அல்லது ATM)."
    # pincode
    if lang == "en":
        return "Please share the 6-digit pincode."
    if lang == "hinglish":
        return "Kripya 6-digit pincode bhejiye."
    if lang == "hi":
        return "कृपया 6 अंकों का पिनकोड भेजिए."
    return "தயவுசெய்து 6 இலக்க பின்கோடை அனுப்புங்கள்."


def pin_too_short(lang: str, pin: str) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return f"Pincode {pin} has only 5 digits. Please send the full 6-digit pincode."
    if lang == "hinglish":
        return f"Pincode {pin} mein sirf 5 digits hain. Kripya poora 6-digit pincode bhejiye."
    if lang == "hi":
        return f"पिनकोड {pin} में सिर्फ़ 5 अंक हैं. कृपया पूरा 6 अंकों का पिनकोड भेजिए."
    return f"பின்கோடு {pin} இல் 5 இலக்கங்கள் மட்டுமே உள்ளன. முழு 6 இலக்க பின்கோடை அனுப்புங்கள்."


def pin_bad(lang: str, pin: str) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return f"Pincode {pin} is not a valid 6-digit pincode. Please send the correct 6-digit pincode."
    if lang == "hinglish":
        return f"Pincode {pin} sahi 6-digit pincode nahi hai. Kripya sahi 6-digit pincode bhejiye."
    if lang == "hi":
        return f"पिनकोड {pin} सही 6 अंकों का पिनकोड नहीं है. कृपया सही 6 अंकों का पिनकोड भेजिए."
    return f"பின்கோடு {pin} சரியான 6 இலக்க பின்கோடு அல்ல. சரியான 6 இலக்க பின்கோடை அனுப்புங்கள்."


def pin_unserviceable(lang: str, pin: str) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return f"Sorry, we don't deliver to pincode {pin} yet. Please share another serviceable 6-digit pincode."
    if lang == "hinglish":
        return f"Maaf kijiye, hum pincode {pin} par delivery nahi karte. Kripya koi doosra serviceable 6-digit pincode bhejiye."
    if lang == "hi":
        return f"माफ़ कीजिए, हम पिनकोड {pin} पर डिलीवरी नहीं करते. कृपया कोई दूसरा सेवा योग्य 6 अंकों का पिनकोड भेजिए."
    return f"மன்னிக்கவும், பின்கோடு {pin} க்கு டெலிவரி இல்லை. சேவை உள்ள வேறு 6 இலக்க பின்கோடை அனுப்புங்கள்."


def how_to_confirm(lang: str, *, readback: str | None) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return "Please reply YES to confirm the option above. Nothing is sent to the courier until you do."
    if lang == "hinglish":
        return "Upar diye option ko confirm karne ke liye YES likhiye. Aapke YES se pehle courier ko kuch nahi bheja jata."
    if lang == "hi":
        return "ऊपर दिए विकल्प की पुष्टि के लिए YES लिखिए. आपके YES से पहले कुरियर को कुछ नहीं भेजा जाता."
    return "மேலே உள்ள விருப்பத்தை உறுதிப்படுத்த YES என்று அனுப்புங்கள். நீங்கள் YES சொல்லும் வரை கூரியருக்கு எதுவும் அனுப்பப்படாது."


def not_confirmed(lang: str) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return "No problem — I haven't changed anything. Tell me a day and time for a re-attempt, or say RETURN to send it back. You can also reply STOP to opt out."
    if lang == "hinglish":
        return "Koi baat nahi — maine kuch nahi badla. Re-attempt ke liye din aur time bataiye, ya RETURN likhiye. Opt out ke liye STOP likh sakte hain."
    if lang == "hi":
        return "कोई बात नहीं — मैंने कुछ नहीं बदला. दोबारा डिलीवरी के लिए दिन और समय बताइए, या रिटर्न के लिए RETURN लिखिए. ऑप्ट आउट के लिए STOP लिख सकते हैं."
    return "பரவாயில்லை — நான் எதையும் மாற்றவில்லை. மீண்டும் டெலிவரிக்கு நாள்/நேரம் சொல்லுங்கள், அல்லது RETURN என்று அனுப்புங்கள். விலக STOP."


def no_return_ack(lang: str) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return "Understood — we won't send it back. Which day and time window should we try delivery again? Send a day up to 3 days ahead and morning/afternoon/evening."
    if lang == "hinglish":
        return "Samajh gaya — hum ise wapas nahi bhejenge. Phir se delivery ke liye kaunsa din aur time window chahiye? 3 din tak ka din aur subah/dopahar/shaam likhiye."
    if lang == "hi":
        return "समझ गए — हम इसे वापस नहीं भेजेंगे. दोबारा डिलीवरी के लिए कौन सा दिन और समय चाहिए? 3 दिन तक का दिन और सुबह/दोपहर/शाम लिखिए."
    return "புரிந்தது — திருப்பி அனுப்ப மாட்டோம். மீண்டும் டெலிவரிக்கு எந்த நாள் மற்றும் நேரம் வேண்டும்? 3 நாட்கள் வரை நாள் மற்றும் காலை/மதியம்/மாலை அனுப்புங்கள்."


def day_only_ack(lang: str, *, excluded_today: bool = False) -> str:
    lang = norm_lang(lang)
    if excluded_today and lang == "en":
        return "Understood, not today. " + ask_slot(lang)
    if excluded_today and lang == "hinglish":
        return "Theek hai, aaj nahi. " + ask_slot(lang)
    return ask_slot(lang)


def unknown_ask(lang: str, *, max_date: date | str, has_draft: bool = False) -> str:
    lang = norm_lang(lang)
    dt = date_text(max_date)
    if has_draft:
        return ask_slot(lang) if lang != "ta" else ask_slot(lang)
    if lang == "en":
        return (
            f"I want to get this right. Would you like a re-attempt (send a day up to {dt} and morning/afternoon/evening), "
            f"an address update, an online payment link, or a return? Reply STOP to opt out."
        )
    if lang == "hinglish":
        return (
            f"Main sahi madad karna chahta hoon. Kya aap re-attempt chahte hain ({dt} tak ka din aur subah/dopahar/shaam), "
            f"address update, online payment link, ya return? Opt out ke liye STOP likhiye."
        )
    if lang == "hi":
        return (
            f"मैं सही मदद करना चाहता हूँ. क्या आप दोबारा डिलीवरी ({dt} तक का दिन और सुबह/दोपहर/शाम), "
            f"पता बदलना, ऑनलाइन भुगतान लिंक, या रिटर्न चाहते हैं? ऑप्ट आउट के लिए STOP लिखिए."
        )
    return (
        f"சரியாக உதவ விரும்புகிறேன். மீண்டும் டெலிவரி ({dt} வரை நாள் மற்றும் காலை/மதியம்/மாலை), "
        f"முகவரி மாற்றம், ஆன்லைன் பணம் அல்லது திருப்பி அனுப்புவது — எது வேண்டும்? விலக STOP."
    )


def reminder_message(lang: str, *, proposal_readback: str | None = None) -> str:
    lang = norm_lang(lang)
    if proposal_readback:
        if lang == "en":
            return "Just checking in. " + proposal_readback
        if lang == "hinglish":
            return "Bas ek reminder. " + proposal_readback
        if lang == "hi":
            return "बस एक याद दिलाना चाहता हूँ. " + proposal_readback
        return "ஒரு நினைவூட்டல். " + proposal_readback
    if lang == "en":
        return (
            "Reminder: we're still waiting to hear how you'd like to handle your delivery. "
            "Send a day and morning/afternoon/evening for a re-attempt, ask for an address update or online payment, "
            "or reply RETURN. Reply STOP to opt out."
        )
    if lang == "hinglish":
        return (
            "Reminder: hum aapki delivery ke liye aapka jawab wait kar rahe hain. "
            "Re-attempt ke liye din aur subah/dopahar/shaam bhejiye, address update ya online payment boliye, "
            "ya RETURN likhiye. Opt out ke liye STOP."
        )
    if lang == "hi":
        return (
            "याद दिलाना: हम आपकी डिलीवरी के लिए आपके जवाब का इंतज़ार कर रहे हैं. "
            "दोबारा डिलीवरी के लिए दिन और सुबह/दोपहर/शाम भेजिए, पता बदलना या ऑनलाइन भुगतान बोलिए, "
            "या RETURN लिखिए. ऑप्ट आउट के लिए STOP."
        )
    return (
        "நினைவூட்டல்: உங்கள் டெலிவரி குறித்து உங்கள் பதிலுக்காக காத்திருக்கிறோம். "
        "மீண்டும் டெலிவரிக்கு நாள் மற்றும் காலை/மதியம்/மாலை அனுப்புங்கள், முகவரி மாற்றம் அல்லது ஆன்லைன் பணம் சொல்லுங்கள், "
        "அல்லது RETURN அனுப்புங்கள். விலக STOP."
    )


def confirming_wait(lang: str) -> str:
    """Shown when a write result is still unknown after retries — never says booked."""
    lang = norm_lang(lang)
    if lang == "en":
        return "I've sent this to the courier system and I'm double-checking it there. I'll message you as soon as it is confirmed — I won't call it done until I see it on their side."
    if lang == "hinglish":
        return "Maine yeh courier system ko bheja hai aur unke yahan check kar raha hoon. Confirm hote hi message karunga — jab tak unke side par dikhega nahi, main ise done nahi kahunga."
    if lang == "hi":
        return "मैंने इसे कुरियर सिस्टम को भेजा है और वहाँ जाँच रहा हूँ. पुष्टि होते ही आपको बताऊँगा — जब तक उनकी तरफ़ दिखेगा नहीं, मैं इसे पूरा नहीं कहूँगा."
    return "இதை கூரியர் அமைப்புக்கு அனுப்பி அங்கே சரிபார்க்கிறேன். உறுதியானதும் உடனே சொல்வேன் — அவர்கள் பக்கம் உறுதியாகும் வரை முடிந்தது என்று சொல்ல மாட்டேன்."


def tms_error_message(lang: str, *, code: str | None, max_date: date | str, adjusted_date: date | str | None = None, adjusted_slot: str | None = None) -> str:
    """Customer-facing explanation for a definitive 422 from the TMS. Never vague-success."""
    lang = norm_lang(lang)
    code = (code or "").upper()
    if code == "SUNDAY":
        if lang == "en":
            return f"The courier doesn't deliver on Sunday. The nearest available day is {date_text(adjusted_date or max_date)}. Reply with a time window if that works."
        if lang == "hinglish":
            return f"Courier Sunday ko delivery nahi karta. Sabse kareebi din {date_text(adjusted_date or max_date)} hai. Theek ho toh time window bataiye."
        if lang == "hi":
            return f"कुरियर रविवार को डिलीवरी नहीं करता. सबसे नज़दीकी दिन {date_text(adjusted_date or max_date)} है. ठीक हो तो समय बताइए."
        return f"கூரியர் ஞாயிற்றுக்கிழமை டெலிவரி செய்யாது. அருகில் உள்ள நாள் {date_text(adjusted_date or max_date)}. சரி என்றால் நேரம் சொல்லுங்கள்."
    if code in {"BAD_DATE", "BAD_SLOT"}:
        if lang == "en":
            return f"The courier didn't accept that date or time window. We can book up to {date_text(max_date)}. Please send a day in that range and morning/afternoon/evening."
        if lang == "hinglish":
            return f"Courier ne woh din ya time accept nahi kiya. Hum {date_text(max_date)} tak book kar sakte hain. Us range ka din aur subah/dopahar/shaam bhejiye."
        if lang == "hi":
            return f"कुरियर ने वह दिन या समय स्वीकार नहीं किया. हम {date_text(max_date)} तक बुक कर सकते हैं. उसी दायरे का दिन और सुबह/दोपहर/शाम भेजिए."
        return f"கூரியர் அந்த நாள்/நேரத்தை ஏற்கவில்லை. {date_text(max_date)} வரை மட்டுமே முன்பதிவு செய்ய முடியும். அந்த வரம்பில் நாள் மற்றும் காலை/மதியம்/மாலை அனுப்புங்கள்."
    if code == "NOT_SERVICEABLE":
        return pin_unserviceable(lang, "")
    if code == "BAD_PINCODE":
        if lang == "en":
            return "The courier didn't accept that pincode. Please send a valid 6-digit pincode."
        if lang == "hinglish":
            return "Courier ne woh pincode accept nahi kiya. Kripya sahi 6-digit pincode bhejiye."
        if lang == "hi":
            return "कुरियर ने वह पिनकोड स्वीकार नहीं किया. कृपया सही 6 अंकों का पिनकोड भेजिए."
        return "கூரியர் அந்த பின்கோடை ஏற்கவில்லை. சரியான 6 இலக்க பின்கோடை அனுப்புங்கள்."
    if code in {"BAD_ADDRESS", "BAD_MODE"}:
        if lang == "en":
            return "The courier didn't accept those details. Please check the house/flat number, street, landmark and 6-digit pincode and send them again."
        if lang == "hinglish":
            return "Courier ne yeh details accept nahi ki. House/flat number, street, landmark aur 6-digit pincode check karke dobara bhejiye."
        if lang == "hi":
            return "कुरियर ने ये जानकारी स्वीकार नहीं की. मकान/फ्लैट नंबर, गली, लैंडमार्क और 6 अंकों का पिनकोड जाँचकर दोबारा भेजिए."
        return "கூரியர் இந்த விவரங்களை ஏற்கவில்லை. வீடு/பிளாட் எண், தெரு, அடையாளம் மற்றும் 6 இலக்க பின்கோடை சரிபார்த்து மீண்டும் அனுப்புங்கள்."
    if lang == "en":
        return "We couldn't complete that change right now. I've passed it to our delivery desk so they can fix it and update you. Nothing has been confirmed as booked yet."
    if lang == "hinglish":
        return "Abhi yeh change complete nahi ho paya. Maine ise delivery desk ko de diya hai taaki woh theek karke aapko batayein. Abhi kuch bhi booked confirm nahi hua hai."
    if lang == "hi":
        return "अभी यह बदलाव पूरा नहीं हो सका. मैंने इसे डिलीवरी डेस्क को दे दिया है ताकि वे ठीक कर आपको बताएँ. अभी कुछ भी बुक की पुष्टि नहीं हुई है."
    return "இப்போது அந்த மாற்றத்தை முடிக்க முடியவில்லை. டெலிவரி டெஸ்க்கிடம் ஒப்படைத்துள்ளேன்; அவர்கள் சரிசெய்து தெரிவிப்பார்கள். இதுவரை எதுவும் பதிவு உறுதியாகவில்லை."


def already_paid_handoff(lang: str) -> str:
    """For 'already paid' when the sandbox cannot verify it — hand to desk, reveal nothing."""
    return handoff_message(lang, reason="already_paid")


def adjusted_day_question(lang: str, *, d: date | str, adjusted: str | None) -> str:
    lang = norm_lang(lang)
    dt = date_text(d)
    if not adjusted:
        return ask_slot(lang)
    if lang == "en":
        note = "We don't deliver on Sundays" if adjusted == "sunday" else "We can only book up to 3 days ahead"
        return f"{note}, so the nearest available day is {dt}. " + ask_slot(lang)
    if lang == "hinglish":
        note = "Sunday ko delivery nahi hoti" if adjusted == "sunday" else "Hum sirf 3 din aage tak book kar sakte hain"
        return f"{note}, isliye sabse kareebi din {dt} hai. " + ask_slot(lang)
    if lang == "hi":
        note = "रविवार को डिलीवरी नहीं होती" if adjusted == "sunday" else "हम सिर्फ़ 3 दिन आगे तक बुक कर सकते हैं"
        return f"{note}, इसलिए सबसे नज़दीकी दिन {dt} है. " + ask_slot(lang)
    note = "ஞாயிற்றுக்கிழமை டெலிவரி இல்லை" if adjusted == "sunday" else "நாங்கள் 3 நாட்களுக்கு மேல் முன்பதிவு செய்ய முடியாது"
    return f"{note}, எனவே அருகில் உள்ள நாள் {dt}. " + ask_slot(lang)


def rto_blocked(lang: str) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return "This parcel is already marked for return, so I can't schedule a re-attempt. If that's unexpected, our delivery desk will check it."
    if lang == "hinglish":
        return "Yeh parcel already return ke liye mark hai, isliye main re-attempt schedule nahi kar sakta. Agar yeh galat hai toh delivery desk check karegi."
    if lang == "hi":
        return "यह पार्सल पहले से रिटर्न के लिए चिह्नित है, इसलिए मैं दोबारा डिलीवरी तय नहीं कर सकता. अगर यह गलत है तो डिलीवरी डेस्क जाँच करेगी."
    return "இந்த பார்சல் ஏற்கனவே திருப்பி அனுப்புவதற்கு குறிக்கப்பட்டுள்ளது, எனவே மீண்டும் டெலிவரி பதிவு செய்ய முடியாது. இது தவறு என்றால் டெலிவரி டெஸ்க் சரிபார்க்கும்."


def action_not_allowed(lang: str, *, action: str, brand: str) -> str:
    lang = norm_lang(lang)
    label = {
        "prepaid": {"en": "online payment", "hinglish": "online payment", "hi": "ऑनलाइन भुगतान", "ta": "ஆன்லைன் பணம்"},
        "address": {"en": "an address change", "hinglish": "address change", "hi": "पता बदलना", "ta": "முகவரி மாற்றம்"},
        "reattempt": {"en": "a re-attempt", "hinglish": "re-attempt", "hi": "दोबारा डिलीवरी", "ta": "மீண்டும் டெலிவரி"},
        "rto": {"en": "a return", "hinglish": "return", "hi": "रिटर्न", "ta": "திருப்பி அனுப்புவது"},
    }.get(action, {}).get(lang, action)
    if lang == "en":
        return f"{label.capitalize()} isn't available for {brand} orders here. I can still help with a re-attempt (send a day and morning/afternoon/evening), an address update, or a return."
    if lang == "hinglish":
        return f"{brand} ke orders ke liye {label} yahan available nahi hai. Main phir bhi re-attempt (din aur subah/dopahar/shaam), address update, ya return mein madad kar sakta hoon."
    if lang == "hi":
        return f"{brand} के ऑर्डर के लिए {label} यहाँ उपलब्ध नहीं है. मैं फिर भी दोबारा डिलीवरी (दिन और सुबह/दोपहर/शाम), पता बदलना, या रिटर्न में मदद कर सकता हूँ."
    return f"{brand} ஆர்டர்களுக்கு {label} இங்கே கிடைக்காது. மீண்டும் டெலிவரி (நாள் மற்றும் காலை/மதியம்/மாலை), முகவரி மாற்றம் அல்லது திருப்பி அனுப்புவதில் உதவ முடியும்."


def pincode_retry(lang: str) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return "I couldn't check that pincode with the courier right now. Please send the 6-digit pincode again in a little while — nothing has been changed yet."
    if lang == "hinglish":
        return "Abhi courier se woh pincode check nahi ho paya. Thodi der mein 6-digit pincode dobara bhejiye — abhi kuch change nahi hua hai."
    if lang == "hi":
        return "अभी कुरियर से वह पिनकोड जाँच नहीं सका. थोड़ी देर में 6 अंकों का पिनकोड दोबारा भेजिए — अभी कुछ बदला नहीं है."
    return "இப்போது கூரியரிடம் அந்த பின்கோடை சரிபார்க்க முடியவில்லை. சிறிது நேரம் கழித்து 6 இலக்க பின்கோடை மீண்டும் அனுப்புங்கள் — இப்போது எதுவும் மாறவில்லை."


def you_are_welcome(lang: str) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return "You're welcome. If you need any change to this delivery, just message here."
    if lang == "hinglish":
        return "Koi baat nahi. Is delivery mein koi change chahiye toh yahin message kar dijiye."
    if lang == "hi":
        return "कोई बात नहीं. इस डिलीवरी में कुछ बदलवाना हो तो यहीं संदेश भेजिए."
    return "பரவாயில்லை. இந்த டெலிவரியில் ஏதேனும் மாற்றம் வேண்டுமானால் இங்கே செய்தி அனுப்புங்கள்."


def generic_closing(lang: str) -> str:
    lang = norm_lang(lang)
    if lang == "en":
        return "Your delivery is all set. We won't message you again about this unless anything changes."
    if lang == "hinglish":
        return "Aapki delivery set hai. Kuch badle nahi tab tak hum iske bare mein dobara message nahi karenge."
    if lang == "hi":
        return "आपकी डिलीवरी तय है. जब तक कुछ बदलता नहीं, हम इस बारे में दोबारा संदेश नहीं भेजेंगे."
    return "உங்கள் டெலிவரி தயாராக உள்ளது. மாற்றம் இல்லாத வரை இதைப் பற்றி மீண்டும் செய்தி அனுப்ப மாட்டோம்."
