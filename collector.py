#!/usr/bin/env python3
"""
국내 주요 10대 건설사(상장 6 + 비상장 4) 플랜트 수주·진행 프로젝트 자동 수집기

- Open DART API:
  1) corpCode.xml -> 10개사 고유번호(corp_code) 자동 매핑
  2) list.json -> 단일판매·공급계약(수시공시) 및 분기/반기/사업보고서(정기공시) 조회
  3) document.xml -> 공시 원문 ZIP 내 XML/HTML에서 계약 정보 및 '수주상황' 표 추출
- Google News RSS:
  - 비상장 4개사(현대엔지니어링, SK에코플랜트, 포스코이앤씨, 롯데건설) 수시 수주 보완
- Gemini API (선택, GEMINI_API_KEY 설정 시):
  - 회사별로 다른 '수주상황' 표 및 뉴스 기사를 대시보드 표준 JSON 스키마로 자동 정규화

출력: 대시보드('JSON 불러오기')와 100% 호환되는 data/projects.json
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sys
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup

try:
    import feedparser
except ImportError:
    feedparser = None

DART_BASE = "https://opendart.fss.or.kr/api"
CACHE_DIR = Path(__file__).resolve().parent / ".cache"

# 대상 10개사 (상장사는 정확한 KRX 종목코드로 구/소멸법인 중복 매칭 방지)
TARGET_COMPANIES: list[dict[str, Any]] = [
    {"name": "삼성E&A", "is_listed": True, "stock_code": "028050", "aliases": ["삼성E&A", "삼성이앤에이", "삼성엔지니어링"]},
    {"name": "현대건설", "is_listed": True, "stock_code": "000720", "aliases": ["현대건설"]},
    {"name": "삼성물산", "is_listed": True, "stock_code": "028260", "aliases": ["삼성물산"]},
    {"name": "GS건설", "is_listed": True, "stock_code": "006360", "aliases": ["GS건설", "지에스건설"]},
    {"name": "대우건설", "is_listed": True, "stock_code": "047040", "aliases": ["대우건설"]},
    {"name": "DL이앤씨", "is_listed": True, "stock_code": "375500", "aliases": ["DL이앤씨", "디엘이앤씨"]},
    {"name": "현대엔지니어링", "is_listed": False, "stock_code": "", "aliases": ["현대엔지니어링"]},
    {"name": "SK에코플랜트", "is_listed": False, "stock_code": "", "aliases": ["SK에코플랜트", "에스케이에코플랜트"]},
    {"name": "포스코이앤씨", "is_listed": False, "stock_code": "", "aliases": ["포스코이앤씨", "포스코건설"]},
    {"name": "롯데건설", "is_listed": False, "stock_code": "", "aliases": ["롯데건설"]},
]

PLANT_KEYWORDS = [
    "플랜트", "EPC", "정유", "석유화학", "NCC", "스팀크래커", "크래커", "샤힌", "SHAHEEN",
    "가스", "LNG", "LNG터미널", "액화터미널", "저장터미널",
    "발전", "복합화력", "열병합", "원전", "원자력", "SMR", "태양광", "풍력", "신한울",
    "화공", "비료", "암모니아", "메탄올", "수소", "연료전지", "SOFC", "CCUS", "에너지", "SAF",
    "수처리", "담수화", "소각", "자원회수", "폐수", "초순수", "하수처리", "정수장", "환경플랜트", "바이오매스",
    "반도체", "배터리", "이차전지", "양극재", "리튬", "제철", "데이터센터", "클린룸", "크린룸",
    "바이오", "BIO", "제약", "의약품", "바이오로직스", "BIOREFINERY", "GMP",
    "저장탱크", "변전", "송전", "터빈", "보일러", "산업설비", "생산시설",
    "파드힐리", "FADHILI", "자푸라", "JAFURAH", "아미랄", "AMIRAL", "바라카", "BARAKAH",
    "BARKA", "GHUBRAH", "SHUWEIHAT", "AQUAPOLO", "REUSO", "TAZIZ", "ROSMARI",
    "REFINERY", "PETROCHEMICAL", "CHEMICAL", "GAS", "POWER", "SOLAR", "NUCLEAR",
    "WATER", "DESALINATION", "AMMONIA", "METHANOL", "HYDROGEN", "FERTILIZER",
    "POLYMER", "CRACKER", "ETHYLENE", "UTILITY", "FAB", "SEMICONDUCTOR", "BATTERY",
    "STEEL", "CCPP", "COMBINED", "TRAIN", "PLANT", "PDH", "HDPE", "LINE", "OGP",
]

SECTOR_RULES: list[tuple[str, list[str]]] = [
    ("가스/LNG", ["LNG", "가스", "파드힐리", "FADHILI", "자푸라", "JAFURAH", "액화", "저장탱크", "황회수", "OGP", "ROSMARI"]),
    ("화공/정유", ["석유화학", "화공", "정유", "스팀크래커", "NCC", "샤힌", "SHAHEEN", "비료", "암모니아", "메탄올", "TAZIZ", "에틸렌", "폴리머", "아미랄", "AMIRAL", "SAF", "BIOREFINERY"]),
    ("발전/에너지", ["발전", "복합화력", "열병합", "원전", "원자력", "SMR", "태양광", "풍력", "연료전지", "SOFC", "신한울", "바이오매스", "POWER", "SOLAR", "CCPP"]),
    ("환경/수처리", ["수처리", "담수화", "폐수", "초순수", "하수", "정수장", "소각", "자원회수", "환경플랜트", "BARKA", "GHUBRAH", "SHUWEIHAT", "AQUAPOLO", "REUSO", "WATER", "DESALINATION"]),
    ("산업/반도체·배터리", ["반도체", "Fab", "클린룸", "크린룸", "배터리", "이차전지", "양극재", "리튬", "제철", "데이터센터", "바이오", "BIO", "제약", "바이오로직스", "GMP"]),
]

KNOWN_COUNTRIES = [
    "사우디아라비아", "사우디", "UAE", "아랍에미리트", "카타르", "오만", "쿠웨이트", "이라크",
    "미국", "북미", "캐나다", "멕시코", "파나마", "폴란드", "체코", "불가리아",
    "인도네시아", "말레이시아", "베트남", "싱가포르", "인도", "투르크메니스탄", "나이지리아", "파키스탄",
]


@dataclass
class PlantProject:
    id: str
    company: str
    is_listed: bool
    project_name: str
    client: str
    country: str
    is_overseas: bool
    sector: str
    contract_amount_krw: int
    backlog_krw: int
    start_date: str
    end_date: str
    progress_pct: float
    status: str
    is_confidential: bool
    source_type: str
    source_url: str
    as_of_date: str
    is_recent_30d: bool = False
    project_group: str = ""
    confidential_until: str = ""
    summary: str = ""


def classify_sector(text: str) -> str:
    upper = text.upper()
    for sector, kws in SECTOR_RULES:
        if any(k.upper() in upper for k in kws):
            return sector
    return "화공/정유"


def detect_country(text: str) -> tuple[str, bool]:
    for c in KNOWN_COUNTRIES:
        if c in text:
            normalized = "사우디아라비아" if c == "사우디" else ("UAE" if c == "아랍에미리트" else c)
            return normalized, True
    if any(k in text for k in ["해외", "중동", "유럽", "동남아"]):
        return "해외(미상)", True
    return "대한민국", False


def is_plant_related(text: str) -> bool:
    upper = text.upper()
    return any(k.upper() in upper for k in PLANT_KEYWORDS)


def parse_krw_amount_explicit(raw: str) -> int:
    """기사 제목 등 자유 텍스트에서 '조/억' 단위가 명시된 금액만 안전하게 추출 ('22일' 오파싱 방지)"""
    if not raw:
        return 0
    s = raw.replace(",", "").replace(" ", "")
    m_jo = re.search(r"(\d+(?:\.\d+)?)조", s)
    m_eok = re.search(r"(\d+(?:\.\d+)?)억(?!달러)", s)
    if m_jo or m_eok:
        total = 0.0
        if m_jo:
            total += float(m_jo.group(1)) * 1e12
        if m_eok:
            total += float(m_eok.group(1)) * 1e8
        return int(total)
    return 0


def parse_krw_amount(raw: str, unit_multiplier: int = 1) -> int:
    """문자열 금액('1조 4,000억원', '1,850,000' 등)을 원(KRW) 단위 정수로 변환"""
    if not raw:
        return 0
    explicit = parse_krw_amount_explicit(raw)
    if explicit > 0:
        return explicit
    s = raw.replace(",", "").replace(" ", "")
    m_num = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m_num:
        return 0
    return int(float(m_num.group(0)) * unit_multiplier)


def normalize_date(raw: str, default: str = "") -> str:
    if not raw:
        return default
    m = re.search(r"(20\d{2})\D{0,2}(\d{1,2})\D{0,2}(\d{1,2})", raw)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m_ym = re.search(r"(20\d{2})\D{0,2}(\d{1,2})", raw)
    if m_ym:
        return f"{m_ym.group(1)}-{int(m_ym.group(2)):02d}-01"
    return default


def make_project_id(company: str, title: str, ref: str = "") -> str:
    digest = hashlib.sha1(f"{company}|{title}|{ref}".encode("utf-8")).hexdigest()[:8].upper()
    year = datetime.today().year
    return f"{year}-{digest}"


# ---------------------------------------------------------------------------
# 1. Open DART API 클라이언트
# ---------------------------------------------------------------------------

def get_corp_codes(api_key: str, use_cache: bool = True) -> dict[str, dict[str, Any]]:
    """Open DART corpCode.xml을 내려받아 대상 10개사의 8자리 corp_code 매핑"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path = CACHE_DIR / "corpCode.xml"

    if use_cache and cache_path.exists():
        mtime = datetime.fromtimestamp(cache_path.stat().st_mtime)
        if datetime.now() - mtime < timedelta(days=7):
            xml_bytes = cache_path.read_bytes()
        else:
            xml_bytes = _download_corp_code_xml(api_key, cache_path)
    else:
        xml_bytes = _download_corp_code_xml(api_key, cache_path)

    root = ET.fromstring(xml_bytes)
    stock_to_target: dict[str, dict[str, Any]] = {
        comp["stock_code"]: comp for comp in TARGET_COMPANIES if comp.get("stock_code")
    }
    alias_to_target: dict[str, dict[str, Any]] = {}
    for comp in TARGET_COMPANIES:
        for alias in comp["aliases"]:
            alias_to_target[alias.replace(" ", "").upper()] = comp

    matched: dict[str, dict[str, Any]] = {}
    for item in root.findall("list"):
        corp_name = (item.findtext("corp_name") or "").strip()
        corp_code = (item.findtext("corp_code") or "").strip()
        stock_code = (item.findtext("stock_code") or "").strip()
        modify_date = (item.findtext("modify_date") or "").strip()

        # 1) 상장사는 종목코드(stock_code) 일치 최우선 (구 삼성물산 등 소멸법인 완벽 차단)
        if stock_code and stock_code in stock_to_target:
            target = stock_to_target[stock_code]
            matched[target["name"]] = {
                **target,
                "corp_code": corp_code,
                "dart_name": corp_name,
                "stock_code": stock_code,
                "modify_date": modify_date,
            }
            continue

        # 2) 비상장사는 법인명 매칭 + 최신 modify_date 우선 (중복 구법인 배제)
        key = corp_name.replace(" ", "").upper()
        if key in alias_to_target:
            target = alias_to_target[key]
            if target.get("stock_code"):
                continue  # 상장사는 stock_code로만 매칭
            prev = matched.get(target["name"])
            if prev is None or modify_date >= prev.get("modify_date", ""):
                matched[target["name"]] = {
                    **target,
                    "corp_code": corp_code,
                    "dart_name": corp_name,
                    "stock_code": stock_code,
                    "modify_date": modify_date,
                }
    return matched


def _download_corp_code_xml(api_key: str, cache_path: Path) -> bytes:
    url = f"{DART_BASE}/corpCode.xml"
    res = requests.get(url, params={"crtfc_key": api_key}, timeout=40)
    res.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(res.content)) as zf:
        xml_bytes = zf.read("CORPCODE.xml")
    cache_path.write_bytes(xml_bytes)
    return xml_bytes


def fetch_dart_disclosures(api_key: str, corp_code: str, days: int = 120) -> list[dict[str, Any]]:
    """단일판매·공급계약체결(수시) 및 분기/반기/사업보고서(정기) 공시 목록 조회"""
    end_dt = datetime.today()
    start_dt = end_dt - timedelta(days=days)
    params = {
        "crtfc_key": api_key,
        "corp_code": corp_code,
        "bgn_de": start_dt.strftime("%Y%m%d"),
        "end_de": end_dt.strftime("%Y%m%d"),
        "page_count": 100,
    }
    res = requests.get(f"{DART_BASE}/list.json", params=params, timeout=25)
    res.raise_for_status()
    data = res.json()
    if data.get("status") != "000":
        return []

    results = []
    for row in data.get("list", []):
        nm = row.get("report_nm", "")
        if any(k in nm for k in ["단일판매", "분기보고서", "반기보고서", "사업보고서"]):
            results.append(row)
    return results


def download_dart_document_text(api_key: str, rcept_no: str) -> str:
    """Open DART document.xml ZIP에서 본문 XML/HTML 텍스트 추출"""
    res = requests.get(
        f"{DART_BASE}/document.xml",
        params={"crtfc_key": api_key, "rcept_no": rcept_no},
        timeout=45,
    )
    res.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(res.content)) as zf:
        names = [n for n in zf.namelist() if n.lower().endswith((".xml", ".html", ".htm"))]
        if not names:
            return ""
        # 가장 큰 파일이 보통 본문
        main_file = max(names, key=lambda n: zf.getinfo(n).file_size)
        raw = zf.read(main_file)
        for enc in ("utf-8", "euc-kr", "cp949"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="ignore")


def parse_single_contract_disclosure(
    company_info: dict[str, Any],
    disclosure: dict[str, Any],
    doc_text: str,
) -> PlantProject | None:
    """단일판매·공급계약체결 공시 원문에서 프로젝트 정보 추출"""
    soup = BeautifulSoup(doc_text, "lxml")
    full_text = soup.get_text(" ", strip=True)

    # 표에서 key-value 추출
    kv: dict[str, str] = {}
    for tr in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
        if len(cells) >= 2:
            kv[cells[0]] = cells[-1]

    def find_field(keywords: list[str]) -> str:
        for k, v in kv.items():
            if any(kw in k for kw in keywords) and v and v != "-":
                return v
        return ""

    project_name = find_field(["계약명", "체결내용", "공사명", "구분"]) or disclosure.get("report_nm", "")
    if not is_plant_related(project_name + " " + full_text[:1500]):
        return None

    client = find_field(["계약상대방", "발주처", "거래상대방"]) or "확인 필요"
    is_conf = any(w in (client + full_text) for w in ["유보", "비밀유지", "비공개"])
    if is_conf and ("유보" in client or client == "확인 필요"):
        client = "발주처 유보 (NDA)"

    amount_raw = find_field(["계약금액", "확정계약금액"])
    amount_krw = parse_krw_amount(amount_raw, unit_multiplier=1)
    # 단위가 백만원/억원인 표 보정
    if 0 < amount_krw < 10_000_000 and "백만원" in full_text[:2000]:
        amount_krw *= 1_000_000

    start_date = normalize_date(find_field(["시작일", "계약기간 시작"]), default=normalize_date(disclosure.get("rcept_dt", "")))
    end_date = normalize_date(find_field(["종료일", "계약기간 종료"]), default="")
    if not end_date:
        # '2026-12-01 ~ 2029-11-30' 패턴
        period = find_field(["계약기간"])
        dates = re.findall(r"20\d{2}\D{1,2}\d{1,2}\D{1,2}\d{1,2}", period)
        if len(dates) >= 2:
            start_date = normalize_date(dates[0], start_date)
            end_date = normalize_date(dates[1], "")

    if not end_date:
        end_date = (datetime.today() + timedelta(days=365 * 3)).strftime("%Y-%m-%d")

    rcept_no = disclosure.get("rcept_no", "")
    rcept_dt = normalize_date(disclosure.get("rcept_dt", ""), datetime.today().strftime("%Y-%m-%d"))
    country, is_overseas = detect_country(project_name + " " + find_field(["판매ㆍ공급지역", "공급지역", "지역"]))

    recent = False
    try:
        recent = (datetime.today() - datetime.strptime(rcept_dt, "%Y-%m-%d")).days <= 30
    except ValueError:
        pass

    return PlantProject(
        id=make_project_id(company_info["name"], project_name, rcept_no),
        company=company_info["name"],
        is_listed=company_info["is_listed"],
        project_name=project_name[:120],
        client=client[:80],
        country=country,
        is_overseas=is_overseas,
        sector=classify_sector(project_name),
        contract_amount_krw=amount_krw,
        backlog_krw=amount_krw,
        start_date=start_date or rcept_dt,
        end_date=end_date,
        progress_pct=0.0,
        status="신규수주" if recent else "진행중",
        is_confidential=is_conf,
        source_type="DART_수시",
        source_url=f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}",
        as_of_date=rcept_dt,
        is_recent_30d=recent,
        summary=disclosure.get("report_nm", ""),
    )


NON_PLANT_EXCLUDE = [
    # 주택·아파트 브랜드
    "아파트", "재건축", "재개발", "주상복합", "오피스텔", "공동주택", "주택",
    "자이", "힐스테이트", "디에이치", "푸르지오", "래미안", "E편한세상", "아크로",
    "롯데캐슬", "르엘", "더샵", "드파인", "SK뷰", "포레나", "센트레빌", "아이파크", "위브",
    # 도시개발·건축·상업시설
    "도시환경정비", "정비사업", "역세권", "개발사업", "업무시설", "복합용지", "복합개발",
    "복합시설", "지식산업센터", "물류센터", "리모델링", "근린생활", "상가", "오피스",
    "공원", "특례사업", "버스터미널", "서남부터미널", "평촌 터미널",
    "호텔", "쇼핑", "백화점", "롯데월드", "마트", "학교", "병원", "청사", "관사", "사옥",
    "GBC", "글로벌비즈니스", "파크사이드", "더그리드", "블록", "단지조성", "택지", "도시개발",
    # 토목·철도·도로·항만
    "고속도로", "철도", "지하철", "복선전철", "전철", "노반", "교량", "터널", "도로",
    "항만", "부두", "공항", "활주로", "하수관로",
    "RAIL", "METRO", "SUBWAY", "HIGHWAY", "ROAD", "BRIDGE", "TUNNEL", "LINK PROJECT",
]

PLANT_CATEGORY_KEYWORDS = ["플랜트", "화공", "에너지", "하이테크", "산업설비", "EPC", "바이오"]

BARE_CATEGORY_NAMES = {
    "플랜트", "플랜트부문", "플랜트사업", "해외플랜트", "국내플랜트",
    "화공", "에너지", "환경", "건축", "토목", "주택", "인프라",
    "해외", "국내", "개발", "도급", "자체", "민간", "공공", "관급", "기타",
    "플랜트건설등",
}

SUMMARY_ROW_WORDS = {"합계", "소계", "계", "총계", "기타", "합계금액", "total", "subtotal"}

PROJECT_GROUP_RULES: list[tuple[str, list[str]]] = [
    ("울산 샤힌 프로젝트", ["샤힌", "SHAHEEN"]),
    ("사우디 파드힐리 가스 증설", ["파드힐리", "FADHILI"]),
    ("사우디 자푸라 가스처리 2단계", ["자푸라", "JAFURAH"]),
]


def detect_project_group(text: str) -> str:
    upper = text.upper()
    for group_name, kws in PROJECT_GROUP_RULES:
        if any(k.upper() in upper for k in kws):
            return group_name
    return ""


def is_excluded_non_plant(text: str) -> bool:
    upper = text.upper()
    # 명시적 플랜트/발전/화공/LNG 프로젝트가 아닌 이상 제외 키워드 엄격 적용
    if any(k in upper for k in ["플랜트", "LNG", "석유화학", "스팀크래커", "샤힌", "SHAHEEN", "발전소", "원전", "소각로"]):
        return False
    return any(w.upper() in upper for w in NON_PLANT_EXCLUDE)


def is_entity_only_name(raw_name: str) -> bool:
    """매출처·발주처 표에서 회사명/지자체명만 잘못 들어온 행 판별"""
    s = raw_name.strip()
    # 프로젝트/설비 키워드가 있으면 실제 공사명으로 인정
    if any(k in s for k in ["공사", "프로젝트", "사업", "시설", "플랜트", "설비", "발전", "공장", "캠퍼스", "패키지", "PKG", "단계", "처리", "정비", "증설", "현대화", "신축", "건설", "터미널", "라인", "LINE", "Train"]):
        # 단, '한국전력공사'/'한국가스공사' 같은 공기업 사명 자체는 제외
        if s in {"한국전력공사", "한국가스공사", "한국수자원공사", "한국토지주택공사", "한국도로공사"}:
            return True
        return False
    if re.search(r"(?:\(주\)|주식회사|㈜)\s*$", s) or s.startswith("(주)") or s.startswith("㈜"):
        return True
    if re.fullmatch(r"[가-힣]{2,6}(?:시|군|구|청)", s):
        return True
    if s in {"광양그린에너지", "내포그린에너지"}:
        return True
    return False


def detect_table_unit_multiplier(table: Any) -> int:
    """테이블 상단 문맥과 헤더에서 금액 단위(억원/백만원/천원/원) 자동 판별"""
    context_parts: list[str] = []
    # 이전 형제 요소 최대 5개 탐색
    sib = table.previous_sibling
    steps = 0
    while sib is not None and steps < 8:
        txt = sib.get_text(" ", strip=True) if hasattr(sib, "get_text") else str(sib).strip()
        if txt:
            context_parts.append(txt[:200])
            steps += 1
        sib = sib.previous_sibling
    # 테이블 자체 앞부분 텍스트도 포함
    context_parts.append(table.get_text(" ", strip=True)[:300])
    ctx = " ".join(context_parts).replace(" ", "")

    if "단위:억원" in ctx or "(억원)" in ctx or "단위:억" in ctx:
        return 100_000_000
    if "단위:백만원" in ctx or "(백만원)" in ctx or "단위:백만" in ctx:
        return 1_000_000
    if "단위:천원" in ctx or "(천원)" in ctx:
        return 1_000
    if "백만원" in ctx[:400]:
        return 1_000_000
    if "억원" in ctx[:400]:
        return 100_000_000
    if "천원" in ctx[:400]:
        return 1_000
    return 1


def expand_html_table(table: Any) -> list[list[str]]:
    """rowspan/colspan이 섞인 DART HTML 테이블을 2차원 문자열 격자로 전개"""
    rows = table.find_all("tr")
    grid: list[list[str]] = []
    spans: dict[tuple[int, int], str] = {}

    for r_idx, tr in enumerate(rows):
        row_cells: list[str] = []
        c_idx = 0
        for cell in tr.find_all(["th", "td"]):
            while (r_idx, c_idx) in spans:
                row_cells.append(spans.pop((r_idx, c_idx)))
                c_idx += 1

            text = re.sub(r"\s+", " ", cell.get_text(" ", strip=True))
            try:
                rs = max(1, min(int(cell.get("rowspan") or 1), 50))
            except ValueError:
                rs = 1
            try:
                cs = max(1, min(int(cell.get("colspan") or 1), 30))
            except ValueError:
                cs = 1

            for dc in range(cs):
                row_cells.append(text)
                for dr in range(1, rs):
                    spans[(r_idx + dr, c_idx + dc)] = text
            c_idx += cs

        while (r_idx, c_idx) in spans:
            row_cells.append(spans.pop((r_idx, c_idx)))
            c_idx += 1

        if any(cell.strip() for cell in row_cells):
            grid.append(row_cells)

    if not grid:
        return []
    max_cols = max(len(r) for r in grid)
    return [r + [""] * (max_cols - len(r)) for r in grid]


def get_table_preceding_context(table: Any) -> str:
    """테이블 바로 위 문맥(소제목·부문명·금액 단위 등) 추출"""
    parts: list[str] = []
    sib = table.previous_sibling
    steps = 0
    while sib is not None and steps < 10:
        txt = sib.get_text(" ", strip=True) if hasattr(sib, "get_text") else str(sib).strip()
        if txt:
            parts.append(txt[:250])
            steps += 1
        sib = sib.previous_sibling
    parts.reverse()
    return " ".join(parts)


def parse_periodic_backlog_tables(
    company_info: dict[str, Any],
    doc_text: str,
    rcept_no: str,
    as_of_date: str,
) -> list[PlantProject]:
    """
    AI API 없이 순수 Python(BeautifulSoup)으로 DART 정기보고서 '수주상황' 표 파싱.
    - 10개사별 상이한 컬럼명·rowspan/colspan·금액 단위(백만원/억원/천원) 자동 처리
    - 테이블 상단 소제목(플랜트/화공/에너지 등) 문맥 상속 + 주택/토목/합계 행 제외
    """
    soup = BeautifulSoup(doc_text, "lxml")
    extracted: list[PlantProject] = []
    candidate_headers_log: list[str] = []

    for table in soup.find_all("table"):
        preview = table.get_text(" ", strip=True)
        norm_preview = preview.replace(" ", "")
        # 수주상황 / 수주잔고 / 계약잔액 표 후보 판별 (폭넓게)
        has_backlog_kw = any(k in norm_preview for k in ["수주잔고", "수주잔액", "계약잔액", "잔여금액", "기납품액", "수주총액", "기성액"])
        has_project_kw = any(k in norm_preview for k in ["품목", "공사명", "프로젝트", "계약", "현장", "사업명", "주요공사", "발주처", "구분"])
        if not (has_backlog_kw and has_project_kw):
            continue

        preceding_ctx = get_table_preceding_context(table)
        unit_mult = detect_table_unit_multiplier(table)
        grid = expand_html_table(table)
        if len(grid) < 2:
            continue

        # 상단 1~3행을 헤더로 판별해 열 이름 합치기
        header_end = 1
        for i in range(min(3, len(grid))):
            row_joined = " ".join(grid[i]).replace(" ", "")
            if any(k in row_joined for k in ["수주잔고", "수주잔액", "계약잔액", "수주총액", "계약금액", "도급액", "품목", "공사명", "납기", "금액", "수량", "발주처"]):
                header_end = i + 1

        col_count = len(grid[0])
        headers = [
            " ".join(dict.fromkeys(grid[r][c] for r in range(header_end) if grid[r][c])).strip()
            for c in range(col_count)
        ]
        candidate_headers_log.append(" | ".join(headers[:8]))

        def find_col(include: list[str], exclude: list[str] | None = None) -> int | None:
            ex = exclude or []
            for idx, h in enumerate(headers):
                norm = h.replace(" ", "")
                if any(k in norm for k in include) and not any(e in norm for e in ex):
                    return idx
            return None

        col_cat = find_col(["구분", "부문", "사업부", "공종", "지역", "분류"])
        col_name = find_col(["공사명", "도급공사", "프로젝트", "사업명", "현장명", "사업장", "계약명", "품목", "주요공사", "내용"], exclude=["수량", "금액", "잔고", "잔액"])
        if col_name is None:
            col_name = col_cat
        col_client = find_col(["발주처", "거래처", "고객", "계약상대", "수요처"])
        col_contract = find_col(["수주총액", "총계약", "계약금액", "도급금액", "도급액", "수주금액", "수주액", "계약액", "당초계약", "변경계약"], exclude=["수량", "잔고", "잔액", "기납품", "기성"])
        col_backlog = find_col(["수주잔고", "수주잔액", "계약잔액", "잔여금액", "잔고금액", "잔고", "잔액"], exclude=["수량"])
        col_start = find_col(["수주일", "착공", "계약일", "시작"])
        col_end = find_col(["납기", "준공", "종료", "완료"])
        col_period = find_col(["계약기간", "공사기간", "사업기간", "기간"])
        col_progress = find_col(["진행률", "공정률", "진척"])

        if col_name is None or (col_contract is None and col_backlog is None):
            continue

        for row in grid[header_end:]:
            raw_name = row[col_name].strip() if col_name < len(row) else ""
            raw_cat = row[col_cat].strip() if (col_cat is not None and col_cat < len(row) and col_cat != col_name) else ""
            norm_name = raw_name.replace(" ", "").lower()

            if not raw_name or len(raw_name) < 2:
                continue
            if norm_name in SUMMARY_ROW_WORDS or raw_cat.replace(" ", "").lower() in SUMMARY_ROW_WORDS:
                continue
            if any(raw_name.startswith(w) for w in ["합계", "소계", "총계", "기타(", "기타 ", "계("]):
                continue
            # 단순 부문명/지역명 합계 행 제외
            if norm_name in BARE_CATEGORY_NAMES:
                continue
            # 발주처/매출처 사명만 들어온 비수주 표 행 제외
            if is_entity_only_name(raw_name):
                continue

            combined_text = f"{raw_cat} {raw_name}".strip()
            if is_excluded_non_plant(combined_text):
                continue
            # 엄격한 행 단위 2단 필터:
            # 1) 행의 부문열(raw_cat) 자체가 주택/건축/토목이 아니면서 플랜트/화공/에너지/하이테크/바이오인 경우
            # 2) 또는 공사명(raw_name) 자체에 명확한 플랜트 공종 키워드가 있는 경우
            cat_is_plant = (
                any(k in raw_cat for k in PLANT_CATEGORY_KEYWORDS)
                and not any(bad in raw_cat for bad in ["주택", "건축", "토목", "개발", "인프라"])
            )
            if not (cat_is_plant or is_plant_related(raw_name)):
                continue

            contract_krw = parse_krw_amount(row[col_contract], unit_mult) if col_contract is not None else 0
            backlog_krw = parse_krw_amount(row[col_backlog], unit_mult) if col_backlog is not None else 0
            if contract_krw <= 0 and backlog_krw > 0:
                contract_krw = backlog_krw
            # 최소 10억원 이상 주요 플랜트만 반영
            if max(contract_krw, backlog_krw) < 1_000_000_000:
                continue
            # 비정상 과대치(100조원 초과) 방어
            if contract_krw > 100_000_000_000_000 or backlog_krw > 100_000_000_000_000:
                continue

            # 기간 추출
            start_dt = normalize_date(row[col_start], "") if col_start is not None else ""
            end_dt = normalize_date(row[col_end], "") if col_end is not None else ""
            if col_period is not None and (not start_dt or not end_dt):
                dates = re.findall(r"20\d{2}\D{0,2}\d{1,2}(?:\D{0,2}\d{1,2})?", row[col_period])
                if len(dates) >= 2:
                    start_dt = start_dt or normalize_date(dates[0], "")
                    end_dt = end_dt or normalize_date(dates[1], "")
            if not start_dt:
                start_dt = as_of_date
            if not end_dt:
                end_dt = (datetime.today() + timedelta(days=365 * 2)).strftime("%Y-%m-%d")

            # 진행률
            progress = 0.0
            if col_progress is not None and row[col_progress]:
                m_pct = re.search(r"(\d+(?:\.\d+)?)", row[col_progress])
                if m_pct:
                    progress = max(0.0, min(100.0, float(m_pct.group(1))))
            elif contract_krw > 0 and backlog_krw >= 0:
                progress = round(max(0.0, min(100.0, (1.0 - backlog_krw / contract_krw) * 100.0)), 1)

            client = row[col_client].strip() if (col_client is not None and row[col_client].strip()) else "DART 정기보고서 참조"
            is_conf = any(w in (client + raw_name) for w in ["유보", "비공개", "비밀유지"])
            if is_conf and "유보" in client:
                client = "발주처 유보 (NDA)"

            country, is_overseas = detect_country(combined_text)
            if not is_overseas and ("해외" in raw_cat or "해외" in preceding_ctx[-120:]):
                country, is_overseas = "해외(정기보고서)", True

            extracted.append(
                PlantProject(
                    id=make_project_id(company_info["name"], raw_name, rcept_no),
                    company=company_info["name"],
                    is_listed=company_info["is_listed"],
                    project_name=raw_name[:120],
                    client=client[:80],
                    country=country,
                    is_overseas=is_overseas,
                    sector=classify_sector(combined_text),
                    contract_amount_krw=contract_krw,
                    backlog_krw=backlog_krw,
                    start_date=start_dt,
                    end_date=end_dt,
                    progress_pct=progress,
                    status="진행중",
                    is_confidential=is_conf,
                    source_type="DART_정기",
                    source_url=f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}",
                    as_of_date=as_of_date,
                    is_recent_30d=False,
                    project_group=detect_project_group(raw_name),
                    summary=f"DART 정기보고서 수주상황 자동 추출 (부문: {raw_cat or '플랜트'})",
                )
            )

    if not extracted and candidate_headers_log:
        print(f"        [DIAG] 후보 테이블 헤더 샘플: {candidate_headers_log[0][:140]}")
    return extracted


# ---------------------------------------------------------------------------
# 2. 비상장사 보완용 Google News RSS 수집기
# ---------------------------------------------------------------------------

RSS_NOISE_PATTERNS = [
    "[굿모닝", "[건설 라운지", "[건설업계", "[건설·분양오늘", "건설업계 소식",
    "돌파구는", "중심으로 개편", "실적", "영업익", "주가", "분양", "재건축", "재개발", "아파트", "인력",
    "완전자회사", "자회사 편입", "중복상장", "주주환원", "이익률", "키워드-", "유라시아 터널",
]


def is_noisy_rss_title(title: str) -> bool:
    return any(p in title for p in RSS_NOISE_PATTERNS)


def fetch_plant_news_rss(company_info: dict[str, Any], limit: int = 5) -> list[PlantProject]:
    """Google News RSS에서 건설사별 플랜트 수주 기사 수집 (단신·모음 기사 제외)"""
    if feedparser is None:
        print("[WARN] feedparser 패키지가 설치되어 있지 않습니다.", file=sys.stderr)
        return []

    comp = company_info["name"]
    query = urllib.parse.quote(f'"{comp}" (플랜트 OR EPC OR 발전소 OR 화공 OR 수처리 OR LNG OR 바이오) (수주 OR 계약 OR 착공)')
    rss_url = f"https://news.google.com/rss/search?q={query}&hl=ko&gl=KR&ceid=KR:ko"
    feed = feedparser.parse(rss_url)

    projects: list[PlantProject] = []
    today = datetime.today()
    for entry in feed.entries[:limit * 2]:
        title = (entry.get("title") or "").strip()
        link = entry.get("link") or "https://news.google.com"
        if not title or is_noisy_rss_title(title) or not is_plant_related(title):
            continue

        amount = parse_krw_amount_explicit(title)
        # 금액이 아예 없고 단순 동향 기사면 스킵 (단, '수주'/'계약'/'착공'/'EPC 수행' 명시는 유지)
        if amount < 1_000_000_000 and not any(k in title for k in ["수주", "본계약", "착공", "EPC 수행"]):
            continue

        country, is_overseas = detect_country(title)
        pub_dt = today
        if entry.get("published_parsed"):
            pub_dt = datetime(*entry.published_parsed[:6])
        pub_str = pub_dt.strftime("%Y-%m-%d")
        is_recent = (today - pub_dt).days <= 30

        projects.append(
            PlantProject(
                id=make_project_id(comp, title, pub_str),
                company=comp,
                is_listed=company_info["is_listed"],
                project_name=title[:120],
                client="기사 원문 확인",
                country=country,
                is_overseas=is_overseas,
                sector=classify_sector(title),
                contract_amount_krw=amount,
                backlog_krw=amount,
                start_date=pub_str,
                end_date=(pub_dt + timedelta(days=365 * 3)).strftime("%Y-%m-%d"),
                progress_pct=0.0,
                status="신규수주" if is_recent else "진행중",
                is_confidential=False,
                source_type="뉴스/RSS",
                source_url=link,
                as_of_date=pub_str,
                is_recent_30d=is_recent,
                summary="Google News RSS 자동 수집 (언론 추정치 · 세부 금액/기간은 원문 기사 확인 필요)",
            )
        )
        if len(projects) >= limit:
            break
    return projects


# ---------------------------------------------------------------------------
# 3. 메인 실행 파이프라인
# ---------------------------------------------------------------------------

def deduplicate(projects: list[PlantProject]) -> list[PlantProject]:
    seen: dict[str, PlantProject] = {}
    for p in projects:
        key = f"{p.company}|{re.sub(r'\\s+', '', p.project_name)[:35]}"
        # DART_정기 > DART_수시 > 뉴스/RSS 우선순위
        rank = {"DART_정기": 3, "DART_수시": 2, "뉴스/RSS": 1}
        if key not in seen or rank.get(p.source_type, 0) > rank.get(seen[key].source_type, 0):
            seen[key] = p
    return list(seen.values())


def load_seed_projects(seed_path: Path) -> list[PlantProject]:
    if not seed_path.exists():
        return []
    try:
        raw = json.loads(seed_path.read_text(encoding="utf-8"))
        items = raw if isinstance(raw, list) else raw.get("projects", [])
        valid_fields = set(PlantProject.__dataclass_fields__.keys())
        out: list[PlantProject] = []
        for item in items:
            if not (isinstance(item, dict) and item.get("company") and item.get("project_name")):
                continue
            name = str(item.get("project_name", "")).strip()
            src = str(item.get("source_type", ""))
            # 기존 시드에 남아있던 잡음·비플랜트(주택/건축/토목) 행 자동 정화
            if name.replace(" ", "").lower() in BARE_CATEGORY_NAMES:
                continue
            if is_entity_only_name(name) or is_excluded_non_plant(name):
                continue
            if not is_plant_related(name):
                continue
            if src == "뉴스/RSS" and is_noisy_rss_title(name):
                continue
            filtered = {k: v for k, v in item.items() if k in valid_fields}
            out.append(PlantProject(**filtered))
        return out
    except Exception as exc:
        print(f"[WARN] 기존 시드 파일 로드 실패 ({seed_path}): {exc}", file=sys.stderr)
        return []


def extract_backlog_tables_compact(doc_text: str) -> str:
    """정기보고서에서 수주상황 관련 표만 컴팩트한 파이프 텍스트로 변환 (토큰 절약)"""
    soup = BeautifulSoup(doc_text, "lxml")
    chunks: list[str] = []
    for table in soup.find_all("table"):
        preview = table.get_text(" ", strip=True).replace(" ", "")
        has_backlog = any(k in preview for k in ["수주잔고", "수주잔액", "계약잔액", "잔여금액", "기납품액", "수주총액", "기성액"])
        has_proj = any(k in preview for k in ["품목", "공사명", "프로젝트", "계약", "현장", "사업명", "주요공사", "발주처", "구분"])
        if not (has_backlog and has_proj):
            continue
        ctx = get_table_preceding_context(table)[-200:]
        unit = detect_table_unit_multiplier(table)
        unit_label = {100_000_000: "억원", 1_000_000: "백만원", 1_000: "천원", 1: "원"}.get(unit, "원")
        grid = expand_html_table(table)
        if len(grid) < 2:
            continue
        lines = [f"### 표 문맥: {ctx} (추정 단위: {unit_label})"]
        for row in grid[:180]:
            lines.append(" | ".join(c[:60] for c in row[:12]))
        chunks.append("\n".join(lines))
    return "\n\n".join(chunks)[:55000]


def parse_periodic_with_gemini(
    api_key: str,
    company_info: dict[str, Any],
    doc_text: str,
    rcept_no: str,
    as_of_date: str,
) -> list[PlantProject]:
    """
    Gemini Helium(Interactions API)으로 DART 정기보고서 '수주상황' 표에서
    순수 플랜트/EPC 프로젝트만 정확하게 정형화 추출 (주택/건축/토목/중복 완벽 제거).
    """
    compact_tables = extract_backlog_tables_compact(doc_text)
    if not compact_tables.strip():
        return []

    from google import genai
    from pydantic import BaseModel, Field

    class ExtractedItem(BaseModel):
        project_name: str = Field(description="정제된 프로젝트/공사명 (중복 없이 고유 명칭)")
        client: str = Field(description="발주처명 (비공개/유보면 '발주처 유보 (NDA)', 표에 없으면 'DART 정기보고서 참조')")
        country: str = Field(description="국가명 (국내면 '대한민국')")
        is_overseas: bool = Field(description="해외 프로젝트 여부")
        sector: str = Field(description="5개 중 하나: '화공/정유' | '가스/LNG' | '발전/에너지' | '환경/수처리' | '산업/반도체·배터리'")
        contract_amount_krw: int = Field(description="계약금액(원 단위 정수 — 표의 백만원/억원/천원 단위를 반드시 원으로 환산)")
        backlog_krw: int = Field(description="수주잔고(원 단위 정수)")
        start_date: str = Field(description="착공/수주일 YYYY-MM-DD (월만 있으면 -01)")
        end_date: str = Field(description="준공예정일/납기 YYYY-MM-DD (월만 있으면 -28)")
        progress_pct: float = Field(description="진행률 0~100 (표에 없으면 (1 - 수주잔고/계약금액)*100 계산)")
        is_confidential: bool = Field(description="발주처·금액 NDA 유보 여부")
        project_group: str = Field(description="공동 컨소시엄 대표명 (울산 샤힌이면 '울산 샤힌 프로젝트', 파드힐리면 '사우디 파드힐리 가스 증설', 자푸라면 '사우디 자푸라 가스처리 2단계', 해당 없으면 '')")
        summary: str = Field(description="프로젝트 핵심 공종·역할 한 줄 요약")

    class ExtractedList(BaseModel):
        projects: list[ExtractedItem]

    prompt = f"""당신은 국내 대형 건설사 EPC 플랜트 전문 애널리스트입니다.
아래는 **{company_info['name']}**의 Open DART 정기보고서({as_of_date})에서 추출한 `수주상황` 표입니다.

[엄격한 필터링 규칙]
1. **포함 대상 (플랜트/EPC만)**:
   - 화공/정유(석유화학, 스팀크래커, 샤힌, 비료, 암모니아, 메탄올, SAF)
   - 가스/LNG(가스처리, 파드힐리, 자푸라, LNG 액화/터미널, 황회수)
   - 발전/에너지(복합화력, 열병합, 원전, 태양광, 풍력, 연료전지, 바이오매스)
   - 환경/수처리(해수담수화, 하수·폐수처리, 초순수, 소각로, 자원회수)
   - 산업/첨단플랜트(반도체 Fab/클린룸, 이차전지/배터리, 바이오/제약 공장·캠퍼스, 제철소, 데이터센터)
2. **절대 제외 대상**:
   - 아파트·주택·재건축·재개발·주상복합·오피스텔(자이, 힐스테이트, 디에이치, 푸르지오, 래미안, 롯데캐슬, 더샵 등)
   - 일반 건축·업무시설·상업개발·역세권 개발·공원·호텔·병원·학교·GBC·물류센터
   - 토목·도로·철도·복선전철·지하철·교량·터널·항만·공항·하수관로·버스터미널
   - 합계/소계/기타 행, 발주처·매출처 사명만 적힌 비수주 표 행
3. **정제 규칙**:
   - 동일 프로젝트가 표에 중복 기재된 경우 가장 상세한 1건으로 병합하세요.
   - 표의 금액 단위(백만원/억원/천원)를 반드시 확인해 **원(KRW) 단위 정수**로 정확히 환산하세요. (예: 백만원 단위에서 1,500,000 -> 1500000000000)
   - 계약금액이 100억원(10,000,000,000원) 미만인 소규모 유지보수/운영 건은 제외하고 주요 플랜트만 추출하세요.

[DART 정기보고서 수주상황 표]
{compact_tables}
"""

    client = genai.Client(api_key=api_key)
    interaction = client.interactions.create(
        model="gemini-helium",
        input=prompt,
        response_format={
            "type": "text",
            "mime_type": "application/json",
            "schema": ExtractedList.model_json_schema(),
        },
        store=False,
    )
    raw_json = json.loads(interaction.output_text or '{"projects": []}')
    items = raw_json.get("projects", []) if isinstance(raw_json, dict) else []

    valid_sectors = {"화공/정유", "가스/LNG", "발전/에너지", "환경/수처리", "산업/반도체·배터리"}
    out: list[PlantProject] = []
    for item in items:
        name = str(item.get("project_name", "")).strip()
        if not name or is_entity_only_name(name) or is_excluded_non_plant(name):
            continue
        contract_krw = int(item.get("contract_amount_krw") or 0)
        backlog_krw = int(item.get("backlog_krw") or 0)
        if max(contract_krw, backlog_krw) < 1_000_000_000 or contract_krw > 100_000_000_000_000:
            continue
        sector = str(item.get("sector") or "")
        if sector not in valid_sectors:
            sector = classify_sector(name)
        start_dt = normalize_date(str(item.get("start_date") or ""), as_of_date)
        end_dt = normalize_date(str(item.get("end_date") or ""), (datetime.today() + timedelta(days=365 * 2)).strftime("%Y-%m-%d"))
        prog = max(0.0, min(100.0, float(item.get("progress_pct") or 0.0)))
        group = str(item.get("project_group") or "") or detect_project_group(name)

        out.append(
            PlantProject(
                id=make_project_id(company_info["name"], name, rcept_no),
                company=company_info["name"],
                is_listed=company_info["is_listed"],
                project_name=name[:120],
                client=str(item.get("client") or "DART 정기보고서 참조")[:80],
                country=str(item.get("country") or "대한민국")[:40],
                is_overseas=bool(item.get("is_overseas", False)),
                sector=sector,
                contract_amount_krw=contract_krw,
                backlog_krw=backlog_krw,
                start_date=start_dt,
                end_date=end_dt,
                progress_pct=round(prog, 1),
                status="진행중",
                is_confidential=bool(item.get("is_confidential", False)),
                source_type="DART_정기",
                source_url=f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}",
                as_of_date=as_of_date,
                is_recent_30d=False,
                project_group=group,
                summary=str(item.get("summary") or "DART 정기보고서 수주상황 정형화 추출"),
            )
        )
    return out


def load_processed_cache(cache_path: Path) -> dict[str, Any]:
    if not cache_path.exists():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_processed_cache(cache_path: Path, cache: dict[str, Any]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="국내 10대 건설사 플랜트 프로젝트 수집기")
    parser.add_argument("--days", type=int, default=120, help="Open DART 공시 조회 기간(일, 기본 120)")
    parser.add_argument("--rss-only", action="store_true", help="DART API 없이 뉴스 RSS만 테스트 수집")
    parser.add_argument("--rss-all", action="store_true", help="비상장 4개사뿐 아니라 10개사 전체 RSS 수집")
    parser.add_argument("--no-periodic", action="store_true", help="정기보고서 수주상황 표 파싱 건너뛰기")
    parser.add_argument("--seed", type=str, default="", help="GEMINI_API_KEY 미설정 시 병합할 시드 파일 경로")
    parser.add_argument("--cache", type=str, default="data/processed_reports.json", help="정기보고서 Gemini 파싱 캐시 파일 경로")
    parser.add_argument("--out", type=str, default="data/projects.json", help="출력 JSON 경로")
    args = parser.parse_args()

    dart_api_key = os.environ.get("DART_API_KEY", "").strip()
    gemini_api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    use_gemini = bool(gemini_api_key)

    cache_path = Path(args.cache)
    processed_cache = load_processed_cache(cache_path)
    valid_fields = set(PlantProject.__dataclass_fields__.keys())

    collected: list[PlantProject] = []
    # Gemini 모드가 아닐 때만 기존 시드 병합 (Gemini 모드에서는 10개사 정기보고서 캐시 + 수시공시 + RSS로 깨끗하게 재구성)
    if args.seed and not use_gemini:
        seed_items = load_seed_projects(Path(args.seed))
        print(f"[0/3] 기존 시드 데이터 {len(seed_items)}건 로드 -> {args.seed}")
        collected.extend(seed_items)
    elif use_gemini:
        print("[0/3] Gemini 초절약 캐시 모드 활성화 (신규 분기보고서 제출 시에만 회사별 1회 호출)")

    # 1) Open DART 수집
    if not args.rss_only:
        if not dart_api_key:
            print("[INFO] DART_API_KEY 환경변수가 없어 Open DART 수집을 건너뜁니다.")
        else:
            print("[1/3] Open DART corpCode.xml 매핑 중...")
            corp_map = get_corp_codes(dart_api_key)
            print(f"      매핑 완료: {len(corp_map)}/10개사 -> {list(corp_map.keys())}")

            print(f"[2/3] 최근 {args.days}일 공시 조회 및 파싱 중...")
            gemini_calls = 0
            for comp_name, info in corp_map.items():
                disclosures = fetch_dart_disclosures(dart_api_key, info["corp_code"], days=args.days)
                print(f"      - {comp_name}: 관련 공시 {len(disclosures)}건")

                # (a) 단일판매·공급계약(수시공시)
                for d in disclosures:
                    nm = d.get("report_nm", "")
                    if "단일판매" in nm:
                        try:
                            doc_text = download_dart_document_text(dart_api_key, d["rcept_no"])
                            proj = parse_single_contract_disclosure(info, d, doc_text)
                            if proj:
                                collected.append(proj)
                        except Exception as exc:
                            print(f"        [WARN] 수시공시 파싱 실패 ({d.get('rcept_no')}): {exc}", file=sys.stderr)

                # (b) 최신 정기보고서 1건의 '수주상황' 표 추출
                if not args.no_periodic:
                    periodic = [
                        d for d in disclosures
                        if any(k in d.get("report_nm", "") for k in ["분기보고서", "반기보고서", "사업보고서"])
                    ]
                    if periodic:
                        latest = periodic[0]
                        rcept_no = latest["rcept_no"]
                        as_of = normalize_date(latest.get("rcept_dt", ""), datetime.today().strftime("%Y-%m-%d"))

                        if use_gemini:
                            cached_entry = processed_cache.get(comp_name)
                            if cached_entry and cached_entry.get("rcept_no") == rcept_no:
                                cached_projects = [
                                    PlantProject(**{k: v for k, v in item.items() if k in valid_fields})
                                    for item in cached_entry.get("projects", [])
                                ]
                                print(f"        [캐시 재사용 · API 0회] {latest.get('report_nm')} ({rcept_no}) -> {len(cached_projects)}건")
                                collected.extend(cached_projects)
                            else:
                                try:
                                    doc_text = download_dart_document_text(dart_api_key, rcept_no)
                                    extracted = parse_periodic_with_gemini(gemini_api_key, info, doc_text, rcept_no, as_of)
                                    gemini_calls += 1
                                    print(f"        [Gemini 정제 완료] {latest.get('report_nm')} ({rcept_no}) -> {len(extracted)}건 추출")
                                    collected.extend(extracted)
                                    processed_cache[comp_name] = {
                                        "rcept_no": rcept_no,
                                        "report_nm": latest.get("report_nm", ""),
                                        "as_of_date": as_of,
                                        "projects": [asdict(p) for p in extracted],
                                    }
                                except Exception as exc:
                                    print(f"        [WARN] Gemini 파싱 실패 ({rcept_no}), 규칙 파서 폴백: {exc}", file=sys.stderr)
                                    try:
                                        doc_text = download_dart_document_text(dart_api_key, rcept_no)
                                        extracted = parse_periodic_backlog_tables(info, doc_text, rcept_no, as_of)
                                        collected.extend(extracted)
                                    except Exception as exc2:
                                        print(f"        [WARN] 규칙 파서 폴백 실패: {exc2}", file=sys.stderr)
                        else:
                            try:
                                doc_text = download_dart_document_text(dart_api_key, rcept_no)
                                extracted = parse_periodic_backlog_tables(info, doc_text, rcept_no, as_of)
                                print(f"        [정기보고서] {latest.get('report_nm')} -> 수주상황 {len(extracted)}건 추출")
                                collected.extend(extracted)
                            except Exception as exc:
                                print(f"        [WARN] 정기보고서 파싱 실패 ({rcept_no}): {exc}", file=sys.stderr)

            if use_gemini:
                save_processed_cache(cache_path, processed_cache)
                print(f"      이번 실행 Gemini 호출 횟수: {gemini_calls}회 (캐시 저장 -> {cache_path})")

    # 2) 뉴스 RSS 보완 수집
    rss_targets = TARGET_COMPANIES if (args.rss_only or args.rss_all) else [c for c in TARGET_COMPANIES if not c["is_listed"]]
    print(f"[3/3] 뉴스 RSS 수집 중 ({len(rss_targets)}개사)...")
    for comp in rss_targets:
        try:
            items = fetch_plant_news_rss(comp, limit=5)
            print(f"      - {comp['name']}: {len(items)}건")
            collected.extend(items)
        except Exception as exc:
            print(f"      [WARN] {comp['name']} RSS 실패: {exc}", file=sys.stderr)

    final_projects = deduplicate(collected)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    kst_now = (datetime.utcnow() + timedelta(hours=9)).strftime("%Y-%m-%d %H:%M KST")
    payload = {
        "updated_at": kst_now,
        "count": len(final_projects),
        "projects": [asdict(p) for p in final_projects],
    }
    out_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n완료! 총 {len(final_projects)}건 저장 ({kst_now}) -> {out_path.resolve()}")


if __name__ == "__main__":
    main()
