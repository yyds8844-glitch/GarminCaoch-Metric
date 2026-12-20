#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一鍵自動升級 garmin_native_metrics.py 與 daily_coach.py (V3)
- Running Tolerance 納入 GCT、步幅、跑步功率 (W/kg)、個人體重/身高、無氧 TE / Z5
- Endurance Score 納入 Garmin 有氧/無氧 TE 與心率強度區間 (Z1–Z5)
- Training Readiness 優先信任 Garmin 原生睡眠分數，並支援原生恢復時間讀取＋Z4/Z5 強化備援
- 自動掃描 fit_cache/ 確認 FR165 是否提供原生恢復時間欄位
"""

from __future__ import annotations

import ast
import json
import py_compile
import re
import shutil
import sys
from pathlib import Path
from typing import Any

GNM_PATH = Path("garmin_native_metrics.py")
COACH_PATH = Path("daily_coach.py")

ok_list: list[str] = []
skip_list: list[str] = []
miss_list: list[str] = []


def mark(status: str, label: str, detail: str = "") -> None:
    print(f"[{status}] {label}" + (f" — {detail}" if detail else ""))
    if status == "OK":
        ok_list.append(label)
    elif status == "SKIP":
        skip_list.append(label)
    else:
        miss_list.append(f"{label}: {detail}" if detail else label)


def detect_newline(raw: bytes) -> str:
    return "\r\n" if b"\r\n" in raw else "\n"


def find_matching_delim(text: str, open_idx: int, open_ch: str, close_ch: str) -> int:
    n = len(text)
    depth = 0
    i = open_idx
    quote: str | None = None
    in_comment = False
    tdq = chr(34) * 3
    tsq = chr(39) * 3
    while i < n:
        ch = text[i]
        if in_comment:
            if ch == "\n":
                in_comment = False
            i += 1
            continue
        if quote is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if text.startswith(quote, i):
                i += len(quote)
                quote = None
                continue
            i += 1
            continue
        if ch == "#":
            in_comment = True
            i += 1
            continue
        if text[i : i + 3] in (tdq, tsq):
            quote = text[i : i + 3]
            i += 3
            continue
        if ch in (chr(34), chr(39)):
            quote = ch
            i += 1
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def ensure_trailing_comma(segment: str) -> str:
    lines = segment.splitlines(keepends=True)
    for idx in range(len(lines) - 1, -1, -1):
        raw = lines[idx]
        code_part = raw.split("#", 1)[0].rstrip()
        if not code_part:
            continue
        if code_part.endswith((",", "(", "{", "[")):
            return segment
        pos = len(code_part)
        lines[idx] = raw[:pos] + "," + raw[pos:]
        return "".join(lines)
    return segment


def replace_top_func(src: str, func_name: str, next_func_name: str | None, new_code: str) -> tuple[str, bool]:
    m_start = re.search(rf"^def\s+{re.escape(func_name)}\s*\(", src, flags=re.MULTILINE)
    if not m_start:
        return src, False
    start = m_start.start()
    if next_func_name is None:
        end = len(src)
    else:
        m_end = re.search(rf"\n\ndef\s+{re.escape(next_func_name)}\s*\(", src[start:])
        if not m_end:
            return src, False
        end = start + m_end.start()
    return src[:start] + new_code.rstrip() + "\n" + src[end:], True


# ---------------------------------------------------------------------------
# 注入區塊（全部避開 f-string 反斜線，相容 Python 3.8–3.13）
# ---------------------------------------------------------------------------

V3_HELPERS = r"""# --- V3_HELPERS_START ---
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
"""

NEW_TR_SERIES = r"""def compute_training_readiness_series(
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
"""

NEW_RUN_IMPACT = r"""def compute_run_impact_from_fit(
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
"""

NEW_ENDURANCE_SCORE = r"""def compute_endurance_score(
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
"""

NEW_RT_CARD_FN = r"""def render_running_tolerance_card_html(rt: dict[str, Any]) -> str:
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
"""

NEW_ENDURANCE_HTML_FN = r"""def render_endurance_breakdown_html(es: dict[str, Any]) -> str:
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
"""


def patch_gnm(src: str) -> str:
    # 1) 共用小工具
    if "# --- V3_HELPERS_START ---" in src:
        mark("SKIP", "GNM 1: 共用 HR 區間 / TE / 恢復時間小工具", "已存在")
    else:
        anchor = '    return f"M {x0:.2f} {y0:.2f} A {r:.2f} {r:.2f} 0 {large} 1 {x1:.2f} {y1:.2f}"\n'
        idx = src.find(anchor)
        if idx == -1:
            mark("MISS", "GNM 1: 共用小工具", "找不到 _arc_path 結尾")
        else:
            ins = idx + len(anchor)
            src = src[:ins] + "\n\n" + V3_HELPERS + src[ins:]
            mark("OK", "GNM 1: 共用 HR 區間 / TE / 恢復時間小工具")

    # 2) wellness cache 順手嘗試擷取原生恢復時間
    if "recovery_hours_native" in src and 'row["recovery_hours_native"]' in src:
        mark("SKIP", "GNM 2: wellness 快取擷取恢復時間", "已存在")
    else:
        w_anchor = '            row["avg_stress"] = round(avg_st, 1)\n'
        if w_anchor in src:
            extra = (
                '        rec_h_nat = _extract_native_recovery_hours(item)\n'
                '        if rec_h_nat is not None:\n'
                '            row["recovery_hours_native"] = rec_h_nat\n'
            )
            src = src.replace(w_anchor, w_anchor + extra, 1)
            mark("OK", "GNM 2: wellness 快取擷取恢復時間")
        else:
            mark("MISS", "GNM 2: wellness 快取擷取恢復時間", '找不到 row["avg_stress"] 寫入行')

    # 3) Training Readiness
    if "prefer_native_sleep: bool = True" in src:
        mark("SKIP", "GNM 3: Training Readiness 原生睡眠優先 + 恢復時間升級", "已套用")
    else:
        src, ok = replace_top_func(src, "compute_training_readiness_series", "render_training_readiness_gauge_svg", NEW_TR_SERIES)
        mark("OK" if ok else "MISS", "GNM 3: Training Readiness 原生睡眠優先 + 恢復時間升級", "" if ok else "找不到函式邊界")

    # 4) compute_run_impact_from_fit
    if "fit_v3" in src and "avg_w_per_kg" in src:
        mark("SKIP", "GNM 4: compute_run_impact_from_fit (GCT/步幅/功率/體重/TE)", "已套用")
    else:
        src, ok = replace_top_func(src, "compute_run_impact_from_fit", "compute_running_tolerance", NEW_RUN_IMPACT)
        mark("OK" if ok else "MISS", "GNM 4: compute_run_impact_from_fit (GCT/步幅/功率/體重/TE)", "" if ok else "找不到函式邊界")

    # 5) compute_running_tolerance 參數轉傳
    if "weight_kg: float = 65.0" in src:
        mark("SKIP", "GNM 5: compute_running_tolerance 轉傳體重/身高", "已套用")
    else:
        sig_old = "    readiness_today: Optional[TrainingReadinessResult] = None,\n) -> dict[str, Any]:"
        sig_new = (
            "    readiness_today: Optional[TrainingReadinessResult] = None,\n"
            "    weight_kg: float = 65.0,\n"
            "    height_cm: float = 170.0,\n"
            ") -> dict[str, Any]:"
        )
        call_old = "            base_easy_speed_ms=base_easy_speed_ms, cache=impact_cache,\n        )"
        call_new = (
            "            base_easy_speed_ms=base_easy_speed_ms, cache=impact_cache,\n"
            "            weight_kg=weight_kg, height_cm=height_cm,\n        )"
        )
        ret_old = '        "weekly_series": weekly_series,\n    }'
        ret_new = '        "weight_kg": round(weight_kg, 1),\n        "height_cm": round(height_cm, 1),\n        "weekly_series": weekly_series,\n    }'
        if sig_old in src and call_old in src and ret_old in src:
            src = src.replace(sig_old, sig_new, 1).replace(call_old, call_new, 1).replace(ret_old, ret_new, 1)
            mark("OK", "GNM 5: compute_running_tolerance 轉傳體重/身高")
        else:
            mark("MISS", "GNM 5: compute_running_tolerance 轉傳體重/身高", "找不到預期簽章或呼叫點")

    # 6) Endurance Score
    if "intensity_te_bonus" in src and "weighted_weekly_hrs_84d" in src:
        mark("SKIP", "GNM 6: compute_endurance_score 接上 TE / HR 區間", "已套用")
    else:
        src, ok = replace_top_func(src, "compute_endurance_score", "render_garmin_endurance_gauge_svg", NEW_ENDURANCE_SCORE)
        mark("OK" if ok else "MISS", "GNM 6: compute_endurance_score 接上 TE / HR 區間", "" if ok else "找不到函式邊界")

    # 7) Running Tolerance 卡片顯示動態欄位
    if "_fmt_dyn" in src:
        mark("SKIP", "GNM 7: Running Tolerance 卡片動態欄", "已套用")
    else:
        src, ok = replace_top_func(src, "render_running_tolerance_card_html", "render_endurance_breakdown_html", NEW_RT_CARD_FN)
        mark("OK" if ok else "MISS", "GNM 7: Running Tolerance 卡片動態欄", "" if ok else "找不到函式邊界")

    # 8) Endurance breakdown 顯示 TE / 區間紅利
    if "TE / 區間紅利" in src:
        mark("SKIP", "GNM 8: Endurance 卡片 TE/區間紅利格", "已套用")
    else:
        src, ok = replace_top_func(src, "render_endurance_breakdown_html", None, NEW_ENDURANCE_HTML_FN)
        mark("OK" if ok else "MISS", "GNM 8: Endurance 卡片 TE/區間紅利格", "" if ok else "找不到函式邊界")

    return src


def patch_daily_coach(src: str) -> str:
    label = "COACH: compute_running_tolerance 傳入個人體重與身高"
    m = re.search(r"gnm\.compute_running_tolerance\s*\(", src)
    if not m:
        mark("MISS", label, "找不到 gnm.compute_running_tolerance(")
        return src
    open_p = m.end() - 1
    close_p = find_matching_delim(src, open_p, "(", ")")
    if close_p == -1:
        mark("MISS", label, "找不到結尾括號")
        return src
    inner = src[open_p + 1 : close_p]
    if "weight_kg=" in inner and "height_cm=" in inner:
        mark("SKIP", label, "已經傳入")
        return src
    im = re.search(r"\n([ \t]+)\w+", inner)
    a_ind = im.group(1) if im else "        "
    new_inner = ensure_trailing_comma(inner)
    if "\n" in inner:
        if not new_inner.endswith("\n"):
            new_inner += "\n"
        extra = f"{a_ind}weight_kg=profile.weight_kg,\n{a_ind}height_cm=profile.height_cm,\n"
    else:
        extra = " weight_kg=profile.weight_kg, height_cm=profile.height_cm"
    mark("OK", label)
    return src[: open_p + 1] + new_inner + extra + src[close_p:]


def save_with_check(path: Path, orig: str, updated: str, newline: str) -> bool:
    if updated == orig:
        print(f"[NOOP] {path.name} 沒有新變更")
        return True
    try:
        ast.parse(updated, filename=str(path))
    except SyntaxError as exc:
        print(f"[ABORT] {path.name} 語法驗證失敗（原檔未動）：第 {exc.lineno} 行 — {exc.msg}")
        return False
    bak = path.with_name(path.name + ".v3.bak")
    if not bak.exists():
        shutil.copy2(path, bak)
        print(f"[BACKUP] 已備份原檔 -> {bak.name}")
    path.write_bytes(updated.replace("\n", newline).encode("utf-8"))
    py_compile.compile(str(path), doraise=True)
    print(f"[SAVED] 已更新 {path.name}（語法檢查通過）")
    return True


def _scan_dict_for_recovery(obj: Any, hits: list[tuple[str, Any]], depth: int = 0) -> None:
    if depth > 4 or len(hits) >= 12:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if "recover" in str(k).lower():
                hits.append((str(k), v))
            elif isinstance(v, (dict, list)):
                _scan_dict_for_recovery(v, hits, depth + 1)
    elif isinstance(obj, list):
        for item in obj[:20]:
            _scan_dict_for_recovery(item, hits, depth + 1)


def probe_fr165_recovery() -> None:
    cache_dir = Path("fit_cache")
    if not cache_dir.exists():
        print("[PROBE] 找不到 fit_cache 資料夾，跳過 FR165 欄位探測。")
        return
    print("-" * 54)
    print("[PROBE] 掃描 fit_cache 中是否含 Garmin 原生恢復時間欄位：")
    json_hits: list[tuple[str, str, Any]] = []
    skip_names = {"wellness_details.json", "impact_load_cache.json"}
    for jp in sorted(cache_dir.glob("*.json")):
        if jp.name in skip_names:
            continue
        try:
            data = json.loads(jp.read_text(encoding="utf-8"))
            h: list[tuple[str, Any]] = []
            _scan_dict_for_recovery(data, h)
            for k, v in h[:6]:
                json_hits.append((jp.name, k, v))
        except Exception:
            continue
    if json_hits:
        seen = set()
        for fn, k, v in json_hits:
            if (fn, k) not in seen:
                print(f"  JSON {fn}: {k} = {v}")
                seen.add((fn, k))
    else:
        print("  JSON 快取：未發現 recovery 相關欄位（將使用模型估算＋Z4/Z5 強化）")

    try:
        import io
        import fitdecode  # type: ignore
        import analyze_runs as ar  # type: ignore
        zips = sorted(cache_dir.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)[:3]
        fit_hits = []
        crc_mode = getattr(getattr(fitdecode, "CrcCheck", None), "DISABLED", None)
        kw = {"check_crc": crc_mode} if crc_mode is not None else {}
        for zp in zips:
            fit_bytes = ar.extract_fit_bytes(zp.read_bytes())
            with fitdecode.FitReader(io.BytesIO(fit_bytes), **kw) as fit:
                for frame in fit:
                    if isinstance(frame, fitdecode.FitDataMessage) and frame.name == "session":
                        for f in frame.fields:
                            if "recover" in str(f.name or "").lower() and f.value is not None:
                                fit_hits.append((zp.name, str(f.name), f.value))
        if fit_hits:
            for zn, fn, fv in fit_hits[:8]:
                print(f"  FIT  {zn}: {fn} = {fv}")
        else:
            print("  最新 3 份 FIT session：未發現 recovery 相關欄位")
    except Exception as exc:
        print(f"  FIT 探測跳過（{exc}）")


def main() -> int:
    if not GNM_PATH.exists():
        print(f"[ERROR] 找不到 {GNM_PATH.name}，請把 patch_v3.py 放到與 daily_coach.py 同一個資料夾。")
        return 1

    raw_g = GNM_PATH.read_bytes()
    nl_g = detect_newline(raw_g)
    orig_g = raw_g.decode("utf-8-sig").replace("\r\n", "\n")
    upd_g = patch_gnm(orig_g)
    if not save_with_check(GNM_PATH, orig_g, upd_g, nl_g):
        return 2

    if COACH_PATH.exists():
        raw_c = COACH_PATH.read_bytes()
        nl_c = detect_newline(raw_c)
        orig_c = raw_c.decode("utf-8-sig").replace("\r\n", "\n")
        upd_c = patch_daily_coach(orig_c)
        if not save_with_check(COACH_PATH, orig_c, upd_c, nl_c):
            return 2
    else:
        mark("MISS", "COACH", "找不到 daily_coach.py")

    probe_fr165_recovery()

    print("-" * 54)
    print(f"結果：成功 {len(ok_list)} / 跳過 {len(skip_list)} / 未找到 {len(miss_list)}")
    if miss_list:
        print("請把下面輸出貼給我：")
        for m in miss_list:
            print("  - " + m)
        return 3
    print("全部完成！現在在 CMD 執行：")
    print("  python daily_coach.py --sync-days 14")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())