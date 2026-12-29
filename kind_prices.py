"""
이번에 처음 등록된 월배당 상품의 종가 이력(price_history)을 바로 채운다.

  python -X utf8 kind_prices.py            # 이력이 없는 것만 조회
  python -X utf8 kind_prices.py --dry-run  # 대상만 확인

■ 왜 필요한가
  종가 이력은 매일 종가 워크플로(--prices-only)가 '이미 등록된' 상품만 받는다.
  첫 분배로 등록된 신규 상품은 다음 종가 워크플로까지 이력이 없어서, 분배율 상위권에
  들면 데이터 뉴스레터가 '종가 이력 없음'으로 보류됐다.
  (2026-12-11 SOL·TIGER 200커버드콜액티브, 2026-12-29 KIWOOM 미국반도체TOP10커버드콜)

  프로세서 **실행 후에** 돌린다 — 신규 상품이 latest.json에 들어온 다음이라야 대상을 안다.
  이력이 있는 상품은 건드리지 않으므로 평소에는 바로 끝난다.
"""

import argparse
import json
import sys
import time

import etf_data_processor as proc
from auto_common import now_kst

sys.stdout.reconfigure(encoding="utf-8")

MONTHLY = ("월배당", "월배당추정")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://finance.naver.com/",
}


def raw_closes(code: str, listed_date: str, recs: dict, today: str) -> list:
    """확정된 원시 종가만 돌려준다 (당일 제외)."""
    daily = proc.fetch_daily_price_history(code, listed_date, HEADERS)
    # ⚠️ 원시 종가 변환을 먼저 하고 당일을 뺀다. 배당락일 당일이면 네이버가 이미 과거 종가를
    #    조정해 두었는데, 당일을 먼저 빼면 배당락을 못 찾아 조정된 값이 그대로 남는다.
    daily = proc.unadjust_distributions(daily, recs)
    # 당일 값은 장중 가격일 수 있다. 종가로 저장하면 다음 종가 워크플로의 일관성 검사가
    # '과거 종가가 바뀌었다'고 잘못 경고한다(2026-12-11 장중 실행 → 다음 날 483개).
    return [[d, p] for d, p in daily if d < today]


def main():
    ap = argparse.ArgumentParser(description="신규 월배당 상품 종가 이력 보충")
    ap.add_argument("--dry-run", action="store_true", help="대상만 출력하고 조회하지 않음")
    args = ap.parse_args()

    if not proc.PRICE_FORMAT_FILE.exists():
        print("price_history 가 원시 종가 형식이 아님(_format.json 없음) — 종가 워크플로에 맡긴다")
        return 0

    with open(proc.LATEST_FILE, encoding="utf-8") as f:
        latest = json.load(f)
    missing = [e for e in latest if e.get("current") and e.get("freq") in MONTHLY
               and not (proc.PRICE_HISTORY_DIR / f"{e['code']}.json").exists()]
    if not missing:
        print("✅ 종가 이력이 없는 월배당 상품 없음 — 할 일 없음")
        return 0

    print(f"🆕 종가 이력이 없는 월배당 상품 {len(missing)}개")
    for e in missing:
        print(f"   {e['code']}  {e['name'][:40]}")
    if args.dry_run:
        print("\n(dry-run — 조회하지 않음)")
        return 0

    with open(proc.HISTORY_FILE, encoding="utf-8") as f:
        dists = proc.dists_by_code(json.load(f))
    today = now_kst().strftime("%Y-%m-%d")
    failed = []
    for e in missing:
        rows = raw_closes(e["code"], e.get("listed_date", ""), dists.get(e["code"], {}), today)
        if rows:
            with open(proc.PRICE_HISTORY_DIR / f"{e['code']}.json", "w", encoding="utf-8") as f:
                json.dump(rows, f, ensure_ascii=False)
            print(f"   {e['code']}  {rows[0][0]} ~ {rows[-1][0]} {len(rows)}일")
        else:
            failed.append(e["code"])
        time.sleep(0.08)

    print(f"\n✅ {len(missing) - len(failed)}개 종가 이력 저장")
    if failed:
        print(f"⚠️ {len(failed)}개는 확정된 종가를 받지 못함 (다음 종가 워크플로가 받는다): {failed}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
