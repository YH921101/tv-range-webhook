"""Price confluence only. Channel quality and data verification are separate."""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

SCORE_ROUND = 2.0
SCORE_MA = {"5MA": 2.0, "10MA": 1.0, "20MA": 2.0, "50MA": 2.0, "100MA": 2.0}
SCORE_BODY = 2.0
SCORE_VZ = {"vz1": 2.0, "vz2": 1.5, "vz3": 1.0}
FAMILY_CAP = {"round": 2.0, "ma": 2.0, "body": 2.0, "volume": 4.0}
NEAR_ATR = 0.5
NEAR_CHANNEL = 0.15


def near_band(row: Dict[str, Any]) -> float:
    upper, lower = _f(row.get("ch_upper")), _f(row.get("ch_lower"))
    if upper is None or lower is None or upper <= lower:
        return 0.0
    band = (upper - lower) * NEAR_CHANNEL
    atr = _f(row.get("atr"))
    return min(band, atr * NEAR_ATR) if atr and atr > 0 else band


def candidates(row: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Actual prices/ranges, with same-value nested extremes counted once."""
    out: List[Dict[str, Any]] = []

    def add(lo, hi, label, score, family, keys):
        lo, hi = _f(lo), _f(hi)
        if lo is None or hi is None or lo <= 0 or hi <= 0:
            return
        lo, hi = min(lo, hi), max(lo, hi)
        out.append(dict(low=lo, high=hi, mid=(lo+hi)/2, label=label,
                        score=score, family=family, keys=keys))

    seen = set()
    for key in ("round_up", "round_down"):
        value = _f(row.get(key))
        if value and value not in seen:
            add(value, value, "キリ番%s" % format(value, ",.0f"), SCORE_ROUND, "round", [key])
            seen.add(value)
    for key, label in (("ma5", "5MA"), ("ma10", "10MA"), ("ma20", "20MA"), ("ma50", "50MA"), ("ma100", "100MA")):
        add(row.get(key), row.get(key), label, SCORE_MA[label], "ma", [key])
    for direction, name in (("high", "高値"), ("low", "安値")):
        groups: List[Dict[str, Any]] = []
        for period in (20, 40, 60):
            key = "body_%s_%d" % (direction, period)
            value = _f(row.get(key))
            if value is None or value <= 0:
                continue
            same = next((g for g in groups if math.isclose(g["value"], value, rel_tol=1e-10, abs_tol=1e-8)), None)
            if same is None:
                groups.append(dict(value=value, periods=[period], keys=[key]))
            else:
                same["periods"].append(period)
                same["keys"].append(key)
        for group in groups:
            label = "/".join(str(p) for p in group["periods"]) + "日実体" + name
            add(group["value"], group["value"], label, SCORE_BODY, "body", group["keys"])
    for key, label in (("vz1", "大商い日実体1〜20日"), ("vz2", "大商い日実体21〜40日"), ("vz3", "大商い日実体41〜60日")):
        ratio = _f(row.get(key+"_ratio"))
        mult = 2.0 if ratio is not None and ratio >= 2 else 1.5 if ratio is not None and ratio >= 1.5 else 1.0
        text = label + ("(%.1f倍)" % ratio if ratio is not None else "")
        add(row.get(key+"_low"), row.get(key+"_high"), text, SCORE_VZ[key]*mult, "volume", [key])
    return out


def _cands(row: Dict[str, Any]) -> List[Tuple[float, float, float, str, float]]:
    return [(c["low"], c["high"], c["mid"], c["label"], c["score"]) for c in candidates(row)]


def confluence_score(items: List[Dict[str, Any]]) -> float:
    families: Dict[str, float] = {}
    for item in items:
        family = item["family"]
        families[family] = families.get(family, 0.0) + item["score"]
    return sum(min(value, FAMILY_CAP.get(family, value)) for family, value in families.items())


def edge_candidates(row: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    upper, lower = _f(row.get("ch_upper")), _f(row.get("ch_lower"))
    if upper is None or lower is None or upper <= lower:
        return [], []
    band = near_band(row)
    up, down = [], []
    for candidate in candidates(row):
        lo, hi = candidate["low"], candidate["high"]
        du, dl = max(lo-upper, upper-hi, 0), max(lo-lower, lower-hi, 0)
        # A broad range covering both edges is not two separate confirmations.
        if du <= band and dl <= band:
            continue
        if du <= band:
            up.append(candidate)
        elif dl <= band:
            down.append(candidate)
    return up, down


def reasons_for_edges(row: Dict[str, Any]) -> Tuple[str, str, float, float]:
    up, down = edge_candidates(row)
    return ("＋".join(c["label"] for c in up), "＋".join(c["label"] for c in down),
            confluence_score(up), confluence_score(down))


def strength_label(score: float) -> str:
    return "強" if score >= 6 else "中" if score >= 3 else "弱" if score > 0 else "-"


def confidence(row: Dict[str, Any], upper_score: float = 0.0, lower_score: float = 0.0) -> Dict[str, Any]:
    """Keep stored field names; the score now measures price confluence only."""
    is_long = (row.get("c_side") or "LONG").upper() != "SHORT"
    name = "下端" if is_long else "上端"
    score = max(_f(lower_score if is_long else upper_score) or 0.0, 0.0)
    up, down = edge_candidates(row)
    items = down if is_long else up
    if not candidates(row) and score == 0:
        return dict(score=None, label="未取得", detail=name+"の根拠データ未取得")
    count = len(items)
    families = len(set(c["family"] for c in items))
    label = strength_label(score) if score else "弱"
    return dict(score=round(score, 1), label=label,
                detail="%sの重なり %d系統・%d目印（%.1f点）" % (name, families, count, score))


def _f(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None
