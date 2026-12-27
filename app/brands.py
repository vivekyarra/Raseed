"""Per-brand conversation policy (G2), enforced by code before any reply or write.

The ten brands in the pilot pack keep every action and all four languages enabled
so a customer is never blocked by an arbitrary setting. A separate demo brand
shows how a brand can restrict actions/languages; the same checks run for every
brand, including unknown ones (which get the safe default).
"""
from __future__ import annotations

from dataclasses import dataclass

ALL_ACTIONS = ["reattempt", "address_update", "prepaid", "rto", "opt_out"]
ALL_LANGUAGES = ["en", "hinglish", "hi", "ta"]


@dataclass(frozen=True)
class BrandConfig:
    name: str
    tone: str = "friendly"  # friendly | formal | playful | concise
    languages: tuple[str, ...] = tuple(ALL_LANGUAGES)
    allowed_actions: tuple[str, ...] = tuple(ALL_ACTIONS)
    quiet_start_ist: int = 9
    quiet_end_ist: int = 20
    high_value_threshold: int = 5000
    max_reattempts: int = 3
    signature: str = ""


def _brand(name: str, tone: str, **kw) -> BrandConfig:
    return BrandConfig(name=name, tone=tone, **kw)


BRANDS: dict[str, BrandConfig] = {
    "Bewakoof": _brand("Bewakoof", "playful", signature="Team Bewakoof"),
    "boAt": _brand("boAt", "playful", signature="Team boAt"),
    "Mamaearth": _brand("Mamaearth", "friendly", signature="Team Mamaearth"),
    "Plum": _brand("Plum", "friendly", signature="Team Plum"),
    "Snitch": _brand("Snitch", "concise", signature="Team Snitch"),
    "Wakefit": _brand("Wakefit", "friendly", signature="Team Wakefit"),
    "The Souled Store": _brand("The Souled Store", "playful", signature="Team The Souled Store"),
    "Bombay Shaving Co": _brand("Bombay Shaving Co", "formal", signature="Customer Care, Bombay Shaving Co"),
    "Lenskart Lite": _brand("Lenskart Lite", "formal", signature="Customer Care, Lenskart Lite"),
    "Sugar Cosmetics": _brand("Sugar Cosmetics", "friendly", signature="Team Sugar Cosmetics"),
    # Deliberately restricted brand used in tests and the Brand Book screen.
    "Demo Kiosk": _brand(
        "Demo Kiosk",
        "concise",
        languages=("en", "hinglish"),
        allowed_actions=("reattempt", "address_update", "rto", "opt_out"),
        high_value_threshold=2000,
        signature="Demo Kiosk Desk",
    ),
}

DEFAULT_BRAND = BrandConfig(name="Dellivery", tone="friendly", signature="Delivery Desk")


def brand_config(name: str | None) -> BrandConfig:
    if not name:
        return DEFAULT_BRAND
    return BRANDS.get(name.strip(), BrandConfig(name=name.strip(), signature=f"Team {name.strip()}"))
