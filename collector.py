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

# 대상 10개사 (DART 등록 법인명 별칭 포함)
TARGET_COMPANIES: list[dict[str, Any]] = [
    {"name": "삼성E&A", "is_listed": True, "aliases": ["삼성E&A", "삼성이앤에이", "삼성엔지니어링"]},
    {"name": "현대건설", "is_listed": True, "aliases": ["현대건설"]},
    {"name": "삼성물산", "is_listed": True, "aliases": ["삼성물산"]},
    {"name": "GS건설", "is_listed": True, "aliases": ["GS건설", "지에스건설"]},
    {"name": "대우건설", "is_listed": True, "aliases": ["대우건설"]},
    {"name": "DL이앤씨", "is_listed": True, "aliases": ["DL이앤씨", "디엘이앤씨"]},
    {"name": "현대엔지니어링", "is_listed": False, "aliases": ["현대엔지니어링"]},
    {"name": "SK에코플랜트", "is_listed": False, "aliases": ["SK에코플랜트", "에스케이에코플랜트"]},
    {"name": "포스코이앤씨", "is_listed": False, "aliases": ["포스코이앤씨", "포스코건설"]},
    {"name": "롯데건설", "is_listed": False, "aliases": ["롯데건설"]},
]

PLANT_KEYWORDS = [
    "플랜트", "EPC", "정유", "석유화학", "NCC", "스팀크래커", "크래커", "샤힌",
    "가스", "LNG", "발전", "복합화력", "열병합", "원전", "원자력", "SMR", "태양광",
    "화공", "비료", "암모니아", "메탄올", "수소", "연료전지", "SOFC",
    "수처리", "담수화", "소각", "자원회수", "환경",
    "반도체", "배터리", "이차전지", "양극재", "리튬", "제철", "데이터센터",
]

SECTOR_RULES: list[tuple[str, list[str]]] = [
    ("가스/LNG", ["LNG", "가스", "파드힐리", "자푸라", "액화", "터미널", "황회수"]),
    ("화공/정유", ["석유화학", "화공", "정유", "스팀크래커", "NCC", "샤힌", "비료", "암모니아", "메탄올", "에틸렌", "폴리머", "아미랄", "SAF"]),
    ("발전/에너지", ["발전", "복합화력", "열병합", "원전", "원자력", "SMR", "태양광", "풍력", "연료전지", "SOFC", "신한울"]),
    ("환경/수처리", ["수처리", "담수화", "폐수", "초순수", "소각", "자원회수", "환경"]),
    ("산업/반도체·배터리", ["반도체", "Fab", "클린룸", "배터리", "이차전지", "양극재", "리튬", "제철", "데이터센터"]),
]

KNOWN_COUNTRIES = [
    "사우디아라비아", "사우디", "UAE", "아랍에미리트", "카타르", "오만", "쿠웨이트", "이라크",
    "미국", "북미", "캐나다", "멕시코", "파나마", "폴란드", "체코", "불가리아",
    "인도네시아", "말레이시아", "베트남", "싱가포르", "인도", "투르크메니스탄", "나이지리아",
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


def parse_krw_amount(raw: str, unit_multiplier: int = 1) -> int:
    """문자열 금액('1조 4,000억원', '1,850,000' 등)을 원(KRW) 단위 정수로 변환"""
    if not raw:
        return 0
    s = raw.replace(",", "").replace(" ", "")
    # '1조4000억' 형태
    m_jo = re.search(r"(\d+(?:\.\d+)?)조", s)
    m_eok = re.search(r"(\d+(?:\.\d+)?)억", s)
    if m_jo or m_eok:
        total = 0.0
        if m_jo:
            total += float(m_jo.group(1)) * 1e12
        if m_eok:
            total += float(m_eok.group(1)) * 1e8
        return int(total)
    # 순수 숫자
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
    alias_to_target: dict[str, dict[str, Any]] = {}
    for comp in TARGET_COMPANIES:
        for alias in comp["aliases"]:
            alias_to_target[alias.replace(" ", "").upper()] = comp

    matched: dict[str, dict[str, Any]] = {}
    for item in root.findall("list"):
        corp_name = (item.findtext("corp_name") or "").strip()
        corp_code = (item.findtext("corp_code") or "").strip()
        stock_code = (item.findtext("stock_code") or "").strip()
        key = corp_name.replace(" ", "").upper()
        if key in alias_to_target:
            target = alias_to_target[key]
            # 동일 이름 비상장/상장 중복 시 상장(stock_code 존재) 우선
            prev = matched.get(target["name"])
            if prev is None or (target["is_listed"] and stock_code and not prev.get("stock_code")):
                matched[target["name"]] = {
                    **target,
                    "corp_code": corp_code,
                    "dart_name": corp_name,
                    "stock_code": stock_code,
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


def extract_backlog_tables_html(doc_text: str) -> list[str]:
    """정기보고서 XML/HTML에서 '수주상황' 관련 테이블 HTML 조각만 추출"""
    soup = BeautifulSoup(doc_text, "lxml")
    tables: list[str] = []
    for table in soup.find_all("table"):
        text = table.get_text(" ", strip=True)
        if all(k in text for k in ["수주잔고"]) and any(k in text for k in ["품목", "공사명", "프로젝트", "계약", "수주총액"]):
            tables.append(str(table))
    return tables[:5]


def normalize_tables_with_gemini(
    company_info: dict[str, Any],
    tables_html: list[str],
    rcept_no: str,
    as_of_date: str,
) -> list[PlantProject]:
    """(선택) Gemini API로 회사별 제각각인 '수주상황' 표를 표준 스키마 JSON으로 정형화"""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key or not tables_html:
        return []

    try:
        from google import genai
        from google.genai import types
    except ImportError:
        print("[WARN] google-genai 패키지가 없어 Gemini 정규화를 건너뜁니다.", file=sys.stderr)
        return []

    client = genai.Client(api_key=api_key)
    prompt = f"""
다음은 {company_info['name']}의 DART 정기보고서 '수주상황' 테이블 HTML입니다.
이 중 **플랜트/EPC/화공/가스/발전/수처리/반도체·배터리 산업플랜트**에 해당하는 프로젝트 행만 추출해 JSON 배열로 반환하세요.
주택·아파트·일반 토목/도로는 제외하세요.

반환 JSON 배열의 각 객체 스키마:
- project_name (string)
- client (string, 비공개/유보면 "발주처 유보 (NDA)")
- country (string, 국내면 "대한민국")
- is_overseas (boolean)
- sector ("화공/정유" | "가스/LNG" | "발전/에너지" | "환경/수처리" | "산업/반도체·배터리")
- contract_amount_krw (integer, 원 단위 — 표의 단위(백만원/억원 등)를 반드시 환산)
- backlog_krw (integer, 원 단위)
- start_date (YYYY-MM-DD)
- end_date (YYYY-MM-DD)
- progress_pct (number, 0~100)
- is_confidential (boolean)
- summary (string, 한 줄 요약)

HTML 테이블:
{"".join(tables_html)[:45000]}
"""
    resp = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    parsed = json.loads(resp.text or "[]")
    out: list[PlantProject] = []
    for item in parsed if isinstance(parsed, list) else []:
        name = str(item.get("project_name", "")).strip()
        if not name:
            continue
        out.append(
            PlantProject(
                id=make_project_id(company_info["name"], name, rcept_no),
                company=company_info["name"],
                is_listed=company_info["is_listed"],
                project_name=name,
                client=str(item.get("client") or "확인 필요"),
                country=str(item.get("country") or "대한민국"),
                is_overseas=bool(item.get("is_overseas", False)),
                sector=str(item.get("sector") or classify_sector(name)),
                contract_amount_krw=int(item.get("contract_amount_krw") or 0),
                backlog_krw=int(item.get("backlog_krw") or 0),
                start_date=normalize_date(str(item.get("start_date", "")), as_of_date),
                end_date=normalize_date(str(item.get("end_date", "")), ""),
                progress_pct=float(item.get("progress_pct") or 0.0),
                status="진행중",
                is_confidential=bool(item.get("is_confidential", False)),
                source_type="DART_정기",
                source_url=f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}",
                as_of_date=as_of_date,
                is_recent_30d=False,
                summary=str(item.get("summary") or "DART 정기보고서 수주상황 추출"),
            )
        )
    return out


# ---------------------------------------------------------------------------
# 2. 비상장사 보완용 Google News RSS 수집기
# ---------------------------------------------------------------------------

def fetch_plant_news_rss(company_info: dict[str, Any], limit: int = 5) -> list[PlantProject]:
    """Google News RSS에서 건설사별 플랜트 수주 기사 수집"""
    if feedparser is None:
        print("[WARN] feedparser 패키지가 설치되어 있지 않습니다.", file=sys.stderr)
        return []

    comp = company_info["name"]
    query = urllib.parse.quote(f'"{comp}" (플랜트 OR EPC OR 발전소 OR 화공 OR 수처리 OR LNG) 수주')
    rss_url = f"https://news.google.com/rss/search?q={query}&hl=ko&gl=KR&ceid=KR:ko"
    feed = feedparser.parse(rss_url)

    projects: list[PlantProject] = []
    today = datetime.today()
    for entry in feed.entries[:limit]:
        title = (entry.get("title") or "").strip()
        link = entry.get("link") or "https://news.google.com"
        if not title or not is_plant_related(title):
            continue

        amount = parse_krw_amount(title)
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
                summary="Google News RSS 자동 수집 (세부 금액·기간은 원문 기사 확인 필요)",
            )
        )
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
            if isinstance(item, dict) and item.get("company") and item.get("project_name"):
                filtered = {k: v for k, v in item.items() if k in valid_fields}
                out.append(PlantProject(**filtered))
        return out
    except Exception as exc:
        print(f"[WARN] 기존 시드 파일 로드 실패 ({seed_path}): {exc}", file=sys.stderr)
        return []


def main() -> None:
    parser = argparse.ArgumentParser(description="국내 10대 건설사 플랜트 프로젝트 수집기")
    parser.add_argument("--days", type=int, default=120, help="Open DART 공시 조회 기간(일, 기본 120)")
    parser.add_argument("--rss-only", action="store_true", help="DART API 없이 뉴스 RSS만 테스트 수집")
    parser.add_argument("--rss-all", action="store_true", help="비상장 4개사뿐 아니라 10개사 전체 RSS 수집")
    parser.add_argument("--with-gemini", action="store_true", help="정기보고서 수주상황 표를 Gemini API로 정형화")
    parser.add_argument("--seed", type=str, default="", help="기존 projects.json과 병합할 시드 파일 경로")
    parser.add_argument("--out", type=str, default="data/projects.json", help="출력 JSON 경로")
    args = parser.parse_args()

    collected: list[PlantProject] = []
    if args.seed:
        seed_items = load_seed_projects(Path(args.seed))
        print(f"[0/3] 기존 시드 데이터 {len(seed_items)}건 로드 -> {args.seed}")
        collected.extend(seed_items)

    dart_api_key = os.environ.get("DART_API_KEY", "").strip()

    # 1) Open DART 수집
    if not args.rss_only:
        if not dart_api_key:
            print("[INFO] DART_API_KEY 환경변수가 없어 Open DART 수집을 건너뜁니다. (--rss-only 모드처럼 동작)")
        else:
            print("[1/3] Open DART corpCode.xml 매핑 중...")
            corp_map = get_corp_codes(dart_api_key)
            print(f"      매핑 완료: {len(corp_map)}/10개사 -> {list(corp_map.keys())}")

            print(f"[2/3] 최근 {args.days}일 공시 조회 및 파싱 중...")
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

                # (b) 최신 정기보고서 1건의 '수주상황' 표 추출 (Gemini 옵션 활성화 시)
                if args.with_gemini:
                    periodic = [
                        d for d in disclosures
                        if any(k in d.get("report_nm", "") for k in ["분기보고서", "반기보고서", "사업보고서"])
                    ]
                    if periodic:
                        latest = periodic[0]
                        try:
                            doc_text = download_dart_document_text(dart_api_key, latest["rcept_no"])
                            tables = extract_backlog_tables_html(doc_text)
                            as_of = normalize_date(latest.get("rcept_dt", ""), datetime.today().strftime("%Y-%m-%d"))
                            extracted = normalize_tables_with_gemini(info, tables, latest["rcept_no"], as_of)
                            print(f"        [Gemini] 정기보고서 수주상황 {len(extracted)}건 추출")
                            collected.extend(extracted)
                        except Exception as exc:
                            print(f"        [WARN] 정기보고서 파싱 실패 ({latest.get('rcept_no')}): {exc}", file=sys.stderr)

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
