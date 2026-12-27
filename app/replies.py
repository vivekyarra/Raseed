"""Every sentence the agent can say, in English, Hinglish, Hindi and Tamil.

There is no generated text. Code picks a sentence from this table and fills in the blanks,
so the agent cannot invent a discount, a payment link or a booking.
"""
from __future__ import annotations

from datetime import date

LANGS = ("en", "hinglish", "hi", "ta")

_WEEKDAYS = {
    "hi": ["सोमवार", "मंगलवार", "बुधवार", "गुरुवार", "शुक्रवार", "शनिवार", "रविवार"],
    "ta": ["திங்கள்", "செவ்வாய்", "புதன்", "வியாழன்", "வெள்ளி", "சனி", "ஞாயிறு"],
}
_MONTHS = {
    "hi": ["जनवरी", "फ़रवरी", "मार्च", "अप्रैल", "मई", "जून", "जुलाई", "अगस्त", "सितंबर", "अक्टूबर", "नवंबर", "दिसंबर"],
    "ta": ["ஜனவரி", "பிப்ரவரி", "மார்ச்", "ஏப்ரல்", "மே", "ஜூன்", "ஜூலை", "ஆகஸ்ட்", "செப்டம்பர்", "அக்டோபர்", "நவம்பர்", "டிசம்பர்"],
}
_SLOTS = {
    "en": {"morning": "morning, 9 am to 1 pm", "afternoon": "afternoon, 1 pm to 5 pm", "evening": "evening, 5 pm to 9 pm"},
    "hinglish": {"morning": "subah 9 se 1 baje", "afternoon": "dopahar 1 se 5 baje", "evening": "shaam 5 se 9 baje"},
    "hi": {"morning": "सुबह 9 से 1 बजे", "afternoon": "दोपहर 1 से 5 बजे", "evening": "शाम 5 से 9 बजे"},
    "ta": {"morning": "காலை 9 முதல் 1 மணி", "afternoon": "மதியம் 1 முதல் 5 மணி", "evening": "மாலை 5 முதல் 9 மணி"},
}
# How each brand says hello. The rest of the message stays the same.
_HELLO = {
    "friendly": {"en": "Hi {name},", "hinglish": "Namaste {name},", "hi": "नमस्ते {name},", "ta": "வணக்கம் {name},"},
    "formal": {"en": "Dear {name},", "hinglish": "Namaskar {name} ji,", "hi": "नमस्कार {name} जी,", "ta": "வணக்கம் {name} அவர்களே,"},
    "playful": {"en": "Hey {name}!", "hinglish": "Hi {name}!", "hi": "हैलो {name}!", "ta": "ஹாய் {name}!"},
    "concise": {"en": "{name},", "hinglish": "{name},", "hi": "{name},", "ta": "{name},"},
}

SAY: dict[str, dict[str, str]] = {
    # Opening message: one per reason
    "open": {
        "en": "we could not deliver your {brand} parcel {awb}.",
        "hinglish": "aapka {brand} parcel {awb} deliver nahi ho paya.",
        "hi": "आपका {brand} पार्सल {awb} डिलीवर नहीं हो सका.",
        "ta": "உங்கள் {brand} பார்சல் {awb} டெலிவரி ஆகவில்லை.",
    },
    "open_when": {
        "en": "When should we come again? Send a day and a time, like “tomorrow evening”.",
        "hinglish": "Hum dobara kab aayein? Din aur time bhejiye, jaise “kal shaam”.",
        "hi": "हम दोबारा कब आएँ? दिन और समय भेजिए, जैसे “कल शाम”.",
        "ta": "மீண்டும் எப்போது வரலாம்? நாளும் நேரமும் அனுப்புங்கள், எ.கா. “நாளை மாலை”.",
    },
    "open_address": {
        "en": "We could not find the address. Send the house number, street, a landmark and the 6-digit pincode.",
        "hinglish": "Address nahi mila. House number, street, landmark aur 6-digit pincode bhejiye.",
        "hi": "पता नहीं मिला. मकान नंबर, गली, लैंडमार्क और 6 अंकों का पिनकोड भेजिए.",
        "ta": "முகவரி கிடைக்கவில்லை. வீட்டு எண், தெரு, அடையாளம், 6 இலக்க பின்கோடு அனுப்புங்கள்.",
    },
    "open_landmark": {
        "en": "The courier needs a landmark. Which place is near you?",
        "hinglish": "Courier ko landmark chahiye. Aapke paas kaunsi jagah hai?",
        "hi": "कुरियर को लैंडमार्क चाहिए. आपके पास कौन सी जगह है?",
        "ta": "கூரியருக்கு அடையாளம் வேண்டும். உங்கள் அருகில் என்ன இடம் உள்ளது?",
    },
    "open_pincode": {
        "en": "The pincode does not match. Send the correct 6-digit pincode, or your full address.",
        "hinglish": "Pincode match nahi hua. Sahi 6-digit pincode ya poora address bhejiye.",
        "hi": "पिनकोड मेल नहीं खाता. सही 6 अंकों का पिनकोड या पूरा पता भेजिए.",
        "ta": "பின்கோடு பொருந்தவில்லை. சரியான 6 இலக்க பின்கோடு அல்லது முழு முகவரி அனுப்புங்கள்.",
    },
    "open_cash": {
        "en": "You need to pay ₹{cod}. Do you want to pay online, or should we come again with cash on delivery? Send “pay online” or a day and a time.",
        "hinglish": "₹{cod} dene hain. Online pay karenge, ya hum cash ke liye dobara aayein? “Online” likhiye, ya din aur time bhejiye.",
        "hi": "₹{cod} देने हैं. ऑनलाइन भुगतान करेंगे, या हम नकद के लिए दोबारा आएँ? “ऑनलाइन” लिखिए, या दिन और समय भेजिए.",
        "ta": "₹{cod} செலுத்த வேண்டும். ஆன்லைனில் செலுத்தலாமா, அல்லது பணத்துக்காக மீண்டும் வரலாமா? “ஆன்லைன்” அல்லது நாளும் நேரமும் அனுப்புங்கள்.",
    },
    "open_refused": {
        "en": "It was refused at the door. Do you still want it? Send a day and a time, or send “return”.",
        "hinglish": "Darwaze par mana kiya gaya tha. Kya aapko yeh chahiye? Din aur time bhejiye, ya “return” likhiye.",
        "hi": "दरवाज़े पर मना किया गया था. क्या आपको यह चाहिए? दिन और समय भेजिए, या “रिटर्न” लिखिए.",
        "ta": "வாசலில் மறுக்கப்பட்டது. இது உங்களுக்கு வேண்டுமா? நாளும் நேரமும், அல்லது “return” அனுப்புங்கள்.",
    },
    "open_stop": {
        "en": "Send STOP to end these messages.",
        "hinglish": "Messages band karne ke liye STOP bhejiye.",
        "hi": "मैसेज बंद करने के लिए STOP भेजिए.",
        "ta": "செய்திகளை நிறுத்த STOP அனுப்புங்கள்.",
    },
    # Read-backs. Every one ends with the same question.
    "yes": {
        "en": "Is this correct? Reply YES.",
        "hinglish": "Kya yeh sahi hai? YES likhiye.",
        "hi": "क्या यह सही है? YES लिखिए.",
        "ta": "இது சரியா? YES என்று அனுப்புங்கள்.",
    },
    "rb_slot": {
        "en": "We will deliver on {day}, {slot}.",
        "hinglish": "Hum {day} ko {slot} deliver karenge.",
        "hi": "हम {day} को {slot} डिलीवर करेंगे.",
        "ta": "{day}, {slot} டெலிவரி செய்வோம்.",
    },
    "rb_address": {
        "en": "New address: {line1}{mark}, {city} {pin}.",
        "hinglish": "Naya address: {line1}{mark}, {city} {pin}.",
        "hi": "नया पता: {line1}{mark}, {city} {pin}.",
        "ta": "புதிய முகவரி: {line1}{mark}, {city} {pin}.",
    },
    "rb_mark": {"en": ", near {x}", "hinglish": ", {x} ke paas", "hi": ", {x} के पास", "ta": ", {x} அருகில்"},
    "rb_need_mark": {
        "en": "A landmark helps the courier. Add one if you can.",
        "hinglish": "Landmark se courier ko madad milti hai. Ho sake toh bataiye.",
        "hi": "लैंडमार्क से कुरियर को मदद मिलती है. हो सके तो बताइए.",
        "ta": "அடையாளம் கூரியருக்கு உதவும். முடிந்தால் சொல்லுங்கள்.",
    },
    "rb_prepaid": {
        "en": "You will pay ₹{cod} online, not in cash. We will send a payment link.",
        "hinglish": "Aap ₹{cod} online denge, cash nahi. Hum payment link bhejenge.",
        "hi": "आप ₹{cod} ऑनलाइन देंगे, नकद नहीं. हम भुगतान लिंक भेजेंगे.",
        "ta": "₹{cod} ஆன்லைனில் செலுத்துவீர்கள், பணமாக அல்ல. பேமெண்ட் லிங்க் அனுப்புவோம்.",
    },
    "rb_rto": {
        "en": "We will cancel this delivery and return the parcel to the brand. You cannot undo this.",
        "hinglish": "Hum delivery cancel karke parcel brand ko wapas bhej denge. Yeh badla nahi ja sakta.",
        "hi": "हम डिलीवरी रद्द करके पार्सल ब्रांड को वापस भेज देंगे. यह बदला नहीं जा सकता.",
        "ta": "டெலிவரியை ரத்து செய்து பார்சலை பிராண்டுக்கு திருப்பி அனுப்புவோம். இதை மாற்ற முடியாது.",
    },
    # Why the day differs from the one they asked for
    "why_sunday": {"en": "We do not deliver on Sunday.", "hinglish": "Sunday ko delivery nahi hoti.", "hi": "रविवार को डिलीवरी नहीं होती.", "ta": "ஞாயிறு டெலிவரி இல்லை."},
    "why_window": {"en": "We can book up to 3 days ahead.", "hinglish": "Hum 3 din aage tak hi book kar sakte hain.", "hi": "हम 3 दिन आगे तक ही बुक कर सकते हैं.", "ta": "3 நாட்கள் வரை மட்டுமே பதிவு செய்ய முடியும்."},
    "why_passed": {"en": "That time has passed today.", "hinglish": "Aaj ka woh time nikal gaya hai.", "hi": "आज का वह समय निकल गया है.", "ta": "இன்றைய அந்த நேரம் முடிந்துவிட்டது."},
    # Done
    "booked": {
        "en": "Booked. The courier will come on {day}, {slot}.",
        "hinglish": "Book ho gaya. Courier {day} ko {slot} aayega.",
        "hi": "बुक हो गया. कुरियर {day} को {slot} आएगा.",
        "ta": "பதிவு செய்யப்பட்டது. கூரியர் {day}, {slot} வருவார்.",
    },
    "address_done": {"en": "Address changed.", "hinglish": "Address badal gaya.", "hi": "पता बदल गया.", "ta": "முகவரி மாற்றப்பட்டது."},
    "link": {"en": "Pay here: {link}", "hinglish": "Yahan pay kijiye: {link}", "hi": "यहाँ भुगतान कीजिए: {link}", "ta": "இங்கே செலுத்துங்கள்: {link}"},
    "rto_done": {
        "en": "Done. The parcel will go back to the brand.",
        "hinglish": "Ho gaya. Parcel brand ko wapas jayega.",
        "hi": "हो गया. पार्सल ब्रांड को वापस जाएगा.",
        "ta": "முடிந்தது. பார்சல் பிராண்டுக்கு திரும்பும்.",
    },
    "stopped": {
        "en": "OK. We will not message you again.",
        "hinglish": "Theek hai. Hum aapko phir message nahi karenge.",
        "hi": "ठीक है. हम आपको फिर मैसेज नहीं करेंगे.",
        "ta": "சரி. இனி உங்களுக்கு செய்தி அனுப்ப மாட்டோம்.",
    },
    "all_set": {
        "en": "Your request is done. Message here if you need a change.",
        "hinglish": "Aapka kaam ho gaya. Kuch badalna ho toh yahin likhiye.",
        "hi": "आपका काम हो गया. कुछ बदलना हो तो यहीं लिखिए.",
        "ta": "உங்கள் கோரிக்கை முடிந்தது. மாற்றம் வேண்டுமெனில் இங்கே எழுதுங்கள்.",
    },
    "welcome": {"en": "You are welcome.", "hinglish": "Aapka swagat hai.", "hi": "आपका स्वागत है.", "ta": "நன்றி."},
    # Questions
    "ask_day": {
        "en": "Which day and time should we deliver? You can choose up to {day}.",
        "hinglish": "Kis din aur kis time deliver karein? {day} tak ka din chun sakte hain.",
        "hi": "किस दिन और किस समय डिलीवर करें? {day} तक का दिन चुन सकते हैं.",
        "ta": "எந்த நாள், எந்த நேரம் டெலிவரி செய்யலாம்? {day} வரை தேர்வு செய்யலாம்.",
    },
    "ask_slot": {
        "en": "Which time? Morning (9 to 1), afternoon (1 to 5) or evening (5 to 9)?",
        "hinglish": "Kaunsa time? Subah (9 se 1), dopahar (1 se 5) ya shaam (5 se 9)?",
        "hi": "कौन सा समय? सुबह (9 से 1), दोपहर (1 से 5) या शाम (5 से 9)?",
        "ta": "எந்த நேரம்? காலை (9 முதல் 1), மதியம் (1 முதல் 5) அல்லது மாலை (5 முதல் 9)?",
    },
    "next_day": {"en": "The next day is {day}.", "hinglish": "Agla din {day} hai.", "hi": "अगला दिन {day} है.", "ta": "அடுத்த நாள் {day}."},
    "ask_address": {
        "en": "Send the house number, street, a landmark and the 6-digit pincode.",
        "hinglish": "House number, street, landmark aur 6-digit pincode bhejiye.",
        "hi": "मकान नंबर, गली, लैंडमार्क और 6 अंकों का पिनकोड भेजिए.",
        "ta": "வீட்டு எண், தெரு, அடையாளம், 6 இலக்க பின்கோடு அனுப்புங்கள்.",
    },
    "ask_house": {"en": "Send the house number and street.", "hinglish": "House number aur street bhejiye.", "hi": "मकान नंबर और गली भेजिए.", "ta": "வீட்டு எண்ணும் தெருவும் அனுப்புங்கள்."},
    "ask_street": {"en": "Which street or colony?", "hinglish": "Kaunsi street ya colony?", "hi": "कौन सी गली या कॉलोनी?", "ta": "எந்த தெரு அல்லது காலனி?"},
    "ask_landmark": {"en": "Which place is near you?", "hinglish": "Aapke paas kaunsi jagah hai?", "hi": "आपके पास कौन सी जगह है?", "ta": "உங்கள் அருகில் என்ன இடம் உள்ளது?"},
    "ask_pincode": {"en": "Send the 6-digit pincode.", "hinglish": "6-digit pincode bhejiye.", "hi": "6 अंकों का पिनकोड भेजिए.", "ta": "6 இலக்க பின்கோடு அனுப்புங்கள்."},
    "pin_length": {
        "en": "Pincode {pin} has {n} digits. It must have 6. Send it again.",
        "hinglish": "Pincode {pin} mein {n} digits hain. 6 chahiye. Dobara bhejiye.",
        "hi": "पिनकोड {pin} में {n} अंक हैं. 6 चाहिए. दोबारा भेजिए.",
        "ta": "பின்கோடு {pin} இல் {n} இலக்கங்கள் உள்ளன. 6 வேண்டும். மீண்டும் அனுப்புங்கள்.",
    },
    "pin_far": {
        "en": "We do not deliver to {pin}. Do you have another address?",
        "hinglish": "Hum {pin} par deliver nahi karte. Koi aur address hai?",
        "hi": "हम {pin} पर डिलीवर नहीं करते. कोई और पता है?",
        "ta": "{pin} க்கு டெலிவரி இல்லை. வேறு முகவரி உள்ளதா?",
    },
    "pin_later": {
        "en": "We cannot check that pincode now. Send it again in one minute.",
        "hinglish": "Abhi pincode check nahi ho paya. Ek minute baad dobara bhejiye.",
        "hi": "अभी पिनकोड जाँच नहीं हो पाई. एक मिनट बाद दोबारा भेजिए.",
        "ta": "இப்போது பின்கோடை சரிபார்க்க முடியவில்லை. ஒரு நிமிடம் கழித்து மீண்டும் அனுப்புங்கள்.",
    },
    "how_yes": {
        "en": "Reply YES. We change nothing before that.",
        "hinglish": "YES likhiye. Usse pehle hum kuch nahi badalte.",
        "hi": "YES लिखिए. उससे पहले हम कुछ नहीं बदलते.",
        "ta": "YES என்று அனுப்புங்கள். அதற்கு முன் எதையும் மாற்ற மாட்டோம்.",
    },
    "not_yet": {
        "en": "OK, we changed nothing. Send a new day and time, or send “return”.",
        "hinglish": "Theek hai, kuch nahi badla. Naya din aur time bhejiye, ya “return” likhiye.",
        "hi": "ठीक है, कुछ नहीं बदला. नया दिन और समय भेजिए, या “रिटर्न” लिखिए.",
        "ta": "சரி, எதையும் மாற்றவில்லை. புதிய நாளும் நேரமும், அல்லது “return” அனுப்புங்கள்.",
    },
    "no_return": {
        "en": "OK, we will not return it. Which day and time should we deliver?",
        "hinglish": "Theek hai, hum ise wapas nahi bhejenge. Kis din aur time deliver karein?",
        "hi": "ठीक है, हम इसे वापस नहीं भेजेंगे. किस दिन और समय डिलीवर करें?",
        "ta": "சரி, திருப்பி அனுப்ப மாட்டோம். எந்த நாள், எந்த நேரம் டெலிவரி செய்யலாம்?",
    },
    "unclear": {
        "en": "Sorry, I did not understand. Send a day and time for delivery, a new address, “pay online” or “return”.",
        "hinglish": "Maaf kijiye, samajh nahi aaya. Delivery ka din aur time, naya address, “pay online” ya “return” bhejiye.",
        "hi": "माफ़ कीजिए, समझ नहीं आया. डिलीवरी का दिन और समय, नया पता, “ऑनलाइन भुगतान” या “रिटर्न” भेजिए.",
        "ta": "மன்னிக்கவும், புரியவில்லை. டெலிவரி நாளும் நேரமும், புதிய முகவரி, “ஆன்லைன்” அல்லது “return” அனுப்புங்கள்.",
    },
    "off_topic": {
        "en": "I can only help with this delivery. Which day and time should we come?",
        "hinglish": "Main sirf is delivery mein madad kar sakta hoon. Kis din aur time aayein?",
        "hi": "मैं सिर्फ़ इस डिलीवरी में मदद कर सकता हूँ. किस दिन और समय आएँ?",
        "ta": "இந்த டெலிவரிக்கு மட்டுமே உதவ முடியும். எந்த நாள், எந்த நேரம் வரலாம்?",
    },
    "no_money": {
        "en": "I can't give a discount or a refund. I can deliver it again or return it. Which one?",
        "hinglish": "Main discount ya refund nahi de sakta. Dobara deliver ya return kar sakta hoon. Kya karein?",
        "hi": "मैं छूट या रिफंड नहीं दे सकता. दोबारा डिलीवर या रिटर्न कर सकता हूँ. क्या करें?",
        "ta": "தள்ளுபடி அல்லது ரீஃபண்ட் தர முடியாது. மீண்டும் டெலிவரி அல்லது திருப்பி அனுப்பலாம். எது வேண்டும்?",
    },
    "sorry_close": {
        "en": "I am sorry for the trouble. Our delivery desk will help you. I will not write more.",
        "hinglish": "Pareshani ke liye maaf kijiye. Hamari delivery desk aapki madad karegi. Main aur nahi likhunga.",
        "hi": "परेशानी के लिए माफ़ कीजिए. हमारी डिलीवरी डेस्क आपकी मदद करेगी. मैं और नहीं लिखूँगा.",
        "ta": "சிரமத்திற்கு மன்னிக்கவும். எங்கள் டெலிவரி டெஸ்க் உதவும். நான் மேலும் எழுத மாட்டேன்.",
    },
    "to_desk": {
        "en": "Our delivery desk will check this and contact you.",
        "hinglish": "Hamari delivery desk ise check karke aapse contact karegi.",
        "hi": "हमारी डिलीवरी डेस्क इसे जाँचकर आपसे संपर्क करेगी.",
        "ta": "எங்கள் டெலிவரி டெஸ்க் சரிபார்த்து உங்களைத் தொடர்பு கொள்ளும்.",
    },
    "after_rto": {
        "en": "This parcel is going back to the brand. Our delivery desk will check if we can stop it.",
        "hinglish": "Yeh parcel brand ko wapas ja raha hai. Hamari delivery desk dekhegi ki ise rok sakte hain ya nahi.",
        "hi": "यह पार्सल ब्रांड को वापस जा रहा है. हमारी डिलीवरी डेस्क देखेगी कि इसे रोक सकते हैं या नहीं.",
        "ta": "இந்த பார்சல் பிராண்டுக்கு திரும்புகிறது. நிறுத்த முடியுமா என்று டெலிவரி டெஸ்க் பார்க்கும்.",
    },
    "wait": {
        "en": "The courier system is slow. I am still checking. I will message you when it is confirmed.",
        "hinglish": "Courier system slow hai. Main check kar raha hoon. Confirm hote hi message karunga.",
        "hi": "कुरियर सिस्टम धीमा है. मैं जाँच रहा हूँ. पक्का होते ही मैसेज करूँगा.",
        "ta": "கூரியர் அமைப்பு மெதுவாக உள்ளது. சரிபார்க்கிறேன். உறுதியானதும் செய்தி அனுப்புவேன்.",
    },
    "failed": {
        "en": "I could not make this change. Our delivery desk will do it and contact you.",
        "hinglish": "Yeh change nahi ho paya. Hamari delivery desk ise karke aapse contact karegi.",
        "hi": "यह बदलाव नहीं हो पाया. हमारी डिलीवरी डेस्क इसे करके आपसे संपर्क करेगी.",
        "ta": "இந்த மாற்றத்தை செய்ய முடியவில்லை. டெலிவரி டெஸ்க் செய்து உங்களைத் தொடர்பு கொள்ளும்.",
    },
    "remind": {
        "en": "Your {brand} parcel is still waiting.",
        "hinglish": "Aapka {brand} parcel abhi bhi ruka hua hai.",
        "hi": "आपका {brand} पार्सल अभी भी रुका हुआ है.",
        "ta": "உங்கள் {brand} பார்சல் இன்னும் காத்திருக்கிறது.",
    },
    "not_allowed": {
        "en": "{brand} does not allow this here. I can deliver it again. Which day and time?",
        "hinglish": "{brand} yahan iski anumati nahi deta. Main dobara deliver kar sakta hoon. Kis din aur time?",
        "hi": "{brand} यहाँ इसकी अनुमति नहीं देता. मैं दोबारा डिलीवर कर सकता हूँ. किस दिन और समय?",
        "ta": "{brand} இதை இங்கே அனுமதிக்கவில்லை. மீண்டும் டெலிவரி செய்யலாம். எந்த நாள், எந்த நேரம்?",
    },
}


def norm_lang(lang: str | None) -> str:
    return lang if lang in LANGS else "en"


def say(key: str, lang: str | None, **blanks) -> str:
    return SAY[key][norm_lang(lang)].format(**blanks)


def date_text(lang: str | None, d: date | str) -> str:
    d = date.fromisoformat(d) if isinstance(d, str) else d
    lang = norm_lang(lang)
    if lang in _WEEKDAYS:
        return f"{_WEEKDAYS[lang][d.weekday()]}, {d.day} {_MONTHS[lang][d.month - 1]}"
    return f"{d:%A}, {d.day} {d:%B}"


def initial_message(lang: str, *, name: str | None, brand: str, tone: str, awb: str, reason_code: str | None, remark: str | None, cod_amount: int) -> str:
    """The reason decides the question. The courier's remark tells us which part of the address is missing."""
    lang = norm_lang(lang)
    hello = _HELLO.get(tone, _HELLO["friendly"])[lang].format(name=name.split()[0]) if name else _HELLO["friendly"][lang].replace(" {name}", "")
    remark = (remark or "").lower()
    ask = {"COD_NOT_READY": "open_cash", "CUSTOMER_REFUSED": "open_refused", "ADDRESS_ISSUE": "open_address"}.get(reason_code or "", "open_when")
    if ask == "open_address" and "landmark" in remark:
        ask = "open_landmark"
    elif ask == "open_address" and "pincode" in remark:
        ask = "open_pincode"
    first = say("open", lang, brand=brand, awb=awb)
    return f"{hello} {first} {say(ask, lang, cod=cod_amount)}\n{say('open_stop', lang)}"


def _slot_sentence(key: str, lang: str, d: date | str, slot: str, adjusted: str | None = None) -> str:
    why = say(f"why_{adjusted}", lang) + " " if adjusted else ""
    return why + say(key, lang, day=date_text(lang, d), slot=_SLOTS[norm_lang(lang)][slot])


def readback_reattempt(lang: str, *, d: date | str, slot: str, adjusted: str | None = None) -> str:
    return f"{_slot_sentence('rb_slot', lang, d, slot, adjusted)} {say('yes', lang)}"


def readback_address(lang: str, *, line1: str, landmark: str | None, city: str | None, pincode: str, ask_landmark: bool = False) -> str:
    mark = say("rb_mark", lang, x=landmark) if landmark else ""
    text = say("rb_address", lang, line1=line1, mark=mark, city=city or "", pin=pincode)
    return f"{text} {say('rb_need_mark', lang) + ' ' if ask_landmark else ''}{say('yes', lang)}"


def readback_prepaid(lang: str, *, cod_amount: int = 0) -> str:
    return f"{say('rb_prepaid', lang, cod=cod_amount)} {say('yes', lang)}"


def readback_rto(lang: str) -> str:
    return f"{say('rb_rto', lang)} {say('yes', lang)}"


def readback_with_slot(lang: str, readback: str, *, d: date | str, slot: str, adjusted: str | None = None) -> str:
    """Two changes, one question, one yes."""
    first = readback.removesuffix(say("yes", lang))
    return f"{first}{_slot_sentence('rb_slot', lang, d, slot, adjusted)} {say('yes', lang)}"


def booked_reattempt(lang: str, *, d: date | str, slot: str) -> str:
    return _slot_sentence("booked", lang, d, slot)


def ask_day(lang: str, *, max_date: date | str) -> str:
    return say("ask_day", lang, day=date_text(lang, max_date))


def adjusted_day_question(lang: str, *, d: date | str, adjusted: str | None) -> str:
    if not adjusted:
        return say("ask_slot", lang)
    return f"{say('why_' + adjusted, lang)} {say('next_day', lang, day=date_text(lang, d))} {say('ask_slot', lang)}"


def reminder_message(lang: str, *, brand: str, proposal_readback: str | None = None) -> str:
    return f"{say('remind', lang, brand=brand)} {proposal_readback or say('open_when', lang)}"


def tms_error_message(lang: str, code: str | None, max_date: date | str) -> str:
    """What to tell the customer when the TMS refuses a change."""
    if code == "SUNDAY":
        return f"{say('why_sunday', lang)} {ask_day(lang, max_date=max_date)}"
    if code in {"BAD_DATE", "BAD_SLOT"}:
        return ask_day(lang, max_date=max_date)
    if code in {"BAD_PINCODE", "NOT_SERVICEABLE", "BAD_ADDRESS"}:
        return say("ask_address", lang)
    return say("failed", lang)
