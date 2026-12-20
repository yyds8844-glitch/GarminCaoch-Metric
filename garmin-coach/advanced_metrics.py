from __future__ import annotations

import html
import json
import math
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import analyze_runs as ar

PROFILE_PATH = Path("profile.json")

# Garmin / Cooper Institute VO2 Max 分齡分性別標準表 (Fair 40%, Good 60%, Excellent 80%, Superior 95%)
GARMIN_VO2_TABLES: dict[str, dict[str, tuple[float, float, float, float]]] = {
    "M": {
        "20-29": (41.7, 45.4, 51.1, 55.4),
        "30-39": (40.5, 44.0, 48.3, 54.0),
        "40-49": (38.5, 42.4, 46.4, 52.5),
        "50-59": (35.6, 39.2, 43.4, 48.9),
        "60-69": (32.3, 35.5, 39.5, 45.7),
        "70-79": (29.4, 32.3, 36.7, 42.1),
    },
    "F": {
        "20-29": (36.1, 39.5, 43.9, 49.6),
        "30-39": (34.4, 37.8, 42.4, 47.4),
        "40-49": (33.0, 36.3, 39.7, 45.3),
        "50-59": (30.1, 33.0, 36.7, 41.1),
        "60-69": (27.5, 30.0, 33.0, 37.8),
        "70-79": (25.9, 28.1, 30.9, 36.7),
    },
}

GARMIN_COLORS = {
    "poor": "#E53935",       # 紅
    "fair": "#FB8C00",       # 橘
    "good": "#43A047",       # 綠
    "excellent": "#1E88E5",  # 藍
    "superior": "#8E24AA",   # 紫
}

RACE_DISTANCES: list[tuple[str, str, str, float]] = [
    ("1500m", "1500 公尺", "1500m", 1500.0),
    ("3000m", "3000 公尺", "3000m", 3000.0),
    ("5k", "5 公里", "5K", 5000.0),
    ("10k", "10 公里", "10K", 10000.0),
    ("21.1k", "半程馬拉松", "Half Marathon", 21097.5),
    ("42.2k", "全程馬拉松", "Marathon", 42195.0),
]


@dataclass
class UserProfile:
    sex: str = "M"
    age: int = 28
    height_cm: float = 173.0
    weight_kg: float = 65.0
    max_hr: int = 192
    resting_hr: Optional[float] = None
    sensor_position: str = "chest"
    garmin_predictions: dict[str, str] = field(
        default_factory=lambda: {"5k": "", "10k": "", "21.1k": "", "42.2k": ""}
    )
    personal_bests: dict[str, str] = field(
        default_factory=lambda: {"1500m": "", "3000m": "", "5k": "", "10k": "", "21.1k": "", "42.2k": ""}
    )


@dataclass
class SegmentEconomy:
    activity_id: str
    date: str
    name: str
    segment_distance_m: float
    segment_duration_s: float
    avg_speed_ms: float
    avg_pace_str: str
    avg_hr: Optional[float]
    pct_hrr: Optional[float]
    cadence_spm: Optional[float]
    cadence_adj_spm: Optional[float]
    gct_ms: Optional[float]
    vo_cm: Optional[float]
    stride_m: Optional[float]
    vertical_ratio_pct: Optional[float]
    power_w_per_kg: Optional[float]
    component_scores: dict[str, float]
    component_weights: dict[str, float]
    economy_score: float
    est_re_ml_kg_km: Optional[float]
    re_tier_zh: str
    re_tier_en: str
    re_color: str
    runner_percentile: float
    top_pct: float
    drift_re_score: Optional[float]
    drift_gct_pct: Optional[float]
    drift_vr_pct: Optional[float]
    note_zh: str = ""
    note_en: str = ""


def clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, v))


def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def parse_time_str(s: Optional[str]) -> Optional[float]:
    if not s:
        return None
    s = s.strip()
    if not s:
        return None
    parts = s.split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 1:
        return nums[0] if nums[0] > 0 else None
    if len(nums) == 2:
        sec = nums[0] * 60.0 + nums[1]
        return sec if sec > 0 else None
    if len(nums) == 3:
        sec = nums[0] * 3600.0 + nums[1] * 60.0 + nums[2]
        return sec if sec > 0 else None
    return None


def fmt_duration_sec(sec: Optional[float]) -> str:
    if sec is None or sec <= 0:
        return "-"
    total = int(round(sec))
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def fmt_pace_from_sec(dist_m: float, sec: Optional[float]) -> str:
    if sec is None or sec <= 0 or dist_m <= 0:
        return "-"
    sec_per_km = sec / (dist_m / 1000.0)
    m = int(sec_per_km // 60)
    s = int(round(sec_per_km % 60))
    if s == 60:
        m += 1
        s = 0
    return f"{m}:{s:02d}"


def fmt_hours_mins_zh(total_min: float) -> str:
    mins = int(round(total_min))
    h = mins // 60
    m = mins % 60
    return f"{h} 小時 {m} 分" if h > 0 else f"{m} 分"


def fmt_hours_mins_en(total_min: float) -> str:
    mins = int(round(total_min))
    h = mins // 60
    m = mins % 60
    return f"{h}h {m}m" if h > 0 else f"{m}m"


# ---------------------------------------------------------------------------
# 1. 個人資料讀寫與互動設定
# ---------------------------------------------------------------------------

def load_profile(path: Path = PROFILE_PATH) -> tuple[UserProfile, bool]:
    if not path.exists():
        return UserProfile(), False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        p = UserProfile(
            sex=str(raw.get("sex", "M")).upper()[:1] if str(raw.get("sex", "M")).upper()[:1] in ("M", "F") else "M",
            age=int(raw.get("age", 28)),
            height_cm=float(raw.get("height_cm", 173.0)),
            weight_kg=float(raw.get("weight_kg", 65.0)),
            max_hr=int(raw.get("max_hr", 192)),
            resting_hr=float(raw["resting_hr"]) if raw.get("resting_hr") not in (None, "") else None,
            sensor_position="waist" if str(raw.get("sensor_position", "chest")).lower() == "waist" else "chest",
            garmin_predictions={
                k: str((raw.get("garmin_predictions") or {}).get(k, "") or "")
                for k in ("5k", "10k", "21.1k", "42.2k")
            },
            personal_bests={
                k: str((raw.get("personal_bests") or {}).get(k, "") or "")
                for k in ("1500m", "3000m", "5k", "10k", "21.1k", "42.2k")
            },
        )
        return p, True
    except Exception:
        return UserProfile(), False


def save_profile(profile: UserProfile, path: Path = PROFILE_PATH) -> None:
    path.write_text(json.dumps(asdict(profile), ensure_ascii=False, indent=2), encoding="utf-8")


def interactive_setup_profile(path: Path = PROFILE_PATH) -> UserProfile:
    cur, _ = load_profile(path)
    print("=" * 68)
    print(" 跑者個人檔案設定（直接按 Enter 保留括號內現值）")
    print("=" * 68)

    def ask(prompt: str, default: str) -> str:
        val = input(f" {prompt} [{default}]: ").strip()
        return val if val else default

    sex = ask("性別 (M=男 / F=女)", cur.sex).upper()
    cur.sex = "F" if sex.startswith("F") else "M"
    try:
        cur.age = int(ask("年齡 (歲)", str(cur.age)))
    except ValueError:
        pass
    try:
        cur.height_cm = float(ask("身高 (cm)", f"{cur.height_cm:.1f}"))
    except ValueError:
        pass
    try:
        cur.weight_kg = float(ask("體重 (kg)", f"{cur.weight_kg:.1f}"))
    except ValueError:
        pass
    try:
        cur.max_hr = int(ask("最大心率 Max HR (bpm)", str(cur.max_hr)))
    except ValueError:
        pass
    rhr_in = ask("手動靜息心率 RHR (留空=自動抓 Garmin 基準)", "" if cur.resting_hr is None else f"{cur.resting_hr:.0f}")
    try:
        cur.resting_hr = float(rhr_in) if rhr_in else None
    except ValueError:
        cur.resting_hr = None
    pos = ask("跑步動態感測器位置 (chest=手錶腕式或胸帶 / waist=腰夾Pod)", cur.sensor_position).lower()
    cur.sensor_position = "waist" if pos == "waist" else "chest"

    print("\n --- Garmin 手錶完賽預測（格式 mm:ss 或 h:mm:ss，沒有就按 Enter 跳過）---")
    for k, lbl in (("5k", "Garmin 預測 5K"), ("10k", "Garmin 預測 10K (選填)"), ("21.1k", "Garmin 預測 21.1K 半馬"), ("42.2k", "Garmin 預測 42.2K 全馬")):
        cur.garmin_predictions[k] = ask(lbl, cur.garmin_predictions.get(k, ""))

    print("\n --- 個人最佳成績 PB（格式 m:ss 或 h:mm:ss，留空則自動從 .FIT 紀錄擷取）---")
    for k, lbl_zh, _, _ in RACE_DISTANCES:
        cur.personal_bests[k] = ask(f"PB {lbl_zh}", cur.personal_bests.get(k, ""))

    save_profile(cur, path)
    print(f"\n[已儲存個人檔案] {path.resolve()}\n")
    return cur


# ---------------------------------------------------------------------------
# 2. Garmin 原生標準分級 + 雙語半圓弧儀表盤 SVG（VO2 Max & HRV）
# ---------------------------------------------------------------------------

def get_vo2_age_bracket(age: int) -> str:
    if age < 30:
        return "20-29"
    if age < 40:
        return "30-39"
    if age < 50:
        return "40-49"
    if age < 60:
        return "50-59"
    if age < 70:
        return "60-69"
    return "70-79"


def classify_vo2_garmin(vo2: Optional[float], sex: str, age: int) -> dict[str, Any]:
    bracket = get_vo2_age_bracket(age)
    c_fair, c_good, c_exc, c_sup = GARMIN_VO2_TABLES["F" if sex == "F" else "M"][bracket]
    if vo2 is None:
        return {
            "vo2": None, "tier_en": "No Data", "tier_zh": "尚無資料", "color": "#86868B",
            "percentile": None, "top_pct": None, "norm_pos": 0.5,
            "cutoffs": (c_fair, c_good, c_exc, c_sup), "bracket": bracket,
        }

    low_min = c_fair - (c_good - c_fair) * 1.4
    high_max = c_sup + (c_sup - c_exc) * 1.3

    if vo2 < c_fair:
        tier_en, tier_zh, color = "Poor", "差", GARMIN_COLORS["poor"]
        frac = clamp((vo2 - low_min) / max(1.0, c_fair - low_min), 0.0, 1.0)
        pct = 5.0 + frac * 34.0
        norm_pos = frac * 0.20
    elif vo2 < c_good:
        tier_en, tier_zh, color = "Fair", "普通", GARMIN_COLORS["fair"]
        frac = (vo2 - c_fair) / max(0.5, c_good - c_fair)
        pct = 40.0 + frac * 19.5
        norm_pos = 0.20 + frac * 0.20
    elif vo2 < c_exc:
        tier_en, tier_zh, color = "Good", "良好", GARMIN_COLORS["good"]
        frac = (vo2 - c_good) / max(0.5, c_exc - c_good)
        pct = 60.0 + frac * 19.5
        norm_pos = 0.40 + frac * 0.20
    elif vo2 < c_sup:
        tier_en, tier_zh, color = "Excellent", "極佳", GARMIN_COLORS["excellent"]
        frac = (vo2 - c_exc) / max(0.5, c_sup - c_exc)
        pct = 80.0 + frac * 14.5
        norm_pos = 0.60 + frac * 0.20
    else:
        tier_en, tier_zh, color = "Superior", "優異", GARMIN_COLORS["superior"]
        frac = clamp((vo2 - c_sup) / max(1.0, high_max - c_sup), 0.0, 1.0)
        pct = 95.0 + frac * 4.5
        norm_pos = 0.80 + frac * 0.20

    return {
        "vo2": round(vo2, 1),
        "tier_en": tier_en,
        "tier_zh": tier_zh,
        "color": color,
        "percentile": round(pct, 1),
        "top_pct": round(max(1.0, 100.0 - pct), 1),
        "norm_pos": clamp(norm_pos, 0.02, 0.98),
        "cutoffs": (c_fair, c_good, c_exc, c_sup),
        "bracket": bracket,
    }


def _arc_path(cx: float, cy: float, r: float, a0_deg: float, a1_deg: float) -> str:
    rad0 = math.radians(a0_deg)
    rad1 = math.radians(a1_deg)
    x0, y0 = cx + r * math.cos(rad0), cy + r * math.sin(rad0)
    x1, y1 = cx + r * math.cos(rad1), cy + r * math.sin(rad1)
    large = 1 if (a1_deg - a0_deg) > 180.0 else 0
    return f"M {x0:.2f} {y0:.2f} A {r:.2f} {r:.2f} 0 {large} 1 {x1:.2f} {y1:.2f}"


def render_garmin_vo2_gauge_svg(vo2: Optional[float], sex: str, age: int) -> str:
    info = classify_vo2_garmin(vo2, sex, age)
    cx, cy, r = 140.0, 126.0, 94.0
    segments = [
        (150.0, 195.5, GARMIN_COLORS["poor"]),
        (198.5, 244.0, GARMIN_COLORS["fair"]),
        (247.0, 292.5, GARMIN_COLORS["good"]),
        (295.5, 341.0, GARMIN_COLORS["excellent"]),
        (344.0, 390.0, GARMIN_COLORS["superior"]),
    ]
    paths = "".join(
        f'<path d="{_arc_path(cx, cy, r, a0, a1)}" fill="none" stroke="{col}" stroke-width="15" stroke-linecap="butt"/>'
        for a0, a1, col in segments
    )

    marker = ""
    if vo2 is not None:
        seg_idx = min(4, int(info["norm_pos"] * 5.0))
        local_f = (info["norm_pos"] * 5.0) - seg_idx
        a0, a1, _ = segments[seg_idx]
        ang = math.radians(a0 + local_f * (a1 - a0))
        mx, my = cx + r * math.cos(ang), cy + r * math.sin(ang)
        ix, iy = cx + (r - 16.0) * math.cos(ang), cy + (r - 16.0) * math.sin(ang)
        marker = (
            f'<line x1="{ix:.2f}" y1="{iy:.2f}" x2="{mx:.2f}" y2="{my:.2f}" stroke="#1D1D1F" stroke-width="3.2" stroke-linecap="round"/>'
            f'<circle cx="{mx:.2f}" cy="{my:.2f}" r="8.5" fill="#FFFFFF" stroke="#1D1D1F" stroke-width="3.2"/>'
            f'<circle cx="{mx:.2f}" cy="{my:.2f}" r="3.6" fill="{info["color"]}"/>'
        )

    val_str = f"{info['vo2']:.1f}" if info["vo2"] is not None else "--"
    if info["top_pct"] is not None:
        sub_zh = f"{info['bracket']}歲{('男性' if sex == 'M' else '女性')} · 前 {info['top_pct']:.0f}%"
        sub_en = f"Top {info['top_pct']:.0f}% · {('M' if sex == 'M' else 'F')} {info['bracket']}"
    else:
        sub_zh, sub_en = "尚無數據", "No data"
    c_fair, _, _, c_sup = info["cutoffs"]
    return f"""
<svg viewBox="0 0 280 212" class="garmin-gauge" role="img" aria-label="VO2 Max Gauge">
  {paths}
  {marker}
  <text x="{cx}" y="{cy - 24}" text-anchor="middle" font-size="11" font-weight="600" letter-spacing="0.06em" fill="#86868B" data-zh="最大攝氧量 VO2 MAX" data-en="VO2 MAX">最大攝氧量 VO2 MAX</text>
  <text x="{cx}" y="{cy + 14}" text-anchor="middle" font-size="38" font-weight="700" fill="#1D1D1F" style="font-variant-numeric:tabular-nums">{val_str}</text>
  <rect x="{cx - 46}" y="{cy + 26}" width="92" height="24" rx="12" fill="{info['color']}"/>
  <text x="{cx}" y="{cy + 42}" text-anchor="middle" font-size="12.5" font-weight="600" fill="#FFFFFF" data-zh="{_esc(info['tier_zh'])}" data-en="{_esc(info['tier_en'])}">{_esc(info['tier_zh'])}</text>
  <text x="{cx}" y="{cy + 69}" text-anchor="middle" font-size="12" fill="#6E6E73" data-zh="{_esc(sub_zh)}" data-en="{_esc(sub_en)}">{_esc(sub_zh)}</text>
  <text x="48" y="190" text-anchor="middle" font-size="11" fill="#AEAEB2">&lt;{c_fair:.0f}</text>
  <text x="232" y="190" text-anchor="middle" font-size="11" fill="#AEAEB2">&gt;{c_sup:.0f}</text>
</svg>
"""


def render_garmin_hrv_gauge_svg(
    hrv_7d: Optional[float],
    hrv_daily: Optional[float],
    base_low: Optional[float],
    base_high: Optional[float],
) -> str:
    cx, cy, r = 140.0, 126.0, 94.0
    segments = [
        (150.0, 206.0, "#E53935"),
        (209.0, 240.0, "#FB8C00"),
        (243.0, 347.0, "#43A047"),
        (350.0, 390.0, "#FB8C00"),
    ]
    paths = "".join(
        f'<path d="{_arc_path(cx, cy, r, a0, a1)}" fill="none" stroke="{col}" stroke-width="15" stroke-linecap="butt"/>'
        for a0, a1, col in segments
    )

    val = hrv_7d if hrv_7d is not None else hrv_daily
    status_zh, status_en, status_col = "建立基準中", "Calibrating", "#86868B"
    marker = ""

    if val is not None and base_low is not None and base_high is not None and base_high > base_low:
        span = max(4.0, base_high - base_low)
        sd_est = span / 2.0
        if val < base_low - sd_est:
            status_zh, status_en, status_col = "偏低", "Low", "#E53935"
            f = clamp((val - (base_low - 2.5 * sd_est)) / max(1.0, 1.5 * sd_est), 0.05, 0.98)
            deg = segments[0][0] + f * (segments[0][1] - segments[0][0])
        elif val < base_low:
            status_zh, status_en, status_col = "不平衡", "Unbalanced", "#FB8C00"
            f = clamp((val - (base_low - sd_est)) / max(1.0, sd_est), 0.02, 0.98)
            deg = segments[1][0] + f * (segments[1][1] - segments[1][0])
        elif val <= base_high:
            status_zh, status_en, status_col = "平衡", "Balanced", "#43A047"
            f = clamp((val - base_low) / span, 0.02, 0.98)
            deg = segments[2][0] + f * (segments[2][1] - segments[2][0])
        else:
            status_zh, status_en, status_col = "偏高", "Unbalanced", "#FB8C00"
            f = clamp((val - base_high) / max(1.0, 1.8 * sd_est), 0.05, 0.95)
            deg = segments[3][0] + f * (segments[3][1] - segments[3][0])

        ang = math.radians(deg)
        mx, my = cx + r * math.cos(ang), cy + r * math.sin(ang)
        ix, iy = cx + (r - 16.0) * math.cos(ang), cy + (r - 16.0) * math.sin(ang)
        marker = (
            f'<line x1="{ix:.2f}" y1="{iy:.2f}" x2="{mx:.2f}" y2="{my:.2f}" stroke="#1D1D1F" stroke-width="3.2" stroke-linecap="round"/>'
            f'<circle cx="{mx:.2f}" cy="{my:.2f}" r="8.5" fill="#FFFFFF" stroke="#1D1D1F" stroke-width="3.2"/>'
            f'<circle cx="{mx:.2f}" cy="{my:.2f}" r="3.6" fill="{status_col}"/>'
        )

    val_str = f"{val:.0f}" if val is not None else "--"
    if base_low is not None and base_high is not None:
        sub_zh = f"基準 {base_low:.0f}–{base_high:.0f} ms" + (f" · 昨晚 {hrv_daily:.0f}" if hrv_daily is not None else "")
        sub_en = f"Baseline {base_low:.0f}–{base_high:.0f} ms" + (f" · Last {hrv_daily:.0f}" if hrv_daily is not None else "")
    else:
        sub_zh, sub_en = "累積 7–21 天建立基準", "Building 7–21d baseline"
    return f"""
<svg viewBox="0 0 280 212" class="garmin-gauge" role="img" aria-label="HRV Status Gauge">
  {paths}
  {marker}
  <text x="{cx}" y="{cy - 24}" text-anchor="middle" font-size="11" font-weight="600" letter-spacing="0.06em" fill="#86868B" data-zh="HRV 狀態（7日均）" data-en="HRV STATUS (7D AVG)">HRV 狀態（7日均）</text>
  <text x="{cx}" y="{cy + 13}" text-anchor="middle" font-size="36" font-weight="700" fill="#1D1D1F" style="font-variant-numeric:tabular-nums">{val_str}<tspan font-size="14" font-weight="500" fill="#86868B"> ms</tspan></text>
  <rect x="{cx - 48}" y="{cy + 26}" width="96" height="24" rx="12" fill="{status_col}"/>
  <text x="{cx}" y="{cy + 42}" text-anchor="middle" font-size="12.5" font-weight="600" fill="#FFFFFF" data-zh="{_esc(status_zh)}" data-en="{_esc(status_en)}">{_esc(status_zh)}</text>
  <text x="{cx}" y="{cy + 69}" text-anchor="middle" font-size="12" fill="#6E6E73" data-zh="{_esc(sub_zh)}" data-en="{_esc(sub_en)}">{_esc(sub_zh)}</text>
  <text x="52" y="190" text-anchor="middle" font-size="11" fill="#AEAEB2" data-zh="偏低" data-en="Low">偏低</text>
  <text x="228" y="190" text-anchor="middle" font-size="11" fill="#AEAEB2" data-zh="偏高" data-en="High">偏高</text>
</svg>
"""


# ---------------------------------------------------------------------------
# 3. 連續 >= 1 km 跑段：跑步經濟性加權模型 & 跑者百分位
# ---------------------------------------------------------------------------

def _piecewise_percentile(val: float, knots: list[tuple[float, float]]) -> float:
    asc = knots[0][0] < knots[-1][0]
    if asc:
        if val <= knots[0][0]:
            return knots[0][1]
        if val >= knots[-1][0]:
            return knots[-1][1]
        for (x0, y0), (x1, y1) in zip(knots, knots[1:]):
            if x0 <= val <= x1:
                return y0 + (val - x0) / (x1 - x0) * (y1 - y0)
    else:
        if val >= knots[0][0]:
            return knots[0][1]
        if val <= knots[-1][0]:
            return knots[-1][1]
        for (x0, y0), (x1, y1) in zip(knots, knots[1:]):
            if x0 >= val >= x1:
                return y0 + (x0 - val) / (x0 - x1) * (y1 - y0)
    return 50.0


def score_running_dynamics_garmin(
    cadence_adj: Optional[float],
    gct_ms: Optional[float],
    vo_cm: Optional[float],
    vr_pct: Optional[float],
    physio_re_ml: Optional[float],
    profile: UserProfile,
) -> tuple[dict[str, float], dict[str, float], float]:
    scores: dict[str, float] = {}
    raw_weights: dict[str, float] = {}

    if vr_pct is not None:
        knots = (
            [(13.2, 2.0), (11.9, 5.0), (10.1, 30.0), (8.4, 70.0), (6.5, 95.0), (5.5, 99.0)]
            if profile.sensor_position == "waist"
            else [(11.5, 2.0), (10.1, 5.0), (8.7, 30.0), (7.5, 70.0), (6.1, 95.0), (5.2, 99.0)]
        )
        scores["vertical_ratio"] = round(_piecewise_percentile(vr_pct, knots), 1)
        raw_weights["vertical_ratio"] = 0.30

    if gct_ms is not None:
        knots = [(330.0, 2.0), (308.0, 5.0), (278.0, 30.0), (249.0, 70.0), (218.0, 95.0), (195.0, 99.0)]
        scores["gct"] = round(_piecewise_percentile(gct_ms, knots), 1)
        raw_weights["gct"] = 0.25

    if physio_re_ml is not None:
        offset = 5.0 if profile.sex == "F" else 0.0
        knots = [
            (245.0 + offset, 5.0),
            (225.0 + offset, 25.0),
            (215.0 + offset, 50.0),
            (205.0 + offset, 75.0),
            (185.0 + offset, 95.0),
            (170.0 + offset, 99.0),
        ]
        scores["physio_efficiency"] = round(_piecewise_percentile(physio_re_ml, knots), 1)
        raw_weights["physio_efficiency"] = 0.20

    if cadence_adj is not None:
        knots = [(142.0, 2.0), (151.0, 5.0), (163.0, 30.0), (174.0, 70.0), (185.0, 95.0), (195.0, 99.0)]
        scores["cadence"] = round(_piecewise_percentile(cadence_adj, knots), 1)
        raw_weights["cadence"] = 0.15

    if vo_cm is not None:
        knots = (
            [(14.2, 2.0), (13.0, 5.0), (11.0, 30.0), (9.0, 70.0), (6.8, 95.0), (5.5, 99.0)]
            if profile.sensor_position == "waist"
            else [(12.8, 2.0), (11.5, 5.0), (9.8, 30.0), (8.2, 70.0), (6.4, 95.0), (5.2, 99.0)]
        )
        scores["vertical_osc"] = round(_piecewise_percentile(vo_cm, knots), 1)
        raw_weights["vertical_osc"] = 0.10

    tot_w = sum(raw_weights.values())
    if tot_w <= 0:
        return {}, {}, 50.0

    norm_w = {k: round(w / tot_w * 100.0, 1) for k, w in raw_weights.items()}
    weighted = sum(scores[k] * raw_weights[k] for k in scores) / tot_w
    return scores, norm_w, round(clamp(weighted, 1.0, 99.0), 1)


def classify_re_ml(re_ml: Optional[float], sex: str, score_fallback: float) -> tuple[str, str, str]:
    if re_ml is not None:
        off = 5.0 if sex == "F" else 0.0
        if re_ml < 185.0 + off:
            return "菁英級", "Elite", GARMIN_COLORS["superior"]
        if re_ml < 205.0 + off:
            return "精良級", "Superior", GARMIN_COLORS["excellent"]
        if re_ml < 215.0 + off:
            return "良好級", "Good", GARMIN_COLORS["good"]
        if re_ml < 225.0 + off:
            return "中等級", "Moderate", GARMIN_COLORS["fair"]
        return "待提升", "Developing", GARMIN_COLORS["poor"]
    if score_fallback >= 95:
        return "菁英級", "Elite", GARMIN_COLORS["superior"]
    if score_fallback >= 70:
        return "精良級", "Superior", GARMIN_COLORS["excellent"]
    if score_fallback >= 35:
        return "良好級", "Good", GARMIN_COLORS["good"]
    if score_fallback >= 15:
        return "中等級", "Moderate", GARMIN_COLORS["fair"]
    return "待提升", "Developing", GARMIN_COLORS["poor"]


def extract_continuous_1km_segments(raw_recs: list[dict[str, Any]], cad_mult: float, vo_scale: float, stride_scale: float) -> list[list[dict[str, Any]]]:
    segments: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cum_dist = 0.0
    prev_ts = None

    for r in raw_recs:
        ts = r["ts"]
        dt = 1.0
        if isinstance(ts, datetime) and isinstance(prev_ts, datetime):
            diff = (ts - prev_ts).total_seconds()
            dt = diff if diff > 0 else 1.0
        prev_ts = ts

        spd = r["speed"]
        if r["dist"] is not None:
            cum_dist = r["dist"]
        elif spd is not None and spd > 0 and dt <= 10:
            cum_dist += spd * dt

        if spd is None or spd < 1.5 or dt > 5.0:
            if len(cur) >= 60 and (cur[-1]["dist"] - cur[0]["dist"]) >= 1000.0:
                segments.append(cur)
            cur = []
            continue

        cad = r["cad"] * cad_mult if (r["cad"] is not None and r["cad"] > 30) else None
        gct = r["gct"] if (r["gct"] is not None and 100 <= r["gct"] <= 450) else None
        vo_cm = (r["vo"] * vo_scale) / 10.0 if (r["vo"] is not None and 20 <= r["vo"] * vo_scale <= 200) else None
        stride_m = r["stride"] * stride_scale if (r["stride"] is not None and 0.4 <= r["stride"] * stride_scale <= 2.5) else None
        if stride_m is None and cad is not None and cad > 100:
            stride_m = (spd * 60.0) / cad
        vr_pct = (vo_cm / (stride_m * 100.0) * 100.0) if (vo_cm is not None and stride_m is not None and stride_m > 0.4) else None

        cur.append({
            "dt": min(dt, 5.0),
            "dist": cum_dist,
            "speed": spd,
            "hr": r["hr"] if (r["hr"] is not None and r["hr"] > 60) else None,
            "cad": cad,
            "gct": gct,
            "vo_cm": vo_cm,
            "stride_m": stride_m,
            "vr_pct": vr_pct,
            "power": r["power"] if (r["power"] is not None and r["power"] > 20) else None,
        })

    if len(cur) >= 60 and (cur[-1]["dist"] - cur[0]["dist"]) >= 1000.0:
        segments.append(cur)
    return segments


def analyze_segment_economy_for_run(
    run: ar.RunAnalysis,
    fit_path: Path,
    profile: UserProfile,
    rhr_fallback: float,
    vo2max_latest: Optional[float],
) -> Optional[SegmentEconomy]:
    parsed = ar.parse_fit_file(fit_path)
    raw_recs = parsed["records"]
    if not raw_recs:
        return None

    cad_mult = 2.0 if ar.normalize_cadence_series(raw_recs) else 1.0
    vo_scale = ar.normalize_vo_scale([r["vo"] for r in raw_recs if r["vo"] is not None])
    stride_scale = ar.normalize_stride_scale([r["stride"] for r in raw_recs if r["stride"] is not None])

    segs = extract_continuous_1km_segments(raw_recs, cad_mult, vo_scale, stride_scale)
    if not segs:
        return None

    best_seg = max(segs, key=lambda s: s[-1]["dist"] - s[0]["dist"])
    raw_len = best_seg[-1]["dist"] - best_seg[0]["dist"]
    if raw_len >= 1500.0:
        d_cut = best_seg[0]["dist"] + 150.0
        trimmed = [p for p in best_seg if p["dist"] >= d_cut]
        if len(trimmed) >= 60 and (trimmed[-1]["dist"] - trimmed[0]["dist"]) >= 1000.0:
            best_seg = trimmed

    seg_dist = best_seg[-1]["dist"] - best_seg[0]["dist"]
    seg_dur = sum(p["dt"] for p in best_seg[1:]) if len(best_seg) > 1 else len(best_seg)
    if seg_dur <= 0:
        return None

    def avg_field(pts: list[dict[str, Any]], key: str) -> Optional[float]:
        vals = [p[key] for p in pts if p[key] is not None]
        return (sum(vals) / len(vals)) if vals else None

    avg_spd = seg_dist / seg_dur
    avg_hr = avg_field(best_seg, "hr")
    avg_cad = avg_field(best_seg, "cad")
    avg_gct = avg_field(best_seg, "gct")
    avg_vo = avg_field(best_seg, "vo_cm")
    avg_stride = avg_field(best_seg, "stride_m")
    avg_vr = avg_field(best_seg, "vr_pct")
    avg_pwr = avg_field(best_seg, "power")

    cad_adj = (avg_cad + (profile.height_cm - 175.0) * 0.35) if avg_cad is not None else None
    pwr_w_kg = (avg_pwr / profile.weight_kg) if (avg_pwr is not None and profile.weight_kg > 25) else None

    rhr = profile.resting_hr if profile.resting_hr is not None else rhr_fallback
    pct_hrr: Optional[float] = None
    physio_re_ml: Optional[float] = None

    if avg_hr is not None and profile.max_hr > rhr + 30:
        pct_hrr = clamp((avg_hr - rhr) / (profile.max_hr - rhr), 0.30, 1.05)
        if vo2max_latest is not None and vo2max_latest > 25:
            vo2_running = 3.5 + pct_hrr * (vo2max_latest - 3.5)
            eff_spd_m_min = (avg_spd * 60.0) * (1.0 + run.weather.heat_penalty_pct / 100.0)
            if eff_spd_m_min > 80.0:
                physio_re_ml = clamp((vo2_running / eff_spd_m_min) * 1000.0, 155.0, 275.0)

    comp_scores, comp_weights, eco_score = score_running_dynamics_garmin(
        cadence_adj=cad_adj,
        gct_ms=avg_gct,
        vo_cm=avg_vo,
        vr_pct=avg_vr,
        physio_re_ml=physio_re_ml,
        profile=profile,
    )

    off = 5.0 if profile.sex == "F" else 0.0
    bio_re_ml = 238.0 + off - (eco_score / 100.0) * 58.0
    if run.native_running_economy is not None:
        est_re_ml = round(run.native_running_economy, 1)
    elif physio_re_ml is not None:
        est_re_ml = round(0.55 * bio_re_ml + 0.45 * physio_re_ml, 1)
    else:
        est_re_ml = round(bio_re_ml, 1)

    tier_zh, tier_en, tier_col = classify_re_ml(est_re_ml, profile.sex, eco_score)
    top_pct = round(max(1.0, 100.0 - eco_score), 1)

    drift_re: Optional[float] = None
    drift_gct: Optional[float] = None
    drift_vr: Optional[float] = None
    if len(best_seg) >= 120:
        mid = len(best_seg) // 2
        h1, h2 = best_seg[:mid], best_seg[mid:]
        g1, g2 = avg_field(h1, "gct"), avg_field(h2, "gct")
        v1, v2 = avg_field(h1, "vr_pct"), avg_field(h2, "vr_pct")
        if g1 and g2:
            drift_gct = round((g2 - g1) / g1 * 100.0, 2)
        if v1 and v2:
            drift_vr = round((v2 - v1) / v1 * 100.0, 2)

        c1, c2 = avg_field(h1, "cad"), avg_field(h2, "cad")
        c1_adj = (c1 + (profile.height_cm - 175.0) * 0.35) if c1 else None
        c2_adj = (c2 + (profile.height_cm - 175.0) * 0.35) if c2 else None
        _, _, s1 = score_running_dynamics_garmin(c1_adj, g1, avg_field(h1, "vo_cm"), v1, None, profile)
        _, _, s2 = score_running_dynamics_garmin(c2_adj, g2, avg_field(h2, "vo_cm"), v2, None, profile)
        drift_re = round(s2 - s1, 1)

    if raw_len >= 1500.0:
        note_zh = f"擷取最長連續穩態段 {seg_dist/1000:.2f} km（已排除起步加速段）"
        note_en = f"Longest continuous steady segment: {seg_dist/1000:.2f} km (start-up excluded)"
    else:
        note_zh = f"擷取連續跑段 {seg_dist/1000:.2f} km"
        note_en = f"Continuous segment: {seg_dist/1000:.2f} km"

    if "gct" not in comp_scores and "vertical_ratio" not in comp_scores:
        note_zh += "；此紀錄缺觸地／垂直振幅，僅以步頻與心率效率估算"
        note_en += "; GCT/VO unavailable, estimated from cadence & HR efficiency"

    return SegmentEconomy(
        activity_id=run.activity_id,
        date=run.date,
        name=run.name,
        segment_distance_m=round(seg_dist, 1),
        segment_duration_s=round(seg_dur, 1),
        avg_speed_ms=round(avg_spd, 3),
        avg_pace_str=ar.fmt_pace(avg_spd),
        avg_hr=round(avg_hr, 1) if avg_hr is not None else None,
        pct_hrr=round(pct_hrr * 100.0, 1) if pct_hrr is not None else None,
        cadence_spm=round(avg_cad, 1) if avg_cad is not None else None,
        cadence_adj_spm=round(cad_adj, 1) if cad_adj is not None else None,
        gct_ms=round(avg_gct, 1) if avg_gct is not None else None,
        vo_cm=round(avg_vo, 2) if avg_vo is not None else None,
        stride_m=round(avg_stride, 2) if avg_stride is not None else None,
        vertical_ratio_pct=round(avg_vr, 2) if avg_vr is not None else None,
        power_w_per_kg=round(pwr_w_kg, 2) if pwr_w_kg is not None else None,
        component_scores=comp_scores,
        component_weights=comp_weights,
        economy_score=eco_score,
        est_re_ml_kg_km=est_re_ml,
        re_tier_zh=tier_zh,
        re_tier_en=tier_en,
        re_color=tier_col,
        runner_percentile=eco_score,
        top_pct=top_pct,
        drift_re_score=drift_re,
        drift_gct_pct=drift_gct,
        drift_vr_pct=drift_vr,
        note_zh=note_zh,
        note_en=note_en,
    )


def summarize_economy_history(econ_list: list[SegmentEconomy]) -> dict[str, Any]:
    if not econ_list:
        return {"latest": None, "history": [], "prev_avg_score": None, "prev_avg_re_ml": None, "score_delta": None, "re_ml_delta": None}
    latest = econ_list[-1]
    prev = econ_list[:-1]
    if not prev:
        return {
            "latest": asdict(latest),
            "history": [asdict(x) for x in econ_list],
            "prev_avg_score": None,
            "prev_avg_re_ml": None,
            "score_delta": None,
            "re_ml_delta": None,
            "count": 1,
        }
    prev_score = sum(x.economy_score for x in prev) / len(prev)
    prev_mls = [x.est_re_ml_kg_km for x in prev if x.est_re_ml_kg_km is not None]
    prev_ml = (sum(prev_mls) / len(prev_mls)) if prev_mls else None
    return {
        "latest": asdict(latest),
        "history": [asdict(x) for x in econ_list],
        "prev_avg_score": round(prev_score, 1),
        "prev_avg_re_ml": round(prev_ml, 1) if prev_ml is not None else None,
        "score_delta": round(latest.economy_score - prev_score, 1),
        "re_ml_delta": round(latest.est_re_ml_kg_km - prev_ml, 1) if (latest.est_re_ml_kg_km is not None and prev_ml is not None) else None,
        "count": len(econ_list),
    }


# ---------------------------------------------------------------------------
# 4. VDOT + Cameron + 個人斜率 Riegel：全距離預測 & PB 對比
# ---------------------------------------------------------------------------

def vdot_from_race(dist_m: float, time_sec: float) -> float:
    t_min = time_sec / 60.0
    v = dist_m / t_min
    vo2 = -4.60 + 0.182258 * v + 0.000104 * v * v
    pct = 0.8 + 0.1894393 * math.exp(-0.012778 * t_min) + 0.2989558 * math.exp(-0.1932605 * t_min)
    return vo2 / pct


def time_sec_from_vdot(dist_m: float, target_vdot: float) -> float:
    lo, hi = 1.5, 480.0
    for _ in range(55):
        mid = (lo + hi) / 2.0
        if vdot_from_race(dist_m, mid * 60.0) > target_vdot:
            lo = mid
        else:
            hi = mid
    return ((lo + hi) / 2.0) * 60.0


def cameron_predict_sec(d1_m: float, t1_sec: float, d2_m: float) -> float:
    def f(x: float) -> float:
        return 13.49681 - 0.000030363 * x + 835.7114 / (x ** 0.7905)
    return t1_sec * (d2_m / d1_m) * (f(d1_m) / f(d2_m))


def riegel_predict_sec(d1_m: float, t1_sec: float, d2_m: float, k: float = 1.06) -> float:
    return t1_sec * ((d2_m / d1_m) ** k)


def detect_best_efforts_from_fits(fit_dir: Path, meta_map: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    best: dict[str, dict[str, Any]] = {}
    targets = [(k, d) for k, _, _, d in RACE_DISTANCES]

    for aid, meta in meta_map.items():
        fit_path = fit_dir / f"{aid}.zip"
        if not fit_path.exists():
            continue
        try:
            parsed = ar.parse_fit_file(fit_path)
        except Exception:
            continue

        pts: list[tuple[float, float]] = []
        cum_d = 0.0
        cum_t = 0.0
        prev_ts = None
        for r in parsed["records"]:
            ts = r["ts"]
            dt = 1.0
            if isinstance(ts, datetime) and isinstance(prev_ts, datetime):
                diff = (ts - prev_ts).total_seconds()
                if 0 < diff <= 10:
                    dt = diff
            prev_ts = ts
            spd = r["speed"]
            if r["dist"] is not None:
                cum_d = r["dist"]
            elif spd is not None and spd > 0:
                cum_d += spd * dt
            if spd is None or spd < 0.8:
                continue
            if pts:
                cum_t += dt
            pts.append((cum_d, cum_t))

        if len(pts) < 30:
            continue
        total_d = pts[-1][0] - pts[0][0]
        run_date = str(meta.get("startTimeLocal") or "")[:10]

        for key, dist_m in targets:
            if total_d < dist_m * 0.995:
                continue
            left = 0
            best_t = None
            for right in range(1, len(pts)):
                while left < right and (pts[right][0] - pts[left + 1][0]) >= dist_m:
                    left += 1
                span_d = pts[right][0] - pts[left][0]
                if span_d >= dist_m:
                    span_t = pts[right][1] - pts[left][1]
                    est_t = span_t * (dist_m / span_d)
                    if est_t > 0 and (best_t is None or est_t < best_t):
                        best_t = est_t
            if best_t is not None:
                if key not in best or best_t < best[key]["sec"]:
                    best[key] = {"sec": round(best_t, 1), "date": run_date}
    return best


def build_race_predictions_and_pb(
    profile: UserProfile,
    vo2max_latest: Optional[float],
    latest_econ_ml: Optional[float],
    fit_pbs: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    g_5k = parse_time_str(profile.garmin_predictions.get("5k"))
    g_10k = parse_time_str(profile.garmin_predictions.get("10k"))
    g_hm = parse_time_str(profile.garmin_predictions.get("21.1k"))
    g_fm = parse_time_str(profile.garmin_predictions.get("42.2k"))

    has_garmin = any(x is not None for x in (g_5k, g_10k, g_hm, g_fm))
    fitted_k: Optional[float] = None
    k_short = 1.06
    runner_type_zh, runner_type_en = "速度耐力均衡", "Balanced Profile"

    if has_garmin:
        pairs = [(d, t) for d, t in ((5000.0, g_5k), (10000.0, g_10k), (21097.5, g_hm), (42195.0, g_fm)) if t is not None]
        if len(pairs) >= 2:
            xs = [math.log(d) for d, _ in pairs]
            ys = [math.log(t) for _, t in pairs]
            mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
            denom = sum((x - mx) ** 2 for x in xs)
            if denom > 0:
                fitted_k = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom
                k_short = clamp(1.06 + 0.35 * (fitted_k - 1.06), 1.045, 1.085)
                if fitted_k >= 1.085:
                    runner_type_zh, runner_type_en = "偏速度型", "Speed-Oriented"
                elif fitted_k <= 1.055:
                    runner_type_zh, runner_type_en = "偏耐力型", "Endurance-Oriented"

        if g_5k is None:
            ref_d, ref_t = pairs[0]
            ref_vdot = vdot_from_race(ref_d, ref_t)
            g_5k = time_sec_from_vdot(5000.0, ref_vdot)

        vdot_5k = vdot_from_race(5000.0, g_5k)
        source_note_zh = "以 Garmin 預測 5K 為主錨點，結合 VDOT、Cameron 與個人疲勞斜率推算 1500m／3000m"
        source_note_en = "Anchored on Garmin 5K forecast; 1500m & 3000m fused via VDOT, Cameron & personal Riegel slope"
    else:
        base_vo2 = vo2max_latest if vo2max_latest is not None else 45.0
        re_factor = 1.0
        if latest_econ_ml is not None:
            ref_ml = 212.0 if profile.sex == "F" else 207.0
            re_factor = clamp(ref_ml / latest_econ_ml, 0.90, 1.08)
        vdot_5k = clamp(base_vo2 * 0.92 * re_factor, 28.0, 82.0)
        g_5k = time_sec_from_vdot(5000.0, vdot_5k)
        source_note_zh = "尚未輸入 Garmin 預測時間，暫依 VO2 Max 與跑步經濟性推估（可透過 --setup-profile 填入）"
        source_note_en = "Estimated from VO2 Max & Running Economy (add Garmin forecasts via --setup-profile)"

    rows: list[dict[str, Any]] = []
    for key, label_zh, label_en, dist_m in RACE_DISTANCES:
        t_vdot = time_sec_from_vdot(dist_m, vdot_5k)
        t_cam = cameron_predict_sec(5000.0, g_5k, dist_m)
        t_rieg = riegel_predict_sec(5000.0, g_5k, dist_m, k=k_short if dist_m < 5000.0 else (fitted_k or 1.06))

        if key == "5k" and has_garmin and parse_time_str(profile.garmin_predictions.get("5k")):
            pred_sec = g_5k
            method_zh, method_en = "Garmin 原生預測", "Garmin Forecast"
        elif key == "10k" and g_10k is not None:
            pred_sec = g_10k
            method_zh, method_en = "Garmin 原生預測", "Garmin Forecast"
        elif key == "21.1k" and g_hm is not None:
            pred_sec = g_hm
            method_zh, method_en = "Garmin 原生預測", "Garmin Forecast"
        elif key == "42.2k" and g_fm is not None:
            pred_sec = g_fm
            method_zh, method_en = "Garmin 原生預測", "Garmin Forecast"
        elif dist_m < 5000.0:
            pred_sec = 0.50 * t_vdot + 0.30 * t_cam + 0.20 * t_rieg
            method_zh = f"VDOT {fmt_duration_sec(t_vdot)} · Cam {fmt_duration_sec(t_cam)} · Rieg {fmt_duration_sec(t_rieg)}"
            method_en = method_zh
        else:
            pred_sec = 0.55 * t_vdot + 0.45 * t_cam
            method_zh, method_en = "VDOT + Cameron 推估", "VDOT + Cameron Est."

        pb_manual = parse_time_str(profile.personal_bests.get(key))
        pb_fit = fit_pbs.get(key)
        pb_sec: Optional[float] = None
        pb_src_zh = pb_src_en = ""
        if pb_manual is not None and pb_fit is not None:
            if pb_manual <= pb_fit["sec"]:
                pb_sec, pb_src_zh, pb_src_en = pb_manual, "手動", "Manual"
            else:
                pb_sec, pb_src_zh, pb_src_en = pb_fit["sec"], pb_fit["date"], pb_fit["date"]
        elif pb_manual is not None:
            pb_sec, pb_src_zh, pb_src_en = pb_manual, "手動", "Manual"
        elif pb_fit is not None:
            pb_sec, pb_src_zh, pb_src_en = pb_fit["sec"], pb_fit["date"], pb_fit["date"]

        gap_sec: Optional[float] = None
        gap_pct: Optional[float] = None
        pb_status_zh, pb_status_en = "未紀錄", "No PB"
        if pb_sec is not None:
            gap_sec = round(pred_sec - pb_sec, 1)
            gap_pct = round(gap_sec / pb_sec * 100.0, 2)
            if gap_sec <= -3.0:
                pb_status_zh = f"快 {fmt_duration_sec(abs(gap_sec))} · 可望破 PB"
                pb_status_en = f"-{fmt_duration_sec(abs(gap_sec))} · PB Ready"
            elif abs(gap_sec) < 3.0 or gap_pct <= 1.5:
                pb_status_zh, pb_status_en = "逼近 PB", "Near PB"
            else:
                pb_status_zh = f"+{fmt_duration_sec(gap_sec)} ({gap_pct:+.1f}%)"
                pb_status_en = f"+{fmt_duration_sec(gap_sec)} ({gap_pct:+.1f}%)"

        rows.append({
            "key": key,
            "label": label_zh,
            "label_zh": label_zh,
            "label_en": label_en,
            "dist_m": dist_m,
            "pred_sec": round(pred_sec, 1),
            "pred_str": fmt_duration_sec(pred_sec),
            "pred_pace": fmt_pace_from_sec(dist_m, pred_sec),
            "method_zh": method_zh,
            "method_en": method_en,
            "pb_sec": pb_sec,
            "pb_str": fmt_duration_sec(pb_sec),
            "pb_pace": fmt_pace_from_sec(dist_m, pb_sec) if pb_sec else "-",
            "pb_source_zh": pb_src_zh,
            "pb_source_en": pb_src_en,
            "gap_sec": gap_sec,
            "gap_pct": gap_pct,
            "pb_status_zh": pb_status_zh,
            "pb_status_en": pb_status_en,
        })

    return {
        "has_garmin_input": has_garmin,
        "source_note_zh": source_note_zh,
        "source_note_en": source_note_en,
        "vdot_anchor": round(vdot_5k, 1),
        "fitted_fatigue_k": round(fitted_k, 4) if fitted_k is not None else None,
        "short_k_used": round(k_short, 4),
        "runner_type_zh": runner_type_zh,
        "runner_type_en": runner_type_en,
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# 5. 跑力指數（40–100 量表＋4 維度＋同齡分性別百分位）
# ---------------------------------------------------------------------------

def _vdot_to_index_scale(vdot: float) -> float:
    return round(clamp(40.0 + (vdot - 25.0) * (60.0 / 53.0), 40.0, 100.0), 1)


def extract_best_45s_speed_from_fits(fit_dir: Path, meta_map: dict[str, dict[str, Any]], ref_date: date) -> Optional[float]:
    cutoff = ref_date - timedelta(days=41)
    best_spd: Optional[float] = None
    for aid, meta in meta_map.items():
        ds = str(meta.get("startTimeLocal") or "")[:10]
        if len(ds) != 10:
            continue
        try:
            d = date.fromisoformat(ds)
        except ValueError:
            continue
        if not (cutoff <= d <= ref_date):
            continue
        fit_path = fit_dir / f"{aid}.zip"
        if not fit_path.exists():
            continue
        try:
            parsed = ar.parse_fit_file(fit_path)
        except Exception:
            continue
        spds = [r["speed"] for r in parsed["records"] if r["speed"] is not None and 1.0 <= r["speed"] <= 10.5]
        if len(spds) < 45:
            continue
        window_sum = sum(spds[:45])
        mx = window_sum / 45.0
        for i in range(45, len(spds)):
            window_sum += spds[i] - spds[i - 45]
            mx = max(mx, window_sum / 45.0)
        if best_spd is None or mx > best_spd:
            best_spd = mx
    return best_spd


def compute_running_index(
    ref_date_str: str,
    profile: UserProfile,
    ctl: float,
    vo2max_latest: Optional[float],
    race_pred: dict[str, Any],
    main_runs: list[ar.RunAnalysis],
    fit_dir: Path,
    meta_map: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    ref_d = date.fromisoformat(ref_date_str)
    cutoff_42d = ref_d - timedelta(days=41)
    recent_runs = [r for r in main_runs if len(r.date) == 10 and date.fromisoformat(r.date) >= cutoff_42d]

    vdot_ref = float(race_pred.get("vdot_anchor") or 42.0)

    # 1. Speed (最大速度)
    vo2_for_speed = vo2max_latest if vo2max_latest is not None else vdot_ref
    speed_vdot = 0.60 * vo2_for_speed + 0.40 * vdot_ref
    score_speed = _vdot_to_index_scale(speed_vdot)

    # 2. Endurance (乳酸閾值耐力)
    row_10k = next((x for x in race_pred["rows"] if x["key"] == "10k"), None)
    t_10k_vdot = vdot_from_race(10000.0, row_10k["pred_sec"]) if row_10k else vdot_ref
    score_endurance = _vdot_to_index_scale(t_10k_vdot)
    t_vo2 = t_10k_vdot * 0.88
    disc = 0.182258 ** 2 + 4.0 * 0.000104 * (4.60 + t_vo2)
    t_spd_ms = ((-0.182258 + math.sqrt(max(0.0, disc))) / (2.0 * 0.000104)) / 60.0
    threshold_pace_str = ar.fmt_pace(t_spd_ms)

    # 3. Base (基礎有氧耐力)
    row_fm = next((x for x in race_pred["rows"] if x["key"] == "42.2k"), None)
    fm_vdot = vdot_from_race(42195.0, row_fm["pred_sec"]) if row_fm else vdot_ref * 0.94
    max_long_km = max((r.distance_km for r in recent_runs), default=0.0)
    vol_bonus = clamp((ctl - 15.0) * 0.18, -4.0, 4.0) + clamp((max_long_km - 10.0) * 0.25, -3.0, 3.0)
    score_base = round(clamp(_vdot_to_index_scale(fm_vdot) + vol_bonus, 40.0, 100.0), 1)
    b_vo2 = vdot_ref * 0.72
    disc_b = 0.182258 ** 2 + 4.0 * 0.000104 * (4.60 + b_vo2)
    base_spd_ms = ((-0.182258 + math.sqrt(max(0.0, disc_b))) / (2.0 * 0.000104)) / 60.0
    aerobic_pace_str = ar.fmt_pace(base_spd_ms)

    # 4. Sprint (無氧衝刺)
    best_45s = extract_best_45s_speed_from_fits(fit_dir, meta_map, ref_d)
    if best_45s is not None:
        score_sprint = round(clamp(40.0 + (best_45s - 2.6) * (60.0 / 3.9), 40.0, 100.0), 1)
        sprint_pace_str = ar.fmt_pace(best_45s)
    else:
        row_1500 = next((x for x in race_pred["rows"] if x["key"] == "1500m"), None)
        s_vdot = vdot_from_race(1500.0, row_1500["pred_sec"]) if row_1500 else vdot_ref
        score_sprint = _vdot_to_index_scale(s_vdot)
        sprint_pace_str = row_1500["pred_pace"] if row_1500 else "-"

    total_index = round(0.30 * score_base + 0.30 * score_endurance + 0.25 * score_speed + 0.15 * score_sprint, 1)

    if total_index >= 88:
        level_zh, level_en = "菁英跑者", "Elite"
    elif total_index >= 78:
        level_zh, level_en = "進階高手", "Advanced"
    elif total_index >= 68:
        level_zh, level_en = "熟練跑者", "Proficient"
    elif total_index >= 56:
        level_zh, level_en = "規律跑者", "Regular"
    else:
        level_zh, level_en = "建量成長", "Building"

    # 年齡段＋性別前多少%（將跑力指數換算等效 VO2 對照 Cooper/Garmin 同齡常模）
    equiv_vdot = 25.0 + (total_index - 40.0) * (53.0 / 60.0)
    equiv_vo2 = equiv_vdot / 0.92
    age_cls = classify_vo2_garmin(equiv_vo2, profile.sex, profile.age)
    age_top_pct = float(age_cls["top_pct"] or 50.0)
    age_bracket = str(age_cls["bracket"])
    sex_zh = "男性" if profile.sex == "M" else "女性"
    sex_en = "M" if profile.sex == "M" else "F"

    dims = {
        "base": {
            "name_zh": "基礎有氧", "name_en": "Aerobic Base",
            "score": score_base,
            "metric_zh": f"有氧配速 {aerobic_pace_str}/km", "metric_en": f"Aerobic {aerobic_pace_str}/km",
        },
        "endurance": {
            "name_zh": "乳酸耐力", "name_en": "Threshold",
            "score": score_endurance,
            "metric_zh": f"閾值配速 {threshold_pace_str}/km", "metric_en": f"Threshold {threshold_pace_str}/km",
        },
        "speed": {
            "name_zh": "最大速度", "name_en": "VO2 Speed",
            "score": score_speed,
            "metric_zh": f"VO2 Max {vo2_for_speed:.1f}", "metric_en": f"VO2 Max {vo2_for_speed:.1f}",
        },
        "sprint": {
            "name_zh": "無氧衝刺", "name_en": "Sprint",
            "score": score_sprint,
            "metric_zh": f"45s 極速 {sprint_pace_str}/km", "metric_en": f"45s Peak {sprint_pace_str}/km",
        },
    }
    weakest = min(dims.values(), key=lambda x: x["score"])
    strongest = max(dims.values(), key=lambda x: x["score"])

    return {
        "index": total_index,
        "level_zh": level_zh,
        "level_en": level_en,
        "age_bracket": age_bracket,
        "age_percentile": age_cls["percentile"],
        "age_top_pct": age_top_pct,
        "age_rank_zh": f"{age_bracket}歲{sex_zh} · 前 {age_top_pct:.0f}%",
        "age_rank_en": f"Top {age_top_pct:.0f}% · {sex_en} {age_bracket}",
        "age_tier_zh": age_cls["tier_zh"],
        "age_tier_en": age_cls["tier_en"],
        "age_tier_color": age_cls["color"],
        "threshold_pace": threshold_pace_str,
        "aerobic_pace": aerobic_pace_str,
        "sprint_pace": sprint_pace_str,
        "dimensions": dims,
        "strongest_zh": strongest["name_zh"],
        "strongest_en": strongest["name_en"],
        "weakest_zh": weakest["name_zh"],
        "weakest_en": weakest["name_en"],
        "window_runs": len(recent_runs),
    }


compute_coros_running_fitness = compute_running_index


# ---------------------------------------------------------------------------
# 6. 全年總計（YTD）＋ 近 28 天 vs 上一個 28 天對比
# ---------------------------------------------------------------------------

def compute_ytd_and_28d_comparison(
    ref_date_str: str,
    meta_map: dict[str, dict[str, Any]],
    main_runs: list[ar.RunAnalysis],
    statuses: list[Any],
) -> dict[str, Any]:
    ref_d = date.fromisoformat(ref_date_str)
    ytd_start = date(ref_d.year, 1, 1)
    cur_start = ref_d - timedelta(days=27)
    prev_start = ref_d - timedelta(days=55)
    prev_end = ref_d - timedelta(days=28)

    def agg_meta(d0: date, d1: date) -> dict[str, Any]:
        dist_km = 0.0
        dur_min = 0.0
        cnt = 0
        earliest: Optional[str] = None
        for m in meta_map.values():
            if not ar.is_running_activity(m):
                continue
            ds = str(m.get("startTimeLocal") or "")[:10]
            if len(ds) != 10:
                continue
            try:
                d = date.fromisoformat(ds)
            except ValueError:
                continue
            if d0 <= d <= d1:
                dist_m = ar.num_or_none(m.get("distance")) or 0.0
                dur_s = ar.num_or_none(m.get("duration")) or 0.0
                dist_km += dist_m / 1000.0
                dur_min += dur_s / 60.0
                cnt += 1
                if earliest is None or ds < earliest:
                    earliest = ds
        avg_spd = (dist_km * 1000.0) / (dur_min * 60.0) if (dist_km > 0 and dur_min > 0) else None
        return {
            "distance_km": round(dist_km, 2),
            "duration_min": round(dur_min, 1),
            "duration_zh": fmt_hours_mins_zh(dur_min),
            "duration_en": fmt_hours_mins_en(dur_min),
            "run_count": cnt,
            "avg_pace": ar.fmt_pace(avg_spd),
            "earliest_date": earliest,
        }

    ytd = agg_meta(ytd_start, ref_d)
    cur_m = agg_meta(cur_start, ref_d)
    prev_m = agg_meta(prev_start, prev_end)

    def avg_ef(d0: date, d1: date) -> Optional[float]:
        vals = [
            r.weather_adj_ef for r in main_runs
            if r.weather_adj_ef is not None and len(r.date) == 10 and d0 <= date.fromisoformat(r.date) <= d1
        ]
        return round(sum(vals) / len(vals), 3) if vals else None

    cur_ef = avg_ef(cur_start, ref_d)
    prev_ef = avg_ef(prev_start, prev_end)

    def avg_vo2(d0: date, d1: date) -> Optional[float]:
        vals = [
            s.vo2max_latest for s in statuses
            if s.vo2max_latest is not None and d0 <= date.fromisoformat(s.date) <= d1
        ]
        return round(sum(vals) / len(vals), 1) if vals else None

    cur_vo2 = avg_vo2(cur_start, ref_d)
    prev_vo2 = avg_vo2(prev_start, prev_end)

    def pct_delta(cur: Optional[float], prev: Optional[float]) -> Optional[float]:
        if cur is None or prev is None or prev == 0:
            return None
        return round((cur - prev) / prev * 100.0, 1)

    return {
        "year": ref_d.year,
        "ytd": ytd,
        "cur_range": f"{cur_start.isoformat()} ~ {ref_d.isoformat()}",
        "prev_range": f"{prev_start.isoformat()} ~ {prev_end.isoformat()}",
        "cur_28d": {**cur_m, "avg_ef": cur_ef, "avg_vo2": cur_vo2},
        "prev_28d": {**prev_m, "avg_ef": prev_ef, "avg_vo2": prev_vo2},
        "deltas": {
            "distance_km": round(cur_m["distance_km"] - prev_m["distance_km"], 2),
            "distance_pct": pct_delta(cur_m["distance_km"], prev_m["distance_km"]),
            "duration_min": round(cur_m["duration_min"] - prev_m["duration_min"], 1),
            "duration_pct": pct_delta(cur_m["duration_min"], prev_m["duration_min"]),
            "ef_diff": round(cur_ef - prev_ef, 3) if (cur_ef is not None and prev_ef is not None) else None,
            "ef_pct": pct_delta(cur_ef, prev_ef),
            "vo2_diff": round(cur_vo2 - prev_vo2, 1) if (cur_vo2 is not None and prev_vo2 is not None) else None,
        },
    }