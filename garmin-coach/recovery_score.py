from __future__ import annotations

import argparse
import csv
import json
import statistics
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Optional


@dataclass
class DailyRecord:
    date: str
    training_load: float = 0.0
    vo2max: Optional[float] = None
    hrv: Optional[float] = None
    rhr: Optional[float] = None
    sleep_score: Optional[float] = None
    stress_avg: Optional[float] = None


@dataclass
class DailyRecovery:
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
    vo2max_trend: str                # rising | stable | falling | insufficient
    vo2max_note: str
    recovery_score: Optional[float]
    raw_score: Optional[float]
    level_code: str                  # Prime | Primed | Recovering | Strained | Rest | Calibrating
    level_zh: str
    confidence: str                  # HIGH | MEDIUM | LOW
    hard_override: bool
    illness_alert: bool
    alert_reason: str
    breakdown: dict[str, float]
    weights_used: dict[str, float]
    advice: str


def clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, v))


def z_to_score(z: float, center: float = 75.0, scale: float = 15.0) -> float:
    return clamp(center + z * scale)


def acwr_to_score(acwr: float) -> float:
    """恢復視角：<=1.0 較新鮮；1.3 以上進入警戒；>1.5 高風險。"""
    if acwr <= 1.0:
        return 95.0
    if acwr <= 1.3:
        return 95.0 - (acwr - 1.0) / 0.3 * 15.0
    if acwr <= 1.5:
        return 80.0 - (acwr - 1.3) / 0.2 * 30.0
    return clamp(50.0 - (acwr - 1.5) / 0.3 * 35.0, 10.0, 50.0)


def linear_slope(points: list[tuple[float, float]]) -> Optional[float]:
    if len(points) < 3:
        return None
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    x_mean = sum(xs) / len(xs)
    y_mean = sum(ys) / len(ys)
    num = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys))
    den = sum((x - x_mean) ** 2 for x in xs)
    if den <= 1e-9:
        return 0.0
    return num / den


def compute_vo2_trend(
    ordered: list[DailyRecord], i: int
) -> tuple[Optional[float], str, str, Optional[float]]:
    """回傳 (變化值, 趨勢標籤, 說明, 14天斜率變化或None)。跨距滿 14 天才做 28 天外推。"""
    window_start = max(0, i - 27)
    raw_pts = [
        (date.fromisoformat(ordered[j].date), ordered[j].vo2max)
        for j in range(window_start, i + 1)
        if ordered[j].vo2max is not None
    ]
    if len(raw_pts) < 2:
        return None, "insufficient", "近 28 天有效 VO2 Max 少於 2 筆", None

    d0 = raw_pts[0][0]
    span_days = (raw_pts[-1][0] - d0).days
    if len(raw_pts) >= 3 and span_days >= 14:
        pts = [(float((d - d0).days), float(v)) for d, v in raw_pts if v is not None]
        slope_per_day = linear_slope(pts)
        if slope_per_day is None:
            return None, "insufficient", "資料點不足", None
        chg_28d = round(slope_per_day * 28.0, 2)
        chg_14d = slope_per_day * 14.0
        if chg_28d >= 0.5:
            trend = "rising"
        elif chg_28d <= -0.5:
            trend = "falling"
        else:
            trend = "stable"
        return chg_28d, trend, f"依 {len(raw_pts)} 筆（跨距 {span_days} 天）線性估算 28 天變化", chg_14d

    raw_diff = round(float(raw_pts[-1][1]) - float(raw_pts[0][1]), 2)
    return raw_diff, "insufficient", f"近 28 天跨距僅 {span_days} 天（滿 14 天才外推；目前首尾差 {raw_diff:+.2f}）", None


def compute_baseline(
    values_all: list[Optional[float]], i: int, min_std: float
) -> tuple[Optional[float], Optional[float]]:
    """優先用 [i-34, i-6) 避免近一週疲勞污染基準帶；不足 7 筆則退回 [i-28, i)。"""
    base = [v for v in values_all[max(0, i - 34) : max(0, i - 6)] if v is not None]
    if len(base) < 7:
        base = [v for v in values_all[max(0, i - 28) : i] if v is not None]
    if len(base) < 7:
        return None, None
    mean = sum(base) / len(base)
    std = max(statistics.pstdev(base), min_std)
    return mean, std


def classify_level(score: float) -> tuple[str, str]:
    if score >= 80:
        return "Prime", "極佳"
    if score >= 60:
        return "Primed", "良好"
    if score >= 40:
        return "Recovering", "恢復中"
    if score >= 20:
        return "Strained", "疲勞"
    return "Rest", "休息"


def build_advice(
    level_code: str,
    hard_override: bool,
    illness_alert: bool,
    acwr: Optional[float],
    sleep_score: Optional[float],
    hrv_daily: Optional[float],
    hrv_base_low: Optional[float],
) -> str:
    if illness_alert:
        return "連續 2 天出現疲勞／免疫警示，今天建議完全休息、補水與早睡，觀察明天 RHR 與 HRV 是否回穩。"
    if hard_override:
        if acwr is not None and acwr > 1.5:
            return "近期急性負荷偏高（ACWR > 1.5），今天強制降階為休息或輕鬆伸展，避免過度負荷。"
        return "單日指標觸發保護機制（例如昨晚 HRV 顯著低於基準），今天建議只做輕鬆恢復跑或休息。"

    if level_code == "Prime":
        return "恢復狀態極佳，適合安排間歇跑、節奏跑、閾值訓練或長距離品質課表。"
    if level_code == "Primed":
        if sleep_score is not None and sleep_score < 70:
            return "整體狀態良好但昨晚睡眠偏短，可維持一般有氧或穩態跑，高強度組數建議略微收斂。"
        return "恢復良好，適合執行中強度有氧、穩態跑或照原訂課表推進。"
    if level_code == "Recovering":
        return "身體仍在恢復中，建議降階為 Zone 2 輕鬆跑（縮短 20–30% 距離）或動態恢復。"
    if level_code == "Strained":
        return "累積疲勞偏高，避免高強度訓練，建議改為低衝擊散步、伸展或輕鬆騎行。"
    if level_code == "Rest":
        return "建議強制休息並留意睡眠債與身體不適，確認指標回升後再恢復訓練。"
    if hrv_daily is not None and hrv_base_low is not None and hrv_daily < hrv_base_low:
        return "累積資料校準中，昨晚 HRV 略低於暫定基準，先以輕鬆強度為主。"
    return "數據校準中，先持續配戴手錶累積至少 7 天基準資料。"


def parse_opt_float(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    text = value.strip()
    if text == "" or text.lower() in {"none", "null", "na", "nan"}:
        return None
    return float(text)


def load_records_from_csv(csv_path: Path) -> list[DailyRecord]:
    records: list[DailyRecord] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            records.append(
                DailyRecord(
                    date=row["date"].strip(),
                    training_load=parse_opt_float(row.get("training_load")) or 0.0,
                    vo2max=parse_opt_float(row.get("vo2max")),
                    hrv=parse_opt_float(row.get("hrv")),
                    rhr=parse_opt_float(row.get("rhr")),
                    sleep_score=parse_opt_float(row.get("sleep_score")),
                    stress_avg=parse_opt_float(row.get("stress_avg")),
                )
            )
    return sorted(records, key=lambda r: r.date)


def analyze_recovery(records: list[DailyRecord]) -> list[DailyRecovery]:
    if not records:
        raise ValueError("CSV 裡沒有任何資料。")

    init_slice = records[: min(7, len(records))]
    init_avg = sum(r.training_load for r in init_slice) / len(init_slice)
    atl_prev = init_avg
    ctl_prev = init_avg

    hrv_all = [r.hrv for r in records]
    rhr_all = [r.rhr for r in records]
    stress_all = [r.stress_avg for r in records]

    last_vo2: Optional[float] = None
    consecutive_warning = 0
    results: list[DailyRecovery] = []

    for i, r in enumerate(records):
        atl = atl_prev + (r.training_load - atl_prev) / 7.0
        ctl = ctl_prev + (r.training_load - ctl_prev) / 42.0
        tsb = ctl_prev - atl_prev
        acwr = (atl / ctl) if ctl >= 5.0 else None
        atl_prev, ctl_prev = atl, ctl

        if r.vo2max is not None:
            last_vo2 = r.vo2max

        vo2_chg, vo2_trend, vo2_note, vo2_14d_slope = compute_vo2_trend(records, i)

        hrv_recent = [v for v in hrv_all[max(0, i - 6) : i + 1] if v is not None]
        hrv_7d = round(sum(hrv_recent) / len(hrv_recent), 1) if len(hrv_recent) >= 3 else None

        sleep_recent = [x.sleep_score for x in records[max(0, i - 2) : i + 1] if x.sleep_score is not None]
        sleep_3d = round(sum(sleep_recent) / len(sleep_recent), 1) if sleep_recent else None

        hrv_mean, hrv_std = compute_baseline(hrv_all, i, min_std=3.0)
        rhr_mean, rhr_std = compute_baseline(rhr_all, i, min_std=1.5)
        stress_mean, stress_std = compute_baseline(stress_all, i, min_std=3.0)

        hrv_base_low = round(hrv_mean - hrv_std, 1) if hrv_mean is not None and hrv_std is not None else None
        hrv_base_high = round(hrv_mean + hrv_std, 1) if hrv_mean is not None and hrv_std is not None else None
        rhr_base_low = round(rhr_mean - rhr_std, 1) if rhr_mean is not None and rhr_std is not None else None
        rhr_base_high = round(rhr_mean + rhr_std, 1) if rhr_mean is not None and rhr_std is not None else None

        # 加權指標計算（缺漏欄位自動重新分配權重）
        components: list[tuple[str, float, float]] = []
        breakdown: dict[str, float] = {}

        if r.sleep_score is not None:
            s = clamp(r.sleep_score)
            components.append(("sleep", s, 0.30))
            breakdown["sleep"] = round(s, 1)

        if hrv_7d is not None and hrv_mean is not None and hrv_std is not None:
            z = (hrv_7d - hrv_mean) / hrv_std
            s = z_to_score(z)
            components.append(("hrv_7d", s, 0.25))
            breakdown["hrv_7d"] = round(s, 1)

        if acwr is not None:
            s = acwr_to_score(acwr)
            components.append(("load_acwr", s, 0.20))
            breakdown["load_acwr"] = round(s, 1)

        if sleep_3d is not None:
            s = clamp(sleep_3d)
            components.append(("sleep_3d", s, 0.10))
            breakdown["sleep_3d"] = round(s, 1)

        rhr_stress_parts: list[float] = []
        if r.rhr is not None and rhr_mean is not None and rhr_std is not None:
            rhr_stress_parts.append(z_to_score(-(r.rhr - rhr_mean) / rhr_std))
        stress_recent = [v for v in stress_all[max(0, i - 2) : i + 1] if v is not None]
        if len(stress_recent) >= 2 and stress_mean is not None and stress_std is not None:
            s_avg = sum(stress_recent) / len(stress_recent)
            rhr_stress_parts.append(z_to_score(-(s_avg - stress_mean) / stress_std))
        if rhr_stress_parts:
            s = sum(rhr_stress_parts) / len(rhr_stress_parts)
            components.append(("rhr_stress", s, 0.10))
            breakdown["rhr_stress"] = round(s, 1)

        if vo2_14d_slope is not None:
            s = clamp(75.0 + vo2_14d_slope * 20.0)
            components.append(("vo2max_trend", s, 0.05))
            breakdown["vo2max_trend"] = round(s, 1)

        total_w = sum(w for _, _, w in components)
        if total_w < 0.40:
            raw_score = None
            final_score = None
            confidence = "LOW"
            weights_used: dict[str, float] = {}
        else:
            raw_score = round(sum(s * w for _, s, w in components) / total_w, 1)
            weights_used = {name: round(w / total_w * 100.0, 1) for name, _, w in components}
            confidence = "HIGH" if total_w >= 0.85 else ("MEDIUM" if total_w >= 0.60 else "LOW")

        # Hard Override 防呆規則 + 連續 2 天疲勞／生病早期預警雷達
        hrv_night_z = (
            (r.hrv - hrv_mean) / hrv_std
            if (r.hrv is not None and hrv_mean is not None and hrv_std is not None)
            else None
        )
        rhr_delta = (
            (r.rhr - rhr_mean)
            if (r.rhr is not None and rhr_mean is not None)
            else None
        )

        warning_flags = 0
        if rhr_delta is not None and rhr_delta >= 3.0:
            warning_flags += 1
        if hrv_night_z is not None and hrv_night_z <= -1.0:
            warning_flags += 1
        if r.sleep_score is not None and r.sleep_score < 68.0:
            warning_flags += 1

        warning_today = (
            hrv_night_z is not None and hrv_night_z <= -1.0 and warning_flags >= 2
        )
        consecutive_warning = (consecutive_warning + 1) if warning_today else 0
        illness_alert = consecutive_warning >= 2

        reasons: list[str] = []
        if hrv_night_z is not None and hrv_night_z <= -2.0:
            reasons.append(f"昨晚 HRV {r.hrv:.1f} ms 顯著低於基準 ({hrv_night_z:.1f} SD)")
        if acwr is not None and acwr > 1.5:
            reasons.append(f"ACWR 達 {acwr:.2f} (> 1.5)")
        if illness_alert:
            reasons.append("連續 2 天觸發 HRV 偏低＋RHR 升高／睡眠不足警示")

        hard_override = len(reasons) > 0
        alert_reason = "；".join(reasons)

        if raw_score is not None:
            if illness_alert:
                final_score = round(min(raw_score, 39.0), 1)
            elif hard_override:
                final_score = round(min(raw_score, 49.0), 1)
            else:
                final_score = raw_score
            level_code, level_zh = classify_level(final_score)
        else:
            final_score = None
            level_code, level_zh = "Calibrating", "校準中"

        advice = build_advice(
            level_code=level_code,
            hard_override=hard_override,
            illness_alert=illness_alert,
            acwr=acwr,
            sleep_score=r.sleep_score,
            hrv_daily=r.hrv,
            hrv_base_low=hrv_base_low,
        )

        results.append(
            DailyRecovery(
                date=r.date,
                training_load=round(r.training_load, 1),
                atl=round(atl, 1),
                ctl=round(ctl, 1),
                tsb=round(tsb, 1),
                acwr=round(acwr, 2) if acwr is not None else None,
                sleep_score=r.sleep_score,
                sleep_3d_avg=sleep_3d,
                hrv_daily=r.hrv,
                hrv_7d=hrv_7d,
                hrv_base_mean=round(hrv_mean, 1) if hrv_mean is not None else None,
                hrv_base_low=hrv_base_low,
                hrv_base_high=hrv_base_high,
                rhr_daily=r.rhr,
                rhr_base_mean=round(rhr_mean, 1) if rhr_mean is not None else None,
                rhr_base_low=rhr_base_low,
                rhr_base_high=rhr_base_high,
                vo2max_latest=round(last_vo2, 1) if last_vo2 is not None else None,
                vo2max_change=vo2_chg,
                vo2max_trend=vo2_trend,
                vo2max_note=vo2_note,
                recovery_score=final_score,
                raw_score=raw_score,
                level_code=level_code,
                level_zh=level_zh,
                confidence=confidence,
                hard_override=hard_override,
                illness_alert=illness_alert,
                alert_reason=alert_reason,
                breakdown=breakdown,
                weights_used=weights_used,
                advice=advice,
            )
        )

    return results


def print_report(results: list[DailyRecovery]) -> None:
    latest = results[-1]
    label_map = {
        "sleep": "昨晚睡眠",
        "hrv_7d": "HRV 7日均",
        "load_acwr": "負荷比 ACWR",
        "sleep_3d": "近 3 晚睡眠",
        "rhr_stress": "靜息心率 RHR",
        "vo2max_trend": "VO2 Max 趨勢",
    }
    score_str = f"{latest.recovery_score:.1f} / 100" if latest.recovery_score is not None else "校準中"
    acwr_str = f"{latest.acwr:.2f}" if latest.acwr is not None else "N/A"
    hrv_band = (
        f"{latest.hrv_base_low:.1f}–{latest.hrv_base_high:.1f}"
        if latest.hrv_base_low is not None and latest.hrv_base_high is not None
        else "建立中"
    )
    rhr_band = (
        f"{latest.rhr_base_low:.1f}–{latest.rhr_base_high:.1f}"
        if latest.rhr_base_low is not None and latest.rhr_base_high is not None
        else "建立中"
    )

    print("=" * 64)
    print(f" 每日恢復評分報告 | 日期：{latest.date} | 信心度：{latest.confidence}")
    print("=" * 64)
    print(f" 恢復評分：{score_str}   狀態：{latest.level_zh} ({latest.level_code})")
    if latest.hard_override:
        print(f" 保護降級：{latest.alert_reason}（原始加權分 {latest.raw_score:.1f}）")
    print(f" 今日建議：{latest.advice}")
    print("-" * 64)
    print(" 各項得分（實際歸一化權重）：")
    for k, s in latest.breakdown.items():
        w = latest.weights_used.get(k, 0.0)
        print(f"   - {label_map.get(k, k):<12}: {s:5.1f} 分  (權重 {w:4.1f}%)")
    print("-" * 64)
    print(
        f" HRV 昨晚 / 7日均：{latest.hrv_daily if latest.hrv_daily is not None else 'N/A'} / "
        f"{latest.hrv_7d if latest.hrv_7d is not None else 'N/A'} ms  (基準 {hrv_band})"
    )
    print(
        f" RHR 今日：{latest.rhr_daily if latest.rhr_daily is not None else 'N/A'} bpm  (基準 {rhr_band})   "
        f"ACWR：{acwr_str}   TSB：{latest.tsb:+.1f}"
    )
    print(f" VO2 Max：{latest.vo2max_latest if latest.vo2max_latest is not None else 'N/A'}  |  {latest.vo2max_note}")
    print("-" * 64)
    print(" 最近 10 天恢復回顧：")
    print(f" {'Date':<10} | {'Score':>5} | {'Level':<10} | {'Sleep':>5} | {'HRV':>5} | {'RHR':>4} | {'Load':>5} | Flag")
    for row in results[-10:]:
        sc = f"{row.recovery_score:5.1f}" if row.recovery_score is not None else "  N/A"
        sl = f"{row.sleep_score:5.0f}" if row.sleep_score is not None else "  N/A"
        hv = f"{row.hrv_daily:5.1f}" if row.hrv_daily is not None else "  N/A"
        rh = f"{row.rhr_daily:4.1f}" if row.rhr_daily is not None else " N/A"
        flag = "ILLNESS" if row.illness_alert else ("OVERRIDE" if row.hard_override else "")
        print(f" {row.date:<10} | {sc} | {row.level_code:<10} | {sl} | {hv} | {rh} | {row.training_load:5.1f} | {flag}")
    print("=" * 64)


def save_chart_html(results: list[DailyRecovery], output_html: Path) -> bool:
    try:
        import plotly.graph_objects as go
        from plotly.subplots import make_subplots
    except ImportError:
        print("\n[提示] 尚未安裝 plotly，略過圖表生成。")
        return False

    # 只顯示至少有一個健康指標的日子，畫面更聚焦
    visible = [
        r for r in results
        if r.recovery_score is not None or r.hrv_daily is not None or r.rhr_daily is not None
    ]
    if not visible:
        visible = results

    dates = [r.date for r in visible]
    latest = results[-1]

    bar_colors = []
    for r in visible:
        if r.recovery_score is None:
            bar_colors.append("#bdc3c7")
        elif r.recovery_score >= 80:
            bar_colors.append("#2ecc71")
        elif r.recovery_score >= 60:
            bar_colors.append("#3498db")
        elif r.recovery_score >= 40:
            bar_colors.append("#f39c12")
        elif r.recovery_score >= 20:
            bar_colors.append("#e67e22")
        else:
            bar_colors.append("#e74c3c")

    fig = make_subplots(
        rows=3,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.08,
        row_heights=[0.42, 0.29, 0.29],
        subplot_titles=(
            "1. 每日恢復評分 (1–100) 與睡眠分數",
            "2. 夜間 HRV 與個人基準帶 (±1 SD)",
            "3. 靜息心率 RHR 與個人基準帶 (±1 SD)",
        ),
    )

    # Row 1: Recovery bars + Sleep line + Alert markers
    fig.add_trace(
        go.Bar(x=dates, y=[r.recovery_score for r in visible], name="恢復評分", marker_color=bar_colors),
        row=1, col=1,
    )
    fig.add_trace(
        go.Scatter(
            x=dates, y=[r.sleep_score for r in visible],
            mode="lines+markers", name="睡眠分數",
            line=dict(color="#34495e", width=2.0), marker=dict(size=4),
        ),
        row=1, col=1,
    )
    alerts = [r for r in visible if r.hard_override and r.recovery_score is not None]
    if alerts:
        fig.add_trace(
            go.Scatter(
                x=[r.date for r in alerts],
                y=[min(100.0, (r.recovery_score or 0.0) + 6.0) for r in alerts],
                mode="markers",
                name="警示／保護降級",
                marker=dict(color="#c0392b", symbol="triangle-down", size=11),
                text=[r.alert_reason for r in alerts],
                hovertemplate="%{x}<br>%{text}<extra></extra>",
            ),
            row=1, col=1,
        )

    # Row 2: HRV band + daily + 7d
    hrv_band = [
        (r.date, r.hrv_base_low, r.hrv_base_high)
        for r in visible if r.hrv_base_low is not None and r.hrv_base_high is not None
    ]
    if hrv_band:
        bx = [p[0] for p in hrv_band]
        fig.add_trace(
            go.Scatter(
                x=bx + bx[::-1],
                y=[p[2] for p in hrv_band] + [p[1] for p in hrv_band][::-1],
                fill="toself", fillcolor="rgba(149, 165, 166, 0.25)",
                line=dict(width=0), name="HRV 基準帶 (±1 SD)", hoverinfo="skip",
            ),
            row=2, col=1,
        )
    fig.add_trace(
        go.Scatter(
            x=dates, y=[r.hrv_daily for r in visible],
            mode="markers", name="每日 HRV",
            marker=dict(color="#7f8c8d", size=5.5, opacity=0.75),
        ),
        row=2, col=1,
    )
    fig.add_trace(
        go.Scatter(
            x=dates, y=[r.hrv_7d for r in visible],
            mode="lines", name="HRV 7 日均線",
            line=dict(color="#16a085", width=2.4),
        ),
        row=2, col=1,
    )

    # Row 3: RHR band + daily
    rhr_band = [
        (r.date, r.rhr_base_low, r.rhr_base_high)
        for r in visible if r.rhr_base_low is not None and r.rhr_base_high is not None
    ]
    if rhr_band:
        rx = [p[0] for p in rhr_band]
        fig.add_trace(
            go.Scatter(
                x=rx + rx[::-1],
                y=[p[2] for p in rhr_band] + [p[1] for p in rhr_band][::-1],
                fill="toself", fillcolor="rgba(149, 165, 166, 0.25)",
                line=dict(width=0), name="RHR 基準帶 (±1 SD)", hoverinfo="skip",
            ),
            row=3, col=1,
        )
    fig.add_trace(
        go.Scatter(
            x=dates, y=[r.rhr_daily for r in visible],
            mode="lines+markers", name="靜息心率 RHR",
            line=dict(color="#e74c3c", width=2.2), marker=dict(size=5),
        ),
        row=3, col=1,
    )

    fig.update_yaxes(title_text="分數 (0–100)", range=[0, 105], row=1, col=1)
    fig.update_yaxes(title_text="HRV (ms)", row=2, col=1)
    fig.update_yaxes(title_text="RHR (bpm)", row=3, col=1)

    title_score = f"{latest.recovery_score:.1f}" if latest.recovery_score is not None else "校準中"
    fig.update_layout(
        title=(
            f"恢復評分趨勢：{title_score} 分（{latest.level_zh}｜{latest.date}）"
            f"<br><sup>{latest.advice}</sup>"
        ),
        height=900,
        template="plotly_white",
        hovermode="x unified",
        legend=dict(orientation="h", yanchor="top", y=-0.06, xanchor="center", x=0.5),
        margin=dict(t=100, b=90, l=65, r=45),
    )

    fig.write_html(str(output_html), include_plotlyjs=True)
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="獨立版每日恢復評分與今日建議模組")
    parser.add_argument("--csv", type=str, default="my_data.csv")
    parser.add_argument("--out-json", type=str, default="recovery_latest.json")
    parser.add_argument("--out-html", type=str, default="recovery_chart.html")
    args = parser.parse_args()

    csv_path = Path(args.csv)
    if not csv_path.exists():
        raise FileNotFoundError(f"找不到 {csv_path}，請確認目前目錄在 garmin-coach。")

    records = load_records_from_csv(csv_path)
    results = analyze_recovery(records)
    print_report(results)

    out_json = Path(args.out_json)
    out_json.write_text(json.dumps(asdict(results[-1]), ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[已輸出] 恢復評分 JSON：{out_json.resolve()}")

    out_html = Path(args.out_html)
    if save_chart_html(results, out_html):
        print(f"[已輸出] 恢復趨勢圖 HTML：{out_html.resolve()}（用瀏覽器打開）")


if __name__ == "__main__":
    main()