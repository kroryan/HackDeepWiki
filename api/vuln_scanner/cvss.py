"""CVSS v3.0 / v3.1 base-score calculator.

OSV records usually carry only the CVSS *vector* (``CVSS:3.1/AV:N/AC:L/...``),
not the numeric base score, so without this every such finding showed up as
UNKNOWN severity unless an NVD key was configured. The base score is fully
determined by the vector; this implements the formula from the FIRST
specification (https://www.first.org/cvss/v3.1/specification-document,
section 7.1 and Appendix A "Roundup"). v3.0 vectors use the same metric
weights; the 3.1 Roundup is applied to both (it only fixes floating-point
artefacts of the 3.0 one). CVSS v4 vectors are not scored here (their score
comes from a large lookup table); callers fall back to the advisory's label.
"""

from __future__ import annotations

import math
from typing import Dict, Optional

_AV = {"N": 0.85, "A": 0.62, "L": 0.55, "P": 0.2}
_AC = {"L": 0.77, "H": 0.44}
_PR_UNCHANGED = {"N": 0.85, "L": 0.62, "H": 0.27}
_PR_CHANGED = {"N": 0.85, "L": 0.68, "H": 0.5}
_UI = {"N": 0.85, "R": 0.62}
_CIA = {"H": 0.56, "L": 0.22, "N": 0.0}


def _roundup(value: float) -> float:
    """CVSS v3.1 Appendix A Roundup: smallest number, to one decimal, >= value."""
    int_input = round(value * 100000)
    if int_input % 10000 == 0:
        return int_input / 100000.0
    return (math.floor(int_input / 10000) + 1) / 10.0


def parse_vector(vector: str) -> Dict[str, str]:
    parts = (vector or "").strip().split("/")
    out: Dict[str, str] = {}
    for p in parts:
        if ":" in p:
            k, v = p.split(":", 1)
            out[k.strip().upper()] = v.strip().upper()
    return out


def base_score_v3(vector: str) -> Optional[float]:
    """Base score of a CVSS v3.x vector, or None if it is not a complete v3 vector."""
    if not isinstance(vector, str) or not vector.upper().startswith("CVSS:3"):
        return None
    m = parse_vector(vector)
    try:
        scope_changed = m["S"] == "C"
        if m["S"] not in ("U", "C"):
            return None
        av, ac, ui = _AV[m["AV"]], _AC[m["AC"]], _UI[m["UI"]]
        pr = (_PR_CHANGED if scope_changed else _PR_UNCHANGED)[m["PR"]]
        c, i, a = _CIA[m["C"]], _CIA[m["I"]], _CIA[m["A"]]
    except KeyError:
        return None
    iss = 1 - (1 - c) * (1 - i) * (1 - a)
    if scope_changed:
        impact = 7.52 * (iss - 0.029) - 3.25 * (iss - 0.02) ** 15
    else:
        impact = 6.42 * iss
    exploitability = 8.22 * av * ac * pr * ui
    if impact <= 0:
        return 0.0
    if scope_changed:
        return _roundup(min(1.08 * (impact + exploitability), 10))
    return _roundup(min(impact + exploitability, 10))


_AV_TEXT = {"N": "network (remote)", "A": "adjacent network", "L": "local", "P": "physical access"}
_PR_TEXT = {"N": "no privileges", "L": "low privileges", "H": "high privileges"}
_UI_TEXT = {"N": "no user interaction", "R": "user interaction"}


def describe_vector(vector: str) -> str:
    """Short plain-language attack-path line from a v3/v4 vector, e.g.
    'network (remote), no privileges, no user interaction, low complexity'."""
    m = parse_vector(vector)
    bits = []
    if m.get("AV") in _AV_TEXT:
        bits.append(_AV_TEXT[m["AV"]])
    if m.get("PR") in _PR_TEXT:
        bits.append(_PR_TEXT[m["PR"]])
    ui = m.get("UI")
    if ui in _UI_TEXT:
        bits.append(_UI_TEXT[ui])
    elif ui in ("P", "A"):  # CVSS v4: passive / active user interaction
        bits.append("user interaction")
    if m.get("AC") in ("L", "H"):
        bits.append("low complexity" if m["AC"] == "L" else "high complexity")
    return ", ".join(bits)
