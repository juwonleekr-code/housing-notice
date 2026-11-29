# 입주자모집공고 분석 DB

PF 대주 심사 · 시행 P&L 관점의 전국 분양현장 정적 대시보드 (GitHub Pages).

## 구조
```
index.html              전국 인덱스 (시도별 집계 + 필터/정렬 카드)
site.html?id={id}       개별 현장 대시보드 (6개 모듈)
data/index.json         전현장 요약 (인덱스 화면용)
data/sites/{id}.json    현장별 상세 (대시보드용)
```
화면 코드(html)는 고정. **새 현장은 JSON만 추가**하면 됩니다.

## 새 현장 추가법
`incoming/{아무이름}.json` **또는** `data/sites/{id}.json` 업로드 → 끝.
`data/index.json`은 손으로 고치지 않습니다 (GitHub Actions가 자동 재생성).

- JSON 최상위에 `id`(영문 소문자·숫자·하이픈) 필수. 없으면 `incoming/_unprocessed/`로 보류
- 같은 id가 이미 있으면 병합: 새 값 우선, 새 JSON의 null·누락 필드는 기존 값 유지
- 중도금 표기(`중도금무이자`·`유이자` 등) → `무이자` / `이자후불제` / `일반 유이자`로 통일
- 발코니 확장비 → 만원 단위 통일 (`21,450,000원` → `2,145만원`, index의 `balconyPrice84`는 만원 정수)
- 단지명+공고일이 같은 다른 id는 동일 현장으로 보고 index에 1건만 등록
- 실행 후 `data/sites/` 파일 수 ↔ index 등록 수 검증, 불일치 시 Actions 실패(빨간불)

수동 재생성: Actions → *Process Incoming Site JSON* → **Run workflow** (`check_only` 체크 시 검증만).
로컬: `python3 scripts/process_incoming.py` / 검증만 `--check`.

PDF 신규 등록은 [AGENTS.md](AGENTS.md)의 검토·검증 절차와 [스키마](schemas/site.schema.json)를 따릅니다. PDF로 등록된 상세 JSON에는 원문 근거와 층별 분양가가 포함됩니다.

## 대시보드 6개 모듈
1. 입지·건축개요
2. 단지개요·분양가 (총세대수 · 타입별 비중 · 면적가중 평균 평당가)
3. 시행사 P&L (발코니 확장 · 중도금 무이자/유이자)
4. 유상옵션 (사실상필수 / 필수+준필수 / 풀옵션 3단계)
5. 판촉·계약금 (A/B/C/D 등급 · 허수계약 점검)
6. 사업주체 (시공·신탁·시행 · 분양보증)

## 핵심 산정식
- 평당가 = 전 세대 분양가 합산 ÷ 총 공급평수 (면적가중)
- 평형 환산 = 공급면적(㎡) ÷ 3.3058
- 계약금 등급: 10%=A · 5%+5%=B · 정액제=C · 자납+신용대출=D

## 배포 (GitHub Pages)
레포 Settings → Pages → Branch: main / root → Save.
로컬 확인은 `python3 -m http.server` 후 localhost 접속 (파일 직접 열기는 CORS로 차단됨).
