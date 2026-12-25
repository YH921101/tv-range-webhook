"""受信 → 検証 → 保存 → 再検証 → 画像 → 配信、の一本道。

順番が大事：
  1. まず保存（挿入だけ。300件が同時に来ても数秒）
  2. 方式 C が出た行だけ、再検証・画像・配信の重い処理へ
"""
from __future__ import annotations

import json
import traceback
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from . import ai, cautions as cau, chart, config, delivery, discord, evidence, formatting, levels, market, observations, payload as pl, verify, yahoo
from .db import Database
from .indicators import Bar

JST = config.JST


def now_jst() -> str:
    return datetime.now(JST).isoformat(timespec="seconds")


async def process_raw(db: Database, raw_body: bytes, received_at: str) -> Dict[str, Any]:
    try:
        payload: Dict[str, Any] = json.loads(raw_body.decode("utf-8"))
        if not isinstance(payload, dict):
            payload = {"raw_body": raw_body.decode("utf-8", errors="replace")}
    except Exception:  # noqa: BLE001
        payload = {"raw_body": raw_body.decode("utf-8", errors="replace")}
    try:
        return await process_payload(db, payload, received_at)
    except Exception as exc:  # noqa: BLE001
        print("pipeline error: " + str(exc))
        traceback.print_exc()
        await _log_receive(db, received_at, str(payload.get("symbol") or ""), str(payload.get("signal_id") or ""), 0, str(exc)[:300])
        await discord.error("🚨 受信処理エラー %s %s\n%s" % (payload.get("symbol", "-"), payload.get("signal_id", "-"), str(exc)[:500]))
        return {"ok": False, "error": str(exc)}


async def process_payload(db: Database, payload: Dict[str, Any], received_at: str) -> Dict[str, Any]:
    expanded = pl.expand_watchlist(payload)
    async with delivery.event_lock(db, "signal:" + str(expanded.get("signal_id") or "invalid")):
        return await _process_payload(db, expanded, received_at)


async def _process_payload(db: Database, payload: Dict[str, Any], received_at: str) -> Dict[str, Any]:
    # ウォッチリスト一括アラート（alertcondition）から来た軽い JSON は、先に通常の形に膨らませる
    errors, warnings = pl.validate(payload)
    if errors:
        await _log_receive(db, received_at, str(payload.get("symbol") or ""), str(payload.get("signal_id") or ""), 0, "; ".join(errors)[:300])
        msg = "🚨 TradingView 受信の検証エラー\n%s %s / %s\n- %s" % (
            payload.get("symbol", "-"), payload.get("name", ""), payload.get("bar_date", "-"), "\n- ".join(errors[:8]))
        if warnings:
            msg += "\n注意:\n- " + "\n- ".join(warnings[:4])
        await discord.error(msg)
        return {"ok": False, "errors": errors}

    row = pl.flatten(payload, received_at)
    before = await db.fetch_one("SELECT * FROM signals WHERE signal_id = ?", [row["signal_id"]])
    # Recover legacy watchlist previews whose IDs did not have the _PRE suffix.
    if before and before["mode"] == "preview" and row["mode"] != "preview":
        legacy_id = row["signal_id"] + "_PRE"
        while await db.scalar("SELECT COUNT(*) FROM signals WHERE signal_id = ?", [legacy_id]):
            legacy_id += "_LEGACY"
        await db.execute("UPDATE signals SET signal_id = ? WHERE signal_id = ?",
                         [legacy_id, row["signal_id"]])
        before = None
    if before and (delivery.realtime_sent(before["delivered"]) or not row.get("c_fired")):
        await _log_receive(db, received_at, row["symbol"], row["signal_id"], 1, None)
        return {"ok": True, "duplicate": True, "signal_id": row["signal_id"]}
    if before:
        # A retry is for the stored observation, not a replacement price payload.
        payload = json.loads(before["payload_json"])
        row = pl.flatten(payload, before["received_at"])
    row["delivered"] = before["delivered"] if before else "none"
    await market.enrich(row, db)
    row["quality_grade"] = grade(row)
    up_s, lo_s = _evaluate_display(row)
    row["metrics_json"] = json.dumps({"upper_score": up_s, "lower_score": lo_s, "warnings": warnings,
                                      "delivery_pending": bool(row.get("c_fired"))}, ensure_ascii=False)

    # 1. 先に保存（同じ signal_id は無視）
    await db.execute(pl.insert_sql(), pl.row_values(row))
    await _log_receive(db, received_at, row["symbol"], row["signal_id"], 1, None)

    # 再通知リセット（位置％が中心付近に戻った）
    pos = row.get("pos_pct")
    if pos is not None and config.RESET_POS_LOW <= pos <= config.RESET_POS_HIGH:
        await _arm_reset(db, row["symbol"])

    # 追跡行（A/B/C のどれかが出たら作る。方式比較のため）
    fired_any = row.get("c_fired") or row.get("a_fired") or row.get("b_fired")
    if fired_any and row.get("mode") != "preview":
        await ensure_tracking(db, row)

    if not row.get("c_fired"):
        return {"ok": True, "signal_id": row["signal_id"], "delivered": "none"}

    # 2. 方式 C が出た行だけ重い処理
    needs_facts = payload.get("src") == "wl" and row.get("mode") != "preview"
    bars = await yahoo.fetch_daily_bars(row["symbol"], row.get("exchange") or "", row.get("tickerid") or "") if (config.VERIFY_ENABLED or config.CHART_IMAGE_ENABLED or needs_facts) else None
    bars_cut = yahoo.bars_up_to(bars, row["bar_date"]) if bars else []
    if observations.supplement(row, bars_cut):
        up_s, lo_s = _evaluate_display(row)
        display_fields = set(row.get("_supplemented_fields") or []) | {
            "upper_reason", "lower_reason", "confidence", "confidence_score", "confidence_detail", "levels_json"}
        # Only known DB fields can become SQL identifiers. Firing, channel, and
        # Pine classification fields are never changed by supplementation.
        columns = [name for name in pl.SIGNAL_COLUMNS if name in display_fields]
        await db.execute("UPDATE signals SET " + ", ".join(name+" = ?" for name in columns) + " WHERE signal_id = ?",
                         [row.get(name) for name in columns] + [row["signal_id"]])
    # 速報は「まだ確定していない今日の足」なので、Yahoo の確定値と突き合わせても必ずずれる。照合しない。
    if row.get("mode") == "preview":
        v = {"status": "skipped", "reason": "preview"}
    else:
        v = verify.verify_row(row, bars_cut) if (config.VERIFY_ENABLED and bars_cut) else {"status": "skipped", "reason": "no bars"}
    row["verify_status"] = v.get("status")
    row["verify_json"] = json.dumps(v, ensure_ascii=False)
    # 注意点（発火は止めない。通知と AI コメントに添えるだけ）
    cautions = cau.build(row, bars_cut)
    row["cautions"] = cau.text(cautions) or None
    if v.get("status") == "skipped" and not row.get("_verification_complete", True):
        row["cautions"] = " / ".join(filter(None, [row["cautions"], "再検証省略：一括通知の計算設定が未取得。最新Pineの標準設定またはalert()を使用してください"]))
    chart_bars = bars_cut
    if config.CHART_IMAGE_ENABLED and (not chart_bars or chart_bars[-1].date != row["bar_date"]):
        last_day = chart_bars[-1].date if chart_bars else "未取得"
        row["cautions"] = " / ".join(filter(None, [row["cautions"], "チャート省略：日足の最終日 %s（通知日 %s）" % (last_day, row["bar_date"])]))
        chart_bars = []
    if config.CHART_IMAGE_ENABLED and row.get("ch_slope") is None:
        row["cautions"] = " / ".join(filter(None, [row["cautions"], "チャート省略：枠の傾きが未取得。Pineとアラートを更新してください"] ))
        chart_bars = []

    decision = await decide_delivery(db, row)
    acknowledged = await db.scalar("SELECT completed FROM delivery_progress WHERE event_key = ?", ["realtime:" + row["signal_id"]])
    if acknowledged:
        # Discord already acknowledged the event, but a later DB write may have
        # failed. Repair its delivery state even if the cooldown was persisted.
        decision = {"realtime": True, "reason": None}
    row["suppressed_reason"] = decision.get("reason")
    thread_url: Optional[str] = None
    sent = False
    if decision["realtime"]:
        stats = None  # 銘柄ごとの過去成績の照合はしない。良し悪しは月次でまとめて見る
        # 画像を先に作る。AI にも同じ絵を見せるため
        attachment, png = None, None
        if config.CHART_IMAGE_ENABLED and chart_bars:
            try:
                png = chart.render_png(row, chart_bars)
                attachment = {"filename": "chart_%s_%s.png" % (row["symbol"], row["bar_date"].replace("-", "")), "content_type": "image/png", "data": png}
            except Exception as exc:  # noqa: BLE001
                print("chart failed: " + str(exc))
        if config.AI_ON_REALTIME:
            row["ai_comment"] = await ai.comment(row, stats, png, "realtime")
        is_preview = row.get("mode") == "preview"
        # 同じ日に速報を出していれば、確報は長文を繰り返さず、そのスレッドに一行だけ足す
        prev_thread = None if is_preview else await _preview_thread(db, row)
        if prev_thread:
            result = await delivery.send(db, "realtime:" + row["signal_id"], config.DISCORD_WEBHOOK_URL_REALTIME,
                                         formatting.confirm_line(row), thread_id=prev_thread)
            if result:
                sent = True
                thread_url = await db.scalar(
                    "SELECT discord_thread_url FROM signals WHERE symbol = ? AND bar_date = ? AND mode = 'preview' "
                    "AND c_side = ? AND delivered IN ('realtime','both') ORDER BY received_at DESC LIMIT 1",
                    [row["symbol"], row["bar_date"], row.get("c_side")])
        else:
            message = formatting.realtime_message(row, stats, provisional=is_preview, chart_available=attachment is not None)
            tname = formatting.thread_name(row, row["bar_date"]) if config.DISCORD_REALTIME_IS_FORUM else None
            thread_url = await delivery.send(db, "realtime:" + row["signal_id"], config.DISCORD_WEBHOOK_URL_REALTIME,
                                             message, tname, attachment)
            sent = bool(thread_url)
        if sent and not is_preview:
            await _mark_notified(db, row["symbol"], row.get("c_side") or "", row["bar_date"])
        if sent:
            row["delivered"] = "both" if row["delivered"] in ("digest", "both") else "realtime"
            row["delivered_at"] = now_jst()

    await db.execute(
        "UPDATE signals SET verify_status = ?, verify_json = ?, delivered = ?, delivered_at = ?, discord_thread_url = ?, ai_comment = ?, "
        "cautions = ?, ai_model = ?, confidence = ?, confidence_score = ?, confidence_detail = ?, metrics_json = ? WHERE signal_id = ?",
        [row.get("verify_status"), row.get("verify_json"), row.get("delivered"), row.get("delivered_at"), thread_url, row.get("ai_comment"), row.get("cautions"), row.get("ai_model"),
         row.get("confidence"), row.get("confidence_score"), row.get("confidence_detail"),
         json.dumps({"suppressed_reason": decision.get("reason"), "grade": row.get("quality_grade"),
                     "upper_score": up_s, "lower_score": lo_s, "warnings": warnings,
                     "evidence_source": row.get("_evidence_source") or "pine",
                     "supplemented_fields": row.get("_supplemented_fields") or [],
                     "delivery_pending": bool(decision["realtime"] and not sent),
                     "delivery_error": "Discord送信失敗またはWebhook未設定" if decision["realtime"] and not sent else None}, ensure_ascii=False), row["signal_id"]],
    )
    if v.get("status") == "mismatch":
        print("verify mismatch %s: %s" % (row["signal_id"], "; ".join(v.get("diffs", []))))
    return {"ok": not (decision["realtime"] and not sent), "signal_id": row["signal_id"], "delivered": row["delivered"], "verify": v.get("status"), "reason": decision.get("reason")}


async def _preview_thread(db: Database, row: Dict[str, Any]) -> Optional[str]:
    """同じ銘柄・同じ日の速報が立てたスレッドの ID。無ければ None。"""
    r = await db.fetch_one(
        "SELECT discord_thread_url FROM signals WHERE symbol = ? AND bar_date = ? AND mode = 'preview' "
        "AND c_side = ? AND delivered IN ('realtime','both') AND discord_thread_url IS NOT NULL ORDER BY received_at DESC LIMIT 1",
        [row["symbol"], row["bar_date"], row.get("c_side")])
    return discord.thread_id_from_url(r["discord_thread_url"]) if r else None


def _evaluate_display(row: Dict[str, Any]) -> tuple[float, float]:
    """Evaluate display evidence only; signal eligibility remains Pine's."""
    upper, lower, upper_score, lower_score = evidence.reasons_for_edges(row)
    row["upper_reason"] = _with_strength(upper, upper_score)
    row["lower_reason"] = _with_strength(lower, lower_score)
    conf = evidence.confidence(row, upper_score, lower_score)
    row.update(confidence=conf["label"], confidence_score=conf["score"], confidence_detail=conf["detail"])
    zones = levels.build(row) if config.LEVELS_ENABLED else []
    row["levels"] = zones
    row["levels_json"] = json.dumps(zones, ensure_ascii=False) if zones else None
    return upper_score, lower_score


def grade(row: Dict[str, Any]) -> str:
    tu, td = int(row.get("touch_up") or 0), int(row.get("touch_dn") or 0)
    stab = float(row.get("stability") or 0.0)
    if (tu + td) >= config.GRADE_A_MIN_TOUCH_TOTAL and stab >= config.GRADE_A_MIN_STABILITY:
        return "A"
    return "B"


def _with_strength(text: str, score: float) -> str:
    if not text:
        return ""
    return "%s［%s］" % (text, evidence.strength_label(score))


async def decide_delivery(db: Database, row: Dict[str, Any]) -> Dict[str, Any]:
    """即時に流すか。流さない理由も返す（まとめ配信には出る）。"""
    if row.get("quality_grade") not in config.REALTIME_GRADES:
        return {"realtime": False, "reason": "品質" + str(row.get("quality_grade"))}
    if (row.get("base_class") or "") not in config.REALTIME_CLASSES:
        return {"realtime": False, "reason": "土台"}
    st = await db.fetch_one("SELECT last_notified_date, reset_armed FROM notify_state WHERE symbol = ? AND side = ?", [row["symbol"], row.get("c_side") or ""])
    if st and st.get("last_notified_date") and not st.get("reset_armed"):
        try:
            last = datetime.strptime(st["last_notified_date"], "%Y-%m-%d")
            cur = datetime.strptime(row["bar_date"], "%Y-%m-%d")
            if (cur - last).days < config.NOTIFY_COOLDOWN_DAYS:
                return {"realtime": False, "reason": "再通知抑制"}
        except ValueError:
            pass
    return {"realtime": True, "reason": None}


async def _arm_reset(db: Database, symbol: str) -> None:
    await db.execute("UPDATE notify_state SET reset_armed = 1, updated_at = ? WHERE symbol = ?", [now_jst(), symbol])


async def _mark_notified(db: Database, symbol: str, side: str, bar_date: str) -> None:
    await db.execute(
        "INSERT INTO notify_state (symbol, side, last_notified_date, reset_armed, updated_at) VALUES (?, ?, ?, 0, ?) "
        "ON CONFLICT(symbol, side) DO UPDATE SET last_notified_date = excluded.last_notified_date, reset_armed = 0, updated_at = excluded.updated_at",
        [symbol, side, bar_date, now_jst()],
    )


async def ensure_tracking(db: Database, row: Dict[str, Any]) -> None:
    from .tracking_store import ensure_rows
    await ensure_rows(db, row)


async def condition_stats(db: Database, row: Dict[str, Any]) -> Dict[str, Any]:
    """同じ土台・方向・種類で追跡が終わったものの実績。"""
    r = await db.fetch_one(
        "SELECT COUNT(*) AS n, "
        "AVG(CASE WHEN t.hit_target_day IS NOT NULL THEN 100.0 ELSE 0 END) AS reach_rate_pct, "
        "AVG(t.hit_target_day) AS avg_days, AVG(t.d10_ret_pct) AS avg_ret_10d, "
        "AVG(CASE WHEN t.outcome='win' THEN 100.0 ELSE 0 END) AS target_first_rate_pct "
        "FROM signals s JOIN tracking t ON t.signal_id = s.signal_id "
        "WHERE s.c_fired = 1 AND s.mode != 'preview' AND t.status = 'done' AND t.method='C' "
        "AND t.evaluation_version=2 AND s.bar_date < ? AND t.evaluation_end_date < ? "
        "AND s.base_class = ? AND s.c_side = ? AND COALESCE(s.c_kind,'') = ?",
        [row.get('bar_date') or '', row.get('bar_date') or '', row.get("base_class"), row.get("c_side"), row.get("c_kind") or ""],
    )
    return dict(r) if r else {"n": 0}


async def _log_receive(db: Database, received_at: str, symbol: str, signal_id: str, ok: int, error: Optional[str]) -> None:
    try:
        await db.execute("INSERT INTO receive_log (received_at, symbol, signal_id, ok, error) VALUES (?, ?, ?, ?, ?)", [received_at, symbol, signal_id, ok, error])
    except Exception as exc:  # noqa: BLE001
        print("receive_log failed: " + str(exc))


async def retry_deliveries(db: Database, date: Optional[str] = None, force: bool = False) -> Dict[str, Any]:
    """Retry today's failed/unfinished realtime deliveries; explicit date permits recovery of an older day."""
    target = date or datetime.now(JST).strftime("%Y-%m-%d")
    rows = await db.execute(
        "SELECT payload_json, metrics_json, mode, symbol, c_side FROM signals WHERE bar_date = ? AND c_fired = 1 "
        "AND delivered NOT IN ('realtime','both') ORDER BY received_at", [target])
    retried = failed = 0
    for stored in rows:
        if not json.loads(stored.get("metrics_json") or "{}").get("delivery_pending"):
            continue
        if stored["mode"] == "preview":
            # Do not send an old preview after a confirmed observation exists.
            final = await db.scalar("SELECT COUNT(*) FROM signals WHERE symbol = ? AND bar_date = ? AND mode != 'preview'",
                                    [stored["symbol"], target])
            if final:
                continue
        result = await process_payload(db, json.loads(stored["payload_json"]), now_jst())
        retried += 1
        failed += not result.get("ok")
    return {"ok": failed == 0, "date": target, "retried": retried, "failed": failed}
