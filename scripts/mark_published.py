#!/usr/bin/env python3
"""이미 다른 경로(브라우저 scheduled-action 등)로 발행된 슬롯을 queue.json · used_links.json 에 반영한다.

워크플로 전환 시, 브라우저 자동 발행이 이미 올린 회차를 queue 에서 published 로 바꿔 두면
samal-auto 가 같은 슬롯을 다시 발행하지 않는다 (중복 발행 방지).

사용법:
    python3 scripts/mark_published.py --id 2026-12-23-1130 \\
        --post-url https://www.threads.com/@samal_lab/post/XXXX \\
        --reply-url https://www.threads.com/@samal_lab/post/YYYY \\
        --link-code jHE57c8bW8

    # date+slot 으로 지정해도 된다
    python3 scripts/mark_published.py --date 2026-12-23 --slot 11:30 --post-url URL [--link-code CODE ...]

--link-code 를 생략하면 원고 첫 댓글에 적힌 링크 코드를 "실제 사용됨"으로 기록한다
(브라우저 발행이 다른 링크로 교체했다면 --link-code 로 실제 쓴 코드를 지정할 것).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
QUEUE_PATH = BASE_DIR / "data" / "queue.json"
LINKS_PATH = BASE_DIR / "data" / "links.json"
USED_PATH = BASE_DIR / "state" / "used_links.json"

KST = dt.timezone(dt.timedelta(hours=9))


def load_json(path: Path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def main() -> int:
    ap = argparse.ArgumentParser(description="외부 발행 슬롯을 queue.json/used_links.json 에 반영")
    ap.add_argument("--id", help="queue item id (예: 2026-12-23-1130)")
    ap.add_argument("--date", help="YYYY-MM-DD")
    ap.add_argument("--slot", help="HH:MM")
    ap.add_argument("--post-url", required=True, help="Threads 본문 URL")
    ap.add_argument("--reply-url", help="Threads 첫 댓글 URL (선택)")
    ap.add_argument("--link-code", action="append", default=[], help="실제 사용된 쿠팡 링크 코드 (여러 번 가능)")
    ap.add_argument("--at", help="발행 시각 ISO (기본: 지금)")
    args = ap.parse_args()

    queue = load_json(QUEUE_PATH)
    items = queue.get("items") or []
    item = None
    if args.id:
        item = next((it for it in items if it.get("id") == args.id), None)
    elif args.date and args.slot:
        item = next((it for it in items if it.get("date") == args.date and it.get("slot") == args.slot), None)
    if item is None:
        print(f"[mark] 대상을 찾을 수 없습니다: id={args.id} date={args.date} slot={args.slot}", file=sys.stderr)
        return 1
    if item.get("status") == "published":
        print(f"[mark] 이미 published 입니다: {item['id']} ({item.get('permalink')}) — 변경 없음")
        return 0

    now = dt.datetime.now(KST) if not args.at else dt.datetime.fromisoformat(args.at)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    now_kst = now.astimezone(KST).replace(microsecond=0).isoformat()
    now_utc = now.astimezone(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    codes = list(args.link_code) or list(item.get("link_codes") or [])

    item["status"] = "published"
    item["permalink"] = args.post_url
    item["reply_permalink"] = args.reply_url
    item["published_at"] = now_utc
    item["published_at_kst"] = now_kst
    item["publish_channel"] = "external"
    item["link_codes_used"] = codes
    item["note"] = (item.get("note", "") + " · " if item.get("note") else "") + \
        "외부(브라우저 등) 발행분을 mark_published.py 로 반영"
    save_json(QUEUE_PATH, queue)

    used_doc = load_json(USED_PATH, {"links": {}}) or {"links": {}}
    used = used_doc.setdefault("links", {})
    links_doc = load_json(LINKS_PATH, {"links": []}) or {"links": []}
    links = {l.get("code"): l for l in links_doc.get("links", [])}
    changed_links = False
    for code in codes:
        meta = links.get(code) or {}
        used[code] = {
            "url": meta.get("url") or f"https://link.coupang.com/a/{code}",
            "label": meta.get("label") or (used.get(code) or {}).get("label") or "",
            "used_at": now_kst,
            "post_url": args.post_url,
            "reply_url": args.reply_url,
            "queue_id": item["id"],
            "title": f"{item.get('date')} {item.get('slot')} · {item.get('title')}",
            "source": "mark_published.py",
        }
        if code in links and links[code].get("status") == "available":
            links[code]["status"] = "used"
            links[code]["used_at"] = now_kst
            links[code]["used_in"] = item["id"]
            links[code]["post_url"] = args.post_url
            changed_links = True
    used_doc["updated_at"] = now_kst
    save_json(USED_PATH, used_doc)
    if changed_links:
        links_doc["updated_at"] = now_kst
        save_json(LINKS_PATH, links_doc)

    pending = sum(1 for it in items if it.get("status") == "pending")
    print(f"[mark] {item['id']} → published ({args.post_url}) · 링크 기록 {codes or '없음'} · 남은 대기 {pending}편")
    return 0


if __name__ == "__main__":
    sys.exit(main())
