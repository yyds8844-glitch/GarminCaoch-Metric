from pathlib import Path

p = Path("daily_coach.py")
src = p.read_text(encoding="utf-8")

if "def training_status_visual(" in src:
    print("已經套用過這個 UI 補丁了，無需重複執行。")
    raise SystemExit(0)

bak = p.with_suffix(".py.bak")
bak.write_text(src, encoding="utf-8")
print(f"已備份原檔 -> {bak.name}")


def replace_once(text: str, old: str, new: str, label: str) -> str:
    if old not in text:
        raise RuntimeError(f"找不到預期段落 [{label}]，已中止且未修改原檔。")
    if text.count(old) != 1:
        raise RuntimeError(f"段落 [{label}] 出現超過一次，已中止且未修改原檔。")
    return text.replace(old, new, 1)


def replace_between(text: str, start_marker: str, end_marker: str, new_block: str, label: str) -> str:
    s_idx = text.find(start_marker)
    if s_idx == -1:
        raise RuntimeError(f"找不到起點 [{label}]，已中止且未修改原檔。")
    e_idx = text.find(end_marker, s_idx + len(start_marker))
    if e_idx == -1:
        raise RuntimeError(f"找不到終點 [{label}]，已中止且未修改原檔。")
    return text[:s_idx] + new_block + text[e_idx:]


# 1. 終端機摘要：去掉 /100，跑步經濟性改耗氧優先
src = replace_once(
    src,
    'score_str = f"{rc.recovery_score:.1f} / 100" if rc.recovery_score is not None else "校準中"',
    'score_str = f"{rc.recovery_score:.1f}" if rc.recovery_score is not None else "校準中"',
    "brief_recovery_score",
)
src = replace_once(
    src,
    '''print(f" 跑力指數：{run_idx['index']:.1f} / 100（{run_idx['level_zh']}｜{run_idx['age_rank_zh']}｜閾值 {run_idx['threshold_pace']}/km）")''',
    '''print(f" 跑力指數：{run_idx['index']:.1f}（{run_idx['level_zh']}｜{run_idx['age_rank_zh']}｜閾值 {run_idx['threshold_pace']}/km）")''',
    "brief_running_index",
)
src = replace_once(
    src,
    '''f" 跑步經濟性（≥1km 跑段）：{e_lat['economy_score']:.1f}/100（{e_lat['re_tier_zh']} · 跑者前 {e_lat['top_pct']:.0f}% · {e_lat['est_re_ml_kg_km']} ml/kg/km）"''',
    '''f" 跑步經濟性（≥1km 跑段）：{e_lat['est_re_ml_kg_km']} ml/kg/km（{e_lat['re_tier_zh']} · 跑者前 {e_lat['top_pct']:.0f}% · 評分 {e_lat['economy_score']:.1f}）"''',
    "brief_economy",
)

# 2. 跑步經濟性圖表：耗氧量 (ml/kg/km) 改為主軸長條圖，評分退為副軸參考線
NEW_ECON_FN = '''def build_plotly_div_economy(econ_summary: dict[str, Any]) -> tuple[str, Optional[dict[str, Any]]]:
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


'''
src = replace_between(
    src,
    "def build_plotly_div_economy(econ_summary: dict[str, Any]) -> tuple[str, Optional[dict[str, Any]]]:",
    "def build_plotly_div_recovery(recoveries: list[CoachRecovery]) -> tuple[str, dict[str, Any]]:",
    NEW_ECON_FN,
    "build_plotly_div_economy",
)

# 3. 新增 Garmin 風格訓練狀態圖標 helper
NEW_STATUS_HELPER = '''def badge_color(level_code: str) -> str:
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
    return icons.get(key, icons["Calibrating"])'''

src = replace_once(
    src,
    'def badge_color(level_code: str) -> str:\n    return {"Prime": "#34C759", "Primed": "#007AFF", "Recovering": "#FF9500", "Strained": "#FF6B00", "Rest": "#FF3B30"}.get(level_code, "#86868B")',
    NEW_STATUS_HELPER,
    "training_status_visual",
)

# 4. 跑步經濟性卡片主數字改為耗氧量 (ml/kg/km)，變化標籤優先顯示耗氧變化
src = replace_once(
    src,
    '''            delta_tag = bi(
                f"較先前 {d_sc:+.1f} 分 · {d_ml:+.1f} ml/kg/km",
                f"{d_sc:+.1f} pts vs avg · {d_ml:+.1f} ml/kg/km",
                tag="span", cls=f"pill {'pill-green' if d_sc >= 0 else 'pill-amber'}",
            )''',
    '''            delta_tag = bi(
                f"較先前 {d_ml:+.1f} ml/kg/km · 評分 {d_sc:+.1f}",
                f"{d_ml:+.1f} ml/kg/km vs avg · {d_sc:+.1f} pts",
                tag="span", cls=f"pill {'pill-green' if d_ml <= 0 else 'pill-amber'}",
            )''',
    "econ_delta_tag",
)

src = replace_once(
    src,
    '''            f'<span class="big-num" style="color:{e_lat["re_color"]}">{e_lat["economy_score"]:.1f}</span>'
            f'<span class="pill" style="background:{e_lat["re_color"]};color:#fff;">' + bi(e_lat["re_tier_zh"] + f" · 前 {e_lat['top_pct']:.0f}%", e_lat["re_tier_en"] + f" · Top {e_lat['top_pct']:.0f}%") + '</span>'
            f'{delta_tag}</div>'
            f'<p class="sub-lead">' + bi(f"估計耗氧 {e_lat['est_re_ml_kg_km']} ml/kg/km（越低越省力） · {e_lat['segment_distance_m']/1000:.2f} km @ {e_lat['avg_pace_str']}/km", f"Est. O2 Cost {e_lat['est_re_ml_kg_km']} ml/kg/km (lower = better) · {e_lat['segment_distance_m']/1000:.2f} km @ {e_lat['avg_pace_str']}/km") + '</p>' ''',
    '''            f'<span class="big-num" style="color:{e_lat["re_color"]}">{e_lat["est_re_ml_kg_km"]}</span>'
            f'<span class="hero-unit">ml/kg/km</span>'
            f'<span class="pill" style="background:{e_lat["re_color"]};color:#fff;">' + bi(e_lat["re_tier_zh"] + f" · 前 {e_lat['top_pct']:.0f}%", e_lat["re_tier_en"] + f" · Top {e_lat['top_pct']:.0f}%") + '</span>'
            f'{delta_tag}</div>'
            f'<p class="sub-lead">' + bi(f"估計耗氧量（越低越省力） · 綜合評分 {e_lat['economy_score']:.1f} · {e_lat['segment_distance_m']/1000:.2f} km @ {e_lat['avg_pace_str']}/km", f"Est. O2 Cost (lower = better) · Score {e_lat['economy_score']:.1f} · {e_lat['segment_distance_m']/1000:.2f} km @ {e_lat['avg_pace_str']}/km") + '</p>' ''',
    "econ_hero_temp_check",
) if False else src

OLD_ECON_HERO = (
    '''            f'<span class="big-num" style="color:{e_lat["re_color"]}">{e_lat["economy_score"]:.1f}</span>'\n'''
    '''            f'<span class="pill" style="background:{e_lat["re_color"]};color:#fff;">' + bi(e_lat["re_tier_zh"] + f" · 前 {e_lat['top_pct']:.0f}%", e_lat["re_tier_en"] + f" · Top {e_lat['top_pct']:.0f}%") + '</span>'\n'''
    '''            f'{delta_tag}</div>'\n'''
    '''            f'<p class="sub-lead">' + bi(f"估計耗氧 {e_lat['est_re_ml_kg_km']} ml/kg/km（越低越省力） · {e_lat['segment_distance_m']/1000:.2f} km @ {e_lat['avg_pace_str']}/km", f"Est. O2 Cost {e_lat['est_re_ml_kg_km']} ml/kg/km (lower = better) · {e_lat['segment_distance_m']/1000:.2f} km @ {e_lat['avg_pace_str']}/km") + '</p>' '''
).rstrip()

NEW_ECON_HERO = (
    '''            f'<span class="big-num" style="color:{e_lat["re_color"]}">{e_lat["est_re_ml_kg_km"]}</span>'\n'''
    '''            f'<span class="hero-unit">ml/kg/km</span>'\n'''
    '''            f'<span class="pill" style="background:{e_lat["re_color"]};color:#fff;">' + bi(e_lat["re_tier_zh"] + f" · 前 {e_lat['top_pct']:.0f}%", e_lat["re_tier_en"] + f" · Top {e_lat['top_pct']:.0f}%") + '</span>'\n'''
    '''            f'{delta_tag}</div>'\n'''
    '''            f'<p class="sub-lead">' + bi(f"估計耗氧量（越低越省力） · 綜合評分 {e_lat['economy_score']:.1f} · {e_lat['segment_distance_m']/1000:.2f} km @ {e_lat['avg_pace_str']}/km", f"Est. O2 Cost (lower = better) · Score {e_lat['economy_score']:.1f} · {e_lat['segment_distance_m']/1000:.2f} km @ {e_lat['avg_pace_str']}/km") + '</p>' '''
).rstrip()

src = replace_once(src, OLD_ECON_HERO, NEW_ECON_HERO, "econ_hero")

# 5. Insight 標題顏色改用 CSS 變數（支援深色模式）
src = replace_once(src, 'style="color:#248A3D;"', 'style="color:var(--insight-good-ink);"', "insight_good_color")
src = replace_once(src, 'style="color:#B25000;"', 'style="color:var(--insight-warn-ink);"', "insight_warn_color")

# 6. 樣式表：完整淺色／深色 CSS 變數 + 防閃白腳本 + 圖標與切換鈕樣式
NEW_HEAD_STYLE = r'''<script>__PLOTLY_JS__</script>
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
'''

src = replace_between(
    src,
    "<script>__PLOTLY_JS__</script>\n<style>",
    "</head>",
    NEW_HEAD_STYLE,
    "head_style",
)

# 7. 頂部列新增深色／淺色切換按鈕
OLD_TOPBAR_RIGHT = '''    <div class="topbar-right">
      <span class="athlete-chip">__PROF_BADGE__</span>
      <div class="lang-switch" role="group" aria-label="Language">
        <button type="button" id="btn-zh" class="active" onclick="setLang('zh')">中文</button>
        <button type="button" id="btn-en" onclick="setLang('en')">EN</button>
      </div>
    </div>'''
NEW_TOPBAR_RIGHT = '''    <div class="topbar-right">
      <span class="athlete-chip">__PROF_BADGE__</span>
      <button type="button" id="btn-theme" class="theme-btn" onclick="toggleTheme()" aria-label="切換深色模式" title="切換深色模式">
        <svg class="icon-moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>
        <svg class="icon-sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4.5"/><line x1="12" y1="2.5" x2="12" y2="5"/><line x1="12" y1="19" x2="12" y2="21.5"/><line x1="4.22" y1="4.22" x2="5.99" y2="5.99"/><line x1="18.01" y1="18.01" x2="19.78" y2="19.78"/><line x1="2.5" y1="12" x2="5" y2="12"/><line x1="19" y1="12" x2="21.5" y2="12"/><line x1="4.22" y1="19.78" x2="5.99" y2="18.01"/><line x1="18.01" y1="5.99" x2="19.78" y2="4.22"/></svg>
      </button>
      <div class="lang-switch" role="group" aria-label="Language">
        <button type="button" id="btn-zh" class="active" onclick="setLang('zh')">中文</button>
        <button type="button" id="btn-en" onclick="setLang('en')">EN</button>
      </div>
    </div>'''
src = replace_once(src, OLD_TOPBAR_RIGHT, NEW_TOPBAR_RIGHT, "topbar_right")

# 8. KPI 卡片：去掉恢復 & 跑力指數的 /100，訓練狀態加入圖標徽章
OLD_KPI_BLOCK = '''      <div class="kpi-val" style="color:__BADGE_BG__">__SCORE__ <span class="kpi-unit">/100</span></div>
      <div class="kpi-sub">__REC_SUB__</div>
    </div>

    <div class="card kpi-card">
      <div class="kpi-top">
        <span class="eyebrow" data-zh="跑力指數" data-en="Running Index">跑力指數</span>
        <span class="pill" style="background:__IDX_COLOR__;color:#fff;">__IDX_AGE_RANK__</span>
      </div>
      <div class="kpi-val" style="color:#007AFF">__IDX_VAL__ <span class="kpi-unit">/100</span></div>
      <div class="kpi-sub">__IDX_SUB__</div>
    </div>

    <div class="card kpi-card">
      <div class="kpi-top">
        <span class="eyebrow" data-zh="訓練狀態" data-en="Training Status">訓練狀態</span>
        <span class="pill pill-neutral">ACWR __ACWR__</span>
      </div>
      <div class="kpi-val" style="font-size:24px;margin:12px 0 8px;">__ST_LABEL__</div>
      <div class="kpi-sub">CTL __CTL__ · ATL __ATL__ · TSB __TSB__</div>'''

NEW_KPI_BLOCK = '''      <div class="kpi-val" style="color:__BADGE_BG__">__SCORE__</div>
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
      <div class="kpi-sub">CTL __CTL__ · ATL __ATL__ · TSB __TSB__</div>'''
src = replace_once(src, OLD_KPI_BLOCK, NEW_KPI_BLOCK, "kpi_cards")

# 建議區同步放上小型狀態圖標
src = replace_once(
    src,
    '<p class="subtle" style="margin:0 0 12px;">__ST_ADVICE__</p>',
    '<p class="subtle st-advice-row" style="margin:0 0 12px;"><span class="st-icon-mini" style="background:__ST_COLOR__;color:#fff;">__ST_ICON__</span><span>__ST_ADVICE__</span></p>',
    "st_advice_icon",
)

# 經濟性區塊副標題微調
src = replace_once(
    src,
    '<span class="subtle" data-zh="動態百分位加權與耗氧量估算" data-en="Weighted dynamics percentile & O2 cost">動態百分位加權與耗氧量估算</span>',
    '<span class="subtle" data-zh="耗氧量估算為主 · 附動態百分位加權" data-en="Primary O2 cost · Weighted dynamics percentile">耗氧量估算為主 · 附動態百分位加權</span>',
    "econ_subtitle",
)

# 9. 加入深色模式 JS（含 Plotly 全圖表 & SVG 儀表盤自動換色）
NEW_SCRIPT_BLOCK = r'''<script>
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
'''

src = replace_between(
    src,
    "<script>\nconst CHART_I18N = __CHART_I18N__;",
    "</body>",
    NEW_SCRIPT_BLOCK,
    "script_block",
)

# 10. 補上訓練狀態圖標變數替換
src = replace_once(
    src,
    'b_col = badge_color(rc.level_code)',
    'b_col = badge_color(rc.level_code)\n    st_color, st_icon_svg = training_status_visual(st.status_code)',
    "st_visual_vars",
)
src = replace_once(
    src,
    '"__ST_LABEL__": bi(st.status_zh, st_en_name),',
    '"__ST_LABEL__": bi(st.status_zh, st_en_name),\n        "__ST_CODE__": esc(st.status_code),\n        "__ST_COLOR__": st_color,\n        "__ST_ICON__": st_icon_svg,',
    "st_replacements",
)

# 語法檢查後才寫入
compile(src, str(p), "exec")
p.write_text(src, encoding="utf-8")
print("OK! daily_coach.py 已更新並通過語法檢查。")