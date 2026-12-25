"""Saved signal observations. Each fired method keeps its own frozen levels."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict

from . import config
from .db import Database

EVALUATION_VERSION = 2
RESULT_COLUMNS = [
    "d1_close", "d3_close", "d5_close", "d10_close", "d20_close",
    "d1_ret_pct", "d3_ret_pct", "d5_ret_pct", "d10_ret_pct", "d20_ret_pct",
    "max_up_pct_20", "max_dn_pct_20", "hit_mid_day", "hit_target_day", "broke_stop_day",
    "first_event", "outcome", "days_tracked", "status", "last_tracked_date",
    "evaluation_end_date", "last_close", "exit_events_json",
]


def method_levels(row: Dict[str, Any], method: str) -> Dict[str, Any]:
    side = str(row.get(method.lower() + "_side") or "").upper()
    if side not in ("LONG", "SHORT"):
        raise ValueError("method side missing")
    upper = row.get("a_upper") if method == "A" else row.get("ch_upper")
    lower = row.get("a_lower") if method == "A" else row.get("ch_lower")
    mid = ((upper + lower) / 2 if upper is not None and lower is not None else None) if method == 'A' else row.get('ch_mid')
    return dict(side=side, target_mid=mid, target_upper=upper if side == "LONG" else lower,
                stop_lower=lower if side == "LONG" else upper)


async def ensure_rows(db: Database, row: Dict[str, Any]) -> None:
    if row.get("mode") == "preview":
        return
    methods = [m for m in ("C", "B", "A") if row.get(m.lower() + "_fired")]
    # Also supports callers supplying just a primary side (older integrations).
    if not methods:
        methods = [next((m for m in ("C", "B", "A") if row.get(m.lower() + "_side")), "C")]
    now = datetime.now(config.JST).isoformat(timespec="seconds")
    for i, method in enumerate(methods):
        levels = method_levels(row, method)
        args = [row["signal_id"], method, row.get("price"), levels["side"], levels["target_mid"],
                levels["target_upper"], levels["stop_lower"], now]
        if i == 0:
            await db.execute(
                "INSERT OR IGNORE INTO tracking (signal_id,method,entry_price,side,target_mid,target_upper,stop_lower,"
                "return_basis,status,updated_at) VALUES (?,?,?,?,?,?,?,'entry_price','open',?)", args)
        await db.execute(
            "INSERT OR IGNORE INTO method_tracking (signal_id,method,entry_price,side,target_mid,target_upper,stop_lower,"
            "return_basis,status,updated_at) VALUES (?,?,?,?,?,?,?,'entry_price','open',?)", args)


async def seed_methods(db: Database) -> None:
    """Idempotently recover observations for historical saved fires, never invent fires."""
    for method in ("C", "B", "A"):
        m = method.lower()
        upper, lower = ("a_upper", "a_lower") if method == "A" else ("ch_upper", "ch_lower")
        mid = f"(s.{upper}+s.{lower})/2.0" if method == "A" else "s.ch_mid"
        await db.execute(
            "INSERT OR IGNORE INTO method_tracking (signal_id,method,entry_price,side,target_mid,target_upper,stop_lower,"
            "return_basis,status,updated_at) "
            f"SELECT s.signal_id,?,s.price,UPPER(s.{m}_side),{mid},"
            f"CASE WHEN UPPER(s.{m}_side)='LONG' THEN s.{upper} ELSE s.{lower} END,"
            f"CASE WHEN UPPER(s.{m}_side)='LONG' THEN s.{lower} ELSE s.{upper} END,"
            "'entry_price','open',s.received_at FROM signals s "
            f"WHERE s.mode != 'preview' AND s.{m}_fired=1 AND UPPER(s.{m}_side) IN ('LONG','SHORT') AND s.price>0",
            [method])
    await db.execute(
        "INSERT OR IGNORE INTO tracking (signal_id,method,entry_price,side,target_mid,target_upper,stop_lower,"
        "return_basis,status,updated_at,notify_after_date) SELECT m.signal_id,m.method,m.entry_price,m.side,m.target_mid,"
        "m.target_upper,m.stop_lower,'entry_price','open',m.updated_at,? FROM method_tracking m JOIN signals s "
        "ON s.signal_id=m.signal_id WHERE m.method=CASE WHEN s.c_fired=1 THEN 'C' WHEN s.b_fired=1 THEN 'B' ELSE 'A' END",
        [datetime.now(config.JST).date().isoformat()])
