from pathlib import Path

p = Path("daily_coach.py")
src = p.read_text(encoding="utf-8")

if "def training_status_visual(" not in src:
    raise RuntimeError("請先套用上一版的 patch_ui.py，再執行此腳本。")

if "/* rm-features-v1 */" in src:
    print("已經套用過 patch_features.py，無需重複執行。")
    raise SystemExit(0)

bak = p.with_suffix(".py.bak3")
bak.write_text(src, encoding="utf-8")
print(f"已備份原檔 -> {bak.name}")


def replace_once(text: str, old: str, new: str, label: str) -> str:
    if old not in text:
        raise RuntimeError(f"找不到預期段落 [{label}]，已中止且未修改原檔。")
    if text.count(old) != 1:
        raise RuntimeError(f"段落 [{label}] 出現超過一次，已中止且未修改原檔。")
    return text.replace(old, new, 1)


PY_HELPER = r'''def _rm_build_extra_json(ns: dict) -> str:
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


'''

src = replace_once(
    src,
    "def badge_color(level_code: str) -> str:",
    PY_HELPER + "def badge_color(level_code: str) -> str:",
    "insert_py_helper",
)

src = replace_once(
    src,
    '"__ST_LABEL__": bi(st.status_zh, st_en_name),',
    '"__ST_LABEL__": bi(st.status_zh, st_en_name),\n        "__RM_EXTRA_JSON__": _rm_build_extra_json(locals()),',
    "inject_extra_json_token",
)

EXTRA_CSS = r'''<style>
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
'''

src = replace_once(src, "</head>", EXTRA_CSS + "\n</head>", "inject_extra_css")

EXPORT_BTN_HTML = r'''      <div class="rm-export-wrap" id="rm-export-wrap">
        <button type="button" class="rm-export-btn" id="rm-export-btn" aria-label="匯出戰報">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12"/><polyline points="7 10 12 15 17 10"/><path d="M5 20h14"/></svg>
          <span data-zh="匯出" data-en="Export">匯出</span>
        </button>
        <div class="rm-export-menu" id="rm-export-menu">
          <button type="button" id="rm-act-print" data-zh="列印 / 另存 PDF" data-en="Print / Save PDF">列印 / 另存 PDF</button>
          <button type="button" id="rm-act-md" data-zh="下載 Markdown 戰報" data-en="Export Markdown Report">下載 Markdown 戰報</button>
          <button type="button" id="rm-act-csv" data-zh="下載訓練紀錄 CSV" data-en="Export Runs CSV">下載訓練紀錄 CSV</button>
        </div>
      </div>'''

src = replace_once(
    src,
    '      <button type="button" id="btn-theme"',
    EXPORT_BTN_HTML + '\n      <button type="button" id="btn-theme"',
    "inject_export_button",
)

EXTRA_JS = r'''<script id="rm-extra-data" type="application/json">__RM_EXTRA_JSON__</script>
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
    const darkMode = isDark();
    const svgs = document.querySelectorAll('.garmin-gauge svg, svg.garmin-gauge');
    svgs.forEach(svg => {
      svg.style.overflow = 'visible';
      if (svg.getAttribute('data-rm-rounded') !== '1') {
        const paths = Array.from(svg.querySelectorAll('path'));
        const strokedSegs = [];
        const wedgeSegs = [];
        const strokeRe = /^[ \t\r\n]*M[ \t,]*([0-9eE.+-]+)[ \t,]+([0-9eE.+-]+)[ \t,]*A[ \t,]*([0-9eE.+-]+)[ \t,]+([0-9eE.+-]+)[ \t,]+([0-9eE.+-]+)[ \t,]*([01])[ \t,]*([01])[ \t,]*([0-9eE.+-]+)[ \t,]+([0-9eE.+-]+)[ \t\r\n]*$/;
        const wedgeRe = /^[ \t\r\n]*M[ \t,]*([0-9eE.+-]+)[ \t,]+([0-9eE.+-]+)[ \t,]*A[ \t,]*([0-9eE.+-]+)[ \t,]+([0-9eE.+-]+)[ \t,]+([0-9eE.+-]+)[ \t,]*([01])[ \t,]*([01])[ \t,]*([0-9eE.+-]+)[ \t,]+([0-9eE.+-]+)[ \t,]*L[ \t,]*([0-9eE.+-]+)[ \t,]+([0-9eE.+-]+)[ \t,]*A[ \t,]*([0-9eE.+-]+)[ \t,]+([0-9eE.+-]+)/;

        paths.forEach(el => {
          const d = el.getAttribute('d') || '';
          const fill = (el.getAttribute('fill') || el.style.fill || '').trim().toLowerCase();
          const sw = parseFloat(el.getAttribute('stroke-width') || el.style.strokeWidth || '0');
          const stroke = (el.getAttribute('stroke') || el.style.stroke || '').trim();

          const wm = d.match(wedgeRe);
          if (wm && fill && fill !== 'none' && !isNeutralColor(fill)) {
            const x1 = parseFloat(wm[1]), y1 = parseFloat(wm[2]);
            const R = parseFloat(wm[3]);
            const la = parseInt(wm[6], 10), sq = parseInt(wm[7], 10);
            const x2 = parseFloat(wm[8]), y2 = parseFloat(wm[9]);
            const rin = parseFloat(wm[12]);
            if (R > rin + 3 && R >= 35) {
              const info = arcEndpointToCenter(x1, y1, R, la, sq, x2, y2);
              const a1 = Math.atan2(y1 - info.cy, x1 - info.cx);
              const a2 = Math.atan2(y2 - info.cy, x2 - info.cx);
              const dA = normSpan(a1, a2, sq);
              if (Math.abs(dA) > 0.06 && Math.abs(dA) < 5.6) {
                wedgeSegs.push({ el, cx: info.cx, cy: info.cy, rc: 0.5 * (R + rin), width: R - rin, a1, dA, sq, color: el.getAttribute('fill') || el.style.fill });
                return;
              }
            }
          }

          const sm = d.match(strokeRe);
          if (sm && sw >= 5 && stroke && (!fill || fill === 'none')) {
            const x1 = parseFloat(sm[1]), y1 = parseFloat(sm[2]);
            const r = 0.5 * (parseFloat(sm[3]) + parseFloat(sm[4]));
            const la = parseInt(sm[6], 10), sq = parseInt(sm[7], 10);
            const x2 = parseFloat(sm[8]), y2 = parseFloat(sm[9]);
            if (r >= 35) {
              const info = arcEndpointToCenter(x1, y1, r, la, sq, x2, y2);
              const a1 = Math.atan2(y1 - info.cy, x1 - info.cx);
              const a2 = Math.atan2(y2 - info.cy, x2 - info.cx);
              const dA = normSpan(a1, a2, sq);
              if (isNeutralColor(stroke) && Math.abs(dA) > 3.2) {
                el.setAttribute('stroke-linecap', 'round');
              } else if (!isNeutralColor(stroke) && Math.abs(dA) > 0.06 && Math.abs(dA) < 5.8) {
                strokedSegs.push({ el, cx: info.cx, cy: info.cy, rc: info.r, width: sw, a1, dA, sq, color: stroke });
              }
            }
          }
        });

        const applyRounded = function(segs, convertFromWedge) {
          if (!segs.length) return;
          const gapRad = 5.0 / Math.max(40, segs[0].rc);
          const count = segs.length;
          segs.forEach(s => {
            const capRad = (0.5 * s.width) / s.rc;
            const totalTrim = (count > 1) ? (capRad + 0.5 * gapRad) : 0;
            const sign = s.sq === 1 ? 1 : -1;
            const maxTrim = Math.max(0, (Math.abs(s.dA) - 0.04) * 0.45);
            const trim = Math.min(totalTrim, maxTrim);
            const na1 = s.a1 + sign * trim;
            const ndA = s.dA - sign * 2 * trim;
            const na2 = na1 + ndA;
            const nx1 = s.cx + s.rc * Math.cos(na1);
            const ny1 = s.cy + s.rc * Math.sin(na1);
            const nx2 = s.cx + s.rc * Math.cos(na2);
            const ny2 = s.cy + s.rc * Math.sin(na2);
            const nla = Math.abs(ndA) > Math.PI ? 1 : 0;
            const nd = 'M ' + nx1.toFixed(2) + ' ' + ny1.toFixed(2) + ' A ' + s.rc.toFixed(2) + ' ' + s.rc.toFixed(2) + ' 0 ' + nla + ' ' + s.sq + ' ' + nx2.toFixed(2) + ' ' + ny2.toFixed(2);
            s.el.setAttribute('d', nd);
            if (convertFromWedge) {
              s.el.setAttribute('fill', 'none');
              s.el.setAttribute('stroke', s.color);
              s.el.setAttribute('stroke-width', s.width.toFixed(2));
              s.el.setAttribute('data-orig-fill', 'none');
              s.el.setAttribute('data-orig-stroke', s.color);
              s.el.style.fill = 'none';
              s.el.style.stroke = s.color;
            }
            s.el.setAttribute('stroke-linecap', 'round');
            s.el.setAttribute('stroke-linejoin', 'round');
          });
        };

        applyRounded(strokedSegs, false);
        applyRounded(wedgeSegs, true);

        // Case C: stroked dasharray circle gauges
        svg.querySelectorAll('circle[stroke-dasharray]').forEach(c => {
          const sw = parseFloat(c.getAttribute('stroke-width') || '0');
          if (sw < 5) return;
          const parts = String(c.getAttribute('stroke-dasharray')).trim().split(/[ ,]+/).map(parseFloat).filter(x => isFinite(x));
          if (parts.length >= 2 && parts[0] > sw * 1.2) {
            const dash = Math.max(2, parts[0] - sw);
            const gap = parts[1] + sw;
            c.setAttribute('stroke-dasharray', dash.toFixed(2) + ' ' + gap.toFixed(2));
            const off = parseFloat(c.getAttribute('stroke-dashoffset') || '0');
            c.setAttribute('stroke-dashoffset', (off - sw * 0.5).toFixed(2));
            c.setAttribute('stroke-linecap', 'round');
          }
        });

        // Raise indicator circles above arcs so they never hide under round caps
        svg.querySelectorAll('circle').forEach(c => {
          const r = parseFloat(c.getAttribute('r') || '0');
          if (r >= 2.5 && r <= 16 && !c.getAttribute('stroke-dasharray')) {
            svg.appendChild(c);
          }
        });

        svg.setAttribute('data-rm-rounded', '1');
      }
      styleGaugeDots(svg, darkMode);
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
'''

src = replace_once(src, "</body>", EXTRA_JS + "\n</body>", "inject_extra_js")

compile(src, str(p), "exec")
p.write_text(src, encoding="utf-8")
print("OK! 已套用全部 7 項功能並通過語法檢查。")