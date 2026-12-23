# 국내 10대 건설사 플랜트 프로젝트 수집기 (`collector.py`)

상장 6개사(삼성E&A, 현대건설, 삼성물산, GS건설, 대우건설, DL이앤씨)와 비상장 4개사(현대엔지니어링, SK에코플랜트, 포스코이앤씨, 롯데건설)의 플랜트 수주·진행 현황을 수집해 대시보드 표준 스키마(`data/projects.json`)로 생성합니다.

## 1. 사전 준비

1. [금융감독원 Open DART](https://opendart.fss.or.kr/)에서 무료 인증키(`DART_API_KEY`) 발급
2. (선택) 정기보고서 `수주상황` 표를 회사별 포맷 차이 없이 자동 정형화하려면 `GEMINI_API_KEY` 준비

## 2. 로컬 실행 방법

```bash
pip install -r requirements.txt

# 1) Open DART 수시공시 + 비상장 4개사 뉴스 RSS 수집
export DART_API_KEY="발급받은_DART_API_KEY"
python collector.py --days 180 --out data/projects.json

# 2) 정기보고서 '수주상황' 표까지 Gemini API로 자동 추출 포함
export GEMINI_API_KEY="발급받은_GEMINI_API_KEY"
python collector.py --days 180 --with-gemini --out data/projects.json

# 3) API 키 없이 뉴스 RSS만 테스트
python collector.py --rss-only --out data/projects.json
```

## 3. 대시보드에 불러오기

생성된 `data/projects.json` 파일을 대시보드 우측 상단의 **JSON 불러오기** 버튼으로 선택하면 KPI·차트·간트 타임라인·상세 테이블이 즉시 실제 수집 데이터로 갱신됩니다.

## 4. GitHub Actions 일간 자동화

저장소 `Settings > Secrets and variables > Actions`에 `DART_API_KEY` (및 선택적으로 `GEMINI_API_KEY`)를 등록하면 `.github/workflows/collect.yml`이 매일 오전 8시 30분(KST)에 `data/projects.json`을 자동 갱신합니다.
