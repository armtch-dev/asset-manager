"""Offline Apple serial-number decode (factory + manufacture year + week code).

Only the 11/12-character formats (roughly 2001-2021) are decodable. Apple
randomized serials in 2021 (10 alphanumeric chars, no embedded meaning), so
those return ``None`` rather than a guess.

Year chars are length-dependent:

* 11-char serials (the 2001-2009 era): digit ``0``-``9`` -> 2000-2009.
* 12-char serials (2010+): the digits were recycled — ``0``-``9`` ->
  2010-2019, then letter pairs per half-year: C/D -> 2020, F/G -> 2021,
  H/J -> 2022, K/L -> 2023, M/N -> 2024. Anything later is refused: serials
  beyond the transition era are randomized and carrying a wrong year is worse
  than none.

Reference format (12-char)::

    PP Y WW SSS CCCC
    ││ │ └┴─ two base-28 chars encoding the production week
    ││ └── year char (see above)
    └┴── plant prefix

The week is returned as its raw two-character code rather than a decoded week
number: the base-28 week math has conflicting published variants, and a wrong
week is worse than no week.
"""

from __future__ import annotations

import re

#: Year char -> manufacture year. 11-char serials predate 2010.
_11_CHAR_YEARS: dict[str, int] = {str(digit): 2000 + digit for digit in range(10)}

#: 12-char serials (2010+): digits recycled to 2010-2019, then half-year
#: letter pairs. Deliberately capped at 2024 — later serials are randomized.
_12_CHAR_YEARS: dict[str, int] = {
    **{str(digit): 2010 + digit for digit in range(10)},
    "C": 2020, "D": 2020,
    "F": 2021, "G": 2021,
    "H": 2022, "J": 2022,
    "K": 2023, "L": 2023,
    "M": 2024, "N": 2024,
}

_SERIAL_RE = re.compile(r"^[A-Z0-9]{11,12}$")


def decode_apple_serial(serial: str) -> dict | None:
    """Decode an Apple serial; ``None`` when undecodable (randomized/foreign).

    Returns ``{"manufacture_year": int, "week_code": str, "plant": str}``.
    """
    cleaned = serial.strip().upper()
    if not _SERIAL_RE.match(cleaned):
        return None
    table = _12_CHAR_YEARS if len(cleaned) == 12 else _11_CHAR_YEARS
    year_char = cleaned[2]
    year = table.get(year_char)
    if year is None:
        return None
    week_code = cleaned[3:5]
    if len(week_code) != 2:
        return None
    return {
        "manufacture_year": year,
        "week_code": week_code,
        "plant": cleaned[:2],
    }
