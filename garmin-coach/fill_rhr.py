from __future__ import annotations

import csv
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Optional

from garmin_personal_api import (
    GarminPersonalApiClient,
    GarminPersonalApiError,
    HttpError,
    PersonalApiAuthenticator,
)

CSV_PATH = Path("my_data.csv")
RHR_PATHS = [
    "restingHeartRate",
    "resting_heart_rate",
    "restingHeartRateInBeatsPerMinute",
    "currentDayRestingHeartRate",
    "allMetrics.restingHeartRate",
    "dailyHeartRate.restingHeartRate",
    "rhr",
]


def get_by_path(data: Any, path: str) -> Any:
    cur = data
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def pick_rhr(data: Any) -> Optional[float]:
    if not isinstance(data, dict):
        return None
    for path in RHR_PATHS:
        val = get_by_path(data, path)
        if val is None or isinstance(val, bool) or val == "":
            continue
        try:
            return float(val)
        except (TypeError, ValueError):
            continue
    return None


def parse_retry_seconds(text: str, default: float = 15.0) -> float:
    try:
        payload = json.loads(text)
        if isinstance(payload, dict) and "retryInSeconds" in payload:
            return min(60.0, max(1.0, float(payload["retryInSeconds"])))
    except Exception:
        pass
    return default


def has_wear_data(row: dict[str, str]) -> bool:
    if (row.get("hrv") or "").strip() or (row.get("sleep_score") or "").strip():
        return True
    try:
        return float((row.get("training_load") or "0").strip() or 0) > 0
    except ValueError:
        return False


def fetch_hr_with_retry(client: GarminPersonalApiClient, d_str: str) -> Any:
    for attempt in range(1, 4):
        try:
            return client.get_daily_heart_rate(d_str)
        except HttpError as exc:
            if exc.status_code in (204, 404):
                return None
            if exc.status_code in (401, 403):
                raise RuntimeError(f"驗證失敗 (HTTP {exc.status_code})，請檢查 GARMIN_API_KEY。") from exc
            if exc.status_code == 429 and attempt < 3:
                wait = parse_retry_seconds(exc.response_text or "") + 1.0
                print(f"  [限流 429] 等待 {wait:.0f}s 後重試...")
                time.sleep(wait)
                continue
            if exc.status_code in (500, 502, 503, 504) and attempt < 3:
                time.sleep(2.0 * attempt)
                continue
            raise RuntimeError(f"HTTP {exc.status_code}: {(exc.response_text or '')[:150]}") from exc


def main() -> None:
    if not CSV_PATH.exists():
        print("[錯誤] 找不到 my_data.csv。")
        sys.exit(1)

    api_key = os.environ.get("GARMIN_API_KEY", "").strip().strip('"').strip("'")
    if not api_key:
        print("[錯誤] 找不到環境變數 GARMIN_API_KEY。")
        print("  請先執行：set GARMIN_API_KEY=你的金鑰")
        sys.exit(1)

    with CSV_PATH.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames
        rows = list(reader)

    if not fieldnames or "rhr" not in fieldnames:
        print("[錯誤] my_data.csv 缺少 rhr 欄位。")
        sys.exit(1)

    targets = [
        r for r in rows
        if not (r.get("rhr") or "").strip() and has_wear_data(r)
    ]
    targets.sort(key=lambda r: r["date"], reverse=True)

    if not targets:
        print("沒有需要補抓的 RHR 日期，my_data.csv 已是完整狀態。")
        return

    print(f"只需要補抓 {len(targets)} 天 RHR（由新到舊）：{targets[-1]['date']} ~ {targets[0]['date']}")
    auth = PersonalApiAuthenticator()
    client: Optional[GarminPersonalApiClient] = None
    filled = 0

    try:
        try:
            bearer = auth.obtain_token(api_key)
        except (HttpError, GarminPersonalApiError) as exc:
            print(f"[錯誤] API Key 驗證失敗：{exc}")
            sys.exit(1)

        client = GarminPersonalApiClient(bearer_token=bearer.access_token)
        for row in targets:
            d_str = row["date"]
            try:
                raw = fetch_hr_with_retry(client, d_str)
            except RuntimeError as exc:
                print(f"  [停止] {d_str} 失敗：{exc}")
                break
            val = pick_rhr(raw)
            if val is not None:
                row["rhr"] = f"{val:.1f}"
                filled += 1
                print(f"  [已補上] {d_str} -> RHR {val:.1f}")
            else:
                print(f"  [無資料] {d_str}")
            time.sleep(0.25)
    finally:
        if client is not None:
            client.close()
        auth.close()

    with CSV_PATH.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    print(f"\n=== 補抓完成：共補上 {filled}/{len(targets)} 天 ===")
    print("\n最近 10 天預覽：")
    print("date,training_load,hrv,rhr,sleep_score")
    for r in rows[-10:]:
        print(f"{r['date']},{r['training_load']},{r['hrv']},{r['rhr']},{r['sleep_score']}")


if __name__ == "__main__":
    main()