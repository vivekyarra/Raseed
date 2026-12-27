"""Delivery policy: IST calendar, allowed days/slots, service area and confirmation rules."""
from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
SLOTS = ("morning", "afternoon", "evening")
SLOT_WINDOWS = {
    "morning": "9am–1pm",
    "afternoon": "1pm–5pm",
    "evening": "5pm–9pm",
}
PIN_PREFIX_CITY = {
    "110": "Delhi", "226": "Lucknow", "302": "Jaipur", "400": "Mumbai", "411": "Pune",
    "500": "Hyderabad", "560": "Bengaluru", "600": "Chennai", "641": "Coimbatore", "800": "Patna",
}
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = [
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
]


def ist_now() -> datetime:
    return datetime.now(IST)


def ist_today() -> date:
    return ist_now().date()


def as_date(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return value.astimezone(IST).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def add_days(base: date, days: int) -> date:
    return base + timedelta(days=days)


def is_sunday(d: date) -> bool:
    return d.weekday() == 6


def max_offset(today: date | None = None) -> int:
    """Largest offset in 0..3 that is not a Sunday."""
    today = today or ist_today()
    for off in (3, 2, 1, 0):
        if not is_sunday(today + timedelta(days=off)):
            return off
    return 0


def max_date(today: date | None = None) -> date:
    today = today or ist_today()
    return today + timedelta(days=max_offset(today))


def valid_offsets(today: date | None = None) -> list[int]:
    today = today or ist_today()
    return [off for off in range(0, 4) if not is_sunday(today + timedelta(days=off))]


def slot_is_open(offset: int, slot: str, now: datetime | None = None) -> bool:
    """A slot today can be booked until one hour before its window ends."""
    if offset != 0:
        return True
    now = now or ist_now()
    return now.hour < {"morning": 12, "afternoon": 16, "evening": 20}[slot]


def earliest_slot(today: date | None = None, now: datetime | None = None) -> tuple[int, str]:
    """The first day and slot a courier can still make."""
    for off in valid_offsets(today):
        for slot in SLOTS:
            if slot_is_open(off, slot, now):
                return off, slot
    return max_offset(today), "morning"


def nearest_valid(offset: int, today: date | None = None) -> tuple[int, bool]:
    """Return (valid_offset, was_adjusted) within today..+3, never a Sunday.

    A request outside the window or on a Sunday is not moved silently: callers
    must put the returned date in a read-back and wait for an explicit yes.
    """
    today = today or ist_today()
    requested = offset
    cap = max_offset(today)
    if offset < 0:
        offset = 0
    if offset > cap:
        offset = cap
    adjusted = offset != requested
    if is_sunday(today + timedelta(days=offset)):
        adjusted = True
        if offset + 1 <= cap and not is_sunday(today + timedelta(days=offset + 1)):
            offset += 1
        elif offset - 1 >= 0 and not is_sunday(today + timedelta(days=offset - 1)):
            offset -= 1
        else:
            # Fall back to the closest valid day inside the window.
            candidates = valid_offsets(today)
            offset = min(candidates, key=lambda c: abs(c - offset)) if candidates else 0
    return offset, adjusted


def nearest_valid_for_date(date_str: str, today: date | None = None) -> int | None:
    """Nearest allowed offset (0..3, never Sunday) to an explicit ISO date, or None."""
    today = today or ist_today()
    try:
        d = date.fromisoformat(str(date_str)[:10])
    except ValueError:
        return None
    fixed, _ = nearest_valid((d - today).days, today)
    return fixed


def valid_date_and_slot(date_str: str, slot: str, today: date | None = None) -> tuple[bool, str | None]:
    today = today or ist_today()
    try:
        d = date.fromisoformat(date_str)
    except ValueError:
        return False, "BAD_DATE"
    if d < today or d > today + timedelta(days=3):
        return False, "BAD_DATE"
    if is_sunday(d):
        return False, "SUNDAY"
    if slot not in SLOTS:
        return False, "BAD_SLOT"
    return True, None


def parse_explicit_date(text: str, today: date | None = None) -> int | None:
    """Best-effort parse of an explicit calendar date, returned as an offset."""
    today = today or ist_today()
    low = text.lower()
    # ISO date
    m = re.search(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b", low)
    if m:
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return (d - today).days
        except ValueError:
            return None
    # DD/MM or DD-MM (Indian order)
    m = re.search(r"(?<![\w/-])(\d{1,2})[/-](\d{1,2})(?:[/-](20\d{2}))?(?![\w/-])(?!\s*(?:am|pm|baje|bje|बजे|மணி|o'?clock))", low)
    if m:
        day, month = int(m.group(1)), int(m.group(2))
        year = int(m.group(3)) if m.group(3) else today.year
        try:
            d = date(year, month, day)
            if d < today - timedelta(days=180):
                d = date(year + 1, month, day)
            return (d - today).days
        except ValueError:
            return None
    # 28 Dec / 28 December / December 28 / 28 வது டிசம்பர் (numeric day + month names)
    for idx, month_name in enumerate(MONTHS, start=1):
        abbr = month_name[:3]
        # English month, numeric day either side
        m = re.search(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({month_name}|{abbr})\b", low)
        if not m:
            m = re.search(rf"\b({month_name}|{abbr})\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", low)
            if m:
                day = int(m.group(2))
            else:
                day = int(m.group(1)) if m else 0
        else:
            day = int(m.group(1))
        if day and 1 <= day <= 31:
            # Accept only if this month token is actually present as a word.
            if re.search(rf"\b({month_name}|{abbr})\b", low):
                try:
                    d = date(today.year, idx, day)
                    if d < today - timedelta(days=180):
                        d = date(today.year + 1, idx, day)
                    return (d - today).days
                except ValueError:
                    return None
    return None


def format_date_en(d: date, with_weekday: bool = True) -> str:
    s = f"{d.day} {calendar.month_abbr[d.month]}"
    if with_weekday:
        s = f"{calendar.day_name[d.weekday()]}, {s}"
    return s


def human_offset(offset: int) -> str:
    if offset == 0:
        return "today"
    if offset == 1:
        return "tomorrow"
    if offset == 2:
        return "day after tomorrow"
    return f"in {offset} days"


def within_quiet_hours(now_ist: datetime | None = None, start: int = 9, end: int = 20) -> bool:
    now_ist = now_ist or ist_now()
    return start <= now_ist.hour < end


def next_quiet_end(now_ist: datetime | None = None, start: int = 9) -> datetime:
    now_ist = now_ist or ist_now()
    target = now_ist.replace(hour=start, minute=0, second=0, microsecond=0)
    if now_ist.hour >= start:
        target += timedelta(days=1)
    return target


def is_pincode_shape(pin: str | None) -> bool:
    return bool(pin and re.fullmatch(r"[1-9]\d{5}", pin.strip()))


def is_five_digit(pin: str | None) -> bool:
    return bool(pin and re.fullmatch(r"\d{5}", pin.strip()))


def city_for_pincode(pin: str | None, fallback: str | None = None) -> str:
    """City from the first three digits, for the ten pilot cities. Otherwise the TMS city."""
    return PIN_PREFIX_CITY.get(str(pin or "")[:3]) or (fallback or "")
