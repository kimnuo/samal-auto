#!/usr/bin/env python3
"""@samal_lab Threads 자동 발행 파이프라인 (Threads Graph API).

data/queue.json 의 대기 원고 중 지금 KST 슬롯에 해당하는 1편을 골라
Threads 에 TEXT 게시 → 첫 댓글(답글)에 쿠팡파트너스 링크를 게시한다.

환경변수
--------
필수 (없으면 skipped 로 정상 종료, exit 0):
    SAMAL_THREADS_USER_ID      Threads Graph API user id
    SAMAL_THREADS_ACCESS_TOKEN Threads 장기 액세스 토큰
선택:
    SLACK_WEBHOOK_URL          있으면 발행 성공/실패/대기열 부족 알림을 Slack Incoming Webhook 으로 전송
테스트용 (문서에는 노출하지 않아도 됨):
    SAMAL_THREADS_API_BASE     기본 https://graph.threads.net/v1.0 (모의 서버 테스트 시 덮어씀)

사용법
------
    python3 scripts/publish_samal.py              # 지금 슬롯 1편 발행
    python3 scripts/publish_samal.py --dry-run    # API 호출·파일 변경 없이 선택 결과 미리보기
    python3 scripts/publish_samal.py --item 2026-12-24-0700   # 특정 원고 강제 지정
    python3 scripts/publish_samal.py --now 2026-12-23T11:30:00+09:00  # 시각 고정(테스트)
    python3 scripts/publish_samal.py --check      # 대기열 전체 사전 검증만
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
STATE_DIR = BASE_DIR / "state"
OUTPUT_DIR = BASE_DIR / "output"

QUEUE_PATH = DATA_DIR / "queue.json"
LINKS_PATH = DATA_DIR / "links.json"
USED_PATH = STATE_DIR / "used_links.json"
LOG_PATH = OUTPUT_DIR / "publish-log.jsonl"

THREADS_API_DEFAULT = "https://graph.threads.net/v1.0"
TEXT_LIMIT = 500

DISCLAIMER = "이 글은 쿠팡 파트너스 활동으로 수수료를 받을 수 있습니다."
# "이 글은 쿠팡 파트너스 활동으로 수수료를 받을 수 있습니다." 문구는 본문 첫 줄에 와야 한다.

COUPANG_LINK_RE = re.compile(r"https?://link\.coupang\.com/a/([A-Za-z0-9]+)")
ANY_COUPANG_RE = re.compile(r"(?:https?://)?(?:link\.)?coupang\.com", re.IGNORECASE)

KST = dt.timezone(dt.timedelta(hours=9))
SLOT_TOLERANCE = dt.timedelta(minutes=15)   # 크론이 몇 분 먼저 떠도 이 슬롯으로 인정
MAX_LAG = dt.timedelta(hours=4)             # 슬롯 시각을 4시간 넘긴 원고는 expired 처리
QUEUE_LOW_WATER = 5                         # 미발행 원고 / 미사용 링크 경고 기준
RECYCLE_COOLDOWN = dt.timedelta(days=3)     # 이전 상시/미만료 링크 재활용 최소 간격


class ValidationError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# 유틸리티
# ---------------------------------------------------------------------------
def log(msg: str) -> None:
    print(f"[samal-auto] {msg}", flush=True)


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso_utc(t: dt.datetime | None = None) -> str:
    return (t or now_utc()).astimezone(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def iso_kst(t: dt.datetime | None = None) -> str:
    return (t or now_utc()).astimezone(KST).replace(microsecond=0).isoformat()


def parse_now(arg: str | None) -> dt.datetime:
    if not arg:
        return now_utc()
    s = arg.strip()
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SystemExit(f"--now 값이 ISO 시각이 아닙니다: {arg!r} ({exc})")
    if t.tzinfo is None:
        t = t.replace(tzinfo=KST)
    return t.astimezone(dt.timezone.utc)


def slot_dt(item: dict) -> dt.datetime:
    s = item.get("slot_kst")
    if s:
        return dt.datetime.fromisoformat(s).astimezone(dt.timezone.utc)
    # fallback: date + slot
    d = dt.datetime.strptime(f"{item['date']} {item['slot']}", "%Y-%m-%d %H:%M").replace(tzinfo=KST)
    return d.astimezone(dt.timezone.utc)


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def append_log(entry: dict) -> None:
    try:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001
        log(f"publish-log.jsonl 기록 실패: {exc}")


def extract_codes(text: str | None) -> list[str]:
    seen: list[str] = []
    for m in COUPANG_LINK_RE.finditer(text or ""):
        if m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


# ---------------------------------------------------------------------------
# 본문/댓글 검증·정리
# ---------------------------------------------------------------------------
def normalize_body(text: str) -> tuple[str, bool]:
    """대가성 문구를 본문 첫 줄에 보장한다. (삽입 여부 반환)"""
    body = (text or "").replace("\r\n", "\n").strip("\n")
    lines = body.split("\n")
    if lines and lines[0].strip() == DISCLAIMER:
        return body, False
    # 다른 줄에 이미 들어 있으면 그 줄을 빼고 맨 앞으로 옮긴다
    if DISCLAIMER in lines:
        lines = [ln for ln in lines if ln.strip() != DISCLAIMER]
        while lines and lines[0].strip() == "":
            lines.pop(0)
        body = "\n".join(lines)
    return DISCLAIMER + "\n\n" + body.lstrip("\n"), True


def validate_body(text: str, item_id: str) -> tuple[str, bool]:
    """Returns (normalized_text, disclaimer_inserted). Raises ValidationError."""
    body, inserted = normalize_body(text)
    if not body.strip():
        raise ValidationError(f"[{item_id}] 본문이 비어 있습니다")
    if ANY_COUPANG_RE.search(body):
        raise ValidationError(
            f"[{item_id}] 본문에 쿠팡파트너스 링크가 있습니다 — 링크는 첫 댓글에만 넣어야 합니다"
        )
    if len(body) > TEXT_LIMIT:
        raise ValidationError(f"[{item_id}] 본문이 {len(body)}자로 {TEXT_LIMIT}자 제한을 넘습니다")
    return body, inserted


def validate_comment(comment: str | None, item_id: str) -> str | None:
    if comment is None:
        return None
    c = comment.strip()
    if not c:
        return None
    if len(c) > TEXT_LIMIT:
        raise ValidationError(f"[{item_id}] 첫 댓글이 {len(c)}자로 {TEXT_LIMIT}자 제한을 넘습니다")
    return c


# ---------------------------------------------------------------------------
# 링크 계획 (중복 링크 자동 교체)
# ---------------------------------------------------------------------------
def split_segments(comment: str) -> list[str]:
    """첫 댓글을 ' · ' 또는 줄바꿈 기준 세그먼트로 나눈다."""
    parts: list[str] = []
    for line in comment.split("\n"):
        parts.extend([p.strip() for p in line.split(" · ") if p.strip()])
    return parts


def _is_qa_skip(l: dict) -> bool:
    return bool(l.get("qa_skip")) or ("QA: 쓰지 않음" in (l.get("note") or ""))


def _is_expired(l: dict, now: dt.datetime) -> bool:
    exp = (l.get("expires_at") or "").strip()
    if not exp:
        return False
    try:
        exp_date = dt.date.fromisoformat(exp[:10])
    except ValueError:
        return False
    return now.astimezone(KST).date() > exp_date


def _last_used_dt(l: dict, used: dict) -> dt.datetime | None:
    code = l.get("code")
    ts = (used.get(code) or {}).get("used_at") or l.get("used_at")
    if not ts:
        return None
    try:
        t = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=KST)
        return t.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def _can_recycle(l: dict, used: dict, now: dt.datetime) -> bool:
    if _is_qa_skip(l) or _is_expired(l, now):
        return False
    if l.get("recyclable") is False:
        return False
    last_dt = _last_used_dt(l, used)
    if last_dt is None:
        return True
    return (now - last_dt) >= RECYCLE_COOLDOWN


def choose_replacement(
    item: dict,
    links: list[dict],
    used_codes: set[str],
    exclude: set[str],
    *,
    used: dict | None = None,
    now: dt.datetime | None = None,
) -> dict | None:
    now = now or now_utc()
    used = used or {}
    topic = (item.get("topic") or "").strip()

    # 1순위: 미사용 available 링크 (qa_skip·만료 제외)
    fresh = [
        (i, l) for i, l in enumerate(links)
        if l.get("status") == "available"
        and l.get("code")
        and l["code"] not in used_codes
        and l["code"] not in exclude
        and not _is_qa_skip(l)
        and not _is_expired(l, now)
    ]
    if fresh:
        def fresh_key(pair):
            idx, l = pair
            return (
                0 if (topic and (l.get("category") or "") == topic) else 1,
                0 if l.get("verified_mlp") else 1,
                0 if not l.get("needs_landing_check") else 1,
                idx,
            )
        return sorted(fresh, key=fresh_key)[0][1]

    # 2순위: 3일+ 쿨다운이 지난 미만료/상시 링크 재활용
    recyclable = [
        (i, l) for i, l in enumerate(links)
        if l.get("code")
        and l["code"] in used_codes
        and l["code"] not in exclude
        and _can_recycle(l, used, now)
    ]
    if not recyclable:
        return None

    def rec_key(pair):
        idx, l = pair
        last_dt = _last_used_dt(l, used)
        ts_val = last_dt.timestamp() if last_dt else 0.0
        return (
            0 if (topic and (l.get("category") or "") == topic) else 1,
            0 if l.get("verified_mlp") else 1,
            0 if not l.get("needs_landing_check") else 1,
            ts_val,  # 가장 오래 전에 쓴 링크 우선
            idx,
        )

    return sorted(recyclable, key=rec_key)[0][1]


def plan_comment(
    item: dict,
    links: list[dict],
    used_codes: set[str],
    *,
    used: dict | None = None,
    now: dt.datetime | None = None,
) -> dict:
    """원고의 첫 댓글에서 사용(중복) 링크를 걸러내고, 미사용 링크(없으면 3일+ 경과 미만료 링크)로 자동 교체한다."""
    now = now or now_utc()
    used = used or {}
    links_by_code = {l.get("code"): l for l in links if l.get("code")}
    comment = (item.get("comment") or "").strip()
    codes = extract_codes(comment)
    plan = {
        "comment": comment or None,
        "codes": codes,
        "kept_codes": list(codes),
        "used_codes_found": [],
        "recycled": [],
        "replaced": [],      # [{"dropped": code, "with": code}]
        "dropped": [],       # 링크 대체 없이 뺀 코드
        "warnings": [],
    }
    if not codes:
        return plan

    def needs_check(code: str) -> bool:
        return any(l.get("code") == code and l.get("needs_landing_check") for l in links)

    def blocked_used(code: str) -> bool:
        if code not in used_codes:
            return False
        l = links_by_code.get(code)
        if l is not None and _can_recycle(l, used, now):
            plan["recycled"].append(code)
            plan["warnings"].append(f"재활용 링크 사용(3일+ 경과·미만료): {code}")
            return False
        return True

    used_conflict = [c for c in codes if blocked_used(c)]
    if not used_conflict:
        risky = [c for c in codes if needs_check(c)]
        if risky:
            plan["warnings"].append("needs_landing_check: " + ", ".join(risky))
        return plan

    plan["used_codes_found"] = used_conflict
    segments = split_segments(comment)
    kept_segments = []
    kept_codes: list[str] = []
    for seg in segments:
        seg_codes = extract_codes(seg)
        if any(c in used_conflict for c in seg_codes):
            continue
        kept_segments.append(seg)
        for c in seg_codes:
            if c not in kept_codes:
                kept_codes.append(c)
    risky_kept = [c for c in kept_codes if needs_check(c)]
    if risky_kept:
        plan["warnings"].append("needs_landing_check: " + ", ".join(risky_kept))

    # 대체 링크 1개 선택 (미사용 우선, 없으면 3일+ 쿨다운 재활용)
    repl = choose_replacement(
        item,
        links,
        used_codes,
        exclude=set(kept_codes) | set(used_conflict),
        used=used,
        now=now,
    )
    if repl is not None:
        new_seg = f"{repl.get('label') or repl['code']} 👇 {repl.get('url') or 'https://link.coupang.com/a/' + repl['code']}"
        kept_segments.append(new_seg)
        kept_codes.append(repl["code"])
        plan["replaced"] = [{"dropped": c, "with": repl["code"]} for c in used_conflict]
        if repl["code"] in used_codes:
            plan["recycled"].append(repl["code"])
            plan["warnings"].append(f"재활용 대체 링크 {repl['code']} 사용(3일+ 경과·미만료)")
        if repl.get("needs_landing_check"):
            plan["warnings"].append(f"교체 링크 {repl['code']} 는 랜딩 확인이 필요한 미검증 링크(pages.coupang.com)입니다")
        else:
            plan["warnings"].append(f"교체 링크 {repl['code']} 사용")
    else:
        plan["dropped"] = used_conflict
        plan["warnings"].append("쓸 수 있는 미사용 링크가 없어 링크 부분을 뺐습니다")

    new_comment = " · ".join(kept_segments).strip()
    plan["comment"] = new_comment or None
    plan["kept_codes"] = kept_codes
    return plan


# ---------------------------------------------------------------------------
# 대기열 선택
# ---------------------------------------------------------------------------
def select_item(queue: dict, now: dt.datetime, item_id: str | None = None) -> tuple[dict | None, str, list[dict]]:
    """(선택 원고, 상태, 만료 처리할 항목 목록) 반환.

    status: "explicit" | "due" | "not_due"
    """
    items = queue.get("items") or []
    pending = sorted((it for it in items if it.get("status") == "pending"), key=slot_dt)
    if item_id:
        for it in items:
            if it.get("id") == item_id:
                if it.get("status") != "pending":
                    raise SystemExit(f"--item {item_id}: 이미 status={it.get('status')} 인 원고입니다")
                return it, "explicit", []
        raise SystemExit(f"--item {item_id}: queue.json 에 없는 id 입니다")

    if not pending:
        return None, "not_due", []

    cutoff = now + SLOT_TOLERANCE
    due = [it for it in pending if slot_dt(it) <= cutoff]
    if not due:
        return None, "not_due", []

    stale = [it for it in due if now - slot_dt(it) > MAX_LAG]
    fresh = [it for it in due if now - slot_dt(it) <= MAX_LAG]
    if fresh:
        return fresh[0], "due", stale
    return None, "not_due", stale


def count_state(queue: dict, links: list[dict], used_codes: set[str]) -> tuple[int, int]:
    pending = sum(1 for it in (queue.get("items") or []) if it.get("status") == "pending")
    available = sum(
        1 for l in links
        if l.get("status") == "available" and l.get("code") not in used_codes
    )
    return pending, available


# ---------------------------------------------------------------------------
# Slack 알림 (선택)
# ---------------------------------------------------------------------------
def notify_slack(text: str) -> None:
    url = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
    if not url:
        return
    try:
        import requests

        r = requests.post(url, json={"text": text}, timeout=15)
        if r.status_code >= 400:
            log(f"Slack 웹훅 응답 HTTP {r.status_code} (알림 전송 실패)")
    except Exception as exc:  # noqa: BLE001
        log(f"Slack 웹훅 전송 실패: {exc}")


# ---------------------------------------------------------------------------
# Threads Graph API
# ---------------------------------------------------------------------------
def threads_api_base() -> str:
    return os.environ.get("SAMAL_THREADS_API_BASE", "").strip().rstrip("/") or THREADS_API_DEFAULT


def _request(method: str, path: str, *, data: dict | None = None, params: dict | None = None, timeout: int = 30) -> dict:
    import requests

    url = f"{threads_api_base()}/{path.lstrip('/')}"
    try:
        r = requests.request(method, url, data=data, params=params, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"Threads API 요청 오류: {exc}") from exc
    if r.status_code >= 400:
        raise RuntimeError(f"Threads API HTTP {r.status_code}: {r.text[:600]}")
    try:
        return r.json()
    except Exception:  # noqa: BLE001
        return {"raw": r.text[:600]}


def wait_container(container_id: str, token: str, *, max_seconds: int = 60, interval: float = 3.0) -> str:
    deadline = time.monotonic() + max_seconds
    status = None
    while True:
        st = _request("GET", str(container_id), params={"fields": "status,error_message", "access_token": token})
        status = st.get("status")
        if status == "FINISHED":
            return status
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Threads 컨테이너 {container_id} 상태 {status}: {st.get('error_message', '')}")
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Threads 컨테이너 {container_id} 가 {max_seconds}초 안에 FINISHED 되지 않음 (status={status})")
        time.sleep(interval)


def publish_text_post(user_id: str, token: str, text: str) -> dict:
    """본문 TEXT 게시 → 컨테이너 FINISHED 폴링 → threads_publish."""
    created = _request("POST", f"{user_id}/threads", data={
        "media_type": "TEXT",
        "text": text,
        "access_token": token,
    })
    container_id = created.get("id")
    if not container_id:
        raise RuntimeError(f"Threads 컨테이너 생성 응답에 id 가 없습니다: {created}")
    log(f"본문 컨테이너 생성: {container_id}")
    wait_container(container_id, token)
    published = _request("POST", f"{user_id}/threads_publish", data={
        "creation_id": container_id,
        "access_token": token,
    })
    post_id = published.get("id")
    if not post_id:
        raise RuntimeError(f"threads_publish 응답에 id 가 없습니다: {published}")
    return {"container_id": str(container_id), "post_id": str(post_id)}


def publish_reply(user_id: str, token: str, reply_text: str, reply_to_id: str) -> dict:
    """첫 댓글(답글) TEXT 게시."""
    created = _request("POST", f"{user_id}/threads", data={
        "media_type": "TEXT",
        "text": reply_text,
        "reply_to_id": reply_to_id,
        "access_token": token,
    })
    container_id = created.get("id")
    if not container_id:
        raise RuntimeError(f"답글 컨테이너 생성 응답에 id 가 없습니다: {created}")
    log(f"첫 댓글 컨테이너 생성: {container_id} (reply_to_id={reply_to_id})")
    wait_container(container_id, token)
    published = _request("POST", f"{user_id}/threads_publish", data={
        "creation_id": container_id,
        "access_token": token,
    })
    reply_post_id = published.get("id")
    if not reply_post_id:
        raise RuntimeError(f"답글 threads_publish 응답에 id 가 없습니다: {published}")
    return {"container_id": str(container_id), "reply_post_id": str(reply_post_id)}


def fetch_permalink(post_id: str, token: str) -> str | None:
    try:
        info = _request("GET", str(post_id), params={"fields": "permalink", "access_token": token})
        return info.get("permalink")
    except Exception as exc:  # noqa: BLE001
        log(f"permalink 조회 실패 (게시 자체는 성공): {exc}")
        return None


# ---------------------------------------------------------------------------
# 메인
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="@samal_lab Threads 자동 발행 (data/queue.json)")
    ap.add_argument("--dry-run", action="store_true", help="API 호출·파일 변경 없이 선택 결과만 출력")
    ap.add_argument("--item", help="슬롯과 무관하게 특정 queue item id 를 지정해 발행")
    ap.add_argument("--now", help="현재 시각 고정 (ISO 8601, 예: 2026-12-23T11:30:00+09:00)")
    ap.add_argument("--check", action="store_true", help="대기열 전체 형식 검증만 수행 (발행 안 함)")
    args = ap.parse_args()

    now = parse_now(args.now)
    queue = load_json(QUEUE_PATH)
    links_doc = load_json(LINKS_PATH)
    links: list[dict] = links_doc.get("links") or []
    used_doc = load_json(USED_PATH) if USED_PATH.exists() else {"links": {}}
    used: dict = used_doc.get("links") or {}
    used_codes = set(used.keys())

    # --check : 대기열 전체 검증 -------------------------------------------
    if args.check:
        problems = 0
        for it in queue.get("items") or []:
            if it.get("status") != "pending":
                continue
            try:
                body, inserted = validate_body(it.get("text", ""), it.get("id", "?"))
                validate_comment(it.get("comment"), it.get("id", "?"))
                plan = plan_comment(it, links, used_codes, used=used, now=now)
                flag = " (대가성 문구 자동 삽입 필요)" if inserted else ""
                if plan["used_codes_found"]:
                    flag += f" · 사용 링크 {plan['used_codes_found']} → 교체 {plan['replaced'] or plan['dropped']}"
                log(f"[check] OK {it.get('id')} · {len(body)}자{flag}")
            except ValidationError as exc:
                problems += 1
                log(f"[check] FAIL {exc}")
        pending, available = count_state(queue, links, used_codes)
        log(f"[check] 대기 원고 {pending}편 · 미사용 available 링크 {available}개 · used_links {len(used_codes)}개")
        return 1 if problems else 0

    # 슬롯 선택 -------------------------------------------------------------
    item, sel_state, stale = select_item(queue, now, args.item)

    # 슬롯 시각을 4시간 넘긴 미발행 원고는 만료 처리(뒤늦게 게시하면 시의성 문구가 틀림)
    if stale and not args.dry_run:
        for it in stale:
            it["status"] = "expired"
            it["expired_at"] = iso_utc()
            it["note"] = (it.get("note", "") + " · " if it.get("note") else "") + "슬롯 시각을 4시간 넘겨 자동 만료"
            log(f"만료 처리: {it.get('id')} ({it.get('date')} {it.get('slot')}) — 슬롯 시각을 4시간 넘김")
        save_json(QUEUE_PATH, queue)

    pending, available = count_state(queue, links, used_codes)

    if args.dry_run and item is None:
        # 아직 슬롯 전이면 가장 앞의 대기 원고를 미리보기로 보여 준다 (선택·발행은 슬롯 시각에)
        pend = sorted((it for it in (queue.get("items") or []) if it.get("status") == "pending"), key=slot_dt)
        if pend:
            item = pend[0]
            sel_state = "dry-run 미리보기 (아직 슬롯 시각 전)"

    if item is None:
        nxt = sorted((it for it in (queue.get("items") or []) if it.get("status") == "pending"), key=slot_dt)
        if nxt:
            log(f"지금({iso_kst(now)}) 발행할 슬롯이 아닙니다. 다음 대기: {nxt[0].get('id')} "
                f"(KST {nxt[0].get('slot_kst')}) · 대기 원고 {pending}편")
        else:
            log("대기 중인 원고가 없습니다 (queue.json status=pending 0편)")
        if pending < QUEUE_LOW_WATER:
            log(f"경고: 미발행 원고가 {pending}편으로 {QUEUE_LOW_WATER}편 미만입니다")
        return 0

    # 본문 검증 -------------------------------------------------------------
    item_id = item.get("id") or f"{item.get('date')}-{item.get('slot')}"
    body, disclaimer_inserted = validate_body(item.get("text", ""), item_id)
    if disclaimer_inserted:
        log(f"대가성 문구가 본문 첫 줄에 없어 자동 삽입했습니다: {item_id}")
    plan = plan_comment(item, links, used_codes, used=used, now=now)
    comment = validate_comment(plan["comment"], item_id)
    if plan["used_codes_found"]:
        log(f"원고 지정 링크가 이미 사용됨: {plan['used_codes_found']} → "
            f"교체: {[ (r['dropped'], r['with']) for r in plan['replaced'] ] or '없음(링크 생략)'}")

    # --dry-run ------------------------------------------------------------
    if args.dry_run:
        log(f"DRY-RUN 선택: {item_id} · {item.get('date')} {item.get('slot')} KST · {item.get('category')} · {item.get('title')} "
            f"(선택 기준: {sel_state})")
        print("----- 본문 (" + str(len(body)) + "자 / " + str(TEXT_LIMIT) + "자 제한) -----")
        print(body)
        print("----- 첫 댓글 -----")
        print(comment if comment is not None else "(없음 — 첫 댓글 생략)")
        print("-------------------")
        log(f"링크 코드: 원고 {plan['codes']} → 최종 {plan['kept_codes']} "
            f"(사용됨 {plan['used_codes_found'] or '없음'}, 교체 {plan['replaced'] or '없음'})")
        if disclaimer_inserted:
            log("검증: 대가성 문구 자동 삽입 예정")
        else:
            log("검증: 대가성 문구 첫 줄 OK·본문 500자 이내 OK·본문에 쿠팡 링크 없음 OK")
        for w in plan["warnings"]:
            log(f"경고: {w}")
        if pending < QUEUE_LOW_WATER:
            log(f"경고: 미발행 원고 {pending}편 (< {QUEUE_LOW_WATER})")
        if available < QUEUE_LOW_WATER:
            log(f"경고: 미사용 available 링크 {available}개 (< {QUEUE_LOW_WATER})")
        log(f"현재 대기 원고 {pending}편 · 미사용 available 링크 {available}개")
        return 0

    # 자격 증명 확인 --------------------------------------------------------
    user_id = os.environ.get("SAMAL_THREADS_USER_ID", "").strip()
    token = os.environ.get("SAMAL_THREADS_ACCESS_TOKEN", "").strip()
    missing = [k for k, v in (("SAMAL_THREADS_USER_ID", user_id), ("SAMAL_THREADS_ACCESS_TOKEN", token)) if not v]
    if missing:
        log(f"skipped — 환경변수 {', '.join(missing)} 없음 (발행하지 않고 정상 종료). "
            f"선택될 원고는 {item_id} 였습니다. Secrets 등록 후 다시 실행하세요.")
        return 0

    # 발행 ------------------------------------------------------------------
    log(f"발행 시작: {item_id} · {item.get('date')} {item.get('slot')} KST · {item.get('category')} · {item.get('title')} "
        f"· 본문 {len(body)}자 · 첫 댓글 {'있음' if comment else '없음'}")
    log_entry = {
        "ts": iso_kst(now),
        "ts_utc": iso_utc(now),
        "event": "publish_started",
        "item_id": item_id,
    }
    append_log(log_entry)

    try:
        res = publish_text_post(user_id, token, body)
    except Exception as exc:  # noqa: BLE001
        err = str(exc)
        log(f"발행 실패: {err}")
        append_log({"ts": iso_kst(), "ts_utc": iso_utc(), "event": "error", "item_id": item_id, "stage": "post", "error": err})
        notify_slack(f"❌ @samal_lab 발행 실패 — {item_id} ({item.get('date')} {item.get('slot')} {item.get('title')})\n{err}")
        return 1

    post_id = res["post_id"]
    permalink = fetch_permalink(post_id, token)
    published_at = iso_utc()

    # 본문 게시 성공 즉시 queue.json 에 기록(댓글 단계에서 죽어도 재발행 방지)
    item["status"] = "published"
    item["published_at"] = published_at
    item["published_at_kst"] = iso_kst()
    item["post_id"] = post_id
    item["permalink"] = permalink or "https://www.threads.com/@samal_lab/post/" + post_id
    item["text_chars"] = len(body)
    item["disclaimer_auto_inserted"] = bool(disclaimer_inserted)
    item["comment_final"] = comment
    item["link_codes_used"] = plan["kept_codes"]
    if plan["replaced"]:
        item["link_replacements"] = plan["replaced"]
    if plan["dropped"]:
        item["link_dropped"] = plan["dropped"]
    save_json(QUEUE_PATH, queue)
    log(f"본문 게시 완료: post_id={post_id} permalink={item['permalink']}")

    # 첫 댓글 ---------------------------------------------------------------
    reply_post_id = None
    reply_permalink = None
    reply_error = None
    if comment:
        try:
            rep = publish_reply(user_id, token, comment, post_id)
            reply_post_id = rep["reply_post_id"]
            reply_permalink = fetch_permalink(reply_post_id, token)
        except Exception as exc:  # noqa: BLE001
            reply_error = str(exc)
            log(f"첫 댓글 게시 실패 (본문은 게시됨): {reply_error}")

    item["reply_post_id"] = reply_post_id
    item["reply_permalink"] = reply_permalink
    if reply_error:
        item["reply_error"] = reply_error
        item["reply_error_at"] = iso_utc()
    save_json(QUEUE_PATH, queue)

    # used_links.json / links.json 갱신 (실제로 게시된 링크만)
    final_codes: list[str] = plan["kept_codes"] if (comment and not reply_error) else []
    if final_codes:
        links_by_code = {l.get("code"): l for l in links}
        now_s = iso_kst()
        for code in final_codes:
            l = links_by_code.get(code) or {}
            rec = used.get(code) or {}
            used[code] = {
                "url": l.get("url") or f"https://link.coupang.com/a/{code}",
                "label": l.get("label") or rec.get("label") or "",
                "used_at": now_s,
                "post_url": item["permalink"],
                "reply_url": reply_permalink,
                "queue_id": item_id,
                "title": f"{item.get('date')} {item.get('slot')} · {item.get('title')}",
                "source": "publish_samal.py",
            }
            if code in links_by_code:
                links_by_code[code]["status"] = "used"
                links_by_code[code]["used_at"] = now_s
                links_by_code[code]["used_in"] = item_id
                links_by_code[code]["post_url"] = item["permalink"]
        used_doc["links"] = used
        used_doc["updated_at"] = now_s
        links_doc["updated_at"] = now_s
        save_json(USED_PATH, used_doc)
        save_json(LINKS_PATH, links_doc)

    # 로그 + 알림 ------------------------------------------------------------
    after_pending, after_available = count_state(queue, links, used_codes | set(final_codes))
    entry = {
        "ts": iso_kst(),
        "ts_utc": iso_utc(),
        "event": "published" if not reply_error else "published_reply_failed",
        "item_id": item_id,
        "date": item.get("date"),
        "slot": item.get("slot"),
        "title": item.get("title"),
        "post_id": post_id,
        "permalink": item["permalink"],
        "reply_post_id": reply_post_id,
        "reply_permalink": reply_permalink,
        "text_chars": len(body),
        "comment": comment,
        "link_codes_used": final_codes,
        "link_replacements": plan["replaced"],
        "link_dropped": plan["dropped"],
        "pending_after": after_pending,
        "available_links_after": after_available,
    }
    append_log(entry)

    lines = [f"✅ @samal_lab 발행 완료 — {item.get('date')} {item.get('slot')} · {item.get('title')}",
             f"본문: {item['permalink']}"]
    if reply_permalink or reply_post_id:
        lines.append(f"첫 댓글: {reply_permalink or ('post_id ' + str(reply_post_id))}")
    if final_codes:
        lines.append("링크: " + ", ".join(final_codes))
    if plan["replaced"]:
        lines.append("링크 교체: " + ", ".join(f"{r['dropped']}→{r['with']}" for r in plan["replaced"]))
    lines.append(f"남은 대기 원고 {after_pending}편 · 미사용 링크 {after_available}개")
    if reply_error:
        lines.append(f"⚠️ 첫 댓글 실패: {reply_error}")
    notify_slack("\n".join(lines))

    if after_pending < QUEUE_LOW_WATER or after_available < QUEUE_LOW_WATER:
        warn = (f"⚠️ @samal_lab 대기열 보충 필요 — 미발행 원고 {after_pending}편"
                f"({'5편 미만' if after_pending < QUEUE_LOW_WATER else 'OK'}) · "
                f"미사용 available 링크 {after_available}개"
                f"({'5개 미만' if after_available < QUEUE_LOW_WATER else 'OK'})")
        log("경고: " + warn)
        notify_slack(warn)

    return 0 if not reply_error else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ValidationError as exc:
        log(f"검증 실패로 발행하지 않았습니다: {exc}")
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
