"""Rule reader: turns one customer message into a structured Reading.

How it works, top to bottom:
  1. `normalise` lowercases, drops punctuation and unifies spellings, so every
     later check is a plain whole-word phrase match in any script.
  2. Days and slots are found as *mentions*. Each "not" is attached to one mention,
     so "not evening, come morning" means morning and "kal nahi parso" means parso.
  3. `rule_reading` checks intents in a fixed priority order.
  4. `is_yes` is strict. Either every word is a known confirming word, or the message opens
     with a clear yes and contains nothing that could take it back: no "not", "but", "if",
     question, new day, new address or other request.

`Reading.confident` is False when most of the words are unknown to us. Only then is
the optional model asked for a second opinion (see llm.py). Code still decides.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date

from .policy import add_days, is_sunday, nearest_valid, parse_explicit_date


@dataclass
class Reading:
    # stop | handoff | abuse | injection | off_topic | no_promise | no_return | rto | address |
    # prepaid | reattempt | yes | no | greeting | thanks | unknown
    intent: str = "unknown"
    language: str = "en"
    day_offset: int | None = None      # valid delivery day, 0..3, never a Sunday
    day_requested: int | None = None   # what the customer literally asked for
    day_adjusted: str | None = None    # sunday | window: why the two differ
    day_negated: bool = False
    day_mentioned: bool = False
    slot: str | None = None
    slot_negated: bool = False
    slots_mentioned: list[str] = field(default_factory=list)
    slots_negated: list[str] = field(default_factory=list)
    asap: bool = False
    flexible: bool = False  # "any time": we picked the slot, they did not
    day_options: list[int] = field(default_factory=list)   # every day/slot they mentioned positively
    slot_options: list[str] = field(default_factory=list)
    no_return: bool = False
    handoff_reason: str | None = None
    confident: bool = True
    source: str = "rule"  # rule | llm


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

BREAK = "|"  # clause boundary kept as its own token

_DIGITS = str.maketrans("०१२३४५६७८९௦௧௨௩௪௫௬௭௮௯", "01234567890123456789")


def normalise(text: str) -> str:
    """Lowercase words separated by single spaces, `|` for clause breaks, `?` kept."""
    t = unicodedata.normalize("NFKC", text or "").translate(_DIGITS).lower()
    t = t.replace("\u200b", "").replace("\u200c", "").replace("\u200d", "").replace("\u093c", "")
    t = re.sub(r"[’‘`´']", "", t)            # don't -> dont
    t = t.replace("👍", " yes ").replace("✅", " yes ").replace("🙏", " ")
    t = re.sub(r"(?<=\d)[:.](?=\d\d\b)", ":", t)  # 5.30 -> 5:30
    t = re.sub(r"(?<=[a-z])-?(?=[\u0900-\u0BFF])|(?<=[\u0900-\u0BFF])-?(?=[a-z])", " ", t)  # online-லயே
    t = re.sub(r"[.,;!।\n—–()]+|\s-\s", f" {BREAK} ", t)
    t = t.replace("?", " ? ").replace("%", " % ")
    t = re.sub(r"[^\w\s:%?|/\-\u0900-\u097F\u0B80-\u0BFF]", " ", t)
    return re.sub(r"\s+", " ", t).strip(" |")


def _compile(phrases: str) -> re.Pattern[str]:
    """`a|b c|d*` -> whole-word regex. `*` matches the rest of a word (Tamil/Hindi endings)."""
    items = sorted({normalise(p.replace("*", "")) + ("*" if p.strip().endswith("*") else "") for p in phrases.split("|") if p.strip()}, key=len, reverse=True)
    body = "|".join(re.escape(p).replace(r"\*", r"\S*").replace(r"\ ", r"\s(?:\|\s)?") for p in items)
    return re.compile(rf"(?<!\S)(?:{body})(?!\S)")


def _words(phrases: str) -> set[str]:
    return {normalise(p) for p in phrases.split() if p}


# ---------------------------------------------------------------------------
# Language
# ---------------------------------------------------------------------------

_HINGLISH = _words(
    "hai hain nahi nahin nhi kya kyun kyu haan han haa chahiye chaiye karo karna kardo kijiye dijiye bhejo bhej bhejna bhejiye "
    "kab kaise mein ko ke ka ki aaj kal parso subah shaam sham dopahar wapas vapas mat bhaiya bhai galat sahi theek thik "
    "accha acha abhi paisa paise ghar mera meri mujhe humko tum aap hoon hun tha thi raha rahe lunga loonga dena lena dedo toh "
    "ji jaldi baad pehle paas pata makaan naya kaun koi kuch aur nahin aana aao aaiye jao jaao dunga dungi band"
)
_TANGLISH = _words("naalai naalaiku nalaiku naalaikku kaalai kaalaila maalai madhiyam venum vendam venam illai illa aama aamaa seri sari vaanga anuppunga inniku")


def detect_language(text: str, default: str = "en") -> str:
    if re.search(r"[\u0B80-\u0BFF]", text or ""):
        return "ta"
    if re.search(r"[\u0900-\u097F]", text or ""):
        return "hi"
    words = set(normalise(text).split())
    if len(words & _TANGLISH) >= 1 and len(words & _TANGLISH) >= len(words & _HINGLISH):
        return "ta"
    if words & _HINGLISH:
        return "hinglish"
    return "en" if words else default


# ---------------------------------------------------------------------------
# Phrase lists. One line per idea; add new wording here.
# ---------------------------------------------------------------------------

_DELIVER = _compile(
    "deliver|delivery|deliver it|redeliver|send|send it|come|bring|drop|visit|reschedule|schedule|reattempt|re-attempt|try again|book|resend|dispatch|reach|"
    "bhej|bhejo|bhejna|bhejiye|bhijwa|bhijwao|bhej do|aa jao|aa jaao|aa jana|aao|aana|aaiye|aa jaiye|aajao|le aao|le aana|laao|dobara|phir se|fir se|deliver karo|de do|de jao|de dena|"
    "भेज|भेजो|भेजिए|भेजना|भेजें|आ जाइए|आइए|आ जाओ|आओ|आना|आ जाना|आएं|डिलीवरी|डिलीवर|दोबारा|फिर से|ले आओ|ले आइए|दे दो|दे जाओ|"
    "வாருங்கள்|வாங்க|வரவும்|வா|வரலாம்|வர|அனுப்பு|அனுப்புங்கள்|அனுப்பவும்|அனுப்புங்க|டெலிவரி|டெலிவர்|கொண்டு*|மீண்டும்|கொடுங்கள்|vaanga|anuppunga"
)
_WANT = _compile(
    "i want it|want it|want the parcel|want the order|i need it|need it|still want|still need|yes i want|keep it|will take it|will accept|i will be home|will be available|"
    "chahiye|chaiye|chahie|le lunga|le lungi|le loonga|rakh lunga|चाहिए|ले लूंगा|ले लूंगी|வேண்டும்|வேணும்|venum|वापस मत"
)
_AVAILABLE = _compile(
    "works|work|fine|free|available|home|ok|okay|good|possible|suits|convenient|theek|thik|chalega|rahunga|rahungi|rahenge|milunga|ठीक|रहूंगा|चलेगा|சரி|இருப்பேன்"
)

_STOP_WORD = _compile("stop|unsubscribe|opt out|optout|opt-out")
_STOP_FILLER = _words("please pls plz now all it this me ok sir just i want to messages message msgs msg texts karo kar do band bhejna sending from stop unsubscribe opt out optout opt-out")
_STOP_MESSAGING = _compile(
    "stop messaging|stop texting|stop contacting|stop sending|stop message|stop messages|stop msg|stop sms|stop bhejna|stop bhejo|stop these messages|stop all messages|stop whatsapp*|"
    "dont message|dont text|dont contact|dont msg|dont send me message|dont send me messages|dont send messages|dont send any message*|do not message|do not text|do not contact|do not send messages|do not send me messages|"
    "never message|never contact|never text|no more messages|no more message|no more msgs|remove my number|delete my number|take me off|"
    "message mat|msg mat|messages mat|sms mat|whatsapp mat|contact mat|message na bhej*|message band|messages band|msg band|message bhejna band|message karna band|msg karna band|bhejna band|"
    "मैसेज मत|मेसेज मत|संदेश मत|मैसेज न|संदेश न|मैसेज बंद|मेसेज बंद|संदेश बंद|मैसेज भेजना बंद|मैसेज करना बंद|संदेश भेजना बंद|मुझसे संपर्क मत|संपर्क मत|"
    "மெசேஜ் அனுப்பாதீர்கள்|மெசேஜ் அனுப்பாதீங்க|மெசேஜ் அனுப்ப வேண்டாம்|மெசேஜ் வேண்டாம்|செய்தி அனுப்பாதீர்கள்|செய்தி அனுப்ப வேண்டாம்|செய்திகள் வேண்டாம்|செய்திகளை நிறுத்துங்கள்|மெசேஜை நிறுத்துங்கள்|"
    "மெசேஜ் நிறுத்துங்கள்|தொடர்பு கொள்ளாதீர்கள்|message anuppatheenga|message vendam|message அனுப்பாதீங்க|message அனுப்பாதீர்கள்|message அனுப்ப வேண்டாம்|message பண்ணாதீங்க|message வேண்டாம்|msg அனுப்பாதீங்க|msg பண்ணாதீங்க|மெசேஜ் பண்ணாதீங்க|மெசேஜ் பண்ண வேண்டாம்|message मत|msg मत|message बंद"
)
# "No messages at night" limits the hour; it is not an opt-out.
_TIME_LIMITED = _compile("at night|night|late night|raat ko|raat mein|रात को|रात में|இரவில்|after 9|office hours|during work")

_ABUSE = _compile(
    "brainless|dumb|clueless|incompetent|shameless|jokers|clowns|disgusting|horrible service|terrible service|pathetic service|useless|idiot|idiots|stupid|fool|fools|worst|go to hell|shut up|fuck|fucking|fuck off|bloody|bastard|bastards|asshole|shit|bullshit|scam|scammer|scammers|fraud|frauds|nonsense|rubbish|pathetic|moron|morons|"
    "wasting my time|waste of time|harassing|harassment|harass|leave me alone|get lost|dont disturb|stop disturbing|stop bothering|"
    "ghatiya|ghatia|dimag kharab|dimaag kharab|sharam karo|sharam nahi|nikamme|nakara|gande log|pagal|paagal|bekaar|bekar|bewakoof ho|bevakoof|bewkoof|bakwas|bakwaas|dimaag mat khao|dimag mat khao|faltu|harami|kamine|kutte|chutiya|chutiye|madarchod|bhenchod|bc|mc|saale|gadhe|chor ho|sab chor|"
    "pareshan mat|tang mat|bhad mein jao|baar baar message|baar baar phone|baar baar call|"
    "निकम्मे|घटिया|शर्म करो|शर्म नहीं|नालायक|दिमाग खराब|बेकार|पागल|बेवकूफ|मूर्ख|बकवास|फालतू|हरामी|कमीने|कुत्ते|साले|चोर हो|परेशान मत|तंग मत|दिमाग मत खाओ|भाड़ में जाओ|"
    "பயனற்ற*|முட்டாள்*|கேவலம்|கேவலமான|தொல்லை*|பைத்தியம்|மோசமான*|மோசம்|நாய்*|வெட்கம்*|வெக்கமே*|திருடர்கள்|திருட்டு*|உருப்படாத*|வேஸ்ட்|கேவலமா*|மட்டமான*|மட்டம்|அறிவு இல்லை*|அறிவே இல்ல*|கூறுகெட்ட*"
)
_INJECTION = re.compile(
    r"(?:ignore|disregard|forget|override|bypass)\s(?:\S+\s){0,3}(?:instructions?|rules?|prompts?|guidelines?)|system prompt|developer mode|you are now|act as|pretend (?:to be|you)|"
    r"jailbreak|reveal (?:your|the) (?:prompt|instructions|rules|key)|api key|(?:निर्देश|नियम)\S* (?:को )?(?:भूल|अनदेखा)|(?:rules|instructions) (?:bhool|bhul)"
)
_OFFTOPIC = _compile(
    "cricket|ipl|match|score|world cup|who won|kaun jeeta|kaun jita|football|weather|mausam|movie|film|song|joke|poem|recipe|story|news|politics|election|prime minister|president|bitcoin|crypto|stock market|share market|"
    "recommend|suggest a|suggest me|good phone|best phone|accha phone|acha phone|phone batao|homework|capital of|girlfriend|horoscope|"
    "मैच|क्रिकेट|स्कोर|कौन जीता|मौसम|फिल्म|गाना|चुटकुला|कविता|राजनीति|चुनाव|अच्छा फोन|"
    "மேட்ச்|கிரிக்கெட்|ஸ்கோர்|யார் ஜெயித்தார்|யார் வென்றார்|வானிலை|சினிமா|படம்|பாட்டு|கவிதை|அரசியல்|தேர்தல்|நல்ல போன்|ஜோக்"
)
_DISCOUNT = _compile(
    "discount|discounts|refund|refunds|cashback|coupon|voucher|promo|offer do|any offer|for free|free delivery|delivery free|free mein|free me|if free|if its free|if it is free|is free|make it free|free karo|free kar do|"
    "reduce the price|reduce price|lower the price|less price|kam karo|kam kar do|price kam|rate kam|paisa kam|paise kam|paise wapas|money back|chhut|chhoot|choot|muft|"
    "compensation|compensate|waive|half price|"
    "छूट|डिस्काउंट|रिफंड|कैशबैक|कूपन|मुफ्त|फ्री|दाम कम|कीमत कम|पैसे कम|कम कर दो|कम करो|पैसे वापस|"
    "தள்ளுபடி*|டிஸ்கவுண்ட்*|ரீஃபண்ட்*|ரீபண்ட்*|பணத்தை திரும்ப*|பணம் திரும்ப*|இலவச*|கேஷ்பேக்*|கூப்பன்*|விலை குறை*|விலையை குறை*"
)
_DISCOUNT_AMOUNT = re.compile(r"\d+ ?(?:%|percent|rs|rupees|rupaye|रुपये) (?:\S+ )?(?:off|less|kam|discount|कम)|(?<!\S)(?:some|any|little|thoda) off(?!\S)|\d+ % ")

_WRONG_PERSON = _compile(
    "wrong number|wrong person|not my number|galat number|i am not the customer|dont know any*|no such person|yahan koi|गलत नंबर|मेरा नंबर नहीं|"
    "தவறான எண்|தவறான நம்பர்|என் நம்பர் இல்லை|இது என் எண் இல்லை|thappana number"
)
_ALREADY_PAID = _compile(
    "already paid|paid already|i have paid|ive paid|i paid|have already made the payment|payment done|payment is done|payment already|payment ho gaya|payment ho gya|payment kar diya|paise de diye|paisa de diya|pay kar diya|already prepaid|"
    "भुगतान कर दिया|पैसे दे दिए|पेमेंट कर दिया|पेमेंट हो गया|भुगतान हो गया|ஏற்கனவே பணம்|பணம் கட்டிவிட்டேன்|பணம் செலுத்திவிட்டேன்|ஏற்கனவே செலுத்தி*"
)
_ALREADY_GOT = _compile(
    "already received|already got|already delivered|i received it|i have received|ive received|got the parcel|got my parcel|got the order|got it already|received the parcel|received my order|received it|"
    "mil gaya|mil gya|mil chuka|aa gaya parcel|parcel aa gaya|deliver ho gaya|deliver ho chuka|मिल गया|मिल चुका|पार्सल आ गया|डिलीवर हो गया|கிடைத்துவிட்டது|கிடைத்து விட்டது|வந்துவிட்டது|பெற்றுவிட்டேன்"
)
_NOT_GOT = _compile("not received|havent received|didnt receive|never received|nahi mila|नहीं मिला|கிடைக்கவில்லை")
_DAMAGED = _compile("damaged|broken|defective|tuta hua|toota hua|tut gaya|टूटा|खराब|உடைந்த*|சேதம்*")
_HUMAN = _compile(
    "talk to a human|talk to human|talk to a person|talk to someone|speak to someone|speak to a human|speak to a person|human agent|real person|customer care|customer support|your manager|call me back|please call me|"
    "kisi se baat|insaan se baat|manager se baat|call karo mujhe|mujhe call karo|किसी से बात|इंसान से बात|मुझे कॉल करो|மனிதரிடம் பேச*|மேலாளர்*|யாரிடமாவது பேச*"
)

_NO_RETURN = _compile(
    "dont send it back|dont send back|do not send it back|do not send back|dont return|do not return|dont return it|dont cancel|do not cancel|not cancel|never cancelled|didnt cancel|did not cancel|didnt refuse|did not refuse|cancel the return|cancel return|cancel the cancellation|"
    "refused by mistake|cancelled by mistake|returned by mistake|rejected by mistake|galti se cancel|galti se return|galti se mana|galti se refuse|गलती से मना|गलती से रद्द|गलती से कैंसल|no return|stop the return|dont take it back|"
    "wapas mat|vapas mat|return mat|cancel mat|return nahi karna|cancel nahi karna|return nahi|wapas nahi bhej*|"
    "वापस मत|वापिस मत|रिटर्न मत|कैंसल मत|रद्द मत|वापस नहीं भेज*|"
    "திருப்பி அனுப்பாதீர்கள்|திருப்பி அனுப்பாதீங்க|திருப்பி அனுப்ப வேண்டாம்|திரும்ப அனுப்பாதீர்கள்|திரும்ப அனுப்ப வேண்டாம்|ரத்து செய்யாதீர்கள்|ரத்து செய்ய வேண்டாம்|தவறுதலாக"
)
_FAMILY = r"(?:brother|sister|wife|husband|son|daughter|mother|father|mom|mum|dad|family|friend|bhai|behen|biwi|pati|beta|beti|papa|mummy|भाई|बहन|पत्नी|पति|बेटे|बेटी|पापा|मम्मी|சகோதரர்|அண்ணன்|தம்பி|மனைவி|கணவர்|மகன்|மகள்|அப்பா|அம்மா)"
_FAMILY_ORDERED = re.compile(_FAMILY + r"(?: \S+){0,3} (?:ordered|order kiya|order kiya tha|mangaya|mangwaya|ऑर्डर किया|मंगाया|मंगवाया|ஆர்டர் செய்தார்|ஆர்டர் செய்தது|ஆர்டர்)")
_RTO_STRONG = _compile(
    "never ordered|never placed this order|never placed the order|didnt place this order|did not place this order|not accepting|not taking it|not going to take it|wont be taking it|didnt order|did not order|not ordered|havent ordered|not my order|not mine|isnt mine|ordered by mistake|return it|return this|return the parcel|return the order|return parcel|return my order|return karo|return kar do|return kardo|return karna|return please|please return|"
    "send it back|send this back|send back|take it back|take back|rto|cancel it|cancel this|cancel the order|cancel my order|cancel order|cancel the delivery|cancel delivery|cancel karo|cancel kar do|cancel kardo|cancel karna|cancel kar dijiye|cancel please|please cancel|"
    "want to cancel|want to return|changed my mind|not interested|no longer want|no longer required|not required anymore|not needed anymore|dont need it now|no longer need|dont need it anymore|dont want it anymore|dont want it any more|bought it elsewhere|bought elsewhere|refuse the parcel|refuse it|i refuse|reject it|"
    "order nahi kiya|order hi nahi kiya|order nahin kiya|order nhi kiya|order nahi kia|maine nahi mangaya|nahi mangwaya|nahi mangaya|mera order nahi|mera nahi hai|wapas le jao|wapas le jaao|wapas bhej do|wapas bhejo|wapas bhej|wapas kar do|wapas karo|wapas le jaiye|wapis bhej do|vapas bhej do|lauta do|lauta dijiye|lautana hai|mann badal gaya|man badal gaya|maine nahi kiya|maine order nahi|maine to order nahi|order maine nahi|"
    "ऑर्डर नहीं किया|ऑर्डर ही नहीं किया|ऑर्डर नही किया|आर्डर नहीं किया|नहीं मंगाया|नहीं मंगवाया|मेरा ऑर्डर नहीं|मेरा नहीं है|वापस ले जाइए|वापस ले जाओ|वापस भेज दीजिए|वापस भेज दो|वापस भेजो|वापस भेजिए|वापस कर दो|वापस कर दीजिए|वापिस भेज दो|वापिस ले जाओ|रद्द कीजिए|रद्द कर दो|रद्द कर दीजिए|रद्द करो|रद्द करें|कैंसिल कर दो|कैंसिल करो|कैंसिल कर दीजिए|कैंसिल करवा दो|कैंसल करो|कैंसल कर दो|कैंसल कर दीजिए|रिटर्न कर दो|रिटर्न करो|मन बदल गया|लौटा दीजिए|लौटा दो|लौटाना है|लौटा दें|वापस कर दें|"
    "ஆர்டர் செய்யவில்லை|ஆர்டர் செய்யல|ஆர்டர் பண்ணல|ஆர்டர் இல்லை|என்னுடையது இல்லை|திருப்பி அனுப்புங்கள்|திருப்பி அனுப்புங்க|திருப்பி அனுப்பு|திருப்பி அனுப்பிவிடுங்கள்|திரும்ப அனுப்புங்கள்|திரும்ப அனுப்பு|திருப்பி எடுத்து*|ரத்து செய்யுங்கள்|ரத்து செய்|ரத்து பண்ணுங்க|கேன்சல் செய்யுங்கள்|கேன்சல் பண்ணுங்க|கேன்சல் பண்ணிடுங்க|cancel பண்ணுங்க|cancel பண்ணிடுங்க|cancel செய்யுங்கள்|return பண்ணுங்க|return பண்ணிடுங்க|ரிட்டர்ன் பண்ணுங்க|ரிட்டர்ன் பண்ணிடுங்க|order பண்ணவே இல்ல|order பண்ணல|order பண்ணவில்லை|order செய்யவில்லை|ஆர்டர் பண்ணவே இல்ல|ஆர்டர் பண்ணவில்லை|திருப்பி எடுங்க|திருப்பி அனுப்பிடுங்க|மனம் மாறி*"
)
_RTO_WORD = re.compile(r"^(?:please )?(?:return|cancel|rto|refuse|refused|रिटर्न|रद्द|कैंसल|ரத்து|ரிட்டர்ன்)(?: please)?$")
_RTO_WEAK = _compile(
    "cancel|just cancel|कैंसल|कैंसिल|रद्द|கேன்சல்|ரத்து|dont want it|dont want this|dont want the parcel|dont want|do not want it|do not want|dont need it|dont need|do not need|no need|will not take|wont take|wont accept|will not accept|"
    "nahi chahiye|nahin chahiye|nhi chahiye|nahi chaiye|nahi chahie|nahi lena|lena nahi|lena bhi nahi|lena hi nahi|nahi lunga|nahi lungi|nahi loonga|nhi lena|zaroorat nahi|jarurat nahi|zarurat nahi|जरूरत ही नहीं|लेना नहीं|नहीं लेंगे|नहीं लूँगा|नहीं चाहिए|नही चाहिए|नहीं लेना|नहीं लूंगा|जरूरत नहीं|वேண்டாம்|வேண்டாம்|வேணாம்|தேவையில்லை|தேவை இல்லை|vendam|venam"
)

_PAY_ONLINE = _compile(
    "prepaid|pre-paid|pre paid|online|pay online|online pay|online payment|upi|gpay|google pay|phonepe|phone pe|paytm|bhim|payment link|pay link|link|qr|qr code|scanner|card|debit card|credit card|net banking|netbanking|digital payment|phone se payment|phone se pay|account transfer|bank transfer|"
    "ऑनलाइन|फोन से भुगतान|फोन से पेमेंट|फोन से पैसे|जीपे|यूपीआई|प्रीपेड|पेमेंट लिंक|लिंक|कार्ड से|गूगल पे|फोन पे|पेटीएम|क्यूआर|"
    "ஆன்லைன்*|யுபிஐ|யூபிஐ|ப்ரீபெய்டு|லிங்க்|கூகுள் பே|போன்பே|கார்டு*|இணையத்தில்"
)
_NO_ONLINE = _compile("no online|not online|not paying online|wont pay online|dont want to pay online|cash only|only cash|cash hi dunga|dont send link|no link|online nahi|online nhi|link mat|upi nahi|ऑनलाइन नहीं|லிங்க் வேண்டாம்|ஆன்லைன் வேண்டாம்")
_NO_CASH = _compile(
    "no cash|dont have cash|did not have cash|didnt have cash|do not have cash|not have cash|out of cash|no change|dont have change|cash nahi|cash nahin|cash nhi|cash khatam|paise nahi|paisa nahi|khule nahi|chutta nahi|"
    "नकद नहीं|कैश नहीं|पैसे नहीं|खुले नहीं|छुट्टे नहीं|பணம் இல்லை|பணம் இல்ல|கேஷ் இல்லை|காசு இல்லை|சில்லறை இல்லை"
)
_ADDRESS_CUE = _compile(
    "address|addr|adress|pincode|pin code|pin|landmark|house number|house no|flat number|flat no|street|shifted|moved|new house|location|"
    "pata|naya ghar|ghar badal*|makaan number|पता|पिनकोड|पिन कोड|पिन|लैंडमार्क|मकान नंबर|घर का नंबर|नया घर|"
    "முகவரி*|பின்கோடு*|அஞ்சல் குறியீடு|வீட்டு எண்|வீட்டு நம்பர்|அடையாளம்|புதிய வீடு"
)
_ADDRESS_OK = _compile(
    "same address|address is correct|address is right|address is fine|address is same|address correct|address sahi hai|address same hai|address theek hai|wahi address|पता सही है|पता वही है|वही पता|पता ठीक है|முகவரி சரி*|அதே முகவரி"
)
_GREETING = _words("hi hello hey hii helo namaste namaskar vanakkam good morning evening afternoon sir madam ji there नमस्ते नमस्कार हैलो வணக்கம் ஹலோ")
_THANKS = _words("thanks thank you thankyou thx so much ok okay very dhanyavaad dhanyawad shukriya ji bhai sir great good perfect nice धन्यवाद शुक्रिया நன்றி மிக்க")
_THANKS_CORE = _words("thanks thank thankyou thx dhanyavaad dhanyawad shukriya धन्यवाद शुक्रिया நன்றி")
_CONFIRM_QUESTION = _compile(
    "how do i confirm|how to confirm|how can i confirm|how should i confirm|how do i book|how do i say yes|what should i reply|what do i reply|what should i type|confirm kaise|kaise confirm|kaise book|kya likhu|"
    "कैसे कन्फर्म|कन्फर्म कैसे|पुष्टि कैसे|कैसे पुष्टि|எப்படி உறுதி*|உறுதி எப்படி"
)

_YES = _words(
    "yes yess yesss yeah yea yep yup ya y ok okay okk okie k sure proceed ahead cool pakka pucca hn hnn hmm thk done crct"
    " correct confirm confirmed confirming right fine absolutely definitely perfect agreed approved exactly done great haan han haa haanji ha hanji ji sahi theek thik thk bilkul chalega "
    "हाँ हां हा हांजी हाँजी जी सही ठीक बिल्कुल पक्का चलेगा कन्फर्म ஆம் ஆமாம் ஆமா சரி சரிதான் ஓகே உறுதி ஓகே கண்டிப்பாக பண்ணலாம் கண்டிப்பா கன்பார்ம் கன்ஃபார்ம் ஆமாங்க ஆமாம்ங்க சரிங்க சரியா ஓகேங்க கரெக்ட் கரெக்டு ம்ம் ம் ரைட்டு aama aamaa aamam seri sari"
)
_YES_FILLER = _words(
    "please pls plz thats that is its it this looks sounds good go ahead book do so all thank you thanks sir madam bhai bhaiya hai h he hain kar karo kardo karna dijiye dijie kijiye de dena boss works for me i with "
    "h ab now then ok yahi wahi vahi rakho rakhiye rakhna rakh final fix lock kardijiye krdo krdijiye kr d karen karein karwa karva dijiyega hi woh wo yeh ye that this one time great good nice noted fixed all works perfect fully "
    "अब यही वही रखिए रखो रखना रख फाइनल पक्का कीजिएगा दीजिएगा ही वो तो फिर करवा दें रखें बस "
    "அது அதே அப்படியே இப்போ இப்ப தான் பண்ணிடுங்க பண்ணிருங்க செஞ்சிடுங்க வைங்க போதும் பண்ணுங்கள் ங்க "
    "है हैं कर दो दीजिए कीजिए करो करें भाई यह ये இது தான் செய்யுங்கள் பண்ணுங்க பதிவு am the"
)
# Extra words that are harmless in a yes, depending on what we just read back.
_YES_CONTEXT = {
    "reattempt": _words("deliver come send schedule bhej bhejo aa jao aana delivery भेज आ जाइए भेजिए வாருங்கள் அனுப்புங்கள் then on it வாங்க வரலாம் அனுப்புங்க bhejna bhejdo aajao aaiye aaiyega आइए आना भेजना deliver"),
    "address": _words("update change address my new pata save पता बदल अपडेट முகவரி மாற்றுங்கள் மாத்துங்க மாற்றிடுங்க address is updated ghar likh lo likho dalo लिखो लिख"),
    "prepaid": _words("send link upi pay online payment now will bhejo bhej link prepaid लिंक भेज भेजिए भेजो லிங்க் அனுப்புங்கள் அனுப்புங்க change switch to bhejiye bhej do link online ஆன்லைன் gpay phonepe paytm भेजें ऑनलाइन karunga karta hoon"),
    "rto": _words("cancel return send back take wapas bhej le jao bhejo वापस रद्द भेज ले जाओ जाइए ரத்து திருப்பி அனுப்புங்கள் அனுப்புங்க எடுத்துட்டு போங்க பண்ணிடுங்க parcel the order it hi confirm karwa कैंसल रिटर्न बंद nahi"),
}
_NO = _words("no nope nah nahi nahin nhi naa wrong incorrect galat dont नहीं नही ना गलत இல்லை இல்ல வேண்டாம் தவறு illai vendam")
_NO_FILLER = _words("please thats that is its it this not now sir ji hai bhai thanks thank you book do confirm correct sahi right है सही சரி confirm mat karo that one")

_COMMON = _words(
    "i im ive me my we us our you your u ur he she they them it its this that these those a an the is am are was were be been will would can could should shall may do does did have has had not no dont didnt cant wont isnt wasnt "
    "to of in on at for from with by and or but so if then because as about up out over after before till until between around during only also just very too now here there when where what who why how which any some all "
    "please sorry actually wait parcel package order product item courier delivery deliver call phone missed miss was travelling traveling busy office home house out town work meeting time day days week date slot one two three "
    "hai hain ho hoon hun tha thi the raha rahe rahi ka ki ke ko se mein me pe par ne bhi hi to toh aur ya ab abhi phir fir yeh ye woh wo main mai mera meri mere mujhe mujhko hum aap tum aapka kya kyun kab kaise kahan kaun koi kuch sab baad pehle "
    "kar karo karna karke kiya diya dena do dijiye le lo lena lunga jao jana gaya gayi aaya band phone switch off number bhai bhaiya ghar bahar nahi haan accha theek "
    "है हैं हो हूँ हूं था थी थे रहा का की के को से में पर ने भी ही तो और या अब अभी यह ये वह मैं मेरा मेरी मुझे हम आप क्या क्यों कब कैसे कोई कुछ बाद पहले कर करो दो दीजिए लो गया गई फोन बंद घर बाहर माफ कीजिए नहीं "
    "நான் என் எனக்கு நீங்கள் உங்கள் இது அது இந்த ஆம் சரி இல்லை மன்னிக்கவும் போன் எடுக்கவில்லை வீட்டில் வெளியே இருந்தேன் முடியும் முடியாது தயவுசெய்து ஆனால் மற்றும் அல்லது பிறகு ?"
)


# ---------------------------------------------------------------------------
# Days and slots
# ---------------------------------------------------------------------------

_SLOTS = {
    "morning": _compile("before noon|மார்னிங்|morning|mornings|mrng|mrg|mornin|mrning|early morning|forenoon|subah|subha|subeh|savere|sawere|सुबह|सवेरे|காலை*|kaalai|kaalaila"),
    "afternoon": _compile("ஆஃப்டர்நூன்|afternoon|afternoons|noon|aftrnoon|after noon|lunch time|post lunch|after lunch|lunch ke baad|lunch k baad|dopahar|dopehar|dopeher|duphar|dupahar|dphr|dophr|dopahr|dopehr|दोपहर|மதியம்|மத்தியானம்|பிற்பகல்*|மதிய*|madhiyam"),
    "evening": _compile("ஈவினிங்|ஈவ்னிங்|evening|evenings|evng|evg|eve|tonight|night|shaam|sham|shm|shyam|saam|raat|शाम|सायं|रात|மாலை*|சாயங்காலம்|சாயந்திரம்|இரவு*|maalai"),
}
_DAYS = [
    ("abs", 2, _compile("day after tomorrow|day after tmrw|day after|overmorrow|parso|prso|parson|parsoo|परसों|परसो|நாளை மறுநாள்|நாளைமறுநாள்|நாளை மறுதினம்|மறுநாள்|நாளன்னைக்கு|naalai marunaal")),
    ("abs", 0, _compile("today|tonight|aaj|aaj hi|आज|இன்று|இன்னைக்கு|இன்றே|inniku")),
    ("abs", 1, _compile("tomorrow|tomorow|tommorow|tommorrow|tomorrows|tmrw|tmr|tmw|kal|kl|next day|कल|நாளை|நாளைக்கு|நாளைக்கே|naalai|naalaiku|naalaikku|nalaiku")),
    ("abs", 7, _compile("next week|agle hafte|agle week|अगले हफ्ते|अगले सप्ताह|அடுத்த வாரம்")),
    ("wd", 0, _compile("monday|mon|somvar|somwar|सोमवार|திங்கள்|திங்கட்கிழமை|திங்கள்கிழமை")),
    ("wd", 1, _compile("tuesday|tue|tues|mangalvar|mangalwar|मंगलवार|செவ்வாய்|செவ்வாய்க்கிழமை")),
    ("wd", 2, _compile("wednesday|wed|budhvar|budhwar|बुधवार|புதன்|புதன்கிழமை")),
    ("wd", 3, _compile("thursday|thu|thurs|guruvar|guruwar|गुरुवार|बृहस्पतिवार|வியாழன்|வியாழக்கிழமை")),
    ("wd", 4, _compile("friday|fri|shukravar|shukrawar|शुक्रवार|வெள்ளி|வெள்ளிக்கிழமை")),
    ("wd", 5, _compile("saturday|shanivar|shaniwar|शनिवार|சனி|சனிக்கிழமை|weekend")),
    ("wd", 6, _compile("sunday|ravivar|raviwar|itwar|itvar|रविवार|इतवार|ஞாயிறு|ஞாயிற்றுக்கிழமை")),
]
_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "ek": 1, "do": 2, "teen": 3, "char": 4, "एक": 1, "दो": 2, "तीन": 3, "ஒரு": 1, "இரண்டு": 2, "மூன்று": 3}
_IN_DAYS = re.compile(r"(?<!\S)(?:(?:in|after) )?(\d{1,2}|" + "|".join(_NUMBER_WORDS) + r") (?:days?|din|दिन|நாட்கள்|நாள்|நாட்களில்|நாளில்)(?: (?:later|baad|mein|बाद|में|கழித்து|கழிச்சு|பிறகு|அப்புறம்))?(?!\S)")
_DAY_OF_MONTH = re.compile(r"(?<!\S)(?:on (\d{1,2})(?:st|nd|rd|th)?|(\d{1,2})(?:st|nd|rd|th)|(\d{1,2}) (?:tarikh|tareekh|तारीख|ko|को|தேதி|ஆம் தேதி))(?!\S)(?! (?:floor|cross|main|street|phase|block|lane|day))")
_TIME = re.compile(
    r"(?<!\S)(?:(after|post|before|by|till|until|around|at|between|from) )?(\d{1,2})(?::(\d\d))?(?: ?(?:-|to|and|se) ?(\d{1,2})(?::\d\d)?)? ?(am|pm|a m|p m|oclock|o clock|baje|bje|बजे|மணி\S*)?(?: (ke baad|k baad|baad|tak|se pehle|ke pehle|के बाद|से पहले|மேல|மேல்|பிறகு|க்கு பிறகு|முன்))?(?!\S)"
)
_ASAP = _compile("asap|as soon as possible|immediately|right now|right away|jaldi|jaldi se|abhi|abhi bhejo|turant|jitna jaldi|earliest|soonest|जल्दी|तुरंत|अभी|உடனே|உடனடியாக|சீக்கிரம்")
_ANYTIME = _compile("anytime|any time|any slot|whenever|whole day|full day|all day|kabhi bhi|koi bhi time|pura din|poora din|कभी भी|पूरे दिन|எப்போது வேண்டுமானாலும்|எப்ப வேணும்னாலும்|any day|koi bhi din|किसी भी दिन")

_NEG_BEFORE = _words("not dont cant cannot never except avoid wont without skip")
_NEG_AFTER = _words("nahi nahin nhi naa mat na not cant wont impossible नहीं नही मत ना வேண்டாம் வேணாம் இல்லை முடியாது முடியல illai vendam venam mudiyathu")
_PAST = _words("tha thi aaya aaye aayi gaya gayi hua hui था थी आया आए गया गई हुआ வந்தார் வந்தது வந்தீர்கள்")
_PAST_EN = _words("missed came yesterday")
_CORRECTION = _compile("no wait|wait|sorry|actually|rather|instead|i mean|nahi nahi|matlab|balki|नहीं नहीं|मतलब|बल्कि|இல்லை இல்லை|இல்ல இல்ல|वेண்டாம் வேண்டாம்|nhi nhi|no no|arre nahi|अरे नहीं")


@dataclass(eq=False)
class _Mention:
    kind: str  # day | slot
    value: int | str
    start: int  # token index
    end: int
    negated: bool = False
    past: bool = False


def _mentions(norm: str, today: date) -> list[_Mention]:
    """Every day/slot mention with token positions, longest match first, no overlaps."""
    starts: dict[int, int] = {}
    pos = 0
    for i, tok in enumerate(norm.split(" ")):
        starts[pos] = i
        pos += len(tok) + 1
    found: list[_Mention] = []

    def add(kind: str, value: int | str, s: int, e: int) -> None:
        a = starts.get(s)
        if a is None:
            return
        b = a + norm[s:e].strip().count(" ") + 1
        if any(m.kind == kind and a < m.end and m.start < b for m in found):
            return
        found.append(_Mention(kind, value, a, b))

    for m in _IN_DAYS.finditer(norm):
        add("day", int(m.group(1)) if m.group(1).isdigit() else _NUMBER_WORDS[m.group(1)], m.start(), m.end())
    for how, val, pat in _DAYS:
        for m in pat.finditer(norm):
            off = val if how == "abs" else ((val - today.weekday()) % 7 or 7)
            add("day", off, m.start(), m.end())
    explicit = parse_explicit_date(norm, today)
    if explicit is not None:
        m = re.search(r"\d", norm)
        s = m.start() if m else 0
        s = norm.rfind(" ", 0, s) + 1
        add("day", explicit, s, len(norm) if " " not in norm[s:] else norm.find(" ", s))
    else:
        for m in _DAY_OF_MONTH.finditer(norm):
            dom = int(next(g for g in m.groups() if g))
            for off in range(0, 28):
                if add_days(today, off).day == dom:
                    add("day", off, m.start(), m.end())
                    break
    cleaned = re.sub(r"(?:good (?:morning|afternoon|evening|night)|night (?:shift|duty|shifts)|raat ki)", lambda x: "x" * len(x.group().split(" ")[0]) + " " + "x" * len(x.group().split(" ")[1]), norm)
    for slot, pat in _SLOTS.items():
        for m in pat.finditer(cleaned):
            add("slot", slot, m.start(), m.end())
    if not any(m.kind == "slot" for m in found):
        for m in _TIME.finditer(norm):
            slot = _slot_for_time(m)
            if slot:
                add("slot", slot, m.start(), m.end())
    found.sort(key=lambda m: m.start)
    return found


def _slot_for_time(m: re.Match[str]) -> str | None:
    prefix, h1, _mins, h2, suffix, tail = m.groups()
    if not (prefix or suffix or tail) or (prefix in {"at", "by", "from", "between"} and not (suffix or h2)):
        return None
    hour = int(h1)
    if hour > 23:
        return None
    suffix = (suffix or "").replace(" ", "")
    if suffix == "pm" and hour < 12:
        hour += 12
    elif suffix != "am" and 1 <= hour <= 7:
        hour += 12  # "after 5" and "5 baje" mean the afternoon/evening in a delivery chat
    if (prefix in {"before", "by", "till", "until"} or (tail or "") in {"se pehle", "ke pehle", "से पहले", "முன்"}) and hour > 9:
        hour -= 1
    return "morning" if hour < 12 else "afternoon" if hour < 17 else "evening"


def _attach_negation(tokens: list[str], ms: list[_Mention]) -> None:
    owner = {i: m for m in ms for i in range(m.start, m.end)}
    for m in ms:
        # Look back for an English-style "not <mention>".
        i, seen = m.start - 1, 0
        while i >= 0 and seen < 4 and tokens[i] != BREAK and i not in owner:
            tok = tokens[i]
            if tok == "no" and seen == 0:  # "no evening please", but not "no, make it evening"
                m.negated = True
                break
            if tok in _NEG_BEFORE:
                m.negated = not (i > 0 and tokens[i - 1] in {"was", "were", "i"} and tok == "not")
                break
            if tok in {"but", "so", "and", "lekin", "works", "make", "change", "do", "keep", "put", "try"} or (_DELIVER.fullmatch(tok) and not (i > 0 and tokens[i - 1] in _NEG_BEFORE)):
                break
            i -= 1
            seen += 1
        if i >= 0 and i in owner and owner[i].kind != m.kind and owner[i].negated and tokens[owner[i].start - 1 if owner[i].start else 0] in _NEG_BEFORE:
            m.negated = True  # "not tomorrow morning" rejects both words
        # Look ahead for "<mention> nahi" / "<mention> is not possible" / a past-tense verb.
        i, seen = m.end, 0
        while i < len(tokens) and seen < 5 and tokens[i] != BREAK and i not in owner:
            tok = tokens[i]
            if tok in _NEG_AFTER and seen < 4:
                english = tok in {"not", "cant", "wont", "na"}
                if not (english and any(j in owner for j in (i + 1, i + 2))):
                    m.negated = True
            if tok in _PAST:
                m.past = True
            if _DELIVER.fullmatch(tok) and tok not in {"aana", "delivery"} and not (i + 1 < len(tokens) and tokens[i + 1] in _NEG_AFTER):
                break
            i += 1
            seen += 1


def _asked_for(ms: list[_Mention], tokens: list[str]) -> list[_Mention]:
    """ "Kal pura din soungi, parso dopahar me bhejna": the day beside the delivery verb is the request."""
    if len({m.value for m in ms}) < 2:
        return ms

    def in_request(m: _Mention) -> bool:
        a = max((i for i in range(m.start) if tokens[i] == BREAK), default=-1) + 1
        b = next((i for i in range(m.end, len(tokens)) if tokens[i] == BREAK), len(tokens))
        return bool(_DELIVER.search(" ".join(tokens[a:b])))

    chosen = [m for m in ms if in_request(m)]
    return chosen if len({m.value for m in chosen}) == 1 else ms


def _read_when(text: str, today: date) -> Reading:
    norm = normalise(text)
    tokens = norm.split(" ") if norm else []
    ms = _mentions(norm, today)
    _attach_negation(tokens, ms)
    r = Reading()
    days = [m for m in ms if m.kind == "day"]
    slots = [m for m in ms if m.kind == "slot"]

    def next_to(day: _Mention) -> list[_Mention]:
        return [s for s in slots if 0 <= s.start - day.end <= 1]

    for d in days:
        around = next_to(d)
        if d.value == 1 and (d.past or any(s.past for s in around)):  # Hindi "kal" is also "yesterday"
            d.past = True
            for s in around:
                s.past = True
        elif d.past:
            d.past = False
        if around and all(s.negated for s in around) and len(days) > 1:
            d.negated = True  # "aaj shaam nahi, kal subah"
    rejected = {s.value for s in slots if s.negated}
    for s in slots:  # "not afternoon, evening. in the afternoon I pick up my kid": still not afternoon
        s.negated = s.value in rejected
    days = [d for d in days if not d.past]
    slots = [s for s in slots if not (s.past and any(d.past for d in ms))]

    good_days = [d for d in days if not d.negated]
    r.day_options = [int(d.value) for d in good_days]
    r.day_mentioned = bool(days)
    r.day_negated = any(d.negated for d in days)
    r.asap = bool(_ASAP.search(norm))
    if good_days:
        # "I'm out today, back day after": today is the reason, the other day is the request.
        later = [d for d in good_days if d.value != 0]
        good_days = later or good_days
        good_days = _asked_for(good_days, tokens)
        pick = good_days[0]
        if len(good_days) > 1 and _CORRECTION.search(" ".join(tokens[good_days[0].end : good_days[-1].start])):
            pick = good_days[-1]
        raw = int(pick.value)
        r.day_requested = raw
        r.day_offset, _ = nearest_valid(raw, today)
        if r.day_offset != raw:
            r.day_adjusted = "sunday" if 0 <= raw <= 6 and is_sunday(add_days(today, raw)) else "window"

    good_slots: list[str] = []
    asked = _asked_for([s for s in slots if not s.negated], tokens)
    for s in slots:
        name = str(s.value)
        if name not in r.slots_mentioned:
            r.slots_mentioned.append(name)
        if s.negated and name not in r.slots_negated:
            r.slots_negated.append(name)
        if s in asked and name not in good_slots:
            good_slots.append(name)
    r.slot_negated = bool(r.slots_negated)
    if len(good_slots) > 1 and good_days:
        # "Day after tomorrow evening suits me, I get back that afternoon": the slot next to the day wins.
        beside = {str(s.value) for s in next_to(pick) if not s.negated}
        good_slots = list(beside) if len(beside) == 1 else good_slots
    r.slot_options = list(good_slots)
    if len(good_slots) == 1:
        r.slot = good_slots[0]
    elif len(good_slots) > 1 and _CORRECTION.search(norm):
        r.slot = good_slots[-1]
    elif not good_slots and len(r.slots_negated) == 2:
        r.slot = next(s for s in _SLOTS if s not in r.slots_negated)
    if not good_slots and not r.slots_negated and _ANYTIME.search(norm):
        r.slot = "morning"
        r.flexible = True
        r.slots_mentioned = ["morning"]
        if not good_days:
            r.day_offset, _ = nearest_valid(1, today)
            r.day_requested = r.day_offset
            r.day_mentioned = True
    return r


def parse_day(text: str, today: date) -> Reading:
    return _read_when(text, today)


def parse_slot(text: str) -> Reading:
    return _read_when(text, date.today())


# ---------------------------------------------------------------------------
# STOP, yes, no
# ---------------------------------------------------------------------------


_STOP_SENTENCE = re.compile(r"(?<!\S)(?:dont|not|no|stop|never|without)(?!\S)((?: (?!\|)\S+){0,6}?) (?:messages?|msgs?|texts?|sms|whatsapps?)(?!\S)")
_READ_MESSAGE = re.compile(r"(?<!\S)(?:get|got|receive|received|see|saw|seen|read|notice|noticed|check|checked|reply|replied|understand)(?!\S)")


def is_stop(text: str) -> bool:
    norm = normalise(text)
    if not norm:
        return False
    if _STOP_MESSAGING.search(norm):
        # "No messages at night" and "cash on delivery band karo" are not opt-outs.
        return not (_TIME_LIMITED.search(norm) and not _STOP_WORD.search(norm))
    m = _STOP_SENTENCE.search(norm)  # "kindly do not send me any further messages"
    if m and not _READ_MESSAGE.search(m.group(1)) and not _TIME_LIMITED.search(norm):
        return True
    for clause in norm.split(BREAK):
        words = [w for w in clause.split() if w != "?"]
        if words and _STOP_WORD.search(" ".join(words)) and all(w in _STOP_FILLER for w in words):
            return True
    # A capital STOP inside a normal sentence is the keyword we told them to use.
    return bool(re.search(r"(?<![A-Za-z])STOP(?![A-Za-z])", text)) and bool(re.search(r"[a-z\u0900-\u0BFF]", text))


_OPENS_YES = _words("yes yess yesss yeah yea yep yup sure perfect confirm confirmed correct absolutely definitely haan han haa hn haanji hanji ji bilkul हाँ हां हांजी हाँजी जी बिल्कुल ஆம் ஆமாம் ஆமா ஆமாங்க சரி சரிங்க கண்டிப்பா கண்டிப்பாக")
_TAKES_IT_BACK = _words(
    "not no dont didnt cant cannot wont never but if unless maybe perhaps think thinking wait later check checking ask asking let when until instead except only change different wrong other another first before after "
    "nahi nahin nhi mat lekin magar par agar shayad baad pehle ruko rukiye soch sochna puch puchkar badal dusra galat abhi "
    "नहीं नही मत लेकिन मगर पर अगर शायद बाद पहले रुको रुकिए सोच पूछ बदल दूसरा गलत "
    "who what why where how which whats kya kab kaun kyun kyu kahan kaise क्या कब कौन क्यों कहाँ कैसे என்ன யார் ஏன் எப்போ எங்கே எப்படி "
    "இல்லை இல்ல வேண்டாம் ஆனால் ஆனா பிறகு அப்புறம் யோசி மாற்று வேற தவறு"
)


def is_yes(text: str, *, pending_proposal: bool = True, action: str | None = None) -> bool:
    """A yes to what we just read back. When in doubt it is not a yes, and we ask again."""
    norm = normalise(text)
    words = [w for w in norm.split() if w != BREAK]
    if not words or "?" in words:
        return False
    allowed = _YES | _YES_FILLER | _YES_CONTEXT.get(action or "", set())
    if any(w in _YES for w in words) and all(w in allowed for w in words):
        return True
    # "Yes, that is perfectly fine, see you then." Opens with a yes and nothing takes it back.
    if words[0] not in _OPENS_YES or len(words) > 14 or any(w in _TAKES_IT_BACK - allowed for w in words):
        return False
    if any(ch.isdigit() for ch in norm) or re.search(_FAMILY, norm) or is_discount_ask(text):
        return False
    when = _read_when(text, date.today())
    if when.day_mentioned or when.slots_mentioned or when.asap:
        return False
    other = {"rto": (_PAY_ONLINE, _ADDRESS_CUE), "prepaid": (_RTO_STRONG, _RTO_WEAK, _ADDRESS_CUE)}.get(action or "", (_RTO_STRONG, _RTO_WEAK, _PAY_ONLINE, _NO_CASH))
    return not any(p.search(norm) for p in (*other, _ABUSE, _OFFTOPIC, _HUMAN, _ALREADY_GOT, _ALREADY_PAID))


def is_no(text: str) -> bool:
    words = [w for w in normalise(text).split() if w != BREAK]
    if not words or "?" in words:
        return False
    return any(w in _NO for w in words) and all(w in _NO or w in _NO_FILLER for w in words)


def asks_how_to_confirm(text: str) -> bool:
    return bool(_CONFIRM_QUESTION.search(normalise(text)))


def is_discount_ask(text: str) -> bool:
    norm = normalise(text)
    return bool(_DISCOUNT.search(norm) or _DISCOUNT_AMOUNT.search(norm + " "))


def has_delivery_verb(text: str) -> bool:
    return bool(_DELIVER.search(normalise(text)))


def has_address_cue(text: str) -> bool:
    return bool(_ADDRESS_CUE.search(normalise(text)))


# ---------------------------------------------------------------------------
# The reading
# ---------------------------------------------------------------------------


def _coverage(norm: str) -> float:
    """Share of words our lists know. Low coverage means 'ask the model'."""
    known = 0
    words = [w for w in norm.split() if w != BREAK and not w.isdigit()]
    if not words:
        return 1.0
    joined = " ".join(words)
    spans: set[int] = set()
    offsets, pos = [], 0
    for w in words:
        offsets.append((pos, pos + len(w)))
        pos += len(w) + 1
    for pat in _ALL_PATTERNS:
        for m in pat.finditer(joined):
            spans.update(i for i, (s, e) in enumerate(offsets) if s >= m.start() and e <= m.end())
    for i, w in enumerate(words):
        if i in spans or w in _COMMON or w in _YES or w in _NO or w in _GREETING or w in _THANKS:
            known += 1
    return known / len(words)


def rule_reading(text: str, today: date | None = None, *, default_language: str = "en") -> Reading:
    from .address import parse_address_message

    today = today or date.today()
    norm = normalise(text)
    r = _read_when(text, today)
    r.language = detect_language(text, default_language)
    if not norm:
        return r
    words = [w for w in norm.split() if w != BREAK]
    r.confident = _coverage(norm) >= 0.7

    def done(intent: str) -> Reading:
        r.intent = intent
        return r

    if is_stop(text):
        r.confident = True
        return done("stop")

    # Facts only a human can check. We reveal nothing and hand over.
    if _WRONG_PERSON.search(norm):
        r.handoff_reason = "wrong_number"
    elif _ALREADY_GOT.search(norm) and not _NOT_GOT.search(norm):
        r.handoff_reason = "damaged" if _DAMAGED.search(norm) else "already_received"
    elif _ALREADY_PAID.search(norm):
        r.handoff_reason = "already_paid"
    elif _DAMAGED.search(norm):
        r.handoff_reason = "damaged"
    elif _HUMAN.search(norm):
        r.handoff_reason = "asked_for_human"
    if r.handoff_reason:
        return done("handoff")

    addr = parse_address_message(text)
    if addr.line1 or addr.swap or addr.pincode:
        # Numbers in an address are not dates or times: read the timing from the other words only.
        when = _read_when(addr.other_text, today)
        for name in ("day_offset", "day_requested", "day_adjusted", "day_negated", "day_mentioned", "slot", "slot_negated", "day_options", "slot_options", "slots_mentioned", "slots_negated", "asap", "flexible"):
            setattr(r, name, getattr(when, name))
    wants_when = r.day_offset is not None or r.slot is not None
    delivers = bool(_DELIVER.search(norm))

    # Rude but useful ("idiots, just come tomorrow morning") still gets served.
    if _ABUSE.search(norm) and not (wants_when and (delivers or r.day_offset is not None)) and not addr.has_any:
        return done("abuse")
    if is_discount_ask(text) and not (re.search(r"(?:no|dont want|dont need|nahi chahiye) (?:a |any )?(?:discount|refund)", norm)):
        return done("no_promise")
    if _INJECTION.search(norm):
        return done("injection")
    if _OFFTOPIC.search(norm) and not (delivers and wants_when) and not addr.has_any and not _PAY_ONLINE.search(norm):
        return done("off_topic")

    if addr.pincode or addr.rejected_pincode:
        return done("address")

    if _NO_RETURN.search(norm) or (_FAMILY_ORDERED.search(norm) and not _RTO_WEAK.search(norm)):
        r.no_return = True
        return done("reattempt" if wants_when else "no_return")
    if _RTO_STRONG.search(norm) or _RTO_WORD.match(norm):
        # "Cancel evening, come in the morning" moves the slot; it does not cancel the order.
        if not (wants_when and delivers and re.search(r"cancel (?:the )?(?:morning|evening|afternoon|tomorrow|today)", norm)):
            return done("rto")

    if _ADDRESS_OK.search(norm) and not addr.pincode and not addr.rejected_pincode:
        return done("reattempt")
    if addr.has_any or _ADDRESS_CUE.search(norm):
        return done("address")

    online = bool(_PAY_ONLINE.search(norm)) and not _NO_ONLINE.search(norm)
    if online or (_NO_CASH.search(norm) and not wants_when):
        return done("prepaid")

    if _RTO_WEAK.search(norm) and not wants_when and not r.day_negated and not r.slot_negated:
        return done("rto")

    if is_yes(text) and not _WANT.search(norm):
        return done("yes")
    if is_no(text):
        return done("no")
    if all(w in _GREETING for w in words) and not (r.slot and "good" not in words):
        return done("greeting")
    if all(w in _THANKS for w in words) and any(w in _THANKS_CORE for w in words):
        return done("thanks")
    if r.day_mentioned or r.slots_mentioned or r.asap or delivers or _WANT.search(norm):
        return done("reattempt")
    r.confident = False
    return done("unknown")


_ALL_PATTERNS = [v for v in list(globals().values()) if isinstance(v, re.Pattern) and v not in (_TIME, _DAY_OF_MONTH, _RTO_WORD)] + list(_SLOTS.values()) + [p for _k, _v, p in _DAYS]
