#!/usr/bin/env python3
"""모의 Threads API 서버로 publish_samal.py 를 검증하는 테스트.

실행:
    python3 -m unittest scripts/test_publish_samal.py -v
    (또는 work/samal-auto 에서) python3 scripts/test_publish_samal.py -v

실제 Threads API·실제 data/ 파일은 건드리지 않는다:
  - 작업 폴더 전체를 임시 디렉터리로 복사한 뒤 그 안에서 스크립트를 실행
  - SAMAL_THREADS_API_BASE 를 로컬 모의 HTTP 서버로 덮어씀
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

WORK_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT_REL = os.path.join("scripts", "publish_samal.py")


class MockThreadsHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # 조용히
        pass

    def _send_json(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        self.server.calls.append({"method": "GET", "path": u.path, "query": q})
        ident = [p for p in u.path.split("/") if p][-1]
        fields = (q.get("fields") or [""])[0]
        if "permalink" in fields:
            self._send_json({"permalink": f"https://www.threads.com/@samal_lab/post/{ident}"})
        else:
            status = self.server.status_plan.pop(0) if self.server.status_plan else "FINISHED"
            self._send_json({"id": ident, "status": status})

    def _parse_payload(self, raw: str) -> dict:
        ctype = self.headers.get("Content-Type", "")
        if "json" in ctype:
            return json.loads(raw or "{}")
        out = {}
        for k, v in parse_qs(raw, keep_blank_values=True).items():
            out[k] = v[0] if len(v) == 1 else v
        return out

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        u = urlparse(self.path)
        if u.path == "/webhook":
            payload = self._parse_payload(raw)
            self.server.webhooks.append(payload)
            self.server.calls.append({"method": "POST", "path": u.path, "payload": payload})
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
            return

        payload = self._parse_payload(raw)
        self.server.calls.append({"method": "POST", "path": u.path, "payload": payload})
        parts = [p for p in u.path.split("/") if p]
        if parts and parts[-1] == "threads":
            self.server.seq += 1
            cid = f"c{self.server.seq}"
            self.server.containers[cid] = payload
            self._send_json({"id": cid})
        elif parts and parts[-1] == "threads_publish":
            creation_id = payload.get("creation_id")
            self.server.seq += 1
            pid = f"p{self.server.seq}"
            self.server.posts[pid] = creation_id
            self._send_json({"id": pid})
        else:
            self._send_json({"error": "unknown endpoint"}, 404)


class PublishSamalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), MockThreadsHandler)
        cls.port = cls.server.server_address[1]
        cls.server.calls = []
        cls.server.webhooks = []
        cls.server.containers = {}
        cls.server.posts = {}
        cls.server.seq = 0
        cls.server.status_plan = []
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.server.calls.clear()
        self.server.webhooks.clear()
        self.server.containers.clear()
        self.server.posts.clear()
        self.server.seq = 0
        self.server.status_plan = []
        self.tmp = tempfile.mkdtemp(prefix="samal_test_")
        self.app = os.path.join(self.tmp, "samal-auto")
        shutil.copytree(WORK_DIR, self.app, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git", ".github"))
        self.api_base = f"http://127.0.0.1:{self.port}/v1.0"
        self.webhook_url = f"http://127.0.0.1:{self.port}/webhook"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers -------------------------------------------------------------
    def _run(self, args=None, *, tokens=True, webhook=False, extra_env=None):
        env = {k: v for k, v in os.environ.items()
               if k not in ("SAMAL_THREADS_USER_ID", "SAMAL_THREADS_ACCESS_TOKEN", "SLACK_WEBHOOK_URL")}
        env["SAMAL_THREADS_API_BASE"] = self.api_base
        if tokens:
            env["SAMAL_THREADS_USER_ID"] = "1122334455"
            env["SAMAL_THREADS_ACCESS_TOKEN"] = "test-token"
        if webhook:
            env["SLACK_WEBHOOK_URL"] = self.webhook_url
        if extra_env:
            env.update(extra_env)
        cmd = [sys.executable, os.path.join(self.app, SCRIPT_REL)] + list(args or [])
        return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120, cwd=self.app)

    def _queue(self):
        with open(os.path.join(self.app, "data", "queue.json"), encoding="utf-8") as f:
            return json.load(f)

    def _save_queue(self, q):
        with open(os.path.join(self.app, "data", "queue.json"), "w", encoding="utf-8") as f:
            json.dump(q, f, ensure_ascii=False, indent=2)

    def _links(self):
        with open(os.path.join(self.app, "data", "links.json"), encoding="utf-8") as f:
            return json.load(f)

    def _used(self):
        with open(os.path.join(self.app, "state", "used_links.json"), encoding="utf-8") as f:
            return json.load(f)

    def _item(self, q, item_id):
        return next(it for it in q["items"] if it["id"] == item_id)

    def _post_calls(self):
        return [c for c in self.server.calls if c["method"] == "POST" and c["path"] != "/webhook"]

    # tests ---------------------------------------------------------------
    def test_01_missing_env_is_skipped(self):
        before = self._queue()
        p = self._run(["--now", "2026-12-23T11:30:00+09:00"], tokens=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("skipped", p.stdout)
        self.assertIn("SAMAL_THREADS_USER_ID", p.stdout)
        self.assertEqual(self.server.calls, [])
        self.assertEqual(self._queue(), before)          # 파일 변경 없음
        self.assertFalse(os.path.exists(os.path.join(self.app, "output", "publish-log.jsonl")))

    def test_02_publish_body_and_first_comment(self):
        p = self._run(["--now", "2026-12-23T11:30:00+09:00"], webhook=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

        posts = self._post_calls()
        # 1) 본문 컨테이너 → 2) publish → 3) 첫 댓글 컨테이너 → 4) publish
        self.assertEqual([c["path"].split("/")[-1] for c in posts],
                         ["threads", "threads_publish", "threads", "threads_publish"])
        body_payload = posts[0]["payload"]
        self.assertEqual(body_payload["media_type"], "TEXT")
        self.assertTrue(body_payload["text"].startswith("이 글은 쿠팡 파트너스 활동으로 수수료를 받을 수 있습니다.\n\n"))
        self.assertNotIn("link.coupang.com", body_payload["text"])
        self.assertLessEqual(len(body_payload["text"]), 500)
        body_post_id = posts[1]["payload"]["creation_id"]  # creation_id == 본문 컨테이너 id

        reply_payload = posts[2]["payload"]
        self.assertEqual(reply_payload["media_type"], "TEXT")
        self.assertEqual(reply_payload["reply_to_id"], "p2")   # 게시된 본문 post id(p2)에 답글
        self.assertEqual(posts[1]["payload"]["creation_id"], "c1")
        self.assertIn("https://link.coupang.com/a/", reply_payload["text"])
        # 원고의 중복 링크(jEBvviGd7k, jEBwzv8yEm)는 쓰지 않고 미사용 링크로 자동 교체
        self.assertNotIn("jEBvviGd7k", reply_payload["text"])
        self.assertNotIn("jEBwzv8yEm", reply_payload["text"])
        self.assertIn("jHE57c8bW8", reply_payload["text"])

        # 상태 기록
        q = self._queue()
        it = self._item(q, "2026-12-23-1130")
        self.assertEqual(it["status"], "published")
        self.assertTrue(it["permalink"].startswith("https://www.threads.com/@samal_lab/post/"))
        self.assertEqual(it["link_codes_used"], ["jHE57c8bW8"])
        self.assertTrue(it.get("link_replacements"))
        self.assertEqual(it["reply_post_id"] is not None, True)

        used = self._used()["links"]
        self.assertIn("jHE57c8bW8", used)
        self.assertEqual(used["jHE57c8bW8"]["queue_id"], "2026-12-23-1130")
        self.assertEqual(used["jHE57c8bW8"]["post_url"], it["permalink"])
        self.assertIn("jEzT84D2Iu", used)  # 기존 이력 유지

        links = {l["code"]: l for l in self._links()["links"]}
        self.assertEqual(links["jHE57c8bW8"]["status"], "used")
        self.assertEqual(links["jHE57c8bW8"]["used_in"], "2026-12-23-1130")

        with open(os.path.join(self.app, "output", "publish-log.jsonl"), encoding="utf-8") as f:
            entries = [json.loads(line) for line in f if line.strip()]
        published = [e for e in entries if e.get("event") == "published"]
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0]["item_id"], "2026-12-23-1130")
        self.assertEqual(published[0]["link_codes_used"], ["jHE57c8bW8"])

        # Slack 웹훅 알림
        self.assertTrue(self.server.webhooks, "SLACK_WEBHOOK_URL 이 있으면 성공 알림을 보내야 한다")
        self.assertIn("발행 완료", self.server.webhooks[0]["text"])
        self.assertIn(it["permalink"], self.server.webhooks[0]["text"])

    def test_03_one_publish_per_slot(self):
        # 1회차: 11:30 슬롯 발행
        p1 = self._run(["--now", "2026-12-23T11:30:00+09:00"])
        self.assertEqual(p1.returncode, 0, p1.stdout + p1.stderr)
        n_calls = len(self.server.calls)
        # 2회차: 같은 시각 재실행 → 13:00 슬롯 전이므로 아무것도 발행하지 않음
        p2 = self._run(["--now", "2026-12-23T11:45:00+09:00"])
        self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
        self.assertEqual(len(self.server.calls), n_calls)
        self.assertIn("발행할 슬롯이 아닙니다", p2.stdout)
        self.assertEqual(self._item(self._queue(), "2026-12-23-1130")["status"], "published")
        self.assertEqual(self._item(self._queue(), "2026-12-23-1300")["status"], "pending")

    def test_04_duplicate_link_auto_replaced_and_recorded(self):
        # 12/23 14:30: 원고 링크 jEBv033cyW(미사용) + jEBjonZ0XB(이미 사용) → 뒤엣것만 교체
        p = self._run(["--now", "2026-12-23T14:30:00+09:00", "--item", "2026-12-23-1430"])
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        reply = self._post_calls()[2]["payload"]["text"]
        self.assertIn("jEBv033cyW", reply)
        self.assertNotIn("jEBjonZ0XB", reply)
        q = self._queue()
        it = self._item(q, "2026-12-23-1430")
        self.assertEqual(it["link_codes_used"], ["jEBv033cyW", "jHE9QlMEiy"])
        self.assertEqual(it["link_replacements"], [{"dropped": "jEBjonZ0XB", "with": "jHE9QlMEiy"}])
        used = self._used()["links"]
        for code in ("jEBv033cyW", "jHE9QlMEiy"):
            self.assertIn(code, used)
            self.assertEqual(used[code]["queue_id"], "2026-12-23-1430")
        links = {l["code"]: l for l in self._links()["links"]}
        self.assertEqual(links["jHE9QlMEiy"]["status"], "used")

    def test_05_body_with_coupang_link_is_rejected(self):
        q = self._queue()
        it = self._item(q, "2026-12-23-1300")
        it["text"] = it["text"] + "\nhttps://link.coupang.com/a/jEBkAjEBno"
        self._save_queue(q)
        p = self._run(["--now", "2026-12-23T13:00:00+09:00", "--item", "2026-12-23-1300"])
        self.assertEqual(p.returncode, 1)
        self.assertIn("쿠팡파트너스 링크", p.stdout)
        self.assertEqual(self.server.calls, [])
        self.assertEqual(self._item(self._queue(), "2026-12-23-1300")["status"], "pending")

    def test_06_body_over_500_chars_is_rejected(self):
        q = self._queue()
        it = self._item(q, "2026-12-23-1300")
        it["text"] = it["text"] + "가" * 400
        self._save_queue(q)
        p = self._run(["--now", "2026-12-23T13:00:00+09:00", "--item", "2026-12-23-1300"])
        self.assertEqual(p.returncode, 1)
        self.assertIn("500자", p.stdout)
        self.assertEqual(self.server.calls, [])

    def test_07_disclaimer_auto_inserted_when_missing(self):
        q = self._queue()
        it = self._item(q, "2026-12-23-1300")
        lines = it["text"].split("\n")
        self.assertEqual(lines[0], "이 글은 쿠팡 파트너스 활동으로 수수료를 받을 수 있습니다.")
        it["text"] = "\n".join(lines[2:])            # 대가성 문구 줄 삭제
        self._save_queue(q)
        p = self._run(["--now", "2026-12-23T13:00:00+09:00", "--item", "2026-12-23-1300"])
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("자동 삽입", p.stdout)
        posted = self._post_calls()[0]["payload"]["text"]
        self.assertTrue(posted.startswith("이 글은 쿠팡 파트너스 활동으로 수수료를 받을 수 있습니다.\n\n"))
        self.assertTrue(self._item(self._queue(), "2026-12-23-1300")["disclaimer_auto_inserted"])

    def test_08_question_comment_without_link(self):
        # 12/24 07:00: QA 교체표로 링크 없는 글 + 질문 첫 댓글(링크 없음)
        p = self._run(["--now", "2026-12-24T07:00:00+09:00", "--item", "2026-12-24-0700"])
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        posts = self._post_calls()
        self.assertEqual(len(posts), 4)
        reply = posts[2]["payload"]
        self.assertEqual(reply["text"], "아직 선물 못 산 분 손 🙋")
        self.assertNotIn("link.coupang.com", reply["text"])
        it = self._item(self._queue(), "2026-12-24-0700")
        self.assertEqual(it["link_codes_used"], [])
        self.assertNotIn("선물 마켓 기획전은 오늘까지예요.", posts[0]["payload"]["text"])

    def test_09_commentless_post_publishes_only_body(self):
        # 12/27 07:00: 링크 없음 · 첫 댓글 없음
        p = self._run(["--now", "2026-12-27T07:00:00+09:00", "--item", "2026-12-27-0700"])
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        posts = self._post_calls()
        self.assertEqual([c["path"].split("/")[-1] for c in posts], ["threads", "threads_publish"])
        it = self._item(self._queue(), "2026-12-27-0700")
        self.assertEqual(it["link_codes_used"], [])
        self.assertIsNone(it.get("reply_post_id"))

    def test_10_stale_items_expire_and_next_fresh_publishes(self):
        q = self._queue()
        q["items"].insert(0, {
            "id": "2026-12-20-0700", "date": "2026-12-20", "slot": "07:00",
            "slot_kst": "2026-12-20T07:00:00+09:00", "category": "정보", "title": "오래된 원고",
            "topic": "food", "text": "이 글은 쿠팡 파트너스 활동으로 수수료를 받을 수 있습니다.\n\n옛 원고",
            "comment": None, "link_codes": [], "status": "pending",
        })
        self._save_queue(q)
        p = self._run(["--now", "2026-12-23T11:30:00+09:00"])
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        q2 = self._queue()
        self.assertEqual(self._item(q2, "2026-12-20-0700")["status"], "expired")
        self.assertEqual(self._item(q2, "2026-12-23-1130")["status"], "published")

    def test_11_dry_run_makes_no_changes(self):
        q_before = self._queue()
        used_before = self._used()
        p = self._run(["--dry-run", "--now", "2026-12-23T11:30:00+09:00"])
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("DRY-RUN 선택: 2026-12-23-1130", p.stdout)
        self.assertIn("----- 본문", p.stdout)
        self.assertIn("----- 첫 댓글 -----", p.stdout)
        self.assertEqual(self.server.calls, [])
        self.assertEqual(self._queue(), q_before)
        self.assertEqual(self._used(), used_before)
        self.assertFalse(os.path.exists(os.path.join(self.app, "output", "publish-log.jsonl")))

    def test_12_low_queue_warning_and_webhook(self):
        q = self._queue()
        # 대기 원고를 1편만 남김
        for it in q["items"]:
            if it["status"] == "pending" and it["id"] != "2026-12-23-1130":
                it["status"] = "expired"
        self._save_queue(q)
        p = self._run(["--now", "2026-12-23T11:30:00+09:00"], webhook=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("경고", p.stdout)
        texts = "\n".join(w.get("text", "") for w in self.server.webhooks)
        self.assertIn("대기열 보충 필요", texts)

    def test_13_check_mode_validates_queue(self):
        p = self._run(["--check"])
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("대기 원고 57편", p.stdout)
        self.assertNotIn("FAIL", p.stdout)

    def test_14_mark_published_marks_external_publish(self):
        # 브라우저 scheduled-action 이 이미 올린 슬롯을 queue/used_links 에 반영
        cmd = [sys.executable, os.path.join(self.app, "scripts", "mark_published.py"),
               "--id", "2026-12-23-1130",
               "--post-url", "https://www.threads.com/@samal_lab/post/EXT1",
               "--reply-url", "https://www.threads.com/@samal_lab/post/EXT2",
               "--link-code", "jHE57c8bW8"]
        r = subprocess.run(cmd, capture_output=True, text=True, cwd=self.app, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        it = self._item(self._queue(), "2026-12-23-1130")
        self.assertEqual(it["status"], "published")
        self.assertEqual(it["permalink"], "https://www.threads.com/@samal_lab/post/EXT1")
        self.assertEqual(it["publish_channel"], "external")
        self.assertIn("jHE57c8bW8", self._used()["links"])
        links = {l["code"]: l for l in self._links()["links"]}
        self.assertEqual(links["jHE57c8bW8"]["status"], "used")
        # 그 다음 실행(11:30)은 다음 슬롯이 아직 아니므로 아무것도 발행하지 않는다
        p = self._run(["--now", "2026-12-23T11:35:00+09:00"])
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.server.calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
