# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright 2026 The appinfra Authors

"""Rate string parsing."""

# Map of unit suffixes to seconds
_UNITS: dict[str, float] = {
    "s": 1.0,
    "sec": 1.0,
    "second": 1.0,
    "seconds": 1.0,
    "m": 60.0,
    "min": 60.0,
    "minute": 60.0,
    "minutes": 60.0,
    "h": 3600.0,
    "hr": 3600.0,
    "hour": 3600.0,
    "hours": 3600.0,
    "d": 86400.0,
    "day": 86400.0,
    "days": 86400.0,
}


def parse_rate(rate: str) -> tuple[int, float]:
    """Parse "count/unit" ("60/min", "10/s") into (count, window seconds)."""
    parts = rate.strip().split("/")
    if len(parts) != 2:
        raise ValueError(f"Rate must be in 'count/unit' format, got: {rate!r}")

    count_str, unit = parts[0].strip(), parts[1].strip().lower()

    try:
        count = int(count_str)
    except ValueError:
        raise ValueError(f"Rate count must be an integer, got: {count_str!r}") from None

    if count <= 0:
        raise ValueError(f"Rate count must be positive, got: {count}")

    if unit not in _UNITS:
        raise ValueError(
            f"Unknown rate unit: {unit!r}. "
            f"Valid units: {', '.join(sorted(_UNITS.keys()))}"
        )

    return count, _UNITS[unit]
