from __future__ import annotations

import html
import json
import math
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import advanced_metrics as am
import analyze_runs as ar

WELLNESS_CACHE_PATH = ar.CACHE_DIR / "wellness_details.json"
IMPACT_CACHE_PATH = ar.CACHE_DIR / "impact_load_cache.json"

# ---------------------------------------------------------------------------
# Garmin 原生色票與標準表
# ---------------------------------------------------------------------------

# Garmin Training Readiness 5 色分區（對齊 Garmin 官方手冊）
TR_BANDS: list[tuple[float, float, str, str, str, str, str]] = [
    # (min_score, max_score, code, zh_label, color, sub_en, sub_zh)
    (95.0, 100.0, "Prime", "巔峰狀態", "#8E24AA", "Best possible", "最佳競技狀態"),
    (75.0, 94.99, "High", "高度完備", "#1E88E5", "Ready for challenges", "已準備好迎接挑戰"),
    (50.0, 74.99, "Moderate", "中等完備", "#43A047", "Good to go", "可依計畫正常訓練"),
    (25.0, 49.99, "Low", "完備偏低", "#FB8C00", "Time to slow down", "建議放慢節奏與降強度"),
    (0.0, 24.99, "Poor", "急需恢復", "#E53935", "Let your body recover", "讓身體專注休息恢復"),
]

# Garmin Endurance Score 7 色分區（對齊 Garmin 官方手冊）
ENDURANCE_BAND_META: list[tuple[str, str, str]] = [
    ("Recreational", "休閒級", "#E53935"),
    ("Intermediate", "中階級", "#FB8C00"),
    ("Trained", "規律訓練", "#F9A825"),
    ("Well Trained", "良好訓練", "#43A047"),
    ("Expert", "專業級", "#1E88E5"),
    ("Superior", "優異級", "#8E24AA"),
    ("Elite", "菁英級", "#E91E63"),
]

# Garmin / Firstbeat Analytics 官方 Endurance Score 分齡分性別標準表
# 6 個門檻值依序對應：Intermediate, Trained, Well Trained, Expert, Superior, Elite 下限
GARMIN_ENDURANCE_TABLES: dict[str, list[tuple[int, int, str, tuple[int, int, int, int, int, int]]]] = {
    "M": [
        (0, 20, "18-20", (5000, 5700, 6300, 7000, 7600, 8300)),
        (21, 39, "21-39", (5100, 5800, 6600, 7300, 8100, 8800)),
        (40, 44, "40-44", (5100, 5800, 6500, 7200, 7900, 8600)),
        (45, 49, "45-49", (5000, 5700, 6400, 7000, 7700, 8400)),
        (50, 54, "50-54", (4900, 5500, 6100, 6800, 7400, 8000)),
        (55, 59, "55-59", (4600, 5100, 5700, 6200, 6800, 7300)),
        (60, 64, "60-64", (4300, 4800, 5300, 5700, 6200, 6700)),
        (65, 69, "65-69", (4100, 4500, 4900, 5400, 5800, 6200)),
        (70, 74, "70-74", (3800, 4200, 4600, 4900, 5300, 5700)),
        (75, 80, "75-80", (3600, 3900, 4300, 4600, 5000, 5300)),
        (81, 120, "80+", (3300, 3600, 4000, 4300, 4700, 5000)),
    ],
    "F": [
        (0, 20, "18-20", (4600, 5100, 5500, 6000, 6400, 6900)),
        (21, 39, "21-39", (4700, 5200, 5700, 6300, 6800, 7300)),
        (40, 44, "40-44", (4700, 5200, 5700, 6200, 6700, 7200)),
        (45, 49, "45-49", (4600, 5100, 5600, 6100, 6600, 7100)),
        (50, 54, "50-54", (4500, 5000, 5400, 5900, 6300, 6800)),
        (55, 59, "55-59", (4300, 4700, 5100, 5600, 6000, 6400)),
        (60, 64, "60-64", (4100, 4500, 4900, 5300, 5700, 6100)),
        (65, 69, "65-69", (3800, 4200, 4600, 4900, 5300, 5700)),
        (70, 74, "70-74", (3700, 4100, 4400, 4800, 5100, 5500)),
        (75, 80, "75-80", (3500, 3800, 4200, 4500, 4900, 5200)),
        (81, 120, "80+", (3200, 3500, 3800, 4100, 4400, 4700)),
    ],
}


def clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, v))


def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def _bi(zh: Any, en: Any, tag: str = "span", cls: str = "", style: str = "") -> str:
    c_attr = f' class="{cls}"' if cls else ""
    s_attr = f' style="{style}"' if style else ""
    return f'<{tag}{c_attr}{s_attr} data-zh="{_esc(zh)}" data-en="{_esc(en)}">{_esc(zh)}</{tag}>'


def _arc_path(cx: float, cy: float, r: float, a0_deg: float, a1_deg: float) -> str:
    rad0 = math.radians(a0_deg)
    rad1 = math.radians(a1_deg)
    x0, y0 = cx + r * math.cos(rad0), cy + r * math.sin(rad0)
    x1, y1 = cx + r * math.cos(rad1), cy + r * math.sin(rad1)
    large = 1 if (a1_deg - a0_deg) > 180.0 else 0
    return f"M {x0:.2f} {y0:.2f} A {r:.2f} {r:.2f} 0 {large} 1 {x1:.2f} {y1:.2f}"


# --- V3_HELPERS_START ---
def _extract_zone_seconds(meta: dict[str, Any], duration_s: float) -> list[float]:
    # 回傳 [Z1, Z2, Z3, Z4, Z5] 秒數（自動判定毫秒或秒）
    zs = [max(0.0, ar.num_or_none(meta.get(f"hrTimeInZone_{k}")) or 0.0) for k in range(1, 6)]
    total = sum(zs)
    if total <= 0:
        return [0.0, 0.0, 0.0, 0.0, 0.0]
    scale = 1000.0 if (duration_s > 0 and total > duration_s * 5.0) else 1.0
    return [z / scale for z in zs]


def _extract_te_pair(meta: dict[str, Any]) -> tuple[float, float]:
    aer = max(0.0, ar.num_or_none(meta.get("aerobicTrainingEffect")) or 0.0)
    ana = max(0.0, ar.num_or_none(meta.get("anaerobicTrainingEffect")) or 0.0)
    return aer, ana


def _extract_native_recovery_hours(obj: Any, _depth: int = 0) -> Optional[float]:
    # 從活動 meta 或 summary dict 探測 Garmin 原生恢復時間，統一轉為小時
    if not isinstance(obj, dict) or _depth > 2:
        return None
    for k, raw in obj.items():
        kl = str(k).lower()
        if "recovery" in kl and ("time" in kl or "duration" in kl or "hour" in kl or "min" in kl):
            v = ar.num_or_none(raw)
            if v is None or v < 0:
                continue
            if "min" in kl:
                return round(v / 60.0, 1) if v <= 96 * 60 else None
            if "sec" in kl:
                return round(v / 3600.0, 1) if v <= 96 * 3600 else None
            if "hour" in kl:
                return round(v, 1) if v <= 96 else None
            return round(v / 60.0, 1) if v > 96.0 else round(v, 1)
    for sub_k in ("summaryDTO", "metadataDTO", "recovery", "summary", "data"):
        sub = obj.get(sub_k)
        if isinstance(sub, dict):
            found = _extract_native_recovery_hours(sub, _depth + 1)
            if found is not None:
                return found
    return None
# --- V3_HELPERS_END ---


# ---------------------------------------------------------------------------
# 0. 睡眠分期 & 壓力快取讀寫（完全相容現有 my_data.csv，不破壞欄位）
# ---------------------------------------------------------------------------

def _deep_find_float(obj: Any, candidate_keys: tuple[str, ...]) -> Optional[float]:
    if not isinstance(obj, dict):
        return None
    for k in candidate_keys:
        if k in obj and obj[k] is not None:
            v = ar.num_or_none(obj[k])
            if v is not None:
                return v
    for sub_k in ("dailySleepDTO", "sleepScores", "overall", "summary", "data"):
        sub = obj.get(sub_k)
        if isinstance(sub, dict):
            v = _deep_find_float(sub, candidate_keys)
            if v is not None:
                return v
    return None


def load_wellness_cache(path: Path = WELLNESS_CACHE_PATH) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def save_wellness_cache(cache: dict[str, dict[str, Any]], path: Path = WELLNESS_CACHE_PATH) -> None:
    ar.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    ordered = {k: cache[k] for k in sorted(cache.keys())}
    path.write_text(json.dumps(ordered, ensure_ascii=False, indent=2), encoding="utf-8")


def update_wellness_cache_from_api(
    sleep_items: list[tuple[Optional[str], dict[str, Any]]],
    summary_items: list[tuple[Optional[str], dict[str, Any]]],
    normalize_date_fn: Any,
    date_paths: Any,
    pick_raw_fn: Any,
) -> dict[str, dict[str, Any]]:
    """
    從 daily_coach.py 既有抓取到的 sleep_items 與 summary_items 擷取：
    - deep_min / rem_min / light_min / awake_min / total_sleep_min / sleep_stress
    - avg_stress（每日平均壓力）
    存成獨立快取 fit_cache/wellness_details.json，完全不更動 my_data.csv 格式。
    """
    cache = load_wellness_cache()

    for fallback_d, item in sleep_items:
        ds = normalize_date_fn(pick_raw_fn(item, date_paths)) or fallback_d
        if not ds:
            continue
        row = cache.setdefault(ds, {})
        deep_s = _deep_find_float(item, ("deepSleepSeconds", "deepSleepDurationInSeconds", "deep_sleep_seconds"))
        rem_s = _deep_find_float(item, ("remSleepSeconds", "remSleepInSeconds", "rem_sleep_seconds"))
        light_s = _deep_find_float(item, ("lightSleepSeconds", "lightSleepDurationInSeconds", "light_sleep_seconds"))
        awake_s = _deep_find_float(item, ("awakeSleepSeconds", "awakeDurationInSeconds", "awake_sleep_seconds"))
        tot_s = _deep_find_float(item, ("sleepTimeSeconds", "durationInSeconds", "totalSleepSeconds"))
        s_stress = _deep_find_float(item, ("avgSleepStress", "averageSleepStress", "sleepStress"))

        if deep_s is not None:
            row["deep_min"] = round(deep_s / 60.0, 1)
        if rem_s is not None:
            row["rem_min"] = round(rem_s / 60.0, 1)
        if light_s is not None:
            row["light_min"] = round(light_s / 60.0, 1)
        if awake_s is not None:
            row["awake_min"] = round(awake_s / 60.0, 1)
        if tot_s is not None:
            row["total_sleep_min"] = round(tot_s / 60.0, 1)
        elif all(k in row for k in ("deep_min", "rem_min", "light_min")):
            row["total_sleep_min"] = round(row["deep_min"] + row["rem_min"] + row["light_min"], 1)
        if s_stress is not None and 0 <= s_stress <= 100:
            row["sleep_stress"] = round(s_stress, 1)

    for fallback_d, item in summary_items:
        ds = normalize_date_fn(pick_raw_fn(item, date_paths)) or fallback_d
        if not ds:
            continue
        row = cache.setdefault(ds, {})
        avg_st = _deep_find_float(item, ("averageStressLevel", "avgStressLevel", "overallStressLevel", "stressAvg"))
        if avg_st is not None and 1 <= avg_st <= 100:
            row["avg_stress"] = round(avg_st, 1)
        rec_h_nat = _extract_native_recovery_hours(item)
        if rec_h_nat is not None:
            row["recovery_hours_native"] = rec_h_nat

    save_wellness_cache(cache)
    return cache


# ---------------------------------------------------------------------------
# 1. Garmin 原生 Training Readiness（訓練完備度）
# ---------------------------------------------------------------------------

@dataclass
class ReadinessFactor:
    key: str
    name_zh: str
    name_en: str
    score: float                  # 0–100 對完備度的貢獻分
    weight_pct: float             # 實際歸一化權重 %
    tier_zh: str                  # 高 / 中 / 低
    tier_en: str                  # High / Moderate / Low
    status_zh: str                # Garmin 原生語意，例如「平衡」「短」「佳」
    status_en: str
    color: str
    value_zh: str                 # 顯示數值，例如「84 分 · 深21% REM23%」
    value_en: str
    detail_zh: str
    detail_en: str


@dataclass
class TrainingReadinessResult:
    date: str
    score: Optional[int]          # Garmin 原生為 1–100 整數
    raw_score: Optional[float]
    band_code: str                # Prime / High / Moderate / Low / Poor / Calibrating
    band_zh: str
    band_sub_en: str
    band_sub_zh: str
    color: str
    recovery_hours: float
    sleep_effective_score: Optional[float]
    sleep_stage_score: Optional[float]
    sleep_stages: dict[str, Any]
    factors: list[ReadinessFactor] = field(default_factory=list)
    commentary_zh: str = ""
    commentary_en: str = ""
    bottleneck_note_zh: str = ""
    bottleneck_note_en: str = ""


def _rate_hml(score: float) -> tuple[str, str, str]:
    """將 0–100 子分數轉成「高 / 中 / 低」與語意顏色。"""
    if score >= 75.0:
        return "高", "High", "#34C759"
    if score >= 45.0:
        return "中", "Moderate", "#FF9500"
    return "低", "Low", "#FF3B30"


def compute_sleep_stage_score(w: dict[str, Any]) -> tuple[Optional[float], dict[str, Any]]:
    """
    透過睡眠分期權重算法計算睡眠品質（0–100）：
      - 總時長 Duration: 30%（目標 7.5–8.5 小時）
      - 深度睡眠 Deep (N3): 25%（目標佔比 15%–23%）
      - REM 快速動眼期: 20%（目標佔比 20%–25%）
      - 清醒時間 Awake: 15%（目標 <5%，越低越好）
      - 淺睡眠 Light (N1/N2): 10%（目標佔比 45%–58%）
      - 若有夜間睡眠壓力 avgSleepStress > 25，微調扣分
    """
    deep_m = ar.num_or_none(w.get("deep_min"))
    rem_m = ar.num_or_none(w.get("rem_min"))
    light_m = ar.num_or_none(w.get("light_min"))
    awake_m = ar.num_or_none(w.get("awake_min")) or 0.0
    tot_m = ar.num_or_none(w.get("total_sleep_min"))

    if tot_m is None and deep_m is not None and rem_m is not None and light_m is not None:
        tot_m = deep_m + rem_m + light_m

    if tot_m is None or tot_m < 60.0 or (deep_m is None and rem_m is None and light_m is None):
        return None, {}

    asleep_m = max(60.0, (deep_m or 0.0) + (rem_m or 0.0) + (light_m or 0.0)) if (deep_m is not None and rem_m is not None and light_m is not None) else tot_m
    in_bed_m = asleep_m + max(0.0, awake_m)

    deep_pct = (deep_m / asleep_m * 100.0) if deep_m is not None else None
    rem_pct = (rem_m / asleep_m * 100.0) if rem_m is not None else None
    light_pct = (light_m / asleep_m * 100.0) if light_m is not None else None
    awake_pct = (awake_m / in_bed_m * 100.0) if in_bed_m > 0 else 0.0

    # 1) 時長分 (30%)：450–510 min (7.5–8.5h) = 100
    hrs = asleep_m / 60.0
    if 7.5 <= hrs <= 8.5:
        s_dur = 100.0
    elif hrs < 7.5:
        if hrs >= 6.5:
            s_dur = 82.0 + (hrs - 6.5) * 18.0
        elif hrs >= 5.0:
            s_dur = 48.0 + (hrs - 5.0) / 1.5 * 34.0
        else:
            s_dur = clamp(10.0 + (hrs - 3.0) * 19.0, 5.0, 48.0)
    else:
        s_dur = clamp(100.0 - (hrs - 8.5) * 8.0, 75.0, 100.0)

    # 2) 深度睡眠 (25%)：15–23% 最佳
    if deep_pct is not None:
        if 15.0 <= deep_pct <= 23.0:
            s_deep = 92.0 + (1.0 - abs(deep_pct - 19.0) / 4.0) * 8.0
        elif deep_pct < 15.0:
            s_deep = clamp(15.0 + (deep_pct / 15.0) * 77.0, 10.0, 92.0)
        else:
            s_deep = clamp(95.0 - (deep_pct - 23.0) * 1.5, 75.0, 95.0)
    else:
        s_deep = 70.0

    # 3) REM (20%)：20–25% 最佳
    if rem_pct is not None:
        if 20.0 <= rem_pct <= 25.0:
            s_rem = 92.0 + (1.0 - abs(rem_pct - 22.5) / 2.5) * 8.0
        elif rem_pct < 20.0:
            s_rem = clamp(15.0 + (rem_pct / 20.0) * 77.0, 10.0, 92.0)
        else:
            s_rem = clamp(94.0 - (rem_pct - 25.0) * 1.8, 72.0, 94.0)
    else:
        s_rem = 70.0

    # 4) 清醒時間 (15%)：<5% 最佳
    if awake_pct <= 4.0:
        s_awake = 100.0
    elif awake_pct <= 8.0:
        s_awake = 100.0 - (awake_pct - 4.0) * 4.5
    elif awake_pct <= 15.0:
        s_awake = 82.0 - (awake_pct - 8.0) * 5.0
    else:
        s_awake = clamp(47.0 - (awake_pct - 15.0) * 2.5, 10.0, 47.0)

    # 5) 淺睡眠 (10%)：45–58% 最佳
    if light_pct is not None:
        if 45.0 <= light_pct <= 58.0:
            s_light = 95.0
        elif light_pct < 45.0:
            s_light = clamp(95.0 - (45.0 - light_pct) * 1.5, 65.0, 95.0)
        else:
            s_light = clamp(95.0 - (light_pct - 58.0) * 2.6, 35.0, 95.0)
    else:
        s_light = 75.0

    raw = 0.30 * s_dur + 0.25 * s_deep + 0.20 * s_rem + 0.15 * s_awake + 0.10 * s_light

    # 夜間睡眠壓力微調
    s_stress = ar.num_or_none(w.get("sleep_stress"))
    if s_stress is not None and s_stress > 25.0:
        raw -= min(18.0, (s_stress - 25.0) * 0.55)

    stage_score = round(clamp(raw, 1.0, 100.0), 1)
    detail = {
        "total_min": round(asleep_m, 1),
        "deep_min": round(deep_m, 1) if deep_m is not None else None,
        "rem_min": round(rem_m, 1) if rem_m is not None else None,
        "light_min": round(light_m, 1) if light_m is not None else None,
        "awake_min": round(awake_m, 1),
        "deep_pct": round(deep_pct, 1) if deep_pct is not None else None,
        "rem_pct": round(rem_pct, 1) if rem_pct is not None else None,
        "light_pct": round(light_pct, 1) if light_pct is not None else None,
        "awake_pct": round(awake_pct, 1),
        "sleep_stress": s_stress,
        "stage_score": stage_score,
    }
    return stage_score, detail


def classify_training_readiness(score: Optional[int]) -> tuple[str, str, str, str, str]:
    if score is None:
        return "Calibrating", "校準中", "#86868B", "Building baseline", "建立基準中"
    for lo, hi, code, zh, col, sub_en, sub_zh in TR_BANDS:
        if lo <= score <= hi:
            return code, zh, col, sub_en, sub_zh
    return "Poor", "急需恢復", "#E53935", "Let your body recover", "讓身體專注休息恢復"


def _build_readiness_commentary(
    band_code: str,
    factors: list[ReadinessFactor],
    recovery_hours: float,
    bottleneck_zh: str,
    bottleneck_en: str,
) -> tuple[str, str]:
    weakest = min(factors, key=lambda f: f.score) if factors else None
    strongest = max(factors, key=lambda f: f.score) if factors else None

    base_zh = {
        "Prime": "身體已達巔峰完備狀態，所有關鍵恢復指標全面就緒。今天非常適合執行關鍵強度課表（間歇、閾值跑）或參加比賽，把握這份高峰狀態！",
        "High": "恢復充分、生理狀態良好，已準備好迎接中高強度挑戰。可放心照計畫進行品質課表、節奏跑或長距離訓練。",
        "Moderate": "整體處於可訓練的中等狀態，進行輕鬆或穩定有氧跑沒有問題；若計畫安排高強度課表，建議先留意偏弱的指標並彈性調整配速。",
        "Low": "身體仍累積明顯疲勞或恢復不足，今天建議放慢節奏，改以短距離 Zone 2 輕鬆跑、活動度訓練或減量為主。",
        "Poor": "身體發出明確的休息訊號，此時硬練只會堆疊疲勞而難以轉化為進步。建議今日安排完全休跑、輕度伸展，並把補眠放在第一位。",
        "Calibrating": "尚在累積個人生理基準，持續配戴手錶記錄睡眠與 HRV 後將提供完整完備度評分。",
    }.get(band_code, "")

    base_en = {
        "Prime": "You are in prime condition with all key recovery metrics aligned. Ideal day for key intervals, threshold sessions, or racing.",
        "High": "Well recovered and ready for demanding training. Proceed with scheduled tempo, speedwork, or long-run quality.",
        "Moderate": "Good to go for steady aerobic training. Check any moderate/low factors before pushing to peak intensity.",
        "Low": "Time to slow down — residual fatigue is elevated. Favor easy Zone 2 running, reduced volume, or active recovery.",
        "Poor": "Prioritize recovery today. Hard training here adds fatigue without productive adaptation; focus on rest, hydration, and sleep.",
        "Calibrating": "Collecting baseline sleep and HRV data for full Training Readiness scoring.",
    }.get(band_code, "")

    if weakest and band_code in ("High", "Moderate", "Low", "Poor") and weakest.score < 70:
        base_zh += f" 目前主要拉低項目為「{weakest.name_zh}（{weakest.tier_zh}）」"
        base_en += f" Main limiter: {weakest.name_en} ({weakest.tier_en})"
        if recovery_hours >= 24:
            base_zh += f"，尚餘約 {recovery_hours:.0f} 小時恢復時間。"
            base_en += f" with ~{recovery_hours:.0f}h recovery remaining."
        else:
            base_zh += "。"
            base_en += "."
    elif strongest and band_code == "Prime":
        base_zh += f" 其中「{strongest.name_zh}」表現最亮眼。"
        base_en += f" Led by strong {strongest.name_en}."

    if bottleneck_zh:
        base_zh += f"（{bottleneck_zh}）"
        base_en += f" ({bottleneck_en})"

    return base_zh, base_en


def compute_training_readiness_series(
    statuses: list[Any],
    recoveries: list[Any],
    meta_map: dict[str, dict[str, Any]],
    wellness_cache: dict[str, dict[str, Any]],
    low_ctl_threshold: float = 15.0,
    prefer_native_sleep: bool = True,
) -> list[TrainingReadinessResult]:
    # V3: 優先信任 Garmin 原生睡眠分數，並支援原生恢復時間讀取＋TE/Z4-Z5 強化備援
    te_by_date: dict[str, tuple[float, float, float]] = {}
    native_rec_by_date: dict[str, float] = {}
    for m in meta_map.values():
        ds = str(m.get("startTimeLocal") or "")[:10]
        if len(ds) != 10:
            continue
        aer, ana = _extract_te_pair(m)
        dur_s = ar.num_or_none(m.get("duration")) or 0.0
        zs = _extract_zone_seconds(m, dur_s)
        z_tot = sum(zs)
        z45 = ((zs[3] + zs[4]) / z_tot) if z_tot > 0 else 0.0
        prev_aer, prev_ana, prev_z45 = te_by_date.get(ds, (0.0, 0.0, 0.0))
        te_by_date[ds] = (max(prev_aer, aer), max(prev_ana, ana), max(prev_z45, z45))
        nr = _extract_native_recovery_hours(m)
        if nr is not None:
            native_rec_by_date[ds] = max(native_rec_by_date.get(ds, 0.0), nr)

    results: list[TrainingReadinessResult] = []
    rem_rec_hours = 0.0
    eff_sleep_history: list[Optional[float]] = []
    stress_history: list[Optional[float]] = []

    for i, (st, rc) in enumerate(zip(statuses, recoveries)):
        ds = rc.date
        w_day = wellness_cache.get(ds, {})

        stage_score, stage_detail = compute_sleep_stage_score(w_day)
        native_sleep = rc.sleep_score
        if prefer_native_sleep and native_sleep is not None:
            eff_sleep = round(clamp(native_sleep), 1)
            sleep_src_zh, sleep_src_en = "Garmin 原生分數", "Garmin Native"
        elif native_sleep is not None and stage_score is not None:
            eff_sleep = round(0.55 * native_sleep + 0.45 * stage_score, 1)
            sleep_src_zh, sleep_src_en = "混合分數", "Blended"
        elif stage_score is not None:
            eff_sleep = stage_score
            sleep_src_zh, sleep_src_en = "分期推算（備援）", "Stage Fallback"
        elif native_sleep is not None:
            eff_sleep = round(clamp(native_sleep), 1)
            sleep_src_zh, sleep_src_en = "Garmin 原生分數", "Garmin Native"
        else:
            eff_sleep = None
            sleep_src_zh, sleep_src_en = "無資料", "No Data"

        if i > 0:
            prev_st = statuses[i - 1]
            p_aer, p_ana, p_z45 = te_by_date.get(prev_st.date, (0.0, 0.0, 0.0))
            added_h = 0.0
            if prev_st.training_load > 0:
                added_h = clamp(
                    2.0 + 0.22 * prev_st.training_load
                    + 4.5 * max(0.0, p_aer - 2.0)
                    + 6.0 * max(0.0, p_ana - 1.5)
                    + 10.0 * p_z45,
                    4.0, 72.0,
                )
            rem_rec_hours = min(96.0, rem_rec_hours + added_h)
            sleep_rate = 1.0
            if eff_sleep is not None:
                sleep_rate = clamp(0.78 + (eff_sleep / 100.0) * 0.38, 0.78, 1.18)
            stress_val_today = ar.num_or_none(w_day.get("avg_stress"))
            stress_rate = 1.0 if stress_val_today is None else clamp(1.12 - stress_val_today * 0.004, 0.80, 1.08)
            rem_rec_hours = max(0.0, rem_rec_hours - 24.0 * sleep_rate * stress_rate)

        rec_h_morning = round(rem_rec_hours, 1)
        cur_aer, cur_ana, cur_z45 = te_by_date.get(ds, (0.0, 0.0, 0.0))
        today_added = 0.0
        if st.training_load > 0:
            today_added = clamp(
                2.0 + 0.22 * st.training_load
                + 4.5 * max(0.0, cur_aer - 2.0)
                + 6.0 * max(0.0, cur_ana - 1.5)
                + 10.0 * cur_z45,
                4.0, 72.0,
            )

        rec_native = ar.num_or_none(w_day.get("recovery_hours_native"))
        if rec_native is None:
            rec_native = native_rec_by_date.get(ds)
        if rec_native is not None:
            rec_h_now = round(clamp(rec_native, 0.0, 96.0), 1)
            rec_src_zh, rec_src_en = "Garmin 原生恢復時間", "Garmin Native"
        else:
            rec_h_now = round(min(96.0, rec_h_morning + today_added * 0.75), 1)
            rec_src_zh, rec_src_en = "模型估算（TRIMP + TE + Z4/Z5）", "Est. (TRIMP + TE + Z4/Z5)"

        if rec_h_now <= 12.0:
            s_rec_time = 100.0 - (rec_h_now / 12.0) * 15.0
            rt_st_zh, rt_st_en = "極佳", "Optimal"
        elif rec_h_now <= 24.0:
            s_rec_time = 85.0 - ((rec_h_now - 12.0) / 12.0) * 20.0
            rt_st_zh, rt_st_en = "良好", "Good"
        elif rec_h_now <= 42.0:
            s_rec_time = 65.0 - ((rec_h_now - 24.0) / 18.0) * 25.0
            rt_st_zh, rt_st_en = "中等", "Moderate"
        elif rec_h_now <= 72.0:
            s_rec_time = 40.0 - ((rec_h_now - 42.0) / 30.0) * 28.0
            rt_st_zh, rt_st_en = "偏長", "High"
        else:
            s_rec_time = clamp(12.0 - (rec_h_now - 72.0) * 0.45, 1.0, 12.0)
            rt_st_zh, rt_st_en = "極長", "Very High"
        s_rec_time = round(clamp(s_rec_time, 1.0, 100.0), 1)

        s_hrv: Optional[float] = None
        hrv_st_zh, hrv_st_en = "建立基準中", "Calibrating"
        hrv_z_night: Optional[float] = None
        if rc.hrv_base_mean is not None and rc.hrv_base_low is not None and rc.hrv_base_high is not None:
            hrv_sd = max(3.0, (rc.hrv_base_high - rc.hrv_base_low) / 2.0)
            z_7d = ((rc.hrv_7d - rc.hrv_base_mean) / hrv_sd) if rc.hrv_7d is not None else None
            hrv_z_night = ((rc.hrv_daily - rc.hrv_base_mean) / hrv_sd) if rc.hrv_daily is not None else None
            if z_7d is not None and hrv_z_night is not None:
                z_eff = 0.65 * z_7d + 0.35 * hrv_z_night
            else:
                z_eff = z_7d if z_7d is not None else hrv_z_night
            if z_eff is not None:
                if -0.75 <= z_eff <= 1.6:
                    s_hrv = round(clamp(88.0 + z_eff * 8.0, 80.0, 100.0), 1)
                    hrv_st_zh, hrv_st_en = "平衡", "Balanced"
                elif -1.5 < z_eff < -0.75:
                    s_hrv = round(clamp(80.0 + (z_eff + 0.75) * 44.0, 45.0, 79.0), 1)
                    hrv_st_zh, hrv_st_en = "不平衡偏低", "Unbalanced"
                elif z_eff <= -1.5:
                    s_hrv = round(clamp(44.0 + (z_eff + 1.5) * 22.0, 8.0, 44.0), 1)
                    hrv_st_zh, hrv_st_en = "偏低", "Low"
                else:
                    s_hrv = round(clamp(76.0 - (z_eff - 1.6) * 10.0, 58.0, 76.0), 1)
                    hrv_st_zh, hrv_st_en = "不平衡偏高", "Unbalanced High"

        s_acute: Optional[float] = None
        ac_st_zh, ac_st_en = "最佳區間", "Optimal"
        if st.acwr is not None:
            acwr = st.acwr
            if 0.80 <= acwr <= 1.25:
                s_acute = round(100.0 - abs(acwr - 1.02) * 45.0, 1)
                ac_st_zh, ac_st_en = "最佳區間", "Optimal"
            elif acwr < 0.80:
                s_acute = round(clamp(82.0 + (acwr / 0.80) * 10.0, 76.0, 92.0), 1)
                ac_st_zh, ac_st_en = "偏低（新鮮）", "Low (Fresh)"
            elif acwr <= 1.50:
                raw_ac = 85.0 - ((acwr - 1.25) / 0.25) * 37.0
                if st.ctl < low_ctl_threshold:
                    trust = clamp(st.ctl / low_ctl_threshold, 0.30, 1.0)
                    raw_ac = 82.0 - (82.0 - raw_ac) * trust
                s_acute = round(clamp(raw_ac, 48.0, 85.0), 1)
                ac_st_zh, ac_st_en = "偏高", "High"
            else:
                raw_ac = 48.0 - (acwr - 1.50) * 55.0
                if st.ctl < low_ctl_threshold:
                    trust = clamp(st.ctl / low_ctl_threshold, 0.30, 1.0)
                    raw_ac = 78.0 - (78.0 - raw_ac) * trust
                    ac_st_zh, ac_st_en = "初期偏高", "Building High"
                else:
                    ac_st_zh, ac_st_en = "過高", "Very High"
                s_acute = round(clamp(raw_ac, 12.0, 78.0), 1)

        eff_sleep_history.append(eff_sleep)
        s_sleep_hist: Optional[float] = None
        recent_3s = [v for v in eff_sleep_history[-3:] if v is not None]
        if recent_3s:
            w3 = [0.20, 0.30, 0.50][-len(recent_3s):]
            s_sleep_hist = round(sum(v * w for v, w in zip(recent_3s, w3)) / sum(w3), 1)

        avg_stress_raw = ar.num_or_none(w_day.get("avg_stress"))
        day_stress_score: Optional[float] = None
        stress_source_zh = "Garmin 壓力"
        stress_source_en = "Garmin Stress"
        if avg_stress_raw is not None:
            if avg_stress_raw <= 25.0:
                day_stress_score = 96.0
            elif avg_stress_raw <= 40.0:
                day_stress_score = 96.0 - (avg_stress_raw - 25.0) * 1.4
            elif avg_stress_raw <= 60.0:
                day_stress_score = 75.0 - (avg_stress_raw - 40.0) * 1.6
            else:
                day_stress_score = clamp(43.0 - (avg_stress_raw - 60.0) * 0.9, 10.0, 43.0)
        elif rc.rhr_daily is not None and rc.rhr_base_mean is not None:
            delta_rhr = rc.rhr_daily - rc.rhr_base_mean
            day_stress_score = clamp(85.0 - delta_rhr * 9.5, 18.0, 98.0)
            stress_source_zh = "RHR 生理壓力代理"
            stress_source_en = "RHR Stress Proxy"

        stress_history.append(day_stress_score)
        recent_3st = [v for v in stress_history[-3:] if v is not None]
        s_stress_hist = round(sum(recent_3st) / len(recent_3st), 1) if recent_3st else None

        raw_items: list[tuple[str, float, float]] = []
        if eff_sleep is not None:
            raw_items.append(("sleep", eff_sleep, 0.28))
        raw_items.append(("recovery_time", s_rec_time, 0.22))
        if s_hrv is not None:
            raw_items.append(("hrv_status", s_hrv, 0.20))
        if s_acute is not None:
            raw_items.append(("acute_load", s_acute, 0.14))
        if s_sleep_hist is not None:
            raw_items.append(("sleep_history", s_sleep_hist, 0.08))
        if s_stress_hist is not None:
            raw_items.append(("stress_history", s_stress_hist, 0.08))

        tot_w = sum(w for _, _, w in raw_items)
        norm_w = {k: round(w / tot_w * 100.0, 1) for k, _, w in raw_items} if tot_w > 0 else {}

        factors: list[ReadinessFactor] = []
        if eff_sleep is not None:
            tz, te, col = _rate_hml(eff_sleep)
            if stage_detail:
                tot_h = stage_detail["total_min"] / 60.0
                val_zh = f"{eff_sleep:.0f} 分 · {tot_h:.1f}h"
                val_en = f"{eff_sleep:.0f} · {tot_h:.1f}h"
                det_zh = (
                    f"深睡 {(stage_detail.get('deep_pct') or 0):.0f}% ({(stage_detail.get('deep_min') or 0):.0f}m) · "
                    f"REM {(stage_detail.get('rem_pct') or 0):.0f}% ({(stage_detail.get('rem_min') or 0):.0f}m) · "
                    f"淺睡 {(stage_detail.get('light_pct') or 0):.0f}% · 清醒 {(stage_detail.get('awake_min') or 0):.0f}m · "
                    f"來源：{sleep_src_zh}"
                )
                det_en = (
                    f"Deep {(stage_detail.get('deep_pct') or 0):.0f}% · REM {(stage_detail.get('rem_pct') or 0):.0f}% · "
                    f"Light {(stage_detail.get('light_pct') or 0):.0f}% · Awake {(stage_detail.get('awake_min') or 0):.0f}m · "
                    f"{sleep_src_en}"
                )
            else:
                val_zh = f"{eff_sleep:.0f} 分"
                val_en = f"{eff_sleep:.0f} pts"
                det_zh = f"來源：{sleep_src_zh}（尚未快取睡眠分期細項）"
                det_en = f"Source: {sleep_src_en} (stage details not cached yet)"
            factors.append(ReadinessFactor(
                key="sleep", name_zh="昨晚睡眠", name_en="Sleep Score",
                score=eff_sleep, weight_pct=norm_w.get("sleep", 0.0),
                tier_zh=tz, tier_en=te,
                status_zh="優質" if eff_sleep >= 80 else ("良好" if eff_sleep >= 65 else ("普通" if eff_sleep >= 45 else "不足")),
                status_en="Excellent" if eff_sleep >= 80 else ("Good" if eff_sleep >= 65 else ("Fair" if eff_sleep >= 45 else "Poor")),
                color=col, value_zh=val_zh, value_en=val_en, detail_zh=det_zh, detail_en=det_en,
            ))

        tz, te, col = _rate_hml(s_rec_time)
        rec_det_zh = f"晨間剩餘 {rec_h_morning:.0f}h · 來源：{rec_src_zh}"
        rec_det_en = f"Morning {rec_h_morning:.0f}h · Source: {rec_src_en}"
        factors.append(ReadinessFactor(
            key="recovery_time", name_zh="恢復時間", name_en="Recovery Time",
            score=s_rec_time, weight_pct=norm_w.get("recovery_time", 0.0),
            tier_zh=tz, tier_en=te, status_zh=rt_st_zh, status_en=rt_st_en, color=col,
            value_zh=f"剩餘 {rec_h_now:.0f} 小時", value_en=f"{rec_h_now:.0f}h left",
            detail_zh=rec_det_zh, detail_en=rec_det_en,
        ))

        if s_hrv is not None:
            tz, te, col = _rate_hml(s_hrv)
            hrv_disp = rc.hrv_7d if rc.hrv_7d is not None else rc.hrv_daily
            last_zh = f" · 昨晚 {rc.hrv_daily:.0f} ms" if rc.hrv_daily is not None else ""
            last_en = f" · Last {rc.hrv_daily:.0f} ms" if rc.hrv_daily is not None else ""
            factors.append(ReadinessFactor(
                key="hrv_status", name_zh="HRV 狀態", name_en="HRV Status",
                score=s_hrv, weight_pct=norm_w.get("hrv_status", 0.0),
                tier_zh=tz, tier_en=te, status_zh=hrv_st_zh, status_en=hrv_st_en, color=col,
                value_zh=f"7日均 {hrv_disp:.0f} ms", value_en=f"7d {hrv_disp:.0f} ms",
                detail_zh=f"個人基準 {rc.hrv_base_low:.0f}–{rc.hrv_base_high:.0f} ms{last_zh}",
                detail_en=f"Baseline {rc.hrv_base_low:.0f}–{rc.hrv_base_high:.0f} ms{last_en}",
            ))

        if s_acute is not None:
            tz, te, col = _rate_hml(s_acute)
            factors.append(ReadinessFactor(
                key="acute_load", name_zh="急性負荷", name_en="Acute Load",
                score=s_acute, weight_pct=norm_w.get("acute_load", 0.0),
                tier_zh=tz, tier_en=te, status_zh=ac_st_zh, status_en=ac_st_en, color=col,
                value_zh=f"ATL {st.atl:.1f} · ACWR {st.acwr:.2f}",
                value_en=f"ATL {st.atl:.1f} · ACWR {st.acwr:.2f}",
                detail_zh=f"慢性負荷 CTL {st.ctl:.1f} · 最佳 ACWR 區間 0.80–1.25",
                detail_en=f"Chronic CTL {st.ctl:.1f} · Optimal ACWR 0.80–1.25",
            ))

        if s_sleep_hist is not None:
            tz, te, col = _rate_hml(s_sleep_hist)
            factors.append(ReadinessFactor(
                key="sleep_history", name_zh="睡眠歷史 (3晚)", name_en="Sleep History (3d)",
                score=s_sleep_hist, weight_pct=norm_w.get("sleep_history", 0.0),
                tier_zh=tz, tier_en=te,
                status_zh="充足" if s_sleep_hist >= 75 else ("普通" if s_sleep_hist >= 55 else "睡眠債"),
                status_en="Good" if s_sleep_hist >= 75 else ("Fair" if s_sleep_hist >= 55 else "Sleep Debt"),
                color=col,
                value_zh=f"3 晚加權 {s_sleep_hist:.0f} 分", value_en=f"3-night avg {s_sleep_hist:.0f}",
                detail_zh="追蹤連續 3 晚睡眠累積品質與睡眠債",
                detail_en="Tracks 3-night cumulative sleep recovery & debt",
            ))

        if s_stress_hist is not None:
            tz, te, col = _rate_hml(s_stress_hist)
            st_val_zh = f"均壓 {avg_stress_raw:.0f}" if avg_stress_raw is not None else f"RHR {rc.rhr_daily:.0f} bpm"
            st_val_en = f"Avg {avg_stress_raw:.0f}" if avg_stress_raw is not None else f"RHR {rc.rhr_daily:.0f} bpm"
            factors.append(ReadinessFactor(
                key="stress_history", name_zh="壓力歷史 (3天)", name_en="Stress History (3d)",
                score=s_stress_hist, weight_pct=norm_w.get("stress_history", 0.0),
                tier_zh=tz, tier_en=te,
                status_zh="放鬆" if s_stress_hist >= 75 else ("中等" if s_stress_hist >= 50 else "偏高"),
                status_en="Low Stress" if s_stress_hist >= 75 else ("Moderate" if s_stress_hist >= 50 else "Elevated"),
                color=col,
                value_zh=st_val_zh, value_en=st_val_en,
                detail_zh=f"來源：{stress_source_zh}（近 3 天平均）",
                detail_en=f"Source: {stress_source_en} (3-day avg)",
            ))

        if tot_w < 0.42:
            raw_score: Optional[float] = None
            final_int: Optional[int] = None
            bn_zh = bn_en = ""
        else:
            raw_score = round(sum(s * w for _, s, w in raw_items) / tot_w, 1)
            capped = raw_score
            bn_reasons_zh: list[str] = []
            bn_reasons_en: list[str] = []

            if eff_sleep is not None and eff_sleep < 45.0:
                capped = min(capped, 54.0)
                bn_reasons_zh.append("昨晚睡眠嚴重不足已限制上限")
                bn_reasons_en.append("capped by poor sleep")
            if hrv_z_night is not None and hrv_z_night <= -2.0:
                capped = min(capped, 48.0)
                bn_reasons_zh.append("昨晚 HRV 顯著低於基準")
                bn_reasons_en.append("capped by suppressed overnight HRV")
            if rec_h_now >= 54.0:
                capped = min(capped, 45.0)
                bn_reasons_zh.append(f"剩餘恢復時間達 {rec_h_now:.0f}h")
                bn_reasons_en.append(f"{rec_h_now:.0f}h recovery remaining")
            if rc.illness_alert:
                capped = min(capped, 24.0)
                bn_reasons_zh.append("連續生理警示，強制降級至 Poor")
                bn_reasons_en.append("consecutive physiological alert")

            final_int = int(round(clamp(capped, 1.0, 100.0)))
            bn_zh = "；".join(bn_reasons_zh)
            bn_en = "; ".join(bn_reasons_en)

        b_code, b_zh, b_col, b_sub_en, b_sub_zh = classify_training_readiness(final_int)
        c_zh, c_en = _build_readiness_commentary(b_code, factors, rec_h_now, bn_zh, bn_en)

        results.append(TrainingReadinessResult(
            date=ds,
            score=final_int,
            raw_score=raw_score,
            band_code=b_code,
            band_zh=b_zh,
            band_sub_en=b_sub_en,
            band_sub_zh=b_sub_zh,
            color=b_col,
            recovery_hours=rec_h_now,
            sleep_effective_score=eff_sleep,
            sleep_stage_score=stage_score,
            sleep_stages=stage_detail,
            factors=factors,
            commentary_zh=c_zh,
            commentary_en=c_en,
            bottleneck_note_zh=bn_zh,
            bottleneck_note_en=bn_en,
        ))

    return results


def render_training_readiness_gauge_svg(tr: TrainingReadinessResult) -> str:
    cx, cy, r = 140.0, 126.0, 94.0
    # 5 色分段對齊 Garmin 原生 Training Readiness
    segments = [
        (150.0, 195.5, "#E53935"),  # Poor 1-24
        (198.5, 244.0, "#FB8C00"),  # Low 25-49
        (247.0, 292.5, "#43A047"),  # Moderate 50-74
        (295.5, 341.0, "#1E88E5"),  # High 75-94
        (344.0, 390.0, "#8E24AA"),  # Prime 95-100
    ]
    paths = "".join(
        f'<path d="{_arc_path(cx, cy, r, a0, a1)}" fill="none" stroke="{col}" stroke-width="15" stroke-linecap="butt"/>'
        for a0, a1, col in segments
    )

    marker = ""
    if tr.score is not None:
        s = float(tr.score)
        if s < 25:
            idx, f = 0, clamp((s - 1.0) / 24.0, 0.02, 0.98)
        elif s < 50:
            idx, f = 1, clamp((s - 25.0) / 25.0, 0.02, 0.98)
        elif s < 75:
            idx, f = 2, clamp((s - 50.0) / 25.0, 0.02, 0.98)
        elif s < 95:
            idx, f = 3, clamp((s - 75.0) / 20.0, 0.02, 0.98)
        else:
            idx, f = 4, clamp((s - 95.0) / 5.0, 0.05, 0.98)
        a0, a1, _ = segments[idx]
        ang = math.radians(a0 + f * (a1 - a0))
        mx, my = cx + r * math.cos(ang), cy + r * math.sin(ang)
        ix, iy = cx + (r - 16.0) * math.cos(ang), cy + (r - 16.0) * math.sin(ang)
        marker = (
            f'<line x1="{ix:.2f}" y1="{iy:.2f}" x2="{mx:.2f}" y2="{my:.2f}" stroke="#1D1D1F" stroke-width="3.2" stroke-linecap="round"/>'
            f'<circle cx="{mx:.2f}" cy="{my:.2f}" r="8.5" fill="#FFFFFF" stroke="#1D1D1F" stroke-width="3.2"/>'
            f'<circle cx="{mx:.2f}" cy="{my:.2f}" r="3.6" fill="{tr.color}"/>'
        )

    val_str = str(tr.score) if tr.score is not None else "--"
    return f"""
<svg viewBox="0 0 280 212" class="garmin-gauge" role="img" aria-label="Training Readiness Gauge">
  {paths}
  {marker}
  <text x="{cx}" y="{cy - 24}" text-anchor="middle" font-size="11" font-weight="600" letter-spacing="0.06em" fill="#86868B" data-zh="訓練完備度 READINESS" data-en="TRAINING READINESS">訓練完備度 READINESS</text>
  <text x="{cx}" y="{cy + 14}" text-anchor="middle" font-size="38" font-weight="700" fill="#1D1D1F" style="font-variant-numeric:tabular-nums">{val_str}</text>
  <rect x="{cx - 50}" y="{cy + 26}" width="100" height="24" rx="12" fill="{tr.color}"/>
  <text x="{cx}" y="{cy + 42}" text-anchor="middle" font-size="12.5" font-weight="600" fill="#FFFFFF" data-zh="{_esc(tr.band_zh)}" data-en="{_esc(tr.band_code)}">{_esc(tr.band_zh)}</text>
  <text x="{cx}" y="{cy + 69}" text-anchor="middle" font-size="12" fill="#6E6E73" data-zh="{_esc(tr.band_sub_zh)}" data-en="{_esc(tr.band_sub_en)}">{_esc(tr.band_sub_zh)}</text>
  <text x="48" y="190" text-anchor="middle" font-size="11" fill="#AEAEB2">1</text>
  <text x="232" y="190" text-anchor="middle" font-size="11" fill="#AEAEB2">100</text>
</svg>
"""


# ---------------------------------------------------------------------------
# 2. Garmin Running Tolerance（跑步耐受度，純生物力學＋跑量歷史，不用 VO2 Max）
# ---------------------------------------------------------------------------

def _load_impact_cache() -> dict[str, dict[str, Any]]:
    if not IMPACT_CACHE_PATH.exists():
        return {}
    try:
        raw = json.loads(IMPACT_CACHE_PATH.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_impact_cache(cache: dict[str, dict[str, Any]]) -> None:
    ar.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    IMPACT_CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")


def compute_run_impact_from_fit(
    aid: str,
    meta: dict[str, Any],
    fit_path: Optional[Path],
    base_easy_speed_ms: float,
    cache: dict[str, dict[str, Any]],
    weight_kg: float = 65.0,
    height_cm: float = 170.0,
) -> dict[str, Any]:
    # V3: 納入 GCT、步幅/身高比、相對體重功率 (W/kg)、體重負荷指數、無氧 TE / Z5
    w_kg = weight_kg if weight_kg > 25.0 else 65.0
    h_m = (height_cm / 100.0) if 120.0 <= height_cm <= 230.0 else 1.70
    cache_key = f"{aid}_v3_{base_easy_speed_ms:.2f}_{w_kg:.1f}_{h_m:.2f}"
    if cache_key in cache:
        return cache[cache_key]

    ds = str(meta.get("startTimeLocal") or "")[:10]
    name = str(meta.get("activityName") or "Run")
    dist_km_meta = (ar.num_or_none(meta.get("distance")) or 0.0) / 1000.0
    dur_s_meta = ar.num_or_none(meta.get("duration")) or 0.0
    aer_te, ana_te = _extract_te_pair(meta)
    zs = _extract_zone_seconds(meta, dur_s_meta)
    z_tot = sum(zs)
    z45_ratio = ((zs[3] + zs[4]) / z_tot) if z_tot > 0 else 0.0
    z5_ratio = (zs[4] / z_tot) if z_tot > 0 else 0.0
    m_te_ana = 1.0 + clamp(max(0.0, ana_te - 2.0) * 0.03 + z5_ratio * 0.15, 0.0, 0.10)

    if fit_path is not None and fit_path.exists():
        try:
            parsed = ar.parse_fit_file(fit_path)
            raw_recs = parsed["records"]
        except Exception:
            raw_recs = []
    else:
        raw_recs = []

    gct_vals: list[float] = []
    stride_vals: list[float] = []
    pwr_vals: list[float] = []

    if len(raw_recs) >= 20:
        cad_mult = 2.0 if ar.normalize_cadence_series(raw_recs) else 1.0
        vo_scale = ar.normalize_vo_scale([r["vo"] for r in raw_recs if r["vo"] is not None])
        stride_scale = ar.normalize_stride_scale([r["stride"] for r in raw_recs if r["stride"] is not None])

        alts_raw = [r["alt"] for r in raw_recs]
        has_alt = sum(1 for a in alts_raw if a is not None) > len(raw_recs) * 0.5
        if has_alt:
            filled_alts: list[float] = []
            last_a = next((float(a) for a in alts_raw if a is not None), 0.0)
            for a in alts_raw:
                if a is not None:
                    last_a = float(a)
                filled_alts.append(last_a)
            alt_sm = ar.smooth_series(filled_alts, window=11)
        else:
            alt_sm = []

        actual_m = 0.0
        impact_m = 0.0
        walk_m = 0.0
        downhill_m = 0.0
        prev_dist = None
        prev_ts = None
        dists: list[float] = []

        cum_d = 0.0
        for r in raw_recs:
            if r["dist"] is not None:
                cum_d = r["dist"]
            dists.append(cum_d)

        for idx, r in enumerate(raw_recs):
            ts = r["ts"]
            dt = 1.0
            if isinstance(ts, datetime) and isinstance(prev_ts, datetime):
                diff = (ts - prev_ts).total_seconds()
                if 0 < diff <= 10:
                    dt = diff
            prev_ts = ts

            spd = r["speed"]
            if r["dist"] is not None and prev_dist is not None:
                dd = max(0.0, r["dist"] - prev_dist)
            elif spd is not None and spd > 0.3:
                dd = spd * dt
            else:
                dd = 0.0
            if r["dist"] is not None:
                prev_dist = r["dist"]

            if dd <= 0.0 or dd > 45.0 or spd is None or spd < 0.4:
                continue

            actual_m += dd

            if spd < 1.8:
                impact_m += dd * 0.50
                walk_m += dd
                continue

            m_spd = clamp(1.0 + 0.42 * ((spd - base_easy_speed_ms) / max(1.8, base_easy_speed_ms)), 0.80, 1.50)

            raw_pwr = r.get("power")
            has_pwr_pt = (raw_pwr is not None and 50.0 <= float(raw_pwr) <= 900.0)

            m_grade = 1.0
            if has_alt and idx >= 5:
                k = max(0, idx - 12)
                span_d = dists[idx] - dists[k]
                if span_d >= 20.0:
                    g = clamp((alt_sm[idx] - alt_sm[k]) / span_d, -0.20, 0.20)
                    if g < -0.015:
                        m_grade = clamp(1.0 + 16.0 * (abs(g) ** 1.15) * max(0.85, m_spd), 1.0, 2.80)
                        downhill_m += dd
                    elif g > 0.015:
                        # 已有跑步功率時減輕上坡係數，避免重複計算
                        up_slope = 1.1 if has_pwr_pt else 2.2
                        m_grade = clamp(1.0 + up_slope * g, 1.0, 1.35)

            m_dyn = 1.0
            cad_spm: Optional[float] = None
            if r["cad"] is not None and r["cad"] > 30:
                cad_spm = r["cad"] * cad_mult
                if cad_spm < 165.0:
                    m_dyn += clamp((165.0 - cad_spm) * 0.004, 0.0, 0.08)
                elif cad_spm >= 178.0:
                    m_dyn -= clamp((cad_spm - 178.0) * 0.003, 0.0, 0.06)

            if r["vo"] is not None:
                vo_cm = (r["vo"] * vo_scale) / 10.0
                if vo_cm > 10.0:
                    m_dyn += clamp((vo_cm - 10.0) * 0.025, 0.0, 0.06)
                elif 5.0 <= vo_cm < 7.5:
                    m_dyn -= 0.03

            # GCT（觸地時間 ms）
            raw_gct = r.get("gct")
            if raw_gct is not None and 120.0 <= float(raw_gct) <= 450.0:
                gct_ms = float(raw_gct)
                gct_vals.append(gct_ms)
                if gct_ms > 255.0:
                    m_dyn += clamp((gct_ms - 255.0) * 0.002, 0.0, 0.10)
                elif gct_ms < 225.0 and spd <= base_easy_speed_ms * 1.15:
                    m_dyn -= clamp((225.0 - gct_ms) * 0.001, 0.0, 0.04)

            # Stride（步幅 / 身高比：慢速大步幅視為跨步制動）
            raw_stride = r.get("stride")
            if raw_stride is not None:
                stride_m = float(raw_stride) * stride_scale
                if 0.45 <= stride_m <= 2.30:
                    stride_vals.append(stride_m)
                    stride_rel = stride_m / h_m
                    is_slow_overstride = (spd < 3.4) and (cad_spm is None or cad_spm < 170.0)
                    if is_slow_overstride and stride_rel > 0.66:
                        m_dyn += clamp((stride_rel - 0.66) * 0.45, 0.0, 0.08)

            # Running Power（相對體重 W/kg）
            if has_pwr_pt:
                pwr_w = float(raw_pwr)
                pwr_vals.append(pwr_w)
                w_per_kg = pwr_w / w_kg
                exp_w_per_kg = 1.15 * spd
                pwr_ratio = w_per_kg / max(1.0, exp_w_per_kg)
                m_dyn += clamp((pwr_ratio - 1.0) * 0.25, -0.06, 0.16)

            m_dyn = clamp(m_dyn, 0.85, 1.35)
            impact_m += dd * m_spd * m_grade * m_dyn * m_te_ana

        actual_km = round(actual_m / 1000.0, 2) if actual_m > 100 else round(dist_km_meta, 2)
        impact_km = round(impact_m / 1000.0, 2) if actual_m > 100 else round(dist_km_meta, 2)
        ratio = round(impact_km / actual_km, 2) if actual_km > 0.1 else 1.0
        avg_gct = round(sum(gct_vals) / len(gct_vals), 1) if gct_vals else None
        avg_stride = round(sum(stride_vals) / len(stride_vals), 2) if stride_vals else None
        avg_pwr = round(sum(pwr_vals) / len(pwr_vals), 0) if pwr_vals else None
        avg_wkg = round(avg_pwr / w_kg, 2) if avg_pwr is not None else None
        res = {
            "activity_id": aid, "date": ds, "name": name,
            "actual_km": actual_km, "impact_km": impact_km, "impact_factor": ratio,
            "mass_load_index": round(impact_km * (w_kg / 70.0), 2),
            "walk_km": round(walk_m / 1000.0, 2), "downhill_km": round(downhill_m / 1000.0, 2),
            "avg_gct_ms": avg_gct, "avg_stride_m": avg_stride,
            "avg_power_w": avg_pwr, "avg_w_per_kg": avg_wkg,
            "aer_te": round(aer_te, 1), "ana_te": round(ana_te, 1),
            "z45_pct": round(z45_ratio * 100.0, 1),
            "source": "fit_v3",
        }
    else:
        avg_spd = (dist_km_meta * 1000.0 / dur_s_meta) if (dist_km_meta > 0 and dur_s_meta > 0) else base_easy_speed_ms
        elev_loss = ar.num_or_none(meta.get("elevationLoss")) or ar.num_or_none(meta.get("elevationGain")) or 0.0
        m_spd = clamp(1.0 + 0.42 * ((avg_spd - base_easy_speed_ms) / max(1.8, base_easy_speed_ms)), 0.80, 1.45)
        hill_extra = clamp((elev_loss / max(1.0, dist_km_meta * 1000.0)) * 5.5, 0.0, 0.45) if dist_km_meta > 0 else 0.0
        factor = round(m_spd * (1.0 + hill_extra) * m_te_ana, 2)
        imp_km = round(dist_km_meta * factor, 2)
        res = {
            "activity_id": aid, "date": ds, "name": name,
            "actual_km": round(dist_km_meta, 2), "impact_km": imp_km, "impact_factor": factor,
            "mass_load_index": round(imp_km * (w_kg / 70.0), 2),
            "walk_km": 0.0, "downhill_km": 0.0,
            "avg_gct_ms": None, "avg_stride_m": None,
            "avg_power_w": None, "avg_w_per_kg": None,
            "aer_te": round(aer_te, 1), "ana_te": round(ana_te, 1),
            "z45_pct": round(z45_ratio * 100.0, 1),
            "source": "meta_v3",
        }

    cache[cache_key] = res
    return res


def compute_running_tolerance(
    ref_date_str: str,
    meta_map: dict[str, dict[str, Any]],
    main_runs: list[ar.RunAnalysis],
    readiness_today: Optional[TrainingReadinessResult] = None,
    weight_kg: float = 65.0,
    height_cm: float = 170.0,
) -> dict[str, Any]:
    """
    Garmin 原生風格 Running Tolerance（完全不用 VO2 Max）：
    - 彙整本週（週一至今日）所有跑步 .FIT 計算實際跑量與生物力學衝擊負荷
    - 以過去 4–12 週真實跑步歷史計算慢性週基準與每週衝擊上限（ACWR <= 1.25 且週增幅 <= 15%）
    - 給出每週建議跑量區間、超載／偏低警示、以及今日單次建議跑量
    """
    ref_d = date.fromisoformat(ref_date_str)
    week_start = ref_d - timedelta(days=ref_d.weekday())  # 週一作為訓練週起點
    week_end = week_start + timedelta(days=6)
    days_elapsed = (ref_d - week_start).days + 1
    cutoff_84d = ref_d - timedelta(days=83)

    # 由跑者自身輕鬆／恢復跑求個人基線速度（不用 VO2 Max）
    easy_spds = [r.avg_speed_ms for r in main_runs if r.workout_type in ("easy", "recovery") and r.avg_speed_ms > 1.8]
    if easy_spds:
        base_easy_speed_ms = sum(easy_spds) / len(easy_spds)
    else:
        all_spds = [r.avg_speed_ms for r in main_runs if r.avg_speed_ms > 1.8]
        base_easy_speed_ms = (sum(all_spds) / len(all_spds) * 0.92) if all_spds else 2.75

    impact_cache = _load_impact_cache()
    run_impacts: list[dict[str, Any]] = []

    for aid, meta in meta_map.items():
        if not ar.is_running_activity(meta):
            continue
        ds = str(meta.get("startTimeLocal") or "")[:10]
        if len(ds) != 10:
            continue
        try:
            d = date.fromisoformat(ds)
        except ValueError:
            continue
        if not (cutoff_84d <= d <= ref_d):
            continue
        fit_path = ar.CACHE_DIR / f"{aid}.zip"
        info = compute_run_impact_from_fit(
            aid=str(aid), meta=meta, fit_path=fit_path if fit_path.exists() else None,
            base_easy_speed_ms=base_easy_speed_ms, cache=impact_cache,
            weight_kg=weight_kg, height_cm=height_cm,
        )
        if info["actual_km"] > 0.05:
            run_impacts.append(info)

    _save_impact_cache(impact_cache)
    run_impacts.sort(key=lambda x: x["date"])

    # 本週（週一至今日）跑步彙整
    this_week_runs = [r for r in run_impacts if week_start <= date.fromisoformat(r["date"]) <= ref_d]
    weekly_actual_km = round(sum(r["actual_km"] for r in this_week_runs), 2)
    weekly_impact_km = round(sum(r["impact_km"] for r in this_week_runs), 2)
    avg_impact_factor = round(weekly_impact_km / weekly_actual_km, 2) if weekly_actual_km > 0.2 else 1.05

    # 計算過去 12 個完整訓練週（不含本週）的歷史週衝擊與實際跑量
    weekly_history: list[dict[str, Any]] = []
    for w_ago in range(8, 0, -1):
        ws = week_start - timedelta(days=7 * w_ago)
        we = ws + timedelta(days=6)
        w_runs = [r for r in run_impacts if ws <= date.fromisoformat(r["date"]) <= we]
        weekly_history.append({
            "week_start": ws.isoformat(),
            "week_label": ws.strftime("%m/%d"),
            "actual_km": round(sum(r["actual_km"] for r in w_runs), 2),
            "impact_km": round(sum(r["impact_km"] for r in w_runs), 2),
            "run_count": len(w_runs),
        })

    # 短期衝擊負荷（Acute Impact Load：過去 14 天指數衰減殘留和，標準化為 7 天等效衝擊）
    # 剛跑完的當日權重最高，隨天數以半衰期 ~4.5 天衰減
    decay_tau = 6.5
    acute_impact_raw = 0.0
    for r in run_impacts:
        age_days = (ref_d - date.fromisoformat(r["date"])).days
        if 0 <= age_days <= 14:
            acute_impact_raw += r["impact_km"] * math.exp(-age_days / decay_tau)
    # 係數 1.18 使連續均勻跑 7 天時，Acute Impact 貼近 Weekly Impact
    acute_impact_km = round(acute_impact_raw * 1.18, 1)

    # 慢性週衝擊基準（純跑量歷史，不用 VO2 Max）
    past_4w = [w["impact_km"] for w in weekly_history[-4:]]
    past_8w = [w["impact_km"] for w in weekly_history]
    past_4w_actual = [w["actual_km"] for w in weekly_history[-4:]]

    # 加權最近 4 週（越近權重越高：10%, 20%, 30%, 40%）
    w4_weights = [0.10, 0.20, 0.30, 0.40]
    chronic_4w = sum(v * w for v, w in zip(past_4w, w4_weights)) if len(past_4w) == 4 else (sum(past_4w) / max(1, len(past_4w)))
    chronic_8w = sum(past_8w) / max(1, len(past_8w))
    peak_8w = max(past_8w) if past_8w else 0.0
    active_weeks = sum(1 for v in past_8w if v >= 3.0)

    # 結合短期 4 週習慣與長期 8 週底盤，避免單一休養週讓上限驟降
    chronic_impact = max(chronic_4w, 0.72 * chronic_8w + 0.28 * chronic_4w, 0.55 * peak_8w)
    if chronic_impact < 6.0 and weekly_impact_km > 0:
        chronic_impact = max(chronic_impact, weekly_impact_km * 0.9)
    chronic_impact = round(chronic_impact, 1)

    chronic_actual_4w = round(sum(v * w for v, w in zip(past_4w_actual, w4_weights)), 1) if len(past_4w_actual) == 4 else 0.0

    # 每週衝擊負荷上限（Weekly Tolerance Cap）：ACWR <= 1.25 且週增幅 <= 15%（低量期保底 +5 km，最低 12 km）
    if chronic_impact < 8.0:
        tolerance_max_impact = 14.0
    else:
        cap_by_acwr = chronic_impact * 1.25
        cap_by_15pct = chronic_impact + max(5.0, chronic_impact * 0.15)
        tolerance_max_impact = round(max(12.0, min(cap_by_acwr, cap_by_15pct)), 1)

    # 換算成平地輕鬆跑建議實際跑量區間
    typ_factor = clamp(
        (sum(r["impact_km"] for r in run_impacts[-12:]) / max(0.5, sum(r["actual_km"] for r in run_impacts[-12:])))
        if run_impacts else 1.05,
        0.90, 1.35,
    )
    rec_weekly_low_km = round(max(8.0, (chronic_impact * 0.85) / typ_factor), 1)
    rec_weekly_high_km = round(max(rec_weekly_low_km + 3.0, (chronic_impact * 1.12) / typ_factor), 1)
    max_weekly_actual_km = round(tolerance_max_impact / typ_factor, 1)

    # 狀態判定與警示（超過上限 / 接近上限 / 最佳 / 偏低）
    util_pct = round(max(weekly_impact_km, acute_impact_km) / max(1.0, tolerance_max_impact) * 100.0, 1)
    remaining_impact = round(max(0.0, tolerance_max_impact - max(acute_impact_km, weekly_impact_km)), 1)
    remaining_easy_km = round(remaining_impact / 0.95, 1)

    if acute_impact_km > tolerance_max_impact or weekly_impact_km > tolerance_max_impact:
        status_code = "Over"
        status_zh, status_en, status_col = "超過耐受上限", "Over Tolerance", "#E53935"
        alert_zh = (
            f"警示：短期／本週衝擊負荷（{max(acute_impact_km, weekly_impact_km):.1f} 衝擊公里）已超過個人每週上限 "
            f"{tolerance_max_impact:.1f}！下肢肌腱與關節壓力偏高，建議休跑 1–2 天或改做低衝擊交叉訓練。"
        )
        alert_en = (
            f"Warning: Impact load ({max(acute_impact_km, weekly_impact_km):.1f} impact km) exceeds your weekly tolerance "
            f"({tolerance_max_impact:.1f}). Take 1–2 rest days or low-impact cross-training."
        )
    elif util_pct >= 85.0:
        status_code = "NearLimit"
        status_zh, status_en, status_col = "接近上限", "Near Limit", "#FB8C00"
        alert_zh = (
            f"本週耐受水桶已達 {util_pct:.0f}%，剩餘安全額度約 {remaining_impact:.1f} 衝擊公里（約 {remaining_easy_km:.1f} km 平地輕鬆跑），"
            "本週剩餘天數請避免高速間歇或長下坡。"
        )
        alert_en = (
            f"Weekly bucket is {util_pct:.0f}% full ({remaining_impact:.1f} impact km left). "
            "Stick to easy flat mileage and avoid steep downhills or speedwork."
        )
    elif days_elapsed >= 4 and weekly_impact_km < (chronic_impact * 0.40) and chronic_impact >= 12.0:
        status_code = "Low"
        status_zh, status_en, status_col = "跑量偏低", "Low Volume", "#007AFF"
        alert_zh = (
            f"已進入本週第 {days_elapsed} 天，目前累積 {weekly_actual_km:.1f} km（衝擊 {weekly_impact_km:.1f}），"
            f"明顯低於近 4 週慣性水準（{chronic_actual_4w:.1f} km/週）。若無傷痛建議安排規律輕鬆跑，避免耐受度流失。"
        )
        alert_en = (
            f"Day {days_elapsed} of the week with {weekly_actual_km:.1f} km logged — well below your 4-week norm "
            f"({chronic_actual_4w:.1f} km/wk). Add steady easy runs to maintain musculoskeletal tolerance."
        )
    else:
        status_code = "Optimal"
        status_zh, status_en, status_col = "安全區間", "Within Tolerance", "#34C759"
        alert_zh = (
            f"目前衝擊負荷位於安全範圍（已用 {util_pct:.0f}%），本週仍可安全承接約 {remaining_impact:.1f} 衝擊公里。"
            "可按原定節奏穩步推進跑量。"
        )
        alert_en = (
            f"Impact load is well within tolerance ({util_pct:.0f}% used), with ~{remaining_impact:.1f} impact km remaining this week."
        )

    # 單次建議跑量（結合剩餘耐受額度 + 歷史最長單次安全上限 + 今日 Training Readiness）
    recent_longest_km = max((r["actual_km"] for r in run_impacts[-24:]), default=5.0)
    pct_of_week_cap = 0.38 if tolerance_max_impact < 25.0 else 0.32
    single_by_week_share = max_weekly_actual_km * pct_of_week_cap
    single_by_longest = max(5.0, min(recent_longest_km * 1.20, recent_longest_km + 3.0))
    single_base_cap = min(single_by_week_share, single_by_longest)

    tr_code = readiness_today.band_code if readiness_today else "Moderate"
    tr_mult = {"Prime": 1.0, "High": 1.0, "Moderate": 0.82, "Low": 0.55, "Poor": 0.0}.get(tr_code, 0.85)

    if status_code == "Over" or tr_mult == 0.0:
        single_rec_low_km = 0.0
        single_rec_high_km = 0.0
        single_max_km = 0.0
        single_note_zh = "今日建議休跑或僅作步行／伸展，待短期衝擊負荷回落或完備度恢復後再跑。"
        single_note_en = "Rest or light walking/mobility recommended today until impact load or readiness recovers."
    else:
        single_max_km = round(min(remaining_easy_km, single_base_cap * tr_mult), 1)
        single_rec_high_km = round(single_max_km, 1)
        single_rec_low_km = round(max(2.5, single_rec_high_km * 0.60), 1) if single_rec_high_km >= 3.5 else round(single_rec_high_km, 1)
        if tr_code in ("Prime", "High"):
            single_note_zh = f"完備度 {tr_code}：可跑 {single_rec_low_km:.1f}–{single_rec_high_km:.1f} km 輕鬆跑；若跑節奏／間歇或坡道，建議縮短為 {single_rec_high_km * 0.75:.1f} km 以內。"
            single_note_en = f"Readiness {tr_code}: {single_rec_low_km:.1f}–{single_rec_high_km:.1f} km easy, or ≤{single_rec_high_km * 0.75:.1f} km for tempo/hills."
        elif tr_code == "Moderate":
            single_note_zh = f"完備度中等：建議單次 {single_rec_low_km:.1f}–{single_rec_high_km:.1f} km 穩態有氧跑，避免連續大下坡。"
            single_note_en = f"Moderate readiness: {single_rec_low_km:.1f}–{single_rec_high_km:.1f} km steady aerobic run; avoid steep downhills."
        else:
            single_note_zh = f"完備度偏低：單次壓在 {single_rec_low_km:.1f}–{single_rec_high_km:.1f} km 輕鬆恢復跑（Zone 2），降低下肢衝擊。"
            single_note_en = f"Low readiness: keep to {single_rec_low_km:.1f}–{single_rec_high_km:.1f} km easy Zone 2 recovery."

    # 把本週也放入週趨勢圖（共最近 6 週 + 本週）
    weekly_series = weekly_history[-5:] + [{
        "week_start": week_start.isoformat(),
        "week_label": "本週" ,
        "actual_km": weekly_actual_km,
        "impact_km": weekly_impact_km,
        "run_count": len(this_week_runs),
        "is_current": True,
    }]

    return {
        "week_range": f"{week_start.isoformat()} ~ {week_end.isoformat()}",
        "days_elapsed": days_elapsed,
        "base_easy_pace": ar.fmt_pace(base_easy_speed_ms),
        "weekly_actual_km": weekly_actual_km,
        "weekly_impact_km": weekly_impact_km,
        "weekly_run_count": len(this_week_runs),
        "avg_impact_factor": avg_impact_factor,
        "acute_impact_km": acute_impact_km,
        "chronic_impact_km": chronic_impact,
        "chronic_actual_4w_km": chronic_actual_4w,
        "tolerance_max_impact": tolerance_max_impact,
        "max_weekly_actual_km": max_weekly_actual_km,
        "rec_weekly_low_km": rec_weekly_low_km,
        "rec_weekly_high_km": rec_weekly_high_km,
        "util_pct": util_pct,
        "remaining_impact_km": remaining_impact,
        "remaining_easy_km": remaining_easy_km,
        "single_rec_low_km": single_rec_low_km,
        "single_rec_high_km": single_rec_high_km,
        "single_max_km": single_max_km,
        "single_note_zh": single_note_zh,
        "single_note_en": single_note_en,
        "recent_longest_km": round(recent_longest_km, 1),
        "active_weeks_8w": active_weeks,
        "status_code": status_code,
        "status_zh": status_zh,
        "status_en": status_en,
        "status_color": status_col,
        "alert_zh": alert_zh,
        "alert_en": alert_en,
        "this_week_runs": this_week_runs,
        "weight_kg": round(weight_kg, 1),
        "height_cm": round(height_cm, 1),
        "weekly_series": weekly_series,
    }


# ---------------------------------------------------------------------------
# 3. Garmin Endurance Score（耐力分數，雙層模型＋7色半圓弧儀表盤）
# ---------------------------------------------------------------------------

def classify_endurance_score(score: Optional[int], sex: str, age: int) -> dict[str, Any]:
    sex_k = "F" if str(sex).upper().startswith("F") else "M"
    table = GARMIN_ENDURANCE_TABLES[sex_k]
    bracket_lbl = "21-39"
    cuts = (5100, 5800, 6600, 7300, 8100, 8800)
    for lo_a, hi_a, lbl, c in table:
        if lo_a <= age <= hi_a:
            bracket_lbl, cuts = lbl, c
            break

    if score is None:
        return {
            "score": None, "tier_en": "No Data", "tier_zh": "尚無資料", "color": "#86868B",
            "band_index": 0, "norm_pos": 0.5, "cutoffs": cuts, "bracket": bracket_lbl,
        }

    # 7 段區間定位
    c0, c1, c2, c3, c4, c5 = cuts
    step = max(300.0, (c5 - c0) / 5.0)
    low_floor = c0 - step * 1.2
    high_ceil = c5 + step * 1.4

    edges = [low_floor, c0, c1, c2, c3, c4, c5, high_ceil]
    band_idx = 6
    for i in range(7):
        if score < edges[i + 1] or i == 6:
            band_idx = i
            break

    tier_en, tier_zh, col = ENDURANCE_BAND_META[band_idx]
    local_f = clamp((score - edges[band_idx]) / max(100.0, edges[band_idx + 1] - edges[band_idx]), 0.02, 0.98)
    norm_pos = (band_idx + local_f) / 7.0

    return {
        "score": int(score),
        "tier_en": tier_en,
        "tier_zh": tier_zh,
        "color": col,
        "band_index": band_idx,
        "norm_pos": clamp(norm_pos, 0.01, 0.99),
        "cutoffs": cuts,
        "bracket": bracket_lbl,
    }


def compute_endurance_score(
    ref_date_str: str,
    profile: am.UserProfile,
    statuses: list[Any],
    meta_map: dict[str, dict[str, Any]],
    main_runs: list[ar.RunAnalysis],
) -> dict[str, Any]:
    # V3: 納入 Garmin 有氧/無氧 TE 與心率強度區間 (Z1–Z5)
    ref_d = date.fromisoformat(ref_date_str)
    st_latest = statuses[-1] if statuses else None
    vo2 = st_latest.vo2max_latest if st_latest else None
    ctl = st_latest.ctl if st_latest else 0.0

    if vo2 is None:
        vo2_eff = 40.0 if profile.sex == "M" else 35.0
        vo2_estimated = True
    else:
        vo2_eff = vo2
        vo2_estimated = False

    base_vo2_pts = 2200.0 + 62.0 * vo2_eff

    cut_84 = ref_d - timedelta(days=83)
    cut_60 = ref_d - timedelta(days=59)

    dur_mins_84 = 0.0
    weighted_mins_84 = 0.0
    z_totals = [0.0, 0.0, 0.0, 0.0, 0.0]
    aer_te_eff_sum = 0.0
    ana_te_eff_sum = 0.0
    active_weeks_set: set[int] = set()
    long_sessions_60: list[float] = []
    act_count_84 = 0

    for m in meta_map.values():
        ds = str(m.get("startTimeLocal") or "")[:10]
        if len(ds) != 10:
            continue
        try:
            d = date.fromisoformat(ds)
        except ValueError:
            continue
        if not (cut_84 <= d <= ref_d):
            continue
        dur_s = ar.num_or_none(m.get("duration")) or 0.0
        avg_hr = ar.num_or_none(m.get("averageHR"))
        if dur_s < 600.0:
            continue
        if avg_hr is None and not ar.is_running_activity(m):
            continue

        dur_m = dur_s / 60.0
        dur_mins_84 += dur_m
        act_count_84 += 1
        active_weeks_set.add((ref_d - d).days // 7)
        if d >= cut_60:
            long_sessions_60.append(dur_m)

        zs = _extract_zone_seconds(m, dur_s)
        if sum(zs) > 0:
            for k in range(5):
                z_totals[k] += zs[k]
            zm = [z / 60.0 for z in zs]
            weighted_mins_84 += (
                0.65 * zm[0] + 1.00 * zm[1] + 1.15 * zm[2]
                + 1.30 * zm[3] + 1.20 * zm[4]
            )
        else:
            weighted_mins_84 += dur_m

        aer_te, ana_te = _extract_te_pair(m)
        aer_te_eff_sum += max(0.0, aer_te - 1.0)
        ana_te_eff_sum += max(0.0, ana_te - 1.0)

    avg_weekly_hrs = (dur_mins_84 / 60.0) / 12.0
    weighted_weekly_hrs = (weighted_mins_84 / 60.0) / 12.0
    consistency = len(active_weeks_set) / 12.0

    recent_14d_load = sum(s.training_load for s in statuses[-14:]) if statuses else 0.0
    detrain_factor = 1.0 if recent_14d_load >= 40.0 else clamp(0.84 + (recent_14d_load / 40.0) * 0.16, 0.84, 1.0)

    ctl_pts = 1150.0 * (1.0 - math.exp(-ctl / 55.0))
    vol_pts = 1000.0 * (1.0 - math.exp(-weighted_weekly_hrs / 5.5)) * (0.65 + 0.35 * consistency)
    history_pts = (ctl_pts + vol_pts) * detrain_factor

    aer_bonus = 280.0 * (1.0 - math.exp(-aer_te_eff_sum / 35.0))
    ana_bonus = 120.0 * (1.0 - math.exp(-ana_te_eff_sum / 12.0))
    z_sum_all = sum(z_totals)
    if z_sum_all > 0:
        z_pcts = [round(z / z_sum_all * 100.0, 1) for z in z_totals]
        hi_share = (z_totals[3] + z_totals[4]) / z_sum_all
        if 0.08 <= hi_share <= 0.25:
            balance_bonus = 80.0
        elif hi_share < 0.08:
            balance_bonus = (hi_share / 0.08) * 60.0
        else:
            balance_bonus = clamp(80.0 - (hi_share - 0.25) * 180.0, 20.0, 80.0)
    else:
        z_pcts = [0.0, 0.0, 0.0, 0.0, 0.0]
        balance_bonus = 0.0
    intensity_te_pts = (aer_bonus + ana_bonus + balance_bonus) * detrain_factor

    long_sessions_60.sort(reverse=True)
    if long_sessions_60:
        top3 = long_sessions_60[:3]
        w_top = [0.60, 0.25, 0.15][:len(top3)]
        eff_long_min = sum(v * w for v, w in zip(top3, w_top)) / sum(w_top)
        longest_min = long_sessions_60[0]
    else:
        eff_long_min = 0.0
        longest_min = 0.0
    long_bonus_pts = 1050.0 * (1.0 - math.exp(-max(0.0, eff_long_min - 15.0) / 85.0))

    decs = [
        r.decoupling_pct for r in main_runs
        if r.decoupling_valid and r.decoupling_pct is not None
        and len(r.date) == 10 and date.fromisoformat(r.date) >= cut_84
    ]
    avg_dec = (sum(decs) / len(decs)) if decs else None
    durability_pts = clamp((6.0 - avg_dec) * 45.0, -150.0, 320.0) if avg_dec is not None else 0.0

    total_score = int(round(clamp(
        base_vo2_pts + history_pts + intensity_te_pts + long_bonus_pts + durability_pts,
        2500.0, 11500.0,
    )))
    cls_info = classify_endurance_score(total_score, profile.sex, profile.age)

    return {
        **cls_info,
        "vo2_used": round(vo2_eff, 1),
        "vo2_estimated": vo2_estimated,
        "components": {
            "vo2_foundation": int(round(base_vo2_pts)),
            "history_84d": int(round(history_pts)),
            "intensity_te_bonus": int(round(intensity_te_pts)),
            "long_session_bonus": int(round(long_bonus_pts)),
            "durability_adj": int(round(durability_pts)),
        },
        "avg_weekly_hrs_84d": round(avg_weekly_hrs, 1),
        "weighted_weekly_hrs_84d": round(weighted_weekly_hrs, 1),
        "z_pcts_84d": z_pcts,
        "aer_te_eff_sum": round(aer_te_eff_sum, 1),
        "ana_te_eff_sum": round(ana_te_eff_sum, 1),
        "active_weeks_12w": len(active_weeks_set),
        "longest_session_min": round(longest_min, 0),
        "avg_decoupling_pct": round(avg_dec, 1) if avg_dec is not None else None,
        "act_count_84d": act_count_84,
    }


def render_garmin_endurance_gauge_svg(es: dict[str, Any], sex: str) -> str:
    """
    與 VO2 Max 完全一致的 Garmin 風格半圓弧儀表盤（7 個原廠顏色分區）。
    """
    cx, cy, r = 140.0, 126.0, 94.0
    # 總跨度 240 度（150° -> 390°），拆成 7 段，每段間隔 2.5°
    gap = 2.5
    seg_span = (240.0 - gap * 6.0) / 7.0
    segments: list[tuple[float, float, str]] = []
    cur_a = 150.0
    for _, _, col in ENDURANCE_BAND_META:
        segments.append((cur_a, cur_a + seg_span, col))
        cur_a += seg_span + gap

    paths = "".join(
        f'<path d="{_arc_path(cx, cy, r, a0, a1)}" fill="none" stroke="{col}" stroke-width="15" stroke-linecap="butt"/>'
        for a0, a1, col in segments
    )

    marker = ""
    if es.get("score") is not None:
        pos = es["norm_pos"] * 7.0
        seg_idx = min(6, int(pos))
        local_f = clamp(pos - seg_idx, 0.04, 0.96)
        a0, a1, _ = segments[seg_idx]
        ang = math.radians(a0 + local_f * (a1 - a0))
        mx, my = cx + r * math.cos(ang), cy + r * math.sin(ang)
        ix, iy = cx + (r - 16.0) * math.cos(ang), cy + (r - 16.0) * math.sin(ang)
        marker = (
            f'<line x1="{ix:.2f}" y1="{iy:.2f}" x2="{mx:.2f}" y2="{my:.2f}" stroke="#1D1D1F" stroke-width="3.2" stroke-linecap="round"/>'
            f'<circle cx="{mx:.2f}" cy="{my:.2f}" r="8.5" fill="#FFFFFF" stroke="#1D1D1F" stroke-width="3.2"/>'
            f'<circle cx="{mx:.2f}" cy="{my:.2f}" r="3.6" fill="{es["color"]}"/>'
        )

    val_str = f"{es['score']:,}" if es.get("score") is not None else "--"
    c0, _, _, _, _, c5 = es["cutoffs"]
    sub_zh = f"{es['bracket']}歲{('男性' if sex == 'M' else '女性')} · 最長 {es['longest_session_min']:.0f} 分"
    sub_en = f"{('M' if sex == 'M' else 'F')} {es['bracket']} · Longest {es['longest_session_min']:.0f}m"
    # 黃色段膠囊配深字，其他段配白字
    pill_ink = "#1D1D1F" if es.get("tier_en") == "Trained" else "#FFFFFF"

    return f"""
<svg viewBox="0 0 280 212" class="garmin-gauge" role="img" aria-label="Endurance Score Gauge">
  {paths}
  {marker}
  <text x="{cx}" y="{cy - 24}" text-anchor="middle" font-size="11" font-weight="600" letter-spacing="0.06em" fill="#86868B" data-zh="耐力分數 ENDURANCE" data-en="ENDURANCE SCORE">耐力分數 ENDURANCE</text>
  <text x="{cx}" y="{cy + 14}" text-anchor="middle" font-size="35" font-weight="700" fill="#1D1D1F" style="font-variant-numeric:tabular-nums">{val_str}</text>
  <rect x="{cx - 52}" y="{cy + 26}" width="104" height="24" rx="12" fill="{es['color']}"/>
  <text x="{cx}" y="{cy + 42}" text-anchor="middle" font-size="12" font-weight="600" fill="{pill_ink}" data-zh="{_esc(es['tier_zh'])}" data-en="{_esc(es['tier_en'])}">{_esc(es['tier_zh'])}</text>
  <text x="{cx}" y="{cy + 69}" text-anchor="middle" font-size="11.5" fill="#6E6E73" data-zh="{_esc(sub_zh)}" data-en="{_esc(sub_en)}">{_esc(sub_zh)}</text>
  <text x="48" y="190" text-anchor="middle" font-size="10.5" fill="#AEAEB2">&lt;{c0}</text>
  <text x="232" y="190" text-anchor="middle" font-size="10.5" fill="#AEAEB2">{c5}+</text>
</svg>
"""


# ---------------------------------------------------------------------------
# 4. 雙語 HTML 區塊渲染（直接嵌入 daily_coach.py 儀表板）
# ---------------------------------------------------------------------------

def render_readiness_detail_html(tr: TrainingReadinessResult) -> str:
    """渲染 Training Readiness 逐項高／中／低評分明細與睡眠分期構成條。"""
    rows = []
    for f in tr.factors:
        pill_cls = "pill-green" if f.tier_en == "High" else ("pill-amber" if f.tier_en == "Moderate" else "pill-red")
        rows.append(
            f'<div style="padding:10px 0;border-bottom:1px solid var(--line-soft);">'
            f'<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:5px;">'
            f'<div style="font-weight:600;font-size:13.5px;">{_bi(f.name_zh, f.name_en)} '
            f'<span class="subtle" style="font-weight:400;">({f.weight_pct:.0f}%)</span></div>'
            f'<div style="display:flex;align-items:center;gap:6px;">'
            f'<span class="num" style="font-size:12.5px;font-weight:600;">{_bi(f.value_zh, f.value_en)}</span>'
            f'{_bi(f"{f.tier_zh} · {f.status_zh}", f"{f.tier_en} · {f.status_en}", "span", f"pill {pill_cls}")}'
            f'</div></div>'
            f'<div class="mb-track" style="margin:4px 0 5px;"><div class="mb-fill" style="width:{max(3, min(100, f.score)):.0f}%;background:{f.color}"></div></div>'
            f'<div class="subtle" style="font-size:11.5px;">{_bi(f.detail_zh, f.detail_en)}</div>'
            f'</div>'
        )

    stage_bar = ""
    st = tr.sleep_stages
    if st and st.get("deep_pct") is not None:
        dp, rp, lp, ap = st.get("deep_pct", 0), st.get("rem_pct", 0), st.get("light_pct", 0), st.get("awake_pct", 0)
        tot_p = max(1.0, dp + rp + lp + ap)
        stage_bar = (
            f'<div style="margin-top:12px;padding:12px 14px;background:var(--surface-2);border:1px solid var(--line);border-radius:12px;">'
            f'<div class="eyebrow" style="margin-bottom:6px;">{_bi("睡眠結構權重拆解", "Sleep Stage Architecture")}</div>'
            f'<div style="display:flex;height:10px;border-radius:999px;overflow:hidden;gap:2px;margin-bottom:8px;">'
            f'<div style="width:{dp/tot_p*100:.1f}%;background:#1E88E5;" title="Deep"></div>'
            f'<div style="width:{rp/tot_p*100:.1f}%;background:#8E24AA;" title="REM"></div>'
            f'<div style="width:{lp/tot_p*100:.1f}%;background:#5AC8FA;" title="Light"></div>'
            f'<div style="width:{ap/tot_p*100:.1f}%;background:#FF9500;" title="Awake"></div>'
            f'</div>'
            f'<div style="display:flex;gap:12px;flex-wrap:wrap;font-size:11.5px;color:var(--ink-2);">'
            f'<span><b style="color:#1E88E5;">●</b> {_bi(f"深睡 {dp:.0f}% ({st.get("deep_min",0):.0f}m)", f"Deep {dp:.0f}%")}</span>'
            f'<span><b style="color:#8E24AA;">●</b> {_bi(f"REM {rp:.0f}% ({st.get("rem_min",0):.0f}m)", f"REM {rp:.0f}%")}</span>'
            f'<span><b style="color:#5AC8FA;">●</b> {_bi(f"淺睡 {lp:.0f}% ({st.get("light_min",0):.0f}m)", f"Light {lp:.0f}%")}</span>'
            f'<span><b style="color:#FF9500;">●</b> {_bi(f"清醒 {ap:.0f}% ({st.get("awake_min",0):.0f}m)", f"Awake {ap:.0f}%")}</span>'
            f'</div></div>'
        )

    return "".join(rows) + stage_bar


def render_running_tolerance_card_html(rt: dict[str, Any]) -> str:
    # V3: 顯示 GCT / 步幅 / 相對體重功率 (W/kg)
    fill_pct = min(100.0, rt["util_pct"])
    bar_col = rt["status_color"]
    pill_cls = {
        "Optimal": "pill-green",
        "NearLimit": "pill-amber",
        "Over": "pill-red",
        "Low": "pill-blue",
    }.get(rt["status_code"], "pill-neutral")

    def _factor_pill(f: float) -> str:
        return "pill-red" if f >= 1.30 else ("pill-amber" if f >= 1.12 else "pill-neutral")

    def _fmt_dyn(r: dict[str, Any]) -> str:
        parts = []
        if r.get("avg_gct_ms") is not None:
            parts.append(f'{r["avg_gct_ms"]:.0f}ms')
        if r.get("avg_stride_m") is not None:
            parts.append(f'{r["avg_stride_m"]:.2f}m')
        if r.get("avg_w_per_kg") is not None:
            parts.append(f'{r["avg_w_per_kg"]:.2f}W/kg')
        return " · ".join(parts) if parts else "—"

    if rt["this_week_runs"]:
        run_rows = "".join(
            f'<tr><td class="num">{_esc(r["date"])}</td><td>{_esc(r["name"])}</td>'
            f'<td class="num">{r["actual_km"]:.2f} km</td>'
            f'<td class="num"><b>{r["impact_km"]:.2f}</b></td>'
            f'<td class="num">{_esc(_fmt_dyn(r))}</td>'
            f'<td class="num"><span class="pill {_factor_pill(r["impact_factor"])}">{r["impact_factor"]:.2f}×</span></td></tr>'
            for r in rt["this_week_runs"][::-1]
        )
        runs_table = (
            f'<div class="table-wrap" style="margin-top:12px;">'
            f'<table class="apple-table"><thead><tr>'
            f'<th>{_bi("日期", "Date")}</th><th>{_bi("本週活動", "This Week Runs")}</th>'
            f'<th>{_bi("實際距離", "Actual")}</th><th>{_bi("衝擊負荷 (km)", "Impact Load")}</th>'
            f'<th>{_bi("動態 (GCT/步幅/功率)", "Dyn (GCT/Stride/Pwr)")}</th>'
            f'<th>{_bi("衝擊係數", "Factor")}</th></tr></thead><tbody>{run_rows}</tbody></table></div>'
        )
    else:
        runs_table = f'<p class="subtle" style="margin-top:12px;">{_bi("本訓練週尚未記錄跑步 .FIT 活動。", "No runs recorded yet this training week.")}</p>'

    max_bar = max([rt["tolerance_max_impact"]] + [w["impact_km"] for w in rt["weekly_series"]] + [10.0])
    week_bars = "".join(
        f'<div style="flex:1;display:flex;flex-direction:column;align-items:center;gap:4px;">'
        f'<div class="num" style="font-size:10.5px;color:var(--ink-2);">{w["impact_km"]:.0f}</div>'
        f'<div style="width:100%;max-width:34px;height:78px;display:flex;align-items:flex-end;background:var(--track);border-radius:6px;overflow:hidden;">'
        f'<div style="width:100%;height:{min(100, w["impact_km"]/max_bar*100):.0f}%;background:{bar_col if w.get("is_current") else "#007AFF"};opacity:{"1" if w.get("is_current") else "0.55"};border-radius:6px 6px 0 0;"></div>'
        f'</div>'
        f'<div style="font-size:10.5px;color:var(--ink-3);">{_esc(w["week_label"])}</div></div>'
        for w in rt["weekly_series"]
    )

    single_val_zh = f"{rt['single_rec_low_km']:.1f}–{rt['single_rec_high_km']:.1f} km" if rt["single_rec_high_km"] > 0 else "0 km（休跑）"
    single_val_en = f"{rt['single_rec_low_km']:.1f}–{rt['single_rec_high_km']:.1f} km" if rt["single_rec_high_km"] > 0 else "0 km (Rest)"
    banner_cls = "banner-red" if rt["status_code"] == "Over" else ("banner-amber" if rt["status_code"] == "NearLimit" else "banner-blue")

    bucket_zh = f"耐受水桶已使用 {rt['util_pct']:.0f}%（短期殘留負荷 {rt['acute_impact_km']:.1f}）"
    bucket_en = f"Tolerance Bucket {rt['util_pct']:.0f}% (Acute Residual {rt['acute_impact_km']:.1f})"
    rem_zh = f"剩餘安全額度約 {rt['remaining_easy_km']:.1f} km 輕鬆跑"
    rem_en = f"~{rt['remaining_easy_km']:.1f} km easy remaining"
    w_tag = f"體重 {rt.get('weight_kg', 65.0):.1f}kg" if rt.get("weight_kg") else "預設體重"
    model_zh = (
        f"演算法依據：輕鬆基線 {rt['base_easy_pace']}/km · {w_tag} · GCT / 步幅 / 功率 (W/kg) · 無氧 TE/Z5 ＋ 近 8 週歷史（{rt['active_weeks_8w']} 週活躍）。"
    )
    model_en = (
        f"Model: Easy baseline {rt['base_easy_pace']}/km · GCT / Stride / Power (W/kg) · Ana TE/Z5 + 8-wk run history ({rt['active_weeks_8w']} active wks)."
    )

    return f'''
<div class="card">
  <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;margin-bottom:12px;">
    <div>
      <div class="eyebrow">{_bi("本訓練週", "Training Week")} · {_esc(rt["week_range"])}</div>
      <div class="hero-metric-row" style="margin-top:6px;">
        <span class="big-num" style="color:{bar_col}">{rt["weekly_impact_km"]:.1f}</span>
        <span class="hero-unit">/ {rt["tolerance_max_impact"]:.1f} {_bi("衝擊公里", "impact km")}</span>
        {_bi(rt["status_zh"], rt["status_en"], "span", f"pill {pill_cls}")}
      </div>
    </div>
    <div style="text-align:right;">
      <div class="subtle">{_bi("本週實際跑量", "Actual Weekly Distance")}</div>
      <div class="num" style="font-size:20px;font-weight:700;">{rt["weekly_actual_km"]:.1f} km <span class="subtle">({rt["weekly_run_count"]} {_bi("次", "runs")})</span></div>
    </div>
  </div>

  <div style="margin:6px 0 14px;">
    <div style="display:flex;justify-content:space-between;font-size:12px;color:var(--ink-2);margin-bottom:5px;">
      <span>{_bi(bucket_zh, bucket_en)}</span>
      <span>{_bi(rem_zh, rem_en)}</span>
    </div>
    <div class="mb-track" style="height:12px;">
      <div class="mb-fill" style="width:{fill_pct:.0f}%;background:{bar_col};"></div>
    </div>
  </div>

  <div class="banner {banner_cls}" style="margin-bottom:14px;">{_bi(rt["alert_zh"], rt["alert_en"])}</div>

  <div class="two-col">
    <div>
      <div class="stat-tiles">
        <div class="stat-tile">
          <div class="st-k">{_bi("每週建議區間", "Weekly Target")}</div>
          <div class="st-v">{rt["rec_weekly_low_km"]:.1f}–{rt["rec_weekly_high_km"]:.1f} km</div>
        </div>
        <div class="stat-tile">
          <div class="st-k">{_bi("每週上限 (等效)", "Weekly Max Cap")}</div>
          <div class="st-v" style="color:{bar_col}">{rt["max_weekly_actual_km"]:.1f} km</div>
        </div>
        <div class="stat-tile">
          <div class="st-k">{_bi("今日單次建議", "Today Single Run")}</div>
          <div class="st-v" style="color:var(--blue)">{_bi(single_val_zh, single_val_en)}</div>
        </div>
        <div class="stat-tile">
          <div class="st-k">{_bi("近 4 週慣性基準", "4-Wk Chronic Base")}</div>
          <div class="st-v">{rt["chronic_impact_km"]:.1f} <span class="subtle" style="font-size:11px;">imp</span></div>
        </div>
      </div>
      <p class="subtle" style="margin:10px 0 0;font-size:12.5px;">
        <b>{_bi("單次跑量建議：", "Single-Run Guidance:")}</b> {_bi(rt["single_note_zh"], rt["single_note_en"])}
      </p>
      <p class="subtle" style="margin:4px 0 0;font-size:11.5px;">
        {_bi(model_zh, model_en)}
      </p>
    </div>

    <div>
      <div class="eyebrow" style="margin-bottom:8px;">{_bi("近 6 週衝擊負荷趨勢（等效公里）", "6-Week Impact Load Trend (Impact km)")}</div>
      <div style="display:flex;gap:8px;align-items:flex-end;padding:10px 12px;background:var(--surface-2);border:1px solid var(--line);border-radius:14px;">
        {week_bars}
      </div>
    </div>
  </div>
  {runs_table}
</div>
'''


def render_endurance_breakdown_html(es: dict[str, Any]) -> str:
    # V3: 顯示 TE / 心率強度區間紅利與 Z4–Z5 佔比
    c = es["components"]
    dec_str = f"{es['avg_decoupling_pct']:+.1f}%" if es["avg_decoupling_pct"] is not None else "—"
    aw = es["active_weeks_12w"]
    hrs = es["avg_weekly_hrs_84d"]
    w_hrs = es.get("weighted_weekly_hrs_84d", hrs)
    longest = es["longest_session_min"]
    te_bonus = c.get("intensity_te_bonus", 0)
    z_pcts = es.get("z_pcts_84d") or []
    z45_str = f" · Z4–Z5 {z_pcts[3] + z_pcts[4]:.0f}%" if len(z_pcts) == 5 else ""
    meta_zh = f"近 12 週活躍 {aw}/12 週 · 週均 {hrs}h（加權 {w_hrs}h）· 最長 {longest:.0f} 分 · 解耦 {dec_str}{z45_str}"
    meta_en = f"12-wk {aw}/12 · {hrs}h/wk (wtd {w_hrs}h) · Longest {longest:.0f}m · Decoupling {dec_str}{z45_str}"
    return (
        f'<div class="stat-tiles" style="margin-top:8px;">'
        f'<div class="stat-tile"><div class="st-k">{_bi("VO2 Max 地基", "VO2 Base")}</div><div class="st-v">{c["vo2_foundation"]:,}</div></div>'
        f'<div class="stat-tile"><div class="st-k">{_bi("84天累積", "84d Build")}</div><div class="st-v">+{c["history_84d"]:,}</div></div>'
        f'<div class="stat-tile"><div class="st-k">{_bi("TE / 區間紅利", "TE / Zone")}</div><div class="st-v">+{te_bonus:,}</div></div>'
        f'<div class="stat-tile"><div class="st-k">{_bi("最長課表紅利", "Long Bonus")}</div><div class="st-v">+{c["long_session_bonus"]:,}</div></div>'
        f'<div class="stat-tile"><div class="st-k">{_bi("抗疲勞微調", "Durability")}</div><div class="st-v">{c["durability_adj"]:+,}</div></div>'
        f'</div>'
        f'<p class="subtle" style="margin:8px 0 0;font-size:11.5px;">'
        f'{_bi(meta_zh, meta_en)}'
        f'</p>'
    )
