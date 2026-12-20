from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from garmin_personal_api import (
    GarminPersonalApiClient,
    GarminPersonalApiError,
    HttpError,
    PersonalApiAuthenticator,
)

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]
    ZoneInfoNotFoundError = Exception  # type: ignore[assignment,misc]

FIELD_PATHS: dict[str, list[str]] = {
    "activity_id": ["activityId", "activity_id", "id"],
    "activity_type": ["activityType.typeKey", "activityTypeDTO.typeKey", "activityType"],
    "activity_date": [
        "startTimeLocal", "start_time_local", "startTimeGMT", "start_time_gmt",
        "startTime", "start_time", "calendarDate", "calendar_date", "date",
    ],
    "duration": [
        "duration", "summaryDTO.duration",
        "movingDuration", "summaryDTO.movingDuration",
    ],
    "activity_load": [
        "activityTrainingLoad", "activity_training_load",
        "trainingLoad", "training_load",
        "summaryDTO.activityTrainingLoad", "summaryDTO.trainingLoad",
    ],
    "aerobic_te": [
        "aerobicTrainingEffect", "aerobic_training_effect",
        "summaryDTO.trainingEffect", "summaryDTO.aerobicTrainingEffect",
    ],
    "anaerobic_te": [
        "anaerobicTrainingEffect", "anaerobic_training_effect",
        "summaryDTO.anaerobicTrainingEffect",
    ],
    "te_label": [
        "trainingEffectLabel", "training_effect_label",
        "summaryDTO.trainingEffectLabel",
    ],
    "activity_vo2max": [
        "vO2MaxValue", "vo2MaxValue", "vo2MaxPreciseValue", "vo2max", "vo2_max",
    ],
    "record_date": [
        "calendarDate", "calendar_date", "summaryDate", "summary_date",
        "date", "day", "timestamp",
        "dailySleepDTO.calendarDate", "hrvSummary.calendarDate",
    ],
    "sport": ["sport", "sportType", "vo2MaxSport", "activityType"],
    "vo2max": [
        "running.vo2MaxPreciseValue", "running.vo2MaxValue",
        "generic.vo2MaxPreciseValue", "generic.vo2MaxValue",
        "vo2MaxPreciseValue", "vo2MaxValue", "vO2MaxValue",
        "vo2max", "vo2_max", "value",
    ],
    "hrv": [
        "lastNightAvg", "last_night_avg",
        "hrvSummary.lastNightAvg", "hrvSummary.weeklyAvg",
        "weeklyAvg", "weekly_avg",
        "hrvValue", "hrv_value", "value",
    ],
    "rhr": [
        "restingHeartRate", "resting_heart_rate",
        "restingHeartRateInBeatsPerMinute", "currentDayRestingHeartRate",
        "allMetrics.restingHeartRate", "dailyHeartRate.restingHeartRate",
        "rhr",
    ],
    "sleep_score": [
        "sleepScores.overall.value", "sleep_scores.overall.value",
        "dailySleepDTO.sleepScores.overall.value",
        "overallSleepScore.value", "overallScore",
        "sleepScore", "sleep_score", "score",
    ],
}

CSV_HEADERS = [
    "date",
    "training_load",
    "low_aerobic_load",
    "high_aerobic_load",
    "anaerobic_load",
    "vo2max",
    "hrv",
    "rhr",
    "sleep_score",
]


def get_hk_tz():
    if ZoneInfo is not None:
        try:
            return ZoneInfo("Asia/Hong_Kong")
        except ZoneInfoNotFoundError:
            pass
    return timezone(timedelta(hours=8))


HK_TZ = get_hk_tz()


def to_plain(obj: Any) -> Any:
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {str(k): to_plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_plain(x) for x in obj]
    if hasattr(obj, "model_dump") and callable(obj.model_dump):
        return to_plain(obj.model_dump())
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_plain(obj.to_dict())
    if hasattr(obj, "__dict__"):
        return {k: to_plain(v) for k, v in vars(obj).items() if not k.startswith("_")}
    return obj


def has_meaningful_data(plain: Any) -> bool:
    if plain is None:
        return False
    if isinstance(plain, list):
        return len(plain) > 0
    if isinstance(plain, dict):
        if not plain:
            return False
        if list(plain.keys()) == ["data"] and not plain["data"]:
            return False
        return any(has_meaningful_data(v) for v in plain.values())
    return True


def get_by_path(data: Any, path: str) -> Any:
    cur = data
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def pick_raw(data: dict[str, Any], candidates: list[str]) -> Any:
    for path in candidates:
        val = get_by_path(data, path)
        if val is not None and val != "":
            return val
    return None


def pick_float(data: dict[str, Any], candidates: list[str]) -> Optional[float]:
    val = pick_raw(data, candidates)
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        try:
            return float(val.strip())
        except ValueError:
            return None
    return None


def pick_str(data: dict[str, Any], candidates: list[str]) -> Optional[str]:
    val = pick_raw(data, candidates)
    if isinstance(val, (dict, list)):
        return None
    return str(val).strip() if val is not None else None


def normalize_date(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value.astimezone(HK_TZ) if value.tzinfo else value
        return dt.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=HK_TZ).date().isoformat()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if len(text) >= 10 and text[4] == "-" and text[7] == "-":
            if "T" in text or " " in text:
                if text.endswith("Z") or "+" in text[10:]:
                    try:
                        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                        return dt.astimezone(HK_TZ).date().isoformat()
                    except ValueError:
                        pass
            return text[:10]
    return None


def extract_items(raw: Any) -> list[tuple[Optional[str], dict[str, Any]]]:
    plain = to_plain(raw)
    if plain is None:
        return []

    if isinstance(plain, list):
        return [
            (normalize_date(pick_raw(item, FIELD_PATHS["record_date"])), item)
            for item in plain
            if isinstance(item, dict)
        ]

    if isinstance(plain, dict):
        for list_key in (
            "data", "items", "results", "records", "activities",
            "dailySummaries", "hrvSummaries", "sleepSummaries",
            "vo2MaxSummaries", "summaries", "values",
        ):
            if isinstance(plain.get(list_key), list):
                return extract_items(plain[list_key])

        date_keys = [k for k in plain.keys() if len(k) == 10 and normalize_date(k) is not None]
        if date_keys:
            out: list[tuple[Optional[str], dict[str, Any]]] = []
            for k in date_keys:
                v = plain[k]
                if isinstance(v, dict):
                    out.append((normalize_date(k), v))
                elif isinstance(v, (int, float)):
                    out.append((normalize_date(k), {"value": v}))
            return out

        if pick_raw(plain, FIELD_PATHS["record_date"]) is None:
            for v in plain.values():
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    return extract_items(v)

        return [(normalize_date(pick_raw(plain, FIELD_PATHS["record_date"])), plain)]

    return []


def iter_date_chunks(start_d: date, end_d: date, chunk_days: int):
    cur = start_d
    step = timedelta(days=max(1, chunk_days) - 1)
    while cur <= end_d:
        chunk_end = min(cur + step, end_d)
        yield cur, chunk_end
        cur = chunk_end + timedelta(days=1)


def call_with_retry(fn: Callable[..., Any], *args: Any, retries: int = 3, **kwargs: Any) -> Any:
    delay = 1.5
    for attempt in range(1, retries + 1):
        try:
            return fn(*args, **kwargs)
        except HttpError as exc:
            if exc.status_code in (204, 404):
                return None
            if exc.status_code in (401, 403):
                raise RuntimeError(
                    f"Garmin 驗證失敗 (HTTP {exc.status_code})。請確認 GARMIN_API_KEY 正確且未過期。"
                ) from exc
            if exc.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                print(f"  [重試 {attempt}/{retries}] HTTP {exc.status_code}，等待 {delay:.1f}s...")
                time.sleep(delay)
                delay *= 2.0
                continue
            snippet = (exc.response_text or "")[:200].replace("\n", " ")
            raise RuntimeError(f"HTTP {exc.status_code} ({exc.url}): {snippet}") from exc
        except (AttributeError, TypeError, ValueError, RuntimeError):
            raise
        except Exception as exc:
            if attempt == retries:
                raise
            print(f"  [重試 {attempt}/{retries}] 暫時性錯誤：{exc}，等待 {delay:.1f}s...")
            time.sleep(delay)
            delay *= 2.0


def save_debug_sample(debug_dir: Optional[Path], tag: str, raw: Any, saved_tags: set[str]) -> None:
    if debug_dir is None or tag in saved_tags or raw is None:
        return
    plain = to_plain(raw)
    if not has_meaningful_data(plain):
        return
    debug_dir.mkdir(parents=True, exist_ok=True)
    out_file = debug_dir / f"{tag}.json"
    out_file.write_text(json.dumps(plain, ensure_ascii=False, indent=2), encoding="utf-8")
    saved_tags.add(tag)


def fetch_activities_chunk(
    client: GarminPersonalApiClient,
    start_str: str,
    end_str: str,
    debug_dir: Optional[Path],
    saved_tags: set[str],
) -> list[dict[str, Any]]:
    page_size = 20
    offset = 0
    collected: list[dict[str, Any]] = []

    for _ in range(50):
        raw = call_with_retry(
            client.search_activities,
            start=offset,
            limit=page_size,
            start_date=start_str,
            end_date=end_str,
        )
        if not raw:
            break
        save_debug_sample(debug_dir, "activities", raw, saved_tags)
        batch = [item for _, item in extract_items(raw)]
        if not batch:
            break
        collected.extend(batch)
        if len(batch) < page_size:
            break
        offset += len(batch)
        time.sleep(0.2)

    return collected


def vo2max_sport_priority(item: dict[str, Any]) -> int:
    sport = (pick_str(item, FIELD_PATHS["sport"]) or "").upper()
    if sport == "RUNNING":
        return 3
    if "RUN" in sport:
        return 2
    if sport in ("", "GENERIC"):
        return 1
    return 0


def compute_zone_trimp(item: dict[str, Any]) -> tuple[float, float, float, float]:
    """用 hrTimeInZone_1..5 計算標準 Edwards TRIMP（Z1×1..Z5×5 分鐘）。"""
    z_secs = [
        max(0.0, pick_float(item, [f"hrTimeInZone_{k}", f"summaryDTO.hrTimeInZone_{k}"]) or 0.0)
        for k in range(1, 6)
    ]
    total_z = sum(z_secs)
    if total_z <= 0:
        return 0.0, 0.0, 0.0, 0.0

    duration_s = pick_float(item, FIELD_PATHS["duration"]) or 0.0
    # 若數值明顯超過活動秒數，視為毫秒自動換算回秒
    scale = 1000.0 if (duration_s > 0 and total_z > duration_s * 5.0) else 1.0
    mins = [z / scale / 60.0 for z in z_secs]

    z_loads = [mins[i] * (i + 1) for i in range(5)]
    low_l = round(z_loads[0] + z_loads[1], 1)
    high_l = round(z_loads[2] + z_loads[3], 1)
    ana_l = round(z_loads[4], 1)
    total_l = round(low_l + high_l + ana_l, 1)
    return total_l, low_l, high_l, ana_l


def split_activity_load(
    load: float,
    aerobic_te: Optional[float],
    anaerobic_te: Optional[float],
    te_label: Optional[str],
) -> tuple[float, float, float]:
    if load <= 0:
        return 0.0, 0.0, 0.0

    aer = max(aerobic_te or 0.0, 0.0)
    ana = max(anaerobic_te or 0.0, 0.0)
    label = (te_label or "").upper()

    if "ANAEROBIC" in label or "SPRINT" in label:
        w_ana = min(0.60, max(0.35, ana / (aer + ana))) if (aer + ana) > 0 else 0.45
    elif ana >= 2.0 and (aer + ana) > 0:
        w_ana = min(0.45, ana / (aer + ana))
    elif ana > 0 and (aer + ana) > 0:
        w_ana = min(0.25, (ana / (aer + ana)) * 0.6)
    else:
        w_ana = 0.0

    rem = 1.0 - w_ana
    if "RECOVERY" in label or "AEROBIC_BASE" in label:
        low_share = 0.85
    elif "TEMPO" in label:
        low_share = 0.35
    elif "LACTATE_THRESHOLD" in label or "VO2MAX" in label:
        low_share = 0.20
    elif "ANAEROBIC" in label or "SPRINT" in label:
        low_share = 0.40
    elif aer >= 3.5:
        low_share = 0.30
    elif aer >= 2.5:
        low_share = 0.60
    else:
        low_share = 0.85

    ana_load = round(load * w_ana, 1) if w_ana > 0 else 0.0
    low_load = round(load * rem * low_share, 1)
    high_load = round(max(0.0, load - low_load - ana_load), 1)
    return low_load, high_load, ana_load


def estimate_load_from_duration_te(
    duration_s: float,
    aerobic_te: Optional[float],
    anaerobic_te: Optional[float],
) -> float:
    aer = max(aerobic_te or 0.0, 0.0)
    ana = max(anaerobic_te or 0.0, 0.0)
    if duration_s <= 0 or (aer + ana) <= 0:
        return 0.0
    mins = duration_s / 60.0
    return round(mins * (1.0 + 0.55 * aer + 0.45 * ana), 1)


def fmt_num(val: Optional[float], decimals: int = 1) -> str:
    if val is None:
        return ""
    if decimals == 0:
        return f"{round(val):.0f}"
    return f"{val:.{decimals}f}"


def main() -> None:
    parser = argparse.ArgumentParser(description="抓取 Garmin Connect 數據並輸出 training_status.py 用 CSV")
    parser.add_argument("--days", type=int, default=60, help="回補天數（預設 60 天）")
    parser.add_argument("--chunk-days", type=int, default=7, help="每段查詢天數（預設 7 天）")
    parser.add_argument("--out", type=str, default="my_data.csv", help="輸出 CSV 檔路徑")
    parser.add_argument(
        "--load-source",
        choices=("auto", "trimp", "native"),
        default="auto",
        help="訓練負荷來源：auto（全部都有原生負荷時用原生，否則統一用 Edwards TRIMP）",
    )
    parser.add_argument("--debug-raw", action="store_true", help="儲存各端點第一個非空原始回傳至 debug_raw/")
    args = parser.parse_args()

    api_key = os.environ.get("GARMIN_API_KEY", "").strip().strip('"').strip("'")
    if not api_key:
        print("[錯誤] 找不到環境變數 GARMIN_API_KEY。")
        print("  Windows cmd:        set GARMIN_API_KEY=你的金鑰   （不要加引號與空格）")
        print('  Windows PowerShell: $env:GARMIN_API_KEY="你的金鑰"')
        print('  Mac / Linux:        export GARMIN_API_KEY="你的金鑰"')
        sys.exit(1)

    today = datetime.now(HK_TZ).date()
    start_date = today - timedelta(days=max(1, args.days) - 1)
    chunks = list(iter_date_chunks(start_date, today, args.chunk_days))
    debug_dir = Path("debug_raw") if args.debug_raw else None
    saved_tags: set[str] = set()

    daily: dict[str, dict[str, Any]] = {}
    cur = start_date
    while cur <= today:
        daily[cur.isoformat()] = {
            "date": cur.isoformat(),
            "training_load": 0.0,
            "low_aerobic_load": 0.0,
            "high_aerobic_load": 0.0,
            "anaerobic_load": 0.0,
            "vo2max": None,
            "hrv": None,
            "rhr": None,
            "sleep_score": None,
            "_vo2_prio": -1,
            "_activity_vo2max": None,
        }
        cur += timedelta(days=1)

    print("正在交換 Garmin Access Token...")
    auth = PersonalApiAuthenticator()
    client: Optional[GarminPersonalApiClient] = None
    unmatched_hr_keys: Optional[list[str]] = None
    rhr_from_summary = 0
    rhr_from_daily_hr = 0

    try:
        try:
            bearer = auth.obtain_token(api_key)
        except (HttpError, GarminPersonalApiError) as exc:
            print(f"[錯誤] API Key 驗證失敗：{exc}")
            sys.exit(1)

        client = GarminPersonalApiClient(bearer_token=bearer.access_token)
        print(f"驗證成功！準備抓取 {start_date.isoformat()} 至 {today.isoformat()}（共 {args.days} 天，切 {len(chunks)} 段）")

        seen_activity_ids: set[str] = set()
        raw_activities: list[dict[str, Any]] = []
        vo2_items: list[tuple[Optional[str], dict[str, Any]]] = []
        hrv_items: list[tuple[Optional[str], dict[str, Any]]] = []
        summary_items: list[tuple[Optional[str], dict[str, Any]]] = []
        sleep_items: list[tuple[Optional[str], dict[str, Any]]] = []

        for idx, (c_start, c_end) in enumerate(chunks, start=1):
            s_str, e_str = c_start.isoformat(), c_end.isoformat()
            print(f"  [{idx}/{len(chunks)}] 區間 {s_str} ~ {e_str}")

            try:
                raw_activities.extend(fetch_activities_chunk(client, s_str, e_str, debug_dir, saved_tags))
            except Exception as exc:
                print(f"    [略過活動清單] {exc}")

            for label, fn, bucket in (
                ("vo2max", client.get_daily_vo2_max, vo2_items),
                ("hrv", client.get_daily_hrv_summaries, hrv_items),
                ("daily_summary", client.get_daily_summaries, summary_items),
                ("sleep", client.get_daily_sleep_summaries, sleep_items),
            ):
                try:
                    raw = call_with_retry(fn, s_str, e_str)
                    if raw is not None:
                        save_debug_sample(debug_dir, label, raw, saved_tags)
                        bucket.extend(extract_items(raw))
                except Exception as exc:
                    print(f"    [略過 {label}] {exc}")
                time.sleep(0.15)

        # 1. 活動去重與負荷計算（先整理，確認要統一採用原生負荷或 Edwards TRIMP）
        prepared_acts: list[dict[str, Any]] = []
        type_counts: Counter[str] = Counter()
        enriched_count = 0

        for item in raw_activities:
            act_id = pick_str(item, FIELD_PATHS["activity_id"])
            if act_id and act_id in seen_activity_ids:
                continue
            if act_id:
                seen_activity_ids.add(act_id)

            native_load = pick_float(item, FIELD_PATHS["activity_load"])
            zone_trimp = compute_zone_trimp(item)

            # 只在「原生負荷」與「心率區間」都缺的時候才補抓活動詳情
            if native_load is None and zone_trimp[0] <= 0 and act_id:
                try:
                    detail = call_with_retry(client.get_activity, act_id)
                    if isinstance(detail, dict):
                        save_debug_sample(debug_dir, "activity_detail", detail, saved_tags)
                        item = {**item, **detail}
                        native_load = pick_float(item, FIELD_PATHS["activity_load"])
                        zone_trimp = compute_zone_trimp(item)
                        enriched_count += 1
                    time.sleep(0.1)
                except Exception as exc:
                    print(f"    [補抓活動 {act_id} 詳情失敗] {exc}")

            d = normalize_date(pick_raw(item, FIELD_PATHS["activity_date"]))
            if not d or d not in daily:
                continue

            act_type = pick_str(item, FIELD_PATHS["activity_type"]) or "unknown"
            type_counts[act_type] += 1

            prepared_acts.append({
                "date": d,
                "native_load": native_load,
                "zone_trimp": zone_trimp,
                "duration_s": pick_float(item, FIELD_PATHS["duration"]) or 0.0,
                "aer_te": pick_float(item, FIELD_PATHS["aerobic_te"]),
                "ana_te": pick_float(item, FIELD_PATHS["anaerobic_te"]),
                "te_label": pick_str(item, FIELD_PATHS["te_label"]),
                "vo2max": pick_float(item, FIELD_PATHS["activity_vo2max"]),
            })

        if enriched_count:
            print(f"已補抓 {enriched_count} 筆缺少心率區間與原生負荷的活動詳情。")

        acts_with_signal = [
            a for a in prepared_acts if a["native_load"] is not None or a["zone_trimp"][0] > 0
        ]
        native_count = sum(1 for a in prepared_acts if a["native_load"] is not None)
        zone_count = sum(1 for a in prepared_acts if a["zone_trimp"][0] > 0)

        if args.load_source == "native":
            load_mode = "native"
        elif args.load_source == "trimp":
            load_mode = "trimp"
        else:
            load_mode = (
                "native"
                if (acts_with_signal and all(a["native_load"] is not None for a in acts_with_signal))
                else "trimp"
            )

        est_count = 0
        for a in prepared_acts:
            d = a["date"]
            if load_mode == "native" and a["native_load"] is not None:
                load_val = a["native_load"]
                low_l, high_l, ana_l = split_activity_load(load_val, a["aer_te"], a["ana_te"], a["te_label"])
            elif a["zone_trimp"][0] > 0:
                load_val, low_l, high_l, ana_l = a["zone_trimp"]
            else:
                load_val = estimate_load_from_duration_te(a["duration_s"], a["aer_te"], a["ana_te"])
                if load_val > 0:
                    est_count += 1
                    low_l, high_l, ana_l = split_activity_load(load_val, a["aer_te"], a["ana_te"], a["te_label"])
                else:
                    low_l, high_l, ana_l = 0.0, 0.0, 0.0

            daily[d]["training_load"] += load_val
            daily[d]["low_aerobic_load"] += low_l
            daily[d]["high_aerobic_load"] += high_l
            daily[d]["anaerobic_load"] += ana_l

            if a["vo2max"] is not None:
                daily[d]["_activity_vo2max"] = a["vo2max"]

        # 2. 每日健康指標
        for fallback_d, item in vo2_items:
            d = normalize_date(pick_raw(item, FIELD_PATHS["record_date"])) or fallback_d
            if not d or d not in daily:
                continue
            val = pick_float(item, FIELD_PATHS["vo2max"])
            prio = vo2max_sport_priority(item)
            if val is not None and prio >= daily[d]["_vo2_prio"]:
                daily[d]["vo2max"] = val
                daily[d]["_vo2_prio"] = prio

        for fallback_d, item in hrv_items:
            d = normalize_date(pick_raw(item, FIELD_PATHS["record_date"])) or fallback_d
            if not d or d not in daily:
                continue
            val = pick_float(item, FIELD_PATHS["hrv"])
            if val is not None:
                daily[d]["hrv"] = val

        for fallback_d, item in sleep_items:
            d = normalize_date(pick_raw(item, FIELD_PATHS["record_date"])) or fallback_d
            if not d or d not in daily:
                continue
            val = pick_float(item, FIELD_PATHS["sleep_score"])
            if val is not None:
                daily[d]["sleep_score"] = val

        for fallback_d, item in summary_items:
            d = normalize_date(pick_raw(item, FIELD_PATHS["record_date"])) or fallback_d
            if not d or d not in daily:
                continue
            val = pick_float(item, FIELD_PATHS["rhr"])
            if val is not None:
                daily[d]["rhr"] = val
                rhr_from_summary += 1

        # 3. RHR 備援：若 daily_summaries 缺漏某天 RHR，改用單日端點 get_daily_heart_rate 補抓
        missing_rhr_days = sorted(d for d, r in daily.items() if r["rhr"] is None)
        if missing_rhr_days:
            print(f"daily_summaries 取得 {rhr_from_summary} 天 RHR，嘗試用 get_daily_heart_rate 補抓剩餘 {len(missing_rhr_days)} 天...")
            for d_str in missing_rhr_days:
                try:
                    raw_hr = call_with_retry(client.get_daily_heart_rate, d_str)
                except Exception as exc:
                    print(f"    [略過 daily_hr {d_str}] {exc}")
                    break
                if raw_hr is not None:
                    plain_hr = to_plain(raw_hr)
                    if has_meaningful_data(plain_hr):
                        save_debug_sample(debug_dir, "daily_hr", plain_hr, saved_tags)
                        if isinstance(plain_hr, dict):
                            val = pick_float(plain_hr, FIELD_PATHS["rhr"])
                            if val is not None:
                                daily[d_str]["rhr"] = val
                                rhr_from_daily_hr += 1
                            elif unmatched_hr_keys is None:
                                unmatched_hr_keys = sorted(plain_hr.keys())
                time.sleep(0.08)

        for row in daily.values():
            if row["vo2max"] is None and row["_activity_vo2max"] is not None:
                row["vo2max"] = row["_activity_vo2max"]

    finally:
        if client is not None:
            client.close()
        auth.close()

    # 寫出 CSV
    out_path = Path(args.out)
    with out_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_HEADERS)
        for d in sorted(daily.keys()):
            r = daily[d]
            writer.writerow([
                r["date"],
                fmt_num(r["training_load"], 1),
                fmt_num(r["low_aerobic_load"], 1),
                fmt_num(r["high_aerobic_load"], 1),
                fmt_num(r["anaerobic_load"], 1),
                fmt_num(r["vo2max"], 2),
                fmt_num(r["hrv"], 1),
                fmt_num(r["rhr"], 1),
                fmt_num(r["sleep_score"], 0),
            ])

    # 摘要統計
    total_days = len(daily)
    active_days = sum(1 for r in daily.values() if r["training_load"] > 0)
    vo2_days = sum(1 for r in daily.values() if r["vo2max"] is not None)
    hrv_days = sum(1 for r in daily.values() if r["hrv"] is not None)
    rhr_days = sum(1 for r in daily.values() if r["rhr"] is not None)
    sleep_days = sum(1 for r in daily.values() if r["sleep_score"] is not None)

    print("\n=== 輸出完成 ===")
    print(f"檔案：{out_path.resolve()}")
    print(
        f"覆蓋率（共 {total_days} 天）：有訓練 {active_days} 天 | "
        f"VO2 Max {vo2_days} 天 | HRV {hrv_days} 天 | RHR {rhr_days} 天 | 睡眠 {sleep_days} 天"
    )
    print(
        f"活動負荷來源：{load_mode}（共 {len(prepared_acts)} 筆活動｜"
        f"含原生負荷 {native_count} 筆｜含心率區間 {zone_count} 筆｜TE估算 {est_count} 筆）"
    )
    if type_counts:
        top_types = ", ".join(f"{k}: {v}" for k, v in type_counts.most_common())
        print(f"活動類型分佈：{top_types}")
    if rhr_from_daily_hr:
        print(f"RHR 來源明細：daily_summaries {rhr_from_summary} 天 | get_daily_heart_rate 補抓 {rhr_from_daily_hr} 天")
    if unmatched_hr_keys is not None and rhr_days == 0:
        print(f"[提示] daily_hr 有回傳資料但未對齊 RHR，頂層鍵名：{unmatched_hr_keys}")
    print(f"\n下一步請執行：\n  python training_status.py --csv {args.out}")


if __name__ == "__main__":
    main()