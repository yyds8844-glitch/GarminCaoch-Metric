from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import fitdecode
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

CACHE_DIR = Path("fit_cache")
META_CACHE_PATH = CACHE_DIR / "activities_meta.json"
WEATHER_CACHE_PATH = CACHE_DIR / "weather_cache.json"

WORKOUT_ZH = {
    "easy": "輕鬆跑",
    "recovery": "恢復跑",
    "long": "長距離",
    "tempo": "節奏／閾值跑",
    "interval": "間歇／速度課表",
    "race": "比賽／測驗",
}


def get_hk_tz():
    if ZoneInfo is not None:
        try:
            return ZoneInfo("Asia/Hong_Kong")
        except ZoneInfoNotFoundError:
            pass
    return timezone(timedelta(hours=8))


HK_TZ = get_hk_tz()


@dataclass
class SplitSummary:
    label: str
    distance_m: float
    duration_s: float
    avg_speed_ms: float
    avg_pace_str: str
    avg_hr: Optional[float]
    avg_cadence: Optional[float]
    ef: Optional[float]


@dataclass
class WeatherInfo:
    temp_c: Optional[float] = None
    humidity_pct: Optional[float] = None
    dew_point_c: Optional[float] = None
    heat_penalty_pct: float = 0.0
    source: str = ""


@dataclass
class RunAnalysis:
    activity_id: str
    name: str
    start_time_local: str
    date: str
    activity_type: str
    workout_type: str
    workout_zh: str
    distance_km: float
    duration_min: float
    elevation_gain_m: float
    use_gap: bool
    avg_speed_ms: float
    avg_pace_str: str
    gap_pace_str: str
    avg_hr: Optional[float]
    max_hr: Optional[float]
    aerobic_te: Optional[float]
    anaerobic_te: Optional[float]
    te_label: str
    trimp_load: float
    hr_zone_pcts: list[float]
    hr_z45_pct: float
    pace_cv: Optional[float]
    raw_ef: Optional[float]
    gap_ef: Optional[float]
    weather_adj_ef: Optional[float]
    beats_per_km: Optional[float]
    native_running_economy: Optional[float]
    decoupling_pct: Optional[float]
    decoupling_valid: bool
    decoupling_note: str
    avg_cadence: Optional[float]
    avg_gct_ms: Optional[float]
    avg_vo_mm: Optional[float]
    avg_stride_m: Optional[float]
    avg_power_w: Optional[float]
    cadence_drift_pct: Optional[float]
    gct_drift_pct: Optional[float]
    vo_drift_pct: Optional[float]
    stride_drift_pct: Optional[float]
    start_lat: Optional[float]
    start_lon: Optional[float]
    exclude_reason: str = ""
    weather: WeatherInfo = field(default_factory=WeatherInfo)
    splits: list[SplitSummary] = field(default_factory=list)
    splits_kind: str = "km"
    quality_score: int = 75
    pros: list[str] = field(default_factory=list)
    cons: list[str] = field(default_factory=list)


def clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, v))


def fmt_pace(speed_ms: Optional[float]) -> str:
    if speed_ms is None or speed_ms <= 0.3:
        return "N/A"
    sec_per_km = 1000.0 / speed_ms
    mins = int(sec_per_km // 60)
    secs = int(round(sec_per_km % 60))
    if secs == 60:
        mins += 1
        secs = 0
    return f"{mins}:{secs:02d}"


def parse_retry_seconds(text: str, default: float = 15.0) -> float:
    try:
        payload = json.loads(text)
        if isinstance(payload, dict) and "retryInSeconds" in payload:
            return min(60.0, max(1.0, float(payload["retryInSeconds"])))
    except Exception:
        pass
    return default


def call_with_retry(fn, *args, retries: int = 3, **kwargs):
    for attempt in range(1, retries + 1):
        try:
            return fn(*args, **kwargs)
        except HttpError as exc:
            if exc.status_code in (204, 404):
                return None
            if exc.status_code in (401, 403):
                raise RuntimeError(f"Garmin 驗證失敗 (HTTP {exc.status_code})，請檢查 GARMIN_API_KEY。") from exc
            if exc.status_code == 429 and attempt < retries:
                wait = parse_retry_seconds(exc.response_text or "") + 1.0
                print(f"  [限流 429] 等待 {wait:.0f}s 後重試...")
                time.sleep(wait)
                continue
            if exc.status_code in (500, 502, 503, 504) and attempt < retries:
                time.sleep(2.0 * attempt)
                continue
            raise RuntimeError(f"HTTP {exc.status_code}: {(exc.response_text or '')[:150]}") from exc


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


def is_running_activity(item: dict[str, Any]) -> bool:
    act_type = ""
    raw_type = item.get("activityType")
    if isinstance(raw_type, dict):
        act_type = str(raw_type.get("typeKey") or "").lower()
    elif isinstance(raw_type, str):
        act_type = raw_type.lower()
    return any(k in act_type for k in ("running", "run", "track")) and "cycling" not in act_type


def extract_activity_list(raw: Any) -> list[dict[str, Any]]:
    plain = to_plain(raw)
    if isinstance(plain, list):
        return [x for x in plain if isinstance(x, dict)]
    if isinstance(plain, dict):
        for k in ("data", "items", "results", "activities"):
            if isinstance(plain.get(k), list):
                return [x for x in plain[k] if isinstance(x, dict)]
    return []


def estimate_heat_penalty_pct(temp_c: float, dew_point_c: float) -> float:
    """
    針對香港體感調校的濕熱折減公式。
    以華氏「氣溫 + 露點」衡量：<= 130°F（如 19°C + 露點 15.3°C ≈ 125.7°F）視為涼爽、不折減；
    130–150°F 線性折減至 3.0%；> 150°F（悶熱夏季）折減加快，上限 15%。
    """
    temp_f = temp_c * 9.0 / 5.0 + 32.0
    dew_f = dew_point_c * 9.0 / 5.0 + 32.0
    sum_f = temp_f + dew_f
    if sum_f <= 130.0:
        return 0.0
    if sum_f <= 150.0:
        return round(((sum_f - 130.0) / 20.0) * 3.0, 2)
    return round(min(15.0, 3.0 + (sum_f - 150.0) * 0.35), 2)


def load_weather_cache() -> dict[str, dict[str, Any]]:
    if WEATHER_CACHE_PATH.exists():
        try:
            return json.loads(WEATHER_CACHE_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_weather_cache(cache: dict[str, dict[str, Any]]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    WEATHER_CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")


def fetch_weather_for_run(
    activity_id: str,
    lat: Optional[float],
    lon: Optional[float],
    start_time_local: str,
    cache: dict[str, dict[str, Any]],
) -> WeatherInfo:
    if activity_id in cache:
        info = WeatherInfo(**cache[activity_id])
        # 即時套用新濕熱門檻，不用刪除舊快取
        if info.temp_c is not None and info.dew_point_c is not None:
            new_pen = estimate_heat_penalty_pct(info.temp_c, info.dew_point_c)
            if info.heat_penalty_pct != new_pen:
                info.heat_penalty_pct = new_pen
                cache[activity_id] = asdict(info)
        return info

    if lat is None or lon is None or len(start_time_local) < 13:
        return WeatherInfo()

    run_date_str = start_time_local[:10]
    try:
        hour_idx = int(start_time_local[11:13])
        run_d = date.fromisoformat(run_date_str)
    except ValueError:
        return WeatherInfo()

    today_hk = datetime.now(HK_TZ).date()
    days_ago = (today_hk - run_d).days
    params = urllib.parse.urlencode({
        "latitude": f"{lat:.4f}",
        "longitude": f"{lon:.4f}",
        "start_date": run_date_str,
        "end_date": run_date_str,
        "hourly": "temperature_2m,relative_humidity_2m,dew_point_2m",
        "timezone": "Asia/Hong_Kong",
    })
    if days_ago >= 5:
        urls = [
            ("archive", f"https://archive-api.open-meteo.com/v1/archive?{params}"),
            ("forecast", f"https://api.open-meteo.com/v1/forecast?{params}"),
        ]
    else:
        urls = [
            ("forecast", f"https://api.open-meteo.com/v1/forecast?{params}"),
            ("archive", f"https://archive-api.open-meteo.com/v1/archive?{params}"),
        ]

    for src, url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "garmin-coach-local/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            hourly = payload.get("hourly") or {}
            temps = hourly.get("temperature_2m") or []
            hums = hourly.get("relative_humidity_2m") or []
            dews = hourly.get("dew_point_2m") or []
            if len(temps) > hour_idx and temps[hour_idx] is not None:
                t = float(temps[hour_idx])
                h = float(hums[hour_idx]) if len(hums) > hour_idx and hums[hour_idx] is not None else None
                dw = float(dews[hour_idx]) if len(dews) > hour_idx and dews[hour_idx] is not None else None
                penalty = estimate_heat_penalty_pct(t, dw) if dw is not None else 0.0
                info = WeatherInfo(
                    temp_c=round(t, 1),
                    humidity_pct=round(h, 0) if h is not None else None,
                    dew_point_c=round(dw, 1) if dw is not None else None,
                    heat_penalty_pct=penalty,
                    source=f"Open-Meteo ({src})",
                )
                cache[activity_id] = asdict(info)
                return info
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError):
            continue

    return WeatherInfo()


def extract_fit_bytes(raw_bytes: bytes) -> bytes:
    if raw_bytes[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            fit_names = [n for n in zf.namelist() if n.lower().endswith(".fit")]
            if not fit_names:
                raise RuntimeError("ZIP 檔內找不到 .FIT 檔案。")
            return zf.read(fit_names[0])
    return raw_bytes


def get_fit_field(msg: fitdecode.FitDataMessage, *names: str) -> Any:
    for name in names:
        if msg.has_field(name):
            val = msg.get_value(name)
            if val is not None:
                return val
    return None


def num_or_none(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        v = float(val)
        return v if math.isfinite(v) else None
    return None


def semicircle_to_deg(val: Any) -> Optional[float]:
    v = num_or_none(val)
    if v is None:
        return None
    if abs(v) > 180.0:
        return v * (180.0 / (2 ** 31))
    return v


def parse_fit_file(fit_path: Path) -> dict[str, Any]:
    raw_bytes = fit_path.read_bytes()
    fit_bytes = extract_fit_bytes(raw_bytes)

    records: list[dict[str, Any]] = []
    laps: list[dict[str, Any]] = []
    session: dict[str, Any] = {}
    native_re: Optional[float] = None

    crc_mode = getattr(getattr(fitdecode, "CrcCheck", None), "DISABLED", None)
    reader_kwargs = {"check_crc": crc_mode} if crc_mode is not None else {}

    with fitdecode.FitReader(io.BytesIO(fit_bytes), **reader_kwargs) as fit:
        for frame in fit:
            if not isinstance(frame, fitdecode.FitDataMessage):
                continue

            if frame.name == "record":
                ts = get_fit_field(frame, "timestamp")
                dist = num_or_none(get_fit_field(frame, "distance"))
                spd = num_or_none(get_fit_field(frame, "enhanced_speed", "speed"))
                hr = num_or_none(get_fit_field(frame, "heart_rate"))
                alt = num_or_none(get_fit_field(frame, "enhanced_altitude", "altitude"))
                cad = num_or_none(get_fit_field(frame, "cadence"))
                frac_cad = num_or_none(get_fit_field(frame, "fractional_cadence")) or 0.0
                if cad is not None:
                    cad += frac_cad
                gct = num_or_none(get_fit_field(frame, "stance_time"))
                vo = num_or_none(get_fit_field(frame, "vertical_oscillation"))
                stride = num_or_none(get_fit_field(frame, "step_length"))
                pwr = num_or_none(get_fit_field(frame, "power"))
                lat = semicircle_to_deg(get_fit_field(frame, "position_lat"))
                lon = semicircle_to_deg(get_fit_field(frame, "position_long"))

                records.append({
                    "ts": ts,
                    "dist": dist,
                    "speed": spd,
                    "hr": hr,
                    "alt": alt,
                    "cad": cad,
                    "gct": gct,
                    "vo": vo,
                    "stride": stride,
                    "power": pwr,
                    "lat": lat,
                    "lon": lon,
                })

            elif frame.name == "lap":
                laps.append({
                    "dist": num_or_none(get_fit_field(frame, "total_distance")) or 0.0,
                    "dur": num_or_none(get_fit_field(frame, "total_timer_time", "total_elapsed_time")) or 0.0,
                    "avg_speed": num_or_none(get_fit_field(frame, "enhanced_avg_speed", "avg_speed")),
                    "avg_hr": num_or_none(get_fit_field(frame, "avg_heart_rate")),
                    "avg_cad": num_or_none(get_fit_field(frame, "avg_running_cadence", "avg_cadence")),
                    "intensity": str(get_fit_field(frame, "intensity") or ""),
                })

            elif frame.name == "session":
                session = {
                    "dist": num_or_none(get_fit_field(frame, "total_distance")),
                    "dur": num_or_none(get_fit_field(frame, "total_timer_time", "total_elapsed_time")),
                    "avg_speed": num_or_none(get_fit_field(frame, "enhanced_avg_speed", "avg_speed")),
                    "avg_hr": num_or_none(get_fit_field(frame, "avg_heart_rate")),
                    "max_hr": num_or_none(get_fit_field(frame, "max_heart_rate")),
                    "ascent": num_or_none(get_fit_field(frame, "total_ascent")),
                    "avg_cad": num_or_none(get_fit_field(frame, "avg_running_cadence", "avg_cadence")),
                    "avg_gct": num_or_none(get_fit_field(frame, "avg_stance_time")),
                    "avg_vo": num_or_none(get_fit_field(frame, "avg_vertical_oscillation")),
                    "avg_stride": num_or_none(get_fit_field(frame, "avg_step_length")),
                    "avg_power": num_or_none(get_fit_field(frame, "avg_power")),
                }
                for f in frame.fields:
                    fname = str(f.name or "").lower()
                    if "running_economy" in fname or ("economy" in fname and "loss" not in fname):
                        v = num_or_none(f.value)
                        if v is not None and 50.0 <= v <= 400.0:
                            native_re = v

    return {
        "records": records,
        "laps": laps,
        "session": session,
        "native_re": native_re,
    }


def smooth_series(vals: list[float], window: int = 11) -> list[float]:
    if not vals:
        return []
    half = window // 2
    n = len(vals)
    out: list[float] = []
    for i in range(n):
        lo = max(0, i - half)
        hi = min(n, i + half + 1)
        out.append(sum(vals[lo:hi]) / (hi - lo))
    return out


def compute_gap_speeds(moving: list[dict[str, Any]], use_gap: bool) -> list[float]:
    raw_speeds = [p["speed"] for p in moving]
    if not use_gap or len(moving) < 15:
        return raw_speeds
    alts = [p["alt"] for p in moving]
    if any(a is None for a in alts):
        return raw_speeds

    alt_s = smooth_series([float(a) for a in alts], window=11)
    dists = [p["dist"] for p in moving]
    gap_speeds: list[float] = []

    for i, p in enumerate(moving):
        k = i - 1
        while k > 0 and (dists[i] - dists[k]) < 40.0 and (i - k) < 20:
            k -= 1
        dd = dists[i] - dists[k] if k >= 0 else 0.0
        if dd >= 15.0:
            g = clamp((alt_s[i] - alt_s[k]) / dd, -0.15, 0.15)
            cost = 155.4 * g**5 - 30.4 * g**4 - 43.3 * g**3 + 46.3 * g**2 + 19.5 * g + 3.6
            ratio = clamp(cost / 3.6, 0.82, 2.0)
            gap_speeds.append(p["speed"] * ratio)
        else:
            gap_speeds.append(p["speed"])
    return gap_speeds


def normalize_cadence_series(records: list[dict[str, Any]]) -> bool:
    cads = [r["cad"] for r in records if r["cad"] is not None and r["cad"] > 30]
    if not cads:
        return False
    return (sum(cads) / len(cads)) < 120.0


def normalize_vo_scale(vals: list[float]) -> float:
    if not vals:
        return 1.0
    return 10.0 if statistics.median(vals) < 25.0 else 1.0


def normalize_stride_scale(vals: list[float]) -> float:
    if not vals:
        return 1.0
    return 0.001 if statistics.median(vals) > 5.0 else 1.0


def compute_km_splits(moving: list[dict[str, Any]], cad_mult: float) -> list[SplitSummary]:
    if len(moving) < 10:
        return []
    splits: list[SplitSummary] = []
    start_idx = 0
    target_km = 1
    d0 = moving[0]["dist"]

    for i in range(1, len(moving)):
        cur_d = moving[i]["dist"] - d0
        if cur_d >= target_km * 1000.0 or i == len(moving) - 1:
            seg = moving[start_idx : i + 1]
            seg_d = seg[-1]["dist"] - seg[0]["dist"]
            seg_dur = sum(p["dt"] for p in seg[1:]) if len(seg) > 1 else 0.0
            if seg_d >= 250.0 and seg_dur >= 30.0:
                spd = seg_d / seg_dur
                hrs = [p["hr"] for p in seg if p["hr"] is not None]
                cads = [p["cad"] * cad_mult for p in seg if p["cad"] is not None and p["cad"] > 30]
                avg_hr = sum(hrs) / len(hrs) if hrs else None
                avg_cad = sum(cads) / len(cads) if cads else None
                ef = (spd * 60.0 / avg_hr) if (avg_hr and avg_hr > 60) else None
                lbl = f"{target_km} km" if (cur_d >= target_km * 1000.0) else f"末段 ({seg_d/1000:.2f}k)"
                splits.append(SplitSummary(
                    label=lbl,
                    distance_m=round(seg_d, 1),
                    duration_s=round(seg_dur, 1),
                    avg_speed_ms=round(spd, 3),
                    avg_pace_str=fmt_pace(spd),
                    avg_hr=round(avg_hr, 1) if avg_hr is not None else None,
                    avg_cadence=round(avg_cad, 1) if avg_cad is not None else None,
                    ef=round(ef, 3) if ef is not None else None,
                ))
            start_idx = i
            if cur_d >= target_km * 1000.0:
                target_km += 1
    return splits


def compute_lap_splits(laps: list[dict[str, Any]], cad_mult: float) -> list[SplitSummary]:
    out: list[SplitSummary] = []
    idx = 1
    for lap in laps:
        d = lap["dist"]
        dur = lap["dur"]
        if d < 50.0 or dur < 15.0:
            continue
        spd = lap["avg_speed"] if (lap["avg_speed"] and lap["avg_speed"] > 0.3) else (d / dur)
        hr = lap["avg_hr"]
        cad = lap["avg_cad"] * cad_mult if (lap["avg_cad"] and lap["avg_cad"] > 30) else None
        ef = (spd * 60.0 / hr) if (hr and hr > 60) else None
        out.append(SplitSummary(
            label=f"Lap {idx}",
            distance_m=round(d, 1),
            duration_s=round(dur, 1),
            avg_speed_ms=round(spd, 3),
            avg_pace_str=fmt_pace(spd),
            avg_hr=round(hr, 1) if hr is not None else None,
            avg_cadence=round(cad, 1) if cad is not None else None,
            ef=round(ef, 3) if ef is not None else None,
        ))
        idx += 1
    return out


def compute_drift_pct(vals: list[float]) -> Optional[float]:
    if len(vals) < 40:
        return None
    k = max(8, len(vals) // 5)
    first_m = sum(vals[:k]) / k
    last_m = sum(vals[-k:]) / k
    if abs(first_m) <= 1e-6:
        return None
    return round((last_m - first_m) / first_m * 100.0, 2)


def extract_hr_zones(meta: dict[str, Any], duration_s: float) -> tuple[list[float], float]:
    zs = [max(0.0, num_or_none(meta.get(f"hrTimeInZone_{k}")) or 0.0) for k in range(1, 6)]
    total = sum(zs)
    if total <= 0:
        return [0.0, 0.0, 0.0, 0.0, 0.0], 0.0
    scale = 1000.0 if (duration_s > 0 and total > duration_s * 5.0) else 1.0
    zs_s = [z / scale for z in zs]
    tot_s = sum(zs_s)
    pcts = [round(z / tot_s * 100.0, 1) for z in zs_s]
    z45 = (zs_s[3] + zs_s[4]) / tot_s
    return pcts, z45


def compute_trimp(meta: dict[str, Any], duration_s: float) -> float:
    zs = [max(0.0, num_or_none(meta.get(f"hrTimeInZone_{k}")) or 0.0) for k in range(1, 6)]
    total = sum(zs)
    if total <= 0:
        aer = max(0.0, num_or_none(meta.get("aerobicTrainingEffect")) or 0.0)
        ana = max(0.0, num_or_none(meta.get("anaerobicTrainingEffect")) or 0.0)
        return round((duration_s / 60.0) * (1.0 + 0.55 * aer + 0.45 * ana), 1) if (aer + ana) > 0 else 0.0
    scale = 1000.0 if (duration_s > 0 and total > duration_s * 5.0) else 1.0
    return round(sum((z / scale / 60.0) * (i + 1) for i, z in enumerate(zs)), 1)


def classify_workout(
    name: str,
    act_type: str,
    event_type: str,
    distance_km: float,
    duration_min: float,
    aer_te: float,
    ana_te: float,
    te_label: str,
    pace_cv: Optional[float],
    hr_z45_pct: float,
) -> str:
    nl = name.lower()
    el = event_type.lower()
    lu = te_label.upper()

    if el == "race" or any(k in nl for k in ("race", "比賽", "賽事", "time trial", "benchmark", "測驗")):
        return "race"
    if distance_km >= 14.0:
        return "long"
    # 名稱明確標示輕鬆／Z2 課表時保留標籤，讓品質評分能抓出心率超區問題
    if any(k in nl for k in ("r-z2", "z2", "zone 2", "zone2", "easy", "輕鬆")):
        return "easy"
    if any(k in nl for k in ("recovery", "恢復")):
        return "recovery"
    if (
        ana_te >= 2.0
        or any(k in lu for k in ("ANAEROBIC", "SPRINT", "VO2MAX"))
        or (act_type == "track_running" and pace_cv is not None and pace_cv >= 0.10)
        or (pace_cv is not None and pace_cv >= 0.18)
    ):
        return "interval"
    if any(k in lu for k in ("TEMPO", "THRESHOLD")) or hr_z45_pct >= 0.30:
        return "tempo"
    if "RECOVERY" in lu or (duration_min < 35.0 and aer_te < 2.3 and distance_km < 6.0):
        return "recovery"
    return "easy"


def build_run_analysis(
    meta: dict[str, Any],
    fit_path: Path,
    weather_cache: dict[str, dict[str, Any]],
    use_weather: bool,
    min_km: float,
    min_min: float,
    ignore_keywords: list[str],
) -> RunAnalysis:
    act_id = str(meta.get("activityId") or fit_path.stem)
    name = str(meta.get("activityName") or "跑步訓練")
    start_local = str(meta.get("startTimeLocal") or "")
    run_date = start_local[:10] if len(start_local) >= 10 else ""
    act_type = str((meta.get("activityType") or {}).get("typeKey") or "running").lower()
    event_type = str((meta.get("eventType") or {}).get("typeKey") or "").lower()
    aer_te = num_or_none(meta.get("aerobicTrainingEffect"))
    ana_te = num_or_none(meta.get("anaerobicTrainingEffect"))
    te_label = str(meta.get("trainingEffectLabel") or "")

    parsed = parse_fit_file(fit_path)
    raw_recs = parsed["records"]
    session = parsed["session"]

    cad_mult = 2.0 if normalize_cadence_series(raw_recs) else 1.0
    raw_vos = [r["vo"] for r in raw_recs if r["vo"] is not None]
    raw_strides = [r["stride"] for r in raw_recs if r["stride"] is not None]
    vo_scale = normalize_vo_scale(raw_vos)
    stride_scale = normalize_stride_scale(raw_strides)

    moving: list[dict[str, Any]] = []
    cum_dist = 0.0
    cum_t = 0.0
    prev_ts = None
    start_lat: Optional[float] = None
    start_lon: Optional[float] = None

    for r in raw_recs:
        if start_lat is None and r["lat"] is not None and r["lon"] is not None:
            start_lat, start_lon = r["lat"], r["lon"]

        ts = r["ts"]
        dt = 1.0
        if isinstance(ts, datetime) and isinstance(prev_ts, datetime):
            diff = (ts - prev_ts).total_seconds()
            if 0 < diff <= 10:
                dt = diff
            elif diff > 10:
                dt = 1.0
        prev_ts = ts

        spd = r["speed"]
        if r["dist"] is not None:
            cum_dist = r["dist"]
        elif spd is not None and spd > 0:
            cum_dist += spd * dt

        if spd is None or spd < 0.8:
            continue

        if moving:
            cum_t += dt
        moving.append({
            "t": cum_t,
            "dt": dt,
            "dist": cum_dist,
            "speed": spd,
            "hr": r["hr"],
            "alt": r["alt"],
            "cad": r["cad"],
            "gct": r["gct"],
            "vo": r["vo"] * vo_scale if r["vo"] is not None else None,
            "stride": r["stride"] * stride_scale if r["stride"] is not None else None,
            "power": r["power"],
        })

    if not moving:
        raise RuntimeError(f"活動 {act_id} ({name}) 的 .FIT 檔缺少有效跑步紀錄。")

    total_dist_m = session.get("dist") or (moving[-1]["dist"] - moving[0]["dist"])
    total_dur_s = session.get("dur") or sum(p["dt"] for p in moving) or num_or_none(meta.get("duration")) or 0.0
    elev_gain = session.get("ascent")
    if elev_gain is None:
        alts = [p["alt"] for p in moving if p["alt"] is not None]
        if len(alts) >= 15:
            alt_sm = smooth_series([float(a) for a in alts], window=9)
            elev_gain = sum(max(0.0, alt_sm[i] - alt_sm[i - 1]) for i in range(1, len(alt_sm)))
        else:
            elev_gain = 0.0

    avg_speed_ms = (total_dist_m / total_dur_s) if total_dur_s > 0 else (sum(p["speed"] for p in moving) / len(moving))
    hrs_valid = [p["hr"] for p in moving if p["hr"] is not None and p["hr"] > 60]
    avg_hr = session.get("avg_hr") or (sum(hrs_valid) / len(hrs_valid) if hrs_valid else num_or_none(meta.get("averageHR")))
    max_hr = session.get("max_hr") or (max(hrs_valid) if hrs_valid else num_or_none(meta.get("maxHR")))

    # 未開 GAP（如平地／田徑場）時直接讓 GAP 等於平均配速，確保口徑一致
    use_gap = (elev_gain >= 20.0) and (act_type != "track_running")
    if use_gap:
        gap_speeds = compute_gap_speeds(moving, use_gap=True)
        avg_gap_speed = sum(gap_speeds) / len(gap_speeds)
    else:
        gap_speeds = [p["speed"] for p in moving]
        avg_gap_speed = avg_speed_ms

    km_splits = compute_km_splits(moving, cad_mult)
    full_km_speeds = [s.avg_speed_ms for s in km_splits if s.distance_m >= 900.0]
    if len(full_km_speeds) >= 2 and (sum(full_km_speeds) / len(full_km_speeds)) > 0:
        pace_cv = round(statistics.pstdev(full_km_speeds) / (sum(full_km_speeds) / len(full_km_speeds)), 3)
    else:
        raw_spds = [p["speed"] for p in moving]
        m_s = sum(raw_spds) / len(raw_spds)
        pace_cv = round(statistics.pstdev(raw_spds) / m_s, 3) if m_s > 0 else None

    hr_zone_pcts, hr_z45_pct = extract_hr_zones(meta, total_dur_s)
    trimp_load = compute_trimp(meta, total_dur_s)

    distance_km = round(total_dist_m / 1000.0, 2)
    duration_min = round(total_dur_s / 60.0, 1)

    nl = name.lower()
    matched_kw = next((k for k in ignore_keywords if k in nl), None)
    if matched_kw:
        exclude_reason = f"略過關鍵字 ({matched_kw})"
    elif distance_km < min_km or duration_min < min_min:
        exclude_reason = f"短片段 ({distance_km:.2f}k / {duration_min:.1f}m)"
    else:
        exclude_reason = ""

    workout_type = classify_workout(
        name=name,
        act_type=act_type,
        event_type=event_type,
        distance_km=distance_km,
        duration_min=duration_min,
        aer_te=aer_te or 0.0,
        ana_te=ana_te or 0.0,
        te_label=te_label,
        pace_cv=pace_cv,
        hr_z45_pct=hr_z45_pct,
    )

    if workout_type == "interval" or act_type == "track_running":
        lap_splits = compute_lap_splits(parsed["laps"], cad_mult)
        if len(lap_splits) >= 2:
            splits = lap_splits
            splits_kind = "lap"
        else:
            splits = km_splits
            splits_kind = "km"
    else:
        splits = km_splits
        splits_kind = "km"

    weather = (
        fetch_weather_for_run(act_id, start_lat, start_lon, start_local, weather_cache)
        if use_weather
        else WeatherInfo()
    )

    raw_ef = round((avg_speed_ms * 60.0) / avg_hr, 3) if (avg_hr and avg_hr > 60) else None
    gap_ef = round((avg_gap_speed * 60.0) / avg_hr, 3) if (avg_hr and avg_hr > 60) else None
    weather_adj_ef = (
        round(gap_ef * (1.0 + weather.heat_penalty_pct / 100.0), 3)
        if gap_ef is not None
        else None
    )
    beats_per_km = round((avg_hr * 1000.0) / (avg_speed_ms * 60.0), 1) if (avg_hr and avg_speed_ms > 0.3) else None

    # 有氧解耦率（滿 20 分鐘才計算正式值）
    decoupling_pct: Optional[float] = None
    decoupling_valid = False
    decoupling_note = ""

    paired = [(p["t"], gap_speeds[i], p["hr"]) for i, p in enumerate(moving) if p["hr"] is not None and p["hr"] > 60]
    if total_dur_s < 1200 or len(paired) < 120:
        decoupling_note = f"跑步時間 {duration_min:.1f} min（未滿 20 分鐘），不計算有氧解耦"
    else:
        warm_cut = 300.0 if total_dur_s >= 1800 else total_dur_s * 0.10
        cool_cut = 60.0 if total_dur_s >= 1800 else 0.0
        t_end = moving[-1]["t"]
        body = [x for x in paired if warm_cut <= x[0] <= (t_end - cool_cut)]
        if len(body) >= 60:
            t_mid = (body[0][0] + body[-1][0]) / 2.0
            h1 = [x for x in body if x[0] <= t_mid]
            h2 = [x for x in body if x[0] > t_mid]
            if h1 and h2:
                ef1 = (sum(x[1] for x in h1) / len(h1) * 60.0) / (sum(x[2] for x in h1) / len(h1))
                ef2 = (sum(x[1] for x in h2) / len(h2) * 60.0) / (sum(x[2] for x in h2) / len(h2))
                decoupling_pct = round((ef1 - ef2) / ef1 * 100.0, 2) if ef1 > 0 else None

        if workout_type == "interval":
            decoupling_note = "間歇／變速課表不適用有氧解耦，請改看分段配速"
        elif pace_cv is not None and pace_cv >= 0.12:
            decoupling_note = f"配速波動較大 (CV {pace_cv:.2f})，解耦率僅供參考"
        else:
            decoupling_valid = decoupling_pct is not None
            if decoupling_pct is not None:
                if decoupling_pct < 5.0:
                    decoupling_note = "有氧穩定，心率漂移控制極佳 (< 5%)"
                elif decoupling_pct < 8.0:
                    decoupling_note = "輕微心率漂移 (5–8%)，留意補水、氣溫或後段配速"
                else:
                    decoupling_note = "顯著心率漂移 (> 8%)，可能配速偏快、疲勞或濕熱影響"

    skip_t = 120.0 if total_dur_s >= 900 else 0.0
    settled = [p for p in moving if p["t"] >= skip_t] or moving

    cad_series = [p["cad"] * cad_mult for p in settled if p["cad"] is not None and p["cad"] > 30]
    gct_series = [p["gct"] for p in settled if p["gct"] is not None and 100 <= p["gct"] <= 450]
    vo_series = [p["vo"] for p in settled if p["vo"] is not None and 20 <= p["vo"] <= 200]
    stride_series = [p["stride"] for p in settled if p["stride"] is not None and 0.4 <= p["stride"] <= 2.5]
    pwr_series = [p["power"] for p in settled if p["power"] is not None and p["power"] > 20]

    sess_cad = session.get("avg_cad")
    avg_cad = (sess_cad * cad_mult if (sess_cad and sess_cad < 120) else sess_cad) or (
        sum(cad_series) / len(cad_series) if cad_series else None
    )
    avg_gct = session.get("avg_gct") or (sum(gct_series) / len(gct_series) if gct_series else None)
    sess_vo = session.get("avg_vo")
    avg_vo = (sess_vo * (10.0 if (sess_vo and sess_vo < 25.0) else 1.0) if sess_vo else None) or (
        sum(vo_series) / len(vo_series) if vo_series else None
    )
    sess_stride = session.get("avg_stride")
    avg_stride = (sess_stride * (0.001 if (sess_stride and sess_stride > 5.0) else 1.0) if sess_stride else None) or (
        sum(stride_series) / len(stride_series) if stride_series else None
    )
    avg_power = session.get("avg_power") or (sum(pwr_series) / len(pwr_series) if pwr_series else None)

    return RunAnalysis(
        activity_id=act_id,
        name=name,
        start_time_local=start_local,
        date=run_date,
        activity_type=act_type,
        workout_type=workout_type,
        workout_zh=WORKOUT_ZH.get(workout_type, workout_type),
        distance_km=distance_km,
        duration_min=duration_min,
        elevation_gain_m=round(elev_gain, 0),
        use_gap=use_gap,
        avg_speed_ms=round(avg_speed_ms, 3),
        avg_pace_str=fmt_pace(avg_speed_ms),
        gap_pace_str=fmt_pace(avg_gap_speed),
        avg_hr=round(avg_hr, 1) if avg_hr is not None else None,
        max_hr=round(max_hr, 1) if max_hr is not None else None,
        aerobic_te=round(aer_te, 1) if aer_te is not None else None,
        anaerobic_te=round(ana_te, 1) if ana_te is not None else None,
        te_label=te_label,
        trimp_load=trimp_load,
        hr_zone_pcts=hr_zone_pcts,
        hr_z45_pct=round(hr_z45_pct * 100.0, 1),
        pace_cv=pace_cv,
        raw_ef=raw_ef,
        gap_ef=gap_ef,
        weather_adj_ef=weather_adj_ef,
        beats_per_km=beats_per_km,
        native_running_economy=round(parsed["native_re"], 1) if parsed["native_re"] is not None else None,
        decoupling_pct=decoupling_pct,
        decoupling_valid=decoupling_valid,
        decoupling_note=decoupling_note,
        avg_cadence=round(avg_cad, 1) if avg_cad is not None else None,
        avg_gct_ms=round(avg_gct, 1) if avg_gct is not None else None,
        avg_vo_mm=round(avg_vo, 1) if avg_vo is not None else None,
        avg_stride_m=round(avg_stride, 2) if avg_stride is not None else None,
        avg_power_w=round(avg_power, 0) if avg_power is not None else None,
        cadence_drift_pct=compute_drift_pct(cad_series),
        gct_drift_pct=compute_drift_pct(gct_series),
        vo_drift_pct=compute_drift_pct(vo_series),
        stride_drift_pct=compute_drift_pct(stride_series),
        start_lat=round(start_lat, 5) if start_lat is not None else None,
        start_lon=round(start_lon, 5) if start_lon is not None else None,
        exclude_reason=exclude_reason,
        weather=weather,
        splits=splits,
        splits_kind=splits_kind,
    )


def compare_with_history(latest: RunAnalysis, main_runs: list[RunAnalysis]) -> dict[str, Any]:
    others = [r for r in main_runs if r.activity_id != latest.activity_id]
    if not others:
        return {"scope": "尚無其他正式跑步紀錄可供對比", "count": 0}

    same_type = [r for r in others if r.workout_type == latest.workout_type]
    same_tight = [
        r for r in same_type
        if abs(r.distance_km - latest.distance_km) <= max(1.5, latest.distance_km * 0.25)
    ]

    if len(same_tight) >= 2:
        pool = same_tight
        scope = f"過去同類型（{latest.workout_zh}）且距離誤差 ±25% 內"
    elif same_type:
        pool = same_type
        scope = f"過去同類型（{latest.workout_zh}，已放寬距離限制）"
    elif latest.workout_type in ("easy", "recovery"):
        aerobic_pool = [r for r in others if r.workout_type in ("easy", "recovery")]
        if aerobic_pool:
            pool = aerobic_pool
            scope = "過去有氧／輕鬆／恢復跑（合併對比）"
        else:
            pool = others
            scope = "尚無同類型正式紀錄，改對比其他正式跑步紀錄"
    else:
        pool = others
        scope = "尚無同類型正式紀錄，改對比其他正式跑步紀錄"

    def mean_of(vals: list[Optional[float]]) -> Optional[float]:
        v = [x for x in vals if x is not None]
        return sum(v) / len(v) if v else None

    avg_ef = mean_of([r.weather_adj_ef for r in pool])
    best_ef = max((r.weather_adj_ef for r in pool if r.weather_adj_ef is not None), default=None)
    avg_bpk = mean_of([r.beats_per_km for r in pool])
    avg_hr = mean_of([r.avg_hr for r in pool])
    avg_spd = mean_of([r.avg_speed_ms for r in pool])
    avg_cad = mean_of([r.avg_cadence for r in pool])
    avg_gct = mean_of([r.avg_gct_ms for r in pool])
    avg_load = mean_of([r.trimp_load for r in pool])
    avg_dec = mean_of([r.decoupling_pct for r in pool if r.decoupling_valid])
    avg_dist = mean_of([r.distance_km for r in pool])

    pace_gain_sec: Optional[float] = None
    ef_delta_pct: Optional[float] = None
    if latest.weather_adj_ef and avg_ef and latest.avg_hr:
        ef_delta_pct = round((latest.weather_adj_ef - avg_ef) / avg_ef * 100.0, 2)
        hist_spd_at_hr = (avg_ef * latest.avg_hr) / 60.0
        cur_spd_at_hr = (latest.weather_adj_ef * latest.avg_hr) / 60.0
        if hist_spd_at_hr > 0.3 and cur_spd_at_hr > 0.3:
            pace_gain_sec = round((1000.0 / hist_spd_at_hr) - (1000.0 / cur_spd_at_hr), 1)

    return {
        "scope": scope,
        "count": len(pool),
        "avg_dist_km": round(avg_dist, 2) if avg_dist is not None else None,
        "avg_pace": fmt_pace(avg_spd),
        "avg_hr": round(avg_hr, 1) if avg_hr is not None else None,
        "avg_ef": round(avg_ef, 3) if avg_ef is not None else None,
        "best_ef": round(best_ef, 3) if best_ef is not None else None,
        "avg_beats_per_km": round(avg_bpk, 1) if avg_bpk is not None else None,
        "avg_decoupling": round(avg_dec, 2) if avg_dec is not None else None,
        "avg_cadence": round(avg_cad, 1) if avg_cad is not None else None,
        "avg_gct_ms": round(avg_gct, 1) if avg_gct is not None else None,
        "avg_load": round(avg_load, 1) if avg_load is not None else None,
        "ef_delta_pct": ef_delta_pct,
        "pace_gain_sec_per_km": pace_gain_sec,
        "dates": [r.date for r in pool],
    }


def evaluate_quality(run: RunAnalysis, cmp_info: dict[str, Any]) -> None:
    score = 75
    pros: list[str] = []
    cons: list[str] = []

    if run.decoupling_valid and run.decoupling_pct is not None:
        if run.decoupling_pct < 5.0:
            score += 10
            pros.append(f"有氧解耦僅 {run.decoupling_pct:+.1f}%（< 5%），耐力底盤穩健。")
        elif run.decoupling_pct < 8.0:
            pros.append(f"心率漂移 {run.decoupling_pct:+.1f}% 屬可控範圍，後段稍有疲勞。")
        else:
            score -= 10
            cons.append(f"有氧解耦達 {run.decoupling_pct:+.1f}%（> 8%），後段配速與心率脫鉤較明顯。")

    if run.workout_type in ("easy", "recovery"):
        if run.hr_z45_pct <= 5.0:
            score += 6
            pros.append(f"強度紀律佳，Zone 4–5 僅佔 {run.hr_z45_pct:.1f}%，確實達成輕鬆恢復目的。")
        elif run.hr_z45_pct > 15.0:
            score -= 10
            cons.append(f"輕鬆／Z2 課表有 {run.hr_z45_pct:.1f}% 時間衝進 Zone 4–5，配速可能太快或需檢查心率區間設定。")
        if run.pace_cv is not None and run.pace_cv <= 0.06:
            score += 4
            pros.append(f"配速均勻度高（變異係數 CV {run.pace_cv:.2f}）。")
    elif run.workout_type == "tempo":
        if run.pace_cv is not None and run.pace_cv <= 0.08:
            score += 6
            pros.append(f"節奏跑配速控制穩定（CV {run.pace_cv:.2f}）。")
        elif run.pace_cv is not None and run.pace_cv > 0.14:
            score -= 6
            cons.append(f"配速起伏偏大（CV {run.pace_cv:.2f}），前快後慢可能影響閾值刺激。")
    elif run.workout_type == "interval":
        if run.anaerobic_te is not None and run.anaerobic_te >= 2.0:
            score += 6
            pros.append(f"無氧刺激到位（無氧 TE {run.anaerobic_te:.1f}）。")

    if run.cadence_drift_pct is not None and run.duration_min >= 15:
        if run.cadence_drift_pct <= -4.0:
            score -= 6
            cons.append(f"後 20% 步頻下滑 {run.cadence_drift_pct:.1f}%，出現疲勞掉頻跡象。")
        elif run.cadence_drift_pct >= -1.5 and run.duration_min >= 25:
            pros.append(f"後段步頻維持穩定（變化 {run.cadence_drift_pct:+.1f}%）。")

    if run.gct_drift_pct is not None and run.duration_min >= 15:
        if run.gct_drift_pct >= 4.0:
            score -= 6
            cons.append(f"後 20% 觸地時間拉長 {run.gct_drift_pct:+.1f}%，支撐肌力與彈性略降。")
        elif run.gct_drift_pct <= 1.5 and run.duration_min >= 25:
            pros.append(f"後段觸地時間幾乎未拉長（{run.gct_drift_pct:+.1f}%），跑姿維持紮實。")

    ef_delta = cmp_info.get("ef_delta_pct")
    gain = cmp_info.get("pace_gain_sec_per_km")
    if ef_delta is not None and gain is not None and cmp_info.get("count", 0) >= 1:
        if ef_delta >= 2.0:
            score += 8
            pros.append(f"天氣修正 EF 較對比平均高 {ef_delta:+.1f}%（同心率下等效配速快 {gain:+.1f} 秒/km）。")
        elif ef_delta <= -3.0:
            score -= 6
            cons.append(f"天氣修正 EF 較對比平均低 {ef_delta:.1f}%（同心率下慢 {abs(gain):.1f} 秒/km），可能尚帶疲勞。")

    if cmp_info.get("avg_dist_km") and abs(run.distance_km - cmp_info["avg_dist_km"]) >= 2.0:
        cons.append(f"註：本次距離 {run.distance_km:.2f} km 與對比平均 {cmp_info['avg_dist_km']:.2f} km 差距較大，長短距離的 EF 會受疲勞累積影響。")

    if not pros:
        pros.append("順利完成課表並記錄完整 .FIT 數據，持續累積可提升對比準確度。")
    if not cons:
        cons.append("各項核心指標皆在健康範圍，維持良好恢復節奏即可。")

    run.quality_score = int(clamp(score, 30, 98))
    run.pros = pros
    run.cons = cons


def sync_and_load_runs(days: int, max_runs: int, no_fetch: bool) -> list[dict[str, Any]]:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached_meta: dict[str, dict[str, Any]] = {}
    if META_CACHE_PATH.exists():
        try:
            cached_meta = json.loads(META_CACHE_PATH.read_text(encoding="utf-8"))
        except Exception:
            cached_meta = {}

    if no_fetch:
        runs = [m for m in cached_meta.values() if (CACHE_DIR / f"{m['activityId']}.zip").exists()]
        runs.sort(key=lambda x: str(x.get("startTimeLocal") or ""))
        return runs

    api_key = os.environ.get("GARMIN_API_KEY", "").strip().strip('"').strip("'")
    if not api_key:
        if cached_meta:
            print("[提示] 未偵測到 GARMIN_API_KEY，改用本地 fit_cache/ 快取資料。")
            runs = [m for m in cached_meta.values() if (CACHE_DIR / f"{m['activityId']}.zip").exists()]
            runs.sort(key=lambda x: str(x.get("startTimeLocal") or ""))
            return runs
        print("[錯誤] 找不到環境變數 GARMIN_API_KEY。")
        print("  Windows cmd: set GARMIN_API_KEY=你的金鑰")
        sys.exit(1)

    today = datetime.now(HK_TZ).date()
    start_date = today - timedelta(days=max(1, days) - 1)
    auth = PersonalApiAuthenticator()
    client: Optional[GarminPersonalApiClient] = None

    try:
        try:
            bearer = auth.obtain_token(api_key)
        except (HttpError, GarminPersonalApiError) as exc:
            print(f"[錯誤] API Key 驗證失敗：{exc}")
            sys.exit(1)
        client = GarminPersonalApiClient(bearer_token=bearer.access_token)

        print(f"正在搜尋 {start_date.isoformat()} ~ {today.isoformat()} 的跑步活動...")
        found: list[dict[str, Any]] = []
        offset = 0
        for _ in range(15):
            raw = call_with_retry(
                client.search_activities,
                start=offset,
                limit=20,
                start_date=start_date.isoformat(),
                end_date=today.isoformat(),
            )
            batch = extract_activity_list(raw)
            if not batch:
                break
            found.extend(batch)
            if len(batch) < 20:
                break
            offset += len(batch)
            time.sleep(0.2)

        run_items = [x for x in found if is_running_activity(x)]
        run_items.sort(key=lambda x: str(x.get("startTimeLocal") or ""), reverse=True)
        run_items = run_items[:max_runs]
        print(f"共找到 {len(run_items)} 筆跑步活動（含路跑／田徑場等）。")

        downloaded = 0
        for item in run_items:
            aid = str(item.get("activityId") or "")
            if not aid:
                continue
            cached_meta[aid] = to_plain(item)
            fit_file = CACHE_DIR / f"{aid}.zip"
            if fit_file.exists() and fit_file.stat().st_size > 100:
                continue
            print(f"  下載 .FIT：{item.get('startTimeLocal', '')[:10]} | {item.get('activityName', '')} ...")
            try:
                blob = call_with_retry(client.download_activity, aid)
                if isinstance(blob, (bytes, bytearray)) and len(blob) > 100:
                    fit_file.write_bytes(bytes(blob))
                    downloaded += 1
                else:
                    print(f"    [略過] 活動 {aid} 未回傳有效 .FIT 檔案。")
            except Exception as exc:
                print(f"    [下載失敗] 活動 {aid}：{exc}")
            time.sleep(0.25)

        META_CACHE_PATH.write_text(json.dumps(cached_meta, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"同步完成（新下載 {downloaded} 筆，其餘直接沿用本地快取）。")

    finally:
        if client is not None:
            client.close()
        auth.close()

    runs = [m for m in cached_meta.values() if (CACHE_DIR / f"{m['activityId']}.zip").exists()]
    runs.sort(key=lambda x: str(x.get("startTimeLocal") or ""))
    return runs


def print_report(
    latest: RunAnalysis,
    cmp_info: dict[str, Any],
    main_runs: list[RunAnalysis],
    excluded_runs: list[RunAnalysis],
) -> None:
    w = latest.weather
    weather_str = (
        f"{w.temp_c:.1f}°C | 濕度 {w.humidity_pct:.0f}% | 露點 {w.dew_point_c:.1f}°C | 濕熱折減 {w.heat_penalty_pct:.1f}%"
        if w.temp_c is not None and w.humidity_pct is not None and w.dew_point_c is not None
        else "無天氣資料"
    )
    dec_str = f"{latest.decoupling_pct:+.2f}%（{latest.decoupling_note}）" if latest.decoupling_pct is not None else latest.decoupling_note
    z_str = " / ".join(f"Z{i+1} {p:.0f}%" for i, p in enumerate(latest.hr_zone_pcts))
    gap_label = f"GAP {latest.gap_pace_str}/km" if latest.use_gap else "平地／田徑（未開 GAP）"

    print("=" * 72)
    print(f" 最近一次正式跑步深度分析（正式訓練 {len(main_runs)} 筆｜已排除 {len(excluded_runs)} 筆）")
    print("=" * 72)
    print(f" 活動：{latest.name}  [{latest.workout_zh}]")
    print(f" 時間：{latest.start_time_local}   距離：{latest.distance_km:.2f} km   用時：{latest.duration_min:.1f} min")
    print(f" 配速：{latest.avg_pace_str}/km（{gap_label}）  爬升：{latest.elevation_gain_m:.0f} m  配速 CV：{latest.pace_cv or 'N/A'}")
    print(f" 心率：均 {latest.avg_hr or 'N/A'} / 高 {latest.max_hr or 'N/A'} bpm   TRIMP 負荷：{latest.trimp_load:.1f}")
    print(f" 訓練效果：有氧 TE {latest.aerobic_te or 'N/A'} | 無氧 TE {latest.anaerobic_te or 'N/A'} | {latest.te_label or 'N/A'}")
    print(f" 心率區間：{z_str}")
    print(f" 天氣：{weather_str}")
    print("-" * 72)
    print(f" 訓練質量評分：{latest.quality_score} / 100")
    print(" 優點：")
    for p in latest.pros:
        print(f"   + {p}")
    print(" 待改進／留意：")
    for c in latest.cons:
        print(f"   - {c}")
    print("-" * 72)
    print(" 跑步經濟性與動態：")
    print(
        f"   EF (原始 / GAP / 天氣修正)：{latest.raw_ef or 'N/A'} / "
        f"{latest.gap_ef or 'N/A'} / {latest.weather_adj_ef or 'N/A'} m·min⁻¹/bpm"
    )
    print(f"   每公里心跳成本：{latest.beats_per_km or 'N/A'} 下/km   有氧解耦：{dec_str}")
    if latest.native_running_economy is not None:
        print(f"   Garmin 原生跑步經濟性：{latest.native_running_economy:.1f} ml/kg/km")
    print(
        f"   平均步頻：{latest.avg_cadence or 'N/A'} spm ({latest.cadence_drift_pct:+.1f}%)"
        if latest.cadence_drift_pct is not None else f"   平均步頻：{latest.avg_cadence or 'N/A'} spm"
    )
    if latest.avg_gct_ms is not None:
        g_d = f" ({latest.gct_drift_pct:+.1f}%)" if latest.gct_drift_pct is not None else ""
        print(f"   觸地時間 GCT：{latest.avg_gct_ms:.0f} ms{g_d}")
    if latest.avg_vo_mm is not None:
        v_d = f" ({latest.vo_drift_pct:+.1f}%)" if latest.vo_drift_pct is not None else ""
        print(f"   垂直振幅 VO：{latest.avg_vo_mm:.1f} mm{v_d}")
    if latest.avg_stride_m is not None:
        s_d = f" ({latest.stride_drift_pct:+.1f}%)" if latest.stride_drift_pct is not None else ""
        print(f"   平均步幅：{latest.avg_stride_m:.2f} m{s_d}")
    if latest.avg_power_w is not None:
        print(f"   平均功率：{latest.avg_power_w:.0f} W")
    print("-" * 72)
    print(f" 歷史同類型對比：{cmp_info.get('scope')}（共 {cmp_info.get('count', 0)} 筆）")
    if cmp_info.get("count", 0) > 0:
        print(f" {'指標':<16} | {'本次':>12} | {'歷史平均':>12} | {'歷史最佳':>12}")
        print(f" {'配速 (/km)':<16} | {latest.avg_pace_str:>12} | {cmp_info.get('avg_pace', 'N/A'):>12} | {'-':>12}")
        print(f" {'平均心率 (bpm)':<16} | {str(latest.avg_hr or 'N/A'):>12} | {str(cmp_info.get('avg_hr') or 'N/A'):>12} | {'-':>12}")
        print(f" {'天氣修正 EF':<16} | {str(latest.weather_adj_ef or 'N/A'):>12} | {str(cmp_info.get('avg_ef') or 'N/A'):>12} | {str(cmp_info.get('best_ef') or 'N/A'):>12}")
        print(f" {'心跳/km':<16} | {str(latest.beats_per_km or 'N/A'):>12} | {str(cmp_info.get('avg_beats_per_km') or 'N/A'):>12} | {'-':>12}")
        print(f" {'步頻 (spm)':<16} | {str(latest.avg_cadence or 'N/A'):>12} | {str(cmp_info.get('avg_cadence') or 'N/A'):>12} | {'-':>12}")
        print(f" {'TRIMP 負荷':<16} | {latest.trimp_load:>12.1f} | {str(cmp_info.get('avg_load') or 'N/A'):>12} | {'-':>12}")
        gain = cmp_info.get("pace_gain_sec_per_km")
        if gain is not None:
            word = "快" if gain >= 0 else "慢"
            print(f" >> 進步訊號：在相同心率下，天氣修正後等效配速比對比平均{word} {abs(gain):.1f} 秒/公里")
    if latest.splits:
        print("-" * 72)
        title = "分段詳情（Lap）" if latest.splits_kind == "lap" else "每公里分段（Split）"
        print(f" {title}：")
        for s in latest.splits[:20]:
            hr_s = f"{s.avg_hr:.0f}" if s.avg_hr is not None else "N/A"
            cad_s = f"{s.avg_cadence:.0f}" if s.avg_cadence is not None else "N/A"
            print(f"   {s.label:<12} | {s.distance_m/1000:4.2f}k | {s.avg_pace_str}/km | HR {hr_s:>3} | 步頻 {cad_s:>3}")
        if len(latest.splits) > 20:
            print(f"   ... 其餘 {len(latest.splits) - 20} 段請見 HTML 圖表或 JSON")
    print("-" * 72)
    print(f" 全部正式訓練一覽（{len(main_runs)} 筆）：")
    for r in main_runs:
        dec_s = f"{r.decoupling_pct:+.1f}%" if r.decoupling_pct is not None else "  -  "
        cv_s = f"{r.pace_cv:.2f}" if r.pace_cv is not None else " - "
        print(
            f"   {r.date} | {r.workout_zh:<7} | {r.distance_km:4.2f}k | {r.avg_pace_str}/km | "
            f"HR {str(int(round(r.avg_hr))) if r.avg_hr else 'N/A':>3} | EF {str(r.weather_adj_ef or 'N/A'):>5} | "
            f"Dec {dec_s:>6} | CV {cv_s} | {r.te_label or '-'}"
        )
    if excluded_runs:
        print(f" 已排除紀錄（{len(excluded_runs)} 筆，不列入主分析與 EF 對比）：")
        for r in excluded_runs:
            print(f"   {r.date} | {r.distance_km:4.2f}k | {r.duration_min:4.1f}m | {r.avg_pace_str}/km | {r.exclude_reason} | {r.name}")
    print("=" * 72)


def save_chart_html(latest: RunAnalysis, main_runs: list[RunAnalysis], out_html: Path) -> bool:
    try:
        import plotly.graph_objects as go
        from plotly.subplots import make_subplots
    except ImportError:
        print("[提示] 尚未安裝 plotly，略過圖表生成。")
        return False

    fig = make_subplots(
        rows=3,
        cols=1,
        vertical_spacing=0.10,
        row_heights=[0.34, 0.33, 0.33],
        specs=[
            [{"secondary_y": True}],
            [{"secondary_y": False}],
            [{"secondary_y": True}],
        ],
        subplot_titles=(
            f"1. 最近一次正式訓練分段配速 vs 心率（{latest.name}）",
            "2. 正式訓練「天氣修正 EF」趨勢（已排除短片段與略過紀錄）",
            "3. 跑步經濟性：每公里心跳成本 vs 距離",
        ),
    )

    valid_splits = [s for s in latest.splits if s.avg_speed_ms > 0.3]
    if valid_splits:
        sp_labels = [s.label for s in valid_splits]
        sp_pace_min = [round((1000.0 / s.avg_speed_ms) / 60.0, 2) for s in valid_splits]
        sp_hrs = [s.avg_hr for s in valid_splits]
        fig.add_trace(
            go.Bar(
                x=sp_labels, y=sp_pace_min,
                name="配速 (min/km)",
                text=[s.avg_pace_str for s in valid_splits],
                textposition="outside",
                marker_color="#3498db",
            ),
            row=1, col=1, secondary_y=False,
        )
        fig.add_trace(
            go.Scatter(
                x=sp_labels, y=sp_hrs,
                mode="lines+markers", name="平均心率 (bpm)",
                line=dict(color="#e74c3c", width=2.4),
            ),
            row=1, col=1, secondary_y=True,
        )

    color_map = {
        "easy": "#2ecc71",
        "recovery": "#1abc9c",
        "long": "#2980b9",
        "tempo": "#f39c12",
        "interval": "#e74c3c",
        "race": "#8e44ad",
    }
    for wt in WORKOUT_ZH:
        grp = [r for r in main_runs if r.workout_type == wt and r.weather_adj_ef is not None]
        if not grp:
            continue
        fig.add_trace(
            go.Scatter(
                x=[r.date for r in grp],
                y=[r.weather_adj_ef for r in grp],
                mode="markers+lines",
                name=WORKOUT_ZH[wt],
                marker=dict(size=9, color=color_map.get(wt, "#7f8c8d")),
                line=dict(width=1.2, dash="dot"),
                text=[f"{r.name} ({r.distance_km}km, {r.avg_pace_str}/km, HR {r.avg_hr})" for r in grp],
                hovertemplate="%{x}<br>%{text}<br>天氣修正 EF: %{y:.3f}<extra></extra>",
            ),
            row=2, col=1,
        )
    if latest.weather_adj_ef is not None:
        fig.add_trace(
            go.Scatter(
                x=[latest.date], y=[latest.weather_adj_ef],
                mode="markers", name="本次訓練",
                marker=dict(size=15, symbol="star", color="#f1c40f", line=dict(color="#2c3e50", width=1.5)),
            ),
            row=2, col=1,
        )

    fig.add_trace(
        go.Bar(
            x=[f"{r.date} ({r.workout_zh[:2]})" for r in main_runs],
            y=[r.beats_per_km for r in main_runs],
            name="每公里心跳數（越低越省）",
            marker_color=["#e67e22" if r.activity_id == latest.activity_id else "#95a5a6" for r in main_runs],
            text=[f"{r.beats_per_km:.0f}" if r.beats_per_km else "" for r in main_runs],
            textposition="outside",
        ),
        row=3, col=1, secondary_y=False,
    )
    fig.add_trace(
        go.Scatter(
            x=[f"{r.date} ({r.workout_zh[:2]})" for r in main_runs],
            y=[r.distance_km for r in main_runs],
            mode="lines+markers", name="距離 (km)",
            line=dict(color="#2c3e50", width=2.0),
        ),
        row=3, col=1, secondary_y=True,
    )

    fig.update_yaxes(title_text="配速 (min/km)", row=1, col=1, secondary_y=False)
    fig.update_yaxes(title_text="心率 (bpm)", row=1, col=1, secondary_y=True)
    fig.update_yaxes(title_text="天氣修正 EF", row=2, col=1)
    fig.update_yaxes(title_text="心跳 / km", row=3, col=1, secondary_y=False)
    fig.update_yaxes(title_text="距離 (km)", row=3, col=1, secondary_y=True)

    fig.update_layout(
        title=(
            f"正式跑步深度分析：{latest.name}（質量評分 {latest.quality_score}/100）"
            f"<br><sup>{latest.date}｜{latest.distance_km:.2f} km｜{latest.avg_pace_str}/km｜"
            f"HR {latest.avg_hr or 'N/A'}｜{latest.workout_zh}</sup>"
        ),
        height=980,
        template="plotly_white",
        legend=dict(orientation="h", yanchor="top", y=-0.05, xanchor="center", x=0.5),
        margin=dict(t=100, b=90, l=65, r=65),
    )
    fig.write_html(str(out_html), include_plotlyjs=True)
    return True


def save_history_csv(all_runs: list[RunAnalysis], out_csv: Path) -> None:
    headers = [
        "date", "activity_id", "name", "workout_type", "exclude_reason", "distance_km", "duration_min",
        "avg_pace", "gap_pace", "elevation_gain_m", "avg_hr", "max_hr", "trimp_load",
        "te_label", "pace_cv", "raw_ef", "gap_ef", "weather_adj_ef", "beats_per_km", "decoupling_pct",
        "avg_cadence", "avg_gct_ms", "avg_vo_mm", "avg_stride_m",
        "temp_c", "humidity_pct", "dew_point_c", "heat_penalty_pct",
    ]
    with out_csv.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(headers)
        for r in all_runs:
            w.writerow([
                r.date, r.activity_id, r.name, r.workout_type, r.exclude_reason, r.distance_km, r.duration_min,
                r.avg_pace_str, r.gap_pace_str, r.elevation_gain_m, r.avg_hr, r.max_hr, r.trimp_load,
                r.te_label, r.pace_cv, r.raw_ef, r.gap_ef, r.weather_adj_ef, r.beats_per_km, r.decoupling_pct,
                r.avg_cadence, r.avg_gct_ms, r.avg_vo_mm, r.avg_stride_m,
                r.weather.temp_c, r.weather.humidity_pct, r.weather.dew_point_c, r.weather.heat_penalty_pct,
            ])


def main() -> None:
    parser = argparse.ArgumentParser(description="Garmin .FIT 最近一次正式跑步深度分析＋同類型對比模組")
    parser.add_argument("--days", type=int, default=60, help="同步天數（預設 60 天）")
    parser.add_argument("--max-runs", type=int, default=30, help="最多抓取跑步筆數（預設 30 筆）")
    parser.add_argument("--min-km", type=float, default=1.5, help="正式訓練最低距離門檻（預設 1.5 km）")
    parser.add_argument("--min-min", type=float, default=10.0, help="正式訓練最低時間門檻（預設 10.0 分鐘）")
    parser.add_argument("--ignore-name", type=str, default="drill", help="依活動名稱略過不入主分析的關鍵字（逗號分隔；留空則不略過）")
    parser.add_argument("--no-fetch", action="store_true", help="只用 fit_cache/ 本地快取分析，不連 Garmin")
    parser.add_argument("--no-weather", action="store_true", help="跳過 Open-Meteo 天氣查詢")
    parser.add_argument("--out-json", type=str, default="latest_run_analysis.json")
    parser.add_argument("--out-csv", type=str, default="runs_history.csv")
    parser.add_argument("--out-html", type=str, default="run_analysis_chart.html")
    args = parser.parse_args()

    ignore_keywords = [k.strip().lower() for k in args.ignore_name.split(",") if k.strip()]

    run_metas = sync_and_load_runs(days=args.days, max_runs=args.max_runs, no_fetch=args.no_fetch)
    if not run_metas:
        print("[錯誤] 找不到可分析的跑步活動。")
        sys.exit(1)

    weather_cache = load_weather_cache()
    analyses: list[RunAnalysis] = []

    print(f"正在解析 {len(run_metas)} 份 .FIT 檔案...")
    for m in run_metas:
        aid = str(m["activityId"])
        fit_path = CACHE_DIR / f"{aid}.zip"
        try:
            a = build_run_analysis(
                m,
                fit_path,
                weather_cache,
                use_weather=not args.no_weather,
                min_km=args.min_km,
                min_min=args.min_min,
                ignore_keywords=ignore_keywords,
            )
            analyses.append(a)
        except Exception as exc:
            print(f"  [略過] {m.get('startTimeLocal', '')[:10]} {m.get('activityName', aid)}：{exc}")

    if not args.no_weather:
        save_weather_cache(weather_cache)

    if not analyses:
        print("[錯誤] 所有 .FIT 檔都解析失敗。")
        sys.exit(1)

    analyses.sort(key=lambda r: r.start_time_local)
    main_runs = [r for r in analyses if not r.exclude_reason]
    excluded_runs = [r for r in analyses if r.exclude_reason]
    if not main_runs:
        main_runs = analyses
        excluded_runs = []

    latest = main_runs[-1]
    cmp_info = compare_with_history(latest, main_runs)
    evaluate_quality(latest, cmp_info)

    print_report(latest, cmp_info, main_runs, excluded_runs)

    out_json = Path(args.out_json)
    payload = {
        "latest_run": asdict(latest),
        "comparison": cmp_info,
        "main_runs_count": len(main_runs),
        "excluded_runs_count": len(excluded_runs),
    }
    out_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[已輸出] 深度分析 JSON：{out_json.resolve()}")

    out_csv = Path(args.out_csv)
    save_history_csv(analyses, out_csv)
    print(f"[已輸出] 歷史跑步總表 CSV：{out_csv.resolve()}")

    out_html = Path(args.out_html)
    if save_chart_html(latest, main_runs, out_html):
        print(f"[已輸出] 互動分析圖表 HTML：{out_html.resolve()}（用瀏覽器打開）")


if __name__ == "__main__":
    main()