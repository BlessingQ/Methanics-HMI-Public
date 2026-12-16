# -*- coding: utf-8 -*-
"""methanics_pull.py 시험 — 가짜 장비 서버(http.server)를 스레드로 띄워 장비 경로 · 웹훅 서명을 흉내 낸다.

    cd tools && python -m unittest -v test_methanics_pull
    (저장소 맨 위에서: python -m unittest discover -s tools -v)
"""
from __future__ import annotations

import base64
import collections
import contextlib
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import methanics_pull as mp  # noqa: E402

DEVICE = "MTX-0001"
KEY = "mtx_testkey_0123456789"
CODE = "123456"

# 내보내기 스키마 v1 의 일부 — 같은 표 이름 · 기본 키 · 뷰 꼴
DDL = [
    "CREATE TABLE export_meta (\n  key TEXT PRIMARY KEY,\n  value TEXT\n);",
    "CREATE TABLE export_columns (\n  table_name TEXT,\n  column_name TEXT,\n  type TEXT,\n  unit TEXT,\n  description_ko TEXT,\n"
    "  description_en TEXT,\n  code_set TEXT,\n  PRIMARY KEY (table_name, column_name)\n);",
    "CREATE TABLE export_codes (\n  code_set TEXT,\n  value TEXT,\n  bit INTEGER,\n  name TEXT,\n  description_ko TEXT,\n"
    "  description_en TEXT,\n  PRIMARY KEY (code_set, value)\n);",
    "CREATE TABLE raw_1s (\n  ts INTEGER PRIMARY KEY,\n  state TEXT,\n  visit_id TEXT,\n  ch4_ppm REAL,\n  co2_ppm REAL,\n  q_stp REAL\n);",
    "CREATE TABLE minute_1m (\n  ts_ms INTEGER PRIMARY KEY,\n  mode TEXT,\n  ch4 REAL,\n  n INTEGER\n);",
    "CREATE TABLE visit (\n  record_key TEXT PRIMARY KEY,\n  start_ms INTEGER,\n  end_ms INTEGER,\n  ch4_g_d REAL,\n  valid INTEGER,\n"
    "  photo_ref TEXT\n);",
    "CREATE TABLE daily (\n  day TEXT PRIMARY KEY,\n  day_start_ms INTEGER,\n  rev INTEGER,\n  visits INTEGER\n);",
    "CREATE TABLE recovery_release (\n  recovery_key TEXT,\n  seq INTEGER,\n  start_ms INTEGER,\n  PRIMARY KEY (recovery_key, seq)\n);",
    "CREATE TABLE alarm (\n  record_key TEXT PRIMARY KEY,\n  code TEXT,\n  start_ms INTEGER,\n  end_ms INTEGER\n);",
    "CREATE TABLE photo (\n  visit_id TEXT,\n  seq INTEGER,\n  taken_ms INTEGER,\n  kind TEXT,\n  file TEXT PRIMARY KEY,\n  bytes INTEGER,\n"
    "  representative INTEGER,\n  on_device INTEGER\n);",
    "CREATE INDEX ix_visit_start ON visit (start_ms);",
    "CREATE INDEX ix_photo_visit ON photo (visit_id);",
    "CREATE VIEW v_raw_1s AS\nSELECT datetime(ts, 'unixepoch') AS time_utc, datetime(ts, 'unixepoch', (SELECT value FROM export_meta WHERE key = "
    "'utc_offset_min') || ' minutes') AS time_local, * FROM raw_1s;",
]


def day_ms(day):
    y, m, d = map(int, day.split("-"))
    import calendar
    return calendar.timegm((y, m, d, 0, 0, 0)) * 1000


def build_day_db(path, day, version="v", complete=True, raw=5, visits=2, extra_visit_keys=(), photos=(), offset="360"):
    """하루 파일 하나 (앱 buildDay 와 같은 표 이름 · export_meta 키)."""
    if os.path.exists(path):
        os.remove(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path)
    for s in DDL:
        con.execute(s)
    start = day_ms(day)
    con.executemany("INSERT INTO export_columns VALUES (?,?,?,?,?,?,?)", [
        ("raw_1s", "ts", "INTEGER", "s", "시각", "Time", None),
        ("raw_1s", "ch4_ppm", "REAL", "ppm", "CH4", "CH4", None),
        ("visit", "record_key", "TEXT", "", "방문 키", "Visit key", None),
    ])
    con.executemany("INSERT INTO export_codes VALUES (?,?,?,?,?,?)", [
        ("state", "RUN", None, "RUN", "운전", "Run"),
        ("state", "IDLE", None, "IDLE", "대기", "Idle"),
    ])
    con.executemany("INSERT INTO raw_1s VALUES (?,?,?,?,?,?)",
                    [(start // 1000 + i, "RUN", None, 500.0 + i, 800.0, 25.0) for i in range(raw)])
    con.executemany("INSERT INTO minute_1m VALUES (?,?,?,?)", [(start + i * 60000, "RUN", 500.0, 60) for i in range(max(1, raw // 60 + 1))])
    keys = ["%s-%sT0%d0000-%d" % (DEVICE, day.replace("-", ""), i, i + 1) for i in range(visits)] + list(extra_visit_keys)
    con.executemany("INSERT INTO visit VALUES (?,?,?,?,?,?)",
                    [(k, start + i * 3600000, start + i * 3600000 + 300000, 250.0, 1, None) for i, k in enumerate(keys)])
    con.execute("INSERT INTO daily VALUES (?,?,?,?)", (day, start, 1, len(keys)))
    con.execute("INSERT INTO recovery_release VALUES (?,?,?)", ("%s-REC-%s" % (DEVICE, day), 1, start))
    con.execute("INSERT INTO alarm VALUES (?,?,?,?)", ("%s-FLOW_LOW-%s" % (DEVICE, day), "FLOW_LOW", start + 1000, None))
    for i, name in enumerate(photos):
        con.execute("INSERT INTO photo VALUES (?,?,?,?,?,?,?,?)", (keys[0] if keys else "", i, start + i, "visit", day.replace("-", "") + "/" + name, 100, 1 if i == 0 else 0, 1))
    rows = {t: con.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
            for t in ("raw_1s", "minute_1m", "visit", "daily", "recovery_release", "alarm", "photo")}
    meta = {
        "format": "methanics-export", "export_schema_version": "1.0", "device_id": DEVICE, "site_id": "SITE-1", "app_version": "0.4.0",
        "algo_ver": "3", "source_db_version": "10", "timezone": "Asia/Bishkek", "created_utc_ms": str(int(time.time() * 1000)),
        "file_kind": "day", "utc_offset_min": offset, "day_local": day, "from_utc_ms": str(start), "to_utc_ms": str(start + 86400000),
        "complete": "1" if complete else "0", "day_version": version,
    }
    meta.update({"rows." + k: str(v) for k, v in rows.items()})
    con.executemany("INSERT INTO export_meta VALUES (?,?)", list(meta.items()))
    con.commit()
    con.close()


class FakeDevice:
    """장비 로컬 데이터 서버 흉내 (실제 API v1 의 경로 · 머리글 · 오류 JSON)."""

    def __init__(self, work):
        self.work = work
        self.simulation = False
        self.simulation_info_ok = False  # info 는 된다고 하는데 파일 경로가 503 (옛 판 흉내)
        self.blocked = False
        self.busy_once = set()  # 이 경로는 한 번 503 busy
        self.corrupt = collections.Counter()  # 날 → 남은 「틀린 SHA」 횟수
        self.device_id = DEVICE
        self.photo_error = {}  # 사진 이름 → HTTP 상태 (목록에는 있는데 못 주는 사진)
        self.dictionary_name = "데이터사전_v1.md"
        self.days = collections.OrderedDict()
        self.photos = {}  # 날 → [{name, data, rep, on_device}]
        self.requests = []
        self.gzipped = 0
        self.webhook = None
        self.secret = "s3cr3t-" + hashlib.sha256(os.urandom(8)).hexdigest()[:16]
        self.records = b"SQLite format 3\x00records-" + os.urandom(64)
        self.dictionary = "# 메타닉스 내보내기 데이터 사전 v1.0\n".encode("utf-8")
        self._lock = threading.Lock()

    # ── 데이터

    def set_day(self, day, version, complete=True, visits=2, photos=()):
        path = os.path.join(self.work, "src", day + ".sqlite")
        build_day_db(path, day, version, complete, visits=visits, photos=[p["name"] for p in photos])
        with open(path, "rb") as f:
            data = f.read()
        self.days[day] = {"version": version, "complete": complete, "data": data, "visits": visits}
        self.photos[day] = list(photos)

    def day_requests(self, day=None):
        return [r for r in self.requests if r[0] == "GET" and r[1].startswith("/api/v1/day/") and (day is None or day in r[1])]

    # ── 서버

    def start(self):
        dev = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                dev.handle(self, "GET")

            def do_PUT(self):
                dev.handle(self, "PUT")

            def do_POST(self):
                dev.handle(self, "POST")

            def do_DELETE(self):
                dev.handle(self, "DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def _json(self, h, status, body, headers=None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        h.send_response(status)
        h.send_header("Content-Type", "application/json; charset=utf-8")
        h.send_header("Content-Length", str(len(data)))
        h.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            h.send_header(k, v)
        h.end_headers()
        h.wfile.write(data)

    def _file(self, h, data, headers, ctype="application/vnd.sqlite3", gz_ok=True):
        body = data
        if gz_ok and "gzip" in (h.headers.get("Accept-Encoding") or ""):
            body = gzip.compress(data)
            headers = dict(headers, **{"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
            self.gzipped += 1
        h.send_response(200)
        h.send_header("Content-Type", ctype)
        h.send_header("Content-Length", str(len(body)))
        for k, v in headers.items():
            h.send_header(k, v)
        h.end_headers()
        h.wfile.write(body)

    def handle(self, h, method):
        u = urllib.parse.urlsplit(h.path)
        path, qs = u.path, urllib.parse.parse_qs(u.query)
        with self._lock:
            self.requests.append((method, h.path, dict(h.headers.items())))
        if self.blocked:
            return self._json(h, 429, {"error": "blocked", "retry_after_s": 120}, {"Retry-After": "120"})
        auth = None
        if h.headers.get("X-Api-Key"):
            if h.headers.get("X-Api-Key") != KEY:
                return self._json(h, 401, {"error": "bad_key"})
            auth = "key"
        elif h.headers.get("Authorization"):
            m = re.match(r"Basic\s+(\S+)", h.headers.get("Authorization"))
            user_pass = base64.b64decode(m.group(1)).decode() if m else ""
            if user_pass != "data:" + CODE:
                return self._json(h, 401, {"error": "bad_code"})
            auth = "code"
        else:
            return self._json(h, 401, {"error": "auth_required"})
        if path in self.busy_once:
            self.busy_once.discard(path)
            return self._json(h, 503, {"error": "busy", "max_requests": 4}, {"Retry-After": "5"})

        files_503 = self.simulation or self.simulation_info_ok
        sim = {"error": "no_database", "reason": "simulation", "detail": "simulation"}

        if path == "/api/v1/info":
            return self._json(h, 200, {
                "format": "methanics-export", "api": 1, "device_id": self.device_id, "site_id": "SITE-1", "app_version": "0.4.0",
                "export_schema": "1.0", "timezone": "Asia/Bishkek", "utc_offset_min": 360, "device_utc_ms": int(time.time() * 1000),
                "time_synced": True, "mode": "always_on" if auth == "key" else "temporary", "auth": auth,
                "key_name": "test" if auth == "key" else None, "auto_off_utc_ms": None,
                "files_available": not self.simulation, "files_unavailable": "simulation" if self.simulation else None,
                "first_day": next(iter(self.days), None), "last_day": next(reversed(self.days), None) if self.days else None,
                "limits": {"max_requests": 4, "max_streams": 4, "auth_fails": 5, "block_s": 300},
            })
        if path == "/api/v1/days":
            if files_503:
                return self._json(h, 503, sim)
            since = (qs.get("since") or [None])[0]
            out = []
            for day, d in self.days.items():
                if since and day < since:
                    continue
                out.append({
                    "day": day, "day_version": d["version"], "complete": d["complete"], "from_utc_ms": day_ms(day),
                    "to_utc_ms": day_ms(day) + 86400000, "utc_offset_min": 360, "raw_rows": 5, "last_ts": None,
                    "visits": d["visits"], "photos": len(self.photos.get(day, [])), "daily_rev": 1, "estimated_bytes": len(d["data"]),
                    "file": "days/%s/%s_%s_x1.sqlite" % (day[:7], DEVICE, day), "url": "/api/v1/day/%s.sqlite" % day,
                })
            return self._json(h, 200, {"device_id": DEVICE, "since": since, "days": out})
        m = re.match(r"^/api/v1/day/(\d{4}-\d{2}-\d{2})\.sqlite$", path)
        if m:
            if files_503:
                return self._json(h, 503, sim)
            d = self.days.get(m.group(1))
            if d is None:
                return self._json(h, 404, {"error": "future_day"})
            inm = h.headers.get("If-None-Match")
            if inm and d["version"] in [t.strip().strip('"') for t in inm.split(",")]:
                h.send_response(304)
                h.send_header("ETag", '"%s"' % d["version"])
                h.send_header("Content-Length", "0")
                h.end_headers()
                return
            sha = hashlib.sha256(d["data"]).hexdigest()
            if self.corrupt[m.group(1)] > 0:
                self.corrupt[m.group(1)] -= 1
                sha = "0" * 64
            return self._file(h, d["data"], {
                "ETag": '"%s"' % d["version"], "X-Content-SHA256": sha, "X-Day-Complete": "1" if d["complete"] else "0",
                "Content-Disposition": 'attachment; filename="%s_%s_x1.sqlite"' % (DEVICE, m.group(1)), "Cache-Control": "no-cache",
            })
        if path == "/api/v1/records.sqlite":
            if files_503:
                return self._json(h, 503, sim)
            return self._file(h, self.records, {
                "X-Content-SHA256": hashlib.sha256(self.records).hexdigest(),
                "Content-Disposition": 'attachment; filename="%s_records_x1.sqlite"' % DEVICE,
            })
        if path == "/api/v1/dictionary":
            return self._file(h, self.dictionary, {
                "Content-Disposition": "inline; filename=\"data_dictionary_v1.md\"; filename*=UTF-8''%s" % urllib.parse.quote(self.dictionary_name),
            }, ctype="text/markdown; charset=utf-8", gz_ok=False)
        m = re.match(r"^/api/v1/photos/(\d{4}-\d{2}-\d{2})$", path)
        if m:
            if files_503:
                return self._json(h, 503, sim)
            day = m.group(1)
            lst = []
            for i, p in enumerate(self.photos.get(day, [])):
                on = p.get("on_device", True)
                lst.append({
                    "file": day.replace("-", "") + "/" + p["name"], "visit_id": "V", "seq": i, "taken_ms": day_ms(day) + i, "kind": "visit",
                    "bytes": len(p["data"]) if on else None, "representative": bool(p.get("rep")), "on_device": on, "name": p["name"],
                    "path": "photos/%s/%s" % (day, p["name"]), "url": ("/api/v1/photos/%s/%s" % (day, p["name"])) if on else None,
                })
            return self._json(h, 200, {"day": day, "count": len(lst), "photos": lst})
        m = re.match(r"^/api/v1/photos/(\d{4}-\d{2}-\d{2})/([^/]+)$", path)
        if m:
            if m.group(2) in self.photo_error:
                return self._json(h, self.photo_error[m.group(2)], {"error": "no_photo" if self.photo_error[m.group(2)] == 404 else "internal"})
            for p in self.photos.get(m.group(1), []):
                if p["name"] == m.group(2) and p.get("on_device", True):
                    return self._file(h, p["data"], {"Content-Disposition": 'inline; filename="%s"' % p["name"]}, ctype="image/jpeg", gz_ok=False)
            return self._json(h, 404, {"error": "no_photo"})
        if path == "/api/v1/now":
            return self._json(h, 200, self.tick(0))
        if path == "/api/v1/stream":
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream; charset=utf-8")
            h.send_header("Cache-Control", "no-cache")
            h.end_headers()
            h.wfile.write(b"retry: 3000\n\n")
            for i in range(3):
                h.wfile.write(("data: %s\n\n" % json.dumps(self.tick(i))).encode("utf-8"))
                h.wfile.flush()
            return
        if path == "/api/v1/webhook":
            if auth != "key":
                return self._json(h, 403, {"error": "key_required"})
            if method == "PUT":
                n = int(h.headers.get("Content-Length") or 0)
                body = json.loads(h.rfile.read(n).decode("utf-8"))
                url = body.get("url", "")
                if not url.startswith("http://"):
                    return self._json(h, 400, {"error": "bad_url"})
                events = body.get("events") or list(mp.WEBHOOK_EVENTS)
                self.webhook = {"url": url, "events": events}
                return self._json(h, 200, {"key_id": "abcd1234", "key_name": "test", "url": url, "events": events,
                                           "created_utc_ms": 1, "last_delivery": None, "queued": 0, "secret": self.secret})
            if method == "DELETE":
                self.webhook = None
                h.send_response(204)
                h.send_header("Content-Length", "0")
                h.end_headers()
                return
            if self.webhook is None:
                return self._json(h, 404, {"error": "no_webhook"})
            return self._json(h, 200, dict(self.webhook, key_id="abcd1234", key_name="test"))
        if path == "/api/v1/webhook/test" and method == "POST":
            n = int(h.headers.get("Content-Length") or 0)
            h.rfile.read(n)
            if self.webhook is None:
                return self._json(h, 404, {"error": "no_webhook"})
            status, err = self.send_hook("ping", {"device_id": DEVICE, "site_id": "SITE-1"})
            ok = status is not None and 200 <= status < 300
            return self._json(h, 200, {"ok": ok, "result": {"event": "ping", "ok": ok, "status": status, "error": err, "attempt": 1}})
        return self._json(h, 404, {"error": "not_found"})

    def tick(self, i):
        return {"device_id": DEVICE, "ts": 1765700000 + i, "state": "RUN", "visit_id": None, "cal_ver": 3, "ch4_raw": 501.0,
                "ch4_ppm": 500.25 + i, "co2_raw": 801.0, "co2_ppm": 800.5, "q_stp": 25.31, "pipe_t": 12.5, "head": 0,
                "state_since_ms": 1765690000000, "visit": None, "alarms": []}

    def send_hook(self, event, body, secret=None, delivery="d0001"):
        """장비 WebhookSender 처럼 서명해 보낸다."""
        data = json.dumps(dict(body, event=event, delivery_id=delivery, sent_utc_ms=int(time.time() * 1000))).encode("utf-8")
        req = urllib.request.Request(self.webhook["url"], data=data, method="POST", headers={
            "Content-Type": "application/json; charset=utf-8", "User-Agent": "Methanics", "X-Methanics-Event": event,
            "X-Methanics-Delivery": delivery, "X-Methanics-Signature": mp.signature(secret or self.secret, data),
        })
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5) as r:
                return r.status, None
        except urllib.error.HTTPError as e:
            return e.code, "HTTP %d" % e.code
        except OSError as e:
            return None, str(e)


class ListLog(mp.Log):
    def __init__(self):
        super().__init__()
        self.lines = []

    def __call__(self, msg="", err=False):
        self.lines.append(msg)

    def progress(self, msg):
        pass

    def text(self):
        return "\n".join(self.lines)


def wait_for(cond, timeout=30.0):
    """수신기는 200 을 먼저 답하고 일을 넘긴다 — 넘어갈 때까지 기다린다."""
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def jpg(n, seed):
    return (b"\xff\xd8" + bytes([seed % 256]) * (n - 4) + b"\xff\xd9")[:n]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mtx_pull_")
        self.out = os.path.join(self.tmp, "받기")  # 한글 경로도
        self.dev = FakeDevice(self.tmp).start()
        self._sleep = mp._sleep
        mp._sleep = lambda s: None

    def tearDown(self):
        mp._sleep = self._sleep
        self.dev.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    @property
    def root(self):
        return os.path.join(self.out, "METHANICS", DEVICE)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mp.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def pull(self, *extra, auth=("--key", KEY)):
        return self.run_cli("pull", "--host", "127.0.0.1", "--port", str(self.dev.port), *auth, "--out", self.out, *extra)

    def manifest(self):
        with open(os.path.join(self.root, "manifest.json"), encoding="utf-8") as f:
            return json.load(f)

    def standard_days(self):
        self.dev.set_day("2026-12-01", "v1a")
        self.dev.set_day("2026-12-02", "v2a", photos=[
            {"name": "MTX-0001-20261202T010000-1_0.jpg", "data": jpg(1000, 1), "rep": True},
            {"name": "MTX-0001-20261202T010000-1_1.jpg", "data": jpg(500, 2)},
        ])
        self.dev.set_day("2026-12-03", "v3a", complete=False)


class PullTest(Base):
    def test_incremental_pull_304_and_manifest(self):
        self.standard_days()
        code, out, err = self.pull("--photos", "rep")
        self.assertEqual(code, 0, out + err)
        for day in ("2026-12-01", "2026-12-02", "2026-12-03"):
            p = os.path.join(self.root, "days", "2026-12", "%s_%s_x1.sqlite" % (DEVICE, day))
            with open(p, "rb") as f:
                self.assertEqual(f.read(), self.dev.days[day]["data"])
        self.assertTrue(os.path.isfile(os.path.join(self.root, "records", DEVICE + "_records_x1.sqlite")))
        self.assertTrue(os.path.isfile(os.path.join(self.root, "데이터사전_v1.md")))
        self.assertTrue(os.path.isfile(os.path.join(self.root, "photos", "2026-12-02", "MTX-0001-20261202T010000-1_0.jpg")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "photos", "2026-12-02", "MTX-0001-20261202T010000-1_1.jpg")))
        self.assertEqual([r[1] for r in self.dev.requests if r[1].startswith("/api/v1/days")], ["/api/v1/days"])  # 처음은 since 없이
        self.assertGreater(self.dev.gzipped, 0)

        # manifest — 앱 ExportManifest 와 같은 꼴
        m = self.manifest()
        self.assertEqual(list(m.keys()), ["format", "export_schema", "device_id", "site_id", "app_version", "timezone", "updated_utc", "channel", "files"])
        self.assertEqual((m["format"], m["export_schema"], m["device_id"], m["site_id"], m["channel"]), ("methanics-export", 1, DEVICE, "SITE-1", "http"))
        self.assertEqual((m["app_version"], m["timezone"]), ("0.4.0", "Asia/Bishkek"))
        self.assertRegex(m["updated_utc"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        paths = [f["path"] for f in m["files"]]
        self.assertEqual(paths, sorted(paths))
        byp = {f["path"]: f for f in m["files"]}
        d2 = byp["days/2026-12/%s_2026-12-02_x1.sqlite" % DEVICE]
        self.assertEqual(list(d2.keys()), ["path", "bytes", "sha256", "day", "day_version", "complete"])
        self.assertEqual(d2["sha256"], hashlib.sha256(self.dev.days["2026-12-02"]["data"]).hexdigest())
        self.assertEqual((d2["day"], d2["day_version"], d2["complete"], d2["bytes"]), ("2026-12-02", "v2a", True, len(self.dev.days["2026-12-02"]["data"])))
        self.assertIs(byp["days/2026-12/%s_2026-12-03_x1.sqlite" % DEVICE]["complete"], False)
        photo = byp["photos/2026-12-02/MTX-0001-20261202T010000-1_0.jpg"]
        self.assertEqual(photo, {"path": "photos/2026-12-02/MTX-0001-20261202T010000-1_0.jpg", "bytes": 1000})
        rec = byp["records/%s_records_x1.sqlite" % DEVICE]
        self.assertEqual(list(rec.keys()), ["path", "bytes", "sha256"])
        self.assertIn("데이터사전_v1.md", byp)
        with open(os.path.join(self.root, "manifest.json"), "rb") as f:
            raw = f.read()
        self.assertNotIn(b"\r\n", raw)
        self.assertIn("데이터사전".encode("utf-8"), raw)  # ensure_ascii 없이 (장비 앱이 쓰는 manifest 와 같게)

        # 두 번째 — 바뀐 날이 없으면 하루 파일을 요청하지 않음 · since = 마지막 날의 전날
        self.dev.requests.clear()
        code, out, err = self.pull("--photos", "rep")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.dev.day_requests(), [])
        self.assertIn("/api/v1/days?since=2026-12-02", [r[1] for r in self.dev.requests])
        self.assertNotIn("/api/v1/dictionary", [r[1] for r in self.dev.requests])  # 앱 판이 같으면 사전은 그대로

        # 오늘이 마감되어 판이 바뀜 → 그날만 · If-None-Match 에 옛 판
        self.dev.set_day("2026-12-03", "v3b", complete=True)
        self.dev.requests.clear()
        code, out, err = self.pull("--photos", "none")
        self.assertEqual(code, 0, out + err)
        reqs = self.dev.day_requests()
        self.assertEqual([r[1] for r in reqs], ["/api/v1/day/2026-12-03.sqlite"])
        self.assertEqual(reqs[0][2].get("If-None-Match"), '"v3a"')
        d3 = {f["path"]: f for f in self.manifest()["files"]}["days/2026-12/%s_2026-12-03_x1.sqlite" % DEVICE]
        self.assertEqual((d3["day_version"], d3["complete"]), ("v3b", True))

        # 웹훅 day.updated 처럼 목록 밖의 날을 꼭 확인 → 판이 같으면 304 (파일을 다시 받지 않음)
        self.dev.requests.clear()
        code, out, err = self.pull("--since", "2026-12-03", "--day", "2026-12-01", "--photos", "none", "--no-records")
        self.assertEqual(code, 0, out + err)
        reqs = self.dev.day_requests("2026-12-01")
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0][2].get("If-None-Match"), '"v1a"')
        self.assertIn("304", out)

    def test_sha_mismatch_retry_then_ok(self):
        self.standard_days()
        self.dev.corrupt["2026-12-01"] = 1
        code, out, err = self.pull("--photos", "none")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(self.dev.day_requests("2026-12-01")), 2)
        self.assertIn("다시 받습니다", out)
        p = os.path.join(self.root, "days", "2026-12", "%s_2026-12-01_x1.sqlite" % DEVICE)
        with open(p, "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), hashlib.sha256(self.dev.days["2026-12-01"]["data"]).hexdigest())

    def test_sha_mismatch_fail_then_resume(self):
        self.standard_days()
        self.dev.corrupt["2026-12-02"] = 99
        code, out, err = self.pull("--photos", "none", "--retries", "2")
        self.assertEqual(code, mp.EXIT_INTEGRITY, out + err)
        self.assertEqual(len(self.dev.day_requests("2026-12-02")), 3)
        self.assertIn("SHA-256", err)
        day_dir = os.path.join(self.root, "days", "2026-12")
        self.assertEqual(sorted(os.listdir(day_dir)), ["%s_2026-12-01_x1.sqlite" % DEVICE])  # .part 없음 · 뒤 날은 멈춤
        files = {f["path"] for f in self.manifest()["files"]}
        self.assertNotIn("days/2026-12/%s_2026-12-02_x1.sqlite" % DEVICE, files)
        # 고쳐지면 다음 받기가 그날부터 이어 받음 (since = 받은 마지막 날의 전날)
        self.dev.corrupt.clear()
        self.dev.requests.clear()
        code, out, err = self.pull("--photos", "none")
        self.assertEqual(code, 0, out + err)
        self.assertIn("/api/v1/days?since=2026-11-30", [r[1] for r in self.dev.requests])
        self.assertEqual(sorted(os.listdir(day_dir)), ["%s_2026-12-0%d_x1.sqlite" % (DEVICE, i) for i in (1, 2, 3)])

    def test_photos_missing_only(self):
        a, b, c = jpg(1000, 1), jpg(500, 2), jpg(700, 3)
        self.dev.set_day("2026-12-02", "v2a", photos=[
            {"name": "A_0.jpg", "data": a, "rep": True},
            {"name": "B_1.jpg", "data": b},
            {"name": "C_2.jpg", "data": c},
            {"name": "D_3.jpg", "data": b"", "on_device": False},
        ])
        pdir = os.path.join(self.root, "photos", "2026-12-02")
        os.makedirs(pdir)
        with open(os.path.join(pdir, "A_0.jpg"), "wb") as f:
            f.write(a)  # 이미 있음 (크기 같음)
        with open(os.path.join(pdir, "B_1.jpg"), "wb") as f:
            f.write(b"broken")  # 크기가 다름 → 다시
        code, out, err = self.pull("--photos", "all", "--no-records")
        self.assertEqual(code, 0, out + err)
        got = sorted(r[1].rsplit("/", 1)[1] for r in self.dev.requests if re.match(r"^/api/v1/photos/[\d-]+/", r[1]))
        self.assertEqual(got, ["B_1.jpg", "C_2.jpg"])
        for name, data in (("A_0.jpg", a), ("B_1.jpg", b), ("C_2.jpg", c)):
            with open(os.path.join(pdir, name), "rb") as f:
                self.assertEqual(f.read(), data)
        self.assertFalse(os.path.exists(os.path.join(pdir, "D_3.jpg")))
        files = {f["path"]: f for f in self.manifest()["files"]}
        self.assertEqual(files["photos/2026-12-02/B_1.jpg"], {"path": "photos/2026-12-02/B_1.jpg", "bytes": 500})
        self.assertIn("photos/2026-12-02/A_0.jpg", files)
        self.assertNotIn("photos/2026-12-02/D_3.jpg", files)
        self.assertIn("장비에 없는 사진 1", out)
        # 다시 돌리면 아무것도 받지 않음
        self.dev.requests.clear()
        code, out, err = self.pull("--photos", "all", "--no-records", "--since", "2026-12-02")
        self.assertEqual(code, 0, out + err)
        self.assertEqual([r for r in self.dev.requests if re.match(r"^/api/v1/photos/[\d-]+/", r[1])], [])

    def test_photo_failure_is_retried_for_every_day(self):
        days = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]
        for i, day in enumerate(days):
            self.dev.set_day(day, "v%d" % i, photos=[{"name": "P%d.jpg" % i, "data": jpg(300, i), "rep": True}])
        self.dev.photo_error["P0.jpg"] = 500
        code, out, err = self.pull("--no-records")
        self.assertEqual(code, mp.EXIT_FAIL, out + err)
        self.assertEqual(len(self.dev.day_requests()), 4, "사진이 안 돼도 하루 파일은 모두 받는다")
        self.assertEqual(self.manifest()["photos_pending"], days)
        # 사진을 안 받는 실행은 남은 날을 건드리지 않는다
        self.assertEqual(self.pull("--no-records", "--photos", "none")[0], 0)
        self.assertEqual(self.manifest()["photos_pending"], days)
        # 장비가 나아지면 마지막 날의 전날이 아니라 남은 첫 날부터 채운다
        self.dev.photo_error.clear()
        code, out, err = self.pull("--no-records")
        self.assertEqual(code, 0, out + err)
        for i, day in enumerate(days):
            self.assertTrue(os.path.isfile(os.path.join(self.root, "photos", day, "P%d.jpg" % i)), day)
        self.assertNotIn("photos_pending", self.manifest())
        self.assertEqual(mp.Manifest.load(os.path.join(self.root, "manifest.json")).auto_since(), "2026-12-03")

    def test_photo_deleted_after_listing_does_not_block(self):
        self.dev.set_day("2026-12-01", "v1", photos=[
            {"name": "A.jpg", "data": jpg(300, 1), "rep": True}, {"name": "B.jpg", "data": jpg(300, 2), "rep": True}])
        self.dev.photo_error["A.jpg"] = 404
        code, out, err = self.pull("--no-records")
        self.assertEqual(code, 0, out + err)
        self.assertTrue(os.path.isfile(os.path.join(self.root, "photos", "2026-12-01", "B.jpg")))
        self.assertIn("장비에 없는 사진 1", out)
        self.assertNotIn("photos_pending", self.manifest())

    def test_pending_photo_day_gone_from_device_is_dropped(self):
        self.dev.set_day("2026-12-01", "v1", photos=[{"name": "A.jpg", "data": jpg(300, 1), "rep": True}])
        self.dev.set_day("2026-12-02", "v2")
        self.dev.photo_error["A.jpg"] = 500
        self.assertEqual(self.pull("--no-records")[0], mp.EXIT_FAIL)
        self.assertIn("2026-12-01", self.manifest()["photos_pending"])
        del self.dev.days["2026-12-01"]
        self.assertEqual(self.pull("--no-records")[0], 0)
        self.assertNotIn("photos_pending", self.manifest())

    def test_other_device_with_same_folder_name_is_refused(self):
        self.dev.device_id = "farm A"
        self.dev.set_day("2026-12-01", "v1")
        self.assertEqual(self.pull("--no-records")[0], 0)
        root = os.path.join(self.out, "METHANICS", "farm_A")
        day = os.path.join(root, "days", "2026-12", "%s_2026-12-01_x1.sqlite" % DEVICE)
        with open(day, "rb") as f:
            before = f.read()
        self.dev.device_id = "farm_A"  # 폴더 이름이 같아지는 다른 장비
        self.dev.set_day("2026-12-01", "other")
        self.dev.requests.clear()
        code, out, err = self.pull("--no-records")
        self.assertEqual(code, mp.EXIT_USAGE, out + err)
        self.assertIn("다른 장비(farm A)", out + err)
        self.assertEqual(self.dev.day_requests(), [])
        with open(day, "rb") as f:
            self.assertEqual(f.read(), before)

    def test_dictionary_name_is_whitelisted(self):
        self.dev.set_day("2026-12-01", "v1")
        for name in ("C:evil.md", "데이터사전_v1.md:x.md", "../x.md", "a\\b.md", "note.md"):
            with self.subTest(name=name):
                shutil.rmtree(self.out, ignore_errors=True)
                self.dev.dictionary_name = name
                self.assertEqual(self.pull("--no-records")[0], 0)
                md = [f["path"] for f in self.manifest()["files"] if f["path"].endswith(".md")]
                self.assertEqual(md, ["데이터사전_v1.md"])
                self.assertEqual([f for f in os.listdir(self.root) if f.endswith(".md")], ["데이터사전_v1.md"])
        self.assertFalse(os.path.exists("evil.md"))

    def test_smaller_file_after_retention_keeps_pc_copy(self):
        self.dev.set_day("2026-12-01", "v1a")  # 1초 값 5줄
        code, out, err = self.pull("--photos", "none", "--no-records")
        self.assertEqual(code, 0, out + err)
        p = os.path.join(self.root, "days", "2026-12", "%s_2026-12-01_x1.sqlite" % DEVICE)
        with open(p, "rb") as f:
            kept = f.read()
        # 장비 보관 기한으로 1초 값이 지워짐 → 판이 바뀌고 줄이 적은 파일
        path = os.path.join(self.tmp, "src", "2026-12-01.sqlite")
        build_day_db(path, "2026-12-01", "v1b", raw=2)
        with open(path, "rb") as f:
            self.dev.days["2026-12-01"]["data"] = f.read()
        self.dev.days["2026-12-01"]["version"] = "v1b"
        code, out, err = self.pull("--photos", "none", "--no-records", "--since", "2026-12-01")
        self.assertEqual(code, 0, out + err)
        self.assertIn("PC 파일을 그대로 둠", out)
        with open(p, "rb") as f:
            self.assertEqual(f.read(), kept)
        self.assertFalse(os.path.exists(p + ".new"))
        entry = {f["path"]: f for f in self.manifest()["files"]}["days/2026-12/%s_2026-12-01_x1.sqlite" % DEVICE]
        self.assertEqual(entry["day_version"], "v1a")  # manifest 는 PC 에 있는 파일 그대로
        code, out, err = self.pull("--photos", "none", "--no-records", "--since", "2026-12-01", "--allow-shrink")
        self.assertEqual(code, 0, out + err)
        with open(p, "rb") as f:
            self.assertEqual(f.read(), self.dev.days["2026-12-01"]["data"])

    def test_code_auth_and_no_gzip(self):
        self.dev.set_day("2026-12-01", "v1a")
        code, out, err = self.pull("--photos", "none", "--no-gzip", auth=("--code", CODE))
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.dev.gzipped, 0)
        self.assertTrue(any(r[2].get("Authorization", "").startswith("Basic ") for r in self.dev.requests))

    def test_busy_503_is_retried(self):
        self.dev.set_day("2026-12-01", "v1a")
        self.dev.busy_once.add("/api/v1/days")
        code, out, err = self.pull("--photos", "none")
        self.assertEqual(code, 0, out + err)
        self.assertIn("장비가 바쁨", out)

    def test_simulation_503(self):
        self.dev.set_day("2026-12-01", "v1a")
        self.dev.simulation = True
        code, out, err = self.pull()
        self.assertEqual(code, mp.EXIT_UNAVAILABLE)
        self.assertIn("시뮬레이션", err)
        # info 는 된다고 해도 파일 경로가 503 no_database 면 같은 안내
        self.dev.simulation = False
        self.dev.simulation_info_ok = True
        code, out, err = self.pull()
        self.assertEqual(code, mp.EXIT_UNAVAILABLE)
        self.assertIn("시뮬레이션", err)

    def test_auth_errors(self):
        self.dev.set_day("2026-12-01", "v1a")
        code, out, err = self.pull(auth=("--key", "wrong"))
        self.assertEqual(code, mp.EXIT_AUTH)
        self.assertIn("API 키가 맞지 않습니다", err)
        code, out, err = self.pull(auth=("--code", "000000"))
        self.assertEqual(code, mp.EXIT_AUTH)
        self.assertIn("코드가 맞지 않습니다", err)
        self.dev.blocked = True
        code, out, err = self.pull()
        self.assertEqual(code, mp.EXIT_AUTH)
        self.assertIn("120초", err)
        code, out, err = self.pull(auth=())
        self.assertEqual(code, mp.EXIT_USAGE)

    def test_connection_refused_message(self):
        port = self.dev.port
        self.dev.stop()
        code, out, err = self.run_cli("info", "--host", "127.0.0.1", "--port", str(port), "--key", KEY, "--timeout", "3")
        self.assertEqual(code, mp.EXIT_FAIL)
        self.assertIn("127.0.0.1", err)
        self.dev = FakeDevice(self.tmp).start()  # tearDown 용

    def test_now_and_stream(self):
        code, out, err = self.run_cli("now", "--host", "127.0.0.1", "--port", str(self.dev.port), "--key", KEY)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["ch4_ppm"], 500.25)
        code, out, err = self.run_cli("stream", "--host", "127.0.0.1", "--port", str(self.dev.port), "--key", KEY, "--count", "2")
        self.assertEqual(code, 0, err)
        lines = [l for l in out.splitlines() if l.strip()]
        self.assertEqual(len(lines), 2)
        self.assertIn("CH4 501.25 ppm", lines[1])


class WebhookTest(Base):
    def make_listener(self, secret, photos="none"):
        log = ListLog()
        puller = mp.Puller(lambda: mp.Device("127.0.0.1", self.dev.port, key=KEY, log=log), self.out, photos=photos, log=log)
        listener = mp.WebhookListener(secret, port=0, bind="127.0.0.1", on_event=mp.make_event_handler(puller, log), log=log).start()
        self.addCleanup(listener.stop)
        return listener, puller, log

    def post(self, listener, body, signature=None, secret=None, event="day.complete", delivery="d1", path="/methanics"):
        data = json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json", "X-Methanics-Event": event, "X-Methanics-Delivery": delivery}
        if signature is not None:
            headers["X-Methanics-Signature"] = signature
        elif secret is not None:
            headers["X-Methanics-Signature"] = mp.signature(secret, data)
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (listener.port, path), data=data, method="POST", headers=headers)
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def test_signature_accept_reject_and_pull_day(self):
        self.standard_days()
        secret = "test-secret-XYZ"
        listener, puller, log = self.make_listener(secret)
        body = {"device_id": DEVICE, "site_id": "SITE-1", "day": "2026-12-02", "rev": 1, "day_version": "v2a", "complete": True,
                "url": "/api/v1/day/2026-12-02.sqlite", "visits": 2, "photos": 2, "event": "day.complete", "delivery_id": "d1",
                "sent_utc_ms": 1}
        self.assertEqual(self.post(listener, body, signature="sha256=" + "0" * 64), 401)  # 틀린 서명
        self.assertEqual(self.post(listener, body), 401)  # 서명 없음
        self.assertEqual(self.post(listener, body, secret="other"), 401)  # 다른 비밀값
        self.assertEqual(self.post(listener, body, secret=secret, path="/other"), 404)
        self.assertEqual(self.dev.day_requests(), [])
        self.assertEqual(self.post(listener, body, secret=secret), 200)
        self.assertTrue(wait_for(lambda: len(puller.results) == 1), log.text())
        self.assertTrue(puller.wait_idle(30))
        p = os.path.join(self.root, "days", "2026-12", "%s_2026-12-02_x1.sqlite" % DEVICE)
        self.assertTrue(os.path.isfile(p), log.text())
        self.assertIn("day.complete 2026-12-02", log.text())
        self.assertIn("서명이 맞지 않아", log.text())
        # 같은 delivery_id (장비가 다시 보냄) 는 한 번만
        n = len(puller.results)
        self.assertEqual(self.post(listener, body, secret=secret), 200)
        self.assertTrue(wait_for(lambda: "이미 받은 알림" in log.text()), log.text())
        self.assertTrue(puller.wait_idle(10))
        self.assertEqual(len(puller.results), n)
        # visit.closed 는 기록만
        visit = {"device_id": DEVICE, "record_key": "MTX-0001-20261203T010000-1", "day": "2026-12-03", "valid": True, "ch4_g_d": 250.1,
                 "event": "visit.closed", "delivery_id": "d2"}
        self.assertEqual(self.post(listener, visit, secret=secret, event="visit.closed", delivery="d2"), 200)
        self.assertTrue(wait_for(lambda: "방문 끝" in log.text()), log.text())
        self.assertTrue(puller.wait_idle(10))
        self.assertEqual(len(puller.results), n)
        self.assertIn("방문 끝 MTX-0001-20261203T010000-1", log.text())

    def test_unsigned_headers_are_not_trusted(self):
        self.standard_days()
        listener, puller, log = self.make_listener("s")
        ping = {"device_id": DEVICE, "event": "ping", "delivery_id": "p1"}
        # 서명은 맞지만 머리글만 바꿔 다시 보낸 것 — 본문의 event · delivery_id 로 본다
        self.assertEqual(self.post(listener, ping, secret="s", event="day.complete", delivery="x1"), 200)
        self.assertEqual(self.post(listener, ping, secret="s", event="day.complete", delivery="x2"), 200)
        self.assertTrue(wait_for(lambda: "이미 받은 알림" in log.text()), log.text())
        self.assertTrue(puller.wait_idle(10))
        self.assertEqual(puller.results, [])
        # 본문에 공통 필드가 없으면 받지 않는다
        self.assertEqual(self.post(listener, {"device_id": DEVICE}, secret="s"), 400)

    def test_secret_is_never_written_to_log_file(self):
        url = "http://127.0.0.1:9/methanics"
        base = ("register-webhook", "--host", "127.0.0.1", "--port", str(self.dev.port), "--key", KEY, "--url", url)
        for extra in ((), ("--quiet",), ("--secret-file", os.path.join(self.tmp, "s.txt"))):
            with self.subTest(extra=extra):
                path = os.path.join(self.tmp, "run.log")
                code, out, err = self.run_cli(*base, "--log", path, *extra)
                self.assertEqual(code, 0, out + err)
                self.assertIn(self.dev.secret, out)
                with open(path, encoding="utf-8") as f:
                    text = f.read()
                self.assertIn("웹훅을 등록했습니다", text)
                self.assertNotIn(self.dev.secret, text)
                self.assertNotIn(KEY, text)

    def test_signature_function_matches_device_format(self):
        body = b'{"event":"ping"}'
        sig = mp.signature("k", body)
        self.assertRegex(sig, r"^sha256=[0-9a-f]{64}$")
        self.assertTrue(mp.verify_signature("k", body, sig))
        self.assertTrue(mp.verify_signature("k", body, sig.upper().replace("SHA256=", "sha256=")))
        self.assertFalse(mp.verify_signature("k", body + b" ", sig))
        self.assertFalse(mp.verify_signature("k", body, None))
        self.assertFalse(mp.verify_signature("", body, sig))

    def test_register_webhook_and_ping(self):
        secret_file = os.path.join(self.tmp, "secret.txt")
        listener, puller, log = self.make_listener(self.dev.secret)
        url = "http://127.0.0.1:%d/methanics" % listener.port
        code, out, err = self.run_cli("register-webhook", "--host", "127.0.0.1", "--port", str(self.dev.port), "--key", KEY,
                                      "--url", url, "--events", "day.complete,day.updated", "--secret-file", secret_file)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.dev.webhook, {"url": url, "events": ["day.complete", "day.updated"]})
        self.assertIn(self.dev.secret, out)
        with open(secret_file, encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), self.dev.secret)
        code, out, err = self.run_cli("webhook", "test", "--host", "127.0.0.1", "--port", str(self.dev.port), "--key", KEY)
        self.assertEqual(code, 0, out + err)
        self.assertIn("닿음", out)
        self.assertTrue(wait_for(lambda: "ping" in log.text()), log.text())
        # 임시 코드로는 안 됨 · 모르는 이벤트
        code, out, err = self.run_cli("register-webhook", "--host", "127.0.0.1", "--port", str(self.dev.port), "--code", CODE, "--url", url)
        self.assertEqual(code, mp.EXIT_USAGE)
        code, out, err = self.run_cli("register-webhook", "--host", "127.0.0.1", "--port", str(self.dev.port), "--key", KEY,
                                      "--url", url, "--events", "day.complete,nope")
        self.assertEqual(code, mp.EXIT_USAGE)
        code, out, err = self.run_cli("webhook", "delete", "--host", "127.0.0.1", "--port", str(self.dev.port), "--key", KEY)
        self.assertEqual(code, 0, out + err)
        self.assertIsNone(self.dev.webhook)


class MergeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mtx_merge_")
        self.dir = os.path.join(self.tmp, "METHANICS", DEVICE)
        for day, n in (("2026-11-30", 3), ("2026-12-01", 4), ("2026-12-02", 5)):
            build_day_db(os.path.join(self.dir, "days", day[:7], "%s_%s_x1.sqlite" % (DEVICE, day)), day, "v" + day, raw=n,
                         photos=["%s_%d.jpg" % (day, i) for i in range(2)])

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def merge(self, *extra):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mp.main(["merge", "--in", self.dir, *extra])
        return code, out.getvalue() + err.getvalue()

    def test_merge_without_duplicates(self):
        out = os.path.join(self.tmp, "all.sqlite")
        code, text = self.merge("--out", out)
        self.assertEqual(code, 0, text)
        self.assertIn("겹친 줄 없음", text)
        con = sqlite3.connect(out)
        try:
            n = lambda t: con.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]  # noqa: E731
            self.assertEqual(n("raw_1s"), 3 + 4 + 5)
            self.assertEqual(n("visit"), 6)
            self.assertEqual(n("daily"), 3)
            self.assertEqual(n("recovery_release"), 3)
            self.assertEqual(n("photo"), 6)
            self.assertEqual(n("export_columns"), 3)  # 사전 표는 한 번만
            self.assertEqual(n("export_codes"), 2)
            meta = dict(con.execute("SELECT key, value FROM export_meta").fetchall())
            self.assertEqual(meta["file_kind"], "merged")
            self.assertEqual((meta["from_day"], meta["to_day"], meta["days"]), ("2026-11-30", "2026-12-02", "3"))
            self.assertEqual(meta["rows.raw_1s"], "12")
            self.assertEqual(meta["device_id"], DEVICE)
            self.assertNotIn("day_version", meta)  # 하루 파일의 줄은 넣지 않음
            self.assertFalse([k for k in meta if k.startswith("duplicates.")])
            self.assertEqual(con.execute("SELECT COUNT(*) FROM v_raw_1s").fetchone()[0], 12)  # 뷰가 돈다
            self.assertTrue(con.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='ix_visit_start'").fetchone())
        finally:
            con.close()
        # 이미 있으면 --overwrite 없이 안 함
        code, text = self.merge("--out", out)
        self.assertEqual(code, mp.EXIT_USAGE)
        # 날짜 범위
        code, text = self.merge("--out", out, "--overwrite", "--from", "2026-12-01", "--to", "2026-12-01")
        self.assertEqual(code, 0, text)
        con = sqlite3.connect(out)
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM raw_1s").fetchone()[0], 4)
        finally:
            con.close()

    def test_duplicates_are_reported(self):
        # 옛 판 파일 흉내 — 12-03 파일에 12-02 의 방문 키가 또 있음
        dup_key = "%s-20261202T000000-1" % DEVICE
        build_day_db(os.path.join(self.dir, "days", "2026-12", "%s_2026-12-03_x1.sqlite" % DEVICE), "2026-12-03", "v", raw=2,
                     visits=0, extra_visit_keys=[dup_key])
        out = os.path.join(self.tmp, "dup.sqlite")
        code, text = self.merge("--out", out, "--strict")
        self.assertEqual(code, mp.EXIT_FAIL, text)
        self.assertIn("2026-12-03 visit 1줄", text)
        con = sqlite3.connect(out)
        try:
            meta = dict(con.execute("SELECT key, value FROM export_meta").fetchall())
            self.assertEqual(meta["duplicates.visit"], "1")
            self.assertEqual(con.execute("SELECT COUNT(*) FROM visit WHERE record_key = ?", (dup_key,)).fetchone()[0], 1)
        finally:
            con.close()
        code, text = self.merge("--out", out, "--overwrite")
        self.assertEqual(code, 0, text)  # --strict 가 아니면 알리기만

    def test_new_minor_columns_are_added(self):
        p = os.path.join(self.dir, "days", "2026-12", "%s_2026-12-03_x1.sqlite" % DEVICE)
        build_day_db(p, "2026-12-03", "v", raw=2)
        con = sqlite3.connect(p)
        con.execute("ALTER TABLE raw_1s ADD COLUMN nh3 REAL")
        con.execute("UPDATE raw_1s SET nh3 = 1.5")
        con.execute("UPDATE export_meta SET value = '1.1' WHERE key = 'export_schema_version'")
        con.commit()
        con.close()
        out = os.path.join(self.tmp, "minor.sqlite")
        code, text = self.merge("--out", out)
        self.assertEqual(code, 0, text)
        con = sqlite3.connect(out)
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM raw_1s WHERE nh3 = 1.5").fetchone()[0], 2)
            self.assertEqual(con.execute("SELECT value FROM export_meta WHERE key='export_schema_version'").fetchone()[0], "1.1")
        finally:
            con.close()


class UnitTest(unittest.TestCase):
    def test_device_folder_matches_app(self):
        self.assertEqual(mp.device_folder("MTX-0001"), "MTX-0001")
        self.assertEqual(mp.device_folder(" 농장 1 "), "___1")
        self.assertEqual(mp.device_folder(""), "MTX")
        self.assertEqual(mp.device_folder(".x"), "MTX.x")

    def test_split_host(self):
        self.assertEqual(mp._split_host("mtx-0001.local", 8787), ("mtx-0001.local", 8787))
        self.assertEqual(mp._split_host("http://192.168.1.50:9999/", 8787), ("192.168.1.50", 9999))
        self.assertEqual(mp._split_host("[fe80::1]:8788", 8787), ("fe80::1", 8788))
        self.assertEqual(mp._url_host("fe80::1%eth0"), "[fe80::1%25eth0]")

    def test_safe_rel(self):
        self.assertEqual(mp._safe_rel("days/2026-12/MTX-0001_2026-12-01_x1.sqlite"), ["days", "2026-12", "MTX-0001_2026-12-01_x1.sqlite"])
        for bad in ("../x", "/etc/passwd", "days/../../x", "days\\x", "a//b", "C:/x"):
            with self.assertRaises(mp.PullError):
                mp._safe_rel(bad)

    def test_manifest_auto_since(self):
        m = mp.Manifest()
        self.assertIsNone(m.auto_since())
        m.set_file("days/2026-12/a.sqlite", 1, "s", "2026-12-05", "v", True)
        m.set_file("days/2026-12/b.sqlite", 1, "s", "2026-12-10", "v", True)
        self.assertEqual(m.auto_since(), "2026-12-09")
        m.set_file("days/2026-12/c.sqlite", 1, "s", "2026-12-07", "v", False)  # 마감 전에 받은 날
        self.assertEqual(m.auto_since(), "2026-12-07")

    def test_broken_manifest_is_ignored(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "manifest.json")
            for text in ("{", '{"format": "other"}', '{"format": "methanics-export", "export_schema": "1", "updated_utc": "x", "files": []}'):
                with open(p, "w", encoding="utf-8") as f:
                    f.write(text)
                self.assertEqual(mp.Manifest.load(p).files, {})
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
