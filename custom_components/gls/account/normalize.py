"""Pure helpers shared by every account country's normalizer.

Kept here, not duplicated per country, because the rules for what may enter a
published ``raw`` attribute are the same whatever the account's country.
"""

from __future__ import annotations

from collections.abc import Mapping
import math
import re
from typing import Any


def scalar(value: Any) -> bool:
    """Known fields carry scalars, never unreviewed nested credentials."""
    if isinstance(value, float) and not math.isfinite(value):
        return False
    return value is None or isinstance(value, (str, int, float, bool))


def text(value: Any) -> str | None:
    """Accept only a nonempty human-readable scalar string."""
    return value.strip() or None if isinstance(value, str) else None


def pick(source: Mapping[str, Any], allowed: frozenset[str]) -> dict[str, Any]:
    """Copy only allowlisted scalar fields — the one gate into ``raw``."""
    return {
        key: value for key, value in source.items() if key in allowed and scalar(value)
    }


# A key holding a link opens or signs in to something, so it never reaches ``raw``.
LINK_KEY = re.compile(r"(url|uri|link)$", re.IGNORECASE)


def scrub(value: Any, withheld: frozenset[str]) -> Any:
    """Copy a payload without the withheld keys and link-valued keys, at every depth."""
    if isinstance(value, dict):
        return {
            key: scrub(item, withheld)
            for key, item in value.items()
            if key not in withheld
            and not (isinstance(key, str) and LINK_KEY.search(key))
            and not (isinstance(item, float) and not math.isfinite(item))
        }
    if isinstance(value, list):
        return [scrub(item, withheld) for item in value]
    return value
