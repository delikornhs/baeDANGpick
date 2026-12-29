"""
KIND에서 ETF 분배금 공시(XLS)를 자동 수집한다.

  python -X utf8 kind_fetch.py                     # 지난달 1일 ~ 오늘 (기본)
  python -X utf8 kind_fetch.py --month 2026-07     # 특정 월만
  python -X utf8 kind_fetch.py --from 2026-01 --to 2026-06   # 과거 backfill

■ 기본 범위가 왜 '지난달 1일부터'인가
  비정기 분배 공시는 월중·월말과 무관한 날짜에 툭툭 올라온다.
  한 달 범위만 보면 '월말 수집 이후 ~ 다음 달 월중 수집 전' 구간에 구멍이 생기므로
  매번 지난달까지 겹쳐서 훑는다. 이미 받은 파일은 건너뛰므로 비용은 거의 없다.

■ 파일명을 KIND가 주는 그대로 저장하는 이유
  etf_data_processor.py 가 파일명에서 공시일(notice_date)을 추출해
  '공시일 전일 종가 기준 분배율' 계산에 사용한다. 형식을 바꾸면 분배율이 틀어진다.
"""

import argparse
import re
import sys
from datetime import date
from pathlib import Path

import kind_client as kc

from etf_data_processor import parse_dist

sys.stdout.reconfigure(encoding="utf-8")

BASE_DIR = Path(__file__).resolve().parent
RAW_DIR = BASE_DIR / "data" / "raw"

REPORT_NM = "ETF이익금분배신고"
TITLE_RX = r"ETF이익금분배신고\(분배금안내\)"


def month_folder(notice_date: str) -> str:
    """'2026-04-28' → '26년 4월' (기존 폴더 명명 규칙)"""
    y, m, _ = notice_date.split("-")
    return f"{y[2:]}년 {int(m)}월"


def parse_records(content: str) -> list:
    """etf_data_processor.parse_xls 와 동일한 추출 로직 (수집 결과 보고용)."""
    out = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", content, re.DOTALL | re.IGNORECASE):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL | re.IGNORECASE)
        cells = [re.sub(r"<[^>]+>", "", c).strip() for c in cells]
        if (len(cells) >= 5 and cells[0].startswith("KR") and cells[1]
                and parse_dist(cells[4]) is not None):
            out.append({"isin": cells[0], "name": cells[1], "ex_date": cells[2],
                        "dist": parse_dist(cells[4])})
    return out


def default_range() -> tuple:
    today = date.today()
    start = date(today.year - 1, 12, 1) if today.month == 1 \
        else date(today.year, today.month - 1, 1)
    return start.isoformat(), today.isoformat()


def month_chunks(frm: str, to: str) -> list:
    """
    [frm, to] 구간을 월 단위로 쪼갠다.

    ⚠️ KIND 검색에는 조용히 실패하는 제약이 둘 있어 월 단위 분할이 필수다.
       1) 결과 100건 상한 — 초과분이 잘리고 최신순이라 오래된 것부터 사라진다.
          (2018년 한 번에 검색하면 100건, 상·하반기로 나누면 100+77=177건)
       2) 기간 3년 초과 시 0건 — 오류 없이 빈 결과가 온다.
          ('이익금분배' 2005~2009 → 0건, 2009년 단독 → 77건)
       한 달치는 아무리 많아도 20건 안팎이라 두 제약 모두 걸리지 않는다.

    참고: ETF 분배금 공시는 2009-09-07이 최초이며 그 이전은 존재하지 않는다.
    """
    start = date.fromisoformat(frm)
    end = date.fromisoformat(to)
    out = []
    cur = date(start.year, start.month, 1)
    while cur <= end:
        nxt = date(cur.year + 1, 1, 1) if cur.month == 12 else date(cur.year, cur.month + 1, 1)
        lo = max(cur, start)
        hi = min(date.fromordinal(nxt.toordinal() - 1), end)
        if lo <= hi:
            out.append((lo.isoformat(), hi.isoformat()))
        cur = nxt
    return out


def main():
    ap = argparse.ArgumentParser(description="KIND ETF 분배금 공시 수집")
    ap.add_argument("--month", help="YYYY-MM (해당 월만)")
    ap.add_argument("--from", dest="frm", help="YYYY-MM (시작 월)")
    ap.add_argument("--to", dest="to", help="YYYY-MM (종료 월)")
    ap.add_argument("--dry-run", action="store_true", help="목록만 확인하고 저장하지 않음")
    args = ap.parse_args()

    if args.month:
        y, m = map(int, args.month.split("-"))
        frm = date(y, m, 1).isoformat()
        to = (date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)).replace(day=1)
        to = (to.toordinal() - 1)
        to = date.fromordinal(to).isoformat()
    elif args.frm:
        y, m = map(int, args.frm.split("-"))
        frm = date(y, m, 1).isoformat()
        if args.to:
            y2, m2 = map(int, args.to.split("-"))
            nxt = date(y2 + 1, 1, 1) if m2 == 12 else date(y2, m2 + 1, 1)
            to = date.fromordinal(nxt.toordinal() - 1).isoformat()
        else:
            to = date.today().isoformat()
    else:
        frm, to = default_range()

    print("=" * 60)
    print(f"📡 KIND 분배금 공시 검색: {frm} ~ {to}")
    print("=" * 60)

    chunks = month_chunks(frm, to)

    def on_progress(i, total, month, n):
        if total > 3:
            print(f"  [{i}/{total}] {month[:7]}: {n}건")

    # 브라우저 기동이 검색 시간의 대부분이라 한 세션으로 전 구간을 훑는다
    parts = kc.search_disclosures_batch(REPORT_NM, chunks, title_filter=TITLE_RX,
                                        progress=on_progress if len(chunks) > 3 else None)
    rows, seen = [], set()
    for (lo, _hi), part in zip(chunks, parts):
        if 3 >= len(chunks) > 1:
            print(f"  {lo[:7]}: {len(part)}건")
        # 한 페이지 상한(100건)을 넘은 달. kind_client가 페이지를 넘겨 모두 가져오므로
        # 누락은 아니지만, 결산 분배가 몰린 달이라 확인용으로 알린다.
        if len(part) > 100:
            print(f"  ℹ️ {lo[:7]}: {len(part)}건 — 페이지 상한(100) 초과분을 페이지네이션으로 수집")
        for r in part:
            if r["acptno"] not in seen:
                seen.add(r["acptno"])
                rows.append(r)

    if not rows:
        print("검색 결과가 없습니다.")
        return
    print(f"\n공시 {len(rows)}건 발견\n")

    saved, skipped, failed = [], [], []
    all_records = {}

    for r in rows:
        try:
            doc, file_name = kc.fetch_document(r["acptno"])
            if not doc or not file_name:
                failed.append(f"{r['date']} {r['corp']} (문서 없음)")
                continue

            notice = re.search(r"(\d{4})[.\-](\d{2})[.\-](\d{2})", file_name)
            notice_date = f"{notice.group(1)}-{notice.group(2)}-{notice.group(3)}" \
                if notice else r["date"]

            folder = RAW_DIR / month_folder(notice_date)
            path = folder / f"{file_name}.xls"

            recs = parse_records(doc)
            for x in recs:
                all_records[(x["isin"], x["ex_date"])] = x

            # ⚠️ 같은 회사가 같은 날 여러 건을 공시하면 파일명이 완전히 같아진다.
            #    (예: 2022-04-27 한국예탁결제원 2건 — 서로 다른 종목 묶음)
            #    파일명만 보고 건너뛰면 뒤 건이 통째로 누락된다.
            #    이미 있는 파일이 '같은 공시'인지 내용으로 확인하고, 다르면 접수번호를 붙여 저장한다.
            if path.exists():
                if path.read_text(encoding="utf-8", errors="replace") == doc:
                    skipped.append(path.name)
                    continue
                path = folder / f"{file_name} [{r['acptno']}].xls"
                if path.exists():
                    skipped.append(path.name)
                    continue
            if args.dry_run:
                saved.append(f"(dry-run) {path.name}  {len(recs)}건")
                continue

            folder.mkdir(parents=True, exist_ok=True)
            path.write_text(doc, encoding="utf-8")
            saved.append(f"{path.name}  {len(recs)}건")
        except Exception as e:
            failed.append(f"{r['date']} {r['corp']} — {type(e).__name__}: {e}")

    print(f"✅ 신규 저장 {len(saved)}건 / 이미 있음 {len(skipped)}건 / 실패 {len(failed)}건\n")
    for s in saved:
        print(f"  + {s}")
    if failed:
        print("\n⚠️ 실패:")
        for f in failed:
            print(f"  - {f}")

    # 기준일 분포 (월중/월말/비정기 파악용)
    if all_records:
        by_ex = {}
        for (_, ex), _v in all_records.items():
            by_ex[ex] = by_ex.get(ex, 0) + 1
        print(f"\n📅 수집된 기준일 분포 (총 {len(all_records)}건)")
        # 정규 회차는 수십~수백 종목(월중 46~51, 월말 100~500), 비정기는 1~10종목 수준이라
        # 절대 기준으로 갈린다. 최대값 대비 비율로 잡으면
        #  - 월말(수백)에 눌려 정상 월중이 오탐되고
        #  - 여러 달을 함께 수집할 때 다른 달 회차와 비교돼 또 오탐된다.
        THRESH = 15
        for ex in sorted(by_ex):
            cnt = by_ex[ex]
            t = "월중" if int(ex[8:10]) <= 20 else "월말"
            tag = "  ← 비정기 추정" if cnt < THRESH else ""
            print(f"   {ex}  {cnt:>4}건  {t}{tag}")
        print("\n※ 월중/월말/비정기 최종 분류는 프로세서가 주기(freq)를 보고 결정합니다.")

    if saved and not args.dry_run:
        print("\n다음 단계: python -X utf8 etf_data_processor.py")


if __name__ == "__main__":
    main()
