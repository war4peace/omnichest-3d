"""How far apart two colours look: CIEDE2000, the difference the eye
sees, which says how close a filament in the Filament Manager is to a
colour a slicer project uses.

A colour is a code, "#RRGGBB" or six hex digits, read as sRGB: what a
slicer and Spoolman both mean by one. It is turned into CIELAB under
D65, the white sRGB is defined against, and two such are compared by
the formula of Sharma, Wu and Dalal, "The CIEDE2000 color-difference
formula: implementation notes, supplementary test data, and
mathematical observations" (2005), whose test pairs the unit tests
check it against. 0 is the same colour; about 2 is a difference few
see without looking for it; 100 is black against white.
"""

from __future__ import annotations

import math
from functools import lru_cache

#: D65's white, in XYZ with Y as 1: the reference white sRGB is defined
#: against.
_WHITE = (0.95047, 1.0, 1.08883)
_25_TO_7 = 25.0**7


def _linear(channel: int) -> float:
    """One sRGB channel, 0 to 255, as light: the transfer curve undone."""
    value = channel / 255.0
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def _f(t: float) -> float:
    return math.cbrt(t) if t > (6 / 29) ** 3 else t / (3 * (6 / 29) ** 2) + 4 / 29


@lru_cache(maxsize=4096)
def lab(code: str) -> tuple[float, float, float]:
    """A colour code, "#RRGGBB" or "RRGGBB", as CIELAB (L*, a*, b*).
    ValueError for anything else."""
    digits = code.strip().lstrip("#")
    if len(digits) != 6:
        raise ValueError(f"not a color code: {code!r}")
    red, green, blue = (_linear(int(digits[i : i + 2], 16)) for i in (0, 2, 4))
    x = 0.4124564 * red + 0.3575761 * green + 0.1804375 * blue
    y = 0.2126729 * red + 0.7151522 * green + 0.0721750 * blue
    z = 0.0193339 * red + 0.1191920 * green + 0.9503041 * blue
    fx, fy, fz = _f(x / _WHITE[0]), _f(y / _WHITE[1]), _f(z / _WHITE[2])
    return 116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)


def ciede2000(first: tuple[float, float, float], second: tuple[float, float, float]) -> float:
    """The CIEDE2000 difference of two CIELAB colours, with kL, kC and kH
    at 1, as Sharma's implementation notes give it."""
    l1, a1, b1 = first
    l2, a2, b2 = second
    c_bar = (math.hypot(a1, b1) + math.hypot(a2, b2)) / 2
    g = 0.5 * (1 - math.sqrt(c_bar**7 / (c_bar**7 + _25_TO_7)))
    a1p, a2p = (1 + g) * a1, (1 + g) * a2
    c1p, c2p = math.hypot(a1p, b1), math.hypot(a2p, b2)
    h1p = math.degrees(math.atan2(b1, a1p)) % 360 if c1p else 0.0
    h2p = math.degrees(math.atan2(b2, a2p)) % 360 if c2p else 0.0

    delta_lp = l2 - l1
    delta_cp = c2p - c1p
    if c1p * c2p == 0:
        delta_hp = 0.0
    elif abs(h2p - h1p) <= 180:
        delta_hp = h2p - h1p
    elif h2p - h1p > 180:
        delta_hp = h2p - h1p - 360
    else:
        delta_hp = h2p - h1p + 360
    delta_big_hp = 2 * math.sqrt(c1p * c2p) * math.sin(math.radians(delta_hp) / 2)

    l_bar_p = (l1 + l2) / 2
    c_bar_p = (c1p + c2p) / 2
    if c1p * c2p == 0:
        h_bar_p = h1p + h2p
    elif abs(h1p - h2p) <= 180:
        h_bar_p = (h1p + h2p) / 2
    elif h1p + h2p < 360:
        h_bar_p = (h1p + h2p + 360) / 2
    else:
        h_bar_p = (h1p + h2p - 360) / 2

    t = (
        1
        - 0.17 * math.cos(math.radians(h_bar_p - 30))
        + 0.24 * math.cos(math.radians(2 * h_bar_p))
        + 0.32 * math.cos(math.radians(3 * h_bar_p + 6))
        - 0.20 * math.cos(math.radians(4 * h_bar_p - 63))
    )
    delta_theta = 30 * math.exp(-(((h_bar_p - 275) / 25) ** 2))
    r_c = 2 * math.sqrt(c_bar_p**7 / (c_bar_p**7 + _25_TO_7))
    s_l = 1 + 0.015 * (l_bar_p - 50) ** 2 / math.sqrt(20 + (l_bar_p - 50) ** 2)
    s_c = 1 + 0.045 * c_bar_p
    s_h = 1 + 0.015 * c_bar_p * t
    r_t = -math.sin(math.radians(2 * delta_theta)) * r_c
    return math.sqrt(
        (delta_lp / s_l) ** 2
        + (delta_cp / s_c) ** 2
        + (delta_big_hp / s_h) ** 2
        + r_t * (delta_cp / s_c) * (delta_big_hp / s_h)
    )


def difference(first: str, second: str) -> float:
    """How far apart two colour codes look (CIEDE2000)."""
    return ciede2000(lab(first), lab(second))
