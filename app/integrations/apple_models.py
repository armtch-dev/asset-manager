"""Apple hardware-identifier -> marketing-name lookup.

MDM-managed Apple devices (and some JumpCloud payloads) report their model as a
hardware identifier such as ``iPhone15,3`` rather than a human name. This module
maps the common recent identifiers to their marketing names so the asset list
shows "iPhone 14 Pro Max" instead of "iPhone15,3".

Coverage is deliberately scoped to devices an org is likely to still manage:
iPhone (11 .. 17 / Air families, i.e. ``iPhone11,x`` .. ``iPhone18,x``) and
recent iPad / iPad Air / iPad Pro / iPad mini, plus the last iPod touch. Macs
are intentionally omitted: agent-managed Macs already get a friendly
``hardware_model`` from System Insights ``system_info``, so there is nothing to
translate for them here.

Unknown identifiers are returned verbatim (never guessed).

Names sourced from the community identifier list at
https://gist.github.com/adamawolf/3048717 and cross-checked against Apple's
marketing names (https://support.apple.com/en-us/108044 iPhone models,
https://support.apple.com/en-us/108043 iPad models). The community list's
generation labels for the M-series iPad Pro/Air were reconciled to Apple's
canonical marketing names.
"""

from __future__ import annotations

import re

#: ``^(iPhone|iPad|iPod|Watch)\d+,\d+$`` — an Apple hardware identifier, e.g.
#: ``iPhone15,3`` / ``iPad14,3``. Marketing names (``iPhone 14 Pro Max``) and
#: agent-supplied model strings (``MacBook Pro``) deliberately do not match.
APPLE_MODEL_IDENTIFIER_RE = re.compile(r"^(?:iPhone|iPad|iPod|Watch)\d+,\d+$")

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

__all__ = ["APPLE_MODEL_IDENTIFIER_RE", "APPLE_MODEL_NAMES", "prettify_apple_model"]


def prettify_apple_model(model: str | None) -> str | None:
    """Turn an Apple hardware identifier into a marketing name, keeping the id.

    ``iPhone15,3`` -> ``iPhone 14 Pro Max (iPhone15,3)``. Values that are not
    Apple identifiers (marketing names, ``MacBook Pro``, ``None``) are returned
    unchanged; unknown identifiers are returned verbatim so nothing is guessed.
    """
    if not model:
        return model
    identifier = model.strip()
    if not APPLE_MODEL_IDENTIFIER_RE.match(identifier):
        return model
    name = APPLE_MODEL_NAMES.get(identifier)
    if not name:
        return identifier  # documented but unknown to us -> raw identifier
    return f"{name} ({identifier})"
