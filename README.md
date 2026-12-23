# samal-auto — `@samal_lab` Threads 자동 발행 파이프라인

`@samal_lab`(스레드)에 쿠팡파트너스 제휴 글을 **Threads Graph API**로 무인 발행하는 GitHub Actions 파이프라인입니다.
`kimnuo/corebrief-auto`의 검증된 Threads API 패턴(컨테이너 생성 → `FINISHED` 폴링 → `threads_publish` → 첫 댓글 답글)을 그대로 본떴습니다.

- 저장소: https://github.com/kimnuo/samal-auto (**Public**)
- 워크플로(수동 1회 등록): `.github/workflows/samal.yml` ← `setup/samal.workflow.yml` 복사
- 스케줄: 매일 **10회** — KST 07:00 · 08:30 · 10:00 · 11:30 · 13:00 · 14:30 · 16:00 · 17:30 · 19:00 · 21:00 (1회당 1편)

## 동작 흐름

1. **슬롯 선택** — `data/queue.json`에서 `status: "pending"` 원고 중 KST 슬롯 시각이 된 **가장 앞의 1편**을 고릅니다.
   - 크론 지연을 고려해 슬롯 시각 **+15분 전**부터 그 슬롯으로 인정합니다.
   - 슬롯 시각을 **4시간 넘긴** 미발행 원고는 `status: "expired"`로 만료 처리합니다(뒤늦게 나가면 "오늘 종료" 같은 시의성 문구가 틀려서).
   - 발행에 성공하면 그 원고는 `published`가 되므로 같은 슬롯에 다시 실행해도 두 번 올라가지 않습니다. 실패한 슬롯은 다음 실행이 이어서 집어 갑니다(최대 4시간).
2. **본문 검증**
   - 첫 줄이 `이 글은 쿠팡 파트너스 활동으로 수수료를 받을 수 있습니다.` 인지 확인. 없으면 **자동으로 첫 줄에 삽입**합니다.
   - 본문 **500자 이내** — 넘으면 발행하지 않고 실패(exit 1).
   - 본문에 `link.coupang.com`(쿠팡파트너스 링크)이 있으면 **거부** — 링크는 첫 댓글에만.
3. **링크 선택 / 중복 링크 자동 교체**
   - 원고 첫 댓글에 들어 있는 쿠팡 링크 코드를 `state/used_links.json`과 대조합니다.
   - 이미 쓴 링크면 그 세그먼트를 빼고, `data/links.json`의 `status: "available"` 링크 중 미사용 링크로 **자동 교체**합니다.
     우선순위: ① 원고의 `topic`과 링크 `category` 일치 → ② `verified_mlp: true` → ③ `needs_landing_check: false` → ④ `links.json` 순서.
   - 쓸 수 있는 링크가 없으면 링크 부분을 빼고 경고를 남깁니다.
   - `needs_landing_check: true`(R06 A안 · `pages.coupang.com` 랜딩) 링크는 경고를 남기고 사용합니다. 발행 전에 실제로 열리는지 확인하는 것을 권장합니다.
4. **Threads 게시**
   - `POST /{user_id}/threads` (`media_type: "TEXT"`, `text`) → 컨테이너 `status == FINISHED` 폴링(최대 60초) → `POST /{user_id}/threads_publish`
   - 첫 댓글(답글)도 같은 방식으로 `reply_to_id = <본문 post id>` 로 게시합니다. 댓글이 `null`인 원고는 본문만 게시합니다.
   - `GET /{post_id}?fields=permalink` 로 게시 URL을 남깁니다(실패해도 게시는 성공).
5. **상태 기록**
   - `data/queue.json`: 해당 항목 `status: "published"`, `permalink`, `post_id`, `reply_post_id`, `published_at`, `link_codes_used`, `link_replacements` …
   - `state/used_links.json`: 실제 게시된 링크 코드 기록(재사용 차단)
   - `data/links.json`: 사용된 링크 `status: "used"` · `used_in` · `post_url`
   - `output/publish-log.jsonl`: JSONL 한 줄(`publish_started` / `published` / `published_reply_failed` / `error`)
   - 워크플로가 `data/ state/ output/`을 자동 커밋(`chore(samal): auto publish … [skip ci]`)합니다.
6. **대기열 부족 경고** — 미발행 원고 **5편 미만** 또는 미사용 `available` 링크 **5개 미만**이면 로그 경고 + `SLACK_WEBHOOK_URL` 이 있으면 Slack 알림. 발행 성공/실패도 같은 웹훅으로 알립니다.
7. **자격 증명이 없으면** `SAMAL_THREADS_USER_ID` / `SAMAL_THREADS_ACCESS_TOKEN` 중 하나라도 없으면 `skipped` 로그만 남기고 **정상 종료(exit 0)** — 아무것도 게시·변경하지 않습니다.

## 파일 구조

```
samal-auto/
├─ scripts/
│  ├─ publish_samal.py         # 발행 파이프라인 본체 (Threads Graph API)
│  ├─ mark_published.py        # 브라우저 등 외부에서 이미 발행한 슬롯을 queue/used_links 에 반영
│  └─ test_publish_samal.py    # 모의 Threads API 서버 테스트 (unittest)
├─ data/
│  ├─ queue.json               # 발행 대기열 57편 (12/23 11:30~21:00 · 12/24~12/28)
│  └─ links.json               # 미사용 쿠팡파트너스 링크 풀 21개 (5 verified + R06 A안 16)
├─ state/
│  └─ used_links.json          # 이미 사용한 링크 26개 (notes.md 기준) — 재사용 금지
├─ output/
│  └─ publish-log.jsonl        # (실행 시 생성) 발행 기록
├─ setup/
│  └─ samal.workflow.yml       # GitHub Actions 워크플로 사본 — 웹에서 .github/workflows/samal.yml 로 1회 등록
├─ requirements.txt            # requests
└─ README.md
```

## 세팅 3단계

### 1) GitHub Secrets 등록 (Settings → Secrets and variables → Actions)

| Secret | 필수 | 설명 |
|---|---|---|
| `SAMAL_THREADS_USER_ID` | ✅ | Threads Graph API user id (`@samal_lab` 의 Threads 사용자 id) |
| `SAMAL_THREADS_ACCESS_TOKEN` | ✅ | Threads 장기 액세스 토큰 (`threads_basic`, `threads_content_publish`) |
| `SLACK_WEBHOOK_URL` | 선택 | 있으면 발행 성공/실패·대기열 부족 알림을 Slack Incoming Webhook 으로 전송 |

> 토큰은 Meta for Developers 의 Threads API 앱에서 발급합니다. `@samal_lab` 계정으로 로그인한 세션에서 발급해야 하며, 장기 토큰은 약 60일마다 갱신이 필요합니다. 토큰 값은 로그·파일에 절대 남기지 않습니다.

### 2) 워크플로 1회 수동 등록 (GitHub 웹)

Pickle의 GitHub 연결 앱 권한으로는 `.github/workflows/` 파일을 푸시할 수 없습니다(`403: refusing to allow a GitHub App … without workflows permission`).
GitHub 웹에서 **딱 한 번** 아래 파일을 만드세요.

1. https://github.com/kimnuo/samal-auto/new/main?filename=.github/workflows/samal.yml 열기
   (또는 저장소 → **Add file → Create new file** → 파일명 `.github/workflows/samal.yml`)
2. 이 저장소의 `setup/samal.workflow.yml` 내용을 전체 복사해 붙여넣기
   - raw: https://raw.githubusercontent.com/kimnuo/samal-auto/main/setup/samal.workflow.yml
3. **Commit changes** → 저장소 **Actions** 탭 → `samal-auto` 워크플로 확인

### 3) 동작 확인 → 자동 스케줄 활성화

- **Actions → samal-auto → Run workflow** → `dry_run` 을 체크하고 실행하면 API 호출·커밋 없이 "선택될 원고 · 최종 본문 · 첫 댓글"만 로그에 출력합니다.
- 문제없으면 `dry_run` 체크를 풀고 한 번 실행해 실제 발행을 확인합니다. (그 다음부터는 스케줄이 매일 10회 자동 실행)
- ⚠️ **기존 `scheduled-actions/🧵-스레드-정기-발행` (브라우저 자동 발행)과 동시에 켜 두면 같은 슬롯에 두 번 발행될 수 있습니다.** 이 워크플로를 켜기 전에 기존 스케줄을 멈추고, 그때까지 브라우저로 이미 발행된 슬롯은 아래처럼 `published`로 반영해 주세요.

```bash
# 브라우저 발행이 이미 올린 슬롯을 queue.json·used_links.json 에 반영 (중복 발행 방지)
python3 scripts/mark_published.py --id 2026-12-23-1130 \
  --post-url https://www.threads.com/@samal_lab/post/XXXX \
  --reply-url https://www.threads.com/@samal_lab/post/YYYY \
  --link-code jHE57c8bW8     # 실제로 쓴 쿠팡 링크 코드(교체했다면 그 코드). 생략 시 원고 링크 코드 사용
# --id 대신 --date 2026-12-23 --slot 11:30 으로 지정해도 됩니다.
```

## 스케줄 (UTC → KST 검산)

GitHub Actions cron 은 **UTC** 기준입니다. KST = UTC+9.

| cron (UTC) | UTC 시각 | KST 시각 |
|---|---|---|
| `0 22,1,4,7,10,12 * * *` | 22:00(전일) | **07:00** |
| | 01:00 | **10:00** |
| | 04:00 | **13:00** |
| | 07:00 | **16:00** |
| | 10:00 | **19:00** |
| | 12:00 | **21:00** |
| `30 23,2,5,8 * * *` | 23:30(전일) | **08:30** |
| | 02:30 | **11:30** |
| | 05:30 | **14:30** |
| | 08:30 | **17:30** |

→ 하루 10회(07:00, 08:30, 10:00, 11:30, 13:00, 14:30, 16:00, 17:30, 19:00, 21:00 KST).
GitHub Actions 의 `schedule` 은 부하에 따라 몇 분~수십 분 늦게 뜰 수 있습니다(그래서 슬롯 인정에 15분 여유 + 4시간 만료 규칙이 있습니다).

## 큐/링크 보충 방법

### 원고 추가 — `data/queue.json`

`items` 배열에 아래 형태로 추가합니다(순서는 자유, `slot_kst` 기준으로 정렬해 씁니다).

```json
{
  "id": "2026-12-29-0700",
  "date": "2026-12-29",
  "slot": "07:00",
  "slot_kst": "2026-12-29T07:00:00+09:00",
  "category": "정보",
  "title": "글 제목",
  "topic": "home",
  "text": "이 글은 쿠팡 파트너스 활동으로 수수료를 받을 수 있습니다.\n\n본문…\n#해시태그 #해시태그",
  "comment": "기획전 이름 👇 https://link.coupang.com/a/XXXXXXXX",
  "link_codes": ["XXXXXXXX"],
  "status": "pending"
}
```

- `text` 첫 줄에 대가성 문구(없어도 자동 삽입됨), 500자 이내, 쿠팡 링크 금지.
- `comment` 는 첫 댓글. 링크가 없으면 질문 한 줄만, 첫 댓글 자체가 없으면 `null`. `comment` 안의 `link.coupang.com/a/코드` 는 자동으로 중복 검사·교체됩니다.
- `topic` 은 링크 자동 교체 시 카테고리 매칭에 씁니다(`food`, `books`, `stationery`, `kids`, `home`, `bath`, `appliance`, `fashion`, `shoes`, `pets`, `health`, `hobby` 등 — `links.json` 의 `category` 와 같은 값).
- `id` 는 `YYYY-MM-DD-HHMM` 형식. `--item <id>` 로 수동 지정할 때 씁니다.
- Slack `#제작-실행`(`C0CU85X1YS1`) 대기열 원문을 그대로 옮기되, Slack 전용 표기만 바꿉니다: `<https://…|…>` → URL, `&amp;` → `&`, `:point_down:` 같은 이모지 코드 → 실제 이모지.

### 링크 추가 — `data/links.json`

```json
{
  "code": "jHFxxxxxxx",
  "url": "https://link.coupang.com/a/jHFxxxxxxx",
  "label": "기획전 이름 (~12/30)",
  "category": "home",
  "event_id": 1234,
  "status": "available",
  "verified_mlp": true,
  "needs_landing_check": false,
  "note": "메모"
}
```

- `status: "available"` 인 것만 자동 교체 후보입니다. 사용되면 스크립트가 `used` 로 바꿉니다.
- `verified_mlp: true` = 랜딩이 정상 동작하는 것으로 확인된 링크(우선). `needs_landing_check: true` = `pages.coupang.com` 랜딩처럼 사용 직전에 열어 봐야 하는 링크(경고를 남기고 사용).

### 사용 링크 — `state/used_links.json`

`links` 객체의 **키가 곧 사용한 단축 링크 코드**입니다. 여기에 있는 코드는 어떤 원고에 적혀 있어도 다시 쓰지 않습니다. 새 링크를 수동으로 "사용됨" 처리하려면 키를 추가하면 됩니다.

## 로컬 실행 / 테스트

```bash
pip install -r requirements.txt

# 대기열 전체 검증 (발행 안 함)
python3 scripts/publish_samal.py --check

# 다음에 선택될 원고·링크·최종 본문/댓글 미리보기 (API 호출·파일 변경 없음)
python3 scripts/publish_samal.py --dry-run
python3 scripts/publish_samal.py --dry-run --now 2026-12-24T08:30:00+09:00

# 특정 원고 지정 미리보기
python3 scripts/publish_samal.py --dry-run --item 2026-12-24-0830

# 모의 Threads API 서버 테스트 (실제 API·실제 data/ 건드리지 않음)
python3 scripts/test_publish_samal.py -v

# 외부(브라우저) 발행분 반영
python3 scripts/mark_published.py --id 2026-12-23-1130 --post-url https://www.threads.com/@samal_lab/post/XXXX
```

`publish_samal.py` 옵션: `--dry-run` · `--item <id>` · `--now <ISO>` · `--check`.
테스트용 환경변수: `SAMAL_THREADS_API_BASE` (기본 `https://graph.threads.net/v1.0`, 모의 서버로 덮어쓰기).

## 현재 대기열 현황 (2026-12-23 11:05 KST 기준)

- `data/queue.json`: **57편** — 12/23 11:30~21:00 7편 + 12/24 · 12/25 · 12/26 · 12/27 · 12/28 각 10편
  - 12/23 07:00 · 08:30 · 10:00 은 이미 발행 완료(`notes.md` #17~#19)되어 제외.
  - 12/23 11:30~21:00: `[R02 · 그로스] 12/23 대기열` 원문. 원고의 링크 중 이미 사용된 것(`jEBvviGd7k`·`jEBwzv8yEm`·`jEBjonZ0XB`·`jEBmfGRnz2`·`jEByeouYea`·`jEBzhE8xlA`·`jEBnutRsNU`)은 발행 시 자동 교체됩니다.
  - 12/24~12/27: `[R06 · 그로스] 최종본` + `[R06 · QA] 12/24~27 링크 교체표` 반영(링크 없는 회차·첫 댓글 질문 교체 포함). 12/27 은 QA 지시대로 전 회차 링크 없음(본문에 질문이 있는 08:30·13:00 만 첫 댓글 유지).
  - 12/28: `[R06 · 그로스] 12/28 대기열` 그대로(남은 상시 링크 4개 사용).
- `data/links.json`: 미사용 링크 **21개** — 기존 verified 5개(`jEBkAjEBno`, `jEBv033cyW`, `jEBxE1JGpM`, `jGGKBLjFOS`, `jGPgeexlWS`) + R06 A안 16개(`needs_landing_check: true`, `jHFaRLebts`는 `jGPgeexlWS`와 같은 기획전이라 택1).
- `state/used_links.json`: 사용 이력 **26개** (`scheduled-actions/🧵-스레드-정기-발행/notes.md` 발행 완료 19건의 쿠팡 링크 전부).
- 23개 회차가 쿠팡 링크를 쓰고, 34개 회차는 링크 없는 정보성 글(또는 질문 댓글)입니다. 링크 풀(21개)이 대기열 수요(23개)보다 2개 적어, 12/28 무렵 `available` 링크가 5개 미만이 되는 경고가 뜰 수 있습니다 → **새 링크 보충 필요**.
