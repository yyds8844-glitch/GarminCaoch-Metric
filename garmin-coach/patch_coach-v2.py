#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自動套用 daily_coach.py 修改 1–5（接線 garmin_native_metrics.py）
執行方式（在專案資料夾的 CMD 中）：
    python patch_coach-v2.py

安全機制：
1. 修改前自動備份 daily_coach.py -> daily_coach.py.bak（不覆蓋既有備份）
2. 已套用過的項目會顯示 [SKIP]，可重複安全執行
3. 找不到的錨點會顯示 [MISS] 並列出提示，不會破壞原檔
4. 寫入前先以 ast.parse 驗證 Python 語法，若有任何語法錯誤絕不覆寫原檔
5. 同時檢查 garmin_native_metrics.py 語法，若本機 Python < 3.12 會自動修補 f-string 反斜線問題
"""

from __future__ import annotations

import ast
import py_compile
import re
import shutil
import sys
from pathlib import Path

TARGET = Path("daily_coach.py")
BACKUP = Path("daily_coach.py.bak")
GNM_FILE = Path("garmin_native_metrics.py")

ok_list: list[str] = []
skip_list: list[str] = []
miss_list: list[str] = []


def mark(status: str, label: str, detail: str = "") -> None:
    msg = f"[{status}] {label}" + (f" — {detail}" if detail else "")
    print(msg)
    if status == "OK":
        ok_list.append(label)
    elif status == "SKIP":
        skip_list.append(label)
    else:
        miss_list.append(f"{label}: {detail}" if detail else label)


def find_matching_delim(text: str, open_idx: int, open_ch: str, close_ch: str) -> int:
    """找到與 open_idx 對應的閉括號，自動跳過字串與註解。"""
    n = len(text)
    depth = 0
    i = open_idx
    quote: str | None = None
    in_comment = False
    triple_dq = chr(34) * 3
    triple_sq = chr(39) * 3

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
        if text[i : i + 3] in (triple_dq, triple_sq):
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


def find_func_span(text: str, func_name: str) -> tuple[int, int] | None:
    """找出頂層 def <func_name>(...) 函式的 (start, end) 字元範圍。"""
    m = re.search(rf"^def\s+{re.escape(func_name)}\s*\(", text, flags=re.MULTILINE)
    if not m:
        return None
    start = m.start()
    next_top = re.search(r"^(?:def|class)\s+\w+", text[m.end() :], flags=re.MULTILINE)
    end = m.end() + next_top.start() if next_top else len(text)
    return start, end


def ensure_trailing_comma(segment: str) -> str:
    """若括號內最後一個有效程式碼字元不是逗號或左括號，補上逗號。"""
    lines = segment.splitlines(keepends=True)
    for idx in range(len(lines) - 1, -1, -1):
        raw = lines[idx]
        code_part = raw.split("#", 1)[0].rstrip()
        if not code_part:
            continue
        if code_part.endswith((",", "(", "{", "[")):
            return segment
        insert_pos = len(code_part)
        lines[idx] = raw[:insert_pos] + "," + raw[insert_pos:]
        return "".join(lines)
    return segment


def detect_newline(raw_bytes: bytes) -> str:
    return "\r\n" if b"\r\n" in raw_bytes else "\n"


def patch_mod1(src: str) -> str:
    label = "修改1: 匯入 garmin_native_metrics"
    if re.search(r"^\s*import\s+garmin_native_metrics\s+as\s+gnm\b", src, re.MULTILINE):
        mark("SKIP", label, "已經存在")
        return src
    m = re.search(r"^([ \t]*import\s+training_status\s+as\s+ts[^\n]*\n)", src, re.MULTILINE)
    if not m:
        mark("MISS", label, "找不到 'import training_status as ts'")
        return src
    mark("OK", label)
    return src[: m.end()] + "import garmin_native_metrics as gnm\n" + src[m.end() :]


def patch_mod2(src: str) -> str:
    label = "修改2: incremental_sync() 快取睡眠分期與壓力"
    if "update_wellness_cache_from_api" in src:
        mark("SKIP", label, "已經存在")
        return src
    pattern = re.compile(
        r"^([ \t]*)for\s+metric_key,\s*items\s+in\s+[^\n]*sleep_score[^\n]*:.*?"
        r"^[ \t]*daily\[ds\]\[metric_key\]\s*=\s*val[ \t]*\n",
        re.MULTILINE | re.DOTALL,
    )
    m = pattern.search(src)
    if not m:
        mark("MISS", label, "找不到寫入 daily[ds][metric_key] = val 的迴圈")
        return src
    ind = m.group(1)
    snippet = (
        f"\n{ind}# 額外快取睡眠分期（Deep/REM/Light/Awake）與每日壓力，不改動 my_data.csv\n"
        f"{ind}gnm.update_wellness_cache_from_api(\n"
        f"{ind}    sleep_items=sleep_items,\n"
        f"{ind}    summary_items=summary_items,\n"
        f"{ind}    normalize_date_fn=fg.normalize_date,\n"
        f'{ind}    date_paths=fg.FIELD_PATHS["record_date"],\n'
        f"{ind}    pick_raw_fn=fg.pick_raw,\n"
        f"{ind})\n"
    )
    mark("OK", label)
    return src[: m.end()] + snippet + src[m.end() :]


def patch_mod3(src: str) -> str:
    lbl_sig = "修改3a: save_dashboard_html() 函式參數"
    span = find_func_span(src, "save_dashboard_html")
    if not span:
        mark("MISS", lbl_sig, "找不到 def save_dashboard_html(")
        return src

    s, e = span
    fn_head_m = re.search(r"^def\s+save_dashboard_html\s*\(", src[s:e], re.MULTILINE)
    if not fn_head_m:
        mark("MISS", lbl_sig, "無法解析函式簽章")
        return src

    open_p = s + fn_head_m.end() - 1
    close_p = find_matching_delim(src, open_p, "(", ")")
    if close_p == -1:
        mark("MISS", lbl_sig, "找不到參數列結尾括號")
        return src

    sig_body = src[open_p + 1 : close_p]
    if "readiness_list" in sig_body and "running_tolerance" in sig_body and "endurance_score" in sig_body:
        mark("SKIP", lbl_sig, "參數已存在")
    else:
        im = re.search(r"\n([ \t]+)\w+\s*:", sig_body)
        p_ind = im.group(1) if im else "    "
        new_body = ensure_trailing_comma(sig_body)
        if "\n" in sig_body:
            if not new_body.endswith("\n"):
                new_body += "\n"
            new_params = (
                f"{p_ind}readiness_list=None,\n"
                f"{p_ind}running_tolerance=None,\n"
                f"{p_ind}endurance_score=None,\n"
            )
        else:
            new_params = " readiness_list=None, running_tolerance=None, endurance_score=None"
        src = src[: open_p + 1] + new_body + new_params + src[close_p:]
        mark("OK", lbl_sig)

    span = find_func_span(src, "save_dashboard_html")
    assert span is not None
    s, e = span
    body = src[s:e]

    lbl_vars = "修改3b: save_dashboard_html() 渲染變數"
    if "svg_readiness = gnm.render_training_readiness_gauge_svg" in body:
        mark("SKIP", lbl_vars, "已經存在")
    else:
        hm = re.search(r"^([ \t]*)svg_hrv\s*=\s*am\.render_garmin_hrv_gauge_svg\s*\(", body, re.MULTILINE)
        if not hm:
            mark("MISS", lbl_vars, "找不到 svg_hrv = am.render_garmin_hrv_gauge_svg(...)")
        else:
            ind = hm.group(1)
            cp = find_matching_delim(body, hm.end() - 1, "(", ")")
            nl = body.find("\n", cp)
            insert_pos = len(body) if nl == -1 else nl + 1
            vars_block = (
                f"{ind}tr_today = readiness_list[-1]\n"
                f"{ind}svg_readiness = gnm.render_training_readiness_gauge_svg(tr_today)\n"
                f"{ind}svg_endurance = gnm.render_garmin_endurance_gauge_svg(endurance_score, profile.sex)\n"
                f"{ind}tr_detail_html = gnm.render_readiness_detail_html(tr_today)\n"
                f"{ind}rt_card_html = gnm.render_running_tolerance_card_html(running_tolerance)\n"
                f"{ind}es_breakdown_html = gnm.render_endurance_breakdown_html(endurance_score)\n"
            )
            body = body[:insert_pos] + vars_block + body[insert_pos:]
            mark("OK", lbl_vars)

    lbl_sb = "修改3c: score_disp 與 b_col 改讀 tr_today"
    if "score_disp = str(tr_today.score)" in body and "b_col = tr_today.color" in body:
        mark("SKIP", lbl_sb, "已經更新")
    else:
        new_body, n1 = re.subn(
            r"^([ \t]*)score_disp\s*=\s*[^\n]+",
            r'\1score_disp = str(tr_today.score) if tr_today.score is not None else "—"',
            body,
            count=1,
            flags=re.MULTILINE,
        )
        body = new_body
        new_body, n2 = re.subn(
            r"^([ \t]*)b_col\s*=\s*[^\n]+",
            r"\1b_col = tr_today.color",
            body,
            count=1,
            flags=re.MULTILINE,
        )
        body = new_body
        if n1 and n2:
            mark("OK", lbl_sb)
        elif n1 or n2:
            miss_part = "score_disp" if not n1 else "b_col"
            mark("OK", lbl_sb, f"已更新其中一項（未找到 {miss_part}）")
        else:
            mark("MISS", lbl_sb, "在 save_dashboard_html 內找不到 score_disp = / b_col =")

    return src[:s] + body + src[e:]


def patch_mod4(src: str) -> str:
    # 4a) 導覽列加入耐受度連結
    lbl_nav = "修改4a: 導覽列加入「跑步耐受度」"
    if 'href="#tolerance"' in src:
        mark("SKIP", lbl_nav, "已經存在")
    else:
        nm = re.search(r'(<nav[^>]*class="nav-links"[^>]*>)', src)
        if not nm:
            mark("MISS", lbl_nav, '找不到 <nav class="nav-links">')
        else:
            ins = '\n      <a href="#tolerance" data-zh="跑步耐受度" data-en="Tolerance">跑步耐受度</a>'
            src = src[: nm.end()] + ins + src[nm.end() :]
            mark("OK", lbl_nav)

    # 4b) 第一張 KPI 標題改為訓練完備度
    lbl_kpi = "修改4b: 第一張 KPI 標題改為訓練完備度"
    if 'data-en="Training Readiness"' in src:
        mark("SKIP", lbl_kpi, "已經更新")
    else:
        new_src, n = re.subn(
            r'<span[^>]*class="eyebrow"[^>]*>[^<]*(?:恢復評分|Recovery Score)[^<]*</span>',
            '<span class="eyebrow" data-zh="訓練完備度" data-en="Training Readiness">訓練完備度</span>',
            src,
            count=1,
        )
        if n:
            src = new_src
            mark("OK", lbl_kpi)
        else:
            mark("MISS", lbl_kpi, "找不到含「恢復評分 / Recovery Score」的 eyebrow 標題")

    # 4c) trio-grid 網格加入 Training Readiness 與 Endurance Score 儀表盤
    lbl_trio = "修改4c: 儀表盤網格加入完備度與耐力分數"
    if "__SVG_READINESS__" in src and "__SVG_ENDURANCE__" in src:
        mark("SKIP", lbl_trio, "已經存在")
    else:
        tm = re.search(r'<div\s+class="trio-grid"(?:\s*style="[^"]*")?\s*>', src)
        if not tm:
            mark("MISS", lbl_trio, '找不到 <div class="trio-grid">')
        else:
            new_tag = '<div class="trio-grid" style="grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));">'
            src = src[: tm.start()] + new_tag + src[tm.end() :]
            vo2_card_m = re.search(
                r'([ \t]*)(<div\s+class="card\s+gauge-card">\s*__SVG_VO2__\s*</div>)',
                src,
            )
            if vo2_card_m:
                ind = vo2_card_m.group(1)
                vo2_card = vo2_card_m.group(2)
                repl = (
                    f'{ind}<div class="card gauge-card">__SVG_READINESS__</div>\n'
                    f"{ind}{vo2_card}\n"
                    f'{ind}<div class="card gauge-card">\n'
                    f"{ind}  __SVG_ENDURANCE__\n"
                    f'{ind}  <div style="width:100%;padding:0 4px;">__ES_BREAKDOWN__</div>\n'
                    f"{ind}</div>"
                )
                src = src[: vo2_card_m.start()] + repl + src[vo2_card_m.end() :]
                mark("OK", lbl_trio)
            else:
                ins_at = tm.start() + len(new_tag)
                add = (
                    '\n    <div class="card gauge-card">__SVG_READINESS__</div>'
                    '\n    <div class="card gauge-card">\n      __SVG_ENDURANCE__\n'
                    '      <div style="width:100%;padding:0 4px;">__ES_BREAKDOWN__</div>\n    </div>'
                )
                src = src[:ins_at] + add + src[ins_at:]
                mark("OK", lbl_trio, "已插入 trio-grid 開頭")

    # 4d) 替換 __REC_ADVICE__ 與 __BREAKDOWN__
    lbl_ph = "修改4d: 替換 __REC_ADVICE__ / __BREAKDOWN__"
    if "__TR_COMMENTARY__" in src and "__TR_DETAIL__" in src:
        mark("SKIP", lbl_ph, "已經替換")
    else:
        did = []
        if "__REC_ADVICE__" in src:
            src = src.replace("__REC_ADVICE__", "__TR_COMMENTARY__")
            did.append("__REC_ADVICE__")
        if "__BREAKDOWN__" in src:
            src = src.replace("__BREAKDOWN__", "__TR_DETAIL__")
            did.append("__BREAKDOWN__")
        if len(did) == 2:
            mark("OK", lbl_ph)
        elif did:
            mark("OK", lbl_ph, f"已替換 {did}（另一個 placeholder 未找到）")
        else:
            mark("MISS", lbl_ph, "找不到 __REC_ADVICE__ 或 __BREAKDOWN__")

    # 4e) 在 #economy 正上方插入 Running Tolerance 區塊
    lbl_tol = "修改4e: 插入 #tolerance Running Tolerance 區塊"
    if 'id="tolerance"' in src or "__RT_CARD__" in src:
        mark("SKIP", lbl_tol, "已經存在")
    else:
        em = re.search(r'^([ \t]*)<div\s+class="section-head"\s+id="economy">', src, re.MULTILINE)
        if not em:
            mark("MISS", lbl_tol, '找不到 <div class="section-head" id="economy">')
        else:
            ind = em.group(1)
            block = (
                f'{ind}<div class="section-head" id="tolerance">\n'
                f'{ind}  <h2 data-zh="跑步耐受度與週跑量上限" data-en="Running Tolerance & Weekly Cap">跑步耐受度與週跑量上限</h2>\n'
                f'{ind}  <span class="subtle" data-zh="生物力學衝擊負荷 · 純跑量歷史推算（非 VO2 Max）" data-en="Biomechanical impact load · History-based cap">生物力學衝擊負荷 · 純跑量歷史推算（非 VO2 Max）</span>\n'
                f'{ind}</div>\n'
                f'{ind}__RT_CARD__\n\n'
            )
            src = src[: em.start()] + block + src[em.start() :]
            mark("OK", lbl_tol)

    # 4f) replacements 字典尾端補上/覆寫新 placeholder（優先於 save_dashboard_html 內搜尋）
    lbl_rep = "修改4f: replacements 字典補上新 placeholder"
    span = find_func_span(src, "save_dashboard_html")
    search_start, search_end = span if span else (0, len(src))
    rm = re.search(r"^[ \t]*replacements\s*=\s*\{", src[search_start:search_end], re.MULTILINE)
    if not rm:
        mark("MISS", lbl_rep, "找不到 replacements = {")
    else:
        open_b = search_start + rm.end() - 1
        close_b = find_matching_delim(src, open_b, "{", "}")
        if close_b == -1:
            mark("MISS", lbl_rep, "找不到 replacements 字典結尾 }")
        else:
            dict_body = src[open_b + 1 : close_b]
            if '"__SVG_READINESS__"' in dict_body and '"__RT_CARD__"' in dict_body:
                mark("SKIP", lbl_rep, "已經存在")
            else:
                im = re.search(r"\n([ \t]+)['\"]", dict_body)
                d_ind = im.group(1) if im else "        "
                new_body = ensure_trailing_comma(dict_body)
                if not new_body.endswith("\n"):
                    new_body += "\n"
                add_lines = (
                    f'{d_ind}"__SVG_READINESS__": svg_readiness,\n'
                    f'{d_ind}"__SVG_ENDURANCE__": svg_endurance,\n'
                    f'{d_ind}"__ES_BREAKDOWN__": es_breakdown_html,\n'
                    f'{d_ind}"__TR_COMMENTARY__": gnm._bi(tr_today.commentary_zh, tr_today.commentary_en),\n'
                    f'{d_ind}"__TR_DETAIL__": tr_detail_html,\n'
                    f'{d_ind}"__RT_CARD__": rt_card_html,\n'
                    f'{d_ind}"__REC_LEVEL__": gnm._bi(tr_today.band_zh, tr_today.band_code),\n'
                    f'{d_ind}"__REC_SUB__": gnm._bi(f"{{tr_today.band_sub_zh}} · 恢復剩餘 {{tr_today.recovery_hours:.0f}}h", f"{{tr_today.band_sub_en}} · {{tr_today.recovery_hours:.0f}}h recovery"),\n'
                )
                src = src[: open_b + 1] + new_body + add_lines + src[close_b:]
                mark("OK", lbl_rep)

    return src


def patch_mod5(src: str) -> str:
    label = "修改5: main() 呼叫三大新引擎並傳入 save_dashboard_html()"
    span = find_func_span(src, "main")
    if not span:
        mark("MISS", label, "找不到 def main(")
        return src
    s, e = span
    body = src[s:e]

    call_m = re.search(r"^([ \t]*)(?:[\w.]+\s*=\s*)?save_dashboard_html\s*\(", body, re.MULTILINE)
    if not call_m:
        mark("MISS", label, "在 main() 裡找不到 save_dashboard_html(...)")
        return src

    if "gnm.compute_training_readiness_series" in body and "readiness_list=" in body:
        mark("SKIP", label, "已經存在")
        return src

    ind = call_m.group(1)
    open_p = call_m.end() - 1
    close_p = find_matching_delim(body, open_p, "(", ")")
    if close_p == -1:
        mark("MISS", label, "找不到 save_dashboard_html(...) 的結尾括號")
        return src

    call_inner = body[open_p + 1 : close_p]
    if "readiness_list=" not in call_inner:
        ai_m = re.search(r"\n([ \t]+)\w+", call_inner)
        a_ind = ai_m.group(1) if ai_m else ind + "    "
        new_inner = ensure_trailing_comma(call_inner)
        if "\n" in call_inner:
            if not new_inner.endswith("\n"):
                new_inner += "\n"
            extra_args = (
                f"{a_ind}readiness_list=readiness_list,\n"
                f"{a_ind}running_tolerance=running_tolerance,\n"
                f"{a_ind}endurance_score=endurance_score,\n"
            )
            body = body[: open_p + 1] + new_inner + extra_args + body[close_p:]
        else:
            extra_args = (
                " readiness_list=readiness_list,"
                " running_tolerance=running_tolerance,"
                " endurance_score=endurance_score"
            )
            body = body[: open_p + 1] + new_inner + extra_args + body[close_p:]

    if "gnm.compute_training_readiness_series" not in body:
        calc_block = (
            f"{ind}wellness_cache = gnm.load_wellness_cache()\n"
            f"{ind}readiness_list = gnm.compute_training_readiness_series(\n"
            f"{ind}    statuses=statuses,\n"
            f"{ind}    recoveries=recoveries,\n"
            f"{ind}    meta_map=meta_map,\n"
            f"{ind}    wellness_cache=wellness_cache,\n"
            f"{ind}    low_ctl_threshold=LOW_CTL_THRESHOLD,\n"
            f"{ind})\n"
            f"{ind}running_tolerance = gnm.compute_running_tolerance(\n"
            f"{ind}    ref_date_str=statuses[-1].date,\n"
            f"{ind}    meta_map=meta_map,\n"
            f"{ind}    main_runs=main_runs,\n"
            f"{ind}    readiness_today=readiness_list[-1],\n"
            f"{ind})\n"
            f"{ind}endurance_score = gnm.compute_endurance_score(\n"
            f"{ind}    ref_date_str=statuses[-1].date,\n"
            f"{ind}    profile=profile,\n"
            f"{ind}    statuses=statuses,\n"
            f"{ind}    meta_map=meta_map,\n"
            f"{ind}    main_runs=main_runs,\n"
            f"{ind})\n\n"
        )
        body = body[: call_m.start()] + calc_block + body[call_m.start() :]

    mark("OK", label)
    return src[:s] + body + src[e:]


def check_and_fix_gnm() -> None:
    if not GNM_FILE.exists():
        print(f"[WARN] 同資料夾找不到 {GNM_FILE.name}，記得先存好它再執行 daily_coach.py。")
        return
    try:
        py_compile.compile(str(GNM_FILE), doraise=True)
        print(f"[OK] {GNM_FILE.name} 語法檢查通過")
        return
    except py_compile.PyCompileError as exc:
        if sys.version_info >= (3, 12):
            print(f"[WARN] {GNM_FILE.name} 語法有問題：{exc.msg}")
            return

    # Python < 3.12 自動修補 f-string 內的反斜線
    raw = GNM_FILE.read_bytes()
    nl = detect_newline(raw)
    txt = raw.decode("utf-8-sig").replace("\r\n", "\n")
    fixed = txt

    old_st_line = (
        '        dp, rp, lp, ap = st.get("deep_pct", 0), st.get("rem_pct", 0), '
        'st.get("light_pct", 0), st.get("awake_pct", 0)\n'
    )
    new_st_line = (
        old_st_line
        + '        dm_m, rm_m, lm_m, am_m = st.get("deep_min", 0), st.get("rem_min", 0), '
        'st.get("light_min", 0), st.get("awake_min", 0)\n'
    )
    if old_st_line in fixed and "dm_m, rm_m" not in fixed:
        fixed = fixed.replace(old_st_line, new_st_line, 1)
        fixed = fixed.replace('st.get(\\"deep_min\\",0)', "dm_m")
        fixed = fixed.replace('st.get(\\"rem_min\\",0)', "rm_m")
        fixed = fixed.replace('st.get(\\"light_min\\",0)', "lm_m")
        fixed = fixed.replace('st.get(\\"awake_min\\",0)', "am_m")

    old_es_ret = (
        '    dec_str = f"{es[\'avg_decoupling_pct\']:+.1f}%" '
        'if es["avg_decoupling_pct"] is not None else "—"\n'
    )
    new_es_ret = (
        old_es_ret
        + '    es_aw = es["active_weeks_12w"]\n'
        + '    es_hrs = es["avg_weekly_hrs_84d"]\n'
        + '    es_long = es["longest_session_min"]\n'
    )
    if old_es_ret in fixed and "es_aw =" not in fixed:
        fixed = fixed.replace(old_es_ret, new_es_ret, 1)
        fixed = fixed.replace('es[\\"active_weeks_12w\\"]', "es_aw")
        fixed = fixed.replace('es[\\"avg_weekly_hrs_84d\\"]', "es_hrs")
        fixed = fixed.replace('es[\\"longest_session_min\\"]', "es_long")

    if fixed != txt:
        try:
            ast.parse(fixed, filename=str(GNM_FILE))
            gnm_bak = GNM_FILE.with_suffix(".py.bak")
            if not gnm_bak.exists():
                shutil.copy2(GNM_FILE, gnm_bak)
            GNM_FILE.write_bytes(fixed.replace("\n", nl).encode("utf-8"))
            print(f"[OK] 已自動修補 {GNM_FILE.name}（相容 Python {sys.version_info.major}.{sys.version_info.minor}）")
            return
        except SyntaxError as exc2:
            print(f"[WARN] {GNM_FILE.name} 自動修補未通過（原檔未改）：第 {exc2.lineno} 行 — {exc2.msg}")
            return
    print(f"[WARN] {GNM_FILE.name} 語法檢查未通過（Python < 3.12 不支援 f-string 反斜線），請貼上錯誤訊息給我修。")


def main() -> int:
    if not TARGET.exists():
        print(f"[ERROR] 在目前資料夾找不到 {TARGET.name}：{Path.cwd()}")
        print("請把 patch_coach-v2.py 放到和 daily_coach.py 同一個資料夾後再執行。")
        return 1

    raw_bytes = TARGET.read_bytes()
    newline = detect_newline(raw_bytes)
    orig = raw_bytes.decode("utf-8-sig").replace("\r\n", "\n")

    updated = orig
    updated = patch_mod1(updated)
    updated = patch_mod2(updated)
    updated = patch_mod3(updated)
    updated = patch_mod4(updated)
    updated = patch_mod5(updated)

    print("-" * 50)
    if updated == orig:
        print("daily_coach.py 沒有需要寫入的新變更。")
    else:
        try:
            ast.parse(updated, filename=str(TARGET))
        except SyntaxError as exc:
            print(f"[ABORT] 自動修改後語法驗證失敗（原檔未更動）：第 {exc.lineno} 行 — {exc.msg}")
            print("請把這段訊息和 daily_coach.py 上傳給我處理。")
            return 2

        if not BACKUP.exists():
            shutil.copy2(TARGET, BACKUP)
            print(f"[BACKUP] 已備份原檔 -> {BACKUP.name}")
        else:
            print(f"[BACKUP] 保留既有備份 {BACKUP.name}")

        out_bytes = updated.replace("\n", newline).encode("utf-8")
        TARGET.write_bytes(out_bytes)
        print(f"[SAVED] 已更新 {TARGET.name}（語法檢查通過）")

    check_and_fix_gnm()

    print("-" * 50)
    print(f"結果：成功 {len(ok_list)} 項 / 跳過 {len(skip_list)} 項 / 未找到 {len(miss_list)} 項")
    if miss_list:
        print("以下項目未能自動定位，請將這段輸出（或 daily_coach.py）貼給我：")
        for item in miss_list:
            print("  - " + item)
        return 3

    print("全部完成！現在可以在 CMD 執行：")
    print("  python daily_coach.py --sync-days 14")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
