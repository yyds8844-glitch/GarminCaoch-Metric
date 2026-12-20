from __future__ import annotations

import argparse
import csv
import html
import json
import os
import sys
import time
import webbrowser
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import advanced_metrics as am
import analyze_runs as ar
import fetch_garmin as fg
import recovery_score as rec
import training_status as ts
import garmin_native_metrics as gnm

LOW_CTL_THRESHOLD = 15.0
MY_DATA_CSV = Path("my_data.csv")
COACH_JSON = Path("coach_latest.json")
DASHBOARD_HTML = Path("coach_dashboard.html")
NON_LOAD_TYPES = {"breathwork", "meditation", "yoga", "breathing"}

WORKOUT_EN = {
    "easy": "Easy Run",
    "recovery": "Recovery",
    "long": "Long Run",
    "tempo": "Tempo / Threshold",
    "interval": "Intervals",
    "race": "Race / TT",
}

STATUS_EN = {
    "Productive": ("Productive", "Fitness and VO2 Max are trending upward. Maintain your current training rhythm."),
    "Maintaining": ("Maintaining", "Training load sustains current fitness. Add targeted quality sessions to progress."),
    "Peaking": ("Peaking", "High fitness with low fatigue — ideal readiness for racing or time trials."),
    "Recovery": ("Recovery", "Lighter load allows adaptation and tissue repair before your next build."),
    "Unproductive": ("Unproductive", "Load is adequate but fitness is dipping; prioritize sleep, nutrition, and easy days."),
    "Detraining": ("Detraining", "Training volume has dropped noticeably; resume consistent aerobic runs."),
    "Overreaching": ("Overreaching", "Acute load is exceeding adaptation capacity. Schedule easy or rest days."),
    "Strained": ("Strained", "HRV suppression indicates accumulated stress. Reduce intensity until recovery normalizes."),
    "Building": ("Building", "Chronic load (CTL) is still developing; avoid stacking back-to-back hard sessions."),
    "Calibrating": ("Calibrating", "Collecting baseline training history for status classification."),
}

RECOVERY_ADVICE_EN = {
    "Prime": "Optimal readiness — cleared for high-intensity intervals, threshold work, or racing.",
    "Primed": "Good recovery — proceed with planned workouts and moderate-to-high quality sessions.",
    "Recovering": "Moderate readiness — focus on Zone 2 aerobic volume and avoid peak intensity.",
    "Strained": "Elevated fatigue — limit training to short easy recovery or mobility work.",
    "Rest": "Recovery deficit detected — prioritize rest, hydration, and sleep.",
    "Calibrating": "Building physiological baseline for full readiness scoring.",
}

APPLE_FONT = '-apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang TC", "Microsoft JhengHei", sans-serif'


@dataclass
class CoachStatus:
    date: str
    training_load: float
    low_aerobic_load: float
    high_aerobic_load: float
    anaerobic_load: float
    atl: float
    ctl: float
    tsb: float
    acwr: Optional[float]
    vo2max_latest: Optional[float]
    vo2max_change_28d: Optional[float]
    vo2max_trend: str
    vo2max_note: str
    hrv_daily: Optional[float]
    hrv_7d: Optional[float]
    hrv_base_mean: Optional[float]
    hrv_base_low: Optional[float]
    hrv_base_high: Optional[float]
    hrv_status: str
    low_pct_28d: float
    high_pct_28d: float
    anaerobic_pct_28d: float
    focus_hint: str
    status_code: str
    status_zh: str
    advice: str
    low_ctl_note: str = ""


@dataclass
class CoachRecovery:
    date: str
    training_load: float
    atl: float
    ctl: float
    tsb: float
    acwr: Optional[float]
    sleep_score: Optional[float]
    sleep_3d_avg: Optional[float]
    hrv_daily: Optional[float]
    hrv_7d: Optional[float]
    hrv_base_mean: Optional[float]
    hrv_base_low: Optional[float]
    hrv_base_high: Optional[float]
    rhr_daily: Optional[float]
    rhr_base_mean: Optional[float]
    rhr_base_low: Optional[float]
    rhr_base_high: Optional[float]
    vo2max_latest: Optional[float]
    vo2max_change: Optional[float]
    vo2max_trend: str
    vo2max_note: str
    recovery_score: Optional[float]
    raw_score: Optional[float]
    level_code: str
    level_zh: str
    confidence: str
    hard_override: bool
    illness_alert: bool
    alert_reason: str
    low_ctl_note: str
    breakdown: dict[str, float]
    weights_used: dict[str, float]
    advice: str


# ---------------------------------------------------------------------------
# 1. 增量同步
# ---------------------------------------------------------------------------

def api_call_with_retry(fn: Callable[..., Any], HttpErrorCls: Any, *args: Any, retries: int = 3, **kwargs: Any) -> Any:
    for attempt in range(1, retries + 1):
        try:
            return fn(*args, **kwargs)
        except HttpErrorCls as exc:
            if exc.status_code in (204, 404):
                return None
            if exc.status_code in (401, 403):
                raise RuntimeError(f"Garmin 驗證失敗 (HTTP {exc.status_code})，請檢查 GARMIN_API_KEY。") from exc
            if exc.status_code == 429 and attempt < retries:
                wait = ar.parse_retry_seconds(exc.response_text or "") + 1.0
                print(f"  [限流 429] 等待 {wait:.0f}s 後重試...")
                time.sleep(wait)
                continue
            if exc.status_code in (500, 502, 503, 504) and attempt < retries:
                time.sleep(2.0 * attempt)
                continue
            snippet = (exc.response_text or "")[:160].replace("\n", " ")
            raise RuntimeError(f"HTTP {exc.status_code}: {snippet}") from exc


def make_empty_day(d_str: str) -> dict[str, Any]:
    return {
        "date": d_str, "training_load": 0.0, "low_aerobic_load": 0.0,
        "high_aerobic_load": 0.0, "anaerobic_load": 0.0,
        "vo2max": None, "hrv": None, "rhr": None, "sleep_score": None,
        "_vo2_prio": -1, "_activity_vo2max": None,
    }


def parse_opt(val: Optional[str]) -> Optional[float]:
    if val is None:
        return None
    s = val.strip()
    if s == "" or s.lower() in {"none", "null", "na", "nan"}:
        return None
    return float(s)


def load_daily_map(csv_path: Path) -> dict[str, dict[str, Any]]:
    daily: dict[str, dict[str, Any]] = {}
    if not csv_path.exists():
        return daily
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            d_str = row["date"].strip()
            if not d_str:
                continue
            daily[d_str] = {
                "date": d_str,
                "training_load": parse_opt(row.get("training_load")) or 0.0,
                "low_aerobic_load": parse_opt(row.get("low_aerobic_load")) or 0.0,
                "high_aerobic_load": parse_opt(row.get("high_aerobic_load")) or 0.0,
                "anaerobic_load": parse_opt(row.get("anaerobic_load")) or 0.0,
                "vo2max": parse_opt(row.get("vo2max")),
                "hrv": parse_opt(row.get("hrv")),
                "rhr": parse_opt(row.get("rhr")),
                "sleep_score": parse_opt(row.get("sleep_score")),
                "_vo2_prio": 9 if parse_opt(row.get("vo2max")) is not None else -1,
                "_activity_vo2max": None,
            }
    return daily


def save_daily_map(daily: dict[str, dict[str, Any]], csv_path: Path) -> None:
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(fg.CSV_HEADERS)
        for d_str in sorted(daily.keys()):
            r = daily[d_str]
            w.writerow([
                r["date"],
                fg.fmt_num(r["training_load"], 1),
                fg.fmt_num(r["low_aerobic_load"], 1),
                fg.fmt_num(r["high_aerobic_load"], 1),
                fg.fmt_num(r["anaerobic_load"], 1),
                fg.fmt_num(r["vo2max"], 2),
                fg.fmt_num(r["hrv"], 1),
                fg.fmt_num(r["rhr"], 1),
                fg.fmt_num(r["sleep_score"], 0),
            ])


def has_wear_signal(row: dict[str, Any]) -> bool:
    return row.get("hrv") is not None or row.get("sleep_score") is not None or (row.get("training_load") or 0.0) > 0.0


def incremental_sync(
    csv_path: Path, sync_days: int, max_rhr_backfill: int, no_sync: bool, sync_year: bool,
) -> dict[str, Any]:
    daily = load_daily_map(csv_path)
    today = datetime.now(fg.HK_TZ).date()

    if no_sync:
        if not daily:
            raise FileNotFoundError(f"找不到 {csv_path}，無法離線執行。")
        return {"mode": "offline", "label_zh": "離線快取", "label_en": "Offline Cache", "days_synced": 0, "new_fits": 0, "rhr_filled": 0}

    api_key = os.environ.get("GARMIN_API_KEY", "").strip().strip('"').strip("'")
    if not api_key:
        if daily:
            print("[提示] 未偵測到 GARMIN_API_KEY，改用本地快取。")
            return {"mode": "offline_fallback", "label_zh": "本地快取", "label_en": "Local Cache", "days_synced": 0, "new_fits": 0, "rhr_filled": 0}
        raise RuntimeError("找不到環境變數 GARMIN_API_KEY，且沒有本地 my_data.csv。")

    from garmin_personal_api import (
        GarminPersonalApiClient,
        GarminPersonalApiError,
        HttpError,
        PersonalApiAuthenticator,
    )

    if daily:
        last_d = date.fromisoformat(max(daily.keys()))
        gap_days = (today - last_d).days + 2 if last_d < today else sync_days
        eff_days = min(28, max(sync_days, gap_days))
    else:
        eff_days = min(60, max(sync_days, 14))

    start_d = today - timedelta(days=eff_days - 1)
    fill_cur = min(start_d, date.fromisoformat(min(daily.keys()))) if daily else start_d
    while fill_cur <= today:
        ds = fill_cur.isoformat()
        if ds not in daily:
            daily[ds] = make_empty_day(ds)
        fill_cur += timedelta(days=1)

    chunks = list(fg.iter_date_chunks(start_d, today, 7))
    ar.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached_meta: dict[str, dict[str, Any]] = {}
    if ar.META_CACHE_PATH.exists():
        try:
            cached_meta = json.loads(ar.META_CACHE_PATH.read_text(encoding="utf-8"))
        except Exception:
            cached_meta = {}

    print(f"[1/4] 同步 Garmin 數據：{start_d.isoformat()} ~ {today.isoformat()}（{eff_days} 天）...")
    auth = PersonalApiAuthenticator()
    client: Optional[GarminPersonalApiClient] = None
    new_fits = 0
    rhr_filled = 0
    acts_seen_count = 0
    ytd_added = 0

    try:
        try:
            bearer = auth.obtain_token(api_key)
        except (HttpError, GarminPersonalApiError) as exc:
            raise RuntimeError(f"Garmin API Key 驗證失敗：{exc}") from exc

        client = GarminPersonalApiClient(bearer_token=bearer.access_token)
        seen_ids: set[str] = set()
        fetched_acts: list[dict[str, Any]] = []
        vo2_items: list[tuple[Optional[str], dict[str, Any]]] = []
        hrv_items: list[tuple[Optional[str], dict[str, Any]]] = []
        summary_items: list[tuple[Optional[str], dict[str, Any]]] = []
        sleep_items: list[tuple[Optional[str], dict[str, Any]]] = []
        ok_act_dates: set[str] = set()

        for c_start, c_end in chunks:
            s_str, e_str = c_start.isoformat(), c_end.isoformat()
            try:
                page_offset = 0
                for _ in range(10):
                    raw = api_call_with_retry(
                        client.search_activities, HttpError,
                        start=page_offset, limit=20, start_date=s_str, end_date=e_str,
                    )
                    batch = [item for _, item in fg.extract_items(raw)] if raw else []
                    if not batch:
                        break
                    fetched_acts.extend(batch)
                    if len(batch) < 20:
                        break
                    page_offset += len(batch)
                    time.sleep(0.15)
                cur = c_start
                while cur <= c_end:
                    ok_act_dates.add(cur.isoformat())
                    cur += timedelta(days=1)
            except Exception as exc:
                print(f"  [略過活動區間 {s_str}~{e_str}] {exc}")

            for label, fn, bucket in (
                ("vo2max", client.get_daily_vo2_max, vo2_items),
                ("hrv", client.get_daily_hrv_summaries, hrv_items),
                ("daily_summary", client.get_daily_summaries, summary_items),
                ("sleep", client.get_daily_sleep_summaries, sleep_items),
            ):
                try:
                    raw = api_call_with_retry(fn, HttpError, s_str, e_str)
                    if raw is not None:
                        bucket.extend(fg.extract_items(raw))
                except Exception as exc:
                    print(f"  [略過 {label} {s_str}~{e_str}] {exc}")
                time.sleep(0.15)

        for ds in ok_act_dates:
            if ds in daily:
                daily[ds]["training_load"] = 0.0
                daily[ds]["low_aerobic_load"] = 0.0
                daily[ds]["high_aerobic_load"] = 0.0
                daily[ds]["anaerobic_load"] = 0.0

        for item in fetched_acts:
            aid = fg.pick_str(item, fg.FIELD_PATHS["activity_id"])
            if aid and aid in seen_ids:
                continue
            if aid:
                seen_ids.add(aid)

            act_type = (fg.pick_str(item, fg.FIELD_PATHS["activity_type"]) or "").lower()
            zone_trimp = fg.compute_zone_trimp(item)
            if zone_trimp[0] <= 0 and aid and act_type not in NON_LOAD_TYPES:
                try:
                    detail = api_call_with_retry(client.get_activity, HttpError, aid)
                    if isinstance(detail, dict):
                        item = {**item, **detail}
                        zone_trimp = fg.compute_zone_trimp(item)
                    time.sleep(0.1)
                except Exception:
                    pass

            ds = fg.normalize_date(fg.pick_raw(item, fg.FIELD_PATHS["activity_date"]))
            if ds and ds in ok_act_dates and ds in daily:
                acts_seen_count += 1
                if zone_trimp[0] > 0:
                    load_val, low_l, high_l, ana_l = zone_trimp
                else:
                    dur_s = fg.pick_float(item, fg.FIELD_PATHS["duration"]) or 0.0
                    aer_te = fg.pick_float(item, fg.FIELD_PATHS["aerobic_te"])
                    ana_te = fg.pick_float(item, fg.FIELD_PATHS["anaerobic_te"])
                    te_lbl = fg.pick_str(item, fg.FIELD_PATHS["te_label"])
                    load_val = fg.estimate_load_from_duration_te(dur_s, aer_te, ana_te)
                    low_l, high_l, ana_l = fg.split_activity_load(load_val, aer_te, ana_te, te_lbl) if load_val > 0 else (0.0, 0.0, 0.0)

                daily[ds]["training_load"] += load_val
                daily[ds]["low_aerobic_load"] += low_l
                daily[ds]["high_aerobic_load"] += high_l
                daily[ds]["anaerobic_load"] += ana_l

                act_vo2 = fg.pick_float(item, fg.FIELD_PATHS["activity_vo2max"])
                if act_vo2 is not None:
                    daily[ds]["_activity_vo2max"] = act_vo2

            if aid and ar.is_running_activity(item):
                cached_meta[aid] = fg.to_plain(item)
                fit_file = ar.CACHE_DIR / f"{aid}.zip"
                if not (fit_file.exists() and fit_file.stat().st_size > 100):
                    print(f"  下載 .FIT：{str(item.get('startTimeLocal', ''))[:10]} | {item.get('activityName', '')}")
                    try:
                        blob = api_call_with_retry(client.download_activity, HttpError, aid)
                        if isinstance(blob, (bytes, bytearray)) and len(blob) > 100:
                            fit_file.write_bytes(bytes(blob))
                            new_fits += 1
                    except Exception as exc:
                        print(f"    [下載失敗 {aid}] {exc}")
                    time.sleep(0.2)

        if sync_year:
            y_start = date(today.year, 1, 1).isoformat()
            print(f"  [全年同步] 補齊 {y_start} ~ {today.isoformat()} 跑步清單...")
            off = 0
            for _ in range(30):
                try:
                    raw = api_call_with_retry(
                        client.search_activities, HttpError,
                        start=off, limit=20, start_date=y_start, end_date=today.isoformat(),
                    )
                except Exception as exc:
                    print(f"    [全年同步中止] {exc}")
                    break
                batch = [item for _, item in fg.extract_items(raw)] if raw else []
                if not batch:
                    break
                for item in batch:
                    aid = fg.pick_str(item, fg.FIELD_PATHS["activity_id"])
                    if aid and ar.is_running_activity(item) and aid not in cached_meta:
                        cached_meta[aid] = fg.to_plain(item)
                        ytd_added += 1
                if len(batch) < 20:
                    break
                off += len(batch)
                time.sleep(0.2)

        ar.META_CACHE_PATH.write_text(json.dumps(cached_meta, ensure_ascii=False, indent=2), encoding="utf-8")

        for fallback_d, item in vo2_items:
            ds = fg.normalize_date(fg.pick_raw(item, fg.FIELD_PATHS["record_date"])) or fallback_d
            if not ds or ds not in daily:
                continue
            val = fg.pick_float(item, fg.FIELD_PATHS["vo2max"])
            prio = fg.vo2max_sport_priority(item)
            if val is not None and prio >= daily[ds]["_vo2_prio"]:
                daily[ds]["vo2max"] = val
                daily[ds]["_vo2_prio"] = prio

        for metric_key, items in (("hrv", hrv_items), ("sleep_score", sleep_items), ("rhr", summary_items)):
            for fallback_d, item in items:
                ds = fg.normalize_date(fg.pick_raw(item, fg.FIELD_PATHS["record_date"])) or fallback_d
                if not ds or ds not in daily:
                    continue
                val = fg.pick_float(item, fg.FIELD_PATHS[metric_key])
                if val is not None:
                    daily[ds][metric_key] = val

        # 額外快取睡眠分期（Deep/REM/Light/Awake）與每日壓力，不改動 my_data.csv
        gnm.update_wellness_cache_from_api(
            sleep_items=sleep_items,
            summary_items=summary_items,
            normalize_date_fn=fg.normalize_date,
            date_paths=fg.FIELD_PATHS["record_date"],
            pick_raw_fn=fg.pick_raw,
        )

        for row in daily.values():
            if row["vo2max"] is None and row["_activity_vo2max"] is not None:
                row["vo2max"] = row["_activity_vo2max"]

        missing_rhr = sorted(
            (ds for ds, r in daily.items() if r["rhr"] is None and has_wear_signal(r) and ds >= (today - timedelta(days=35)).isoformat()),
            reverse=True,
        )[:max_rhr_backfill]
        for ds in missing_rhr:
            try:
                raw_hr = api_call_with_retry(client.get_daily_heart_rate, HttpError, ds)
            except Exception as exc:
                print(f"  [停止補抓 RHR {ds}] {exc}")
                break
            plain_hr = fg.to_plain(raw_hr)
            if isinstance(plain_hr, dict) and fg.has_meaningful_data(plain_hr):
                val = fg.pick_float(plain_hr, fg.FIELD_PATHS["rhr"])
                if val is not None:
                    daily[ds]["rhr"] = val
                    rhr_filled += 1
            time.sleep(0.2)
    finally:
        if client is not None:
            client.close()
        auth.close()

    save_daily_map(daily, csv_path)
    return {
        "mode": "synced",
        "label_zh": f"已同步 {eff_days} 天" + (f" · 新檔 {new_fits}" if new_fits else ""),
        "label_en": f"Synced {eff_days}d" + (f" · {new_fits} new" if new_fits else ""),
        "days_synced": eff_days,
        "new_fits": new_fits,
        "rhr_filled": rhr_filled,
        "ytd_added": ytd_added,
    }


# ---------------------------------------------------------------------------
# 2. 修正版恢復評分 & 訓練狀態
# ---------------------------------------------------------------------------

def acwr_to_score_calibrated(acwr: float, ctl: float, min_ctl: float = LOW_CTL_THRESHOLD) -> tuple[float, bool]:
    raw = rec.acwr_to_score(acwr)
    if ctl >= min_ctl or acwr <= 1.3:
        return raw, False
    trust = rec.clamp(ctl / min_ctl, 0.25, 1.0)
    softened = 80.0 - (80.0 - raw) * trust
    return rec.clamp(softened, 52.0, 80.0), (acwr > 1.5)


def run_calibrated_models(csv_path: Path) -> tuple[list[CoachStatus], list[CoachRecovery]]:
    ts_records = sorted(ts.load_records_from_csv(csv_path), key=lambda r: r.date)
    rec_records = [
        rec.DailyRecord(date=r.date, training_load=r.training_load, vo2max=r.vo2max, hrv=r.hrv, rhr=r.rhr, sleep_score=r.sleep_score)
        for r in ts_records
    ]

    init_slice = ts_records[: min(7, len(ts_records))]
    init_avg = sum(r.training_load for r in init_slice) / len(init_slice)
    atl_prev = init_avg
    ctl_prev = init_avg

    hrv_all = [r.hrv for r in ts_records]
    rhr_all = [r.rhr for r in ts_records]
    last_vo2: Optional[float] = None
    consecutive_warning = 0

    statuses: list[CoachStatus] = []
    recoveries: list[CoachRecovery] = []

    for i, r in enumerate(ts_records):
        atl = atl_prev + (r.training_load - atl_prev) / 7.0
        ctl = ctl_prev + (r.training_load - ctl_prev) / 42.0
        tsb = ctl_prev - atl_prev
        acwr = (atl / ctl) if ctl >= 5.0 else None
        atl_prev, ctl_prev = atl, ctl

        if r.vo2max is not None:
            last_vo2 = r.vo2max

        vo2_chg, vo2_trend, vo2_note, vo2_14d_slope = rec.compute_vo2_trend(rec_records, i)
        if vo2_chg is not None and abs(vo2_chg) > 3.0 and vo2_trend in ("rising", "falling"):
            vo2_note += "（含手錶初期校準波動）"

        hrv_recent = [v for v in hrv_all[max(0, i - 6) : i + 1] if v is not None]
        hrv_7d = round(sum(hrv_recent) / len(hrv_recent), 1) if len(hrv_recent) >= 3 else None

        sleep_recent = [x.sleep_score for x in ts_records[max(0, i - 2) : i + 1] if x.sleep_score is not None]
        sleep_3d = round(sum(sleep_recent) / len(sleep_recent), 1) if sleep_recent else None

        hrv_mean, hrv_std = rec.compute_baseline(hrv_all, i, min_std=3.0)
        rhr_mean, rhr_std = rec.compute_baseline(rhr_all, i, min_std=1.5)

        hrv_base_low = round(hrv_mean - hrv_std, 1) if hrv_mean is not None and hrv_std is not None else None
        hrv_base_high = round(hrv_mean + hrv_std, 1) if hrv_mean is not None and hrv_std is not None else None
        rhr_base_low = round(rhr_mean - rhr_std, 1) if rhr_mean is not None and rhr_std is not None else None
        rhr_base_high = round(rhr_mean + rhr_std, 1) if rhr_mean is not None and rhr_std is not None else None

        hrv_status = "unknown"
        if hrv_7d is not None and hrv_mean is not None and hrv_std is not None:
            z_7d = (hrv_7d - hrv_mean) / hrv_std
            hrv_status = "low" if z_7d <= -1.5 else ("unbalanced_low" if z_7d <= -0.75 else ("unbalanced_high" if z_7d >= 1.8 else "balanced"))

        low_pct, high_pct, ana_pct, focus_hint = ts.evaluate_focus_28d(ts_records[max(0, i - 27) : i + 1])
        st_low_ctl_note = ""
        if i >= 13 and acwr is not None and acwr > 1.5 and ctl < LOW_CTL_THRESHOLD:
            st_code, st_zh = "Building", "建量適應中"
            st_advice = "慢性負荷 CTL 尚在累積期，單次課表易拉高 ACWR；避免連續高強度即可。"
            st_low_ctl_note = f"CTL {ctl:.1f} < {LOW_CTL_THRESHOLD:.0f}，ACWR {acwr:.2f} 屬初期波動"
        else:
            st_code, st_zh, st_advice = ts.classify_training_status(
                day_index=i, ctl=ctl, tsb=tsb, acwr=acwr, vo2_trend=vo2_trend, hrv_status=hrv_status,
            )

        statuses.append(CoachStatus(
            date=r.date, training_load=round(r.training_load, 1),
            low_aerobic_load=round(r.low_aerobic_load, 1), high_aerobic_load=round(r.high_aerobic_load, 1),
            anaerobic_load=round(r.anaerobic_load, 1),
            atl=round(atl, 1), ctl=round(ctl, 1), tsb=round(tsb, 1),
            acwr=round(acwr, 2) if acwr is not None else None,
            vo2max_latest=round(last_vo2, 1) if last_vo2 is not None else None,
            vo2max_change_28d=vo2_chg, vo2max_trend=vo2_trend, vo2max_note=vo2_note,
            hrv_daily=round(r.hrv, 1) if r.hrv is not None else None, hrv_7d=hrv_7d,
            hrv_base_mean=round(hrv_mean, 1) if hrv_mean is not None else None,
            hrv_base_low=hrv_base_low, hrv_base_high=hrv_base_high, hrv_status=hrv_status,
            low_pct_28d=low_pct, high_pct_28d=high_pct, anaerobic_pct_28d=ana_pct,
            focus_hint=focus_hint, status_code=st_code, status_zh=st_zh, advice=st_advice, low_ctl_note=st_low_ctl_note,
        ))

        components: list[tuple[str, float, float]] = []
        breakdown: dict[str, float] = {}
        softened_acwr = False

        if r.sleep_score is not None:
            s = rec.clamp(r.sleep_score)
            components.append(("sleep", s, 0.30)); breakdown["sleep"] = round(s, 1)
        if hrv_7d is not None and hrv_mean is not None and hrv_std is not None:
            s = rec.z_to_score((hrv_7d - hrv_mean) / hrv_std)
            components.append(("hrv_7d", s, 0.25)); breakdown["hrv_7d"] = round(s, 1)
        if acwr is not None:
            s, softened_acwr = acwr_to_score_calibrated(acwr, ctl)
            components.append(("load_acwr", s, 0.20)); breakdown["load_acwr"] = round(s, 1)
        if sleep_3d is not None:
            s = rec.clamp(sleep_3d)
            components.append(("sleep_3d", s, 0.10)); breakdown["sleep_3d"] = round(s, 1)
        if r.rhr is not None and rhr_mean is not None and rhr_std is not None:
            s = rec.z_to_score(-(r.rhr - rhr_mean) / rhr_std)
            components.append(("rhr_stress", s, 0.10)); breakdown["rhr_stress"] = round(s, 1)
        if vo2_14d_slope is not None:
            s = rec.clamp(75.0 + vo2_14d_slope * 20.0)
            components.append(("vo2max_trend", s, 0.05)); breakdown["vo2max_trend"] = round(s, 1)

        total_w = sum(w for _, _, w in components)
        if total_w < 0.40:
            raw_score = None; weights_used: dict[str, float] = {}; confidence = "LOW"
        else:
            raw_score = round(sum(s * w for _, s, w in components) / total_w, 1)
            weights_used = {name: round(w / total_w * 100.0, 1) for name, _, w in components}
            confidence = "HIGH" if total_w >= 0.85 else ("MEDIUM" if total_w >= 0.60 else "LOW")

        hrv_night_z = (r.hrv - hrv_mean) / hrv_std if (r.hrv is not None and hrv_mean is not None and hrv_std is not None) else None
        rhr_delta = (r.rhr - rhr_mean) if (r.rhr is not None and rhr_mean is not None) else None

        warning_flags = (1 if (rhr_delta is not None and rhr_delta >= 3.0) else 0) + (1 if (hrv_night_z is not None and hrv_night_z <= -1.0) else 0) + (1 if (r.sleep_score is not None and r.sleep_score < 68.0) else 0)
        warning_today = hrv_night_z is not None and hrv_night_z <= -1.0 and warning_flags >= 2
        consecutive_warning = (consecutive_warning + 1) if warning_today else 0
        illness_alert = consecutive_warning >= 2

        reasons: list[str] = []
        low_ctl_rec_note = ""
        if hrv_night_z is not None and hrv_night_z <= -2.0:
            reasons.append(f"昨晚 HRV {r.hrv:.1f} ms 顯著低於基準 ({hrv_night_z:.1f} SD)")
        if acwr is not None and acwr > 1.5:
            if ctl >= LOW_CTL_THRESHOLD:
                reasons.append(f"ACWR 達 {acwr:.2f} (> 1.5)")
            else:
                low_ctl_rec_note = f"CTL {ctl:.1f} < {LOW_CTL_THRESHOLD:.0f}，ACWR {acwr:.2f} 已採柔性計分"
        elif softened_acwr and acwr is not None:
            low_ctl_rec_note = f"CTL {ctl:.1f} 偏低，ACWR {acwr:.2f} 採柔性計分"
        if illness_alert:
            reasons.append("連續 2 天 HRV 偏低且伴隨 RHR 升高／睡眠不足")

        hard_override = len(reasons) > 0
        alert_reason = "；".join(reasons)
        if raw_score is not None:
            final_score = round(min(raw_score, 39.0), 1) if illness_alert else (round(min(raw_score, 49.0), 1) if hard_override else raw_score)
            level_code, level_zh = rec.classify_level(final_score)
        else:
            final_score = None; level_code, level_zh = "Calibrating", "校準中"

        advice = rec.build_advice(
            level_code=level_code, hard_override=hard_override, illness_alert=illness_alert,
            acwr=acwr if ctl >= LOW_CTL_THRESHOLD else None, sleep_score=r.sleep_score,
            hrv_daily=r.hrv, hrv_base_low=hrv_base_low,
        )

        recoveries.append(CoachRecovery(
            date=r.date, training_load=round(r.training_load, 1),
            atl=round(atl, 1), ctl=round(ctl, 1), tsb=round(tsb, 1),
            acwr=round(acwr, 2) if acwr is not None else None,
            sleep_score=r.sleep_score, sleep_3d_avg=sleep_3d,
            hrv_daily=round(r.hrv, 1) if r.hrv is not None else None, hrv_7d=hrv_7d,
            hrv_base_mean=round(hrv_mean, 1) if hrv_mean is not None else None,
            hrv_base_low=hrv_base_low, hrv_base_high=hrv_base_high,
            rhr_daily=r.rhr,
            rhr_base_mean=round(rhr_mean, 1) if rhr_mean is not None else None,
            rhr_base_low=rhr_base_low, rhr_base_high=rhr_base_high,
            vo2max_latest=round(last_vo2, 1) if last_vo2 is not None else None,
            vo2max_change=vo2_chg, vo2max_trend=vo2_trend, vo2max_note=vo2_note,
            recovery_score=final_score, raw_score=raw_score, level_code=level_code, level_zh=level_zh,
            confidence=confidence, hard_override=hard_override, illness_alert=illness_alert,
            alert_reason=alert_reason, low_ctl_note=low_ctl_rec_note,
            breakdown=breakdown, weights_used=weights_used, advice=advice,
        ))

    return statuses, recoveries


def load_meta_cache() -> dict[str, dict[str, Any]]:
    if not ar.META_CACHE_PATH.exists():
        return {}
    try:
        return json.loads(ar.META_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def run_cached_analyses(
    meta_map: dict[str, dict[str, Any]],
    min_km: float, min_min: float, ignore_name: str, use_weather: bool,
) -> tuple[Optional[ar.RunAnalysis], dict[str, Any], list[ar.RunAnalysis], list[ar.RunAnalysis]]:
    ignore_keywords = [k.strip().lower() for k in ignore_name.split(",") if k.strip()]
    weather_cache = ar.load_weather_cache()
    analyses: list[ar.RunAnalysis] = []

    run_metas = [m for m in meta_map.values() if (ar.CACHE_DIR / f"{m.get('activityId')}.zip").exists()]
    run_metas.sort(key=lambda x: str(x.get("startTimeLocal") or ""))

    for m in run_metas:
        aid = str(m["activityId"])
        fit_path = ar.CACHE_DIR / f"{aid}.zip"
        try:
            a = ar.build_run_analysis(
                m, fit_path, weather_cache, use_weather=use_weather,
                min_km=min_km, min_min=min_min, ignore_keywords=ignore_keywords,
            )
            analyses.append(a)
        except Exception as exc:
            print(f"  [略過 .FIT] {str(m.get('startTimeLocal', ''))[:10]} {m.get('activityName', aid)}：{exc}")

    if use_weather:
        ar.save_weather_cache(weather_cache)
    if not analyses:
        return None, {"scope": "尚無可解析的跑步 .FIT 檔", "count": 0}, [], []

    analyses.sort(key=lambda r: r.start_time_local)
    ar.save_history_csv(analyses, Path("runs_history.csv"))

    main_runs = [r for r in analyses if not r.exclude_reason]
    excluded_runs = [r for r in analyses if r.exclude_reason]
    if not main_runs:
        main_runs = analyses; excluded_runs = []

    latest = main_runs[-1]
    cmp_info = ar.compare_with_history(latest, main_runs)
    ar.evaluate_quality(latest, cmp_info)
    return latest, cmp_info, main_runs, excluded_runs


# ---------------------------------------------------------------------------
# 3. 終端機摘要輸出
# ---------------------------------------------------------------------------

def print_daily_brief(
    sync_info: dict[str, Any],
    profile: am.UserProfile,
    profile_saved: bool,
    st: CoachStatus,
    rc: CoachRecovery,
    econ_summary: dict[str, Any],
    run_idx: dict[str, Any],
    race_pred: dict[str, Any],
    period_stats: dict[str, Any],
) -> None:
    score_str = f"{rc.recovery_score:.1f}" if rc.recovery_score is not None else "校準中"
    vo2_info = am.classify_vo2_garmin(st.vo2max_latest, profile.sex, profile.age)
    p_tag = "" if profile_saved else "（預設值，可執行 --setup-profile 設定）"

    print("=" * 76)
    print(f" RunMetrics Telemetry Summary | {rc.date} | {sync_info['label_zh']}")
    print(f" 跑者：{('男' if profile.sex=='M' else '女')} {profile.age}歲 · {profile.height_cm:.0f}cm · {profile.weight_kg:.1f}kg · MaxHR {profile.max_hr} {p_tag}")
    print("=" * 76)
    print(f" 恢復評分：{score_str}（{rc.level_zh}） | 訓練狀態：{st.status_zh} | CTL {st.ctl:.1f} · ATL {st.atl:.1f} · ACWR {st.acwr or 'N/A'}")
    print(
        f" VO2 Max：{st.vo2max_latest or 'N/A'}（{vo2_info['tier_zh']}"
        + (f"，前 {vo2_info['top_pct']:.0f}%" if vo2_info["top_pct"] is not None else "")
        + f"） | HRV 7日均：{rc.hrv_7d or 'N/A'} ms | RHR：{rc.rhr_daily or 'N/A'} bpm"
    )
    print("-" * 76)
    dims = run_idx["dimensions"]
    print(f" 跑力指數：{run_idx['index']:.1f}（{run_idx['level_zh']}｜{run_idx['age_rank_zh']}｜閾值 {run_idx['threshold_pace']}/km）")
    print(
        f"   基礎 {dims['base']['score']:.1f} | 耐力 {dims['endurance']['score']:.1f} | "
        f"速度 {dims['speed']['score']:.1f} | 衝刺 {dims['sprint']['score']:.1f}"
    )
    e_lat = econ_summary.get("latest")
    if e_lat:
        print(
            f" 跑步經濟性（≥1km 跑段）：{e_lat['est_re_ml_kg_km']} ml/kg/km（{e_lat['re_tier_zh']} · 跑者前 {e_lat['top_pct']:.0f}% · 評分 {e_lat['economy_score']:.1f}）"
        )
    print("-" * 76)
    ytd = period_stats["ytd"]
    c28, p28 = period_stats["cur_28d"], period_stats["prev_28d"]
    print(f" {period_stats['year']} 全年：{ytd['distance_km']:.1f} km · {ytd['duration_zh']} · {ytd['run_count']} 次")
    print(f" 近 28 天 vs 前 28 天：{c28['distance_km']:.1f} vs {p28['distance_km']:.1f} km | EF {c28['avg_ef'] or 'N/A'} vs {p28['avg_ef'] or 'N/A'}")
    print("-" * 76)
    print(f" 成績預測 vs PB（VDOT {race_pred['vdot_anchor']} · {race_pred['runner_type_zh']}）：")
    for row in race_pred["rows"]:
        print(f"   {row['label_zh']:<6} | 預測 {row['pred_str']:>8} ({row['pred_pace']}/km) | PB {row['pb_str']:>8} | {row['pb_status_zh']}")
    print("=" * 76)


# ---------------------------------------------------------------------------
# 4. Apple 風格 Plotly 圖表（全部支援中／英動態切換）
# ---------------------------------------------------------------------------

def _apple_layout_base() -> dict[str, Any]:
    return dict(
        autosize=True,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(family=APPLE_FONT, color="#1D1D1F", size=12),
        legend=dict(orientation="h", yanchor="top", y=-0.07, xanchor="center", x=0.5, font=dict(size=11.5, color="#6E6E73")),
    )


def _style_axes(fig: Any) -> None:
    fig.update_xaxes(showgrid=False, linecolor="#E5E5EA", tickfont=dict(color="#86868B", size=11))
    fig.update_yaxes(gridcolor="#F0F0F5", zerolinecolor="#E5E5EA", tickfont=dict(color="#86868B", size=11), title_font=dict(color="#86868B", size=11.5))


def build_plotly_div_running_index_radar(run_idx: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    import plotly.graph_objects as go
    dims = run_idx["dimensions"]
    theta_zh = [dims["base"]["name_zh"], dims["endurance"]["name_zh"], dims["speed"]["name_zh"], dims["sprint"]["name_zh"], dims["base"]["name_zh"]]
    theta_en = [dims["base"]["name_en"], dims["endurance"]["name_en"], dims["speed"]["name_en"], dims["sprint"]["name_en"], dims["base"]["name_en"]]
    vals = [dims["base"]["score"], dims["endurance"]["score"], dims["speed"]["score"], dims["sprint"]["score"]]

    fig = go.Figure()
    fig.add_trace(go.Scatterpolar(
        r=vals + [vals[0]], theta=theta_zh, fill="toself",
        fillcolor="rgba(0,122,255,0.16)", line=dict(color="#007AFF", width=2.4),
        marker=dict(size=5, color="#007AFF"), name="跑力指數",
        hovertemplate="%{theta}: <b>%{r:.1f}</b><extra></extra>",
    ))
    fig.update_layout(
        polar=dict(
            bgcolor="rgba(0,0,0,0)",
            radialaxis=dict(visible=True, range=[40, 100], tickvals=[50, 70, 90], gridcolor="#E5E5EA", linecolor="rgba(0,0,0,0)", tickfont=dict(size=10, color="#AEAEB2")),
            angularaxis=dict(gridcolor="#E5E5EA", linecolor="#E5E5EA", tickfont=dict(size=11.5, color="#3A3A3C")),
        ),
        showlegend=False, height=255, autosize=True,
        paper_bgcolor="rgba(0,0,0,0)", font=dict(family=APPLE_FONT),
        margin=dict(t=18, b=18, l=42, r=42),
    )
    html_div = fig.to_html(full_html=False, include_plotlyjs=False, div_id="chart-run-index", config={"responsive": True, "displayModeBar": False})
    i18n = {
        "id": "chart-run-index",
        "traces_zh": ["跑力指數"], "traces_en": ["Running Index"],
        "theta_zh": theta_zh, "theta_en": theta_en,
        "annotations_zh": [], "annotations_en": [], "layout_zh": {}, "layout_en": {},
    }
    return html_div, i18n


def build_plotly_div_economy(econ_summary: dict[str, Any]) -> tuple[str, Optional[dict[str, Any]]]:
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    hist = econ_summary.get("history") or []
    if not hist:
        return '<p class="muted" data-zh="尚無連續 1 km 以上跑段可計算跑步經濟性。" data-en="No continuous ≥1 km segment available yet.">尚無連續 1 km 以上跑段可計算跑步經濟性。</p>', None

    xs = [f"{h['date']}<br>{h['segment_distance_m']/1000:.1f} km" for h in hist]
    re_vals = [float(h["est_re_ml_kg_km"]) for h in hist if h.get("est_re_ml_kg_km") is not None]
    y_lo = max(0.0, min(re_vals) - 18.0) if re_vals else 160.0
    y_hi = max(re_vals) + 12.0 if re_vals else 240.0

    fig = make_subplots(specs=[[{"secondary_y": True}]])
    fig.add_trace(go.Bar(
        x=xs,
        y=[h["est_re_ml_kg_km"] for h in hist],
        name="估計耗氧 (ml/kg/km)",
        marker_color=[h["re_color"] for h in hist],
        marker_line_width=0,
        opacity=0.90,
        text=[f"{float(h['est_re_ml_kg_km']):.1f}" if h.get("est_re_ml_kg_km") is not None else "" for h in hist],
        textposition="outside",
        textfont=dict(size=11, color="#1D1D1F"),
        hovertemplate="%{x}<br><b>%{y:.1f}</b> ml/kg/km<extra></extra>",
    ), secondary_y=False)
    fig.add_trace(go.Scatter(
        x=xs,
        y=[h["economy_score"] for h in hist],
        mode="lines+markers",
        name="經濟性評分 (參考)",
        line=dict(color="#1D1D1F", width=1.9, dash="dot"),
        marker=dict(size=6, color="#FFFFFF", line=dict(color="#1D1D1F", width=1.8)),
        hovertemplate="%{x}<br>評分: <b>%{y:.1f}</b><extra></extra>",
    ), secondary_y=True)

    _style_axes(fig)
    fig.update_yaxes(title_text="ml/kg/km (越低越省)", range=[y_lo, y_hi], secondary_y=False)
    fig.update_yaxes(title_text="經濟性評分", range=[0, 114], showgrid=False, secondary_y=True)
    fig.update_layout(**_apple_layout_base(), height=330, margin=dict(t=16, b=58, l=56, r=52))
    html_div = fig.to_html(full_html=False, include_plotlyjs=False, div_id="chart-economy", config={"responsive": True, "displayModeBar": False})
    i18n = {
        "id": "chart-economy",
        "traces_zh": ["估計耗氧 (ml/kg/km)", "經濟性評分 (參考)"],
        "traces_en": ["Est. O2 Cost (ml/kg/km)", "Economy Score (Ref)"],
        "annotations_zh": [], "annotations_en": [],
        "layout_zh": {"yaxis.title.text": "ml/kg/km (越低越省)", "yaxis2.title.text": "經濟性評分"},
        "layout_en": {"yaxis.title.text": "ml/kg/km (Lower = Better)", "yaxis2.title.text": "Economy Score"},
    }
    return html_div, i18n


def build_plotly_div_recovery(recoveries: list[CoachRecovery]) -> tuple[str, dict[str, Any]]:
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    visible = [r for r in recoveries if r.recovery_score is not None or r.hrv_daily is not None or r.rhr_daily is not None] or recoveries
    dates = [r.date for r in visible]
    colors = ["#D1D1D6" if r.recovery_score is None else ("#34C759" if r.recovery_score >= 80 else ("#007AFF" if r.recovery_score >= 60 else ("#FF9500" if r.recovery_score >= 40 else "#FF3B30"))) for r in visible]

    t_zh: list[str] = []
    t_en: list[str] = []

    fig = make_subplots(
        rows=3, cols=1, shared_xaxes=True, vertical_spacing=0.09, row_heights=[0.40, 0.30, 0.30],
        subplot_titles=("每日恢復評分與睡眠品質", "夜間 HRV 與個人基準帶 (±1 SD)", "靜息心率 RHR 與基準帶"),
    )
    fig.add_trace(go.Bar(x=dates, y=[r.recovery_score for r in visible], name="恢復評分", marker_color=colors, opacity=0.9), row=1, col=1)
    t_zh.append("恢復評分"); t_en.append("Recovery Score")
    fig.add_trace(go.Scatter(x=dates, y=[r.sleep_score for r in visible], mode="lines+markers", name="睡眠分數", line=dict(color="#1D1D1F", width=2), marker=dict(size=4)), row=1, col=1)
    t_zh.append("睡眠分數"); t_en.append("Sleep Score")

    alerts = [r for r in visible if r.hard_override and r.recovery_score is not None]
    if alerts:
        fig.add_trace(go.Scatter(
            x=[r.date for r in alerts], y=[min(100.0, (r.recovery_score or 0.0) + 7.0) for r in alerts],
            mode="markers", name="生理警示", marker=dict(color="#FF3B30", symbol="triangle-down", size=10),
        ), row=1, col=1)
        t_zh.append("生理警示"); t_en.append("Physiological Alert")

    hrv_band = [(r.date, r.hrv_base_low, r.hrv_base_high) for r in visible if r.hrv_base_low is not None and r.hrv_base_high is not None]
    if hrv_band:
        bx = [p[0] for p in hrv_band]
        fig.add_trace(go.Scatter(x=bx + bx[::-1], y=[p[2] for p in hrv_band] + [p[1] for p in hrv_band][::-1], fill="toself", fillcolor="rgba(52,199,89,0.12)", line=dict(width=0), name="HRV 基準帶", hoverinfo="skip"), row=2, col=1)
        t_zh.append("HRV 基準帶"); t_en.append("HRV Baseline")
    fig.add_trace(go.Scatter(x=dates, y=[r.hrv_daily for r in visible], mode="markers", name="每日 HRV", marker=dict(color="#8E8E93", size=5, opacity=0.7)), row=2, col=1)
    t_zh.append("每日 HRV"); t_en.append("Daily HRV")
    fig.add_trace(go.Scatter(x=dates, y=[r.hrv_7d for r in visible], mode="lines", name="HRV 7日均", line=dict(color="#30B0C7", width=2.4)), row=2, col=1)
    t_zh.append("HRV 7日均"); t_en.append("HRV 7d Avg")

    rhr_band = [(r.date, r.rhr_base_low, r.rhr_base_high) for r in visible if r.rhr_base_low is not None and r.rhr_base_high is not None]
    if rhr_band:
        rx = [p[0] for p in rhr_band]
        fig.add_trace(go.Scatter(x=rx + rx[::-1], y=[p[2] for p in rhr_band] + [p[1] for p in rhr_band][::-1], fill="toself", fillcolor="rgba(142,142,147,0.14)", line=dict(width=0), name="RHR 基準帶", hoverinfo="skip"), row=3, col=1)
        t_zh.append("RHR 基準帶"); t_en.append("RHR Baseline")
    fig.add_trace(go.Scatter(x=dates, y=[r.rhr_daily for r in visible], mode="lines+markers", name="靜息心率 RHR", line=dict(color="#FF3B30", width=2.2), marker=dict(size=4.5)), row=3, col=1)
    t_zh.append("靜息心率 RHR"); t_en.append("Resting HR")

    _style_axes(fig)
    fig.update_yaxes(title_text="分數", range=[0, 108], row=1, col=1)
    fig.update_yaxes(title_text="ms", row=2, col=1)
    fig.update_yaxes(title_text="bpm", row=3, col=1)
    fig.update_annotations(font=dict(size=12.5, color="#3A3A3C"))
    fig.update_layout(**_apple_layout_base(), height=690, hovermode="x unified", margin=dict(t=34, b=60, l=50, r=24))
    html_div = fig.to_html(full_html=False, include_plotlyjs=False, div_id="chart-recovery", config={"responsive": True, "displayModeBar": False})
    i18n = {
        "id": "chart-recovery",
        "traces_zh": t_zh, "traces_en": t_en,
        "annotations_zh": ["每日恢復評分與睡眠品質", "夜間 HRV 與個人基準帶 (±1 SD)", "靜息心率 RHR 與基準帶"],
        "annotations_en": ["Daily Recovery & Sleep Score", "Overnight HRV & Personal Baseline (±1 SD)", "Resting Heart Rate & Baseline"],
        "layout_zh": {"yaxis.title.text": "分數"},
        "layout_en": {"yaxis.title.text": "Score"},
    }
    return html_div, i18n


def build_plotly_div_status(statuses: list[CoachStatus]) -> tuple[str, dict[str, Any]]:
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    dates = [s.date for s in statuses]
    fig = make_subplots(
        rows=3, cols=1, shared_xaxes=True, vertical_spacing=0.09, row_heights=[0.38, 0.32, 0.30],
        specs=[[{"secondary_y": True}], [{"secondary_y": True}], [{"secondary_y": False}]],
        subplot_titles=("體能 CTL (42d) · 疲勞 ATL (7d) · 狀態 TSB", "急慢性負荷比 ACWR vs VO2 Max", "每日訓練負荷拆解 (TRIMP)"),
    )
    fig.add_trace(go.Bar(x=dates, y=[s.tsb for s in statuses], name="狀態 TSB", marker_color=["rgba(52,199,89,0.35)" if s.tsb >= 0 else "rgba(255,59,48,0.28)" for s in statuses]), row=1, col=1, secondary_y=True)
    fig.add_trace(go.Scatter(x=dates, y=[s.ctl for s in statuses], mode="lines", name="體能 CTL (42d)", line=dict(color="#007AFF", width=2.4)), row=1, col=1, secondary_y=False)
    fig.add_trace(go.Scatter(x=dates, y=[s.atl for s in statuses], mode="lines", name="疲勞 ATL (7d)", line=dict(color="#FF9500", width=2.1)), row=1, col=1, secondary_y=False)

    fig.add_trace(go.Scatter(x=dates + dates[::-1], y=[1.3]*len(dates) + [0.8]*len(dates), fill="toself", fillcolor="rgba(52,199,89,0.10)", line=dict(width=0), name="安全區 (0.8–1.3)", hoverinfo="skip"), row=2, col=1, secondary_y=False)
    fig.add_trace(go.Scatter(x=dates, y=[1.5]*len(dates), mode="lines", name="警戒線 (1.5)", line=dict(color="#FF3B30", width=1.1, dash="dot"), hoverinfo="skip"), row=2, col=1, secondary_y=False)
    fig.add_trace(go.Scatter(x=dates, y=[s.acwr for s in statuses], mode="lines", name="ACWR", line=dict(color="#34C759", width=2.2)), row=2, col=1, secondary_y=False)
    fig.add_trace(go.Scatter(x=dates, y=[s.vo2max_latest for s in statuses], mode="lines+markers", name="VO2 Max", connectgaps=True, line=dict(color="#AF52DE", width=2.1), marker=dict(size=4)), row=2, col=1, secondary_y=True)

    fig.add_trace(go.Bar(x=dates, y=[s.low_aerobic_load for s in statuses], name="低強度有氧", marker_color="#5AC8FA"), row=3, col=1)
    fig.add_trace(go.Bar(x=dates, y=[s.high_aerobic_load for s in statuses], name="高強度有氧", marker_color="#FF9500"), row=3, col=1)
    fig.add_trace(go.Bar(x=dates, y=[s.anaerobic_load for s in statuses], name="無氧負荷", marker_color="#FF3B30"), row=3, col=1)

    _style_axes(fig)
    fig.update_yaxes(showgrid=False, secondary_y=True)
    fig.update_annotations(font=dict(size=12.5, color="#3A3A3C"))
    fig.update_layout(**_apple_layout_base(), barmode="stack", height=710, hovermode="x unified", margin=dict(t=34, b=60, l=50, r=50))
    html_div = fig.to_html(full_html=False, include_plotlyjs=False, div_id="chart-status", config={"responsive": True, "displayModeBar": False})
    i18n = {
        "id": "chart-status",
        "traces_zh": ["狀態 TSB", "體能 CTL (42d)", "疲勞 ATL (7d)", "安全區 (0.8–1.3)", "警戒線 (1.5)", "ACWR", "VO2 Max", "低強度有氧", "高強度有氧", "無氧負荷"],
        "traces_en": ["Form (TSB)", "Fitness (CTL)", "Fatigue (ATL)", "Optimal (0.8–1.3)", "Caution (1.5)", "ACWR", "VO2 Max", "Low Aerobic", "High Aerobic", "Anaerobic"],
        "annotations_zh": ["體能 CTL (42d) · 疲勞 ATL (7d) · 狀態 TSB", "急慢性負荷比 ACWR vs VO2 Max", "每日訓練負荷拆解 (TRIMP)"],
        "annotations_en": ["Fitness (CTL) · Fatigue (ATL) · Form (TSB)", "Acute:Chronic Ratio (ACWR) vs VO2 Max", "Daily Training Load Breakdown (TRIMP)"],
        "layout_zh": {}, "layout_en": {},
    }
    return html_div, i18n


def build_plotly_div_runs(latest: ar.RunAnalysis, main_runs: list[ar.RunAnalysis]) -> tuple[str, dict[str, Any]]:
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    t_zh: list[str] = []
    t_en: list[str] = []

    fig = make_subplots(
        rows=3, cols=1, vertical_spacing=0.11, row_heights=[0.34, 0.33, 0.33],
        specs=[[{"secondary_y": True}], [{"secondary_y": False}], [{"secondary_y": True}]],
        subplot_titles=(f"分段配速 vs 心率 · {latest.name}", "天氣修正有氧效率 (EF) 趨勢", "每公里心跳成本 vs 距離"),
    )
    valid_splits = [s for s in latest.splits if s.avg_speed_ms > 0.3]
    if valid_splits:
        fig.add_trace(go.Bar(x=[s.label for s in valid_splits], y=[round((1000.0 / s.avg_speed_ms) / 60.0, 2) for s in valid_splits], name="配速 (min/km)", text=[s.avg_pace_str for s in valid_splits], textposition="outside", marker_color="#007AFF", opacity=0.88), row=1, col=1, secondary_y=False)
        t_zh.append("配速 (min/km)"); t_en.append("Pace (min/km)")
        fig.add_trace(go.Scatter(x=[s.label for s in valid_splits], y=[s.avg_hr for s in valid_splits], mode="lines+markers", name="平均心率", line=dict(color="#FF3B30", width=2.2)), row=1, col=1, secondary_y=True)
        t_zh.append("平均心率"); t_en.append("Avg HR")

    color_map = {"easy": "#34C759", "recovery": "#30B0C7", "long": "#007AFF", "tempo": "#FF9500", "interval": "#FF3B30", "race": "#AF52DE"}
    for wt, zh in ar.WORKOUT_ZH.items():
        grp = [r for r in main_runs if r.workout_type == wt and r.weather_adj_ef is not None]
        if grp:
            fig.add_trace(go.Scatter(x=[r.date for r in grp], y=[r.weather_adj_ef for r in grp], mode="markers+lines", name=zh, marker=dict(size=8, color=color_map.get(wt, "#8E8E93")), line=dict(width=1.3, dash="dot")), row=2, col=1)
            t_zh.append(zh); t_en.append(WORKOUT_EN.get(wt, wt))
    if latest.weather_adj_ef is not None:
        fig.add_trace(go.Scatter(x=[latest.date], y=[latest.weather_adj_ef], mode="markers", name="最新訓練", marker=dict(size=13, symbol="star", color="#FFCC00", line=dict(color="#1D1D1F", width=1.4))), row=2, col=1)
        t_zh.append("最新訓練"); t_en.append("Latest Run")

    fig.add_trace(go.Bar(x=[r.date for r in main_runs], y=[r.beats_per_km for r in main_runs], name="心跳 / km", marker_color=["#FF9500" if r.activity_id == latest.activity_id else "#D1D1D6" for r in main_runs], text=[f"{r.beats_per_km:.0f}" if r.beats_per_km else "" for r in main_runs], textposition="outside"), row=3, col=1, secondary_y=False)
    t_zh.append("心跳 / km"); t_en.append("Beats / km")
    fig.add_trace(go.Scatter(x=[r.date for r in main_runs], y=[r.distance_km for r in main_runs], mode="lines+markers", name="距離 (km)", line=dict(color="#1D1D1F", width=2.0)), row=3, col=1, secondary_y=True)
    t_zh.append("距離 (km)"); t_en.append("Distance (km)")

    _style_axes(fig)
    fig.update_yaxes(showgrid=False, secondary_y=True)
    fig.update_annotations(font=dict(size=12.5, color="#3A3A3C"))
    fig.update_layout(**_apple_layout_base(), height=740, margin=dict(t=34, b=62, l=50, r=50))
    html_div = fig.to_html(full_html=False, include_plotlyjs=False, div_id="chart-runs", config={"responsive": True, "displayModeBar": False})
    i18n = {
        "id": "chart-runs",
        "traces_zh": t_zh, "traces_en": t_en,
        "annotations_zh": [f"分段配速 vs 心率 · {latest.name}", "天氣修正有氧效率 (EF) 趨勢", "每公里心跳成本 vs 距離"],
        "annotations_en": [f"Split Pace vs Heart Rate · {latest.name}", "Weather-Adjusted Efficiency Factor (EF)", "Cardiac Cost (Beats/km) vs Distance"],
        "layout_zh": {}, "layout_en": {},
    }
    return html_div, i18n


# ---------------------------------------------------------------------------
# 5. Apple 商業軟體風格雙語 HTML 儀表板
# ---------------------------------------------------------------------------

def esc(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def bi(zh: Any, en: Any, tag: str = "span", cls: str = "", style: str = "") -> str:
    c_attr = f' class="{cls}"' if cls else ""
    s_attr = f' style="{style}"' if style else ""
    return f'<{tag}{c_attr}{s_attr} data-zh="{esc(zh)}" data-en="{esc(en)}">{esc(zh)}</{tag}>'


def _rm_build_extra_json(ns: dict) -> str:
    """Safely collect extra dashboard metrics, save daily trend snapshot, return HTML-safe JSON."""
    import datetime as _dt
    import json as _json
    import math as _math
    import re as _re
    from pathlib import Path as _Path

    def _num(v):
        if isinstance(v, bool) or v is None:
            return None
        try:
            if isinstance(v, str):
                s = v.strip().replace(",", "")
                if not s:
                    return None
                f = float(s)
            else:
                f = float(v)
            return f if _math.isfinite(f) else None
        except Exception:
            return None

    def _date(v):
        if v is None:
            return None
        if isinstance(v, _dt.datetime):
            return v.strftime("%Y-%m-%d")
        if isinstance(v, _dt.date):
            return v.strftime("%Y-%m-%d")
        m = _re.search(r"([0-9]{4}-[0-9]{2}-[0-9]{2})", str(v))
        return m.group(1) if m else None

    def _get(obj, keys):
        if obj is None:
            return None
        if isinstance(obj, dict):
            for k in keys:
                if k in obj and obj[k] is not None:
                    return obj[k]
        else:
            for k in keys:
                val = getattr(obj, k, None)
                if val is not None:
                    return val
        return None

    def _pace_to_sec(v):
        if v is None:
            return None
        n = _num(v)
        if n is not None and 150 <= n <= 900:
            return n
        s = str(v)
        m = _re.search(r"([0-9]{1,2}):([0-9]{2})", s)
        if m:
            sec = int(m.group(1)) * 60 + int(m.group(2))
            if 150 <= sec <= 900:
                return float(sec)
        return None

    def _vo2_v(v_m_per_min):
        return -4.60 + 0.182258 * v_m_per_min + 0.000104 * v_m_per_min * v_m_per_min

    def _pct_t(t_min):
        return 0.8 + 0.1894393 * _math.exp(-0.012778 * t_min) + 0.2989558 * _math.exp(-0.1932605 * t_min)

    def _solve_time_s(vdot, dist_m):
        if vdot is None or vdot < 20 or vdot > 95:
            return None
        lo, hi = 0.5, 600.0
        for _ in range(52):
            mid = 0.5 * (lo + hi)
            est = _vo2_v(dist_m / mid) / _pct_t(mid)
            if est > vdot:
                lo = mid
            else:
                hi = mid
        return round(0.5 * (lo + hi) * 60.0, 1)

    def _classify_zone(rtype_str, avg_hr, max_hr):
        low = str(rtype_str or "").lower()
        if any(w in low for w in ("間歇", "衝刺", "無氧", "interval", "sprint", "vo2", "rep", "repeat")):
            return "anaerobic"
        if any(w in low for w in ("節奏", "閾值", "比賽", "tempo", "threshold", "race", "marathon", "乳酸", "progressive")):
            return "high"
        if avg_hr and max_hr and max_hr > 120:
            ratio = avg_hr / max_hr
            if ratio >= 0.90:
                return "anaerobic"
            if ratio >= 0.79:
                return "high"
        return "low"

    try:
        skip_names = {"html", "tpl", "template", "replacements", "css", "js", "plotly_js", "fig", "src"}
        safe_objs = []
        for k, v in ns.items():
            if k.startswith("_") or k in skip_names or v is None:
                continue
            if isinstance(v, (str, bytes, int, float, bool)):
                continue
            safe_objs.append((k, v))

        # 1. Extract profile max_hr / rhr / age
        max_hr = None
        rhr_val = None
        age_val = None
        for _, obj in safe_objs:
            if isinstance(obj, (list, tuple)):
                continue
            if max_hr is None:
                mh = _num(_get(obj, ("max_hr", "hr_max", "max_heart_rate")))
                if mh and 130 <= mh <= 230:
                    max_hr = mh
            if rhr_val is None:
                rh = _num(_get(obj, ("rhr", "resting_hr", "resting_heart_rate")))
                if rh and 30 <= rh <= 100:
                    rhr_val = rh
            if age_val is None:
                ag = _num(_get(obj, ("age", "user_age")))
                if ag and 10 <= ag <= 100:
                    age_val = int(ag)
        if max_hr is None:
            max_hr = round(208.0 - 0.7 * age_val, 1) if age_val else 198.0

        # 2. Extract VO2 Max / Run Index / Economy Summary
        vo2_curr = None
        run_idx_val = None
        th_pace_s = None
        econ_sum = ns.get("econ_summary") if isinstance(ns.get("econ_summary"), dict) else {}
        econ_hist_raw = econ_sum.get("history") or []
        econ_lat = econ_sum.get("latest") if isinstance(econ_sum.get("latest"), dict) else (econ_hist_raw[-1] if econ_hist_raw else {})
        re_curr = _num(econ_lat.get("est_re_ml_kg_km")) if econ_lat else None
        escore_curr = _num(econ_lat.get("economy_score")) if econ_lat else None

        run_idx = ns.get("run_idx") if isinstance(ns.get("run_idx"), dict) else None
        if run_idx:
            run_idx_val = _num(run_idx.get("index"))
            th_pace_s = _pace_to_sec(run_idx.get("threshold_pace"))
            v_cand = _num(run_idx.get("vo2max") or run_idx.get("vo2_max"))
            if v_cand and 20 <= v_cand <= 95:
                vo2_curr = v_cand

        if vo2_curr is None:
            for _, obj in safe_objs:
                if isinstance(obj, (list, tuple)):
                    continue
                vc = _num(_get(obj, ("vo2max", "vo2_max", "latest_vo2max", "current_vo2max")))
                if vc and 20 <= vc <= 95:
                    vo2_curr = vc
                    break

        econ_history = []
        for h in econ_hist_raw:
            if not isinstance(h, dict):
                continue
            d = _date(h.get("date"))
            if not d:
                continue
            econ_history.append({
                "date": d,
                "re_ml_kg_km": round(_num(h.get("est_re_ml_kg_km")), 2) if _num(h.get("est_re_ml_kg_km")) is not None else None,
                "economy_score": round(_num(h.get("economy_score")), 1) if _num(h.get("economy_score")) is not None else None,
                "dist_m": round(_num(h.get("segment_distance_m") or 0), 0),
                "pace": str(h.get("avg_pace_str") or ""),
            })

        # 3. Extract VO2 history from recoveries (if present)
        vo2_map = {}
        recs = ns.get("recoveries")
        if isinstance(recs, (list, tuple)):
            for rc_item in recs:
                d = _date(_get(rc_item, ("date", "day")))
                if not d:
                    continue
                vc = _num(_get(rc_item, ("vo2max", "vo2_max")))
                if vc and 20 <= vc <= 95:
                    vo2_map[d] = round(vc, 1)
                    if vo2_curr is None:
                        vo2_curr = vc

        # 4. Extract runs list from locals (prefer richest valid list)
        best_runs = []
        for k, obj in safe_objs:
            if k == "recoveries" or not isinstance(obj, (list, tuple)) or not obj:
                continue
            if len(obj) > 5000:
                continue
            first = obj[0]
            if isinstance(first, (str, int, float, bool)):
                continue
            raw_dists = []
            parsed = []
            for item in obj:
                d = _date(_get(item, ("date", "start_date", "activity_date", "day", "start_time_local", "start_time")))
                if not d:
                    continue
                dm = _num(_get(item, ("distance_m", "dist_m")))
                dk = _num(_get(item, ("distance_km", "dist_km")))
                dg = _num(_get(item, ("distance",)))
                if dk is not None:
                    dist_km = dk
                elif dm is not None:
                    dist_km = dm / 1000.0
                elif dg is not None:
                    raw_dists.append(dg)
                    dist_km = dg
                else:
                    continue
                if dist_km <= 0:
                    continue
                dur_s = _num(_get(item, ("duration_s", "elapsed_s", "moving_s", "moving_time_s", "duration_sec")))
                dur_m = _num(_get(item, ("duration_min", "moving_min")))
                dur_g = _num(_get(item, ("duration",)))
                if dur_s is not None:
                    dur_min = dur_s / 60.0
                elif dur_m is not None:
                    dur_min = dur_m
                elif dur_g is not None:
                    dur_min = dur_g / 60.0 if dur_g > 200 else dur_g
                else:
                    dur_min = None
                load_v = _num(_get(item, ("training_load", "load", "activity_load", "trimp", "tss", "effort_load")))
                ahr = _num(_get(item, ("avg_hr", "average_hr", "avg_heart_rate", "mean_hr")))
                rvo2 = _num(_get(item, ("vo2max", "vo2_max")))
                rtype = _get(item, ("run_type_zh", "category_zh", "type_zh", "kind_zh", "run_type", "workout_type", "activity_type", "category")) or ""
                rname = _get(item, ("name", "activity_name", "title")) or ""
                pstr = _get(item, ("pace_str", "avg_pace_str", "avg_pace", "pace")) or ""
                parsed.append({
                    "date": d,
                    "dist_raw": dist_km,
                    "has_generic_dist": (dk is None and dm is None and dg is not None),
                    "dur_min": round(dur_min, 2) if dur_min is not None else None,
                    "load": round(load_v, 1) if load_v is not None else None,
                    "avg_hr": round(ahr, 1) if ahr is not None else None,
                    "vo2max": round(rvo2, 1) if (rvo2 and 20 <= rvo2 <= 95) else None,
                    "type": str(rtype),
                    "name": str(rname)[:60],
                    "pace": str(pstr)[:16],
                })
            if not parsed:
                continue
            generic_vals = sorted([x["dist_raw"] for x in parsed if x["has_generic_dist"]])
            generic_is_m = bool(generic_vals and generic_vals[len(generic_vals) // 2] > 100.0)
            clean = []
            seen = set()
            for x in parsed:
                dkm = x["dist_raw"] / 1000.0 if (x["has_generic_dist"] and generic_is_m) else x["dist_raw"]
                if dkm < 0.1 or dkm > 250.0:
                    continue
                sig = (x["date"], round(dkm, 2), x["name"])
                if sig in seen:
                    continue
                seen.add(sig)
                vdot_est = None
                if x["dur_min"] and x["dur_min"] >= 6.0 and dkm >= 1.5:
                    vel = (dkm * 1000.0) / x["dur_min"]
                    if 100.0 <= vel <= 420.0:
                        vo2_e = _vo2_v(vel)
                        if x["avg_hr"] and max_hr > 120:
                            hrr_pct = x["avg_hr"] / max_hr
                            if 0.65 <= hrr_pct <= 0.99:
                                pct_vo2 = max(0.55, min(1.00, (100.0 * hrr_pct - 37.0) / 64.0))
                                vd = vo2_e / pct_vo2
                                if 25.0 <= vd <= 85.0:
                                    vdot_est = round(vd, 1)
                        elif _classify_zone(x["type"], None, None) in ("high", "anaerobic"):
                            pct_vo2 = _pct_t(x["dur_min"])
                            vd = vo2_e / pct_vo2
                            if 25.0 <= vd <= 85.0:
                                vdot_est = round(vd, 1)
                if x["vo2max"] is not None:
                    vo2_map[x["date"]] = x["vo2max"]
                clean.append({
                    "date": x["date"],
                    "distance_km": round(dkm, 2),
                    "duration_min": x["dur_min"],
                    "load": x["load"],
                    "avg_hr": x["avg_hr"],
                    "vo2max": x["vo2max"],
                    "vdot_est": vdot_est,
                    "type": x["type"],
                    "name": x["name"],
                    "pace": x["pace"],
                    "zone": _classify_zone(x["type"], x["avg_hr"], max_hr),
                })
            if len(clean) > len(best_runs):
                best_runs = clean

        best_runs.sort(key=lambda r: r["date"])

        # 5. Extract 28-day Load Focus (exact locals first, then fallback estimate)
        load_focus = None

        def _probe_lf(obj):
            if obj is None or isinstance(obj, (str, bytes, int, float, bool, list, tuple)):
                return None
            lo = _num(_get(obj, ("low_pct_28d",)))
            hi = _num(_get(obj, ("high_pct_28d",)))
            an = _num(_get(obj, ("anaerobic_pct_28d",)))
            if sum(1 for x in (lo, hi, an) if x is not None) >= 2:
                vals = [lo or 0.0, hi or 0.0, an or 0.0]
                if 0 < sum(vals) <= 1.5:
                    vals = [v * 100.0 for v in vals]
                tot = sum(vals) or 1.0
                vals = [round(v * 100.0 / tot, 1) for v in vals]
                hint = _get(obj, ("focus_hint", "focus_hint_zh", "hint_zh", "hint")) or ""
                hint_en = _get(obj, ("focus_hint_en", "hint_en")) or ""
                return {
                    "source": "native",
                    "low_pct": vals[0],
                    "high_pct": vals[1],
                    "anaerobic_pct": vals[2],
                    "low_load": _num(_get(obj, ("low_load_28d", "low_aerobic_28d"))),
                    "high_load": _num(_get(obj, ("high_load_28d", "high_aerobic_28d"))),
                    "anaerobic_load": _num(_get(obj, ("anaerobic_load_28d", "anaerobic_28d"))),
                    "hint_zh": str(hint),
                    "hint_en": str(hint_en),
                }
            return None

        for _, obj in safe_objs:
            found = _probe_lf(obj)
            if found:
                load_focus = found
                break
            if isinstance(obj, dict):
                for sub in obj.values():
                    found = _probe_lf(sub)
                    if found:
                        load_focus = found
                        break
            elif hasattr(obj, "__dict__"):
                for sub in list(obj.__dict__.values())[:30]:
                    found = _probe_lf(sub)
                    if found:
                        load_focus = found
                        break
            if load_focus:
                break

        if load_focus is None and best_runs:
            print("[RunMetrics] 提示：未在 locals() 偵測到 low_pct_28d，28 天負荷焦點將由近 28 天訓練紀錄估算。")
            latest_d = _dt.date.fromisoformat(best_runs[-1]["date"])
            cutoff = latest_d - _dt.timedelta(days=27)
            buckets = {"low": 0.0, "high": 0.0, "anaerobic": 0.0}
            for r in best_runs:
                try:
                    rd = _dt.date.fromisoformat(r["date"])
                except Exception:
                    continue
                if rd < cutoff:
                    continue
                w = r["load"] if (r["load"] and r["load"] > 0) else (r["duration_min"] if r["duration_min"] else r["distance_km"] * 6.0)
                if r["zone"] == "anaerobic" and not r["load"]:
                    w *= 1.35
                elif r["zone"] == "high" and not r["load"]:
                    w *= 1.15
                buckets[r["zone"]] += float(w)
            tot_w = sum(buckets.values())
            if tot_w > 0:
                lp = round(buckets["low"] * 100.0 / tot_w, 1)
                hp = round(buckets["high"] * 100.0 / tot_w, 1)
                ap = round(max(0.0, 100.0 - lp - hp), 1)
                if lp < 40:
                    hz = "近 28 天低強度有氧佔比偏低，建議多安排輕鬆跑打穩基礎。"
                    he = "Low aerobic load is below target; add more easy base runs."
                elif ap > 22:
                    hz = "近 28 天無氧比例偏高，留意神經肌肉恢復與基礎跑量平衡。"
                    he = "Anaerobic load is high; balance with easy recovery mileage."
                elif hp > 48:
                    hz = "近 28 天高強度有氧集中，建議穿插低心率恢復跑避免累積疲勞。"
                    he = "High aerobic load dominates; mix in easy low-HR recovery runs."
                else:
                    hz = "三種強度分佈大致均衡，可按課表穩定推進。"
                    he = "28-day load distribution is reasonably balanced."
                load_focus = {
                    "source": "estimated",
                    "low_pct": lp,
                    "high_pct": hp,
                    "anaerobic_pct": ap,
                    "low_load": round(buckets["low"], 1),
                    "high_load": round(buckets["high"], 1),
                    "anaerobic_load": round(buckets["anaerobic"], 1),
                    "hint_zh": hz,
                    "hint_en": he,
                }

        # 6. Compute current VDOT & predicted times
        vdot_th = None
        if th_pace_s:
            v_th = 1000.0 / (th_pace_s / 60.0)
            vd_c = _vo2_v(v_th) / 0.88
            if 22.0 <= vd_c <= 88.0:
                vdot_th = round(vd_c, 1)

        vdot_for_pred = vdot_th if vdot_th is not None else (round(vo2_curr * 0.85, 1) if vo2_curr else None)
        today_iso = _date(ns.get("today_str") or ns.get("report_date") or ns.get("as_of_date")) or (best_runs[-1]["date"] if best_runs else _dt.date.today().isoformat())

        preds_curr = {}
        if vdot_for_pred:
            for key, dist_m in (("1500m", 1500), ("3000m", 3000), ("5k", 5000), ("10k", 10000), ("hm", 21097.5)):
                preds_curr[key] = _solve_time_s(vdot_for_pred, dist_m)

        # 7. Merge & persist trend_history.json beside daily_coach.py
        try:
            base_dir = _Path(__file__).resolve().parent
        except Exception:
            base_dir = _Path.cwd()
        hist_path = base_dir / "trend_history.json"
        hist_store = {}
        if hist_path.exists():
            try:
                loaded = _json.loads(hist_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    hist_store = loaded
            except Exception:
                hist_store = {}

        # Backfill VO2 / VDOT from historical runs and econ_history (without overwriting existing snapshots)
        for eh in econ_history:
            d = eh["date"]
            row = hist_store.setdefault(d, {"date": d})
            if eh["re_ml_kg_km"] is not None:
                row["re_ml_kg_km"] = eh["re_ml_kg_km"]
            if eh["economy_score"] is not None:
                row["economy_score"] = eh["economy_score"]

        for r in best_runs:
            d = r["date"]
            if r["vdot_est"] is not None or r["vo2max"] is not None:
                row = hist_store.setdefault(d, {"date": d})
                if r["vo2max"] is not None:
                    row["vo2max"] = r["vo2max"]
                if r["vdot_est"] is not None and "vdot" not in row:
                    row["vdot"] = r["vdot_est"]
                    row["pred_1500_s"] = _solve_time_s(r["vdot_est"], 1500)
                    row["pred_3000_s"] = _solve_time_s(r["vdot_est"], 3000)
                    row["pred_5k_s"] = _solve_time_s(r["vdot_est"], 5000)
                    row["pred_10k_s"] = _solve_time_s(r["vdot_est"], 10000)
                    row["pred_hm_s"] = _solve_time_s(r["vdot_est"], 21097.5)

        for d, vv in vo2_map.items():
            row = hist_store.setdefault(d, {"date": d})
            row["vo2max"] = vv

        snap = hist_store.setdefault(today_iso, {"date": today_iso})
        if re_curr is not None:
            snap["re_ml_kg_km"] = round(re_curr, 2)
        if escore_curr is not None:
            snap["economy_score"] = round(escore_curr, 1)
        if vo2_curr is not None:
            snap["vo2max"] = round(vo2_curr, 1)
        if run_idx_val is not None:
            snap["run_index"] = round(run_idx_val, 1)
        if vdot_for_pred is not None:
            snap["vdot"] = vdot_for_pred
            snap["pred_1500_s"] = preds_curr.get("1500m")
            snap["pred_3000_s"] = preds_curr.get("3000m")
            snap["pred_5k_s"] = preds_curr.get("5k")
            snap["pred_10k_s"] = preds_curr.get("10k")
            snap["pred_hm_s"] = preds_curr.get("hm")

        try:
            ordered = {k: hist_store[k] for k in sorted(hist_store.keys())}
            hist_path.write_text(_json.dumps(ordered, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

        trend_list = [hist_store[k] for k in sorted(hist_store.keys())]

        payload = {
            "report_date": today_iso,
            "current": {
                "vo2max": round(vo2_curr, 1) if vo2_curr is not None else None,
                "run_index": round(run_idx_val, 1) if run_idx_val is not None else None,
                "threshold_pace_s": round(th_pace_s, 1) if th_pace_s is not None else None,
                "vdot": vdot_for_pred,
                "vdot_source": "threshold" if vdot_th is not None else ("vo2" if vo2_curr is not None else "none"),
                "re_ml_kg_km": round(re_curr, 2) if re_curr is not None else None,
                "economy_score": round(escore_curr, 1) if escore_curr is not None else None,
                "preds": preds_curr,
            },
            "load_focus": load_focus,
            "econ_history": econ_history,
            "trend_history": trend_list,
            "runs": best_runs,
        }
        return _json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    except Exception as exc:
        print(f"[RunMetrics] 額外資料序列化略過：{exc}")
        return "{}"


def badge_color(level_code: str) -> str:
    return {"Prime": "#34C759", "Primed": "#007AFF", "Recovering": "#FF9500", "Strained": "#FF6B00", "Rest": "#FF3B30"}.get(level_code, "#86868B")


def training_status_visual(status_code: str) -> tuple[str, str]:
    key = (status_code or "").strip()
    icons = {
        "Productive": (
            "#34C759",
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 17 9 11 13 15 21 7"/><polyline points="15 7 21 7 21 13"/></svg>',
        ),
        "Peaking": (
            "#AF52DE",
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 19L9.5 8l4 6.5L16.5 10 21 19H3z"/><circle cx="12" cy="4" r="1.4" fill="currentColor" stroke="none"/></svg>',
        ),
        "Maintaining": (
            "#D99B00",
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><line x1="4" y1="12" x2="19" y2="12"/><polyline points="14 7 19 12 14 17"/></svg>',
        ),
        "Recovery": (
            "#007AFF",
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 19c2-7 8-12 14-14-1 7-6 13-14 14z"/><path d="M5 19l7-7"/></svg>',
        ),
        "Unproductive": (
            "#FF9500",
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 9 9 11 13 9 20 16"/><polyline points="14 16 20 16 20 10"/></svg>',
        ),
        "Detraining": (
            "#8E8E93",
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 7 9 13 13 9 21 17"/><polyline points="15 17 21 17 21 11"/></svg>',
        ),
        "Overreaching": (
            "#FF3B30",
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3.5L2.8 19.5h18.4L12 3.5z"/><line x1="12" y1="9.5" x2="12" y2="14"/><circle cx="12" cy="17" r="0.9" fill="currentColor" stroke="none"/></svg>',
        ),
        "Strained": (
            "#FF2D55",
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"><polyline points="2 12 6 12 8.5 5 11.5 19 14.5 7 17 15 19 12 22 12"/></svg>',
        ),
        "Building": (
            "#30B0C7",
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><line x1="5" y1="18" x2="5" y2="14"/><line x1="10" y1="18" x2="10" y2="11"/><line x1="15" y1="18" x2="15" y2="8"/><line x1="20" y1="18" x2="20" y2="5"/></svg>',
        ),
        "Calibrating": (
            "#86868B",
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><circle cx="12" cy="12" r="8.5" stroke-dasharray="3.5 3.5"/><line x1="8.5" y1="12" x2="15.5" y2="12"/></svg>',
        ),
    }
    return icons.get(key, icons["Calibrating"])


def build_run_insights_en(run: ar.RunAnalysis, cmp_info: dict[str, Any]) -> tuple[list[str], list[str]]:
    pros: list[str] = []
    cons: list[str] = []
    if run.decoupling_valid and run.decoupling_pct is not None:
        if run.decoupling_pct < 5.0:
            pros.append(f"Strong aerobic durability with {run.decoupling_pct:+.1f}% cardiac drift (< 5%).")
        elif run.decoupling_pct >= 8.0:
            cons.append(f"Elevated aerobic decoupling ({run.decoupling_pct:+.1f}%), indicating late-run fatigue or pace fade.")
    if run.workout_type in ("easy", "recovery"):
        if run.hr_z45_pct <= 5.0:
            pros.append(f"Excellent intensity discipline (only {run.hr_z45_pct:.1f}% in HR Zone 4–5).")
        elif run.hr_z45_pct > 15.0:
            cons.append(f"{run.hr_z45_pct:.1f}% spent in Zone 4–5 on an easy session; consider easing pace.")
    if run.pace_cv is not None and run.pace_cv <= 0.06:
        pros.append(f"Consistent pacing execution (CV {run.pace_cv:.2f}).")
    if run.cadence_drift_pct is not None and run.cadence_drift_pct <= -4.0 and run.duration_min >= 15:
        cons.append(f"Late-segment cadence drop ({run.cadence_drift_pct:.1f}%), suggesting neuromuscular fatigue.")
    ef_delta = cmp_info.get("ef_delta_pct")
    gain = cmp_info.get("pace_gain_sec_per_km")
    if ef_delta is not None and gain is not None and cmp_info.get("count", 0) >= 1:
        if ef_delta >= 2.0:
            pros.append(f"Weather-adjusted EF improved by {ef_delta:+.1f}% ({gain:+.1f} s/km equivalent pace at same HR).")
        elif ef_delta <= -3.0:
            cons.append(f"Weather-adjusted EF dipped {ef_delta:.1f}% ({abs(gain):.1f} s/km slower at same HR).")
    if not pros:
        pros.append("Session telemetry recorded cleanly with full FIT dynamics.")
    if not cons:
        cons.append("All core physiological and pacing metrics within healthy range.")
    return pros, cons


def save_dashboard_html(
    sync_info: dict[str, Any],
    profile: am.UserProfile,
    statuses: list[CoachStatus],
    recoveries: list[CoachRecovery],
    latest_run: Optional[ar.RunAnalysis],
    cmp_info: dict[str, Any],
    main_runs: list[ar.RunAnalysis],
    econ_summary: dict[str, Any],
    run_idx: dict[str, Any],
    race_pred: dict[str, Any],
    period_stats: dict[str, Any],
    out_html: Path,
    readiness_list=None,
    running_tolerance=None,
    endurance_score=None,
) -> bool:
    try:
        from plotly.offline import get_plotlyjs
    except ImportError:
        print("[提示] 尚未安裝 plotly，略過產生互動儀表板。")
        return False

    st = statuses[-1]
    rc = recoveries[-1]
    plotly_js = get_plotlyjs()

    svg_vo2 = am.render_garmin_vo2_gauge_svg(st.vo2max_latest, profile.sex, profile.age)
    svg_hrv = am.render_garmin_hrv_gauge_svg(rc.hrv_7d, rc.hrv_daily, rc.hrv_base_low, rc.hrv_base_high)
    tr_today = readiness_list[-1]
    svg_readiness = gnm.render_training_readiness_gauge_svg(tr_today)
    svg_endurance = gnm.render_garmin_endurance_gauge_svg(endurance_score, profile.sex)
    tr_detail_html = gnm.render_readiness_detail_html(tr_today)
    rt_card_html = gnm.render_running_tolerance_card_html(running_tolerance)
    es_breakdown_html = gnm.render_endurance_breakdown_html(endurance_score)

    chart_i18n: list[dict[str, Any]] = []
    div_idx, m_idx = build_plotly_div_running_index_radar(run_idx); chart_i18n.append(m_idx)
    div_econ, m_econ = build_plotly_div_economy(econ_summary)
    if m_econ:
        chart_i18n.append(m_econ)
    div_recovery, m_rec = build_plotly_div_recovery(recoveries); chart_i18n.append(m_rec)
    div_status, m_st = build_plotly_div_status(statuses); chart_i18n.append(m_st)
    if latest_run is not None:
        div_runs, m_runs = build_plotly_div_runs(latest_run, main_runs); chart_i18n.append(m_runs)
    else:
        div_runs = bi("尚無符合門檻的正式跑步紀錄。", "No qualifying runs recorded yet.", tag="p", cls="muted")

    # 恢復細項
    rec_labels = {
        "sleep": ("昨晚睡眠", "Last Sleep"),
        "hrv_7d": ("HRV 7日均", "HRV 7d Avg"),
        "load_acwr": ("負荷比 ACWR", "Load Ratio"),
        "sleep_3d": ("近 3 晚睡眠", "3-Night Sleep"),
        "rhr_stress": ("靜息心率 RHR", "Resting HR"),
        "vo2max_trend": ("VO2 Max 趨勢", "VO2 Trend"),
    }
    bd_html = "".join(
        f'<div class="metric-bar-row">'
        f'<div class="mb-label">{bi(rec_labels.get(k, (k, k))[0], rec_labels.get(k, (k, k))[1])} <span class="subtle">{rc.weights_used.get(k, 0):.0f}%</span></div>'
        f'<div class="mb-track"><div class="mb-fill" style="width:{max(2, min(100, s)):.0f}%;background:{"#34C759" if s>=80 else ("#007AFF" if s>=60 else ("#FF9500" if s>=40 else "#FF3B30"))}"></div></div>'
        f'<div class="mb-val">{s:.1f}</div></div>'
        for k, s in rc.breakdown.items()
    )

    # 跑力指數四維度條
    dims = run_idx["dimensions"]
    idx_bars = "".join(
        f'<div class="dim-block">'
        f'<div class="metric-bar-row" style="margin-bottom:2px;">'
        f'<div class="mb-label">{bi(d["name_zh"], d["name_en"])}</div>'
        f'<div class="mb-track"><div class="mb-fill" style="width:{max(4, (d["score"]-40)/60*100):.0f}%;background:#007AFF"></div></div>'
        f'<div class="mb-val">{d["score"]:.1f}</div></div>'
        f'<div class="subtle" style="font-size:11.5px;">{bi(d["metric_zh"], d["metric_en"])}</div></div>'
        for d in dims.values()
    )

    # 28 天 vs 前 28 天對比卡片＋表格
    c28, p28, d28 = period_stats["cur_28d"], period_stats["prev_28d"], period_stats["deltas"]
    def delta_pill(val: Optional[float], suffix_zh: str = "", suffix_en: str = "", pct: Optional[float] = None) -> str:
        if val is None:
            return '<span class="pill pill-neutral">—</span>'
        cls = "pill-green" if val >= 0 else "pill-red"
        num_s = f"{val:+.2f}" if abs(val) < 10 else f"{val:+.1f}"
        p_s = f" ({pct:+.1f}%)" if pct is not None else ""
        return bi(f"{num_s}{suffix_zh}{p_s}", f"{num_s}{suffix_en}{p_s}", tag="span", cls=f"pill {cls}")

    cmp28_html = (
        f'<table class="apple-table"><thead><tr>'
        f'<th>{bi("指標", "Metric")}</th>'
        f'<th>{bi("近 28 天", "Last 28 Days")}<div class="subtle" style="font-weight:400;">{esc(period_stats["cur_range"])}</div></th>'
        f'<th>{bi("上一個 28 天", "Prior 28 Days")}<div class="subtle" style="font-weight:400;">{esc(period_stats["prev_range"])}</div></th>'
        f'<th>{bi("變化", "Delta")}</th></tr></thead><tbody>'
        f'<tr><td>{bi("總跑量", "Distance")}</td><td><b>{c28["distance_km"]:.1f} km</b> <span class="subtle">({c28["run_count"]})</span></td><td>{p28["distance_km"]:.1f} km <span class="subtle">({p28["run_count"]})</span></td><td>{delta_pill(d28["distance_km"], " km", " km", d28["distance_pct"])}</td></tr>'
        f'<tr><td>{bi("訓練時長", "Duration")}</td><td><b>{bi(c28["duration_zh"], c28["duration_en"])}</b></td><td>{bi(p28["duration_zh"], p28["duration_en"])}</td><td>{delta_pill(d28["duration_min"], " 分", "m", d28["duration_pct"])}</td></tr>'
        f'<tr><td>{bi("有氧效率 (EF)", "Aerobic Efficiency (EF)")}</td><td><b>{esc(c28["avg_ef"] or "—")}</b></td><td>{esc(p28["avg_ef"] or "—")}</td><td>{delta_pill(d28["ef_diff"], "", "", d28["ef_pct"])}</td></tr>'
        f'<tr><td>{bi("VO2 Max 均值", "Avg VO2 Max")}</td><td><b>{esc(c28["avg_vo2"] or "—")}</b></td><td>{esc(p28["avg_vo2"] or "—")}</td><td>{delta_pill(d28["vo2_diff"])}</td></tr>'
        f'</tbody></table>'
    )

    # 連續 >= 1km 跑段經濟性卡片
    e_lat = econ_summary.get("latest")
    econ_comp_labels = {
        "vertical_ratio": ("垂直步幅比", "Vertical Ratio"),
        "gct": ("觸地時間 GCT", "Ground Contact Time"),
        "physio_efficiency": ("生理耗氧效率", "Physiological Cost"),
        "cadence": ("身高修正步頻", "Height-Adj Cadence"),
        "vertical_osc": ("垂直振幅 VO", "Vertical Oscillation"),
    }
    if e_lat:
        e_bars = "".join(
            f'<div class="metric-bar-row">'
            f'<div class="mb-label">{bi(econ_comp_labels.get(k, (k, k))[0], econ_comp_labels.get(k, (k, k))[1])} <span class="subtle">{e_lat["component_weights"].get(k, 0):.0f}%</span></div>'
            f'<div class="mb-track"><div class="mb-fill" style="width:{max(2, min(100, v)):.0f}%;background:{"#8E24AA" if v>=95 else ("#1E88E5" if v>=70 else ("#43A047" if v>=30 else ("#FB8C00" if v>=5 else "#E53935")))}"></div></div>'
            f'<div class="mb-val">{v:.0f}%</div></div>'
            for k, v in e_lat["component_scores"].items()
        )
        d_sc = econ_summary.get("score_delta")
        d_ml = econ_summary.get("re_ml_delta")
        if d_sc is not None and d_ml is not None:
            delta_tag = bi(
                f"較先前 {d_ml:+.1f} ml/kg/km · 評分 {d_sc:+.1f}",
                f"{d_ml:+.1f} ml/kg/km vs avg · {d_sc:+.1f} pts",
                tag="span", cls=f"pill {'pill-green' if d_ml <= 0 else 'pill-amber'}",
            )
        else:
            delta_tag = bi("首次基準", "Baseline", tag="span", cls="pill pill-neutral")

        if e_lat["drift_re_score"] is not None:
            d_zh = f"跑段前後半變化：經濟性 {e_lat['drift_re_score']:+.1f} 分" + (f" · GCT {e_lat['drift_gct_pct']:+.1f}%" if e_lat["drift_gct_pct"] is not None else "") + (f" · 垂直比 {e_lat['drift_vr_pct']:+.1f}%" if e_lat["drift_vr_pct"] is not None else "")
            d_en = f"In-segment drift: Economy {e_lat['drift_re_score']:+.1f} pts" + (f" · GCT {e_lat['drift_gct_pct']:+.1f}%" if e_lat["drift_gct_pct"] is not None else "") + (f" · VR {e_lat['drift_vr_pct']:+.1f}%" if e_lat["drift_vr_pct"] is not None else "")
        else:
            d_zh, d_en = "跑段長度不足，不拆前後半段飄移", "Segment too short for half-split drift"

        off_s = 5 if profile.sex == "F" else 0
        ref_zh = f"參考分級（{'女性' if profile.sex=='F' else '男性'} ml/kg/km）：菁英 <{185+off_s} (前5%) · 精良 {185+off_s}–{204+off_s} · 良好 {205+off_s}–{214+off_s} · 中等 {215+off_s}–{224+off_s} · 待提升 >{224+off_s}"
        ref_en = f"Reference ({'Female' if profile.sex=='F' else 'Male'} ml/kg/km): Elite <{185+off_s} (Top 5%) · Superior {185+off_s}–{204+off_s} · Good {205+off_s}–{214+off_s} · Moderate {215+off_s}–{224+off_s} · Developing >{224+off_s}"

        econ_html = (
            f'<div class="two-col">'
            f'<div>'
            f'<div class="hero-metric-row">'
            f'<span class="big-num" style="color:{e_lat["re_color"]}">{e_lat["est_re_ml_kg_km"]}</span>'
            f'<span class="hero-unit">ml/kg/km</span>'
            f'<span class="pill" style="background:{e_lat["re_color"]};color:#fff;">' + bi(e_lat["re_tier_zh"] + f" · 前 {e_lat['top_pct']:.0f}%", e_lat["re_tier_en"] + f" · Top {e_lat['top_pct']:.0f}%") + '</span>'
            f'{delta_tag}</div>'
            f'<p class="sub-lead">' + bi(f"估計耗氧量（越低越省力） · 綜合評分 {e_lat['economy_score']:.1f} · {e_lat['segment_distance_m']/1000:.2f} km @ {e_lat['avg_pace_str']}/km", f"Est. O2 Cost (lower = better) · Score {e_lat['economy_score']:.1f} · {e_lat['segment_distance_m']/1000:.2f} km @ {e_lat['avg_pace_str']}/km") + '</p>'
            f'<p class="subtle" style="margin:0 0 12px;font-size:12.5px;">{bi(e_lat["note_zh"], e_lat["note_en"])}<br>{bi(d_zh, d_en)}</p>'
            f'<div class="stat-tiles">'
            f'<div class="stat-tile"><div class="st-k">{bi("垂直步幅比", "Vertical Ratio")}</div><div class="st-v">{esc(e_lat["vertical_ratio_pct"] or "—")}%</div></div>'
            f'<div class="stat-tile"><div class="st-k">{bi("觸地時間", "GCT")}</div><div class="st-v">{esc(e_lat["gct_ms"] or "—")} ms</div></div>'
            f'<div class="stat-tile"><div class="st-k">{bi("步頻 (修正)", "Cadence (Adj)")}</div><div class="st-v">{esc(e_lat["cadence_spm"] or "—")} <span class="subtle">({esc(e_lat["cadence_adj_spm"] or "—")})</span></div></div>'
            f'<div class="stat-tile"><div class="st-k">{bi("垂直振幅", "Vert. Osc.")}</div><div class="st-v">{esc(e_lat["vo_cm"] or "—")} cm</div></div>'
            f'<div class="stat-tile"><div class="st-k">%HRR</div><div class="st-v">{esc(e_lat["pct_hrr"] or "—")}%</div></div>'
            f'</div></div>'
            f'<div><div class="eyebrow" style="margin-bottom:10px;">{bi("各動態加權得分（跑者百分位）", "Weighted Dynamics Percentiles")}</div>'
            f'{e_bars}<p class="subtle" style="margin:12px 0 0;font-size:11.5px;">{bi(ref_zh, ref_en)}</p></div>'
            f'</div>'
        )
    else:
        econ_html = bi("尚無連續 ≥ 1 km 穩態跑段可計算經濟性。", "No continuous ≥1 km segment available.", tag="p", cls="muted")

    # 成績預測 & PB 表
    race_rows_html = []
    for row in race_pred["rows"]:
        is_short = row["key"] in ("1500m", "3000m")
        st_cls = "pill-green" if (row["gap_sec"] is not None and row["gap_sec"] <= -3) else ("pill-blue" if (row["gap_pct"] is not None and row["gap_pct"] <= 1.5) else "pill-neutral")
        short_badge = f' {bi("融合推算", "Fused", tag="span", cls="pill pill-blue")}' if is_short else ""
        race_rows_html.append(
            ('<tr class="row-highlight">' if is_short else '<tr>') +
            f'<td><b>{bi(row["label_zh"], row["label_en"])}</b>{short_badge}</td>'
            f'<td class="num"><b>{esc(row["pred_str"])}</b> <span class="subtle">{esc(row["pred_pace"])}/km</span></td>'
            f'<td class="num"><b>{esc(row["pb_str"])}</b> <span class="subtle">{bi(row["pb_source_zh"], row["pb_source_en"])}</span></td>'
            f'<td>{bi(row["pb_status_zh"], row["pb_status_en"], tag="span", cls=f"pill {st_cls}")}</td>'
            f'<td class="subtle" style="font-size:12px;">{bi(row["method_zh"], row["method_en"])}</td></tr>'
        )

    # 最近一次跑步文字摘要
    if latest_run is not None:
        w = latest_run.weather
        w_zh = f"{w.temp_c:.1f}°C · 濕度 {w.humidity_pct:.0f}% · 露點 {w.dew_point_c:.1f}°C" if (w.temp_c is not None and w.humidity_pct is not None and w.dew_point_c is not None) else "無天氣資料"
        w_en = f"{w.temp_c:.1f}°C · RH {w.humidity_pct:.0f}% · Dew {w.dew_point_c:.1f}°C" if (w.temp_c is not None and w.humidity_pct is not None and w.dew_point_c is not None) else "No weather data"
        pros_en, cons_en = build_run_insights_en(latest_run, cmp_info)
        pros_li = "".join(f'<li>{bi(p, pros_en[i] if i < len(pros_en) else pros_en[-1])}</li>' for i, p in enumerate(latest_run.pros))
        cons_li = "".join(f'<li>{bi(c, cons_en[i] if i < len(cons_en) else cons_en[-1])}</li>' for i, c in enumerate(latest_run.cons))
        run_summary_html = (
            f'<div class="run-header">'
            f'<div><h3>{esc(latest_run.name)}</h3>'
            f'<p class="subtle" style="margin:4px 0 0;">{esc(latest_run.start_time_local[:16])} · {latest_run.distance_km:.2f} km · {latest_run.duration_min:.1f} min · {esc(latest_run.avg_pace_str)}/km · HR {esc(latest_run.avg_hr or "—")} · {bi(w_zh, w_en)}</p></div>'
            f'<div style="display:flex;gap:8px;align-items:center;">'
            f'{bi(latest_run.workout_zh, WORKOUT_EN.get(latest_run.workout_type, latest_run.workout_type), tag="span", cls="pill pill-neutral")}'
            f'{bi(f"品質 {latest_run.quality_score}/100", f"Quality {latest_run.quality_score}/100", tag="span", cls="pill pill-blue")}'
            f'</div></div>'
            f'<div class="two-col" style="margin-top:14px;">'
            f'<div class="insight-box insight-good"><div class="eyebrow" style="color:var(--insight-good-ink);">{bi("表現亮點", "Highlights")}</div><ul>{pros_li}</ul></div>'
            f'<div class="insight-box insight-warn"><div class="eyebrow" style="color:var(--insight-warn-ink);">{bi("觀察重點", "Watchlist")}</div><ul>{cons_li}</ul></div>'
            f'</div>'
        )
    else:
        run_summary_html = bi("尚無符合門檻的正式跑步紀錄。", "No qualifying runs recorded.", tag="p", cls="muted")

    # 歷史表格
    rec_rows_html = "".join(
        f'<tr><td class="num">{esc(r.date)}</td><td class="num"><b>{f"{r.recovery_score:.1f}" if r.recovery_score is not None else "—"}</b></td>'
        f'<td>{bi(r.level_zh, r.level_code)}</td>'
        f'<td class="num">{f"{r.sleep_score:.0f}" if r.sleep_score is not None else "—"}</td>'
        f'<td class="num">{f"{r.hrv_daily:.1f}" if r.hrv_daily is not None else "—"}</td>'
        f'<td class="num">{f"{r.rhr_daily:.1f}" if r.rhr_daily is not None else "—"}</td>'
        f'<td class="num">{r.training_load:.1f}</td><td class="num">{r.ctl:.1f}</td>'
        f'<td>{(bi("生病警示", "Illness", "span", "pill pill-red") if r.illness_alert else (bi("保護降級", "Override", "span", "pill pill-amber") if r.hard_override else (bi("柔性校準", "Soft CTL", "span", "pill pill-blue") if r.low_ctl_note else "<span class=\"subtle\">—</span>")))}</td></tr>'
        for r in recoveries[-10:][::-1]
    )
    main_rows_html = "".join(
        f'<tr><td class="num">{esc(r.date)}</td><td>{esc(r.name)}</td>'
        f'<td>{bi(r.workout_zh, WORKOUT_EN.get(r.workout_type, r.workout_type), "span", "pill pill-neutral")}</td>'
        f'<td class="num">{r.distance_km:.2f} km</td><td class="num">{esc(r.avg_pace_str)}</td>'
        f'<td class="num">{esc(r.avg_hr or "—")}</td><td class="num"><b>{esc(r.weather_adj_ef or "—")}</b></td>'
        f'<td class="num">{r.trimp_load:.1f}</td></tr>'
        for r in main_runs[::-1]
    )

    ytd = period_stats["ytd"]
    banners = ""
    if rc.illness_alert:
        banners += f'<div class="banner banner-red"><b>{bi("生理警示：", "Health Alert:")}</b> {bi(rc.alert_reason, "2 consecutive days of suppressed HRV with elevated RHR or poor sleep.")}</div>'
    elif rc.hard_override:
        banners += f'<div class="banner banner-amber"><b>{bi("保護降級：", "Readiness Cap:")}</b> {bi(rc.alert_reason, "Recovery capped due to acute physiological strain.")}</div>'
    if rc.low_ctl_note:
        banners += f'<div class="banner banner-blue"><b>{bi("負荷校準：", "Calibration:")}</b> {bi(rc.low_ctl_note, f"CTL {rc.ctl:.1f} < {LOW_CTL_THRESHOLD:.0f}; soft ACWR scoring applied.")}</div>'

    score_disp = str(tr_today.score) if tr_today.score is not None else "—"
    b_col = tr_today.color
    st_color, st_icon_svg = training_status_visual(st.status_code)
    st_en_name, st_en_advice = STATUS_EN.get(st.status_code, (st.status_code, "Maintain balanced aerobic volume and recovery."))
    rec_en_advice = RECOVERY_ADVICE_EN.get(rc.level_code, "Follow planned training intensity.")
    prof_zh = f"{('男' if profile.sex=='M' else '女')} · {profile.age}歲 · {profile.height_cm:.0f}cm · {profile.weight_kg:.0f}kg"
    prof_en = f"{profile.sex} · {profile.age}y · {profile.height_cm:.0f}cm · {profile.weight_kg:.0f}kg"
    chart_i18n_json = json.dumps(chart_i18n, ensure_ascii=False).replace("</", "<\\/")

    template = """<!doctype html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>RunMetrics · __DATE__</title>
<script>__PLOTLY_JS__</script>
<script>
(function(){
  try {
    var t = localStorage.getItem('runmetrics_theme');
    if (t !== 'dark' && t !== 'light') {
      t = (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) ? 'dark' : 'light';
    }
    document.documentElement.setAttribute('data-theme', t);
  } catch (e) {}
})();
</script>
<style>
  :root {
    color-scheme: light;
    --bg: #F5F5F7;
    --topbar-bg: rgba(245, 245, 247, 0.80);
    --surface: #FFFFFF;
    --surface-2: #F9F9FB;
    --hover-row: #FAFAFC;
    --track: #EFEFF4;
    --chip-bg: rgba(0, 0, 0, 0.04);
    --nav-hover: rgba(0, 0, 0, 0.05);
    --switch-bg: rgba(118, 118, 128, 0.14);
    --switch-active: #FFFFFF;
    --ink: #1D1D1F;
    --ink-2: #6E6E73;
    --ink-3: #86868B;
    --line: rgba(0, 0, 0, 0.065);
    --line-soft: #F2F2F7;
    --blue: #007AFF;
    --green: #34C759;
    --orange: #FF9500;
    --red: #FF3B30;
    --radius: 20px;
    --shadow: 0 2px 14px rgba(0, 0, 0, 0.032), 0 1px 2px rgba(0, 0, 0, 0.02);
    --pill-neutral-bg: #F2F2F7;
    --pill-neutral-ink: #3A3A3C;
    --pill-blue-bg: rgba(0, 122, 255, 0.12);
    --pill-blue-ink: #0062CC;
    --pill-green-bg: rgba(52, 199, 89, 0.14);
    --pill-green-ink: #1F8B3D;
    --pill-amber-bg: rgba(255, 149, 0, 0.15);
    --pill-amber-ink: #B25000;
    --pill-red-bg: rgba(255, 59, 48, 0.13);
    --pill-red-ink: #C7221A;
    --banner-red-bg: #FFF2F2;
    --banner-red-border: rgba(255, 59, 48, 0.22);
    --banner-red-ink: #A61B14;
    --banner-amber-bg: #FFF8EB;
    --banner-amber-border: rgba(255, 149, 0, 0.24);
    --banner-amber-ink: #944A00;
    --banner-blue-bg: #F0F7FF;
    --banner-blue-border: rgba(0, 122, 255, 0.20);
    --banner-blue-ink: #0051A8;
    --insight-good-bg: #F3FBF5;
    --insight-good-border: rgba(52, 199, 89, 0.22);
    --insight-good-ink: #248A3D;
    --insight-warn-bg: #FFF9F0;
    --insight-warn-border: rgba(255, 149, 0, 0.24);
    --insight-warn-ink: #B25000;
    --row-hl: rgba(0, 122, 255, 0.035);
  }
  [data-theme="dark"] {
    color-scheme: dark;
    --bg: #000000;
    --topbar-bg: rgba(22, 22, 24, 0.78);
    --surface: #1C1C1E;
    --surface-2: #2C2C2E;
    --hover-row: rgba(255, 255, 255, 0.04);
    --track: #2C2C2E;
    --chip-bg: rgba(255, 255, 255, 0.08);
    --nav-hover: rgba(255, 255, 255, 0.09);
    --switch-bg: rgba(118, 118, 128, 0.28);
    --switch-active: #3A3A3C;
    --ink: #F5F5F7;
    --ink-2: #AEAEB2;
    --ink-3: #8E8E93;
    --line: rgba(255, 255, 255, 0.09);
    --line-soft: rgba(255, 255, 255, 0.07);
    --blue: #0A84FF;
    --green: #30D158;
    --orange: #FF9F0A;
    --red: #FF453A;
    --shadow: 0 4px 20px rgba(0, 0, 0, 0.45), 0 0 0 1px rgba(255, 255, 255, 0.04);
    --pill-neutral-bg: #2C2C2E;
    --pill-neutral-ink: #E5E5EA;
    --pill-blue-bg: rgba(10, 132, 255, 0.22);
    --pill-blue-ink: #64B5FF;
    --pill-green-bg: rgba(48, 209, 88, 0.20);
    --pill-green-ink: #5BE37D;
    --pill-amber-bg: rgba(255, 159, 10, 0.22);
    --pill-amber-ink: #FFB84D;
    --pill-red-bg: rgba(255, 69, 58, 0.22);
    --pill-red-ink: #FF7B72;
    --banner-red-bg: rgba(255, 69, 58, 0.14);
    --banner-red-border: rgba(255, 69, 58, 0.32);
    --banner-red-ink: #FF9088;
    --banner-amber-bg: rgba(255, 159, 10, 0.14);
    --banner-amber-border: rgba(255, 159, 10, 0.32);
    --banner-amber-ink: #FFC466;
    --banner-blue-bg: rgba(10, 132, 255, 0.14);
    --banner-blue-border: rgba(10, 132, 255, 0.32);
    --banner-blue-ink: #7CC0FF;
    --insight-good-bg: rgba(48, 209, 88, 0.12);
    --insight-good-border: rgba(48, 209, 88, 0.28);
    --insight-good-ink: #5BE37D;
    --insight-warn-bg: rgba(255, 159, 10, 0.12);
    --insight-warn-border: rgba(255, 159, 10, 0.28);
    --insight-warn-ink: #FFB84D;
    --row-hl: rgba(10, 132, 255, 0.10);
  }
  * { box-sizing: border-box; }
  html { scroll-behavior: smooth; -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--ink);
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", "PingFang TC", "Noto Sans TC", "Microsoft JhengHei", sans-serif;
    line-height: 1.48;
    transition: background-color 0.2s ease, color 0.2s ease;
  }
  .num, .kpi-val, .big-num, .mb-val, .st-v { font-variant-numeric: tabular-nums; }

  .topbar {
    position: sticky; top: 0; z-index: 50;
    background: var(--topbar-bg);
    backdrop-filter: saturate(180%) blur(20px);
    -webkit-backdrop-filter: saturate(180%) blur(20px);
    border-bottom: 1px solid var(--line);
    transition: background-color 0.2s ease, border-color 0.2s ease;
  }
  .topbar-inner {
    max-width: 1200px; margin: 0 auto; padding: 10px 20px;
    display: flex; align-items: center; justify-content: space-between; gap: 16px; flex-wrap: wrap;
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  .brand-mark {
    width: 30px; height: 30px; border-radius: 8px;
    background: linear-gradient(145deg, #0A84FF, #0051D5);
    display: grid; place-items: center; color: #fff; font-weight: 700; font-size: 14px;
    box-shadow: 0 2px 6px rgba(0, 122, 255, 0.28);
  }
  .brand-name { font-size: 16px; font-weight: 700; letter-spacing: -0.02em; }
  .brand-date { font-size: 12px; color: var(--ink-3); font-weight: 500; margin-left: 2px; }

  .nav-links { display: flex; gap: 4px; flex-wrap: wrap; }
  .nav-links a {
    text-decoration: none; color: var(--ink-2); font-size: 13px; font-weight: 500;
    padding: 6px 12px; border-radius: 999px; transition: background 0.16s, color 0.16s;
  }
  .nav-links a:hover { background: var(--nav-hover); color: var(--ink); }

  .topbar-right { display: flex; align-items: center; gap: 10px; }
  .athlete-chip {
    font-size: 12px; color: var(--ink-2); background: var(--chip-bg);
    padding: 5px 11px; border-radius: 999px; font-weight: 500;
  }
  .theme-btn {
    width: 30px; height: 30px; border-radius: 9px; border: 0;
    background: var(--switch-bg); color: var(--ink);
    display: inline-flex; align-items: center; justify-content: center;
    cursor: pointer; transition: background 0.16s ease, transform 0.12s ease;
  }
  .theme-btn:hover { background: var(--nav-hover); }
  .theme-btn:active { transform: scale(0.95); }
  .theme-btn svg { width: 16px; height: 16px; }
  .theme-btn .icon-sun { display: none; }
  [data-theme="dark"] .theme-btn .icon-moon { display: none; }
  [data-theme="dark"] .theme-btn .icon-sun { display: block; }

  .lang-switch {
    display: inline-flex; background: var(--switch-bg);
    padding: 2px; border-radius: 9px;
  }
  .lang-switch button {
    border: 0; background: transparent; color: var(--ink-2);
    font-family: inherit; font-size: 12px; font-weight: 600;
    padding: 4px 10px; border-radius: 7px; cursor: pointer;
    transition: all 0.16s ease;
  }
  .lang-switch button.active {
    background: var(--switch-active); color: var(--ink);
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.18), 0 1px 1px rgba(0, 0, 0, 0.08);
  }

  .wrap { max-width: 1200px; margin: 0 auto; padding: 24px 20px 64px; }

  .section-head {
    display: flex; align-items: baseline; justify-content: space-between; flex-wrap: wrap; gap: 8px;
    margin: 28px 0 12px;
  }
  .section-head:first-of-type { margin-top: 6px; }
  .section-head h2 { margin: 0; font-size: 20px; font-weight: 700; letter-spacing: -0.02em; }
  .section-head .subtle { font-size: 13px; }

  .card {
    background: var(--surface); border: 1px solid var(--line);
    border-radius: var(--radius); padding: 22px 24px;
    box-shadow: var(--shadow); margin-bottom: 16px;
    transition: background-color 0.2s ease, border-color 0.2s ease;
  }
  .eyebrow {
    font-size: 11px; font-weight: 600; text-transform: uppercase;
    letter-spacing: 0.05em; color: var(--ink-3);
  }
  .subtle, .muted { color: var(--ink-2); font-size: 13px; }
  h3 { margin: 0; font-size: 17px; font-weight: 600; letter-spacing: -0.015em; }

  .kpi-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 14px; margin-bottom: 16px; }
  .kpi-card { margin: 0; padding: 18px 20px; display: flex; flex-direction: column; justify-content: space-between; }
  .kpi-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  .kpi-val { font-size: 30px; font-weight: 700; letter-spacing: -0.03em; margin: 8px 0 6px; line-height: 1.1; }
  .kpi-unit { font-size: 14px; font-weight: 500; color: var(--ink-3); }
  .kpi-sub { font-size: 12.5px; color: var(--ink-2); }

  .status-hero { display: flex; align-items: center; gap: 10px; margin: 10px 0 8px; }
  .st-icon-badge {
    width: 36px; height: 36px; border-radius: 10px; flex-shrink: 0;
    display: inline-flex; align-items: center; justify-content: center;
    box-shadow: 0 2px 8px rgba(0, 0, 0, 0.14);
  }
  .st-icon-badge svg { width: 20px; height: 20px; display: block; }
  .st-advice-row { display: flex; align-items: flex-start; gap: 8px; }
  .st-icon-mini {
    width: 18px; height: 18px; border-radius: 5px; flex-shrink: 0; margin-top: 1px;
    display: inline-flex; align-items: center; justify-content: center;
  }
  .st-icon-mini svg { width: 12px; height: 12px; display: block; }

  .trio-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 16px; margin-bottom: 16px; }
  .gauge-card { margin: 0; display: flex; flex-direction: column; align-items: center; justify-content: center; padding: 18px 18px 14px; }
  .garmin-gauge { width: 100%; max-width: 264px; height: auto; }
  .index-card { margin: 0; padding: 18px 20px; display: flex; flex-direction: column; }
  .index-card-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 2px; }

  .two-col { display: grid; grid-template-columns: repeat(auto-fit, minmax(330px, 1fr)); gap: 16px; }

  .pill {
    display: inline-flex; align-items: center; padding: 3px 9px; border-radius: 999px;
    font-size: 11.5px; font-weight: 600; white-space: nowrap;
  }
  .pill-neutral { background: var(--pill-neutral-bg); color: var(--pill-neutral-ink); }
  .pill-blue { background: var(--pill-blue-bg); color: var(--pill-blue-ink); }
  .pill-green { background: var(--pill-green-bg); color: var(--pill-green-ink); }
  .pill-amber { background: var(--pill-amber-bg); color: var(--pill-amber-ink); }
  .pill-red { background: var(--pill-red-bg); color: var(--pill-red-ink); }

  .banner {
    padding: 12px 16px; border-radius: 14px; margin-bottom: 12px; font-size: 13px;
    border: 1px solid transparent;
  }
  .banner-red { background: var(--banner-red-bg); border-color: var(--banner-red-border); color: var(--banner-red-ink); }
  .banner-amber { background: var(--banner-amber-bg); border-color: var(--banner-amber-border); color: var(--banner-amber-ink); }
  .banner-blue { background: var(--banner-blue-bg); border-color: var(--banner-blue-border); color: var(--banner-blue-ink); }

  .metric-bar-row { display: grid; grid-template-columns: 148px 1fr 44px; gap: 12px; align-items: center; margin: 9px 0; font-size: 13px; }
  .mb-label { color: var(--ink); font-weight: 500; }
  .mb-track { height: 7px; background: var(--track); border-radius: 999px; overflow: hidden; }
  .mb-fill { height: 100%; border-radius: 999px; }
  .mb-val { text-align: right; font-weight: 600; color: var(--ink); font-size: 12.5px; }
  .dim-block { margin-bottom: 10px; }

  .hero-metric-row { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }
  .hero-metric-row .pill { align-self: center; }
  .big-num { font-size: 38px; font-weight: 700; letter-spacing: -0.03em; line-height: 1; }
  .hero-unit { font-size: 14px; font-weight: 600; color: var(--ink-3); margin-left: -4px; }
  .sub-lead { margin: 8px 0 4px; font-size: 14px; font-weight: 500; color: var(--ink); }
  .stat-tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(105px, 1fr)); gap: 10px; }
  .stat-tile { background: var(--surface-2); border: 1px solid var(--line); border-radius: 12px; padding: 10px 12px; }
  .st-k { font-size: 11px; color: var(--ink-3); font-weight: 600; }
  .st-v { font-size: 15px; font-weight: 600; margin-top: 3px; color: var(--ink); }

  .run-header { display: flex; align-items: flex-start; justify-content: space-between; flex-wrap: wrap; gap: 12px; }
  .insight-box { border-radius: 14px; padding: 14px 16px; font-size: 13px; }
  .insight-box ul { margin: 6px 0 0; padding-left: 18px; color: var(--ink); }
  .insight-box li { margin: 3px 0; }
  .insight-good { background: var(--insight-good-bg); border: 1px solid var(--insight-good-border); }
  .insight-warn { background: var(--insight-warn-bg); border: 1px solid var(--insight-warn-border); }

  .table-wrap { overflow-x: auto; }
  .apple-table { width: 100%; border-collapse: collapse; font-size: 13.5px; }
  .apple-table th {
    text-align: left; padding: 10px 12px; font-size: 11.5px; font-weight: 600;
    color: var(--ink-3); border-bottom: 1px solid var(--line); text-transform: uppercase; letter-spacing: 0.03em;
  }
  .apple-table td { padding: 11px 12px; border-bottom: 1px solid var(--line-soft); vertical-align: middle; }
  .apple-table tbody tr:last-child td { border-bottom: 0; }
  .apple-table tbody tr:hover { background: var(--hover-row); }
  .row-highlight { background: var(--row-hl); }
  .advice-line { margin: 0 0 10px; font-size: 13.5px; color: var(--ink); }
  .divider { height: 1px; background: var(--line-soft); margin: 14px 0; }
  footer { text-align: center; color: var(--ink-3); font-size: 12px; margin-top: 28px; }

  @media (max-width: 720px) {
    .athlete-chip { display: none; }
    .metric-bar-row { grid-template-columns: 122px 1fr 40px; }
  }
</style>
<style>
  /* rm-features-v1 */
  .rm-export-wrap { position: relative; display: inline-flex; }
  .rm-export-btn {
    height: 30px; padding: 0 10px; border-radius: 9px; border: 0;
    background: var(--switch-bg); color: var(--ink); font-family: inherit;
    font-size: 12px; font-weight: 600; display: inline-flex; align-items: center; gap: 5px;
    cursor: pointer; transition: background 0.16s ease;
  }
  .rm-export-btn:hover { background: var(--nav-hover); }
  .rm-export-btn svg { width: 14px; height: 14px; }
  .rm-export-menu {
    position: absolute; top: 36px; right: 0; min-width: 186px; z-index: 90;
    background: var(--surface); border: 1px solid var(--line); border-radius: 13px;
    padding: 6px; box-shadow: 0 10px 28px rgba(0, 0, 0, 0.18); display: none;
  }
  .rm-export-menu.open { display: block; }
  .rm-export-menu button {
    width: 100%; border: 0; background: transparent; color: var(--ink);
    text-align: left; font-family: inherit; font-size: 12.5px; font-weight: 500;
    padding: 8px 10px; border-radius: 8px; cursor: pointer; display: flex; align-items: center; gap: 8px;
  }
  .rm-export-menu button:hover { background: var(--nav-hover); }

  .rm-print-header { display: none; }

  .rm-card-head {
    display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; flex-wrap: wrap;
    margin-bottom: 14px;
  }
  .rm-card-title { margin: 0; font-size: 17px; font-weight: 600; letter-spacing: -0.015em; }
  .rm-seg {
    display: inline-flex; background: var(--switch-bg); padding: 2px; border-radius: 9px; gap: 2px; flex-wrap: wrap;
  }
  .rm-seg button {
    border: 0; background: transparent; color: var(--ink-2); font-family: inherit;
    font-size: 11.5px; font-weight: 600; padding: 4px 10px; border-radius: 7px; cursor: pointer;
    transition: all 0.15s ease; white-space: nowrap;
  }
  .rm-seg button.active {
    background: var(--switch-active); color: var(--ink);
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.14);
  }
  .rm-seg button:hover:not(.active) { color: var(--ink); }

  /* 28d Load Focus */
  .rm-lf-stack {
    display: flex; width: 100%; height: 14px; border-radius: 999px; overflow: hidden;
    background: var(--track); gap: 2px; margin: 10px 0 16px;
  }
  .rm-lf-seg { height: 100%; transition: width 0.35s ease; }
  .rm-lf-seg:first-child { border-radius: 999px 0 0 999px; }
  .rm-lf-seg:last-child { border-radius: 0 999px 999px 0; }
  .rm-lf-seg:only-child { border-radius: 999px; }
  .rm-lf-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 14px; }
  .rm-lf-item { background: var(--surface-2); border: 1px solid var(--line); border-radius: 14px; padding: 12px 14px; }
  .rm-lf-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 8px; }
  .rm-lf-name { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; font-weight: 600; }
  .rm-lf-dot { width: 9px; height: 9px; border-radius: 50%; display: inline-block; }
  .rm-lf-track { position: relative; height: 9px; border-radius: 999px; background: var(--track); overflow: visible; }
  .rm-lf-zone {
    position: absolute; top: -2px; bottom: -2px; border-radius: 5px;
    border: 1px dashed var(--ink-3); background: rgba(128, 128, 136, 0.12); pointer-events: none;
  }
  .rm-lf-fill { position: relative; height: 100%; border-radius: 999px; z-index: 1; }
  .rm-lf-meta { display: flex; justify-content: space-between; font-size: 11.5px; color: var(--ink-2); margin-top: 7px; }
  .rm-lf-hint { margin: 14px 0 0; font-size: 13px; color: var(--ink-2); }

  /* Long-term Trend */
  .rm-trend-controls { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .rm-pred-pills { display: flex; gap: 6px; flex-wrap: wrap; margin: -4px 0 10px; }
  .rm-pred-pills button {
    border: 1px solid var(--line); background: var(--surface-2); color: var(--ink-2);
    font-family: inherit; font-size: 11.5px; font-weight: 600; padding: 3px 10px; border-radius: 999px; cursor: pointer;
  }
  .rm-pred-pills button.active { background: var(--pill-blue-bg); border-color: transparent; color: var(--pill-blue-ink); }
  .rm-trend-plot { width: 100%; min-height: 300px; }

  /* Calendar Heatmap */
  .rm-hm-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(115px, 1fr)); gap: 10px; margin-bottom: 14px; }
  .rm-hm-scroll { overflow-x: auto; padding-bottom: 4px; }
  .rm-hm-svg { display: block; min-width: 680px; width: 100%; height: auto; }
  .rm-hm-cell { cursor: pointer; transition: stroke 0.12s ease; }
  .rm-hm-cell:hover { stroke: var(--ink); stroke-width: 1.5; }
  .rm-hm-legend { display: flex; align-items: center; justify-content: flex-end; gap: 5px; margin-top: 10px; font-size: 11px; color: var(--ink-3); }
  .rm-hm-swatch { width: 11px; height: 11px; border-radius: 3px; display: inline-block; }
  .rm-tip {
    position: fixed; z-index: 120; pointer-events: none; display: none;
    background: var(--surface); color: var(--ink); border: 1px solid var(--line);
    border-radius: 10px; padding: 8px 11px; font-size: 12px; line-height: 1.45;
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.24); max-width: 240px;
  }

  /* Race Pace Planner */
  .rm-planner-grid { display: grid; grid-template-columns: minmax(260px, 1fr) minmax(300px, 1.45fr); gap: 18px; }
  @media (max-width: 820px) { .rm-planner-grid { grid-template-columns: 1fr; } }
  .rm-planner-panel { background: var(--surface-2); border: 1px solid var(--line); border-radius: 14px; padding: 14px 16px; }
  .rm-field-label { display: block; font-size: 11.5px; font-weight: 600; color: var(--ink-3); margin: 10px 0 5px; text-transform: uppercase; letter-spacing: 0.04em; }
  .rm-field-label:first-child { margin-top: 0; }
  .rm-time-row { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  .rm-num-in {
    width: 64px; height: 34px; border-radius: 9px; border: 1px solid var(--line);
    background: var(--surface); color: var(--ink); font-family: inherit; font-size: 14px; font-weight: 600;
    padding: 0 8px; text-align: center; font-variant-numeric: tabular-nums;
  }
  .rm-num-in.wide { width: 92px; }
  .rm-dist-chips { display: flex; gap: 5px; flex-wrap: wrap; }
  .rm-dist-chips button {
    border: 1px solid var(--line); background: var(--surface); color: var(--ink-2);
    font-family: inherit; font-size: 12px; font-weight: 600; padding: 5px 10px; border-radius: 8px; cursor: pointer;
  }
  .rm-dist-chips button.active { background: var(--blue); border-color: transparent; color: #fff; }
  .rm-slider { width: 100%; accent-color: var(--blue); cursor: pointer; }
  .rm-plan-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(100px, 1fr)); gap: 8px; margin-bottom: 12px; }
  .rm-splits-wrap { max-height: 310px; overflow-y: auto; border: 1px solid var(--line); border-radius: 12px; background: var(--surface); }
  .rm-splits-wrap .apple-table th { position: sticky; top: 0; background: var(--surface); z-index: 2; }

  /* Runs Table Toolbar & Pagination */
  .rm-toolbar {
    display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
    margin-bottom: 12px; padding-bottom: 10px; border-bottom: 1px solid var(--line-soft);
  }
  .rm-search {
    height: 32px; min-width: 190px; border-radius: 9px; border: 1px solid var(--line);
    background: var(--surface-2); color: var(--ink); font-family: inherit; font-size: 12.5px;
    padding: 0 11px; outline: none;
  }
  .rm-search:focus { border-color: var(--blue); }
  .rm-chip-row { display: flex; gap: 5px; flex-wrap: wrap; align-items: center; }
  .rm-chip {
    border: 1px solid var(--line); background: var(--surface-2); color: var(--ink-2);
    font-family: inherit; font-size: 11.5px; font-weight: 600; padding: 4px 10px; border-radius: 999px; cursor: pointer;
  }
  .rm-chip.active { background: var(--pill-blue-bg); border-color: transparent; color: var(--pill-blue-ink); }
  .rm-pagination {
    display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
    margin-top: 12px; padding-top: 10px; border-top: 1px solid var(--line-soft); font-size: 12.5px; color: var(--ink-2);
  }
  .rm-pg-btns { display: flex; align-items: center; gap: 6px; }
  .rm-pg-btn, .rm-pg-sel {
    height: 30px; border-radius: 8px; border: 1px solid var(--line);
    background: var(--surface-2); color: var(--ink); font-family: inherit; font-size: 12px; font-weight: 600;
    padding: 0 10px; cursor: pointer;
  }
  .rm-pg-btn:disabled { opacity: 0.4; cursor: default; }

  /* Slightly cleaner dark mode saturation for rounded Garmin gauges */
  [data-theme="dark"] .garmin-gauge { filter: saturate(0.86) brightness(0.95); }

  /* Global Print Styles */
  @media print {
    :root, [data-theme="dark"] {
      color-scheme: light !important;
      --bg: #FFFFFF !important;
      --surface: #FFFFFF !important;
      --surface-2: #F7F8FA !important;
      --track: #E9EBEF !important;
      --ink: #1D1D1F !important;
      --ink-2: #52555A !important;
      --ink-3: #6E7278 !important;
      --line: #E0E2E7 !important;
      --line-soft: #ECEEF2 !important;
      --shadow: none !important;
      --pill-neutral-bg: #F2F2F7 !important;
      --pill-neutral-ink: #3A3A3C !important;
      --pill-blue-bg: rgba(0, 122, 255, 0.12) !important;
      --pill-blue-ink: #0055B3 !important;
      --pill-green-bg: rgba(52, 199, 89, 0.15) !important;
      --pill-green-ink: #1F7A38 !important;
      --pill-amber-bg: rgba(255, 149, 0, 0.15) !important;
      --pill-amber-ink: #994D00 !important;
      --pill-red-bg: rgba(255, 59, 48, 0.13) !important;
      --pill-red-ink: #A81C15 !important;
    }
    * { -webkit-print-color-adjust: exact !important; print-color-adjust: exact !important; }
    body { background: #FFFFFF !important; color: #1D1D1F !important; }
    .topbar, .rm-export-wrap, .rm-toolbar, .rm-pagination, .rm-trend-controls, .rm-pred-pills,
    .rm-hm-controls, .rm-planner-panel, .rm-tip { display: none !important; }
    .rm-print-header {
      display: flex !important; align-items: baseline; justify-content: space-between;
      border-bottom: 2px solid #1D1D1F; padding-bottom: 8px; margin-bottom: 14px;
    }
    .rm-print-header h1 { margin: 0; font-size: 20px; }
    .wrap { max-width: none !important; padding: 0 6mm !important; }
    .card, .kpi-card, .trio-grid, .insight-box, .rm-lf-item {
      box-shadow: none !important; break-inside: avoid !important; page-break-inside: avoid !important;
    }
    .garmin-gauge, .kpi-val, .big-num, .mb-fill, .st-icon-badge, .st-icon-mini, .pill, .brand-mark {
      filter: none !important;
    }
    .rm-planner-grid { grid-template-columns: 1fr !important; }
    .rm-splits-wrap { max-height: none !important; overflow: visible !important; }
    .table-wrap { overflow: visible !important; }
    .section-head { break-after: avoid !important; page-break-after: avoid !important; margin-top: 16px !important; }
  }
</style>

</head>
<body>

<header class="topbar">
  <div class="topbar-inner">
    <div class="brand">
      <div class="brand-mark">R</div>
      <span class="brand-name">RunMetrics</span>
      <span class="brand-date">__DATE__ · __SYNC_BADGE__</span>
    </div>
    <nav class="nav-links">
      <a href="#tolerance" data-zh="跑步耐受度" data-en="Tolerance">跑步耐受度</a>
      <a href="#overview" data-zh="總覽" data-en="Overview">總覽</a>
      <a href="#economy" data-zh="經濟性" data-en="Economy">經濟性</a>
      <a href="#forecasts" data-zh="成績預測" data-en="Forecasts">成績預測</a>
      <a href="#volume" data-zh="跑量對比" data-en="Volume">跑量對比</a>
      <a href="#trends" data-zh="生理與負荷" data-en="Trends">生理與負荷</a>
      <a href="#activity" data-zh="最近跑步" data-en="Activity">最近跑步</a>
    </nav>
    <div class="topbar-right">
      <span class="athlete-chip">__PROF_BADGE__</span>
      <div class="rm-export-wrap" id="rm-export-wrap">
        <button type="button" class="rm-export-btn" id="rm-export-btn" aria-label="匯出戰報">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12"/><polyline points="7 10 12 15 17 10"/><path d="M5 20h14"/></svg>
          <span data-zh="匯出" data-en="Export">匯出</span>
        </button>
        <div class="rm-export-menu" id="rm-export-menu">
          <button type="button" id="rm-act-print" data-zh="列印 / 另存 PDF" data-en="Print / Save PDF">列印 / 另存 PDF</button>
          <button type="button" id="rm-act-md" data-zh="下載 Markdown 戰報" data-en="Export Markdown Report">下載 Markdown 戰報</button>
          <button type="button" id="rm-act-csv" data-zh="下載訓練紀錄 CSV" data-en="Export Runs CSV">下載訓練紀錄 CSV</button>
        </div>
      </div>
      <button type="button" id="btn-theme" class="theme-btn" onclick="toggleTheme()" aria-label="切換深色模式" title="切換深色模式">
        <svg class="icon-moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>
        <svg class="icon-sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4.5"/><line x1="12" y1="2.5" x2="12" y2="5"/><line x1="12" y1="19" x2="12" y2="21.5"/><line x1="4.22" y1="4.22" x2="5.99" y2="5.99"/><line x1="18.01" y1="18.01" x2="19.78" y2="19.78"/><line x1="2.5" y1="12" x2="5" y2="12"/><line x1="19" y1="12" x2="21.5" y2="12"/><line x1="4.22" y1="19.78" x2="5.99" y2="18.01"/><line x1="18.01" y1="5.99" x2="19.78" y2="4.22"/></svg>
      </button>
      <div class="lang-switch" role="group" aria-label="Language">
        <button type="button" id="btn-zh" class="active" onclick="setLang('zh')">中文</button>
        <button type="button" id="btn-en" onclick="setLang('en')">EN</button>
      </div>
    </div>
  </div>
</header>

<main class="wrap">
  __BANNERS__

  <div class="section-head" id="overview">
    <h2 data-zh="核心指標總覽" data-en="Performance Overview">核心指標總覽</h2>
    <span class="subtle">__DATE__</span>
  </div>

  <div class="kpi-grid">
    <div class="card kpi-card">
      <div class="kpi-top">
        <span class="eyebrow" data-zh="訓練完備度" data-en="Training Readiness">訓練完備度</span>
        <span class="pill" style="background:__BADGE_BG__;color:#fff;">__REC_LEVEL__</span>
      </div>
      <div class="kpi-val" style="color:__BADGE_BG__">__SCORE__</div>
      <div class="kpi-sub">__REC_SUB__</div>
    </div>

    <div class="card kpi-card">
      <div class="kpi-top">
        <span class="eyebrow" data-zh="跑力指數" data-en="Running Index">跑力指數</span>
        <span class="pill" style="background:__IDX_COLOR__;color:#fff;">__IDX_AGE_RANK__</span>
      </div>
      <div class="kpi-val" style="color:var(--blue)">__IDX_VAL__</div>
      <div class="kpi-sub">__IDX_SUB__</div>
    </div>

    <div class="card kpi-card">
      <div class="kpi-top">
        <span class="eyebrow" data-zh="訓練狀態" data-en="Training Status">訓練狀態</span>
        <span class="pill pill-neutral">ACWR __ACWR__</span>
      </div>
      <div class="status-hero">
        <span class="st-icon-badge" style="background:__ST_COLOR__;color:#fff;" title="__ST_CODE__">__ST_ICON__</span>
        <span class="kpi-val" style="font-size:23px;margin:0;color:__ST_COLOR__;">__ST_LABEL__</span>
      </div>
      <div class="kpi-sub">CTL __CTL__ · ATL __ATL__ · TSB __TSB__</div>
    </div>

    <div class="card kpi-card">
      <div class="kpi-top">
        <span class="eyebrow">__YTD_TITLE__</span>
        <span class="pill pill-neutral">__YTD_CNT__</span>
      </div>
      <div class="kpi-val">__YTD_KM__ <span class="kpi-unit">km</span></div>
      <div class="kpi-sub">__YTD_SUB__</div>
    </div>
  </div>

  <div class="trio-grid" style="grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));">
    <div class="card gauge-card">__SVG_READINESS__</div>
    <div class="card gauge-card">__SVG_VO2__</div>
    <div class="card gauge-card">
      __SVG_ENDURANCE__
      <div style="width:100%;padding:0 4px;">__ES_BREAKDOWN__</div>
    </div>
    <div class="card gauge-card">__SVG_HRV__</div>
    <div class="card index-card">
      <div class="index-card-head">
        <span class="eyebrow" data-zh="跑力指數輪廓" data-en="Running Index Profile">跑力指數輪廓</span>
        <span class="pill pill-blue">__IDX_AGE_RANK__</span>
      </div>
      __CHART_IDX__
    </div>
  </div>

  <div class="two-col">
    <div class="card">
      <div class="eyebrow" style="margin-bottom:10px;" data-zh="今日訓練建議與恢復細項" data-en="Readiness Guidance & Breakdown">今日訓練建議與恢復細項</div>
      <p class="advice-line">__TR_COMMENTARY__</p>
      <p class="subtle st-advice-row" style="margin:0 0 12px;"><span class="st-icon-mini" style="background:__ST_COLOR__;color:#fff;">__ST_ICON__</span><span>__ST_ADVICE__</span></p>
      <div class="divider"></div>
      __TR_DETAIL__
    </div>

    <div class="card">
      <div class="eyebrow" style="margin-bottom:10px;" data-zh="跑力指數四維度拆解（近 6 週）" data-en="Running Index Dimensions (6 Weeks)">跑力指數四維度拆解（近 6 週）</div>
      __IDX_BARS__
      <div class="divider"></div>
      <div class="subtle" style="font-size:12.5px;">__IDX_SUMMARY__</div>
    </div>
  </div>

  <div class="section-head" id="tolerance">
    <h2 data-zh="跑步耐受度與週跑量上限" data-en="Running Tolerance & Weekly Cap">跑步耐受度與週跑量上限</h2>
    <span class="subtle" data-zh="生物力學衝擊負荷 · 純跑量歷史推算（非 VO2 Max）" data-en="Biomechanical impact load · History-based cap">生物力學衝擊負荷 · 純跑量歷史推算（非 VO2 Max）</span>
  </div>
  __RT_CARD__

  <div class="section-head" id="economy">
    <h2 data-zh="跑步經濟性（連續 ≥ 1 km 跑段）" data-en="Running Economy (≥ 1 km Segment)">跑步經濟性（連續 ≥ 1 km 跑段）</h2>
    <span class="subtle" data-zh="耗氧量估算為主 · 附動態百分位加權" data-en="Primary O2 cost · Weighted dynamics percentile">耗氧量估算為主 · 附動態百分位加權</span>
  </div>
  <div class="card">
    __ECON_HTML__
    <div style="margin-top:16px;">__CHART_ECON__</div>
  </div>

  <div class="section-head" id="forecasts">
    <h2 data-zh="成績預測與個人最佳 (PB) 對比" data-en="Race Forecasts vs Personal Bests">成績預測與個人最佳 (PB) 對比</h2>
    <span class="subtle">VDOT __VDOT_ANCHOR__ · __RUNNER_TYPE__</span>
  </div>
  <div class="card">
    <p class="subtle" style="margin:0 0 12px;">__PRED_NOTE__</p>
    <div class="table-wrap">
      <table class="apple-table">
        <thead>
          <tr>
            <th data-zh="距離" data-en="Distance">距離</th>
            <th data-zh="預測成績 (配速)" data-en="Forecast (Pace)">預測成績 (配速)</th>
            <th data-zh="個人最佳 PB" data-en="Personal Best">個人最佳 PB</th>
            <th data-zh="差距評估" data-en="vs PB">差距評估</th>
            <th data-zh="模型來源" data-en="Model">模型來源</th>
          </tr>
        </thead>
        <tbody>__RACE_ROWS__</tbody>
      </table>
    </div>
  </div>

  <div class="section-head" id="volume">
    <h2 data-zh="28 天週期對比與全年統計" data-en="28-Day Comparison & Year-to-Date">28 天週期對比與全年統計</h2>
    <span class="subtle">__YTD_EARLIEST_NOTE__</span>
  </div>
  <div class="card">
    <div class="table-wrap">__CMP28_HTML__</div>
  </div>

  <div class="section-head" id="trends">
    <h2 data-zh="生理恢復與負荷管理趨勢" data-en="Recovery & Training Load Trends">生理恢復與負荷管理趨勢</h2>
  </div>
  <div class="card">__CHART_RECOVERY__</div>
  <div class="card">__CHART_STATUS__</div>

  <div class="section-head" id="activity">
    <h2 data-zh="最近一次正式跑步分析" data-en="Latest Qualifying Run">最近一次正式跑步分析</h2>
  </div>
  <div class="card">
    __RUN_SUMMARY__
    <div style="margin-top:16px;">__CHART_RUNS__</div>
  </div>

  <div class="two-col">
    <div class="card">
      <div class="eyebrow" style="margin-bottom:10px;" data-zh="最近 10 天恢復紀錄" data-en="10-Day Recovery Log">最近 10 天恢復紀錄</div>
      <div class="table-wrap">
        <table class="apple-table">
          <thead>
            <tr>
              <th data-zh="日期" data-en="Date">日期</th>
              <th data-zh="評分" data-en="Score">評分</th>
              <th data-zh="等級" data-en="Status">等級</th>
              <th data-zh="睡眠" data-en="Sleep">睡眠</th>
              <th>HRV</th>
              <th>RHR</th>
              <th data-zh="負荷" data-en="Load">負荷</th>
              <th>CTL</th>
              <th data-zh="標記" data-en="Flag">標記</th>
            </tr>
          </thead>
          <tbody>__REC_ROWS__</tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div class="eyebrow" style="margin-bottom:10px;">__MAIN_LOG_TITLE__</div>
      <div class="table-wrap">
        <table class="apple-table">
          <thead>
            <tr>
              <th data-zh="日期" data-en="Date">日期</th>
              <th data-zh="活動" data-en="Activity">活動</th>
              <th data-zh="類型" data-en="Type">類型</th>
              <th data-zh="距離" data-en="Dist">距離</th>
              <th data-zh="配速" data-en="Pace">配速</th>
              <th data-zh="心率" data-en="HR">心率</th>
              <th>EF</th>
              <th>TRIMP</th>
            </tr>
          </thead>
          <tbody>__MAIN_ROWS__</tbody>
        </table>
      </div>
    </div>
  </div>

  <footer>RunMetrics Local Telemetry · __DATE__</footer>
</main>

<script>
const CHART_I18N = __CHART_I18N__;

function parseRgbColor(c) {
  if (!c) return null;
  const s = String(c).trim().toLowerCase();
  if (!s || s === 'none' || s === 'transparent' || s.startsWith('url(')) return null;
  if (s === 'black') return [0, 0, 0];
  if (s === 'white') return [255, 255, 255];
  if (s.startsWith('#')) {
    let h = s.slice(1);
    if (h.length === 3) h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2];
    if (h.length === 6) {
      const r = parseInt(h.slice(0, 2), 16);
      const g = parseInt(h.slice(2, 4), 16);
      const b = parseInt(h.slice(4, 6), 16);
      if (!isNaN(r) && !isNaN(g) && !isNaN(b)) return [r, g, b];
    }
    return null;
  }
  if (s.startsWith('rgb(') || s.startsWith('rgba(')) {
    const inner = s.slice(s.indexOf('(') + 1, s.indexOf(')'));
    const parts = inner.split(',').map(x => parseFloat(x.trim()));
    if (parts.length >= 3 && parts.slice(0, 3).every(v => !isNaN(v))) {
      return [parts[0], parts[1], parts[2]];
    }
  }
  return null;
}

function neutralLum(c) {
  const rgb = parseRgbColor(c);
  if (!rgb) return null;
  const maxC = Math.max(rgb[0], rgb[1], rgb[2]);
  const minC = Math.min(rgb[0], rgb[1], rgb[2]);
  if (maxC - minC > 26) return null;
  return (0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]) / 255;
}

function syncGaugesTheme(isDark) {
  document.querySelectorAll('.garmin-gauge svg, svg.garmin-gauge').forEach(svg => {
    svg.querySelectorAll('text, tspan, path, circle, line, rect, polyline, polygon').forEach(el => {
      const tag = el.tagName.toLowerCase();
      const isText = (tag === 'text' || tag === 'tspan');
      const isRect = (tag === 'rect');
      ['fill', 'stroke'].forEach(attr => {
        const key = 'data-orig-' + attr;
        const styKey = 'data-orig-sty-' + attr;
        if (!el.hasAttribute(key)) {
          const av = el.getAttribute(attr);
          el.setAttribute(key, av !== null ? av : '__NONE__');
          el.setAttribute(styKey, el.style[attr] || '');
        }
        const origA = el.getAttribute(key);
        const origS = el.getAttribute(styKey);
        if (!isDark) {
          if (origA === '__NONE__') el.removeAttribute(attr);
          else el.setAttribute(attr, origA);
          el.style[attr] = origS;
          return;
        }
        const raw = origS || (origA !== '__NONE__' ? origA : '');
        if (!raw && isText && attr === 'fill') {
          const comp = window.getComputedStyle(el).fill;
          const clum = neutralLum(comp);
          if (clum !== null && clum < 0.42) el.style.fill = '#F5F5F7';
          return;
        }
        const lum = neutralLum(raw);
        if (lum === null) return;
        let next = null;
        if (isText && attr === 'fill') {
          if (lum < 0.42) next = '#F5F5F7';
          else if (lum <= 0.72) next = '#A1A1A6';
        } else if (isRect && attr === 'fill' && lum > 0.90) {
          const w = parseFloat(el.getAttribute('width') || '0');
          const h = parseFloat(el.getAttribute('height') || '0');
          if (w > 40 || h > 40) next = 'transparent';
        } else if (!isText) {
          if (lum >= 0.76 && lum <= 0.97) next = '#3A3A3C';
          else if (lum < 0.35 && attr === 'stroke') next = '#E5E5EA';
          else if (lum < 0.35 && attr === 'fill') next = '#F5F5F7';
        }
        if (next !== null) {
          if (origS) el.style[attr] = next;
          else el.setAttribute(attr, next);
        }
      });
    });
  });
}

function syncPlotlyTheme(isDark) {
  if (!window.Plotly) return;
  const ink = isDark ? '#F5F5F7' : '#1D1D1F';
  const ink2 = isDark ? '#AEAEB2' : '#6E6E73';
  const tick = isDark ? '#98989D' : '#86868B';
  const annInk = isDark ? '#E5E5EA' : '#3A3A3C';
  const grid = isDark ? '#2C2C2E' : '#F0F0F5';
  const line = isDark ? '#38383A' : '#E5E5EA';
  const surf = isDark ? '#1C1C1E' : '#FFFFFF';
  const polarBlue = isDark ? '#0A84FF' : '#007AFF';
  const polarFill = isDark ? 'rgba(10,132,255,0.22)' : 'rgba(0,122,255,0.16)';
  const barMuted = isDark ? '#48484A' : '#D1D1D6';

  document.querySelectorAll('.plotly-graph-div').forEach(el => {
    if (!el.data || !el.layout) return;
    const rel = {
      'font.color': ink,
      'legend.font.color': ink2,
    };
    Object.keys(el.layout).forEach(k => {
      if (/^xaxis[0-9]*$/.test(k)) {
        rel[k + '.linecolor'] = line;
        rel[k + '.tickfont.color'] = tick;
        rel[k + '.title.font.color'] = tick;
      } else if (/^yaxis[0-9]*$/.test(k)) {
        rel[k + '.gridcolor'] = grid;
        rel[k + '.zerolinecolor'] = line;
        rel[k + '.linecolor'] = line;
        rel[k + '.tickfont.color'] = tick;
        rel[k + '.title.font.color'] = tick;
      }
    });
    if (el.layout.annotations && el.layout.annotations.length) {
      el.layout.annotations.forEach((_, idx) => {
        rel['annotations[' + idx + '].font.color'] = annInk;
      });
    }
    if (el.layout.polar) {
      rel['polar.radialaxis.gridcolor'] = line;
      rel['polar.radialaxis.tickfont.color'] = isDark ? '#8E8E93' : '#AEAEB2';
      rel['polar.angularaxis.gridcolor'] = line;
      rel['polar.angularaxis.linecolor'] = line;
      rel['polar.angularaxis.tickfont.color'] = annInk;
    }
    Plotly.relayout(el, rel);

    el.data.forEach((tr, i) => {
      const nm = tr.name || '';
      if (el.id === 'chart-run-index' && i === 0) {
        Plotly.restyle(el, { 'line.color': polarBlue, 'marker.color': polarBlue, 'fillcolor': polarFill }, [i]);
      } else if (el.id === 'chart-economy') {
        if (tr.type === 'bar') {
          Plotly.restyle(el, { 'textfont.color': ink }, [i]);
        } else if (tr.type === 'scatter') {
          Plotly.restyle(el, {
            'line.color': isDark ? '#E5E5EA' : '#1D1D1F',
            'marker.color': surf,
            'marker.line.color': isDark ? '#E5E5EA' : '#1D1D1F',
          }, [i]);
        }
      } else if (nm === '睡眠分數' || nm === 'Sleep Score' || nm === '距離 (km)' || nm === 'Distance (km)') {
        Plotly.restyle(el, { 'line.color': ink }, [i]);
      } else if (nm === '最新訓練' || nm === 'Latest Run') {
        Plotly.restyle(el, { 'marker.line.color': ink }, [i]);
      } else if ((nm === '心跳 / km' || nm === 'Beats / km') && Array.isArray(tr.marker && tr.marker.color)) {
        const mapped = tr.marker.color.map(col => {
          const low = String(col).toLowerCase();
          return (low === '#d1d1d6' || low === '#48484a') ? barMuted : col;
        });
        Plotly.restyle(el, { 'marker.color': [mapped] }, [i]);
      }
    });
  });
}

function updateThemeBtnLabel() {
  const btn = document.getElementById('btn-theme');
  if (!btn) return;
  const isDark = document.documentElement.getAttribute('data-theme') === 'dark';
  const isEn = document.documentElement.lang === 'en';
  const lbl = isDark
    ? (isEn ? 'Switch to Light Mode' : '切換淺色模式')
    : (isEn ? 'Switch to Dark Mode' : '切換深色模式');
  btn.setAttribute('aria-label', lbl);
  btn.setAttribute('title', lbl);
}

function setTheme(theme) {
  const isDark = (theme === 'dark');
  document.documentElement.setAttribute('data-theme', isDark ? 'dark' : 'light');
  syncGaugesTheme(isDark);
  syncPlotlyTheme(isDark);
  updateThemeBtnLabel();
  try { localStorage.setItem('runmetrics_theme', isDark ? 'dark' : 'light'); } catch (e) {}
}

function toggleTheme() {
  const cur = document.documentElement.getAttribute('data-theme');
  setTheme(cur === 'dark' ? 'light' : 'dark');
}

function setLang(lang) {
  const isEn = (lang === 'en');
  document.documentElement.lang = isEn ? 'en' : 'zh-Hant';
  document.getElementById('btn-zh').classList.toggle('active', !isEn);
  document.getElementById('btn-en').classList.toggle('active', isEn);

  document.querySelectorAll('[data-zh][data-en]').forEach(el => {
    el.textContent = isEn ? el.getAttribute('data-en') : el.getAttribute('data-zh');
  });

  if (window.Plotly) {
    CHART_I18N.forEach(c => {
      const el = document.getElementById(c.id);
      if (!el || !el.data) return;
      const relayoutObj = Object.assign({}, isEn ? c.layout_en : c.layout_zh);
      const anns = isEn ? c.annotations_en : c.annotations_zh;
      if (anns && anns.length) {
        anns.forEach((txt, i) => { relayoutObj['annotations[' + i + '].text'] = txt; });
      }
      if (Object.keys(relayoutObj).length) {
        Plotly.relayout(el, relayoutObj);
      }
      const names = isEn ? c.traces_en : c.traces_zh;
      if (names && names.length) {
        names.forEach((n, i) => {
          if (i < el.data.length) Plotly.restyle(el, { name: n }, [i]);
        });
      }
      if (c.theta_zh && c.theta_en && el.data.length > 0) {
        Plotly.restyle(el, { theta: [isEn ? c.theta_en : c.theta_zh] }, [0]);
      }
    });
  }
  updateThemeBtnLabel();
  try { localStorage.setItem('runmetrics_lang', lang); } catch (e) {}
}

window.addEventListener('DOMContentLoaded', () => {
  try {
    const savedLang = localStorage.getItem('runmetrics_lang');
    if (savedLang === 'en') setLang('en');
  } catch (e) {}
  const curTheme = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
  syncGaugesTheme(curTheme === 'dark');
  syncPlotlyTheme(curTheme === 'dark');
  updateThemeBtnLabel();
});
</script>
<script id="rm-extra-data" type="application/json">__RM_EXTRA_JSON__</script>
<script>
/* rm-features-v1-js */
(function(){
  const NL = String.fromCharCode(10);
  const BOM = String.fromCharCode(0xFEFF);

  function loadExtra() {
    try {
      const el = document.getElementById('rm-extra-data');
      if (!el) return {};
      const txt = (el.textContent || '').trim();
      if (!txt || txt.indexOf('__RM_') === 0) return {};
      return JSON.parse(txt) || {};
    } catch (e) {
      return {};
    }
  }

  const RM = loadExtra();
  const state = {
    trendMetric: 're',
    predDist: '5k',
    rangeDays: 0,
    hmYear: null,
    hmMetric: 'km',
    planDistM: 5000,
    planStrategy: 'even',
    planSpreadPct: 1.5,
    planLongEvery1k: false,
    tblSearch: '',
    tblType: '__ALL__',
    tblDays: 0,
    tblPageSize: 10,
    tblPage: 1,
    printing: false,
    wasDarkBeforePrint: false,
  };

  function isEn() { return document.documentElement.lang === 'en'; }
  function isDark() { return document.documentElement.getAttribute('data-theme') === 'dark'; }
  function t(zh, en) { return isEn() ? en : zh; }

  function escHtml(s) {
    return String(s == null ? '' : s)
      .split('&').join('&amp;')
      .split('<').join('&lt;')
      .split('>').join('&gt;')
      .split('"').join('&quot;');
  }

  function fmtTime(sec) {
    if (sec == null || !isFinite(sec) || sec <= 0) return '--';
    const r = Math.round(sec);
    const h = Math.floor(r / 3600);
    const m = Math.floor((r % 3600) / 60);
    const s = r % 60;
    const mm = h > 0 ? String(m).padStart(2, '0') : String(m);
    const ss = String(s).padStart(2, '0');
    return h > 0 ? (h + ':' + mm + ':' + ss) : (mm + ':' + ss);
  }

  function fmtPace(secPerKm) {
    if (secPerKm == null || !isFinite(secPerKm) || secPerKm <= 0) return '--';
    const r = Math.round(secPerKm);
    const m = Math.floor(r / 60);
    const s = r % 60;
    return m + ':' + String(s).padStart(2, '0');
  }

  function vo2FromV(v) { return -4.60 + 0.182258 * v + 0.000104 * v * v; }
  function pctVo2FromT(tm) { return 0.8 + 0.1894393 * Math.exp(-0.012778 * tm) + 0.2989558 * Math.exp(-0.1932605 * tm); }
  function calcVdot(distM, timeS) {
    if (!distM || !timeS || timeS <= 0) return null;
    const tm = timeS / 60.0;
    const v = vo2FromV(distM / tm) / pctVo2FromT(tm);
    return (isFinite(v) && v >= 15 && v <= 95) ? v : null;
  }
  function solveTimeS(vdot, distM) {
    if (!vdot || vdot < 20 || vdot > 95) return null;
    let lo = 0.5, hi = 600.0;
    for (let i = 0; i < 52; i++) {
      const mid = 0.5 * (lo + hi);
      const est = vo2FromV(distM / mid) / pctVo2FromT(mid);
      if (est > vdot) lo = mid; else hi = mid;
    }
    return 0.5 * (lo + hi) * 60.0;
  }

  function extractDate(str) {
    const m = String(str || '').match(/([0-9]{4}-[0-9]{2}-[0-9]{2})/);
    return m ? m[1] : null;
  }

  function parseIsoDate(s) {
    const p = String(s).split('-');
    return new Date(Number(p[0]), Number(p[1]) - 1, Number(p[2]));
  }

  function addDaysIso(iso, delta) {
    const d = parseIsoDate(iso);
    d.setDate(d.getDate() + delta);
    return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
  }

  function refDateIso() {
    if (RM.report_date) return RM.report_date;
    const now = new Date();
    return now.getFullYear() + '-' + String(now.getMonth() + 1).padStart(2, '0') + '-' + String(now.getDate()).padStart(2, '0');
  }

  function findSectionHead(keywords) {
    const heads = document.querySelectorAll('.section-head');
    for (let i = 0; i < heads.length; i++) {
      const h = heads[i].querySelector('h2') || heads[i];
      const txt = (h.getAttribute('data-zh') || '') + ' ' + (h.getAttribute('data-en') || '') + ' ' + (h.textContent || '');
      for (let j = 0; j < keywords.length; j++) {
        if (txt.indexOf(keywords[j]) !== -1) return heads[i];
      }
    }
    return null;
  }

  function sectionInsertPoint(secHead) {
    if (!secHead) return null;
    let cur = secHead;
    while (cur.nextElementSibling) {
      const nx = cur.nextElementSibling;
      if (nx.classList && nx.classList.contains('section-head')) break;
      if (nx.tagName && nx.tagName.toLowerCase() === 'footer') break;
      cur = nx;
    }
    return cur;
  }

  function insertAfter(refNode, newNode) {
    const wrap = document.querySelector('.wrap') || document.body;
    const footer = wrap.querySelector('footer');
    if (refNode && refNode.parentNode) {
      refNode.parentNode.insertBefore(newNode, refNode.nextSibling);
    } else if (footer && footer.parentNode) {
      footer.parentNode.insertBefore(newNode, footer);
    } else {
      wrap.appendChild(newNode);
    }
  }

  function isNeutralColor(col) {
    if (!col) return true;
    const s = String(col).trim().toLowerCase();
    if (!s || s === 'none' || s === 'transparent') return true;
    let rgb = null;
    if (s.indexOf('#') === 0) {
      let h = s.slice(1);
      if (h.length === 3) h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2];
      if (h.length === 6) rgb = [parseInt(h.slice(0,2),16), parseInt(h.slice(2,4),16), parseInt(h.slice(4,6),16)];
    } else if (s.indexOf('rgb') === 0) {
      const ps = s.slice(s.indexOf('(') + 1, s.indexOf(')')).split(',').map(parseFloat);
      if (ps.length >= 3) rgb = ps.slice(0, 3);
    }
    if (!rgb) return false;
    return (Math.max(rgb[0], rgb[1], rgb[2]) - Math.min(rgb[0], rgb[1], rgb[2])) < 24;
  }

  /* ---------- 1. GARMIN NATIVE ROUNDED GAUGES ---------- */
  function arcEndpointToCenter(x1, y1, r, la, sw, x2, y2) {
    const mx = 0.5 * (x1 + x2);
    const my = 0.5 * (y1 + y2);
    const dx = 0.5 * (x1 - x2);
    const dy = 0.5 * (y1 - y2);
    const d2 = dx * dx + dy * dy;
    let rr = r;
    if (d2 > rr * rr) rr = Math.sqrt(d2);
    const h = Math.sqrt(Math.max(0, rr * rr - d2) / Math.max(d2, 1e-9));
    const sign = (la === sw) ? -1 : 1;
    return { cx: mx + sign * dy * h, cy: my - sign * dx * h, r: rr };
  }

  function normSpan(a1, a2, sw) {
    let d = a2 - a1;
    if (sw === 1) {
      while (d <= 0) d += 2 * Math.PI;
    } else {
      while (d >= 0) d -= 2 * Math.PI;
    }
    return d;
  }

  function styleGaugeDots(svg, darkMode) {
    const surfCol = darkMode ? '#1B1D21' : '#FFFFFF';
    const dotCol = darkMode ? '#E8EAEE' : '#FFFFFF';
    const circles = svg.querySelectorAll('circle');
    circles.forEach(c => {
      if (c.getAttribute('data-rm-dot') === '1') {
        c.setAttribute('stroke', surfCol);
        if (c.getAttribute('data-rm-dot-kind') === 'outer') {
          c.setAttribute('fill', dotCol);
        }
        return;
      }
      const r = parseFloat(c.getAttribute('r') || '0');
      const sw = parseFloat(c.getAttribute('stroke-width') || '0');
      if (r >= 2.5 && r <= 16 && sw <= 8) {
        const dash = c.getAttribute('stroke-dasharray');
        if (dash) return;
        const fill = c.getAttribute('fill') || '';
        const stroke = c.getAttribute('stroke') || '';
        if (fill.toLowerCase() === 'none' && !stroke) return;
        c.setAttribute('data-rm-dot', '1');
        if (r >= 5.5) {
          c.setAttribute('data-rm-dot-kind', 'outer');
          c.setAttribute('r', String(Math.min(r, 8.2)));
          c.setAttribute('fill', dotCol);
          c.setAttribute('stroke', surfCol);
          c.setAttribute('stroke-width', '3');
          c.style.filter = darkMode
            ? 'drop-shadow(0 1px 4px rgba(0,0,0,0.55))'
            : 'drop-shadow(0 1px 3px rgba(0,0,0,0.22))';
        } else {
          c.setAttribute('data-rm-dot-kind', 'inner');
          if (isNeutralColor(fill)) {
            c.setAttribute('stroke', surfCol);
          }
        }
      }
    });
  }

function roundGarminGauges() {
  const svgs = document.querySelectorAll('.garmin-gauge svg, svg.garmin-gauge');
  const normAngle = a => ((a - Math.PI / 2) % (2 * Math.PI) + 2 * Math.PI) % (2 * Math.PI);

  function arcCenter(x1, y1, rx, ry, laf, sf, x2, y2) {
    const dx = (x2 - x1) / 2;
    const dy = (y2 - y1) / 2;
    const d = Math.hypot(dx, dy);
    if (d < 1e-6) return null;
    const r = Math.max(Math.abs(rx), Math.abs(ry), d);
    const h = Math.sqrt(Math.max(0, r * r - d * d));
    const sign = (laf !== sf) ? 1 : -1;
    return {
      cx: (x1 + x2) / 2 + sign * h * (-dy / d),
      cy: (y1 + y2) / 2 + sign * h * (dx / d)
    };
  }

  function addCap(seg, cx, cy, r, fill) {
    if (!fill || fill === 'none' || fill === 'transparent' || !(r > 0)) return;
    const cap = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
    cap.setAttribute('class', 'rm-end-cap');
    cap.setAttribute('cx', cx.toFixed(2));
    cap.setAttribute('cy', cy.toFixed(2));
    cap.setAttribute('r', r.toFixed(2));
    cap.setAttribute('fill', fill);
    if (seg.opacity && seg.opacity !== '1') cap.setAttribute('opacity', seg.opacity);
    seg.el.parentNode.insertBefore(cap, seg.el.nextSibling);
  }

  function pickExtremeEndpoints(endpoints) {
    if (!endpoints.length) return [];
    let minA = Infinity;
    let maxA = -Infinity;
    endpoints.forEach(p => {
      if (p.ang < minA) minA = p.ang;
      if (p.ang > maxA) maxA = p.ang;
    });
    const tol = 0.05; // 約 3 度，若底層背景軌與前景色塊重疊，優先取前景色塊
    const pickBest = target => {
      const cands = endpoints.filter(p => Math.abs(p.ang - target) <= tol);
      cands.sort((a, b) => a.order - b.order);
      return cands[cands.length - 1];
    };
    const first = pickBest(minA);
    const last = pickBest(maxA);
    return (first && last && first !== last) ? [first, last] : (first ? [first] : []);
  }

  svgs.forEach(svg => {
    svg.style.overflow = 'visible';
    svg.querySelectorAll('.rm-end-cap').forEach(c => c.remove());

    const paths = Array.from(svg.querySelectorAll('path'));
    const strokePts = [];
    const wedgePts = [];

    const num = '([0-9eE.+-]+)';
    const ws = '[ \\t,]*';
    const ws1 = '[ \\t,]+';
    const edge = '[ \\t\\r\\n]*';
    const strokeRe = new RegExp(
      '^' + edge + 'M' + ws + num + ws1 + num + ws +
      'A' + ws + num + ws1 + num + ws1 + num + ws + '([01])' + ws + '([01])' + ws + num + ws1 + num +
      edge + '$'
    );
    const wedgeRe = new RegExp(
      '^' + edge + 'M' + ws + num + ws1 + num + ws +
      'A' + ws + num + ws1 + num + ws1 + num + ws + '([01])' + ws + '([01])' + ws + num + ws1 + num + ws +
      'L' + ws + num + ws1 + num + ws +
      'A' + ws + num + ws1 + num + ws1 + num + ws + '([01])' + ws + '([01])' + ws + num + ws1 + num
    );

    paths.forEach((el, order) => {
      const d = el.getAttribute('d') || '';
      const cs = window.getComputedStyle(el);
      const fill = (el.getAttribute('fill') || el.style.fill || cs.fill || '').trim().toLowerCase();
      const sw = parseFloat(el.getAttribute('stroke-width') || el.style.strokeWidth || cs.strokeWidth || '0');
      const stroke = (el.getAttribute('stroke') || el.style.stroke || cs.stroke || '').trim();
      const opacity = (el.getAttribute('opacity') || el.style.opacity || '').trim();

      const wm = d.match(wedgeRe);
      if (wm && fill && fill !== 'none' && fill !== 'transparent') {
        const x1 = +wm[1], y1 = +wm[2], rx1 = +wm[3], ry1 = +wm[4];
        const laf1 = +wm[6], sf1 = +wm[7], x2 = +wm[8], y2 = +wm[9];
        const x3 = +wm[10], y3 = +wm[11], x4 = +wm[17], y4 = +wm[18];
        const c = arcCenter(x1, y1, rx1, ry1, laf1, sf1, x2, y2);
        if (c) {
          const m1x = (x1 + x4) / 2, m1y = (y1 + y4) / 2, r1 = Math.hypot(x1 - x4, y1 - y4) / 2;
          const m2x = (x2 + x3) / 2, m2y = (y2 + y3) / 2, r2 = Math.hypot(x2 - x3, y2 - y3) / 2;
          wedgePts.push({ el, order, opacity, cx: m1x, cy: m1y, r: r1, fill, ang: normAngle(Math.atan2(m1y - c.cy, m1x - c.cx)) });
          wedgePts.push({ el, order, opacity, cx: m2x, cy: m2y, r: r2, fill, ang: normAngle(Math.atan2(m2y - c.cy, m2x - c.cx)) });
        }
        return;
      }

      const sm = d.match(strokeRe);
      if (sm && sw > 0 && stroke && stroke !== 'none' && stroke !== 'transparent') {
        el.setAttribute('stroke-linecap', 'butt');
        el.style.strokeLinecap = 'butt';
        const x1 = +sm[1], y1 = +sm[2], rx = +sm[3], ry = +sm[4];
        const laf = +sm[6], sf = +sm[7], x2 = +sm[8], y2 = +sm[9];
        const c = arcCenter(x1, y1, rx, ry, laf, sf, x2, y2);
        if (c) {
          strokePts.push({ el, order, opacity, cx: x1, cy: y1, r: sw / 2, fill: stroke, ang: normAngle(Math.atan2(y1 - c.cy, x1 - c.cx)) });
          strokePts.push({ el, order, opacity, cx: x2, cy: y2, r: sw / 2, fill: stroke, ang: normAngle(Math.atan2(y2 - c.cy, x2 - c.cx)) });
        }
      }
    });

    pickExtremeEndpoints(strokePts).forEach(p => addCap(p, p.cx, p.cy, p.r, p.fill));
    pickExtremeEndpoints(wedgePts).forEach(p => addCap(p, p.cx, p.cy, p.r, p.fill));
    svg.setAttribute('data-rm-rounded', '1');
  });
}

  /* ---------- 2. 28-DAY LOAD FOCUS CARD ---------- */
  function buildLoadFocusCard() {
    const lf = RM.load_focus;
    if (!lf) return;
    const card = document.createElement('div');
    card.className = 'card';
    card.id = 'rm-load-focus';

    function statusPill(val, lo, hi) {
      if (val < lo) return { zh: '偏低', en: 'Low', cls: 'pill-amber' };
      if (val > hi) return { zh: '偏高', en: 'High', cls: 'pill-red' };
      return { zh: '理想', en: 'Optimal', cls: 'pill-green' };
    }

    const items = [
      { key: 'low', zh: '低強度有氧', en: 'Low Aerobic', col: '#4C9AFF', val: Number(lf.low_pct || 0), load: lf.low_load, lo: 45, hi: 65 },
      { key: 'high', zh: '高強度有氧', en: 'High Aerobic', col: '#E5A048', val: Number(lf.high_pct || 0), load: lf.high_load, lo: 25, hi: 45 },
      { key: 'anaerobic', zh: '無氧訓練', en: 'Anaerobic', col: '#AF52DE', val: Number(lf.anaerobic_pct || 0), load: lf.anaerobic_load, lo: 5, hi: 20 },
    ];

    const stackHtml = items.map(it =>
      '<div class="rm-lf-seg" style="width:' + Math.max(0, it.val).toFixed(1) + '%;background:' + it.col + ';" title="' + it.zh + ' ' + it.val.toFixed(1) + '%"></div>'
    ).join('');

    const gridHtml = items.map(it => {
      const st = statusPill(it.val, it.lo, it.hi);
      const loadTxt = (it.load != null && isFinite(it.load)) ? (' · ' + Number(it.load).toFixed(0)) : '';
      return '<div class="rm-lf-item">' +
        '<div class="rm-lf-top">' +
          '<span class="rm-lf-name"><span class="rm-lf-dot" style="background:' + it.col + ';"></span><span data-zh="' + it.zh + '" data-en="' + it.en + '">' + t(it.zh, it.en) + '</span></span>' +
          '<span class="pill ' + st.cls + '" data-zh="' + st.zh + '" data-en="' + st.en + '">' + t(st.zh, st.en) + '</span>' +
        '</div>' +
        '<div class="rm-lf-track">' +
          '<div class="rm-lf-zone" style="left:' + it.lo + '%;width:' + (it.hi - it.lo) + '%;"></div>' +
          '<div class="rm-lf-fill" style="width:' + Math.min(100, Math.max(0, it.val)).toFixed(1) + '%;background:' + it.col + ';"></div>' +
        '</div>' +
        '<div class="rm-lf-meta">' +
          '<span class="num"><b>' + it.val.toFixed(1) + '%</b>' + loadTxt + '</span>' +
          '<span data-zh="參考區間 ' + it.lo + '-' + it.hi + '%" data-en="Target ' + it.lo + '-' + it.hi + '%">' + t('參考區間 ' + it.lo + '-' + it.hi + '%', 'Target ' + it.lo + '-' + it.hi + '%') + '</span>' +
        '</div>' +
      '</div>';
    }).join('');

    const srcBadge = lf.source === 'native'
      ? '<span class="pill pill-green" data-zh="Garmin 28日負荷" data-en="Native 28d Load">' + t('Garmin 28日負荷', 'Native 28d Load') + '</span>'
      : '<span class="pill pill-neutral" data-zh="由近 28 天訓練估算" data-en="Estimated from 28d runs">' + t('由近 28 天訓練估算', 'Estimated from 28d runs') + '</span>';

    const hintZh = lf.hint_zh || '虛線框為常見訓練配比參考區間，實際比例可依比賽距離調整。';
    const hintEn = lf.hint_en || 'Dashed bands show general target ranges; adjust based on your goal race.';

    card.innerHTML =
      '<div class="rm-card-head" style="margin-bottom:4px;">' +
        '<div>' +
          '<div class="eyebrow" data-zh="28 天負荷焦點" data-en="28-Day Load Focus">' + t('28 天負荷焦點', '28-Day Load Focus') + '</div>' +
          '<h3 class="rm-card-title" data-zh="訓練強度分佈與平衡建議" data-en="Training Intensity Distribution">' + t('訓練強度分佈與平衡建議', 'Training Intensity Distribution') + '</h3>' +
        '</div>' +
        srcBadge +
      '</div>' +
      '<div class="rm-lf-stack">' + stackHtml + '</div>' +
      '<div class="rm-lf-grid">' + gridHtml + '</div>' +
      '<p class="rm-lf-hint" data-zh="' + escHtml(hintZh) + '" data-en="' + escHtml(hintEn) + '">' + escHtml(t(hintZh, hintEn)) + '</p>';

    const ovHead = findSectionHead(['核心指標', '總覽', 'Overview']);
    insertAfter(sectionInsertPoint(ovHead) || document.querySelector('.two-col'), card);
  }

  /* ---------- 3. LONG-TERM TREND CURVE + RANGE SYNC ---------- */
  function trendSeries() {
    const raw = (RM.trend_history && RM.trend_history.length) ? RM.trend_history : (RM.econ_history || []);
    return raw.slice().sort((a, b) => String(a.date).localeCompare(String(b.date)));
  }

  function movingAvg(arr, win) {
    const out = [];
    for (let i = 0; i < arr.length; i++) {
      const vals = [];
      for (let j = Math.max(0, i - win + 1); j <= i; j++) {
        if (arr[j] != null && isFinite(arr[j])) vals.push(arr[j]);
      }
      out.push(vals.length >= 2 ? (vals.reduce((a, b) => a + b, 0) / vals.length) : null);
    }
    return out;
  }

  function syncExistingChartsRange(days) {
    if (!window.Plotly) return;
    const ref = refDateIso();
    const cutoff = days > 0 ? addDaysIso(ref, -(days - 1)) : null;
    document.querySelectorAll('.plotly-graph-div').forEach(el => {
      if (el.id === 'rm-chart-trend' || !el.data || !el.data.length || !el.layout) return;
      if (el.layout.polar) return;
      const xs = el.data[0].x;
      if (!Array.isArray(xs) || xs.length < 2) return;
      const dates = xs.map(extractDate);
      const validCount = dates.filter(Boolean).length;
      if (validCount < Math.max(2, Math.floor(xs.length * 0.7))) return;
      if (!cutoff) {
        Plotly.relayout(el, { 'xaxis.autorange': true });
        return;
      }
      const pureIso = String(xs[0]).match(/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/);
      if (pureIso) {
        Plotly.relayout(el, { 'xaxis.range': [cutoff, ref] });
      } else {
        let startIdx = -1;
        for (let i = 0; i < dates.length; i++) {
          if (dates[i] && dates[i] >= cutoff) { startIdx = i; break; }
        }
        if (startIdx >= 0) {
          Plotly.relayout(el, { 'xaxis.range': [startIdx - 0.5, xs.length - 0.5] });
        }
      }
    });
  }

  function renderTrendPlot() {
    const plotEl = document.getElementById('rm-chart-trend');
    const predRow = document.getElementById('rm-pred-row');
    const deltaEl = document.getElementById('rm-trend-delta');
    if (!plotEl || !window.Plotly) return;

    const all = trendSeries();
    const ref = refDateIso();
    const cutoff = state.rangeDays > 0 ? addDaysIso(ref, -(state.rangeDays - 1)) : null;
    const rows = cutoff ? all.filter(r => r.date >= cutoff) : all;

    if (predRow) predRow.style.display = (state.trendMetric === 'pred') ? 'flex' : 'none';

    const dk = isDark();
    const ink = dk ? '#E2E4E9' : '#1D1D1F';
    const ink2 = dk ? '#9A9FA8' : '#6E6E73';
    const tick = dk ? '#848993' : '#86868B';
    const grid = dk ? '#262930' : '#F0F0F5';
    const line = dk ? '#333740' : '#E5E5EA';

    let pts = [];
    let yTitle = '';
    let mainColor = dk ? '#4C9AFF' : '#007AFF';
    let traceName = '';
    let secondary = null;
    let invertY = false;
    let isTimeFmt = false;
    let deltaGoodWhenLower = false;
    let unit = '';

    if (state.trendMetric === 're') {
      pts = rows.filter(r => r.re_ml_kg_km != null).map(r => ({ d: r.date, y: Number(r.re_ml_kg_km) }));
      yTitle = t('估計耗氧 ml/kg/km (越低越省)', 'Est. O2 Cost ml/kg/km (lower=better)');
      mainColor = dk ? '#4CC38A' : '#34C759';
      traceName = t('耗氧量 (ml/kg/km)', 'O2 Cost (ml/kg/km)');
      deltaGoodWhenLower = true;
      unit = ' ml/kg/km';
    } else if (state.trendMetric === 'escore') {
      pts = rows.filter(r => r.economy_score != null).map(r => ({ d: r.date, y: Number(r.economy_score) }));
      yTitle = t('經濟性評分', 'Economy Score');
      mainColor = dk ? '#4C9AFF' : '#007AFF';
      traceName = t('經濟性評分', 'Economy Score');
      unit = '';
    } else if (state.trendMetric === 'vdot') {
      pts = rows.filter(r => r.vdot != null).map(r => ({ d: r.date, y: Number(r.vdot) }));
      const vo2pts = rows.filter(r => r.vo2max != null).map(r => ({ d: r.date, y: Number(r.vo2max) }));
      if (!pts.length && vo2pts.length) {
        pts = vo2pts;
        traceName = 'VO2 Max';
        mainColor = '#AF52DE';
      } else {
        traceName = t('估算 VDOT', 'Est. VDOT');
        mainColor = dk ? '#E5A048' : '#FF9500';
        if (vo2pts.length) {
          secondary = {
            x: vo2pts.map(p => p.d),
            y: vo2pts.map(p => p.y),
            name: 'VO2 Max',
            color: '#AF52DE',
          };
        }
      }
      yTitle = 'VDOT / VO2 Max';
      unit = '';
    } else {
      const keyMap = { '1500m': 'pred_1500_s', '3000m': 'pred_3000_s', '5k': 'pred_5k_s', '10k': 'pred_10k_s', 'hm': 'pred_hm_s' };
      const fld = keyMap[state.predDist] || 'pred_5k_s';
      pts = rows.filter(r => r[fld] != null).map(r => ({ d: r.date, y: Number(r[fld]) }));
      yTitle = t('預測完賽時間 (越低越快)', 'Predicted Time (lower=faster)');
      mainColor = dk ? '#4C9AFF' : '#007AFF';
      traceName = state.predDist.toUpperCase() + ' ' + t('預測成績', 'Predicted');
      invertY = true;
      isTimeFmt = true;
      deltaGoodWhenLower = true;
    }

    if (!pts.length) {
      Plotly.purge(plotEl);
      plotEl.innerHTML = '<p class="muted" style="padding:36px 12px;text-align:center;">' + t('目前區間尚無足夠紀錄，繼續同步後將自動累積趨勢。', 'Not enough points in this range yet; snapshots will accumulate on future runs.') + '</p>';
      if (deltaEl) deltaEl.style.display = 'none';
      return;
    }

    const xs = pts.map(p => p.d);
    const ys = pts.map(p => p.y);
    const customTxt = isTimeFmt ? ys.map(fmtTime) : ys.map(v => v.toFixed(1) + unit);

    if (deltaEl && ys.length >= 2) {
      const diff = ys[ys.length - 1] - ys[0];
      const good = deltaGoodWhenLower ? (diff <= 0) : (diff >= 0);
      deltaEl.style.display = 'inline-flex';
      deltaEl.className = 'pill ' + (good ? 'pill-green' : 'pill-amber');
      if (isTimeFmt) {
        const sign = diff < 0 ? '-' : '+';
        deltaEl.textContent = t('區間變化 ', 'Change ') + sign + fmtTime(Math.abs(diff));
      } else {
        deltaEl.textContent = t('區間變化 ', 'Change ') + (diff >= 0 ? '+' : '') + diff.toFixed(1) + unit;
      }
    } else if (deltaEl) {
      deltaEl.style.display = 'inline-flex';
      deltaEl.className = 'pill pill-neutral';
      deltaEl.textContent = t('已建立首筆快照（' + xs.length + ' 筆）', 'Snapshot count: ' + xs.length);
    }

    const traces = [{
      x: xs,
      y: ys,
      text: customTxt,
      mode: ys.length === 1 ? 'markers' : 'lines+markers',
      name: traceName,
      line: { color: mainColor, width: 2.3, shape: 'spline', smoothing: 0.5 },
      marker: { size: ys.length === 1 ? 10 : 6.5, color: mainColor },
      hovertemplate: isTimeFmt ? '%{x}<br><b>%{text}</b><extra>' + traceName + '</extra>' : '%{x}<br><b>%{y:.1f}</b>' + unit + '<extra>' + traceName + '</extra>',
    }];

    if (ys.length >= 4) {
      const ma = movingAvg(ys, Math.min(5, ys.length));
      traces.push({
        x: xs,
        y: ma,
        mode: 'lines',
        name: t('移動平均', 'Moving Avg'),
        line: { color: dk ? '#CFD4DC' : '#1D1D1F', width: 1.6, dash: 'dot' },
        hovertemplate: isTimeFmt ? '%{x}<br>MA: %{y:.0f}s<extra></extra>' : '%{x}<br>MA: %{y:.1f}' + unit + '<extra></extra>',
      });
    }

    if (secondary) {
      traces.push({
        x: secondary.x,
        y: secondary.y,
        mode: 'lines+markers',
        name: secondary.name,
        line: { color: secondary.color, width: 2, dash: 'dash' },
        marker: { size: 6, color: secondary.color },
        hovertemplate: '%{x}<br><b>%{y:.1f}</b><extra>' + secondary.name + '</extra>',
      });
    }

    const yAxisCfg = {
      title: { text: yTitle, font: { color: tick, size: 11.5 } },
      gridcolor: grid, zerolinecolor: line, linecolor: line,
      tickfont: { color: tick, size: 11 },
      autorange: invertY ? 'reversed' : true,
    };

    if (isTimeFmt) {
      const mn = Math.min.apply(null, ys);
      const mx = Math.max.apply(null, ys);
      const span = Math.max(30, mx - mn);
      const step = span <= 90 ? 15 : (span <= 240 ? 30 : (span <= 600 ? 60 : 120));
      const tStart = Math.floor((mn - step * 0.5) / step) * step;
      const tEnd = Math.ceil((mx + step * 0.5) / step) * step;
      const tvals = [];
      for (let v = tStart; v <= tEnd; v += step) tvals.push(v);
      if (tvals.length >= 2 && tvals.length <= 12) {
        yAxisCfg.tickvals = tvals;
        yAxisCfg.ticktext = tvals.map(fmtTime);
      }
    }

    plotEl.innerHTML = '';
    Plotly.newPlot(plotEl, traces, {
      paper_bgcolor: 'rgba(0,0,0,0)',
      plot_bgcolor: 'rgba(0,0,0,0)',
      font: { family: '-apple-system, BlinkMacSystemFont, PingFang TC, Noto Sans TC, sans-serif', color: ink },
      margin: { t: 18, r: 24, b: 44, l: 62 },
      height: 310,
      showlegend: true,
      legend: { orientation: 'h', y: 1.12, x: 0, font: { color: ink2, size: 11.5 } },
      xaxis: { type: 'date', linecolor: line, tickfont: { color: tick, size: 11 }, gridcolor: 'rgba(0,0,0,0)' },
      yaxis: yAxisCfg,
      hovermode: 'x unified',
    }, { responsive: true, displayModeBar: false });
  }

  function buildTrendCard() {
    const card = document.createElement('div');
    card.className = 'card';
    card.id = 'rm-trend-card';
    card.innerHTML =
      '<div class="rm-card-head">' +
        '<div>' +
          '<div class="eyebrow" data-zh="長期趨勢追蹤" data-en="Long-Term Trend">' + t('長期趨勢追蹤', 'Long-Term Trend') + '</div>' +
          '<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:2px;">' +
            '<h3 class="rm-card-title" data-zh="耗氧量・VDOT・預測成績演進" data-en="Economy, VDOT & Race Projection">' + t('耗氧量・VDOT・預測成績演進', 'Economy, VDOT & Race Projection') + '</h3>' +
            '<span class="pill pill-neutral" id="rm-trend-delta" style="display:none;"></span>' +
          '</div>' +
        '</div>' +
        '<div class="rm-trend-controls">' +
          '<div class="rm-seg" id="rm-trend-tabs">' +
            '<button type="button" data-m="re" class="active" data-zh="耗氧量" data-en="O2 Cost">' + t('耗氧量', 'O2 Cost') + '</button>' +
            '<button type="button" data-m="escore" data-zh="經濟評分" data-en="Score">' + t('經濟評分', 'Score') + '</button>' +
            '<button type="button" data-m="vdot" data-zh="VDOT / VO2" data-en="VDOT / VO2">VDOT / VO2</button>' +
            '<button type="button" data-m="pred" data-zh="預測成績" data-en="Projected">' + t('預測成績', 'Projected') + '</button>' +
          '</div>' +
          '<div class="rm-seg" id="rm-range-tabs">' +
            '<button type="button" data-d="14">14D</button>' +
            '<button type="button" data-d="28">28D</button>' +
            '<button type="button" data-d="90">90D</button>' +
            '<button type="button" data-d="0" class="active" data-zh="全部" data-en="All">' + t('全部', 'All') + '</button>' +
          '</div>' +
        '</div>' +
      '</div>' +
      '<div class="rm-pred-pills" id="rm-pred-row" style="display:none;">' +
        '<button type="button" data-pd="1500m">1500m</button>' +
        '<button type="button" data-pd="3000m">3000m</button>' +
        '<button type="button" data-pd="5k" class="active">5K</button>' +
        '<button type="button" data-pd="10k">10K</button>' +
        '<button type="button" data-pd="hm" data-zh="半馬" data-en="HM">' + t('半馬', 'HM') + '</button>' +
      '</div>' +
      '<div id="rm-chart-trend" class="rm-trend-plot"></div>' +
      '<p class="muted" style="margin:8px 0 0;font-size:12px;" data-zh="每日執行 daily_coach.py 時會自動把當日快照寫入 trend_history.json；時間範圍切換會同步套用至頁面上其他日期折線圖。" data-en="Snapshots are automatically saved to trend_history.json each run. Range pills also sync with other date-based charts.">' + t('每日執行 daily_coach.py 時會自動把當日快照寫入 trend_history.json；時間範圍切換會同步套用至頁面上其他日期折線圖。', 'Snapshots are automatically saved to trend_history.json each run. Range pills also sync with other date-based charts.') + '</p>';

    const econHead = findSectionHead(['經濟性', 'Economy']);
    insertAfter(sectionInsertPoint(econHead), card);

    const nav = document.querySelector('.nav-links');
    if (nav && !document.getElementById('rm-nav-trend')) {
      const a = document.createElement('a');
      a.id = 'rm-nav-trend';
      a.href = '#rm-trend-card';
      a.setAttribute('data-zh', '趨勢');
      a.setAttribute('data-en', 'Trend');
      a.textContent = t('趨勢', 'Trend');
      nav.appendChild(a);
    }

    card.querySelectorAll('#rm-trend-tabs button').forEach(btn => {
      btn.addEventListener('click', () => {
        card.querySelectorAll('#rm-trend-tabs button').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        state.trendMetric = btn.getAttribute('data-m');
        renderTrendPlot();
      });
    });
    card.querySelectorAll('#rm-range-tabs button').forEach(btn => {
      btn.addEventListener('click', () => {
        card.querySelectorAll('#rm-range-tabs button').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        state.rangeDays = parseInt(btn.getAttribute('data-d'), 10) || 0;
        renderTrendPlot();
        syncExistingChartsRange(state.rangeDays);
      });
    });
    card.querySelectorAll('#rm-pred-row button').forEach(btn => {
      btn.addEventListener('click', () => {
        card.querySelectorAll('#rm-pred-row button').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        state.predDist = btn.getAttribute('data-pd');
        renderTrendPlot();
      });
    });

    renderTrendPlot();
  }

  /* ---------- 4. ANNUAL CALENDAR HEATMAP ---------- */
  function hmPalette(darkMode) {
    return darkMode
      ? ['#24272E', '#1E4638', '#286A50', '#38966E', '#4CC38A']
      : ['#EBEDF0', '#C6EED3', '#7CD99A', '#34C759', '#1B873A'];
  }

  function renderHeatmap() {
    const wrap = document.getElementById('rm-hm-body');
    const kpiBox = document.getElementById('rm-hm-kpis');
    const legBox = document.getElementById('rm-hm-legend');
    const tip = document.getElementById('rm-tip');
    if (!wrap) return;

    const runs = RM.runs || [];
    const yr = state.hmYear;
    const byDate = {};
    let runDays = 0, totalVal = 0, bestDay = 0, bestDayDate = '';

    runs.forEach(r => {
      if (!r.date || r.date.slice(0, 4) !== String(yr)) return;
      if (!byDate[r.date]) byDate[r.date] = { km: 0, load: 0, min: 0, count: 0, names: [] };
      const b = byDate[r.date];
      b.km += Number(r.distance_km || 0);
      b.load += Number(r.load || (r.duration_min || r.distance_km * 6 || 0));
      b.min += Number(r.duration_min || 0);
      b.count += 1;
      if (r.name) b.names.push(r.name);
    });

    const metric = state.hmMetric;
    const vals = [];
    Object.keys(byDate).sort().forEach(d => {
      const v = byDate[d][metric];
      if (v > 0) {
        runDays += 1;
        totalVal += v;
        vals.push(v);
        if (v > bestDay) { bestDay = v; bestDayDate = d; }
      }
    });
    vals.sort((a, b) => a - b);

    // Longest streak within year
    let maxStreak = 0, curStreak = 0;
    const startD = new Date(yr, 0, 1);
    const endD = new Date(yr, 11, 31);
    const today = parseIsoDate(refDateIso());
    for (let d = new Date(startD); d <= endD; d.setDate(d.getDate() + 1)) {
      const iso = d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
      if (byDate[iso] && byDate[iso][metric] > 0) {
        curStreak += 1;
        if (curStreak > maxStreak) maxStreak = curStreak;
      } else {
        curStreak = 0;
      }
    }

    const weeksElapsed = (yr === today.getFullYear())
      ? Math.max(1, Math.ceil(((today - startD) / 86400000 + 1) / 7))
      : 52;
    const unit = metric === 'km' ? ' km' : (metric === 'min' ? ' min' : '');

    if (kpiBox) {
      kpiBox.innerHTML =
        '<div class="stat-tile"><div class="st-k">' + t('跑步天數', 'Run Days') + '</div><div class="st-v num">' + runDays + ' ' + t('天', 'd') + '</div></div>' +
        '<div class="stat-tile"><div class="st-k">' + t('年度累積', 'Year Total') + '</div><div class="st-v num">' + totalVal.toFixed(metric === 'km' ? 1 : 0) + unit + '</div></div>' +
        '<div class="stat-tile"><div class="st-k">' + t('週均', 'Weekly Avg') + '</div><div class="st-v num">' + (totalVal / weeksElapsed).toFixed(1) + unit + '</div></div>' +
        '<div class="stat-tile"><div class="st-k">' + t('最長連續跑', 'Best Streak') + '</div><div class="st-v num">' + maxStreak + ' ' + t('天', 'd') + '</div></div>' +
        '<div class="stat-tile"><div class="st-k">' + t('單日最高', 'Peak Day') + '</div><div class="st-v num">' + (bestDay > 0 ? (bestDay.toFixed(metric === 'km' ? 1 : 0) + unit) : '--') + '</div></div>';
    }

    const q = p => vals.length ? vals[Math.min(vals.length - 1, Math.floor(p * vals.length))] : 0;
    const t1 = q(0.25), t2 = q(0.5), t3 = q(0.75);
    const pal = hmPalette(isDark());
    const txtCol = isDark() ? '#848993' : '#6E6E73';

    function levelOf(v) {
      if (!v || v <= 0) return 0;
      if (vals.length < 4) return v >= bestDay * 0.75 ? 4 : (v >= bestDay * 0.4 ? 2 : 1);
      if (v <= t1) return 1;
      if (v <= t2) return 2;
      if (v <= t3) return 3;
      return 4;
    }

    const cell = 11.5, gap = 3, step = cell + gap;
    const leftPad = 24, topPad = 18;
    const firstDow = (startD.getDay() + 6) % 7; // Mon=0
    const gridStart = new Date(yr, 0, 1 - firstDow);
    const cells = [];
    const months = [];
    let lastMonth = -1;

    for (let w = 0; w < 54; w++) {
      let colHasYearDay = false;
      for (let dow = 0; dow < 7; dow++) {
        const cur = new Date(gridStart);
        cur.setDate(gridStart.getDate() + w * 7 + dow);
        if (cur.getFullYear() !== yr) continue;
        colHasYearDay = true;
        if (cur.getMonth() !== lastMonth && cur.getDate() <= 7) {
          lastMonth = cur.getMonth();
          months.push({ w, label: isEn() ? ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][lastMonth] : ((lastMonth + 1) + '月') });
        }
        const iso = cur.getFullYear() + '-' + String(cur.getMonth() + 1).padStart(2, '0') + '-' + String(cur.getDate()).padStart(2, '0');
        const info = byDate[iso];
        const val = info ? info[metric] : 0;
        const lv = levelOf(val);
        const x = leftPad + w * step;
        const y = topPad + dow * step;
        cells.push('<rect class="rm-hm-cell" data-date="' + iso + '" x="' + x + '" y="' + y + '" width="' + cell + '" height="' + cell + '" rx="2.6" fill="' + pal[lv] + '"></rect>');
      }
      if (!colHasYearDay && w > 40) break;
    }

    const svgW = leftPad + 53 * step + 6;
    const svgH = topPad + 7 * step + 4;
    const dayLabels = isEn() ? [{ d: 0, s: 'M' }, { d: 2, s: 'W' }, { d: 4, s: 'F' }] : [{ d: 0, s: '一' }, { d: 2, s: '三' }, { d: 4, s: '五' }];

    const svgHtml =
      '<svg class="rm-hm-svg" viewBox="0 0 ' + svgW + ' ' + svgH + '" role="img" aria-label="Training Heatmap">' +
        months.map(m => '<text x="' + (leftPad + m.w * step) + '" y="11" font-size="9.5" fill="' + txtCol + '">' + m.label + '</text>').join('') +
        dayLabels.map(dl => '<text x="2" y="' + (topPad + dl.d * step + 9) + '" font-size="9.5" fill="' + txtCol + '">' + dl.s + '</text>').join('') +
        cells.join('') +
      '</svg>';

    wrap.innerHTML = svgHtml;

    if (legBox) {
      legBox.innerHTML = '<span>' + t('少', 'Less') + '</span>' +
        pal.map(c => '<span class="rm-hm-swatch" style="background:' + c + ';"></span>').join('') +
        '<span>' + t('多', 'More') + '</span>';
    }

    wrap.querySelectorAll('.rm-hm-cell').forEach(rect => {
      rect.addEventListener('mouseenter', ev => {
        if (!tip) return;
        const iso = rect.getAttribute('data-date');
        const info = byDate[iso];
        if (info) {
          tip.innerHTML = '<b>' + iso + '</b><br>' +
            t('里程', 'Distance') + ': ' + info.km.toFixed(2) + ' km<br>' +
            t('時間', 'Time') + ': ' + info.min.toFixed(0) + ' min<br>' +
            t('次數', 'Runs') + ': ' + info.count +
            (info.names.length ? ('<br><span style="color:var(--ink-2)">' + escHtml(info.names.slice(0, 2).join(', ')) + '</span>') : '');
        } else {
          tip.innerHTML = '<b>' + iso + '</b><br>' + t('無跑步紀錄', 'Rest day');
        }
        tip.style.display = 'block';
        moveTip(ev);
      });
      rect.addEventListener('mousemove', moveTip);
      rect.addEventListener('mouseleave', () => { if (tip) tip.style.display = 'none'; });
    });

    function moveTip(ev) {
      if (!tip) return;
      const x = Math.min(window.innerWidth - 255, ev.clientX + 14);
      const y = Math.min(window.innerHeight - 120, ev.clientY + 14);
      tip.style.left = Math.max(8, x) + 'px';
      tip.style.top = Math.max(8, y) + 'px';
    }
  }

  function buildHeatmapCard() {
    const runs = RM.runs || [];
    const yrsSet = {};
    runs.forEach(r => { if (r.date && r.date.length >= 4) yrsSet[r.date.slice(0, 4)] = true; });
    const defYr = Number(refDateIso().slice(0, 4));
    yrsSet[String(defYr)] = true;
    const years = Object.keys(yrsSet).map(Number).sort((a, b) => b - a);
    state.hmYear = years[0] || defYr;

    const card = document.createElement('div');
    card.className = 'card';
    card.id = 'rm-heatmap-card';
    card.innerHTML =
      '<div class="rm-card-head">' +
        '<div>' +
          '<div class="eyebrow" data-zh="年度訓練規律" data-en="Annual Consistency">' + t('年度訓練規律', 'Annual Consistency') + '</div>' +
          '<h3 class="rm-card-title" data-zh="全年訓練熱力圖" data-en="Training Calendar Heatmap">' + t('全年訓練熱力圖', 'Training Calendar Heatmap') + '</h3>' +
        '</div>' +
        '<div class="rm-hm-controls" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">' +
          '<select id="rm-hm-year" class="rm-pg-sel">' + years.map(y => '<option value="' + y + '">' + y + '</option>').join('') + '</select>' +
          '<div class="rm-seg" id="rm-hm-metric">' +
            '<button type="button" data-hm="km" class="active" data-zh="跑量 km" data-en="Distance">' + t('跑量 km', 'Distance') + '</button>' +
            '<button type="button" data-hm="load" data-zh="負荷" data-en="Load">' + t('負荷', 'Load') + '</button>' +
            '<button type="button" data-hm="min" data-zh="時間" data-en="Time">' + t('時間', 'Time') + '</button>' +
          '</div>' +
        '</div>' +
      '</div>' +
      '<div class="rm-hm-kpis" id="rm-hm-kpis"></div>' +
      '<div class="rm-hm-scroll" id="rm-hm-body"></div>' +
      '<div class="rm-hm-legend" id="rm-hm-legend"></div>';

    const volHead = findSectionHead(['跑量對比', '跑量', 'Volume']);
    insertAfter(sectionInsertPoint(volHead), card);

    const tip = document.createElement('div');
    tip.className = 'rm-tip';
    tip.id = 'rm-tip';
    document.body.appendChild(tip);

    document.getElementById('rm-hm-year').addEventListener('change', ev => {
      state.hmYear = Number(ev.target.value);
      renderHeatmap();
    });
    card.querySelectorAll('#rm-hm-metric button').forEach(btn => {
      btn.addEventListener('click', () => {
        card.querySelectorAll('#rm-hm-metric button').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        state.hmMetric = btn.getAttribute('data-hm');
        renderHeatmap();
      });
    });

    renderHeatmap();
  }

  /* ---------- 5. RACE PACE PLANNER ---------- */
  function readPlanInputs() {
    const h = parseInt((document.getElementById('rm-in-h') || {}).value || '0', 10) || 0;
    const m = parseInt((document.getElementById('rm-in-m') || {}).value || '0', 10) || 0;
    const s = parseInt((document.getElementById('rm-in-s') || {}).value || '0', 10) || 0;
    const customKm = parseFloat((document.getElementById('rm-in-dist') || {}).value || '5') || 5;
    return { totalS: h * 3600 + m * 60 + s, distM: Math.max(200, customKm * 1000) };
  }

  function setPlanTime(totalS) {
    if (!totalS || !isFinite(totalS)) return;
    const r = Math.round(totalS);
    const h = Math.floor(r / 3600);
    const m = Math.floor((r % 3600) / 60);
    const s = r % 60;
    const ih = document.getElementById('rm-in-h');
    const im = document.getElementById('rm-in-m');
    const is = document.getElementById('rm-in-s');
    if (ih) ih.value = String(h);
    if (im) im.value = String(m);
    if (is) is.value = String(s);
  }

  function renderPacePlanner() {
    const kpiBox = document.getElementById('rm-plan-kpis');
    const tbody = document.getElementById('rm-plan-tbody');
    const sprLbl = document.getElementById('rm-spread-lbl');
    const toggle1k = document.getElementById('rm-plan-1k-wrap');
    if (!kpiBox || !tbody) return;

    const inp = readPlanInputs();
    const distM = inp.distM;
    const totalS = inp.totalS;
    if (sprLbl) sprLbl.textContent = (state.planStrategy === 'even' ? '0.0%' : (state.planSpreadPct.toFixed(1) + '%'));
    if (toggle1k) toggle1k.style.display = distM > 10500 ? 'inline-flex' : 'none';

    if (totalS <= 0) {
      kpiBox.innerHTML = '';
      tbody.innerHTML = '<tr><td colspan="4" class="muted" style="text-align:center;">' + t('請輸入目標完賽時間', 'Enter target finish time') + '</td></tr>';
      return;
    }

    const avgPace = totalS / (distM / 1000.0);
    const lap400 = avgPace * 0.4;
    const lap100 = avgPace * 0.1;
    const kmh = (distM / 1000.0) / (totalS / 3600.0);
    const eqVdot = calcVdot(distM, totalS);

    kpiBox.innerHTML =
      '<div class="stat-tile"><div class="st-k">' + t('平均配速', 'Avg Pace') + '</div><div class="st-v num">' + fmtPace(avgPace) + ' /km</div></div>' +
      '<div class="stat-tile"><div class="st-k">400m</div><div class="st-v num">' + fmtTime(lap400) + '</div></div>' +
      '<div class="stat-tile"><div class="st-k">100m</div><div class="st-v num">' + lap100.toFixed(1) + 's</div></div>' +
      '<div class="stat-tile"><div class="st-k">' + t('均速', 'Speed') + '</div><div class="st-v num">' + kmh.toFixed(1) + ' km/h</div></div>' +
      '<div class="stat-tile"><div class="st-k">' + t('等效 VDOT', 'Eq. VDOT') + '</div><div class="st-v num">' + (eqVdot ? eqVdot.toFixed(1) : '--') + '</div></div>';

    // Determine checkpoints
    let stepM = 1000;
    if (distM <= 1000) stepM = 200;
    else if (distM <= 3500) stepM = 400;
    else if (distM > 10500 && !state.planLongEvery1k) stepM = 5000;

    const marks = [];
    for (let x = stepM; x < distM - 1; x += stepM) marks.push(x);
    if (distM > 18000 && distM < 25000 && marks.indexOf(10000) === -1) marks.push(10000);
    if (distM > 35000 && marks.indexOf(Math.round(distM / 2)) === -1) marks.push(Math.round(distM / 2));
    marks.sort((a, b) => a - b);
    marks.push(distM);

    const segs = [];
    let prev = 0;
    const sFrac = state.planStrategy === 'even' ? 0 : (state.planSpreadPct / 100.0);
    const sign = state.planStrategy === 'neg' ? 1 : (state.planStrategy === 'pos' ? -1 : 0);
    let weightedLen = 0;
    marks.forEach(mk => {
      const len = mk - prev;
      const midFrac = ((prev + mk) * 0.5) / distM;
      const w = 1.0 + sign * sFrac * (1.0 - 2.0 * midFrac);
      weightedLen += len * w;
      segs.push({ from: prev, to: mk, len, w });
      prev = mk;
    });

    let cum = 0;
    const rowsHtml = segs.map(sg => {
      const st = totalS * ((sg.len * sg.w) / weightedLen);
      cum += st;
      const segPace = st / (sg.len / 1000.0);
      const isFinish = Math.abs(sg.to - distM) < 1;
      const lbl = isFinish
        ? t('終點 ', 'Finish ') + (distM >= 1000 ? ((distM / 1000).toFixed(distM % 1000 === 0 ? 0 : 2) + ' km') : (Math.round(distM) + 'm'))
        : (sg.to >= 1000 && sg.to % 100 === 0 ? ((sg.to / 1000).toFixed(sg.to % 1000 === 0 ? 0 : 1) + ' km') : (Math.round(sg.to) + 'm'));
      return '<tr' + (isFinish ? ' class="row-highlight"' : '') + '>' +
        '<td><b>' + lbl + '</b></td>' +
        '<td class="num">' + fmtTime(st) + '</td>' +
        '<td class="num">' + fmtPace(segPace) + '/km</td>' +
        '<td class="num"><b>' + fmtTime(cum) + '</b></td>' +
      '</tr>';
    }).join('');

    tbody.innerHTML = rowsHtml;
  }

  function buildPacePlanner() {
    const defVdot = (RM.current && RM.current.vdot) ? Number(RM.current.vdot) : null;
    const def5k = (defVdot && solveTimeS(defVdot, 5000)) || 1260;

    const card = document.createElement('div');
    card.className = 'card';
    card.id = 'rm-pace-planner';
    card.innerHTML =
      '<div class="rm-card-head">' +
        '<div>' +
          '<div class="eyebrow" data-zh="配速規劃器" data-en="Race Pace Planner">' + t('配速規劃器', 'Race Pace Planner') + '</div>' +
          '<h3 class="rm-card-title" data-zh="目標賽事配速表與分段策略" data-en="Target Race Splits & Strategy">' + t('目標賽事配速表與分段策略', 'Target Race Splits & Strategy') + '</h3>' +
        '</div>' +
        (defVdot ? ('<button type="button" class="rm-chip active" id="rm-plan-auto" data-zh="帶入目前估算成績 (VDOT ' + defVdot.toFixed(1) + ')" data-en="Use Projected (VDOT ' + defVdot.toFixed(1) + ')">' + t('帶入目前估算成績 (VDOT ' + defVdot.toFixed(1) + ')', 'Use Projected (VDOT ' + defVdot.toFixed(1) + ')') + '</button>') : '') +
      '</div>' +
      '<div class="rm-planner-grid">' +
        '<div class="rm-planner-panel">' +
          '<span class="rm-field-label" data-zh="賽事距離" data-en="Race Distance">' + t('賽事距離', 'Race Distance') + '</span>' +
          '<div class="rm-dist-chips" id="rm-dist-chips">' +
            '<button type="button" data-dm="800">800m</button>' +
            '<button type="button" data-dm="1500">1500m</button>' +
            '<button type="button" data-dm="3000">3000m</button>' +
            '<button type="button" data-dm="5000" class="active">5K</button>' +
            '<button type="button" data-dm="10000">10K</button>' +
            '<button type="button" data-dm="21097.5" data-zh="半馬" data-en="HM">' + t('半馬', 'HM') + '</button>' +
            '<button type="button" data-dm="42195" data-zh="全馬" data-en="FM">' + t('全馬', 'FM') + '</button>' +
          '</div>' +
          '<div class="rm-time-row" style="margin-top:8px;">' +
            '<span class="subtle" data-zh="自訂 (km)" data-en="Custom (km)">' + t('自訂 (km)', 'Custom (km)') + '</span>' +
            '<input type="number" step="0.1" min="0.2" max="100" id="rm-in-dist" class="rm-num-in wide" value="5">' +
          '</div>' +
          '<span class="rm-field-label" data-zh="目標完賽時間 (時 : 分 : 秒)" data-en="Target Time (H : M : S)">' + t('目標完賽時間 (時 : 分 : 秒)', 'Target Time (H : M : S)') + '</span>' +
          '<div class="rm-time-row">' +
            '<input type="number" min="0" max="12" id="rm-in-h" class="rm-num-in" value="0"><span>:</span>' +
            '<input type="number" min="0" max="59" id="rm-in-m" class="rm-num-in" value="21"><span>:</span>' +
            '<input type="number" min="0" max="59" id="rm-in-s" class="rm-num-in" value="0">' +
          '</div>' +
          '<span class="rm-field-label" data-zh="配速策略" data-en="Pacing Strategy">' + t('配速策略', 'Pacing Strategy') + '</span>' +
          '<div class="rm-seg" id="rm-strat-tabs">' +
            '<button type="button" data-st="even" class="active" data-zh="均速" data-en="Even">' + t('均速', 'Even') + '</button>' +
            '<button type="button" data-st="neg" data-zh="負分段" data-en="Negative">' + t('負分段', 'Negative') + '</button>' +
            '<button type="button" data-st="pos" data-zh="正分段" data-en="Positive">' + t('正分段', 'Positive') + '</button>' +
          '</div>' +
          '<div style="margin-top:10px;">' +
            '<div style="display:flex;justify-content:space-between;font-size:12px;color:var(--ink-2);margin-bottom:3px;">' +
              '<span data-zh="前後段差幅度" data-en="Split Spread">' + t('前後段差幅度', 'Split Spread') + '</span>' +
              '<b id="rm-spread-lbl" class="num">0.0%</b>' +
            '</div>' +
            '<input type="range" min="0.5" max="4.0" step="0.5" value="1.5" id="rm-in-spread" class="rm-slider">' +
          '</div>' +
          '<label id="rm-plan-1k-wrap" style="display:none;align-items:center;gap:6px;margin-top:10px;font-size:12px;color:var(--ink-2);cursor:pointer;">' +
            '<input type="checkbox" id="rm-in-1k"> <span data-zh="展開每 1 km 分段" data-en="Show every 1 km">' + t('展開每 1 km 分段', 'Show every 1 km') + '</span>' +
          '</label>' +
        '</div>' +
        '<div>' +
          '<div class="rm-plan-kpis" id="rm-plan-kpis"></div>' +
          '<div class="rm-splits-wrap">' +
            '<table class="apple-table">' +
              '<thead><tr>' +
                '<th data-zh="分段點" data-en="Checkpoint">' + t('分段點', 'Checkpoint') + '</th>' +
                '<th data-zh="分段耗時" data-en="Split">' + t('分段耗時', 'Split') + '</th>' +
                '<th data-zh="段均配速" data-en="Pace">' + t('段均配速', 'Pace') + '</th>' +
                '<th data-zh="累積時間" data-en="Cumulative">' + t('累積時間', 'Cumulative') + '</th>' +
              '</tr></thead>' +
              '<tbody id="rm-plan-tbody"></tbody>' +
            '</table>' +
          '</div>' +
        '</div>' +
      '</div>';

    const predHead = findSectionHead(['成績預測', '預測', 'Predict']);
    insertAfter(sectionInsertPoint(predHead), card);

    setPlanTime(def5k);

    card.querySelectorAll('#rm-dist-chips button').forEach(btn => {
      btn.addEventListener('click', () => {
        card.querySelectorAll('#rm-dist-chips button').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        const dm = parseFloat(btn.getAttribute('data-dm'));
        state.planDistM = dm;
        document.getElementById('rm-in-dist').value = String(+(dm / 1000).toFixed(3));
        if (defVdot) setPlanTime(solveTimeS(defVdot, dm));
        renderPacePlanner();
      });
    });

    const autoBtn = document.getElementById('rm-plan-auto');
    if (autoBtn && defVdot) {
      autoBtn.addEventListener('click', () => {
        const inp = readPlanInputs();
        setPlanTime(solveTimeS(defVdot, inp.distM));
        renderPacePlanner();
      });
    }

    ['rm-in-dist', 'rm-in-h', 'rm-in-m', 'rm-in-s'].forEach(id => {
      document.getElementById(id).addEventListener('input', renderPacePlanner);
    });
    document.getElementById('rm-in-spread').addEventListener('input', ev => {
      state.planSpreadPct = parseFloat(ev.target.value) || 1.5;
      if (state.planStrategy === 'even') {
        state.planStrategy = 'neg';
        card.querySelectorAll('#rm-strat-tabs button').forEach(b => b.classList.toggle('active', b.getAttribute('data-st') === 'neg'));
      }
      renderPacePlanner();
    });
    card.querySelectorAll('#rm-strat-tabs button').forEach(btn => {
      btn.addEventListener('click', () => {
        card.querySelectorAll('#rm-strat-tabs button').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        state.planStrategy = btn.getAttribute('data-st');
        renderPacePlanner();
      });
    });
    document.getElementById('rm-in-1k').addEventListener('change', ev => {
      state.planLongEvery1k = Boolean(ev.target.checked);
      renderPacePlanner();
    });

    renderPacePlanner();
  }

  /* ---------- 6. TABLE FILTER, SEARCH, RANGE & PAGINATION ---------- */
  let mainTableCtx = null;

  function findRunsTable() {
    const tables = Array.from(document.querySelectorAll('.apple-table')).filter(tb => {
      if (tb.closest('#rm-pace-planner')) return false;
      const rows = tb.querySelectorAll('tbody tr').length;
      const cols = tb.querySelectorAll('thead th').length;
      return rows >= 2 && cols >= 4;
    });
    if (!tables.length) return null;
    // Prefer table inside "最近跑步" section, else largest table with dates
    const recHead = findSectionHead(['最近跑步', '正式跑步', 'Recent Runs', 'Runs']);
    if (recHead) {
      let cur = recHead.nextElementSibling;
      while (cur && !cur.classList.contains('section-head')) {
        const found = cur.querySelector && cur.querySelector('.apple-table');
        if (found && tables.indexOf(found) !== -1) return found;
        cur = cur.nextElementSibling;
      }
    }
    tables.sort((a, b) => {
      const aDate = extractDate(a.textContent) ? 1000 : 0;
      const bDate = extractDate(b.textContent) ? 1000 : 0;
      return (bDate + b.querySelectorAll('tbody tr').length) - (aDate + a.querySelectorAll('tbody tr').length);
    });
    return tables[0];
  }

  function applyTableFilters() {
    if (!mainTableCtx) return;
    const { rows, infoEl, prevBtn, nextBtn, pageLbl } = mainTableCtx;
    const q = state.tblSearch.trim().toLowerCase();
    const ref = refDateIso();
    const yrPrefix = ref.slice(0, 4);
    const cutoff = state.tblDays > 0 ? addDaysIso(ref, -(state.tblDays - 1)) : null;

    const matched = [];
    rows.forEach(item => {
      let ok = true;
      if (q && item.textLower.indexOf(q) === -1) ok = false;
      if (ok && state.tblType !== '__ALL__' && item.typeLabel !== state.tblType) ok = false;
      if (ok && state.tblDays === -1 && item.date && item.date.slice(0, 4) !== yrPrefix) ok = false;
      if (ok && cutoff && item.date && item.date < cutoff) ok = false;
      if (ok) matched.push(item);
      item.tr.style.display = 'none';
    });

    const total = matched.length;
    const size = (state.printing || state.tblPageSize <= 0) ? Math.max(1, total) : state.tblPageSize;
    const pages = Math.max(1, Math.ceil(total / size));
    if (state.tblPage > pages) state.tblPage = pages;
    if (state.tblPage < 1) state.tblPage = 1;

    const start = (state.tblPage - 1) * size;
    const end = Math.min(total, start + size);
    for (let i = start; i < end; i++) {
      matched[i].tr.style.display = '';
    }

    if (infoEl) {
      infoEl.textContent = total === 0
        ? t('沒有符合條件的紀錄', 'No matching runs')
        : t('顯示 ' + (start + 1) + '-' + end + ' / 共 ' + total + ' 筆', 'Showing ' + (start + 1) + '-' + end + ' of ' + total);
    }
    if (pageLbl) pageLbl.textContent = state.tblPage + ' / ' + pages;
    if (prevBtn) prevBtn.disabled = state.tblPage <= 1;
    if (nextBtn) nextBtn.disabled = state.tblPage >= pages;
  }

  function enhanceRunsTable() {
    const tb = findRunsTable();
    if (!tb || tb.getAttribute('data-rm-enhanced') === '1') return;
    tb.setAttribute('data-rm-enhanced', '1');

    const trs = Array.from(tb.querySelectorAll('tbody tr'));
    const types = [];
    const rows = trs.map(tr => {
      const pill = tr.querySelector('.pill');
      const typeLabel = pill ? pill.textContent.trim() : '';
      if (typeLabel && types.indexOf(typeLabel) === -1) types.push(typeLabel);
      return {
        tr,
        textLower: (tr.textContent || '').toLowerCase(),
        date: extractDate(tr.textContent),
        typeLabel,
      };
    });

    const wrap = tb.closest('.table-wrap') || tb;
    const toolbar = document.createElement('div');
    toolbar.className = 'rm-toolbar';
    toolbar.innerHTML =
      '<div class="rm-chip-row">' +
        '<input type="search" class="rm-search" id="rm-tbl-q" placeholder="' + t('搜尋日期 / 名稱 / 配速...', 'Search date / name / pace...') + '">' +
        '<div class="rm-seg" id="rm-tbl-range">' +
          '<button type="button" data-td="14">14D</button>' +
          '<button type="button" data-td="28">28D</button>' +
          '<button type="button" data-td="90">90D</button>' +
          '<button type="button" data-td="-1" data-zh="今年" data-en="YTD">' + t('今年', 'YTD') + '</button>' +
          '<button type="button" data-td="0" class="active" data-zh="全部" data-en="All">' + t('全部', 'All') + '</button>' +
        '</div>' +
      '</div>' +
      (types.length > 1 ? (
        '<div class="rm-chip-row" id="rm-tbl-types">' +
          '<button type="button" class="rm-chip active" data-tp="__ALL__" data-zh="全部類型" data-en="All">' + t('全部類型', 'All') + '</button>' +
          types.slice(0, 8).map(tp => '<button type="button" class="rm-chip" data-tp="' + escHtml(tp) + '">' + escHtml(tp) + '</button>').join('') +
        '</div>'
      ) : '');

    const pgBar = document.createElement('div');
    pgBar.className = 'rm-pagination';
    pgBar.innerHTML =
      '<span id="rm-tbl-info" class="num"></span>' +
      '<div class="rm-pg-btns">' +
        '<select id="rm-tbl-size" class="rm-pg-sel">' +
          '<option value="10">10 / ' + t('頁', 'p') + '</option>' +
          '<option value="20">20 / ' + t('頁', 'p') + '</option>' +
          '<option value="50">50 / ' + t('頁', 'p') + '</option>' +
          '<option value="0">' + t('全部', 'All') + '</option>' +
        '</select>' +
        '<button type="button" class="rm-pg-btn" id="rm-pg-prev">' + t('上一頁', 'Prev') + '</button>' +
        '<span id="rm-pg-lbl" class="num">1 / 1</span>' +
        '<button type="button" class="rm-pg-btn" id="rm-pg-next">' + t('下一頁', 'Next') + '</button>' +
      '</div>';

    wrap.parentNode.insertBefore(toolbar, wrap);
    wrap.parentNode.insertBefore(pgBar, wrap.nextSibling);

    mainTableCtx = {
      rows,
      infoEl: pgBar.querySelector('#rm-tbl-info'),
      prevBtn: pgBar.querySelector('#rm-pg-prev'),
      nextBtn: pgBar.querySelector('#rm-pg-next'),
      pageLbl: pgBar.querySelector('#rm-pg-lbl'),
    };

    toolbar.querySelector('#rm-tbl-q').addEventListener('input', ev => {
      state.tblSearch = ev.target.value || '';
      state.tblPage = 1;
      applyTableFilters();
    });
    toolbar.querySelectorAll('#rm-tbl-range button').forEach(btn => {
      btn.addEventListener('click', () => {
        toolbar.querySelectorAll('#rm-tbl-range button').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        state.tblDays = parseInt(btn.getAttribute('data-td'), 10);
        state.tblPage = 1;
        applyTableFilters();
      });
    });
    toolbar.querySelectorAll('#rm-tbl-types button').forEach(btn => {
      btn.addEventListener('click', () => {
        toolbar.querySelectorAll('#rm-tbl-types button').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        state.tblType = btn.getAttribute('data-tp');
        state.tblPage = 1;
        applyTableFilters();
      });
    });
    pgBar.querySelector('#rm-tbl-size').addEventListener('change', ev => {
      state.tblPageSize = parseInt(ev.target.value, 10) || 0;
      state.tblPage = 1;
      applyTableFilters();
    });
    mainTableCtx.prevBtn.addEventListener('click', () => { state.tblPage -= 1; applyTableFilters(); });
    mainTableCtx.nextBtn.addEventListener('click', () => { state.tblPage += 1; applyTableFilters(); });

    applyTableFilters();
  }

  /* ---------- 7. EXPORT REPORT & PRINT HANDLERS ---------- */
  function downloadBlob(filename, content, mime) {
    const blob = new Blob([content], { type: mime });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { document.body.removeChild(a); URL.revokeObjectURL(url); }, 100);
  }

  function exportMarkdown() {
    const dt = refDateIso();
    const c = RM.current || {};
    const lf = RM.load_focus;
    const lines = [];
    lines.push('# RunMetrics 訓練戰報（' + dt + '）');
    lines.push('');
    lines.push('## 核心指標');
    if (c.vo2max != null) lines.push('- VO2 Max：' + c.vo2max);
    if (c.run_index != null) lines.push('- 跑力指數：' + c.run_index);
    if (c.re_ml_kg_km != null) lines.push('- 跑步經濟性（耗氧量）：' + c.re_ml_kg_km + ' ml/kg/km' + (c.economy_score != null ? '（評分 ' + c.economy_score + '）' : ''));
    if (c.vdot != null) lines.push('- 估算 VDOT：' + c.vdot);
    if (lf) {
      lines.push('');
      lines.push('## 28 天負荷焦點');
      lines.push('- 低強度有氧：' + lf.low_pct + '%');
      lines.push('- 高強度有氧：' + lf.high_pct + '%');
      lines.push('- 無氧訓練：' + lf.anaerobic_pct + '%');
      if (lf.hint_zh) lines.push('- 建議：' + lf.hint_zh);
    }
    if (c.preds && Object.keys(c.preds).length) {
      lines.push('');
      lines.push('## 預估成績參考');
      Object.keys(c.preds).forEach(k => {
        if (c.preds[k] != null) lines.push('- ' + k.toUpperCase() + '：' + fmtTime(c.preds[k]));
      });
    }
    const recent = (RM.runs || []).slice(-10).reverse();
    if (recent.length) {
      lines.push('');
      lines.push('## 近 ' + recent.length + ' 筆跑步紀錄');
      lines.push('| 日期 | 距離 (km) | 時間 (min) | 平均心率 | 類型 |');
      lines.push('| --- | --- | --- | --- | --- |');
      recent.forEach(r => {
        lines.push('| ' + r.date + ' | ' + r.distance_km + ' | ' + (r.duration_min != null ? r.duration_min : '-') + ' | ' + (r.avg_hr != null ? r.avg_hr : '-') + ' | ' + (r.type || '-') + ' |');
      });
    }
    downloadBlob('RunMetrics_' + dt + '.md', lines.join(NL), 'text/markdown;charset=utf-8');
  }

  function exportCsv() {
    const dt = refDateIso();
    const runs = (RM.runs || []).slice().reverse();
    const csvEsc = v => '"' + String(v == null ? '' : v).split('"').join('""') + '"';
    const header = ['date', 'name', 'type', 'distance_km', 'duration_min', 'pace', 'avg_hr', 'load', 'vo2max', 'vdot_est'];
    const lines = [header.join(',')];
    runs.forEach(r => {
      lines.push([r.date, r.name, r.type, r.distance_km, r.duration_min, r.pace, r.avg_hr, r.load, r.vo2max, r.vdot_est].map(csvEsc).join(','));
    });
    downloadBlob('RunMetrics_runs_' + dt + '.csv', BOM + lines.join(NL), 'text/csv;charset=utf-8');
  }

  function enterPrintMode() {
    if (state.printing) return;
    state.printing = true;
    state.wasDarkBeforePrint = isDark();
    applyTableFilters();
    if (state.wasDarkBeforePrint && typeof window.setTheme === 'function') {
      window.setTheme('light');
    } else {
      renderTrendPlot();
      renderHeatmap();
      roundGarminGauges();
    }
    if (window.Plotly) {
      document.querySelectorAll('.plotly-graph-div').forEach(el => {
        try { Plotly.Plots.resize(el); } catch (e) {}
      });
    }
  }

  function exitPrintMode() {
    if (!state.printing) return;
    state.printing = false;
    if (state.wasDarkBeforePrint && typeof window.setTheme === 'function') {
      window.setTheme('dark');
    }
    applyTableFilters();
    if (window.Plotly) {
      document.querySelectorAll('.plotly-graph-div').forEach(el => {
        try { Plotly.Plots.resize(el); } catch (e) {}
      });
    }
  }

  function initPrintHeaderAndExport() {
    const wrap = document.querySelector('.wrap');
    if (wrap && !document.querySelector('.rm-print-header')) {
      const chip = document.querySelector('.athlete-chip');
      const ph = document.createElement('div');
      ph.className = 'rm-print-header';
      ph.innerHTML = '<h1>RunMetrics ' + t('訓練戰報', 'Training Report') + '</h1><span style="font-size:12px;color:#555;">' + refDateIso() + (chip ? (' · ' + escHtml(chip.textContent)) : '') + '</span>';
      wrap.insertBefore(ph, wrap.firstChild);
    }

    const btn = document.getElementById('rm-export-btn');
    const menu = document.getElementById('rm-export-menu');
    if (btn && menu) {
      btn.addEventListener('click', ev => { ev.stopPropagation(); menu.classList.toggle('open'); });
      document.addEventListener('click', () => menu.classList.remove('open'));
      menu.addEventListener('click', ev => ev.stopPropagation());
    }
    const pBtn = document.getElementById('rm-act-print');
    if (pBtn) pBtn.addEventListener('click', () => {
      if (menu) menu.classList.remove('open');
      enterPrintMode();
      setTimeout(() => { window.print(); }, 180);
    });
    const mBtn = document.getElementById('rm-act-md');
    if (mBtn) mBtn.addEventListener('click', () => { if (menu) menu.classList.remove('open'); exportMarkdown(); });
    const cBtn = document.getElementById('rm-act-csv');
    if (cBtn) cBtn.addEventListener('click', () => { if (menu) menu.classList.remove('open'); exportCsv(); });

    window.addEventListener('beforeprint', enterPrintMode);
    window.addEventListener('afterprint', exitPrintMode);
  }

  /* ---------- HOOK THEME & LANG SWITCH ---------- */
  const _origSetTheme = window.setTheme;
  if (typeof _origSetTheme === 'function') {
    window.setTheme = function(th) {
      _origSetTheme(th);
      roundGarminGauges();
      renderTrendPlot();
      renderHeatmap();
    };
  }
  const _origSetLang = window.setLang;
  if (typeof _origSetLang === 'function') {
    window.setLang = function(l) {
      _origSetLang(l);
      renderTrendPlot();
      renderHeatmap();
      renderPacePlanner();
      applyTableFilters();
      const qIn = document.getElementById('rm-tbl-q');
      if (qIn) qIn.placeholder = t('搜尋日期 / 名稱 / 配速...', 'Search date / name / pace...');
    };
  }

  window.addEventListener('DOMContentLoaded', () => {
    setTimeout(() => {
      roundGarminGauges();
      buildLoadFocusCard();
      buildTrendCard();
      buildHeatmapCard();
      buildPacePlanner();
      enhanceRunsTable();
      initPrintHeaderAndExport();
    }, 30);
  });
})();
</script>

</body>
</html>
"""

    replacements = {
        "__DATE__": esc(rc.date),
        "__PLOTLY_JS__": plotly_js,
        "__SYNC_BADGE__": bi(sync_info["label_zh"], sync_info["label_en"]),
        "__PROF_BADGE__": bi(prof_zh, prof_en),
        "__BANNERS__": banners,
        "__BADGE_BG__": b_col,
        "__REC_LEVEL__": bi(rc.level_zh, rc.level_code),
        "__SCORE__": esc(score_disp),
        "__REC_SUB__": bi(
            f"睡眠 {rc.sleep_score:.0f} · RHR {rc.rhr_daily:.0f} bpm" if (rc.sleep_score is not None and rc.rhr_daily is not None) else f"信心度 {rc.confidence}",
            f"Sleep {rc.sleep_score:.0f} · RHR {rc.rhr_daily:.0f} bpm" if (rc.sleep_score is not None and rc.rhr_daily is not None) else f"Confidence: {rc.confidence}",
        ),
        "__IDX_COLOR__": run_idx["age_tier_color"],
        "__IDX_AGE_RANK__": bi(run_idx["age_rank_zh"], run_idx["age_rank_en"]),
        "__IDX_VAL__": f"{run_idx['index']:.1f}",
        "__IDX_SUB__": bi(f"{run_idx['level_zh']} · 閾值 {run_idx['threshold_pace']}/km", f"{run_idx['level_en']} · Threshold {run_idx['threshold_pace']}/km"),
        "__ACWR__": esc(f"{st.acwr:.2f}" if st.acwr is not None else "—"),
        "__ST_LABEL__": bi(st.status_zh, st_en_name),
        "__RM_EXTRA_JSON__": _rm_build_extra_json(locals()),
        "__ST_CODE__": esc(st.status_code),
        "__ST_COLOR__": st_color,
        "__ST_ICON__": st_icon_svg,
        "__CTL__": f"{st.ctl:.1f}",
        "__ATL__": f"{st.atl:.1f}",
        "__TSB__": f"{st.tsb:+.1f}",
        "__YTD_TITLE__": bi(f"{period_stats['year']} 全年跑量", f"{period_stats['year']} YTD Volume"),
        "__YTD_CNT__": bi(f"{ytd['run_count']} 次", f"{ytd['run_count']} runs"),
        "__YTD_KM__": f"{ytd['distance_km']:.1f}",
        "__YTD_SUB__": bi(f"{ytd['duration_zh']} · 均速 {ytd['avg_pace']}/km", f"{ytd['duration_en']} · Avg {ytd['avg_pace']}/km"),
        "__SVG_VO2__": svg_vo2,
        "__SVG_HRV__": svg_hrv,
        "__CHART_IDX__": div_idx,
        "__TR_COMMENTARY__": bi(rc.advice, rec_en_advice),
        "__ST_ADVICE__": bi(st.advice, st_en_advice),
        "__TR_DETAIL__": bd_html,
        "__IDX_BARS__": idx_bars,
        "__IDX_SUMMARY__": bi(
            f"同齡定位：{run_idx['age_rank_zh']}（{run_idx['age_tier_zh']}） · 強項：{run_idx['strongest_zh']} · 優先補強：{run_idx['weakest_zh']}",
            f"Age Rank: {run_idx['age_rank_en']} ({run_idx['age_tier_en']}) · Strength: {run_idx['strongest_en']} · Focus: {run_idx['weakest_en']}",
        ),
        "__ECON_HTML__": econ_html,
        "__CHART_ECON__": div_econ,
        "__VDOT_ANCHOR__": str(race_pred["vdot_anchor"]),
        "__RUNNER_TYPE__": bi(race_pred["runner_type_zh"], race_pred["runner_type_en"]),
        "__PRED_NOTE__": bi(race_pred["source_note_zh"], race_pred["source_note_en"]),
        "__RACE_ROWS__": "".join(race_rows_html),
        "__YTD_EARLIEST_NOTE__": bi(
            f"全年資料起始：{ytd['earliest_date'] or '—'}（可用 --sync-year 補齊全年）",
            f"YTD since {ytd['earliest_date'] or '—'} (use --sync-year to backfill)",
        ),
        "__CMP28_HTML__": cmp28_html,
        "__CHART_RECOVERY__": div_recovery,
        "__CHART_STATUS__": div_status,
        "__RUN_SUMMARY__": run_summary_html,
        "__CHART_RUNS__": div_runs,
        "__REC_ROWS__": rec_rows_html,
        "__MAIN_LOG_TITLE__": bi(f"正式跑步紀錄（{len(main_runs)} 筆）", f"Qualifying Runs ({len(main_runs)})"),
        "__MAIN_ROWS__": main_rows_html,
        "__CHART_I18N__": chart_i18n_json,
    
        "__SVG_READINESS__": svg_readiness,
        "__SVG_ENDURANCE__": svg_endurance,
        "__ES_BREAKDOWN__": es_breakdown_html,
        "__TR_COMMENTARY__": gnm._bi(tr_today.commentary_zh, tr_today.commentary_en),
        "__TR_DETAIL__": tr_detail_html,
        "__RT_CARD__": rt_card_html,
        "__REC_LEVEL__": gnm._bi(tr_today.band_zh, tr_today.band_code),
        "__REC_SUB__": gnm._bi(f"{tr_today.band_sub_zh} · 恢復剩餘 {tr_today.recovery_hours:.0f}h", f"{tr_today.band_sub_en} · {tr_today.recovery_hours:.0f}h recovery"),
}
    html_out = template
    for k, v in replacements.items():
        html_out = html_out.replace(k, v)
    out_html.write_text(html_out, encoding="utf-8")
    return True


def open_in_browser(path: Path) -> None:
    resolved = path.resolve()
    if os.name == "nt":
        os.startfile(str(resolved))  # type: ignore[attr-defined]
    else:
        webbrowser.open(resolved.as_uri())


def main() -> None:
    os.chdir(BASE_DIR)

    parser = argparse.ArgumentParser(description="RunMetrics: Garmin 同步 + 恢復 + 跑力指數 + 經濟性 + 成績預測")
    parser.add_argument("--setup-profile", action="store_true", help="設定個人檔案（性別/年齡/身高/體重/最大心率/預測/PB）")
    parser.add_argument("--sync-days", type=int, default=3, help="日常增量同步天數（預設 3 天）")
    parser.add_argument("--sync-year", action="store_true", help="補齊今年元旦至今的跑步清單以計算完整全年跑量")
    parser.add_argument("--max-rhr-backfill", type=int, default=10, help="最多補抓幾筆缺漏 RHR（預設 10 天）")
    parser.add_argument("--no-sync", action="store_true", help="離線模式（0 次 Garmin API 請求）")
    parser.add_argument("--no-weather", action="store_true", help="跳過 Open-Meteo 天氣查詢")
    parser.add_argument("--min-km", type=float, default=1.5, help="正式跑步最低距離門檻（預設 1.5 km）")
    parser.add_argument("--min-min", type=float, default=10.0, help="正式跑步最低時間門檻（預設 10.0 分鐘）")
    parser.add_argument("--ignore-name", type=str, default="drill", help="排除不入主分析的關鍵字")
    parser.add_argument("--open", action="store_true", help="自動用瀏覽器打開 coach_dashboard.html")
    args = parser.parse_args()

    profile, profile_saved = am.load_profile()
    if args.setup_profile:
        profile = am.interactive_setup_profile()
        profile_saved = True

    sync_info = incremental_sync(
        csv_path=MY_DATA_CSV, sync_days=args.sync_days,
        max_rhr_backfill=args.max_rhr_backfill, no_sync=args.no_sync, sync_year=args.sync_year,
    )

    print("[2/4] 計算訓練狀態與恢復評分...")
    statuses, recoveries = run_calibrated_models(MY_DATA_CSV)
    st_latest = statuses[-1]
    rc_latest = recoveries[-1]
    meta_map = load_meta_cache()

    print("[3/4] 分析跑段經濟性、跑力指數與成績預測...")
    latest_run, cmp_info, main_runs, _ = run_cached_analyses(
        meta_map=meta_map, min_km=args.min_km, min_min=args.min_min,
        ignore_name=args.ignore_name, use_weather=not args.no_weather,
    )

    rhr_ref = rc_latest.rhr_base_mean or rc_latest.rhr_daily or 55.0
    econ_list: list[am.SegmentEconomy] = []
    for r in main_runs:
        fit_path = ar.CACHE_DIR / f"{r.activity_id}.zip"
        if fit_path.exists():
            seg_e = am.analyze_segment_economy_for_run(r, fit_path, profile, rhr_ref, st_latest.vo2max_latest)
            if seg_e is not None:
                econ_list.append(seg_e)
    econ_summary = am.summarize_economy_history(econ_list)

    fit_pbs = am.detect_best_efforts_from_fits(ar.CACHE_DIR, meta_map)
    latest_re_ml = econ_summary["latest"]["est_re_ml_kg_km"] if econ_summary.get("latest") else None
    race_pred = am.build_race_predictions_and_pb(profile, st_latest.vo2max_latest, latest_re_ml, fit_pbs)
    run_idx = am.compute_running_index(
        rc_latest.date, profile, st_latest.ctl, st_latest.vo2max_latest, race_pred, main_runs, ar.CACHE_DIR, meta_map
    )
    period_stats = am.compute_ytd_and_28d_comparison(rc_latest.date, meta_map, main_runs, statuses)

    print("[4/4] 產生 RunMetrics 儀表板...")
    bundle = {
        "generated_at": datetime.now(fg.HK_TZ).isoformat(),
        "profile": asdict(profile),
        "sync": sync_info,
        "training_status": asdict(st_latest),
        "recovery": asdict(rc_latest),
        "segment_economy": econ_summary,
        "running_index": run_idx,
        "race_predictions_and_pb": race_pred,
        "ytd_and_28d": period_stats,
        "latest_run": asdict(latest_run) if latest_run is not None else None,
        "run_comparison": cmp_info,
    }
    COACH_JSON.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")

    print_daily_brief(
        sync_info, profile, profile_saved, st_latest, rc_latest,
        econ_summary, run_idx, race_pred, period_stats,
    )

    wellness_cache = gnm.load_wellness_cache()
    readiness_list = gnm.compute_training_readiness_series(
        statuses=statuses,
        recoveries=recoveries,
        meta_map=meta_map,
        wellness_cache=wellness_cache,
        low_ctl_threshold=LOW_CTL_THRESHOLD,
    )
    running_tolerance = gnm.compute_running_tolerance(
        ref_date_str=statuses[-1].date,
        meta_map=meta_map,
        main_runs=main_runs,
        readiness_today=readiness_list[-1],
    
        weight_kg=profile.weight_kg,
        height_cm=profile.height_cm,
)
    endurance_score = gnm.compute_endurance_score(
        ref_date_str=statuses[-1].date,
        profile=profile,
        statuses=statuses,
        meta_map=meta_map,
        main_runs=main_runs,
    )

    ok_html = save_dashboard_html(
        sync_info=sync_info, profile=profile, statuses=statuses, recoveries=recoveries,
        latest_run=latest_run, cmp_info=cmp_info, main_runs=main_runs,
        econ_summary=econ_summary, run_idx=run_idx, race_pred=race_pred,
        period_stats=period_stats, out_html=DASHBOARD_HTML,
    
        readiness_list=readiness_list,
        running_tolerance=running_tolerance,
        endurance_score=endurance_score,
)

    print(f"\n[已輸出] JSON：{COACH_JSON.resolve()}")
    if ok_html:
        print(f"[已輸出] HTML：{DASHBOARD_HTML.resolve()}")
        if args.open:
            open_in_browser(DASHBOARD_HTML)


if __name__ == "__main__":
    main()