"""
ETF 분배금 데이터 처리 스크립트
================================
사용법:
  1. KIND에서 다운받은 XLS 파일들을 data/raw/ 폴더에 넣기
  2. python etf_data_processor.py
  3. data/output/ 폴더에 결과 생성

폴더 구조:
  data/
    raw/          ← KIND에서 받은 XLS 파일들 (월별로 모두)
    output/
      history.json     ← 전체 분배금 이력 (주기 분류 포함)
      latest.json      ← 이번달 현황 (사이트에서 사용)
      etf_data.js      ← 사이트에 직접 삽입할 JS 데이터
"""

import csv
import json
import os
import glob
import re
import statistics
import subprocess
import bisect
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import xlrd
    XLRD_AVAILABLE = True
except ImportError:
    XLRD_AVAILABLE = False


# ── 경로 설정 ──
BASE_DIR = Path(__file__).parent
RAW_DIR = BASE_DIR / "data" / "raw"
OUT_DIR = BASE_DIR / "data" / "output"
OUT_DIR.mkdir(parents=True, exist_ok=True)
RAW_DIR.mkdir(parents=True, exist_ok=True)

HISTORY_FILE = OUT_DIR / "history.json"
LATEST_FILE  = OUT_DIR / "latest.json"
JS_FILE      = OUT_DIR / "etf_data.js"
ETF_META_FILE = OUT_DIR / "etf_meta.json"
PRICE_HISTORY_DIR = OUT_DIR / "price_history"

# ── 브랜드 → 실제 운용사 매핑 ──
BRAND_TO_COMPANY = {
    "KODEX":      "삼성자산운용",
    "TIGER":      "미래에셋자산운용",
    "RISE":       "KB자산운용",
    "SOL":        "신한자산운용",
    "ACE":        "한국투자신탁운용",
    "PLUS":       "한화자산운용",
    "ARIRANG":    "한화자산운용",
    "KIWOOM":     "키움투자자산운용",
    "KOSEF":      "키움투자자산운용",
    "HANARO":     "NH아문디자산운용",
    "KoAct":      "삼성액티브자산운용",
    "파워":        "교보악사자산운용",
    "FOCUS":      "동양자산운용",
    "마이티":      "흥국자산운용",
    "WON":        "우리자산운용",
    "TIMEFOLIO":  "타임폴리오자산운용",
    "타임폴리오":  "타임폴리오자산운용",
    "TIME":       "타임폴리오자산운용",
    "대신":        "대신자산운용",
    "DAISHI":     "대신자산운용",
    "1Q":         "하나자산운용",
    "HK":         "하이자산운용",
    "BNK":        "비엔케이자산운용",
    "ITF":        "아이비케이자산운용",
    "TREX":       "유리자산운용",
    "TRUSTO":     "트러스톤자산운용",
    "VITA":       "한국투자밸류자산운용",
    "더제이":      "더제이자산운용",
    "마이다스":    "마이다스에셋자산운용",
    "에셋플러스":  "에셋플러스자산운용",
    "유리":        "유리자산운용",
}


def parse_dist(text: str):
    """
    공시의 분배금 칸 → 정수. 금액이 아니면 None.

    ⚠️ KIND는 1,000원 이상을 '1,950'처럼 쉼표로 적는다. 숫자만 받던 종전 조건은 그 줄을
       오류 없이 통째로 버렸다 (2026-12-29 발견 — 2019년부터 115개 상품 288건 누락).
    """
    t = (text or "").strip()
    if re.fullmatch(r"\d+|\d{1,3}(,\d{3})+", t):
        return int(t.replace(",", ""))
    return None


# ── XLS 파싱 (KIND HTML-as-XLS 형식) ──
def parse_xls(xls_path: Path) -> list:
    """KIND에서 받은 HTML-as-XLS 파일에서 ETF 분배금 데이터 추출"""
    results = []
    try:
        with open(xls_path, "r", encoding="utf-8") as f:
            content = f.read()
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", content, re.DOTALL | re.IGNORECASE)
        for row_html in rows:
            cells = re.findall(r"<td[^>]*>(.*?)</td>", row_html, re.DOTALL | re.IGNORECASE)
            cells = [re.sub(r"<[^>]+>", "", c).strip() for c in cells]
            if len(cells) >= 5 and cells[0].startswith("KR") and cells[1]:
                dist = parse_dist(cells[4])
                if dist is None:      # 조용히 버리지 않는다 — 새 표기가 나오면 로그로 알 수 있게
                    print(f"  ⚠️  분배금을 읽지 못한 줄: {cells[1][:30]} '{cells[4][:20]}' ({xls_path.name})")
                    continue
                results.append({
                    "isin":     cells[0],
                    "code":     cells[0][3:9],
                    "name":     cells[1],
                    "ex_date":  cells[2],
                    "pay_date": cells[3],
                    "dist":     dist,
                })
    except Exception as e:
        print(f"  ⚠️  파싱 오류 {xls_path.name}: {e}")
    return results


# ── XLS → CSV 변환 (LibreOffice fallback) ──
def xls_to_csv(xls_path: Path) -> Path:
    """LibreOffice로 XLS를 CSV로 변환"""
    csv_path = OUT_DIR / (xls_path.stem + ".csv")
    if csv_path.exists():
        return csv_path
    result = subprocess.run(
        ["libreoffice", "--headless", "--convert-to", "csv",
         "--outdir", str(OUT_DIR), str(xls_path)],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        print(f"  ⚠️  변환 실패: {xls_path.name}")
        return None
    return csv_path


# ── CSV 파싱 ──
def parse_csv(path: Path) -> list:
    """CSV에서 ETF 분배금 데이터 추출"""
    results = []
    try:
        with open(path, encoding="utf-8") as f:
            for row in csv.reader(f):
                if (len(row) >= 5
                        and row[0].startswith("KR")
                        and row[1].strip()
                        and parse_dist(row[4]) is not None):
                    results.append({
                        "isin":     row[0].strip(),
                        "code":     row[0].strip()[3:9],
                        "name":     row[1].strip(),
                        "ex_date":  row[2].strip(),
                        "pay_date": row[3].strip(),
                        "dist":     parse_dist(row[4]),
                    })
    except Exception as e:
        print(f"  ⚠️  파싱 오류 {path.name}: {e}")
    return results


# ── 파일명에서 날짜 추출 ──
def extract_date_from_filename(filename: str) -> str:
    """파일명에서 날짜 추출 → 'YYYY-MM-DD' 반환. (2026.04.28) / 2026_04_28 형식 지원."""
    m = re.search(r"(\d{4})[._\-](\d{2})[._\-](\d{2})", filename)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return ""


# ── 브랜드 추출 ──
def get_brand(name: str) -> str:
    known = [
        "KODEX", "TIGER", "RISE", "SOL", "ACE", "PLUS", "KIWOOM",
        "HANARO", "KoAct", "FOCUS", "1Q", "HK", "마이티", "파워",
        "WON", "TIMEFOLIO", "타임폴리오", "대신", "KOSEF", "ARIRANG",
    ]
    for b in known:
        if name.upper().startswith(b.upper()):
            return b
    return name.split(" ")[0][:6]


# ── 유형 분류 ──
def get_type(name: str) -> str:
    if any(x in name for x in ["커버드콜", "CoveredCall"]):
        return "커버드콜"
    if any(x in name for x in ["리츠", "부동산인프라", "Realty", "글로벌리얼티"]):
        return "리츠"
    if any(x in name for x in ["배당", "Dividend", "고배당"]):
        return "배당"
    if any(x in name for x in ["국채", "회사채", "채권", "하이일드", "Bond"]):
        return "채권"
    return "기타"


RECENCY_DAYS = 60  # 최근 배당락일이 이 일수 이내여야 월배당/월배당추정으로 분류

# 자동 분류가 틀린 경우 수동으로 강제 지정 (ISIN: 분류)
FREQ_OVERRIDE = {
    "KR7276970001": "분기배당이상",  # KODEX 미국S&P500배당귀족커버드콜(합성 H) — 분기배당
}


def is_recent(ex_date_str: str) -> bool:
    """배당락일이 오늘 기준 RECENCY_DAYS 이내인지 확인."""
    try:
        ex = datetime.strptime(ex_date_str, "%Y-%m-%d")
        return (datetime.now() - ex).days <= RECENCY_DAYS
    except ValueError:
        return False


# ── 분배 주기 분류 ──
def classify_frequency(isin: str, history: dict) -> str:
    """
    배당락일 간격 중앙값으로 주기를 결정.
      ~45일  → 월배당
      그 이상 → 분기배당이상
    데이터 2건 미만이면 이름 기반으로 추정.
    단, 가장 최근 배당락일이 60일 이상 지났으면 월배당/월배당추정 분류 제외.
    """
    # 종목코드(ISIN 끝 6자리) 기준 수동 오버라이드 우선 적용
    code = isin[-6:] if len(isin) >= 6 else isin
    if code in FREQ_OVERRIDE:
        return FREQ_OVERRIDE[code]

    if isin not in history:
        return "분기배당이상"

    records = history[isin]
    dates = sorted(records.keys())
    latest_date = dates[-1]

    if len(dates) < 2:
        # 데이터 1건: 최근성 확인 후 이름 기반 추정
        if not is_recent(latest_date):
            return "분기배당이상"
        name = list(records.values())[0].get("name", "")
        return classify_frequency_by_name(name)

    # 연속 배당락일 간격(일) 계산
    gaps = []
    for i in range(1, len(dates)):
        try:
            d0 = datetime.strptime(dates[i - 1], "%Y-%m-%d")
            d1 = datetime.strptime(dates[i], "%Y-%m-%d")
            gap = (d1 - d0).days
            if 10 < gap < 400:   # 비정상적인 간격 제외
                gaps.append(gap)
        except ValueError:
            pass

    if not gaps:
        if not is_recent(latest_date):
            return "분기배당이상"
        name = list(records.values())[0].get("name", "")
        return classify_frequency_by_name(name)

    # 마지막 분배까지 100일 넘게 비었으면 월배당을 그만둔 상품이다. 예전 월배당 기록이
    # 많으면 아래 중앙값이 여전히 월배당을 가리켜 잘못 분류된다.
    # (TIGER 우량회사채액티브: 2025-11까지 매월 235원 → 2026-11 연 1회 4,612원)
    if gaps[-1] > 100:
        return "분기배당이상"

    # 최근 3개 간격이 모두 월배당 수준이면 최근 전환으로 판단 → 월배당
    recent_gaps = gaps[-3:] if len(gaps) >= 3 else gaps
    if all(g <= 45 for g in recent_gaps) and len(recent_gaps) >= 3:
        if not is_recent(latest_date):
            return "분기배당이상"
        return "월배당"

    gaps.sort()
    median_gap = gaps[len(gaps) // 2]

    if median_gap <= 45:
        # 최근 60일 이내 지급 이력 없으면 월배당으로 분류하지 않음
        if not is_recent(latest_date):
            return "분기배당이상"
        return "월배당"
    else:
        return "분기배당이상"


def classify_frequency_by_name(name: str) -> str:
    """이력 없을 때 이름 기반 추정 → 월배당추정 또는 분기배당이상
    채권 ETF(이름에 '채권' 포함)는 월배당 추정 제외.
    """
    # 채권 ETF 제외: 이름에 '채권' 포함 시 추정 불가
    bond_kw = ["채권"]
    for kw in bond_kw:
        if kw in name:
            return "분기배당이상"

    monthly_kw = [
        "커버드콜", "배당다우존스", "배당귀족", "배당성장", "고배당",
        "리츠", "하이일드", "인컴", "위클리", "데일리",
        "배당증가", "배당킹", "배당플러스", "배당TOP", "인프라",
    ]
    for kw in monthly_kw:
        if kw in name:
            return "월배당추정"
    return "분기배당이상"


# ── 메인 처리 함수 ──
def build_history():
    """
    raw/ 폴더의 모든 XLS 파일을 처리해 history.json 구축.
    - 같은 파트너스, 같은 달에 여러 파일 있으면 → 파일명 날짜 늦은 것 우선
    - 정정공시('정정' 포함)는 원본보다 우선 적용
    """
    print("=" * 50)
    print("📂 XLS 파일 처리 시작")
    print("=" * 50)

    # 하위 폴더 포함 전체 탐색 (**/*.xls)
    xls_files = sorted(RAW_DIR.rglob("*.xls")) + sorted(RAW_DIR.rglob("*.XLS"))
    if not xls_files:
        print(f"⚠️  {RAW_DIR} 폴더에 XLS 파일이 없습니다.")
        return {}

    # 기존 history 로드
    history = {}
    if HISTORY_FILE.exists():
        with open(HISTORY_FILE, encoding="utf-8", errors="replace") as f:
            history = json.load(f)
        print(f"기존 history 로드: {len(history)}개 종목\n")

    # 파일별 처리
    # 같은 배당락일에 여러 파일이 있으면 파일명 날짜 늦은 것이 덮어씀
    # 정정공시는 파일명 정렬 시 '정정'이 포함되어 있어 sorted()로 나중에 처리됨
    total_records = 0
    for xls_path in xls_files:
        print(f"처리 중: {xls_path.name}")

        # xlrd로 직접 파싱, 실패 시 CSV 변환 fallback
        if XLRD_AVAILABLE:
            records = parse_xls(xls_path)
        else:
            csv_path = xls_to_csv(xls_path)
            records = parse_csv(csv_path) if csv_path else []
        if not records:
            print(f"  → 데이터 없음")
            continue

        ex_dates = defaultdict(int)
        for r in records:
            ex_dates[r["ex_date"]] += 1
        for d, cnt in sorted(ex_dates.items()):
            print(f"  → {d}: {cnt}개")

        notice_date = extract_date_from_filename(xls_path.name)
        for r in records:
            # ⚠️ KIND 원문에 기준일 연도 오타가 있는 경우가 있다.
            #    분배금 공시는 기준일 며칠 전에 나오므로 기준일 < 공시일이면 원문이 틀린 것이다.
            #    (실제 사례: 2021.03.05 공시의 HANARO KAP초장기국고채 기준일이 2020-03-09.
            #     지급일은 2021-03-11로 정상이라 연도만 잘못 적힌 게 분명했다.)
            #    그냥 두면 1년 전 회차를 덮어써서 두 회차가 한꺼번에 망가진다.
            if notice_date and r["ex_date"] < notice_date:
                fixed = f"{notice_date[:4]}{r['ex_date'][4:]}"
                if notice_date <= fixed <= (r["pay_date"] or fixed):
                    print(f"  ⚠️  기준일 연도 오타 보정: {r['name']} "
                          f"{r['ex_date']} → {fixed} (공시 {notice_date}, 지급 {r['pay_date']})")
                    r["ex_date"] = fixed
                else:
                    print(f"  ⚠️  기준일({r['ex_date']})이 공시일({notice_date})보다 앞섬 — "
                          f"{r['name']}. 자동 보정 불가, 원문 확인 필요")

            isin = r["isin"]
            ex_key = r["ex_date"]
            if isin not in history:
                history[isin] = {}
            history[isin][ex_key] = {
                "dist":        r["dist"],
                "ex":          r["ex_date"],
                "pay":         r["pay_date"],
                "name":        r["name"],
                "code":        r["code"],
                "notice_date": notice_date,
            }
            total_records += 1

    print(f"\n✅ 처리 완료: 총 {total_records}건, 종목 {len(history)}개")

    # history 저장
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)
    print(f"💾 저장: {HISTORY_FILE}")

    return history


def build_latest(history: dict, target_month: str = None):
    """
    전체 ETF를 대상으로 최신 데이터 생성.
    - 현재 기간(최근 월중/월말) 해당 ETF: current=True
    - 나머지 ETF: 가장 최근 기록 사용, current=False
    target_month: 'YYYY-MM' 형식으로 현재 기간 기준월 지정 가능
    """
    print("\n" + "=" * 50)
    print("📊 최신 데이터 생성")
    print("=" * 50)

    # 전체 배당락일 목록
    all_ex_dates = sorted(set(
        ex for d in history.values() for ex in d.keys()
        if re.match(r"\d{4}-\d{2}-\d{2}", ex)
    ))

    if not all_ex_dates:
        print("⚠️  데이터 없음")
        return []

    # 현재 기간 날짜 결정
    if target_month:
        target_dates = set(d for d in all_ex_dates if d.startswith(target_month))
    else:
        # 월배당/월배당추정 ETF의 배당락일만 기준으로 삼아야
        # 비정기 분배 ETF(freq != 월배당)가 target_dates 계산을 오염시키지 않음
        monthly_isins = {
            isin for isin in history
            if classify_frequency(isin, history) in ("월배당", "월배당추정")
        }
        monthly_ex_dates = sorted(set(
            ex for isin, d in history.items()
            if isin in monthly_isins
            for ex in d.keys()
            if re.match(r"\d{4}-\d{2}-\d{2}", ex)
        ))
        # 월중(20일 이하)과 월말(21일 이상) 각각 독립적으로 최신 날짜 선택
        mid_dates = [d for d in monthly_ex_dates if int(d[8:10]) <= 20]
        end_dates = [d for d in monthly_ex_dates if int(d[8:10]) > 20]
        target_dates = set()
        if mid_dates:
            target_dates.add(mid_dates[-1])
        if end_dates:
            target_dates.add(end_dates[-1])

    print(f"현재 기간 배당락일: {sorted(target_dates)}")

    def make_entry(isin, r, ex, is_current):
        freq = classify_frequency(isin, history)
        name = r.get("name", "")
        timing = ""
        if freq in ("월배당", "월배당추정"):
            day = int(ex[8:10]) if len(ex) >= 10 else 31
            timing = "월중" if day <= 20 else "월말"
        return {
            "isin":        isin,
            "code":        r.get("code", isin[3:9]),
            "name":        name,
            "brand":       get_brand(name),
            "type":        get_type(name),
            "freq":        freq,
            "timing":      timing,
            "ex_date":     ex,
            "pay_date":    r["pay"],
            "dist":        r["dist"],
            "price":       0,
            "rate":        0.0,
            "notice_date": r.get("notice_date", ""),
            "current":     is_current,
        }

    latest = []
    seen_isins = set()

    # 1단계: 현재 기간 ETF (current=True)
    # 월중·월말 회차에 모두 기록이 있으면 최신 기준일을 쓴다. 운용사가 회차를 옮긴 상품이
    # 여기 걸리는데, 오래된 쪽을 쓰면 다음 회차까지 옛 분배금이 표시된다.
    # (2026-12 PLUS 200커버드콜액티브: 월말→월중 이동 후에도 11/30 96원으로 표시)
    for isin, records in history.items():
        for td in sorted(target_dates, reverse=True):
            if td in records and isin not in seen_isins:
                r = records[td]
                latest.append(make_entry(isin, r, r["ex"], True))
                seen_isins.add(isin)
                break

    # 2단계: 나머지 ETF (가장 최근 기록, current=False)
    for isin, records in history.items():
        if isin in seen_isins or not records:
            continue
        latest_ex_key = sorted(records.keys())[-1]
        r = records[latest_ex_key]
        latest.append(make_entry(isin, r, r["ex"], False))
        seen_isins.add(isin)

    # 분배금 추이 추가 (전 기간)
    # 예전에는 최근 12건만 담았으나, etf.html의 수익률 차트가 전 구간 총수익률을
    # 계산하려면 모든 분배금이 필요하다(12건만 있으면 오래된 분배가 빠져
    # 기본정보 표의 상장이후 총수익률과 어긋난다).
    # 전체를 담아도 etf_data.js 증가는 약 95KB(4%) 수준이다.
    # 화면에서 최근 N건만 쓰는 곳은 각자 slice 한다.
    for item in latest:
        isin = item["isin"]
        trend = []
        if isin in history:
            for ex_key, rec in sorted(history[isin].items(), key=lambda x: x[0]):
                trend.append({"ex_date": ex_key, "dist": rec["dist"]})
        item["trend"] = trend

    latest.sort(key=lambda x: x["name"])

    with open(LATEST_FILE, "w", encoding="utf-8") as f:
        json.dump(latest, f, ensure_ascii=False, indent=2)

    current_cnt = sum(1 for e in latest if e["current"])
    print(f"✅ 전체 {len(latest)}개 ETF (현재 기간 {current_cnt}개 포함)")
    print(f"💾 저장: {LATEST_FILE}")
    return latest


def _js(e: dict, key: str) -> str:
    """수익률 필드를 JS 리터럴로 변환. 없으면 null (0과 구분)."""
    v = e.get(key)
    return "null" if v is None else str(v)


def earliest_dist_date(history: dict) -> str:
    """history 전체에서 가장 이른 배당락 기준일 (분배금 이력 시작일)."""
    dates = [ex for recs in history.values() for ex in recs
             if re.match(r"\d{4}-\d{2}-\d{2}", ex)]
    return min(dates) if dates else ""


def build_js(latest: list, price_date: str = "", dist_start: str = ""):
    """latest.json을 사이트에 바로 삽입할 etf_data.js로 변환. price/rate는 호출 전에 설정."""
    print("\n" + "=" * 50)
    print("📝 JS 데이터 파일 생성")
    print("=" * 50)

    def most_common_notice(lst):
        counts = defaultdict(int)
        for e in lst:
            nd = e.get("notice_date", "")
            if nd:
                counts[nd] += 1
        return max(counts, key=counts.get) if counts else ""

    # 현재 기간 ETF에서 공시일 계산
    current_mid = [e for e in latest if e.get("current") and int(e["ex_date"][8:10]) <= 20]
    current_end = [e for e in latest if e.get("current") and int(e["ex_date"][8:10]) > 20]
    mid_notice = most_common_notice(current_mid)
    end_notice = most_common_notice(current_end)

    # ETF_ALL 단일 배열 (current 플래그 포함)
    def to_js_array_all(lst):
        items = []
        for e in lst:
            name_esc = e["name"].replace("'", "\\'").replace('"', '&quot;')
            trend_js = json.dumps(e.get("trend", []), ensure_ascii=False)
            current_js = "true" if e.get("current") else "false"
            stab_js = json.dumps({
                "score":          e.get("stab_score",      ""),
                "variation":      e.get("stab_variation",  0),
                "trend":          e.get("stab_trend",      ""),
                "trendPct":       e.get("trend_change_pct",0),
                "level":          e.get("stab_level",      ""),
                "levelDist":      e.get("stab_level_dist", ""),
                "annualDist":     e.get("annual_dist",     0),
                "avgMonthlyRate": e.get("avg_monthly_rate",0),
                "groupAvgRate":   e.get("group_avg_rate",  0),
                "avgMonthlyDist": e.get("avg_monthly_dist",0),
                "groupAvgDist":   e.get("group_avg_dist",  0),
                "peerGroup":      e.get("peer_group",      ""),
            }, ensure_ascii=False)
            manager_esc = e.get("manager", e["brand"]).replace("'", "\\'")
            def _s(v): return (v or "").replace("\\", "\\\\").replace("'", "\\'").replace("\n", " ").replace("\r", "")
            index_esc   = _s(e.get("index_name", ""))
            summary_esc = _s(e.get("summary", ""))
            holdings_js = json.dumps(e.get("holdings", []), ensure_ascii=False)
            items.append(
                f"{{isin:'{e['isin']}',code:'{e['code']}',name:'{name_esc}',"
                f"brand:'{e['brand']}',manager:'{manager_esc}',"
                f"type:'{e['type']}',freq:'{e['freq']}',"
                f"timing:'{e.get('timing','')}', "
                f"ex:'{e['ex_date']}',pay:'{e['pay_date']}',"
                f"dist:{e['dist']},price:{e['price']},chg:{_js(e,'chg_pct')},rate:{e['rate']},"
                f"listedDate:'{e.get('listed_date','')}', "
                f"marketCap:'{e.get('market_cap','')}', "
                f"totalFee:{e.get('total_fee') or 0},"
                f"indexName:'{index_esc}', "
                f"summary:'{summary_esc}', "
                f"holdings:{holdings_js},"
                f"ret1w:{_js(e,'return_1w')},ret1m:{_js(e,'return_1m')},ret3m:{_js(e,'return_3m')},"
                f"ret6m:{_js(e,'return_6m')},ret1y:{_js(e,'return_1y')},"
                f"retListed:{_js(e,'return_listed')},"
                f"ret1wf:{_js(e,'return_1wf')},"
                f"tret1w:{_js(e,'total_return_1w')},tret1m:{_js(e,'total_return_1m')},tret3m:{_js(e,'total_return_3m')},"
                f"tret6m:{_js(e,'total_return_6m')},tret1y:{_js(e,'total_return_1y')},"
                f"tretListed:{_js(e,'total_return_listed')},"
                f"tret1wf:{_js(e,'total_return_1wf')},"
                f"current:{current_js},trend:{trend_js},stab:{stab_js}}}"
            )
        return "const ETF_ALL = [\n" + ",\n".join(items) + "\n];"

    # 주간 범위 계산: 1주 수익률 기준 (지난 금요일 → 이번 금요일)
    price_dt   = datetime.strptime(price_date, "%Y-%m-%d")
    fri_offset = (price_dt.weekday() - 4) % 7   # 가장 최근 금요일까지 일수
    this_friday = price_dt - timedelta(days=fri_offset)
    last_friday = this_friday - timedelta(days=7)
    week_start  = last_friday.strftime("%Y-%m-%d")
    week_end    = this_friday.strftime("%Y-%m-%d")

    header = f'const PRICE_DATE = "{price_date}";\n'
    header += f'const MID_NOTICE_DATE = "{mid_notice}";\n'
    header += f'const END_NOTICE_DATE = "{end_notice}";\n'
    # 분배금 이력이 시작되는 날. 이보다 먼저 상장한 종목은 과거 분배금이 누락돼
    # '상장이후 총수익률'을 정확히 구할 수 없다(etf.html에서 '-'로 표시).
    # backfill로 이력이 앞당겨지면 이 값도 함께 움직여야 하므로 데이터에서 산출한다.
    header += f'const DIST_DATA_START = "{dist_start}";\n'
    header += f'const WEEK_START = "{week_start}";\n'
    header += f'const WEEK_END = "{week_end}";\n\n'
    # ETF_END, ETF_MID는 JS에서 ETF_ALL로부터 파생
    derive = ('const ETF_END = ETF_ALL.filter(e => e.current && e.timing === "월말");\n'
              'const ETF_MID = ETF_ALL.filter(e => e.current && e.timing === "월중");\n')
    js_content = header + to_js_array_all(latest) + "\n\n" + derive

    with open(JS_FILE, "w", encoding="utf-8") as f:
        f.write(js_content)

    size_kb = JS_FILE.stat().st_size // 1024
    print(f"✅ 전체 {len(latest)}개 (현재 기간 월중 {len(current_mid)}개 / 월말 {len(current_end)}개)")
    print(f"💾 저장: {JS_FILE} ({size_kb}KB)")


def prev_business_day(date_str: str) -> str:
    """YYYY-MM-DD 기준 직전 영업일 (주말만 제외, 공휴일 미고려)"""
    d = datetime.strptime(date_str, "%Y-%m-%d")
    d -= timedelta(days=1)
    while d.weekday() >= 5:  # 5=토, 6=일
        d -= timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def fetch_naver_historical_price(code: str, target_date: str, headers: dict) -> int:
    """
    target_date(YYYY-MM-DD) 이하 가장 가까운 거래일 종가 조회.
    공휴일 포함 시장 휴장일은 데이터가 없으므로 그 직전 거래일 종가를 반환.
    Naver Finance fchart API (최근 60거래일).
    """
    target_nodash = target_date.replace("-", "")
    url = (
        f"https://fchart.stock.naver.com/sise.nhn"
        f"?symbol={code}&timeframe=day&count=60&requestType=0"
    )
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            content = resp.read().decode("euc-kr", errors="replace")
        # 형식: <item data="YYYYMMDD|open|high|low|close|volume" />
        # target_date 이하 가장 최근 거래일 선택 (정렬 순서 무관)
        best_date, best_price = "", 0
        for m in re.finditer(r'<item data="(\d{8})\|[^|]+\|[^|]+\|[^|]+\|(\d+)\|', content):
            d = m.group(1)
            if d <= target_nodash and d > best_date:
                best_date = d
                best_price = int(m.group(2))
        if best_price:
            return best_price
    except Exception:
        pass
    return 0


def listed_date_from_history(code: str) -> str:
    """
    저장된 종가 이력의 첫 거래일 = 상장일.

    네이버 금융 HTML에서 상장일을 못 읽었을 때 쓰는 대체 수단이다.
    fetch_daily_price_history()가 상장일을 모르면 startTime=19900101로 전 구간을
    받아오므로, 이력의 첫 날짜가 곧 상장일이 된다.
    (2026-09-07 캐시의 922종목과 대조해 전부 일치하는 것을 확인)
    """
    f = PRICE_HISTORY_DIR / f"{code}.json"
    if not f.exists():
        return ""
    try:
        with open(f, encoding="utf-8") as fp:
            rows = json.load(fp)
        return rows[0][0] if rows else ""
    except Exception:
        return ""


def fetch_etf_meta(codes: list) -> dict:
    """
    네이버 모바일 ETF API에서 총보수·추종지수·상품설명·구성종목 조회.
    상장일·운용사는 네이버 금융 HTML에서 조회 (신규/미완성만).
    """
    api_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json",
        "Referer": "https://m.stock.naver.com/",
    }
    html_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "ko-KR,ko;q=0.9",
        "Referer": "https://finance.naver.com/",
    }

    meta: dict = {}
    if ETF_META_FILE.exists():
        with open(ETF_META_FILE, encoding="utf-8") as f:
            meta = json.load(f)

    print(f"\n메타 데이터 조회: {len(codes)}개 종목 (총보수·추종지수·상품설명·구성종목)")

    for i, code in enumerate(codes):
        if code not in meta:
            meta[code] = {}
        try:
            url = f"https://m.stock.naver.com/api/etf/{code}/basic"
            req = urllib.request.Request(url, headers=api_headers)
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            meta[code]["total_fee"] = data.get("totalFee") or 0
            meta[code]["index_name"] = data.get("etfBaseIndex", "") or ""

            summary_raw = data.get("etfSummary", "") or ""
            meta[code]["summary"] = re.sub(r'<br\s*/?>', ' ', summary_raw).strip()

            # 구성종목: 원화현금만 제외 (외국 주식·채권·선물은 itemCode 없어도 포함)
            holdings = []
            for h in data.get("constituentList", []):
                name = h.get("itemName", "")
                if not name or name == "원화현금":
                    continue
                holdings.append({
                    "name": name,
                    "pct": f"{h['constituentWeight']:.2f}%"
                })
            meta[code]["holdings"] = holdings

        except Exception:
            pass

        time.sleep(0.2)
        if (i + 1) % 50 == 0:
            print(f"  API 진행: {i+1}/{len(codes)}")

    # 상장일·운용사: 신규/미완성만 HTML 스크래핑
    missing_date = [c for c in codes if not meta.get(c, {}).get("listed_date")]
    if missing_date:
        print(f"\n상장일 조회: {len(missing_date)}개 신규 종목")
        scraped = from_history = 0
        for i, code in enumerate(missing_date):
            try:
                url = f"https://finance.naver.com/item/main.nhn?code={code}"
                req = urllib.request.Request(url, headers=html_headers)
                with urllib.request.urlopen(req, timeout=10) as resp:
                    content = resp.read().decode("utf-8", errors="replace")

                date_m = re.search(
                    r'상장일.*?<td>(\d{4})년\s*(\d{1,2})월\s*(\d{1,2})일',
                    content, re.DOTALL)
                mgr_m = re.search(
                    r'운용사.*?title="([^"]{2,40})"',
                    content, re.DOTALL)

                if date_m:
                    meta[code]["listed_date"] = f"{date_m.group(1)}-{int(date_m.group(2)):02d}-{int(date_m.group(3)):02d}"
                    scraped += 1
                else:
                    meta[code].setdefault("listed_date", "")

                if mgr_m:
                    mgr_raw = mgr_m.group(1).strip()
                    meta[code]["manager"] = re.sub(r'\s*[（(][가-힣]{1,2}[)）]\s*$', '', mgr_raw).strip()
                else:
                    meta[code].setdefault("manager", "")

            except Exception:
                meta[code].setdefault("listed_date", "")
                meta[code].setdefault("manager", "")

            # 스크래핑이 실패하면 저장된 종가 이력에서 상장일을 되살린다
            if not meta[code].get("listed_date"):
                fallback = listed_date_from_history(code)
                if fallback:
                    meta[code]["listed_date"] = fallback
                    from_history += 1

            time.sleep(0.3)

        filled = sum(1 for c in missing_date if meta.get(c, {}).get("listed_date"))
        print(f"  상장일 확보: {filled}/{len(missing_date)}개 "
              f"(네이버 {scraped} / 종가이력 {from_history})")
        if scraped == 0 and len(missing_date) > 20:
            print("  ⚠️ 네이버 금융에서 상장일을 한 건도 읽지 못했습니다 — "
                  "페이지 구조가 바뀌었거나 차단된 것으로 보입니다. 확인하세요.")

    with open(ETF_META_FILE, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    print(f"💾 메타 캐시 저장: {ETF_META_FILE}")
    return meta


def fetch_daily_price_history(code: str, listed_date_str: str, headers: dict) -> list:
    """
    네이버 fchart API(siseJson, startTime/endTime 방식)로 상장일부터 오늘까지
    전체 일별 종가 이력 반환.

    구 방식(sise.nhn + count)은 서버 자체에 최근 3000건 하드캡이 있어,
    상장 12년 초과 종목은 상장일이 아닌 그보다 훨씬 최근 날짜가 시작점으로
    조회되어 "상장이후 수익률"이 왜곡되는 문제가 있었다(2026-07 발견).
    startTime/endTime 방식은 이 캡이 없어 전체 구간을 한 번에 받아온다.

    Returns: [(date_str 'YYYY-MM-DD', close_price int), ...] ascending
    """
    start = (listed_date_str or "").replace("-", "") or "19900101"
    end = datetime.now().strftime("%Y%m%d")
    url = (f"https://fchart.stock.naver.com/siseJson.nhn"
           f"?symbol={code}&requestType=1&startTime={start}&endTime={end}&timeframe=day")
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=20) as resp:
            content = resp.read().decode("utf-8", errors="replace")
        result = []
        for m in re.finditer(r'\["(\d{8})",\s*[\d.]+,\s*[\d.]+,\s*[\d.]+,\s*([\d.]+),', content):
            d = m.group(1)
            price = int(float(m.group(2)))
            if price > 0:
                result.append((f"{d[:4]}-{d[4:6]}-{d[6:]}", price))
        return sorted(result)
    except Exception:
        return []


def find_price_at_or_before(daily: list, target_date: str) -> int:
    """일별 이력에서 target_date 이하 가장 최근 종가 반환."""
    best = 0
    for date_str, price in daily:
        if date_str <= target_date:
            best = price
        else:
            break
    return best


def find_friday_price(daily: list, on_or_before: str) -> tuple:
    """daily 이력에서 on_or_before 이하 가장 최근 금요일 종가 반환. (date_str, price)"""
    best_date, best_price = "", 0
    for date_str, price in daily:
        if date_str > on_or_before:
            break
        if datetime.strptime(date_str, "%Y-%m-%d").weekday() == 4:  # 금요일
            best_date, best_price = date_str, price
    return best_date, best_price


PRICE_FORMAT_FILE = PRICE_HISTORY_DIR / "_format.json"
# 원시 종가 일관성 검사 결과 — update-prices.yml 의 git add 목록에도 들어 있어야 한다
PRICE_INTEGRITY_FILE = OUT_DIR / "price_integrity.json"


def dists_by_code(history: dict) -> dict:
    """
    history(ISIN 키) → {종목코드: {기준일: 기록}}.

    같은 종목이 ISIN 표기가 다른 항목으로 갈라져 들어간 경우가 있다
    (예: 192720 — 'KR7192720001'과 끝에 '&nbsp;'가 붙은 찌꺼기 ISIN).
    종가 이력은 종목코드 단위이므로 분배 기록도 코드 기준으로 모아야 빠짐이 없다.
    정상 ISIN의 기록을 우선한다.
    """
    out: dict = {}
    for isin in sorted(history, key=lambda k: (k != k.strip() or "&" in k, k)):
        for rec_date, rec in history[isin].items():
            code = rec.get("code")
            if code and re.match(r"\d{4}-\d{2}-\d{2}$", rec_date):
                out.setdefault(code, {}).setdefault(rec_date, rec)
    return out


def unadjust_distributions(daily: list, recs: dict) -> list:
    """
    네이버 차트 API(siseJson)의 '분배 수정주가'를 원시 종가로 되돌린다.

    ⚠️ fchart siseJson은 배당락이 생길 때마다 그 이전 종가를 모두
       (1 - 분배금/전일종가) 비율로 소급 조정한 수정주가를 준다.
       현재가(m.stock.naver.com)는 원시 가격이라, 그대로 쓰면
       주가 수익률에 분배금이 섞이고 총수익률은 분배금을 두 번 더한다.
       (2026-09-30 발견 — TIGER 배당커버드콜액티브 1년 총수익률 161.78% → 실제 105.16%)

    최신 날짜부터 거꾸로 가며 배당락일을 지날 때마다 조정 비율을 되돌린다.
      원시 전일종가 = 조정 전일종가 / (그 뒤 누적 비율) + 분배금
    검증: 과거 스냅샷의 원시 종가와 ±3원, 1,014개 종목 두 시점 복원 간 0.3% 이내 일치.
    ⚠️ 2019-07 이전 분배금은 데이터가 없어 그 이전 구간은 완전히 되돌려지지 않는다.
    """
    if not daily or not recs:
        return daily
    trade_dates = [d for d, _ in daily]
    idx = {d: i for i, d in enumerate(trade_dates)}
    events: dict = {}
    for rec_date, rec in recs.items():
        exd = ex_dividend_date(rec_date, trade_dates)
        if exd in idx and idx[exd] > 0 and rec.get("dist", 0) > 0:
            events[exd] = events.get(exd, 0) + rec["dist"]
    if not events:
        return daily
    raw = [None] * len(daily)
    factor = 1.0
    for i in range(len(daily) - 1, -1, -1):
        d, p = daily[i]
        raw[i] = [d, int(round(p / factor))]
        if d in events and i > 0:
            dist = events[d]
            raw_prev = daily[i - 1][1] / factor + dist
            if raw_prev > dist:
                factor *= (raw_prev - dist) / raw_prev
    return raw


def unconfirmed_today(now_utc=None) -> str:
    """
    아직 장이 끝나지 않았으면 오늘 날짜(KST), 끝났으면 "".

    러너 시계는 UTC라 KST로 바꿔 본다. 정규장은 15:30에 끝나지만 수능일은 16:30이라
    17시를 경계로 한다(예약 시각은 17:30).
    """
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone(timedelta(hours=9)))
    return now.strftime("%Y-%m-%d") if now.hour < 17 else ""


def load_unconfirmed_dates() -> list:
    """마지막 날 값이 장중 가격으로 저장된 날짜들 (_format.json)."""
    try:
        with open(PRICE_FORMAT_FILE, encoding="utf-8") as f:
            return json.load(f).get("unconfirmed_dates", [])
    except Exception:
        return []


def confirmed_only(prev_raw: list, unconfirmed: list) -> list:
    """
    어제 저장분에서 비교에 쓸 확정 종가만 남긴다.

    예약 실행이 밀려 장중에 돌면 그날 가격이 종가로 저장되고, 다음 실행에서 진짜 종가로
    바뀐다. 이를 '과거 종가가 바뀌었다'로 세면 거짓 경고가 수백 개 나온다
    (2026-12-12 483개, 12-16 433개 — 뉴스레터 보류로 이어짐).
    장중 값은 그 파일의 '마지막 날'에만 있을 수 있으므로 그 하루만 뺀다.
    """
    if prev_raw and prev_raw[-1][0] in unconfirmed:
        return prev_raw[:-1]
    return prev_raw


def check_raw_consistency(code: str, new_raw: list, prev_raw: list, tol: float = 0.005):
    """
    오늘 변환한 원시 종가가 어제 저장한 원시 종가와 같은지 확인한다.
    과거 종가는 원래 바뀌면 안 되므로, 어긋나면 변환에 쓴 분배 이력이
    네이버의 조정과 맞지 않는다는 뜻이다. (분배 기록 누락, 또는 네이버가
    수정주가를 그만 주는 경우) → (최대 괴리율, 날짜) 반환, 문제 없으면 None
    """
    if not prev_raw:
        return None
    old = {d: p for d, p in prev_raw}
    worst = None
    for d, p in new_raw:
        q = old.get(d)
        if q and q > 0 and d >= "2019-08-01":
            gap = abs(p / q - 1)
            if gap > tol and (worst is None or gap > worst[0]):
                worst = (gap, d)
    return worst


def notice_prev_close(code: str, prev_day: str, headers: dict) -> int:
    """
    분배율 계산용 '공시일 전일 종가'.

    ⚠️ 네이버 차트 가격(fetch_naver_historical_price)은 배당락이 지나면 소급 조정된다.
       그래서 배당락 이후 분배율을 다시 계산하면 분모가 낮아져 분배율이 부풀려졌다
       (2026-09-30 확인 — 9월 월중 ACE미국반도체 3.00% → 3.10% 등 11개).
       저장된 원시 종가(price_history, _format.json 있음)를 우선 쓴다.
       저장분이 prev_day까지 아직 없으면(전날 데일리 실행 전) 네이버에서 받는다 —
       공시 직후라 아직 배당락 전이므로 그 값은 원시 가격이다.
    """
    if PRICE_FORMAT_FILE.exists():
        f = PRICE_HISTORY_DIR / f"{code}.json"
        try:
            with open(f, encoding="utf-8") as fp:
                rows = json.load(fp)
            # 종전 네이버 조회(최근 60거래일)와 같은 범위에서만 쓴다. 그보다 오래된 공시는
            # 종전처럼 네이버 조회가 0을 돌려 기존 분배율이 유지된다 — 범위를 넓히면
            # 오래된 비current 종목 500여 개의 분배율까지 새로 계산돼 버린다.
            recent = rows[-60:]
            if recent and recent[0][0] <= prev_day <= rows[-1][0]:
                price = find_price_at_or_before(recent, prev_day)
                if price > 0:
                    return price
        except Exception:
            pass
    return fetch_naver_historical_price(code, prev_day, headers)


def ex_dividend_date(record_date: str, trade_dates: list) -> str:
    """
    기준일(history 키 = ex_date) → 배당락일(기준일 직전 거래일).

    이력 안이면 실제 거래일에서 역산하므로 공휴일도 반영된다.
    기준일이 이력보다 뒤(아직 오지 않음)면 주말만 건너뛴 계산값을 쓴다.
    """
    i = bisect.bisect_left(trade_dates, record_date)
    if 0 < i < len(trade_dates):
        return trade_dates[i - 1]
    try:
        return prev_business_day(record_date)
    except ValueError:
        return ""


def dist_in_window(isin: str, history: dict, trade_dates: list,
                   start_date: str, end_date: str) -> int:
    """
    start_date 종가에 사서 end_date 종가까지 들고 있었을 때 받는 분배금 합계.

    ⚠️ 배당락일이 (start_date, end_date] 안에 있는 분배금만 센다.
       - start_date 당일이 배당락일이면 시작 가격이 이미 분배금만큼 빠진 뒤라 받지 못한다
       - 배당락일이 end_date 뒤면 아직 주가가 빠지지 않았으므로 더하면 이중 계산이다
       기준일(ex_date)로 판단하면 두 경계 모두 틀린다. (2026-09-29 수정 — 1개월 총수익률 138개 과대)
    """
    total = 0
    for rec_date, rec in history.get(isin, {}).items():
        exd = ex_dividend_date(rec_date, trade_dates)
        if exd and start_date < exd <= end_date:
            total += rec["dist"]
    return total


def calc_returns(item: dict, daily: list, history: dict) -> dict:
    """
    일별 이력으로 주가 수익률 및 분배금 포함 총수익률 계산.
    - 1주: 금요일 종가 기준 (이번 주 금요일 vs 지난 주 금요일) — 주간 고정
    - 1M/3M/6M/1Y: 정확한 일별 종가 기준
    - 상장이후: 상장 첫날 종가 기준
    """
    current_price = item.get("price", 0)
    if not current_price or not daily:
        return {}

    isin = item["isin"]
    now  = datetime.now()
    ret  = {}
    trade_dates = [d for d, _ in daily]
    end_date    = trade_dates[-1]   # 현재가의 거래일

    # 상장 이후 (가장 오래된 일별 데이터 기준 = 상장일 종가)
    if daily:
        oldest_date, oldest_price = daily[0]
        if oldest_price > 0:
            ret["price_listed"] = oldest_price
            pr = round((current_price - oldest_price) / oldest_price * 100, 2)
            ret["return_listed"] = pr
            dist_sum = dist_in_window(isin, history, trade_dates, oldest_date, end_date)
            ret["total_return_listed"] = round(
                (current_price - oldest_price + dist_sum) / oldest_price * 100, 2)

    # 1주 수익률 (ETF 상세 + 랭킹 공통, ret1w): 오늘 기준 7일 전 종가 대비 — 매일 갱신
    # 1주 수익률 (ret1wf): 금요일→금요일 고정 기준 — 매주 금요일 갱신 (현재 미사용)
    today_str = now.strftime("%Y-%m-%d")
    this_fri_date, this_fri_price = find_friday_price(daily, today_str)
    if this_fri_price > 0:
        last_fri_target = (datetime.strptime(this_fri_date, "%Y-%m-%d") - timedelta(days=7)).strftime("%Y-%m-%d")
        last_fri_date, last_fri_price = find_friday_price(daily, last_fri_target)
        if last_fri_price > 0:
            ret["return_1wf"] = round((this_fri_price - last_fri_price) / last_fri_price * 100, 2)
            dist_sum = dist_in_window(isin, history, trade_dates, last_fri_date, this_fri_date)
            ret["total_return_1wf"] = round(
                (this_fri_price - last_fri_price + dist_sum) / last_fri_price * 100, 2)

    # 1주/1개월 이상: 정확한 일별 종가 기준 (ETF 상세 페이지용)
    for label, days in [("1w", 7), ("1m", 30), ("3m", 91), ("6m", 182), ("1y", 365)]:
        target = (now - timedelta(days=days)).strftime("%Y-%m-%d")
        past_price = find_price_at_or_before(daily, target)
        if not past_price:
            continue
        ret[f"price_{label}"] = past_price
        pr = round((current_price - past_price) / past_price * 100, 2)
        ret[f"return_{label}"] = pr
        # 시작가 = target 이하 마지막 거래일 종가 → 그 날짜 '다음'부터 배당락된 분배금만 받는다
        start_date = trade_dates[bisect.bisect_right(trade_dates, target) - 1]
        dist_sum = dist_in_window(isin, history, trade_dates, start_date, end_date)
        ret[f"total_return_{label}"] = round(
            (current_price - past_price + dist_sum) / past_price * 100, 2)

    return ret


def calc_stability_metrics(isin: str, history: dict, current_price: int = 0, freq: str = "") -> dict:
    """
    분배금 안정성 지표 계산.
    - stab_score  : 매우 안정 / 안정 / 보통 / 주의 / 데이터 부족
    - stab_trend  : 증가 / 유지 / 감소 / 데이터 부족
    - stab_level  : 보수적 / 일반적 / 공격적 / 주의

    집계 기준 (히스토리·안정성 일치):
    - 월배당/월배당추정: 최근 6건 (개수 기준)
    - 분기배당이상: 최근 4건 (개수 기준)
    날짜 기준(182일)은 사용하지 않음 — 경계 날짜에 따라 7건/5건이 포함돼
    분배금 히스토리 섹션(slice(-6/-4))과 값이 달라지는 문제가 있었음.
    """
    result = {
        "stab_score": "", "stab_variation": 0.0,
        "stab_trend": "", "trend_change_pct": 0.0,
        "stab_level": "", "annual_dist": 0,
        "avg_monthly_dist": 0.0, "avg_monthly_rate": 0.0,
    }
    if isin not in history:
        return result

    records = history[isin]
    jan1_str  = datetime.now().strftime("%Y-01-01")

    sorted_keys = sorted(records.keys())
    year_dists  = [records[k]["dist"] for k in sorted_keys if k >= jan1_str]

    result["annual_dist"] = sum(year_dists)

    # 월배당: 최근 6건, 비월배당: 최근 4건 (개수 기준)
    is_monthly = freq in ("월배당", "월배당추정")
    n_six   = 6 if is_monthly else 4
    n_three = 3 if is_monthly else 2

    six_dists = [records[k]["dist"] for k in sorted_keys[-n_six:]]
    recent3   = [records[k]["dist"] for k in sorted_keys[-n_three:]]
    prev3     = [records[k]["dist"] for k in sorted_keys[-n_six:-n_three]]

    # ① 안정성: 최근 N건 변동폭 / 평균
    if len(six_dists) >= 2:
        avg = sum(six_dists) / len(six_dists)
        if avg > 0:
            variation = (max(six_dists) - min(six_dists)) / avg * 100
            result["stab_variation"] = round(variation, 1)
            if   variation <= 15: result["stab_score"] = "변동 적음"
            elif variation <= 30: result["stab_score"] = "변동 보통"
            elif variation <= 50: result["stab_score"] = "변동 큼"
            else:                 result["stab_score"] = "변동 매우 큼"
    elif six_dists:
        result["stab_score"] = "데이터 부족"

    # ② 추세: 최근 N/2건 vs 이전 N/2건 평균
    if recent3 and prev3:
        r_avg = sum(recent3) / len(recent3)
        p_avg = sum(prev3)  / len(prev3)
        if p_avg > 0:
            chg = (r_avg - p_avg) / p_avg * 100
            result["trend_change_pct"] = round(chg, 1)
            if   chg >  10: result["stab_trend"] = "증가"
            elif chg < -10: result["stab_trend"] = "감소"
            else:           result["stab_trend"] = "유지"
    elif recent3:
        result["stab_trend"] = "데이터 부족"

    # ③ 평균 월분배금·분배율 (개수 기준, 동일유형 그룹비교용)
    if six_dists:
        avg_dist = sum(six_dists) / len(six_dists)
        result["avg_monthly_dist"] = round(avg_dist, 1)
        if current_price > 0:
            result["avg_monthly_rate"] = round(avg_dist / current_price * 100, 3)
    # stab_level 은 전체 ETF 처리 후 그룹 평균 대비로 별도 설정

    return result


def get_peer_group(item: dict) -> str:
    """ETF 동일유형 그룹 분류 (월분배 수준 비교용)"""
    freq = item.get("freq", "")
    typ  = item.get("type", "")
    if freq in ("월배당", "월배당추정"):
        if typ == "커버드콜": return "월배당(커버드콜)"
        if typ == "리츠":     return "월배당(리츠)"
        return "월배당(일반배당)"
    return "분기배당이상"


def fetch_naver_prices(codes: list) -> tuple:
    """
    네이버 금융 모바일 ETF API로 전날 종가·시가총액 일괄 조회.
    Returns: ({code: price}, {code: market_cap_str}, price_date_str)
    """
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": "https://m.stock.naver.com/",
        "Accept": "application/json, text/plain, */*",
    }

    # 워크플로우가 17:30 KST(장 마감 후)에 실행되므로 오늘 날짜가 곧 종가 기준일
    price_date = datetime.now().strftime("%Y-%m-%d")

    prices = {}
    market_caps = {}
    ok = fail = 0

    print(f"\n{'='*50}")
    print("📈 네이버 금융 전날 종가·시가총액 조회")
    print(f"{'='*50}")
    print(f"총 {len(codes)}개 종목 조회 중...\n")

    for i, code in enumerate(codes):
        try:
            url = f"https://m.stock.naver.com/api/etf/{code}/basic"
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            close_str = data.get("closePrice", "").replace(",", "")
            if close_str and close_str.lstrip("-").isdigit() and int(close_str) > 0:
                prices[code] = int(close_str)
                ok += 1
            else:
                fail += 1

            market_caps[code] = data.get("marketValue", "")

            if (i + 1) % 100 == 0:
                print(f"  진행: {i+1}/{len(codes)} (성공 {ok}개)")

            time.sleep(0.05)

        except Exception:
            fail += 1
            time.sleep(0.05)

    print(f"✅ {ok}개 성공 / {fail}개 실패")
    print(f"📅 기준일: {price_date}")
    return prices, market_caps, price_date


def resolve_price_date(price_date: str, samples: list) -> str:
    """
    실제 종가 기준일을 판별한다.

    fetch_naver_prices()가 돌려주는 price_date는 '실행 당일' 날짜일 뿐이다.
    주말·공휴일에 실행하면 네이버가 주는 값은 직전 거래일 종가인데
    라벨만 비거래일 날짜(예: 토요일)로 표시된다.

    samples: [(마지막_거래일, 마지막_종가, 현재가), ...]
    """
    # 종가 조회에 실패한 종목(price=0)은 판별 근거가 못 되므로 제외
    samples = [s for s in samples if s[0] and s[2]]
    if not samples:
        return price_date

    real = max(d for d, _, _ in samples)
    if real >= price_date:
        return price_date       # 당일 종가가 이미 이력에 있음 = 거래일이 맞다

    # 최근 거래일까지 이력이 있는 종목만 평가 (상장폐지 종목은 노이즈)
    active = [(c, p) for d, c, p in samples if d == real]
    if not active:
        return price_date

    # 현재가가 이력 마지막 종가와 다르면 장중 실행 — 오늘 시세가 맞다
    stale = sum(1 for c, p in active if c == p)
    if stale < len(active) * 0.9:
        return price_date

    return real


def sample_last_closes(latest: list, limit: int = 100) -> list:
    """저장된 종가 이력에서 (마지막 거래일, 마지막 종가, 현재가) 샘플 추출"""
    samples = []
    for item in latest:
        if len(samples) >= limit:
            break
        f = OUT_DIR / "price_history" / f"{item['code']}.json"
        if not f.exists():
            continue
        try:
            with open(f, encoding="utf-8") as fp:
                daily = json.load(fp)
            if daily:
                samples.append((daily[-1][0], daily[-1][1], item.get("price")))
        except Exception:
            pass
    return samples


def update_prices(latest: list, price_map: dict):
    """
    주가 데이터를 업데이트하고 분배율 재계산.
    price_map: {isin: price} 또는 {code: price}
    실서비스에서 네이버/KRX API 연동 후 호출.
    """
    updated = 0
    for item in latest:
        price = price_map.get(item["isin"]) or price_map.get(item["code"])
        if price and price > 0:
            item["price"] = price
            item["rate"] = round(item["dist"] / price * 100, 2)
            updated += 1
    print(f"주가 업데이트: {updated}개")
    return latest


def print_frequency_summary(history: dict):
    """분배 주기 분류 결과 요약 출력"""
    print("\n" + "=" * 50)
    print("📈 분배 주기 분류 결과")
    print("=" * 50)
    counter = defaultdict(int)
    for isin in history:
        freq = classify_frequency(isin, history)
        if freq == "확인필요":
            # 최근 이름으로 재시도
            records = history[isin]
            if records:
                latest_rec = sorted(records.items())[-1][1]
                freq = classify_frequency_by_name(latest_rec.get("name", ""))
        counter[freq] += 1

    for freq, cnt in sorted(counter.items()):
        print(f"  {freq}: {cnt}개")


def inject_html():
    """
    etf_data.js 내용을 HTML 파일의 ETF_END/ETF_MID 블록에 자동 삽입.
    HTML과 etf_data.js 모두 같은 폴더 구조에 있다고 가정.
    """
    print("\n" + "=" * 50)
    print("🔧 HTML 자동 삽입")
    print("=" * 50)

    html_path = BASE_DIR / "index.html"
    if not html_path.exists():
        for f in sorted(BASE_DIR.glob("*.html")):
            txt = f.read_text(encoding="utf-8", errors="replace")
            if "const ETF_ALL" in txt or "const ETF_END" in txt:
                html_path = f
                break
        else:
            print("⚠️  HTML 파일을 찾지 못했습니다.")
            return
    js_content = JS_FILE.read_text(encoding="utf-8")

    html = html_path.read_text(encoding="utf-8", errors="replace")

    # ETF_ALL 또는 ETF_END 마커 찾기
    start = html.find("const ETF_ALL")
    if start == -1:
        start = html.find("const ETF_END")
    # PRICE_DATE가 있으면 그 앞부터 교체
    pd_pos = html.find("const PRICE_DATE")
    if pd_pos != -1 and (start == -1 or pd_pos < start):
        start = pd_pos

    end = html.find("const TODAY")
    if start == -1 or end == -1:
        print(f"⚠️  교체 마커를 찾지 못했습니다. (ETF_ALL={start}, TODAY={end})")
        return

    new_html = html[:start] + js_content.strip() + "\n\n\n" + html[end:]
    html_path.write_text(new_html, encoding="utf-8")
    print(f"✅ {html_path.name} 업데이트 완료")


# ── 실행 ──
if __name__ == "__main__":
    import sys

    args = sys.argv[1:]

    # --fetch-meta: 기초지수명·상장일 캐시 갱신 (수동 또는 주 1회 실행 권장)
    if "--fetch-meta" in args:
        if not LATEST_FILE.exists():
            print(f"❌ {LATEST_FILE} 없음.")
            exit(1)
        with open(LATEST_FILE, encoding="utf-8") as f:
            latest = json.load(f)
        codes = list({item["code"] for item in latest})
        # API로 매번 다시 받는 필드만 비운다.
        # ⚠️ 캐시 파일을 통째로 지우면 안 된다. listed_date·manager는 네이버 금융
        #    HTML 스크래핑으로만 얻는 값이라, 그 페이지가 바뀌거나 막히면 전 종목이
        #    빈 값으로 덮이고 되돌릴 방법이 없다. (2026-09-14 사고 — 922개 전멸)
        if ETF_META_FILE.exists():
            with open(ETF_META_FILE, encoding="utf-8") as f:
                cached = json.load(f)
            for v in cached.values():
                for k in ("total_fee", "index_name", "summary", "holdings"):
                    v.pop(k, None)
            with open(ETF_META_FILE, "w", encoding="utf-8") as f:
                json.dump(cached, f, ensure_ascii=False, indent=2)
        fetch_etf_meta(codes)
        print("✅ 메타 데이터 갱신 완료")
        exit(0)

    # --prices-only: 종가 + 수익률 + 안정성 지표 업데이트
    if "--prices-only" in args:
        if not LATEST_FILE.exists():
            print(f"❌ {LATEST_FILE} 없음. 먼저 전체 실행하세요.")
            exit(1)

        with open(LATEST_FILE, encoding="utf-8") as f:
            latest = json.load(f)

        # history.json 로드 (총수익률·안정성 계산에 필요)
        history_for_returns: dict = {}
        if HISTORY_FILE.exists():
            with open(HISTORY_FILE, encoding="utf-8") as f:
                history_for_returns = json.load(f)

        codes = list({item["code"] for item in latest})
        price_map, market_caps, price_date = fetch_naver_prices(codes)

        # 현재 종가·시가총액 반영
        for item in latest:
            p = price_map.get(item["code"]) or price_map.get(item["isin"])
            if p and p > 0:
                item["price"] = p
            item["market_cap"] = market_caps.get(item["code"], "")

        # 일별 이력 조회 → 수익률 계산 (상장일부터 전체 구간 조회, 종목별 파일로 저장)
        hist_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://finance.naver.com/",
        }
        PRICE_HISTORY_DIR = OUT_DIR / "price_history"
        PRICE_HISTORY_DIR.mkdir(parents=True, exist_ok=True)

        print(f"\n{'='*50}")
        print("📈 일별 이력 조회 및 수익률 계산")
        print(f"{'='*50}")
        ret_ok = ret_fail = 0
        close_samples = []
        chg_tails     = {}       # code -> daily 꼬리 구간 (등락률은 기준일 확정 후 계산)
        code_dists    = dists_by_code(history_for_returns)
        # 저장된 종가 이력이 이미 원시 종가인지 (변환 도입 첫 실행이면 비교를 건너뛴다)
        prev_is_raw   = PRICE_FORMAT_FILE.exists()
        unconfirmed   = load_unconfirmed_dates()     # 장중 가격이 저장된 날짜 (비교에서 제외)
        today_open    = unconfirmed_today()          # 지금 장이 안 끝났으면 오늘 날짜
        mismatches    = []
        for i, item in enumerate(latest):
            code  = item["code"]
            daily = fetch_daily_price_history(code, item.get("listed_date", ""), hist_headers)
            if daily:
                recs  = code_dists.get(code, {})
                daily = unadjust_distributions(daily, recs)   # 네이버 수정주가 → 원시 종가
                if prev_is_raw:
                    prev_file = PRICE_HISTORY_DIR / f"{code}.json"
                    try:
                        with open(prev_file, encoding="utf-8") as fp:
                            prev_raw = json.load(fp)
                    except Exception:
                        prev_raw = []
                    bad = check_raw_consistency(code, daily, confirmed_only(prev_raw, unconfirmed))
                    if bad:
                        mismatches.append((bad[0], code, item["name"], bad[1]))
                close_samples.append((daily[-1][0], daily[-1][1], item.get("price")))
                rets = calc_returns(item, daily, {item["isin"]: recs})
                for k, v in rets.items():
                    item[k] = v
                # 전일 대비 등락률은 종가 기준일(price_date)이 확정된 뒤에 계산한다.
                # 여기서는 판단에 필요한 최근 구간만 모아둔다.
                chg_tails[code] = daily[-10:]
                with open(PRICE_HISTORY_DIR / f"{code}.json", "w", encoding="utf-8") as f:
                    json.dump(daily, f, ensure_ascii=False)
                ret_ok += 1
            else:
                ret_fail += 1
            time.sleep(0.08)
            if (i + 1) % 100 == 0:
                print(f"  진행: {i+1}/{len(latest)} (성공 {ret_ok}개)")

        print(f"수익률 계산: {ret_ok}개 성공 / {ret_fail}개 실패")
        print(f"💾 종목별 종가 이력 저장(원시 종가): {PRICE_HISTORY_DIR}")
        if not prev_is_raw:
            print("ℹ️  원시 종가 변환 첫 실행 — 이전 이력과의 비교는 다음 실행부터 한다")
        elif mismatches:
            mismatches.sort(reverse=True)
            print(f"⚠️  과거 원시 종가가 어제와 0.5% 넘게 달라진 종목 {len(mismatches)}개 — "
                  "분배 기록 누락 또는 네이버 수정주가 방식 변경을 의심할 것")
            for gap, code, name, d in mismatches[:10]:
                print(f"     {code} {name}: {d} {gap*100:.2f}%")
        else:
            print("✅ 과거 원시 종가가 어제 저장분과 일치")
        # 위 결과를 파일로 남긴다. 로그 경고만으로는 아무도 못 보고 지나간다 —
        # 자동 발송(auto_data_newsletter.py)이 이 파일을 읽어, 걸린 종목이 발송 대상에 있으면 멈춘다.
        with open(PRICE_INTEGRITY_FILE, "w", encoding="utf-8") as f:
            json.dump({
                "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "compared": prev_is_raw,
                "tolerance_pct": 0.5,
                "mismatch_count": len(mismatches),
                "mismatches": [{"code": c, "name": n, "date": d, "gap_pct": round(g * 100, 2)}
                               for g, c, n, d in sorted(mismatches, reverse=True)[:200]],
            }, f, ensure_ascii=False, indent=2)
        with open(PRICE_FORMAT_FILE, "w", encoding="utf-8") as f:
            # 조회에 실패한 종목은 며칠 전 장중 값이 남아 있을 수 있어 최근 10개 날짜를 기억한다
            today_kst = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d")
            keep = [d for d in unconfirmed if d != today_kst]
            if today_open and any(d == today_open for d, _, _ in close_samples):
                keep.append(today_open)
                print(f"ℹ️  장 마감 전 실행 — {today_open} 값은 확정 종가가 아니므로 다음 비교에서 제외한다")
            json.dump({"type": "raw", "note": "네이버 siseJson 분배 수정주가를 원시 종가로 되돌린 값",
                       "unconfirmed_dates": keep[-10:]}, f, ensure_ascii=False)

        # 종가 기준일 보정 (비거래일 실행 시 실제 종가 날짜로 교체)
        real_date = resolve_price_date(price_date, close_samples)
        if real_date != price_date:
            print(f"⚠️  {price_date}는 거래일이 아님 → 종가 기준일을 {real_date}로 보정")
            price_date = real_date

        # 전일 대비 등락률 — 기준일이 확정된 뒤에 계산해야 한다.
        # 기준일보다 앞선 가장 최근 거래일의 종가가 곧 전일 종가다.
        #
        # ⚠️ 종가가 현재가와 "같다"는 이유로 한 칸 더 앞을 잡으면 안 된다.
        #    이틀 연속 같은 가격에 마감하는 종목이 실제로 있어서, 그 경우 하루 전
        #    등락률이 오늘 값으로 새어 나온다. 오직 날짜로만 판단한다.
        chg_ok = 0
        for item in latest:
            tail      = chg_tails.get(item["code"])
            cur_price = item.get("price")
            if not tail or not cur_price:
                continue
            prev_close = next((c for d, c in reversed(tail) if d < price_date), 0)
            if prev_close > 0:
                item["chg_pct"] = round((cur_price - prev_close) / prev_close * 100, 2)
                chg_ok += 1
        print(f"📊 전일 대비 등락률: {chg_ok}개 계산 (기준일 {price_date})")

        # 안정성 지표 계산 (분배율 수준은 공시일 전일 종가 기준)
        for item in latest:
            notice_prev_price = (
                int(item["dist"] / item["rate"] * 100)
                if item.get("rate", 0) > 0 else item.get("price", 0)
            )
            stab = calc_stability_metrics(
                item["isin"], history_for_returns, notice_prev_price, item.get("freq", ""))
            item.update(stab)

        # 피어그룹 월분배율(평균)·월분배금(중앙값) 계산 → stab_level / stab_level_dist 설정
        peer_rates = defaultdict(list)
        peer_dists = defaultdict(list)
        for item in latest:
            g = get_peer_group(item)
            r = item.get("avg_monthly_rate", 0)
            d = item.get("avg_monthly_dist", 0)
            if r > 0: peer_rates[g].append(r)
            if d > 0: peer_dists[g].append(d)
        group_avg_rate = {g: sum(v)/len(v) for g, v in peer_rates.items() if v}
        # 분배금은 1주 가격에 비례해 커지므로 평균을 쓰면 1주 100만 원대 상품 몇 개가 기준을 끌어올린다
        group_avg_dist = {g: statistics.median(v) for g, v in peer_dists.items() if v}
        for item in latest:
            g        = get_peer_group(item)
            my_rate  = item.get("avg_monthly_rate", 0)
            ga_rate  = group_avg_rate.get(g, 0)
            my_dist  = item.get("avg_monthly_dist", 0)
            ga_dist  = group_avg_dist.get(g, 0)
            item["peer_group"]      = g
            item["group_avg_rate"]  = round(ga_rate, 3)
            item["group_avg_dist"]  = round(ga_dist, 1)
            if my_rate > 0 and ga_rate > 0:
                if   my_rate > ga_rate * 1.1: item["stab_level"]      = "평균보다 높음"
                elif my_rate < ga_rate * 0.9: item["stab_level"]      = "평균보다 낮음"
                else:                          item["stab_level"]      = "평균 수준"
            if my_dist > 0 and ga_dist > 0:
                if   my_dist > ga_dist * 1.1: item["stab_level_dist"] = "평균보다 높음"
                elif my_dist < ga_dist * 0.9: item["stab_level_dist"] = "평균보다 낮음"
                else:                          item["stab_level_dist"] = "평균 수준"

        # 메타 데이터 병합 (기초지수, 상장일, 운용사)
        meta_cache = {}
        if ETF_META_FILE.exists():
            with open(ETF_META_FILE, encoding="utf-8") as f:
                meta_cache = json.load(f)

        # 메타를 다시 받아야 하는 코드: 캐시에 아예 없거나, 상장일이 비어 있는 것.
        # ⚠️ "캐시에 키가 있는가"가 아니라 "값이 있는가"로 판단해야 한다.
        #    종전에는 키 유무만 봐서, 상장일이 빈 문자열로 남은 종목은 평일 실행이
        #    한 번도 재시도하지 않았다. 주 1회(월요일 --fetch-meta)뿐이라
        #    그 경로가 고장 나면 빈 값이 그대로 눌러앉았다. (2026-09-14 사고)
        new_codes = [c for c in codes if c not in meta_cache]
        stale_codes = [c for c in codes
                       if c in meta_cache and not meta_cache[c].get("listed_date")]
        retry_codes = new_codes + stale_codes
        if retry_codes:
            detail = f": {retry_codes}" if len(retry_codes) <= 20 else ""
            print(f"\n메타 조회 대상 {len(retry_codes)}개 "
                  f"(신규 {len(new_codes)} / 상장일 없음 {len(stale_codes)}){detail}")
            fetch_etf_meta(retry_codes)
            if ETF_META_FILE.exists():
                with open(ETF_META_FILE, encoding="utf-8") as f:
                    meta_cache = json.load(f)

        for item in latest:
            m = meta_cache.get(item["code"], {})
            # 캐시가 비어 있으면 기존 값을 유지한다 — 빈 값으로 덮어쓰지 않는다
            item["listed_date"] = m.get("listed_date", "") or item.get("listed_date", "")
            # 운용사: 브랜드 매핑 우선(정확), 없으면 네이버 스크래핑, 최종 fallback 브랜드명
            item["manager"] = (
                BRAND_TO_COMPANY.get(item["brand"], "") or
                m.get("manager", "") or
                item["brand"]
            )
            item["total_fee"]   = m.get("total_fee", 0)
            item["index_name"]  = m.get("index_name", "")
            item["summary"]     = m.get("summary", "")
            item["holdings"]    = m.get("holdings", [])
        with open(LATEST_FILE, "w", encoding="utf-8") as f:
            json.dump(latest, f, ensure_ascii=False, indent=2)

        build_js(latest, price_date, earliest_dist_date(history_for_returns))
        inject_html()

        print("\n✅ 종가·수익률·안정성 업데이트 완료!")
        print(f"   - price_date : {price_date}")
        print(f"   - etf_data.js: {JS_FILE}")
        exit(0)

    # 특정 월 지정 가능: python etf_data_processor.py 2026-04
    target_month = args[0] if args else None

    # 기존 latest.json 보존 (상장일·운용사·수익률 필드 유지용)
    prev_latest_map: dict = {}
    if LATEST_FILE.exists():
        try:
            with open(LATEST_FILE, encoding="utf-8") as f:
                prev_data = json.load(f)
            prev_latest_map = {item["code"]: item for item in prev_data}
        except Exception:
            prev_latest_map = {}

    # 1. 전체 이력 구축
    history = build_history()

    if not history:
        print("처리할 데이터가 없습니다. data/raw/ 폴더에 XLS 파일을 넣어주세요.")
        exit(1)

    # 2. 주기 분류 요약
    print_frequency_summary(history)

    # 3. 최신 데이터 생성
    latest = build_latest(history, target_month)

    if not latest:
        print("최신 데이터가 없습니다.")
        exit(1)

    # 4. 현재 종가·시가총액 조회 → price/market_cap 필드 업데이트
    codes = list({item["code"] for item in latest})
    price_map, market_caps, price_date = fetch_naver_prices(codes)
    for item in latest:
        p = price_map.get(item["code"]) or price_map.get(item["isin"])
        if p and p > 0:
            item["price"] = p
            item["rate"] = round(item["dist"] / p * 100, 2)  # 임시값 (다음 단계에서 재계산)
        item["market_cap"] = market_caps.get(item["code"], "")

    # 종가 기준일 보정 (비거래일 실행 시 저장된 종가 이력으로 실제 날짜 판별)
    real_date = resolve_price_date(price_date, sample_last_closes(latest))
    if real_date != price_date:
        print(f"⚠️  {price_date}는 거래일이 아님 → 종가 기준일을 {real_date}로 보정")
        price_date = real_date

    # 5. 공시일자 전일 역사 종가로 분배율 재계산
    hist_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://finance.naver.com/",
    }
    print("\n" + "=" * 50)
    print("📊 공시일자 전일 종가로 분배율 계산")
    print("=" * 50)
    rate_updated = rate_fallback = 0
    for item in latest:
        nd = item.get("notice_date", "")
        if nd:
            prev_day = prev_business_day(nd)
            hist_price = notice_prev_close(item["code"], prev_day, hist_headers)
            if hist_price > 0:
                item["rate"] = round(item["dist"] / hist_price * 100, 2)
                rate_updated += 1
            else:
                rate_fallback += 1  # 현재 종가 임시값 유지
        else:
            rate_fallback += 1
    print(f"  → 공시일자 전일 기준: {rate_updated}개 | 현재 종가 fallback: {rate_fallback}개")

    # 6. 안정성 지표 계산 (count 기준: 월배당 6건/3건, 비월배당 4건/2건)
    for item in latest:
        notice_prev_price = (
            int(item["dist"] / item["rate"] * 100)
            if item.get("rate", 0) > 0 else item.get("price", 0)
        )
        stab = calc_stability_metrics(
            item["isin"], history, notice_prev_price, item.get("freq", ""))
        item.update(stab)

    # 피어그룹 월분배율(평균)·월분배금(중앙값) 계산 → stab_level / stab_level_dist 설정
    peer_rates = defaultdict(list)
    peer_dists = defaultdict(list)
    for item in latest:
        g = get_peer_group(item)
        r = item.get("avg_monthly_rate", 0)
        d = item.get("avg_monthly_dist", 0)
        if r > 0: peer_rates[g].append(r)
        if d > 0: peer_dists[g].append(d)
    group_avg_rate = {g: sum(v)/len(v) for g, v in peer_rates.items() if v}
    # 분배금은 1주 가격에 비례해 커지므로 평균을 쓰면 1주 100만 원대 상품 몇 개가 기준을 끌어올린다
    group_avg_dist = {g: statistics.median(v) for g, v in peer_dists.items() if v}
    for item in latest:
        g        = get_peer_group(item)
        my_rate  = item.get("avg_monthly_rate", 0)
        ga_rate  = group_avg_rate.get(g, 0)
        my_dist  = item.get("avg_monthly_dist", 0)
        ga_dist  = group_avg_dist.get(g, 0)
        item["peer_group"]      = g
        item["group_avg_rate"]  = round(ga_rate, 3)
        item["group_avg_dist"]  = round(ga_dist, 1)
        if my_rate > 0 and ga_rate > 0:
            if   my_rate > ga_rate * 1.1: item["stab_level"]      = "평균보다 높음"
            elif my_rate < ga_rate * 0.9: item["stab_level"]      = "평균보다 낮음"
            else:                          item["stab_level"]      = "평균 수준"
        if my_dist > 0 and ga_dist > 0:
            if   my_dist > ga_dist * 1.1: item["stab_level_dist"] = "평균보다 높음"
            elif my_dist < ga_dist * 0.9: item["stab_level_dist"] = "평균보다 낮음"
            else:                          item["stab_level_dist"] = "평균 수준"

    # 7. 기존 수익률·메타 필드 보존 (덮어쓰기 방지)
    PRESERVE_FIELDS = [
        "listed_date", "manager", "index_name", "total_fee", "summary", "holdings", "market_cap",
        "return_1w", "return_1m", "return_3m", "return_6m", "return_1y", "return_listed",
        "total_return_1w", "total_return_1m", "total_return_3m",
        "total_return_6m", "total_return_1y", "total_return_listed",
        "return_1wf", "total_return_1wf",
        "price_1w", "price_1m", "price_3m", "price_6m", "price_1y", "price_listed",
        "chg_pct",
    ]
    for item in latest:
        prev = prev_latest_map.get(item["code"])
        if prev:
            for field in PRESERVE_FIELDS:
                if field in prev and field not in item:
                    item[field] = prev[field]

    # 메타 캐시에서 상장일·운용사 강제 반영 (prev_latest 없는 신규 ETF 포함)
    meta_cache: dict = {}
    if ETF_META_FILE.exists():
        with open(ETF_META_FILE, encoding="utf-8") as f:
            meta_cache = json.load(f)
    for item in latest:
        m = meta_cache.get(item["code"], {})
        if not item.get("listed_date"):
            item["listed_date"] = m.get("listed_date", "")
        # 운용사: 브랜드 매핑 우선(정확), 없으면 네이버 스크래핑, 최종 fallback 브랜드명
        item["manager"] = (
            BRAND_TO_COMPANY.get(item["brand"], "") or
            m.get("manager", "") or
            item["brand"]
        )
        item["total_fee"]  = m.get("total_fee", 0)
        item["index_name"] = m.get("index_name", "")
        item["summary"]    = m.get("summary", "")
        item["holdings"]   = m.get("holdings", [])

    # latest.json 최종 저장 (rate 확정 후)
    with open(LATEST_FILE, "w", encoding="utf-8") as f:
        json.dump(latest, f, ensure_ascii=False, indent=2)

    # 8. JS 파일 생성
    build_js(latest, price_date, earliest_dist_date(history))

    # 9. HTML 자동 삽입
    inject_html()

    print("\n✅ 완료!")
    print(f"   - history.json : {HISTORY_FILE}")
    print(f"   - latest.json  : {LATEST_FILE}")
    print(f"   - etf_data.js  : {JS_FILE}")
