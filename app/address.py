"""Address parser. Runs on our server only: address messages are never sent to a model.

Order of work:
  1. take the pincode out (six digits, or a wrong length we must reject)
  2. split the rest into sentences and comma parts
  3. pull the landmark out using "near X" / "X ke paas" / "X அருகில்"
  4. drop chat words ("the address is wrong", "deliver tomorrow")
  5. what is left is the house and street line
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_DIGITS = str.maketrans("०१२३४५६७८९௦௧௨௩௪௫௬௭௮௯", "01234567890123456789")

_PIN_WORD = r"(?:pin\s*code|pincode|postal\s*code|zip\s*code|zip|pin|पिन\s*कोड|पिनकोड|पिन|பின்\s*கோடு|பின்கோடு|பின்|அஞ்சல்\s*குறியீடு)"
_LABELLED = re.compile(_PIN_WORD + r"\s*(?:is|no|number|hai|है|:|-|–|=)*\s*(\d[\d ]{2,8}\d)(?!\d)", re.IGNORECASE)
_BARE = re.compile(r"(?<![\d/-])(\d{3}\s\d{3}|\d{5,7})(?![\d/-])")
_NEGATED_PIN = re.compile(r"(?:\bnot|\binstead of|\bwas)\s+" + _PIN_WORD + r"?\s*$|^\s*(?:nahi|nahin|नहीं|இல்லை|wrong|galat)\b", re.IGNORECASE)

_PRE = re.compile(
    r"(?:^|(?<=[\s,]))(?:near\s*by|nearby|near\s+to|near|opposite\s+to|opposite|opp\.?|beside|behind|next\s+to|close\s+to|adjacent\s+to|in\s+front\s+of|"
    r"land\s*mark|लैंडमार्क|லேண்ட்மார்க்|அடையாளம்|पहचान(?:\s+के\s+लिए)?|pehchan(?:\s+ke\s+liye)?)\s*(?:is|hai|है|:|-|–|=)?\s+(?=\S)",
    re.IGNORECASE,
)
_POST = re.compile(
    r"\s+(?:se\s+aage|ke\s+aage|के\s+आगे|ke\s+pas|ke\s+paas|ke\s+pass|k\s+paas|k\s+pas|ke\s+saamne|ke\s+samne|ke\s+peeche|ke\s+piche|ke\s+bagal(?:\s+mein)?|ke\s+nazdeek|ke\s+najdik|"
    r"के\s+पास|के\s+सामने|के\s+पीछे|के\s+बगल(?:\s+में)?|के\s+नज़दीक|के\s+नजदीक|"
    r"அருகில்|அருகே|பக்கத்தில்|பக்கத்துல|பக்கம்|எதிரில்|எதிர்ல|எதிரே|எதிர்ப்புறம்|பின்னால்|கிட்ட|பின்னாடி|kitta|pakkathula)(?=$|[\s,.।])(?:\s+(?:hai|है|உள்ளது|இருக்கிறது))?",
    re.IGNORECASE,
)
# Words that make a sentence about the address, not part of it.
_CHAT = re.compile(
    r"\b(?:address|adress|addr|wrong|incorrect|missing|galat|update|change|correct|sorry|please|kripya|pata|sahi|poora|naya|badal\w*|adhoora|full|complete|new|"
    r"it|its|is|was|my|the|to|as|hai|hain|tha|thi|he|ka|ki|ke|ko|mera|meri|house\s+(?:no|number)|ghar|makaan|number|note|kar|karo|do|dijiye|actually|and|aur|also|no|yes|haan|ok|deliver|here|at|"
    r"shifted|moved|have|has|we|i|send|parcel|there|yahan|par|pe|same|only|just|again|now|ab|hi|hello)\b|"
    r"पता|गलत|ग़लत|सही|नया|पूरा|मेरा|बदल\S*|है|हैं|था|घर|मकान|का|की|को|नंबर|कर|दीजिए|दो|करो|माफ़?|कीजिए|कृपया|अब|यह|और|में|अधूरा|हाँ|"
    r"முகவரி\S*|தவறு|தவறாக|தவறான|சரியான|புதிய|முழு|என்|வீட்டு|எண்|நம்பர்|இல்லை|மாற்ற\S*|உள்ளது|இது|மன்னிக்கவும்|தயவுசெய்து|ஆம்",
    re.IGNORECASE,
)
_PLACE = re.compile(
    r"\b(?:flat|plot|house|door|villa|villas|building|bldg|tower|apartments?|apt|floor|block|wing|colony|nagar|sector|lane|cross|street|st|road|rd|marg|extension|enclave|vihar|avenue|khand|"
    r"puram|layout|phase|gali|mohalla|society|residency|heights|towers|main\s+(?:road|gate|street)|\d+(?:st|nd|rd|th)\s+main|garden|gardens|park|stage|salai|theru|bagh|ganj|pur|chowk|h\.?\s?no)\b|"
    r"फ्लैट|प्लॉट|मकान\s+नंबर|कॉलोनी|नगर|सेक्टर|गली|रोड|मार्ग|विहार|मोहल्ला|அபார்ட்மெண்ட்|தெரு|சாலை|நகர்|காலனி|பிளாட்|செக்டர்",
    re.IGNORECASE,
)
_LEAD = re.compile(
    r"^.*?(?:\b(?:address|pata|house|ghar)\b[^,\d]*?\b(?:is|to|as|hai|tha)\b|\b(?:it\s+is|its|it's|is|to|hai|tha)\b|(?:पता|நம்பர்|முகவரி)\s*(?:है\s)?\s*[:\-–]?|है|:)\s*[:\-–]?\s*",
    re.IGNORECASE,
)
_SAME_PIN = re.compile(r"(?:same|wahi|வேறில்லை|அதே|वही)\s+" + _PIN_WORD + r"|" + _PIN_WORD + r"\s+(?:is\s+|to\s+)?(?:the\s+)?(?:same|wahi|वही|அதே|sahi)", re.IGNORECASE)
_NO_LANDMARK = re.compile(r"\bno\s+land\s*mark|land\s*mark\s+(?:nahi|nahin|nhi)|koi\s+land\s*mark\s+nahi|लैंडमार्क\s+नहीं|அடையாளம்\s+(?:எதுவும்\s+)?இல்லை", re.IGNORECASE)
_SWAP = [
    re.compile(r"(?:(?:flat|house|plot|door)\s*(?:no\.?|number)?\s*)?(?P<new>[\w/-]*\d[\w/-]*)\s*,?\s*(?:and\s+)?(?:not|instead\s+of)\s+(?:flat|house|plot|door)?\s*(?:no\.?)?\s*(?P<old>[\w/-]*\d[\w/-]*)", re.IGNORECASE),
    re.compile(r"(?P<old>[\w/-]*\d[\w/-]*)\s+(?:nahi|nahin|nhi|नहीं|இல்லை)\s*,?\s*(?:flat|house|plot|फ्लैट)?\s*(?P<new>[\w/-]*\d[\w/-]*)", re.IGNORECASE),
]
_HOUSE_NUMBER = re.compile(r"\b(?:house|flat|makaan|ghar\s+ka|door|plot)\s+(?:no\.?|number)\s*(?:is|hai|:)?\s*[\w/-]*\d|(?:मकान|घर\s+का|फ्लैट)\s+नंबर\s*(?:है)?\s*\S*\d|வீட்டு\s+(?:எண்|நம்பர்)\s*\S*\d", re.IGNORECASE)
_CITY = re.compile(r"(?:new\s+)?(?:delhi|mumbai|pune|patna|lucknow|jaipur|chennai|coimbatore|hyderabad|bengaluru|bangalore|india)", re.IGNORECASE)
_ABBREV = re.compile(r"\b(no|h|st|rd|opp|apt|nr|dr|mr|mrs|bldg|blk)\.\s*", re.IGNORECASE)
_LETTER = re.compile(r"[A-Za-z\u0900-\u097F\u0B80-\u0BFF]")
_WORD = re.compile(r"[A-Za-z\u0900-\u097F\u0B80-\u0BFF]{2,}")


@dataclass
class AddressParse:
    line1: str | None = None
    landmark: str | None = None
    pincode: str | None = None            # only when it is six digits
    rejected_pincode: str | None = None   # what the customer typed, wrong length
    swap: tuple[str, str] | None = None   # ("302", "303"): replace the old number
    same_pincode: bool = False
    no_landmark: bool = False
    other_text: str = ""                  # the parts that were not address, e.g. "deliver tomorrow"

    @property
    def has_any(self) -> bool:
        return bool(self.line1 or self.landmark or self.pincode or self.rejected_pincode or self.swap or self.no_landmark)


def _tidy(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip(" ,;:.-–।|")


def _take_pincode(text: str) -> tuple[str, str | None]:
    """Remove the pincode (and its label) from the text. Returns (rest, digits)."""
    hits = [(m.start(), m.end(), re.sub(r"\D", "", m.group(1)), True) for m in _LABELLED.finditer(text)]
    hits += [
        (m.start(1), m.end(1), re.sub(r"\D", "", m.group(1)), False)
        for m in _BARE.finditer(text)
        if not any(s <= m.start() < e for s, e, _d, _l in hits)
    ]
    if not hits:
        return text, None
    good = [h for h in hits if not (_NEGATED_PIN.search(text[: h[0]][-25:]) or re.match(r"^\s*(?:nahi|nahin|नहीं|இல்லை)\b", text[h[1] :], re.IGNORECASE))]
    good = good or hits
    labelled = [h for h in good if h[3]]
    pick = (labelled or good)[-1]
    rest = text
    for s, e, _d, _l in sorted(hits, reverse=True):
        rest = rest[:s] + " , " + rest[e:]
    rest = re.sub(_PIN_WORD + r"\s*(?:is|no|number|code|hai|है|:|-|–)*\s*(?=,|$|\.)", " ", rest, flags=re.IGNORECASE)
    return rest, pick[2]


def _is_chat(part: str) -> bool:
    """True when a comma part has no address content once chat words are removed."""
    left = _CHAT.sub(" ", part)
    return not _LETTER.search(left) and not re.search(r"\d", left)


def _split_landmark(part: str) -> tuple[str, str | None]:
    """'Flat 7 near City Mall' -> ('Flat 7', 'City Mall')."""
    m = _POST.search(part)
    if m:
        left = part[: m.start()].strip()
        words = left.split()
        if len(words) > 3 and re.search(r"\d", left):  # no commas: keep the last two words as the landmark
            return " ".join(words[:-2]) + " " + part[m.end() :], " ".join(words[-2:])
        return part[m.end() :], left
    # "landmark is opposite Bharat Petrol Bunk": two markers, one landmark.
    part = re.sub(r"(\bland\s*mark\s*(?:is|hai|:)?\s+)(?:near(?:\s+to)?|opposite(?:\s+to)?|opp\.?|beside|behind|next\s+to)\s+", r"\1", part, flags=re.IGNORECASE)
    m = _PRE.search(part) or re.match(r"(?:पास\s+में|पास\s+ही|paas\s+mein|paas\s+me|paas\s+hi|பக்கத்துல|அருகில்)\s+(?=\S)", part, re.IGNORECASE)
    if m:
        return part[: m.start()], part[m.end() :]
    return part, None


def parse_address_message(text: str, *, expecting: str | None = None) -> AddressParse:
    """Read whatever address pieces this message holds.

    `expecting` is the field we just asked for ("landmark", "house", "street"), so a bare
    "SBI ATM" or "House 14" can be understood as the answer.
    """
    from .nlu import is_no, is_yes, parse_day, _DELIVER, normalise  # local import: nlu uses this module too
    from datetime import date

    raw = re.sub(r"[ \t]+", " ", (text or "").translate(_DIGITS)).strip()
    out = AddressParse()
    if not raw:
        return out
    out.same_pincode = bool(_SAME_PIN.search(raw))
    out.no_landmark = bool(_NO_LANDMARK.search(raw))
    raw = _NO_LANDMARK.sub(" ", _SAME_PIN.sub(" ", raw))

    raw = re.sub(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{9}(?!\d)", " ", raw)  # a phone number is not an address
    body, pin = _take_pincode(raw)
    if pin and re.fullmatch(r"[1-9]\d{5}", pin):
        out.pincode = pin
    elif pin:
        out.rejected_pincode = pin

    for pat in _SWAP:
        m = pat.search(body)
        if m:
            out.swap = (m.group("old"), m.group("new"))
            body = body[: m.start()] + " , " + body[m.end() :]
            break

    body = _ABBREV.sub(lambda m: m.group(1) + " ", body)
    line_parts: list[str] = []
    looks_like_address = bool(pin) or bool(_HOUSE_NUMBER.search(body))
    other: list[str] = []
    body = re.sub(r"\s[-–—]\s", " . ", body)
    parts_all = [p for p in re.split(r"[.।\n;!?,]+", body) if p.strip()]
    first_number = next((k for k, p in enumerate(parts_all) if re.search(r"\d", p)), None)
    seen_parts = -1
    for sentence in re.split(r"[.।\n;!?]+", body):
        for i, part in enumerate(re.split(r"[,،]", sentence)):
            part = part.strip()
            if part:
                seen_parts += 1
            if not part or _is_chat(part) or _CITY.fullmatch(part):
                continue
            rest, landmark = _split_landmark(part)
            if landmark:
                landmark = _tidy(re.sub(r"(?:^(?:the|a)\s+)|(?:\s+(?:hai|है|please|இருக்கு|இருக்கிறது|உள்ளது)$)", "", _tidy(landmark), flags=re.IGNORECASE))
                if re.match(r"(?:me|us|my|here|this|mera|meri|mere|yahan)\b", landmark, re.IGNORECASE):
                    landmark = ""  # "the ATM near me" is not a landmark
                if landmark and not _is_chat(landmark):
                    out.landmark = out.landmark or landmark
                    looks_like_address = True
                part = rest.strip()
                if not part or _is_chat(part):
                    continue
            part = re.sub(r"(?:^(?:ab|now|abhi|अब|இப்போ|है|(?:(?:naya|sahi|pura|poora|new|correct|full)\s+)?(?:address|pata)\s+(?:likho|likh\s+lo|note\s+karo)|(?:नया|सही|पूरा)?\s*पता\s+(?:लिखो|लिखिए|नोट\s+करो))\s+)|(?:\s+(?:me|mein|में|pe|par)\s+(?:rehta|rehti|rehte|rahta|रहता|रहती|रहते)\S*(?:\s+\S+)?$)", "", part, flags=re.IGNORECASE)
            if ":" in part and re.search(r"\d", part.rsplit(":", 1)[1]):
                part = part.rsplit(":", 1)[1].strip()  # "full address ye lo: Room 112"
            if not line_parts:
                lead = _LEAD.match(part)
                if lead and _LETTER.search(part[lead.end() :] + "x") and (re.search(r"\d", part[lead.end() :]) or _PLACE.search(part[lead.end() :])):
                    part = part[lead.end() :]
            about = re.search(r"\b(?:wrong|incorrect|missing|galat|incomplete|adhura)\b|गलत|தவறு|தப்பு", part, re.IGNORECASE) and not re.search(r"\d", part)
            if first_number is not None and seen_parts < first_number and (about or not _PLACE.search(part)):
                other.append(part)  # "we shifted last month" before the actual address
                continue
            when = parse_day(part, date.today())
            timing = when.day_mentioned or when.slots_mentioned or _DELIVER.search(normalise(part))
            house_like = bool(re.match(r"^(?:[A-Za-z]{0,3}[\s-]?)?\d+[A-Za-z]?(?:[-/]\w+)+$", part))
            if timing and not _PLACE.search(part) and not house_like:
                other.append(part)
                continue
            part = _tidy(re.sub(r"\s+(?:hai|है|please|उपर|उல்ளது)$", "", part, flags=re.IGNORECASE))
            if not part or not (_LETTER.search(part) or re.search(r"\d", part)):
                continue
            has_number, has_place = bool(re.search(r"\d", part)), bool(_PLACE.search(part))
            if has_number and (has_place or re.match(r"^(?:[A-Za-z]{0,3}[\s-]?)?\d+[A-Za-z]?(?:[-/]\w+)*(?:\s|$)", part)):
                looks_like_address = looks_like_address or has_place
            line_parts.append(part)

    out.other_text = " , ".join(other)
    line = ", ".join(line_parts)
    if len(line_parts) >= 2 and re.search(r"\d", line_parts[0]) and _LETTER.search(line) or re.search(r"\b\d+/\d+\s+[A-Za-z]", line):
        looks_like_address = looks_like_address or not other
    if expecting in {"landmark", "house", "street"} and not (is_yes(raw) or is_no(raw)):
        looks_like_address = True
    # Without a pincode, landmark or street word this is ordinary chat, not an address.
    if line and looks_like_address and not (out.pincode and not re.search(r"\d", line) and not _PLACE.search(line) and not out.landmark):
        if expecting == "landmark" and not out.landmark and not re.search(r"\d", line):
            out.landmark = line
        elif re.search(r"\d", line) or _PLACE.search(line) or expecting in {"house", "street"}:
            out.line1 = line
        elif expecting == "landmark" and not out.landmark:
            out.landmark = line
    return out


def merge_address(draft: dict, parsed: AddressParse, existing: dict) -> dict:
    """Combine this message with what we already have.

    `draft` is what the customer told us earlier in this chat. `existing` is the address
    in the TMS, used only for the parts the customer did not say were wrong.
    """
    d = {k: v for k, v in draft.items() if v not in (None, "")}
    full_new_line = bool(parsed.line1 and re.search(r"\d", parsed.line1) and len(_WORD.findall(parsed.line1)) >= 2)

    if parsed.swap and not full_new_line:
        old, new = parsed.swap
        base = str(d.get("line1") or existing.get("line1") or "")
        if old and re.search(rf"(?<!\w){re.escape(old)}(?!\w)", base):
            d["line1"] = re.sub(rf"(?<!\w){re.escape(old)}(?!\w)", new, base, count=1)
        elif base:
            d["line1"] = re.sub(r"^[^,]*\d[\w/-]*", new, base, count=1) if re.search(r"\d", base.split(",")[0]) else f"{new}, {base}"
        else:
            d["line1"] = new
    elif parsed.line1:
        line, prior = parsed.line1, str(d.get("line1") or "")
        if prior and re.search(r"\d", prior) and not re.search(r"\d", line):
            line = f"{prior}, {line}"                       # we had the house number, this is the street
        elif prior and not re.search(r"\d", prior) and re.search(r"\d", line) and len(_WORD.findall(line)) < 2:
            line = f"{line}, {prior}"                       # we had the street, this is the house number
        elif not prior and re.search(r"\d", line) and not full_new_line and existing.get("line1"):
            street = [p.strip() for p in str(existing["line1"]).split(",")][1:]
            line = ", ".join([line, *street])               # only the house number was missing
        d["line1"] = line
    if parsed.landmark:
        d["landmark"] = parsed.landmark
    if parsed.no_landmark:
        d["landmark"] = ""
        d["landmark_skipped"] = True
    if parsed.pincode:
        d["pincode"] = parsed.pincode
    elif parsed.rejected_pincode:
        d.pop("pincode", None)

    # A partial fix keeps the rest of the address the TMS already has.
    if not d.get("line1") and existing.get("line1") and (d.get("landmark") or d.get("pincode")):
        d["line1"] = existing["line1"]
        d["kept_line1"] = True
    if not d.get("pincode") and not parsed.rejected_pincode and existing.get("pincode"):
        if parsed.same_pincode or d.get("kept_line1") or parsed.swap:
            d["pincode"] = existing["pincode"]
    if not d.get("landmark") and existing.get("landmark") and (parsed.swap or d.get("kept_line1")):
        d["landmark"] = existing["landmark"]
    return d


def missing_field(draft: dict) -> str | None:
    """The one thing to ask for next, or None when the address is ready to read back."""
    line = str(draft.get("line1") or "")
    if not re.search(r"\d", line):
        return "house"
    if len(_WORD.findall(line)) < 2 and not draft.get("kept_line1"):
        return "street"
    if not draft.get("pincode"):
        return "pincode"
    return None  # a missing landmark is asked for inside the read-back, so it never costs a turn
