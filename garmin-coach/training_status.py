from __future__ import annotations

import argparse
import csv
import json
import random
import statistics
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Optional


@dataclass
class DailyRecord:
    date: str                         # YYYY-MM-DD
    training_load: float = 0.0        # 當日總訓練負荷（沒運動填 0）
    low_aerobic_load: float = 0.0     # 低強度有氧負荷（Zone 1-2）
    high_aerobic_load: float = 0.0    # 高強度有氧負荷（Zone 3-4）
    anaerobic_load: float = 0.0       # 無氧負荷（Zone 5 / 間歇衝刺）
    vo2max: Optional[float] = None    # 當日 VO2 Max（沒紀錄可留空）
    hrv: Optional[float] = None       # 夜間平均 HRV (ms)
    rhr: Optional[float] = None       # 靜息心率 (bpm)
    sleep_score: Optional[float] = None  # 睡眠分數 (0-100)


@dataclass
class DailyStatus:
    date: str
    training_load: float
    atl: float                        # 7 天急性負荷（疲勞）
    ctl: float                        # 42 天慢性負荷（體能）
    tsb: float                        # 狀態分數（CTL - ATL，正=新鮮、負=疲勞）
    acwr: Optional[float]             # 急慢性負荷比（ATL / CTL）
    vo2max_latest: Optional[float]
    vo2max_change_28d: Optional[float]
    vo2max_trend: str                 # rising | stable | falling | insufficient
    hrv_daily: Optional[float]
    hrv_7d: Optional[float]
    hrv_base_mean: Optional[float]
    hrv_base_low: Optional[float]
    hrv_base_high: Optional[float]
    hrv_status: str                   # balanced | unbalanced_low | unbalanced_high | low | unknown
    low_pct_28d: float
    high_pct_28d: float
    anaerobic_pct_28d: float
    focus_hint: str
    status_code: str
    status_zh: str
    advice: str


def linear_slope(points: list[tuple[float, float]]) -> Optional[float]:
    """計算最小平方法斜率（每天變化量）；少於 3 個有效點回傳 None。"""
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


def classify_training_status(
    day_index: int,
    ctl: float,
    tsb: float,
    acwr: Optional[float],
    vo2_trend: str,
    hrv_status: str,
) -> tuple[str, str, str]:
    """回傳 (英文代碼, 中文狀態, 行動建議)。"""
    if day_index < 13:
        return (
            "Calibrating",
            "校準中",
            "累積滿 14 天數據後即可產生正式訓練狀態；先持續記錄每天活動與睡眠。",
        )

    if acwr is None:
        return (
            "Detraining",
            "訓練不足",
            "近期訓練負荷極低，建議先從每週 2–3 次輕鬆慢跑重新建立基礎。",
        )

    if acwr > 1.5:
        return (
            "Overreaching",
            "過度訓練",
            "短期負荷明顯暴衝（ACWR > 1.5），今天建議休息或僅做低衝擊散步/伸展，避免受傷。",
        )

    if hrv_status == "low" and (tsb < -10 or acwr > 1.2):
        return (
            "Strained",
            "疲勞緊繃",
            "夜間 HRV 顯著低於個人基準且疲勞偏高，建議降級為短程輕鬆跑或完全休息。",
        )

    if acwr < 0.7 and (vo2_trend == "falling" or ctl < 15):
        return (
            "Detraining",
            "訓練不足",
            "近期負荷偏低且體能指標下滑，若身體無不適，可逐步補回穩定的有氧訓練量。",
        )

    if acwr >= 1.1 and vo2_trend == "falling":
        return (
            "Unproductive",
            "無效負荷",
            "訓練量不低但 VO2 Max 下滑，可能是恢復不足或中強度跑太多，先插 1–2 天輕鬆恢復。",
        )

    if (
        ctl >= 25
        and tsb >= 5
        and 0.65 <= acwr <= 0.95
        and vo2_trend in ("rising", "stable")
        and hrv_status == "balanced"
    ):
        return (
            "Peaking",
            "巔峰狀態",
            "體能基礎紮實且疲勞已消除，非常適合測驗、比賽或執行高品質課表。",
        )

    if 0.85 <= acwr <= 1.35 and vo2_trend == "rising":
        return (
            "Productive",
            "高效訓練",
            "負荷與恢復達到良好平衡，體能正在上升；按原訂課表穩定推進即可。",
        )

    if acwr < 0.85 and tsb >= 0:
        return (
            "Recovery",
            "恢復期",
            "目前訓練量較輕、身體處於修復階段；適合維持輕鬆配速或準備下一輪加量。",
        )

    if 1.3 < acwr <= 1.5:
        return (
            "Strained",
            "負荷偏高",
            "ACWR 進入警戒區（1.3–1.5），本週先不要再疊加高強度間歇，留意睡眠品質。",
        )

    return (
        "Maintaining",
        "維持狀態",
        "訓練負荷與體能持平；若想進一步突破，可適度增加一次節奏跑或漸進拉長長跑距離。",
    )


def evaluate_focus_28d(window: list[DailyRecord]) -> tuple[float, float, float, str]:
    """評估近 28 天低強度有氧 / 高強度有氧 / 無氧的負荷佔比（80/20 檢查）。"""
    low_sum = sum(r.low_aerobic_load for r in window)
    high_sum = sum(r.high_aerobic_load for r in window)
    ana_sum = sum(r.anaerobic_load for r in window)
    total = low_sum + high_sum + ana_sum

    if total <= 0:
        return 0.0, 0.0, 0.0, "尚未提供分層強度負荷（low/high/anaerobic）"

    low_pct = round(low_sum / total * 100.0, 1)
    high_pct = round(high_sum / total * 100.0, 1)
    ana_pct = round(ana_sum / total * 100.0, 1)

    if low_pct < 60.0:
        hint = "低強度有氧偏少：輕鬆跑可能跑太快，容易累積慢性疲勞。"
    elif ana_pct < 5.0:
        hint = "缺少無氧刺激：可偶爾加入短間歇或跑後加速跑。"
    elif high_pct > 30.0:
        hint = "高強度有氧佔比偏高：注意是否落入太多中強度灰區。"
    else:
        hint = "負荷結構均衡，符合低強度打底、高強度突破原則。"

    return low_pct, high_pct, ana_pct, hint


def analyze_training_status(records: list[DailyRecord]) -> list[DailyStatus]:
    if not records:
        raise ValueError("沒有任何訓練資料可供分析。")

    ordered = sorted(records, key=lambda r: r.date)

    # 用前 7 天平均負荷初始化 ATL / CTL，避免第 1 週出現虛假的 ACWR 暴衝
    init_slice = ordered[: min(7, len(ordered))]
    init_avg = sum(r.training_load for r in init_slice) / len(init_slice)
    atl_prev = init_avg
    ctl_prev = init_avg

    last_vo2: Optional[float] = None
    results: list[DailyStatus] = []

    for i, r in enumerate(ordered):
        atl = atl_prev + (r.training_load - atl_prev) / 7.0
        ctl = ctl_prev + (r.training_load - ctl_prev) / 42.0
        tsb = ctl_prev - atl_prev
        acwr = (atl / ctl) if ctl >= 5.0 else None
        atl_prev, ctl_prev = atl, ctl

        # 1. VO2 Max 趨勢（只用實際有數值的日子做線性回歸）
        if r.vo2max is not None:
            last_vo2 = r.vo2max

        vo2_points = [
            (float(j), ordered[j].vo2max)
            for j in range(max(0, i - 27), i + 1)
            if ordered[j].vo2max is not None
        ]
        slope = linear_slope(vo2_points)
        if slope is not None:
            vo2_change_28d = round(slope * 28.0, 2)
            if vo2_change_28d >= 0.5:
                vo2_trend = "rising"
            elif vo2_change_28d <= -0.5:
                vo2_trend = "falling"
            else:
                vo2_trend = "stable"
        else:
            vo2_change_28d = None
            vo2_trend = "insufficient"

        # 2. HRV 7 日均線 vs 個人歷史基準帶
        recent_hrv = [
            x.hrv for x in ordered[max(0, i - 6) : i + 1] if x.hrv is not None
        ]
        hrv_7d = round(sum(recent_hrv) / len(recent_hrv), 1) if len(recent_hrv) >= 3 else None

        base_window = [
            x.hrv for x in ordered[max(0, i - 34) : max(0, i - 6)] if x.hrv is not None
        ]
        if len(base_window) < 7:
            base_window = [x.hrv for x in ordered[max(0, i - 28) : i] if x.hrv is not None]

        hrv_base_mean: Optional[float] = None
        hrv_base_low: Optional[float] = None
        hrv_base_high: Optional[float] = None
        hrv_status = "unknown"

        if len(base_window) >= 7:
            hrv_base_mean = round(sum(base_window) / len(base_window), 1)
            base_std = max(statistics.pstdev(base_window), 1.5)
            hrv_base_low = round(hrv_base_mean - base_std, 1)
            hrv_base_high = round(hrv_base_mean + base_std, 1)

            if hrv_7d is not None:
                z = (hrv_7d - hrv_base_mean) / base_std
                if z <= -1.5:
                    hrv_status = "low"
                elif z <= -0.75:
                    hrv_status = "unbalanced_low"
                elif z >= 1.8:
                    hrv_status = "unbalanced_high"
                else:
                    hrv_status = "balanced"

        # 3. 近 28 天負荷焦點（低有氧 / 高有氧 / 無氧）
        low_pct, high_pct, ana_pct, focus_hint = evaluate_focus_28d(
            ordered[max(0, i - 27) : i + 1]
        )

        # 4. 判定訓練狀態
        status_code, status_zh, advice = classify_training_status(
            day_index=i,
            ctl=ctl,
            tsb=tsb,
            acwr=acwr,
            vo2_trend=vo2_trend,
            hrv_status=hrv_status,
        )

        results.append(
            DailyStatus(
                date=r.date,
                training_load=round(r.training_load, 1),
                atl=round(atl, 1),
                ctl=round(ctl, 1),
                tsb=round(tsb, 1),
                acwr=round(acwr, 2) if acwr is not None else None,
                vo2max_latest=round(last_vo2, 1) if last_vo2 is not None else None,
                vo2max_change_28d=vo2_change_28d,
                vo2max_trend=vo2_trend,
                hrv_daily=round(r.hrv, 1) if r.hrv is not None else None,
                hrv_7d=hrv_7d,
                hrv_base_mean=hrv_base_mean,
                hrv_base_low=hrv_base_low,
                hrv_base_high=hrv_base_high,
                hrv_status=hrv_status,
                low_pct_28d=low_pct,
                high_pct_28d=high_pct,
                anaerobic_pct_28d=ana_pct,
                focus_hint=focus_hint,
                status_code=status_code,
                status_zh=status_zh,
                advice=advice,
            )
        )

    return results


def parse_opt_float(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    text = value.strip()
    if text == "" or text.lower() in {"none", "null", "na", "nan"}:
        return None
    return float(text)


def load_records_from_csv(csv_path: str | Path) -> list[DailyRecord]:
    records: list[DailyRecord] = []
    with open(csv_path, mode="r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            records.append(
                DailyRecord(
                    date=row["date"].strip(),
                    training_load=parse_opt_float(row.get("training_load")) or 0.0,
                    low_aerobic_load=parse_opt_float(row.get("low_aerobic_load")) or 0.0,
                    high_aerobic_load=parse_opt_float(row.get("high_aerobic_load")) or 0.0,
                    anaerobic_load=parse_opt_float(row.get("anaerobic_load")) or 0.0,
                    vo2max=parse_opt_float(row.get("vo2max")),
                    hrv=parse_opt_float(row.get("hrv")),
                    rhr=parse_opt_float(row.get("rhr")),
                    sleep_score=parse_opt_float(row.get("sleep_score")),
                )
            )
    return records


def generate_sample_data(days: int = 60, seed: int = 42) -> list[DailyRecord]:
    """產生 60 天接近真實跑者的模擬數據（含休息日與偶爾缺測）。"""
    rng = random.Random(seed)
    start_day = date.today() - timedelta(days=days - 1)
    records: list[DailyRecord] = []

    for i in range(days):
        d = start_day + timedelta(days=i)
        dow = i % 7  # 模擬每週節奏：2 天休息、1 天強度、1 天長跑、3 天輕鬆

        if dow in (0, 4):  # 休息日
            load, low_l, high_l, ana_l = 0.0, 0.0, 0.0, 0.0
            vo2 = None
        elif dow == 2:  # 間歇 / 節奏課表
            base = 85.0 if i < 28 else (105.0 if i < 52 else 75.0)
            load = base + rng.uniform(-10, 12)
            low_l, high_l, ana_l = load * 0.28, load * 0.44, load * 0.28
            vo2 = 49.0 + i * 0.036 + rng.uniform(-0.12, 0.12)
        elif dow == 6:  # 週日長距離輕鬆跑
            base = 95.0 if i < 28 else (120.0 if i < 52 else 90.0)
            load = base + rng.uniform(-8, 12)
            low_l, high_l, ana_l = load * 0.85, load * 0.15, 0.0
            vo2 = 49.0 + i * 0.036 + rng.uniform(-0.1, 0.1)
        else:  # 輕鬆有氧跑
            base = 48.0 if i < 28 else (58.0 if i < 52 else 45.0)
            load = base + rng.uniform(-6, 8)
            low_l, high_l, ana_l = load * 0.88, load * 0.12, 0.0
            vo2 = 49.0 + i * 0.036 + rng.uniform(-0.1, 0.1)

        # 模擬其中 2 晚忘記戴手錶睡覺
        if i in (19, 43):
            hrv = None
            sleep = None
        else:
            fatigue_dip = -4.0 if 46 <= i <= 52 else 0.0
            hrv = 62.0 + fatigue_dip + rng.uniform(-5.5, 5.5)
            sleep = 76.0 + fatigue_dip * 1.5 + rng.uniform(-10, 10)

        rhr = 52.0 + rng.uniform(-2.0, 2.5)
        records.append(
            DailyRecord(
                date=d.isoformat(),
                training_load=round(load, 1),
                low_aerobic_load=round(low_l, 1),
                high_aerobic_load=round(high_l, 1),
                anaerobic_load=round(ana_l, 1),
                vo2max=round(vo2, 2) if vo2 is not None else None,
                hrv=round(hrv, 1) if hrv is not None else None,
                rhr=round(rhr, 1),
                sleep_score=round(max(35.0, min(98.0, sleep)), 0) if sleep is not None else None,
            )
        )

    return records


def print_latest_summary(latest: DailyStatus, data_source: str) -> None:
    trend_map = {
        "rising": "上升",
        "stable": "持平",
        "falling": "下滑",
        "insufficient": "資料不足",
    }
    hrv_map = {
        "balanced": "平衡",
        "unbalanced_low": "略低於基準",
        "unbalanced_high": "高於基準",
        "low": "偏低警示",
        "unknown": "資料不足",
    }

    acwr_str = f"{latest.acwr:.2f}" if latest.acwr is not None else "N/A"
    vo2_str = f"{latest.vo2max_latest:.1f}" if latest.vo2max_latest is not None else "N/A"
    vo2_chg = f"{latest.vo2max_change_28d:+.2f}" if latest.vo2max_change_28d is not None else "不足"
    hrv_str = f"{latest.hrv_7d:.1f} ms" if latest.hrv_7d is not None else "N/A"
    band_str = (
        f"{latest.hrv_base_low:.1f}–{latest.hrv_base_high:.1f} ms"
        if latest.hrv_base_low is not None and latest.hrv_base_high is not None
        else "建立中"
    )

    print("=" * 56)
    print(f" 訓練狀態報告 | 日期：{latest.date} | 來源：{data_source}")
    print("=" * 56)
    print(f" 當前狀態：{latest.status_zh} ({latest.status_code})")
    print(f" 今日建議：{latest.advice}")
    print("-" * 56)
    print(f" 體能 CTL (42d)：{latest.ctl:.1f}   疲勞 ATL (7d)：{latest.atl:.1f}")
    print(f" 狀態 TSB：{latest.tsb:+.1f}          負荷比 ACWR：{acwr_str}")
    print(
        f" VO2 Max：{vo2_str}          28天趨勢：{trend_map[latest.vo2max_trend]} ({vo2_chg})"
    )
    print(
        f" HRV 7日均：{hrv_str}     狀態：{hrv_map[latest.hrv_status]} (基準 {band_str})"
    )
    print("-" * 56)
    print(
        f" 近 28 天負荷結構：低強度有氧 {latest.low_pct_28d:.1f}% | "
        f"高強度有氧 {latest.high_pct_28d:.1f}% | 無氧 {latest.anaerobic_pct_28d:.1f}%"
    )
    print(f" 結構建議：{latest.focus_hint}")
    print("=" * 56)


def save_chart_html(states: list[DailyStatus], output_html: Path) -> bool:
    try:
        import plotly.graph_objects as go
        from plotly.subplots import make_subplots
    except ImportError:
        print("\n[提示] 尚未安裝 plotly，略過圖表生成。執行以下指令即可啟用趨勢圖：")
        print("       pip install plotly")
        return False

    latest = states[-1]
    dates = [s.date for s in states]

    fig = make_subplots(
        rows=3,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.08,
        row_heights=[0.40, 0.30, 0.30],
        specs=[
            [{"secondary_y": True}],
            [{"secondary_y": True}],
            [{"secondary_y": False}],
        ],
        subplot_titles=(
            "1. 負荷管理曲線（CTL 體能 / ATL 疲勞 / TSB 狀態）",
            "2. ACWR 急慢性負荷比 vs VO2 Max 趨勢",
            "3. 夜間 HRV 7 日均線 vs 個人正常基準帶",
        ),
    )

    # Row 1: CTL / ATL / TSB
    tsb_colors = [
        "rgba(46, 204, 113, 0.45)" if s.tsb >= 0 else "rgba(231, 76, 60, 0.38)"
        for s in states
    ]
    fig.add_trace(
        go.Bar(x=dates, y=[s.tsb for s in states], name="TSB 狀態", marker_color=tsb_colors),
        row=1, col=1, secondary_y=True,
    )
    fig.add_trace(
        go.Scatter(x=dates, y=[s.ctl for s in states], mode="lines", name="CTL 體能 (42d)", line=dict(color="#2980b9", width=2.5)),
        row=1, col=1, secondary_y=False,
    )
    fig.add_trace(
        go.Scatter(x=dates, y=[s.atl for s in states], mode="lines", name="ATL 疲勞 (7d)", line=dict(color="#e67e22", width=2.2)),
        row=1, col=1, secondary_y=False,
    )

    # Row 2: ACWR 安全帶 + 警戒線 + VO2 Max
    fig.add_trace(
        go.Scatter(
            x=dates + dates[::-1],
            y=[1.3] * len(dates) + [0.8] * len(dates),
            fill="toself",
            fillcolor="rgba(46, 204, 113, 0.14)",
            line=dict(width=0),
            name="ACWR 安全區 (0.8–1.3)",
            hoverinfo="skip",
        ),
        row=2, col=1, secondary_y=False,
    )
    fig.add_trace(
        go.Scatter(
            x=dates,
            y=[1.5] * len(dates),
            mode="lines",
            name="過度訓練警戒線 (1.5)",
            line=dict(color="#c0392b", width=1.2, dash="dash"),
            hoverinfo="skip",
        ),
        row=2, col=1, secondary_y=False,
    )
    fig.add_trace(
        go.Scatter(
            x=dates,
            y=[s.acwr for s in states],
            mode="lines",
            name="ACWR",
            line=dict(color="#27ae60", width=2.2),
        ),
        row=2, col=1, secondary_y=False,
    )
    fig.add_trace(
        go.Scatter(
            x=dates,
            y=[s.vo2max_latest for s in states],
            mode="lines+markers",
            name="VO2 Max",
            connectgaps=True,
            line=dict(color="#8e44ad", width=2.2),
            marker=dict(size=4),
        ),
        row=2, col=1, secondary_y=True,
    )

    # Row 3: HRV 基準帶 + 7日均線 + 每日值
    band_points = [
        (s.date, s.hrv_base_low, s.hrv_base_high)
        for s in states
        if s.hrv_base_low is not None and s.hrv_base_high is not None
    ]
    if band_points:
        bx = [p[0] for p in band_points]
        b_low = [p[1] for p in band_points]
        b_high = [p[2] for p in band_points]
        fig.add_trace(
            go.Scatter(
                x=bx + bx[::-1],
                y=b_high + b_low[::-1],
                fill="toself",
                fillcolor="rgba(149, 165, 166, 0.25)",
                line=dict(width=0),
                name="HRV 個人基準帶 (±1 SD)",
                hoverinfo="skip",
            ),
            row=3, col=1,
        )
    fig.add_trace(
        go.Scatter(
            x=dates,
            y=[s.hrv_daily for s in states],
            mode="markers",
            name="每日 HRV",
            marker=dict(color="#7f8c8d", size=5, opacity=0.7),
        ),
        row=3, col=1,
    )
    fig.add_trace(
        go.Scatter(
            x=dates,
            y=[s.hrv_7d for s in states],
            mode="lines",
            name="HRV 7 日均線",
            line=dict(color="#16a085", width=2.5),
        ),
        row=3, col=1,
    )

    fig.update_yaxes(title_text="負荷分數", row=1, col=1, secondary_y=False)
    fig.update_yaxes(title_text="TSB 狀態", row=1, col=1, secondary_y=True)
    fig.update_yaxes(title_text="ACWR", row=2, col=1, secondary_y=False)
    fig.update_yaxes(title_text="VO2 Max", row=2, col=1, secondary_y=True)
    fig.update_yaxes(title_text="HRV (ms)", row=3, col=1)

    fig.update_layout(
        title=(
            f"訓練狀態趨勢：{latest.status_zh}（{latest.date}）"
            f"<br><sup>近 28 天負荷結構：低強度有氧 {latest.low_pct_28d:.1f}% | "
            f"高強度有氧 {latest.high_pct_28d:.1f}% | 無氧 {latest.anaerobic_pct_28d:.1f}%</sup>"
        ),
        height=920,
        template="plotly_white",
        hovermode="x unified",
        legend=dict(orientation="h", yanchor="top", y=-0.06, xanchor="center", x=0.5),
        margin=dict(t=100, b=90, l=65, r=65),
    )

    fig.write_html(str(output_html), include_plotlyjs=True)
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="獨立版訓練狀態分析模組")
    parser.add_argument("--csv", type=str, default=None, help="填入自己的 CSV 檔路徑；不填則使用內建模擬數據")
    parser.add_argument("--out-json", type=str, default="training_status_latest.json")
    parser.add_argument("--out-html", type=str, default="training_status_chart.html")
    args = parser.parse_args()

    if args.csv:
        records = load_records_from_csv(args.csv)
        source_label = f"CSV ({args.csv})"
    else:
        records = generate_sample_data(days=60)
        source_label = "內建 60 天模擬數據"

    states = analyze_training_status(records)
    latest = states[-1]

    print_latest_summary(latest, source_label)

    out_json = Path(args.out_json)
    out_json.write_text(json.dumps(asdict(latest), ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[已輸出] 狀態數據 JSON：{out_json.resolve()}")

    out_html = Path(args.out_html)
    if save_chart_html(states, out_html):
        print(f"[已輸出] 互動趨勢圖 HTML：{out_html.resolve()}（用瀏覽器打開）")


if __name__ == "__main__":
    main()