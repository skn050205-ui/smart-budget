# 💰 Smart Budget — 한국어 개인 가계부

FastAPI + SQLite + 단일 반응형 HTML/JS/CSS.

## 구조
```
smart-budget/
├─ app/
│  ├─ main.py          # API + 정적 파일 서빙
│  ├─ database.py      # SQLite 스키마/연결 (DATABASE_PATH 환경변수 지원)
│  └─ static/index.html
├─ data/               # 로컬 DB (자동 생성, git 제외)
├─ requirements.txt
└─ render.yaml         # Render 배포 설정
```

## 로컬 실행 (Windows PowerShell)
```powershell
cd C:\Users\a\agy-work\smart-budget
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python -m uvicorn app.main:app --reload --port 8000
```
브라우저에서 http://127.0.0.1:8000 접속. API 문서: http://127.0.0.1:8000/docs

## 계산 방식
- 자산 현재 잔액 = 초기 잔액 + 해당 자산의 전체 수입 − 전체 지출 (저장값이 아니라 매번 계산 → 수정/삭제해도 오차 없음)
- 전월 이월금 = 전체 자산 초기 잔액 합 + 해당 월 1일 이전 누적(수입 − 지출)
- 최종 합계 = 전월 이월금 + 당월 수입 − 당월 지출 = **다음 달 이월금과 항상 동일**
- **충전(이체)**: 출금 자산 −, 입금 자산 + / 월 수입·지출 합계에는 미포함

### 현대카드(신용카드) 주기 한도 · 25일 정산 — `app/budget.py`
- **주기**: 매월 15일 ~ 다음 달 14일. 매월 15일마다 800,000원 한도 게이지만 리셋되며 가상 수입으로 잡지 않음. (한도·주기 기준일·결제일은 ⚙ 설정에서 변경)
- **80만 원 이하**: 현대카드 남은 한도 게이지만 차감.
- **80만 원 초과**: 초과분만큼 실시간으로 `현금(카카오뱅크)` **가용 잔액**에서 즉시 선반영 차감.
- **매월 25일 자동 정산**: 직전 주기(전월 15일 ~ 당월 14일) 현대카드 총 사용액만큼 `현금(카카오뱅크)` **실제 잔액**에서 카드 대금으로 자동 정산 (현금 → 현대카드 이체로 취급하므로 총지출 중복 합산 및 초과분 이중 차감 없음).

### 스마트폰 결제 알림 자동 지출 차감 — `app/notify.py`
- **엔드포인트**: `POST /webhook/notification` (JSON: `{"text": "[현대카드] 승인 15,000원 스타벅스"}`)
  - 클라우드 배포 시 `WEBHOOK_TOKEN` 환경변수를 설정하면 `X-Webhook-Token` 헤더 또는 `?token=` 쿼리가 일치할 때만 허용.
- `승인`·`출금`·`결제` 키워드가 있는 지출 알림만 처리하고, `입금`·`취소`·`환불` 알림 및 2분 내 동일 원문 중복 알림은 자동 무시.
- 결제수단(현대카드/카카오뱅크/네이버페이/지역화폐), 금액, 소비처, 카테고리(카페/식비/교통/쇼핑 등)를 자동 추출해 기록. (카카오뱅크 → 네이버페이/지역화폐 출금은 충전 이체로 자동 분류)
- 웹 화면 오른쪽 **알림 자동입력 테스트** 패널에서 문자를 붙여넣어 바로 분석·등록 가능.

## 무료 클라우드 배포 (Render + Supabase PostgreSQL)
`DATABASE_URL` 환경변수가 있으면 Supabase(PostgreSQL)에 연결되고, 없으면 로컬 SQLite(`data/budget.db`)를 사용합니다.

1. **Supabase 무료 DB 생성**: [supabase.com](https://supabase.com) → New Project (Region: Northeast Asia / Seoul 권장) → 상단 **Connect** → **Session pooler** 또는 **Transaction pooler** URI 복사 (`[YOUR-PASSWORD]` 부분을 본인 DB 비밀번호로 치환)
2. **GitHub 업로드**: `smart-budget` 폴더를 GitHub 비공개(Private) 저장소로 push
3. **Render 배포**: [render.com](https://render.com) → **New → Blueprint** → GitHub 저장소 선택 (`render.yaml` 자동 인식, Free 플랜)
4. **환경변수 입력**: 배포 설정 화면에서 `DATABASE_URL`에 1단계에서 복사한 Supabase Pooler URI 붙여넣기 (`WEBHOOK_TOKEN`은 자동 생성됨)
5. **확인**: 배포 완료 후 `https://<내앱>.onrender.com/healthz` 접속 시 `{"status":"ok","db":"postgresql"}`가 나오면 연결 성공.

> 참고: Render 무료 플랜은 15분간 요청이 없으면 슬립 모드로 들어가 첫 접속 시 30~50초 지연될 수 있습니다. Supabase 무료 플랜은 7일간 DB 활동이 없으면 일시 정지될 수 있습니다.
