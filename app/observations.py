"""Existing Pine price/volume observations, reconstructed from dated daily bars.

This module supplies missing display data only; it never decides signal firing.
"""
from __future__ import annotations

import math
from typing import Any, Dict, Sequence

from .indicators import Bar


def volume_data(row: Dict[str, Any], bars: Sequence[Bar], period: int = 20) -> Dict[str, Any]:
    volumes = [float(b.volume) if b.volume is not None else None for b in bars]
    if not volumes:
        return dict(volumes=[], means=[], today=None, average=None, ratio=None)
    if row.get("volume") is not None:
        volumes[-1] = float(row["volume"])
    means = []
    for i in range(len(volumes)):
        window = volumes[max(0, i-period+1):i+1]
        means.append(sum(window)/period if len(window) == period and all(v is not None for v in window) else None)
    today, average = volumes[-1], means[-1]
    return dict(volumes=volumes, means=means, today=today, average=average,
                ratio=today/average if average and today is not None else None)


def context(bars: Sequence[Bar], row: Dict[str, Any] | None = None) -> Dict[str, Any]:
    if len(bars) < 2:
        return {}
    row = row or {}
    last, prev = bars[-1], bars[-2]
    out: Dict[str, Any] = {"prev_close": prev.close}
    close = row["price"] if row.get("price") is not None else last.close
    open_ = row["open"] if row.get("open") is not None else last.open
    if prev.close:
        out.update(gap_pct=abs(open_-prev.close)/prev.close*100, change_pct=(close/prev.close-1)*100)
    volume = volume_data(row, bars)
    if prev.volume and volume["today"] is not None:
        out["vol_ratio_1"] = volume["today"]/prev.volume
    if volume["ratio"] is not None:
        out["vol_ratio_20"] = volume["ratio"]
    return out


def price_evidence(bars: Sequence[Bar], price: float) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    closes = [b.close for b in bars]
    for period in (5, 10, 20, 50, 100):
        if len(closes) >= period:
            out["ma%d" % period] = sum(closes[-period:])/period
    if "ma100" in out:
        out["above_ma100"] = int(price > out["ma100"])
    step = 5000 if price >= 20000 else 1000 if price >= 3000 else 500 if price >= 1000 else 100
    if price > 0:
        out.update(round_up=math.ceil(price/step)*step, round_down=math.floor(price/step)*step)
    for period in (20, 40, 60):
        if len(bars) >= period+1:
            prior = bars[-period-1:-1]
            out["body_high_%d" % period] = max(max(b.open, b.close) for b in prior)
            out["body_low_%d" % period] = min(min(b.open, b.close) for b in prior)
    means = volume_data({}, bars)["means"]
    for key, start in (("vz1", 1), ("vz2", 21), ("vz3", 41)):
        if len(bars) < start+20:
            continue
        # Newest first: Pine retains the most recent bar when volumes tie.
        indices = range(len(bars)-1-start, len(bars)-1-start-20, -1)
        valid = [i for i in indices if bars[i].volume is not None]
        if not valid:
            continue
        index = max(valid, key=lambda i: bars[i].volume)
        bar = bars[index]
        out[key+"_low"] = min(bar.open, bar.close)
        out[key+"_high"] = max(bar.open, bar.close)
        if means[index]:
            out[key+"_ratio"] = bar.volume/means[index]
    return out


def supplement(row: Dict[str, Any], bars: Sequence[Bar]) -> bool:
    """Fill missing facts only, on the exact confirmed signal date."""
    if not bars or bars[-1].date != row.get("bar_date") or row.get("mode") == "preview":
        return False
    price = row.get("price")
    if price is None or price <= 0:
        return False
    values = price_evidence(bars, float(price))
    price_keys = set(values)
    values.update(context(bars, row))
    changed = False
    filled = []
    for key, value in values.items():
        if row.get(key) is None:
            row[key] = value
            changed = True
            filled.append(key)
    row["_supplemented_fields"] = filled
    if price_keys.intersection(filled):
        row["_evidence_source"] = "yahoo_supplement"
    return changed
