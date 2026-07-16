"""Apple hardware-identifier -> marketing-name lookup.

MDM-managed Apple devices (and some JumpCloud payloads) report their model as a
hardware identifier such as ``iPhone15,3`` rather than a human name. This module
maps the common recent identifiers to their marketing names so the asset list
shows "iPhone 14 Pro Max" instead of "iPhone15,3".

Coverage is deliberately scoped to devices an org is likely to still manage:
iPhone (11 .. 17 / Air families, i.e. ``iPhone11,x`` .. ``iPhone18,x``) and
recent iPad / iPad Air / iPad Pro / iPad mini, plus the last iPod touch (see
``APPLE_MODEL_NAMES``). Macs are covered too (``MAC_MODELS``): on Apple Silicon,
JumpCloud System Insights reports ``hardware_model`` as the *model identifier*
(``Mac16,12``), not a marketing name, so those need translating as well — and
the friendly name then feeds the Apple Silicon CPU inference in the JumpCloud
connector ("MacBook Air (13-inch, M4, 2025)" -> "Apple M4").

Unknown identifiers are returned verbatim (never guessed).

Mobile names sourced from the community identifier list at
https://gist.github.com/adamawolf/3048717, cross-checked against Apple's
marketing names (https://support.apple.com/en-us/108044 iPhone models,
https://support.apple.com/en-us/108043 iPad models). The community list's
generation labels for the M-series iPad Pro/Air were reconciled to Apple's
canonical marketing names.

Mac identifier->model pairs come from EveryMac's per-family "by identifier"
lists (https://everymac.com/systems/by-identifier/ — e.g.
all-macbook-air-model-identifiers.html), with the exact marketing-name spelling
(size / chip / year) taken from Apple's "Identify your <model>" and Tech Specs
pages: https://support.apple.com/en-us/102869 (MacBook Air),
https://support.apple.com/en-us/108052 (MacBook Pro),
https://support.apple.com/en-us/102852 (Mac mini). Where one identifier spans
several chip tiers Apple publishes a single shared name (kept verbatim here;
the tiers are noted in comments).
"""

from __future__ import annotations

import re

#: An Apple hardware identifier, e.g. ``iPhone15,3`` / ``iPad14,3`` / ``Mac16,12``
#: (Apple Silicon's unified ``Mac<n>,<m>`` form) / the pre-2022 per-family forms
#: ``MacBookPro18,3`` / ``MacBookAir10,1`` / ``Macmini9,1`` / ``iMac21,1`` /
#: ``MacPro7,1`` / ``MacStudio…``. Marketing names (``iPhone 14 Pro Max``) and
#: agent-supplied model strings (``MacBook Pro``) deliberately do not match.
APPLE_MODEL_IDENTIFIER_RE = re.compile(
    r"^(?:iPhone|iPad|iPod|Watch"
    r"|Mac|MacBookPro|MacBookAir|Macmini|iMac|MacPro|MacStudio)\d+,\d+$"
)

#: Identifier -> marketing name. Entries that vary only by connectivity
#: (Wi-Fi vs Wi-Fi + Cellular) share one clean marketing name on purpose.
APPLE_MODEL_NAMES: dict[str, str] = {
    # --- iPhone ---
    "iPhone11,2": "iPhone XS",
    "iPhone11,4": "iPhone XS Max",
    "iPhone11,6": "iPhone XS Max",
    "iPhone11,8": "iPhone XR",
    "iPhone12,1": "iPhone 11",
    "iPhone12,3": "iPhone 11 Pro",
    "iPhone12,5": "iPhone 11 Pro Max",
    "iPhone12,8": "iPhone SE (2nd generation)",
    "iPhone13,1": "iPhone 12 mini",
    "iPhone13,2": "iPhone 12",
    "iPhone13,3": "iPhone 12 Pro",
    "iPhone13,4": "iPhone 12 Pro Max",
    "iPhone14,2": "iPhone 13 Pro",
    "iPhone14,3": "iPhone 13 Pro Max",
    "iPhone14,4": "iPhone 13 mini",
    "iPhone14,5": "iPhone 13",
    "iPhone14,6": "iPhone SE (3rd generation)",
    "iPhone14,7": "iPhone 14",
    "iPhone14,8": "iPhone 14 Plus",
    "iPhone15,2": "iPhone 14 Pro",
    "iPhone15,3": "iPhone 14 Pro Max",
    "iPhone15,4": "iPhone 15",
    "iPhone15,5": "iPhone 15 Plus",
    "iPhone16,1": "iPhone 15 Pro",
    "iPhone16,2": "iPhone 15 Pro Max",
    "iPhone17,1": "iPhone 16 Pro",
    "iPhone17,2": "iPhone 16 Pro Max",
    "iPhone17,3": "iPhone 16",
    "iPhone17,4": "iPhone 16 Plus",
    "iPhone17,5": "iPhone 16e",
    "iPhone18,1": "iPhone 17 Pro",
    "iPhone18,2": "iPhone 17 Pro Max",
    "iPhone18,3": "iPhone 17",
    "iPhone18,4": "iPhone Air",
    "iPhone18,5": "iPhone 17e",
    # --- iPad ---
    "iPad11,1": "iPad mini (5th generation)",
    "iPad11,2": "iPad mini (5th generation)",
    "iPad11,3": "iPad Air (3rd generation)",
    "iPad11,4": "iPad Air (3rd generation)",
    "iPad11,6": "iPad (8th generation)",
    "iPad11,7": "iPad (8th generation)",
    "iPad12,1": "iPad (9th generation)",
    "iPad12,2": "iPad (9th generation)",
    "iPad13,1": "iPad Air (4th generation)",
    "iPad13,2": "iPad Air (4th generation)",
    "iPad13,4": "iPad Pro 11-inch (3rd generation)",
    "iPad13,5": "iPad Pro 11-inch (3rd generation)",
    "iPad13,6": "iPad Pro 11-inch (3rd generation)",
    "iPad13,7": "iPad Pro 11-inch (3rd generation)",
    "iPad13,8": "iPad Pro 12.9-inch (5th generation)",
    "iPad13,9": "iPad Pro 12.9-inch (5th generation)",
    "iPad13,10": "iPad Pro 12.9-inch (5th generation)",
    "iPad13,11": "iPad Pro 12.9-inch (5th generation)",
    "iPad13,16": "iPad Air (5th generation)",
    "iPad13,17": "iPad Air (5th generation)",
    "iPad13,18": "iPad (10th generation)",
    "iPad13,19": "iPad (10th generation)",
    "iPad14,1": "iPad mini (6th generation)",
    "iPad14,2": "iPad mini (6th generation)",
    "iPad14,3": "iPad Pro 11-inch (4th generation)",
    "iPad14,4": "iPad Pro 11-inch (4th generation)",
    "iPad14,5": "iPad Pro 12.9-inch (6th generation)",
    "iPad14,6": "iPad Pro 12.9-inch (6th generation)",
    "iPad14,8": "iPad Air 11-inch (M2)",
    "iPad14,9": "iPad Air 11-inch (M2)",
    "iPad14,10": "iPad Air 13-inch (M2)",
    "iPad14,11": "iPad Air 13-inch (M2)",
    "iPad15,3": "iPad Air 11-inch (M3)",
    "iPad15,4": "iPad Air 11-inch (M3)",
    "iPad15,5": "iPad Air 13-inch (M3)",
    "iPad15,6": "iPad Air 13-inch (M3)",
    "iPad15,7": "iPad (11th generation)",
    "iPad15,8": "iPad (11th generation)",
    "iPad16,1": "iPad mini (7th generation)",
    "iPad16,2": "iPad mini (7th generation)",
    "iPad16,3": "iPad Pro 11-inch (M4)",
    "iPad16,4": "iPad Pro 11-inch (M4)",
    "iPad16,5": "iPad Pro 13-inch (M4)",
    "iPad16,6": "iPad Pro 13-inch (M4)",
    # --- iPod touch ---
    "iPod9,1": "iPod touch (7th generation)",
}

#: Mac identifier -> marketing name. Apple Silicon Macs report the identifier
#: (``Mac16,12``) as ``hardware_model`` via System Insights, so it is translated
#: here. Entries that share an identifier across chip tiers (Pro/Max, etc.) use
#: Apple's single published name for that identifier; the tier is noted inline.
#: Unlisted identifiers fall through to the raw string (never guessed).
MAC_MODELS: dict[str, str] = {
    # --- MacBook Air ---
    "MacBookAir10,1": "MacBook Air (M1, 2020)",
    "Mac14,2": "MacBook Air (M2, 2022)",  # 13-inch
    "Mac14,15": "MacBook Air (15-inch, M2, 2023)",
    "Mac15,12": "MacBook Air (13-inch, M3, 2024)",
    "Mac15,13": "MacBook Air (15-inch, M3, 2024)",
    "Mac16,12": "MacBook Air (13-inch, M4, 2025)",
    "Mac16,13": "MacBook Air (15-inch, M4, 2025)",
    "Mac17,3": "MacBook Air (13-inch, M5)",  # Apple drops the year on M5 names
    "Mac17,4": "MacBook Air (15-inch, M5)",
    # --- MacBook Pro (Apple Silicon) ---
    "MacBookPro17,1": "MacBook Pro (13-inch, M1, 2020)",
    "MacBookPro18,3": "MacBook Pro (14-inch, 2021)",  # M1 Pro
    "MacBookPro18,4": "MacBook Pro (14-inch, 2021)",  # M1 Max
    "MacBookPro18,1": "MacBook Pro (16-inch, 2021)",  # M1 Pro
    "MacBookPro18,2": "MacBook Pro (16-inch, 2021)",  # M1 Max
    "Mac14,7": "MacBook Pro (13-inch, M2, 2022)",
    "Mac14,5": "MacBook Pro (14-inch, 2023)",  # M2 Max
    "Mac14,9": "MacBook Pro (14-inch, 2023)",  # M2 Pro
    "Mac14,6": "MacBook Pro (16-inch, 2023)",  # M2 Max
    "Mac14,10": "MacBook Pro (16-inch, 2023)",  # M2 Pro
    "Mac15,3": "MacBook Pro (14-inch, Nov 2023)",  # M3
    "Mac15,6": "MacBook Pro (14-inch, Nov 2023)",  # M3 Pro
    "Mac15,8": "MacBook Pro (14-inch, Nov 2023)",  # M3 Max
    "Mac15,10": "MacBook Pro (14-inch, Nov 2023)",  # M3 Max
    "Mac15,7": "MacBook Pro (16-inch, Nov 2023)",  # M3 Pro
    "Mac15,9": "MacBook Pro (16-inch, Nov 2023)",  # M3 Max
    "Mac15,11": "MacBook Pro (16-inch, Nov 2023)",  # M3 Max
    "Mac16,1": "MacBook Pro (14-inch, M4, 2024)",
    "Mac16,6": "MacBook Pro (14-inch, M4 Pro or M4 Max, 2024)",  # M4 Max
    "Mac16,8": "MacBook Pro (14-inch, M4 Pro or M4 Max, 2024)",  # M4 Pro
    "Mac16,5": "MacBook Pro (16-inch, 2024)",  # M4 Max (16" has no base-M4 tier)
    "Mac16,7": "MacBook Pro (16-inch, 2024)",  # M4 Pro
    "Mac17,2": "MacBook Pro (14-inch, M5)",
    "Mac17,7": "MacBook Pro (14-inch, M5 Pro or M5 Max)",  # M5 Max
    "Mac17,9": "MacBook Pro (14-inch, M5 Pro or M5 Max)",  # M5 Pro
    "Mac17,6": "MacBook Pro (16-inch, M5 Pro or M5 Max)",  # M5 Max
    "Mac17,8": "MacBook Pro (16-inch, M5 Pro or M5 Max)",  # M5 Pro
    # --- MacBook Pro (last Intel generations; 13-inch TB-port variants omitted) ---
    "MacBookPro15,1": "MacBook Pro (15-inch, 2018)",
    "MacBookPro15,3": "MacBook Pro (15-inch, 2018)",
    "MacBookPro16,1": "MacBook Pro (16-inch, 2019)",
    "MacBookPro16,4": "MacBook Pro (16-inch, 2019)",
    # --- Mac mini ---
    "Macmini9,1": "Mac mini (M1, 2020)",
    "Mac14,3": "Mac mini (2023)",  # M2
    "Mac14,12": "Mac mini (2023)",  # M2 Pro
    "Mac16,10": "Mac mini (2024)",  # M4
    "Mac16,11": "Mac mini (2024)",  # M4 Pro
    # --- iMac (24-inch, Apple Silicon) ---
    "iMac21,1": "iMac (24-inch, M1, 2021)",
    "iMac21,2": "iMac (24-inch, M1, 2021)",
    "Mac15,4": "iMac (24-inch, M3, 2023)",
    "Mac15,5": "iMac (24-inch, M3, 2023)",
    "Mac16,2": "iMac (24-inch, M4, 2024)",
    "Mac16,3": "iMac (24-inch, M4, 2024)",
    # --- Mac Studio (both chip tiers share Apple's year-only name) ---
    "Mac13,1": "Mac Studio (2022)",  # M1 Max
    "Mac13,2": "Mac Studio (2022)",  # M1 Ultra
    "Mac14,13": "Mac Studio (2023)",  # M2 Max
    "Mac14,14": "Mac Studio (2023)",  # M2 Ultra
    "Mac15,14": "Mac Studio (2025)",  # M3 Ultra
    "Mac16,9": "Mac Studio (2025)",  # M4 Max
    # --- Mac Pro ---
    "Mac14,8": "Mac Pro (2023)",  # M2 Ultra
}

__all__ = [
    "APPLE_MODEL_IDENTIFIER_RE",
    "APPLE_MODEL_NAMES",
    "MAC_MODELS",
    "prettify_apple_model",
]


def prettify_apple_model(model: str | None) -> str | None:
    """Turn an Apple hardware identifier into a marketing name, keeping the id.

    ``iPhone15,3`` -> ``iPhone 14 Pro Max (iPhone15,3)``;
    ``Mac16,12`` -> ``MacBook Air (13-inch, M4, 2025) (Mac16,12)``. Values that
    are not Apple identifiers (marketing names, ``MacBook Pro``, ``None``) are
    returned unchanged; unknown identifiers are returned verbatim so nothing is
    guessed.
    """
    if not model:
        return model
    identifier = model.strip()
    if not APPLE_MODEL_IDENTIFIER_RE.match(identifier):
        return model
    name = APPLE_MODEL_NAMES.get(identifier) or MAC_MODELS.get(identifier)
    if not name:
        return identifier  # documented but unknown to us -> raw identifier
    return f"{name} ({identifier})"
