#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""methanics_pull.py — 메타닉스 장비의 로컬 데이터 HTTP API 에서 같은 망의 PC 로 데이터를 받는 도구.

메타닉스는 사료 급이기와 결합된 가축 메탄 측정 장비입니다. 장비 앱이 포트 8787 에서 읽기 전용 HTTP API 를 열면
(장비 화면 [데이터 제공] — 상시 받기 키 또는 임시 6자리 코드), 이 스크립트가 USB 내보내기와 같은 폴더를 PC 에 만듭니다.

    <out>/METHANICS/<장비 ID>/manifest.json · 데이터사전_v1.md · records/… · days/YYYY-MM/… · photos/YYYY-MM-DD/…

- 파이썬 3.8 이상 · 표준 라이브러리만 씁니다 (설치할 패키지 없음). 파일 하나라 복사해서 바로 씁니다.
- 명령: pull (받기) · listen (웹훅을 받아 바로 받기) · register-webhook · webhook (보기 · 시험 · 지우기) · merge (하루 파일 합치기) ·
  info · now (지금 1초 값) · stream (1초마다 따라 보기).
- 끝 코드: 0 성공 · 1 실패(망 · 장비 오류 등) · 2 쓰는 법이 틀림 · 3 인증(401 · 403 · 429) · 4 장비가 파일을 만들 수 없음(503 시뮬레이션 ·
  DB) · 5 받은 파일이 깨짐(SHA-256 이 계속 다름).

자세한 안내: 공개 저장소 docs/3_로컬_데이터_받기_PC.md
"""
from __future__ import annotations

import argparse
import base64
import collections
import datetime as dt
import hashlib
import hmac
import http.client
import http.server
import json
import os
import queue
import re
import socket
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

__version__ = "1.0.0"

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_AUTH = 3
EXIT_UNAVAILABLE = 4
EXIT_INTEGRITY = 5

DEFAULT_PORT = 8787
FORMAT = "methanics-export"
ROOT_DIR = "METHANICS"
MANIFEST = "manifest.json"
MANIFEST_MAX_BYTES = 5 * 1024 * 1024
WEBHOOK_EVENTS = ("day.complete", "day.updated", "visit.closed", "calibration.done", "recovery.done", "alarm")
USER_AGENT = "methanics_pull/" + __version__

_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PART_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_PHOTO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}\.jpg$")
_DAY_FILE_RE = re.compile(r"^(?P<dev>.+)_(?P<day>\d{4}-\d{2}-\d{2})_x(?P<x>\d+)\.sqlite$")
_DICT_RE = re.compile(r"^데이터사전_v\d{1,4}\.md$")
_CHUNK = 256 * 1024

# 시험에서 바꿔 끼운다 (기다리지 않게).
_sleep = time.sleep


# ───────────────────────── 출력


class Log:
    """화면 출력 + (있으면) UTF-8 기록 파일. 진행률 줄은 화면이 터미널일 때만."""

    def __init__(self, path=None, quiet=False):
        self.quiet = quiet
        self._file = open(path, "a", encoding="utf-8") if path else None
        self._lock = threading.Lock()
        self._tty = bool(getattr(sys.stdout, "isatty", lambda: False)())
        self._progress = 0

    def __call__(self, msg="", err=False):
        with self._lock:
            self._clear()
            if err or not self.quiet:
                print(msg, file=sys.stderr if err else sys.stdout, flush=True)
            if self._file:
                stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self._file.write("%s %s\n" % (stamp, msg))
                self._file.flush()

    def error(self, msg):
        self(msg, err=True)

    def secret(self, msg):
        """비밀값이 든 줄 — 화면에만 (--quiet 여도 보임). 기록 파일(--log)에는 쓰지 않는다."""
        with self._lock:
            self._clear()
            print(msg, flush=True)

    def progress(self, msg):
        if not self._tty or self.quiet:
            return
        with self._lock:
            pad = max(0, self._progress - len(msg))
            sys.stdout.write("\r" + msg + " " * pad)
            sys.stdout.flush()
            self._progress = len(msg)

    def _clear(self):
        if self._progress:
            sys.stdout.write("\r" + " " * self._progress + "\r")
            sys.stdout.flush()
            self._progress = 0

    def close(self):
        if self._file:
            self._file.close()
            self._file = None


def _size(n):
    if n is None:
        return "?"
    if n < 1024:
        return "%d B" % n
    for unit in ("KB", "MB", "GB"):
        n /= 1024.0
        if n < 1024 or unit == "GB":
            return "%.1f %s" % (n, unit)
    return "%d B" % n


def _setup_console():
    """윈도 콘솔 · 기록 파일로 돌린 출력에서 한글이 깨지거나 멈추지 않게."""
    for s in (sys.stdout, sys.stderr):
        try:
            if s.isatty():
                s.reconfigure(errors="replace")
            else:
                s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


# ───────────────────────── 오류


class PullError(Exception):
    """사람이 읽을 까닭 + 끝 코드."""

    def __init__(self, message, code=EXIT_FAIL, status=None, error=None, retry_after=None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.error = error
        self.retry_after = retry_after


class IntegrityError(PullError):
    def __init__(self, message):
        super().__init__(message, EXIT_INTEGRITY)


SIMULATION_MSG = (
    "장비가 시뮬레이션으로 돌고 있어 파일을 만들 수 없습니다 (장비 DB 가 메모리에만 있음 · 503). "
    "장비 정보 · 실시간 값(now · stream) · 웹훅은 됩니다. 현장 장비라면 /etc/methanics/config.yaml 의 "
    "simulate: false 를 확인하고 앱을 다시 시작하세요."
)

_API_MESSAGES = {
    "auth_required": "인증 정보가 없습니다 — --key (상시 받기 API 키) 또는 --code (장비 화면의 6자리 코드)를 주세요.",
    "bad_key": "API 키가 맞지 않습니다 — 장비 화면 [데이터 제공]의 키 목록을 확인하세요. 5번 틀리면 이 PC 주소가 5분 막힙니다.",
    "always_on_off": "키는 맞지만 장비의 「상시 받기」가 꺼져 있습니다 — 장비 화면 [데이터 제공]에서 켜세요.",
    "temporary_off": "임시 받기가 꺼져 있습니다 (시간이 지났거나 화면에서 끔) — 장비 화면에서 다시 켜고 새 코드를 쓰세요.",
    "bad_code": "6자리 코드가 맞지 않습니다 — 장비 화면의 코드를 다시 확인하세요 (켤 때마다 바뀜). 5번 틀리면 5분 막힙니다.",
    "not_private": "장비가 이 PC 주소를 받지 않습니다 — 같은 망의 사설 주소(192.168.x · 10.x · 172.16~31.x)에서만 됩니다. VPN · 프록시를 끄세요.",
    "key_required": "웹훅은 상시 받기 API 키(--key)로만 다룰 수 있습니다 (임시 코드는 안 됨).",
    "busy": "장비가 다른 요청을 처리 중입니다 (동시 4개까지).",
    "too_many_streams": "실시간 흐름이 이미 4개 열려 있습니다 — 다른 창의 stream 을 닫으세요.",
    "not_ready": "장비가 아직 첫 1초 값을 만들지 않았습니다 (앱이 막 켜짐) — 잠시 뒤 다시 하세요.",
    "future_day": "장비 기준으로 아직 오지 않은 날입니다 — 날짜 · 장비 시각 · 시간대를 확인하세요.",
    "not_found": "장비에 이 경로가 없습니다 — 장비 앱이 로컬 데이터 제공을 지원하는 판인지 확인하세요.",
    "no_photo": "장비에 그 사진이 없습니다 (지워졌거나 목록에 없음).",
    "no_webhook": "등록된 웹훅이 없습니다.",
    "bad_since": "since 날짜가 틀렸습니다 — YYYY-MM-DD.",
    "bad_day": "날짜가 틀렸습니다 — YYYY-MM-DD.",
    "bad_name": "사진 이름이 틀렸습니다.",
    "bad_url": "웹훅 주소가 틀렸습니다 — http:// 로 시작하는 주소 (https · 계정 · # 안 됨).",
    "unresolved": "장비가 웹훅 주소의 이름을 찾지 못했습니다 — 이름 대신 이 PC 의 IP 주소를 쓰세요.",
    "bad_events": "이벤트 이름이 틀렸습니다 — " + ", ".join(WEBHOOK_EVENTS),
    "bad_json": "보낸 JSON 이 틀렸습니다.",
    "too_large": "보낸 본문이 너무 큽니다.",
    "method_not_allowed": "장비가 이 요청 방식을 받지 않습니다 (읽기 전용).",
    "save_failed": "장비가 키 파일을 저장하지 못했습니다 — 장비 저장 공간을 확인하세요.",
}


def _api_error(status, body, headers):
    """장비가 돌려준 오류 JSON → PullError."""
    try:
        j = json.loads(body.decode("utf-8")) if body else {}
    except (ValueError, UnicodeDecodeError):
        j = {}
    if not isinstance(j, dict):
        j = {}
    err = j.get("error")
    retry = j.get("retry_after_s")
    if retry is None and headers is not None:
        try:
            retry = int(headers.get("Retry-After") or 0) or None
        except ValueError:
            retry = None
    if status == 503 and err == "no_database":
        return PullError(SIMULATION_MSG, EXIT_UNAVAILABLE, status, err)
    if status == 503 and err == "database_unavailable":
        detail = j.get("detail") or ""
        return PullError(
            "장비가 DB 를 열지 못했습니다 — 잠시 뒤 다시 하세요. 계속되면 장비 최근 기록을 보세요. (%s)" % detail,
            EXIT_UNAVAILABLE, status, err, retry,
        )
    if status == 429:
        return PullError(
            "인증을 여러 번 틀려 장비가 이 PC 주소를 막았습니다 — %s초 뒤 다시 하세요. 키 · 코드를 먼저 확인하세요." % (retry or 300),
            EXIT_AUTH, status, err, retry,
        )
    if status == 413 and j.get("max_bytes"):
        return PullError("보낸 본문이 너무 큽니다 (장비 최대 %s B)." % j.get("max_bytes"), EXIT_FAIL, status, err)
    if status == 400 and err == "not_private":
        return PullError("웹훅 주소가 사설 주소가 아닙니다 — 같은 망의 이 PC 주소(192.168.x 등)를 쓰세요.", EXIT_FAIL, status, err)
    msg = _API_MESSAGES.get(err) or "장비가 HTTP %s 로 답했습니다 (%s)." % (status, err or "?")
    code = EXIT_AUTH if status in (401, 403) else (EXIT_UNAVAILABLE if status == 503 else EXIT_FAIL)
    return PullError(msg, code, status, err, retry)


def _conn_message(host, port, reason):
    text = str(reason)
    if isinstance(reason, socket.gaierror) or "getaddrinfo" in text or "Name or service not known" in text:
        hint = ""
        if host.lower().endswith(".local"):
            hint = " .local 이름이 안 되는 망(안드로이드 · 일부 공유기 · VPN)이면 장비 화면에 보이는 IP 주소를 --host 에 쓰세요."
        return "장비 주소 '%s' 를 찾지 못했습니다.%s" % (host, hint)
    if isinstance(reason, ConnectionRefusedError) or "refused" in text.lower() or "10061" in text:
        return (
            "장비 %s:%s 가 연결을 거절했습니다 — 장비 화면 [데이터 제공]에서 상시 받기(또는 임시 받기)가 켜져 있는지, "
            "포트(기본 8787)가 맞는지 확인하세요." % (host, port)
        )
    if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in text.lower():
        return (
            "장비 %s:%s 가 답하지 않습니다 — 장비 전원 · 같은 망인지 · IP 를 확인하세요. 하루 파일은 만드는 데 몇 초 걸릴 수 있습니다 "
            "(--timeout 으로 늘림)." % (host, port)
        )
    if isinstance(reason, (ConnectionResetError, ConnectionAbortedError, http.client.RemoteDisconnected)) or "reset" in text.lower():
        return (
            "장비가 연결을 바로 끊었습니다 — 이 PC 가 사설 주소가 아니거나 장비 연결 수 한도에 걸렸을 수 있습니다. (%s)" % text
        )
    return "장비 %s:%s 에 연결하지 못했습니다 — %s" % (host, port, text)


# ───────────────────────── 장비 연결


def _status(r):
    s = getattr(r, "status", None)
    return s if isinstance(s, int) else r.code


def _split_host(host, port):
    """'http://mtx-0001.local:8787/' · '[fe80::1]:8787' · '192.168.1.50' → (호스트, 포트)."""
    h = host.strip()
    if "://" in h:
        h = h.split("://", 1)[1]
    h = h.split("/", 1)[0]
    if h.startswith("["):
        end = h.find("]")
        rest = h[end + 1:]
        if rest.startswith(":") and rest[1:].isdigit():
            port = int(rest[1:])
        return h[1:end], port
    if h.count(":") == 1:
        name, p = h.split(":")
        if p.isdigit():
            return name, int(p)
    return h, port


def _url_host(host):
    if ":" in host:  # IPv6
        return "[" + host.replace("%", "%25") + "]"
    return host


class Device:
    """장비 HTTP API — 프록시를 쓰지 않는다 (윈도 시스템 프록시가 같은 망 주소를 가로채지 않게)."""

    def __init__(self, host, port=DEFAULT_PORT, key=None, code=None, timeout=180.0, use_gzip=True, log=None, busy_retries=5):
        self.host, self.port = _split_host(host, port)
        self.key = key
        self.code = code
        self.timeout = timeout
        self.use_gzip = use_gzip
        self.log = log or Log()
        self.busy_retries = busy_retries
        self.base = "http://%s:%d" % (_url_host(self.host), self.port)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def url(self, path):
        return self.base + path

    def _headers(self, extra=None):
        h = {"User-Agent": USER_AGENT, "Accept": "*/*"}
        if self.key:
            h["X-Api-Key"] = self.key
        elif self.code:
            token = base64.b64encode(("data:" + self.code).encode("utf-8")).decode("ascii")
            h["Authorization"] = "Basic " + token
        if extra:
            h.update(extra)
        return h

    def open(self, path, method="GET", headers=None, body=None, timeout=None, retry=True):
        """응답 (2xx · 304). 그 밖은 [PullError] — 장비가 바쁘면(503 busy) Retry-After 만큼 기다렸다 다시."""
        busy = 0
        resets = 0
        while True:
            req = urllib.request.Request(self.url(path), data=body, method=method, headers=self._headers(headers))
            try:
                return self._opener.open(req, timeout=timeout or self.timeout)
            except urllib.error.HTTPError as e:
                if e.code == 304:
                    return e
                try:
                    data = e.read()
                except (OSError, http.client.HTTPException):
                    data = b""
                err = _api_error(e.code, data, e.headers)
                e.close()
                if retry and e.code == 503 and err.error in ("busy", "database_unavailable") and busy < self.busy_retries:
                    wait = min(max(err.retry_after or 5, 1), 60)
                    busy += 1
                    self.log("  장비가 바쁨 (%s) — %d초 뒤 다시 (%d/%d)" % (err.error, wait, busy, self.busy_retries))
                    _sleep(wait)
                    continue
                raise err
            except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
                reason = e.reason if isinstance(e, urllib.error.URLError) else e
                transient = isinstance(reason, (ConnectionResetError, http.client.RemoteDisconnected, ConnectionAbortedError))
                if retry and transient and resets < 2:
                    resets += 1
                    _sleep(2)
                    continue
                raise PullError(_conn_message(self.host, self.port, reason), EXIT_FAIL)

    def json(self, path, method="GET", payload=None, timeout=None, retry=True):
        body = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        r = self.open(path, method=method, headers=headers, body=body, timeout=timeout, retry=retry)
        try:
            data = r.read()
            status = _status(r)
        finally:
            r.close()
        if status == 204 or not data:
            return {}
        try:
            return json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise PullError("장비 답이 JSON 이 아닙니다 (%s) — 주소 · 포트가 메타닉스 장비인지 확인하세요." % path)


# ───────────────────────── 경로 · manifest


def device_folder(device_id):
    """장비 ID → 폴더 · 파일 이름 (앱 ExportNames.device 와 같음): 글자 · 숫자 · . _ - 만, 비면 MTX."""
    s = re.sub(r"[^A-Za-z0-9._-]", "_", (device_id or "").strip())
    if not s:
        return "MTX"
    return "MTX" + s if s.startswith(".") else s


def _major(schema):
    try:
        return int(str(schema).split(".")[0])
    except (ValueError, TypeError):
        return 1


def day_file(device_id, day, major):
    return "days/%s/%s_%s_x%d.sqlite" % (day[:7], device_folder(device_id), day, major)


def _safe_rel(rel):
    """장비가 준 상대 경로 → 검사한 조각들 (절대 경로 · .. · 이상한 글자면 PullError)."""
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
        raise PullError("장비가 준 경로가 이상합니다: %r" % (rel,))
    parts = rel.split("/")
    for p in parts:
        if p in ("", ".", "..") or not _PART_RE.match(p):
            raise PullError("장비가 준 경로가 이상합니다: %r" % (rel,))
    return parts


def _local(root, rel):
    return os.path.join(root, *rel.split("/"))


def _iso_now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(text):
    if not isinstance(text, str):
        return None
    t = text.strip().replace("Z", "+00:00")
    try:
        return dt.datetime.fromisoformat(t)
    except ValueError:
        return None


def _is_day(text):
    try:
        return bool(_DAY_RE.match(text)) and dt.date.fromisoformat(text) is not None
    except ValueError:
        return False


class Manifest:
    """manifest.json — 앱 ExportManifest 와 같은 JSON (키 순서 · 들여쓰기 2 · 파일은 경로 순 · 없는 값은 뺌)."""

    FILE_KEYS = ("path", "bytes", "sha256", "day", "day_version", "complete")

    def __init__(self):
        self.header = {}
        self.files = {}
        self.photos_pending = set()  # 하루 파일은 받았지만 사진을 다 받지 못한 날 — 다음 받기가 다시 본다 (앱은 이 키를 쓰지 않음)

    @classmethod
    def load(cls, path, log=None):
        """읽기 — 없으면 빈 것. 너무 크거나 · 깨졌거나 · 다른 형식이면 빈 것 (앱 tryParse 와 같은 규칙)."""
        m = cls()
        if not os.path.isfile(path):
            return m
        try:
            if os.path.getsize(path) > MANIFEST_MAX_BYTES:
                raise ValueError("too large")
            with open(path, "r", encoding="utf-8") as f:
                j = json.load(f)
            m._read(j)
        except (OSError, ValueError, TypeError) as e:
            if log:
                log("  manifest.json 을 읽지 못해 새로 만듭니다 (%s)" % e)
            return cls()
        return m

    def _read(self, j):
        if not isinstance(j, dict) or j.get("format") != FORMAT:
            raise ValueError("format")
        if not isinstance(j.get("export_schema"), int) or isinstance(j.get("export_schema"), bool):
            raise ValueError("export_schema")
        if _parse_iso(j.get("updated_utc")) is None:
            raise ValueError("updated_utc")
        files = j.get("files")
        if not isinstance(files, list):
            raise ValueError("files")
        for k in ("device_id", "site_id", "app_version", "timezone", "channel"):
            v = j.get(k)
            if v is not None and not isinstance(v, str):
                raise ValueError(k)
        self.header = dict(j)
        for f in files:
            if not isinstance(f, dict):
                raise ValueError("file")
            p, b = f.get("path"), f.get("bytes")
            if not isinstance(p, str) or not p or not isinstance(b, int) or isinstance(b, bool) or b < 0:
                raise ValueError("file path · bytes")
            for k in ("sha256", "day", "day_version"):
                if f.get(k) is not None and not isinstance(f.get(k), str):
                    raise ValueError("file " + k)
            if f.get("complete") is not None and not isinstance(f.get("complete"), bool):
                raise ValueError("file complete")
            self.files[p] = {k: f.get(k) for k in self.FILE_KEYS}
        pending = j.get("photos_pending")
        if isinstance(pending, list):
            self.photos_pending = {d for d in pending if isinstance(d, str) and _is_day(d)}

    def set_file(self, path, nbytes, sha256=None, day=None, day_version=None, complete=None):
        self.files[path] = {"path": path, "bytes": nbytes, "sha256": sha256, "day": day, "day_version": day_version, "complete": complete}

    def day_entries(self):
        return [f for f in self.files.values() if f.get("day")]

    def auto_since(self, photos=True):
        """마지막으로 받은 날의 전날 (마감 전에 받은 날 · [photos] 면 사진이 남은 날이 더 이르면 그날) — 받은 날이 없으면 None (처음부터)."""
        days = self.day_entries()
        if not days:
            return None
        last = max(f["day"] for f in days)
        since = dt.date.fromisoformat(last) - dt.timedelta(days=1)
        open_days = [f["day"] for f in days if f.get("complete") is False]
        if photos:
            open_days += self.photos_pending
        if open_days:
            since = min(since, dt.date.fromisoformat(min(open_days)))
        return since.isoformat()

    def to_json(self, info):
        out = collections.OrderedDict()
        out["format"] = FORMAT
        out["export_schema"] = _major(info.get("export_schema"))
        out["device_id"] = info.get("device_id") or ""
        out["site_id"] = info.get("site_id") or ""
        out["app_version"] = info.get("app_version") or ""
        out["timezone"] = info.get("timezone") or ""
        out["updated_utc"] = _iso_now()
        out["channel"] = "http"
        if self.photos_pending:
            out["photos_pending"] = sorted(self.photos_pending)
        out["files"] = [
            collections.OrderedDict((k, f[k]) for k in self.FILE_KEYS if f.get(k) is not None)
            for f in sorted(self.files.values(), key=lambda f: f["path"])
        ]
        return json.dumps(out, ensure_ascii=False, indent=2)

    def save(self, path, info):
        text = self.to_json(info)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
        self.header = json.loads(text)


# ───────────────────────── 파일 받기


def _etag(value):
    if not value:
        return None
    v = value.strip()
    if v.startswith("W/"):
        v = v[2:]
    return v.strip('"') or None


def _disposition_name(value):
    """Content-Disposition 의 파일 이름 (filename* 먼저) — 없으면 None."""
    if not value:
        return None
    m = re.search(r"filename\*\s*=\s*UTF-8''([^;]+)", value, re.I)
    if m:
        return urllib.parse.unquote(m.group(1).strip())
    m = re.search(r'filename\s*=\s*"([^"]+)"', value, re.I)
    return m.group(1) if m else None


def _replace(part, dest):
    try:
        os.replace(part, dest)
    except PermissionError:
        _remove(part)
        raise PullError("'%s' 를 바꾸지 못했습니다 — 다른 프로그램(DB 보기 · 엑셀 등)에서 열려 있으면 닫고 다시 하세요." % dest)


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def download(dev, path, dest, log, label, headers=None, expect_sha=True, expect_bytes=None):
    """[path] 를 [dest] 로 — `.part` 로 받고 SHA-256(X-Content-SHA256) · 크기를 맞춘 뒤 이름을 바꾼다.

    돌려줌: {'status': 200 | 304, 'bytes', 'sha256', 'etag', 'complete', 'filename'}. 깨졌으면 IntegrityError.
    """
    h = dict(headers or {})
    if expect_sha and dev.use_gzip:
        h["Accept-Encoding"] = "gzip"
    r = dev.open(path, headers=h)
    try:
        status = _status(r)
        if status == 304:
            return {"status": 304, "etag": _etag(r.headers.get("ETag"))}
        want_sha = (r.headers.get("X-Content-SHA256") or "").strip().lower() or None
        if expect_sha and not want_sha:
            raise IntegrityError("장비 답에 X-Content-SHA256 이 없습니다 (%s)." % path)
        gz = (r.headers.get("Content-Encoding") or "").lower() == "gzip"
        try:
            total = int(r.headers.get("Content-Length") or 0) or None
        except ValueError:
            total = None
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        part = dest + ".part"
        hasher = hashlib.sha256()
        inflate = zlib.decompressobj(16 + zlib.MAX_WBITS) if gz else None
        got = 0
        written = 0
        t0 = time.time()
        last = 0.0
        try:
            with open(part, "wb") as f:
                while True:
                    chunk = r.read(_CHUNK)
                    if not chunk:
                        break
                    got += len(chunk)
                    data = inflate.decompress(chunk) if inflate else chunk
                    if data:
                        hasher.update(data)
                        f.write(data)
                        written += len(data)
                    now = time.time()
                    if now - last > 0.3:
                        last = now
                        pct = (" %3d%%" % (got * 100 // total)) if total else ""
                        log.progress("    %s%s  %s / %s" % (label, pct, _size(got), _size(total)))
                if inflate:
                    tail = inflate.flush()
                    if tail:
                        hasher.update(tail)
                        f.write(tail)
                        written += len(tail)
                    if not inflate.eof:
                        raise IntegrityError("gzip 이 끝나지 않았습니다 — 받는 중에 끊김 (%s)." % path)
            if total is not None and got != total:
                raise IntegrityError("받은 크기 %d B 가 Content-Length %d B 와 다릅니다 — 받는 중에 끊김 (%s)." % (got, total, path))
            sha = hasher.hexdigest()
            if expect_sha and sha != want_sha:
                raise IntegrityError("SHA-256 이 다릅니다 (%s) — 받은 %s… · 장비 %s…" % (path, sha[:12], want_sha[:12]))
            if expect_bytes is not None and written != expect_bytes:
                raise IntegrityError("크기가 목록(%d B)과 다릅니다 — 받은 %d B (%s)." % (expect_bytes, written, path))
        except zlib.error as e:
            _remove(part)
            raise IntegrityError("gzip 을 풀지 못했습니다 (%s): %s" % (path, e))
        except (OSError, http.client.HTTPException) as e:
            _remove(part)
            raise PullError("받는 중에 끊겼습니다 (%s): %s" % (path, e))
        except IntegrityError:
            _remove(part)
            raise
        _replace(part, dest)
        return {
            "status": status,
            "bytes": written,
            "sha256": sha,
            "etag": _etag(r.headers.get("ETag")),
            "complete": r.headers.get("X-Day-Complete"),
            "filename": _disposition_name(r.headers.get("Content-Disposition")),
            "seconds": time.time() - t0,
        }
    finally:
        r.close()


def _with_retries(fn, retries, log, label):
    """SHA-256 이 다르면 [retries] 번 더 받는다."""
    attempt = 0
    while True:
        try:
            return fn()
        except IntegrityError as e:
            if attempt >= retries:
                raise
            attempt += 1
            log("    %s — 다시 받습니다 (%d/%d): %s" % (label, attempt, retries, e.message))
            _sleep(1)


# ───────────────────────── pull


class PullResult:
    def __init__(self):
        self.device_id = None
        self.root = None
        self.days_new = 0
        self.days_bytes = 0
        self.days_same = 0
        self.days_304 = 0
        self.days_kept = 0
        self.photos_new = 0
        self.photos_bytes = 0
        self.photos_same = 0
        self.photos_gone = 0
        self.records = False
        self.failed = []
        self.code = EXIT_OK

    def fail(self, what, err):
        self.failed.append((what, err.message))
        if self.code == EXIT_OK or err.code in (EXIT_AUTH, EXIT_INTEGRITY):
            self.code = err.code if err.code != EXIT_OK else EXIT_FAIL


def _check_info(info, log):
    if not isinstance(info, dict) or "device_id" not in info:
        raise PullError("장비 정보(/api/v1/info)가 이상합니다 — 주소 · 포트가 메타닉스 장비인지 확인하세요.")
    if info.get("format") not in (None, FORMAT):
        log("  주의: 장비 형식 이름이 %r 입니다 (이 도구는 %r)." % (info.get("format"), FORMAT))
    if isinstance(info.get("api"), int) and info.get("api") > 1:
        log("  주의: 장비 API 판 %s — 이 도구는 1 판용입니다. 새 도구가 있는지 확인하세요." % info.get("api"))
    dev_ms = info.get("device_utc_ms")
    if isinstance(dev_ms, int):
        diff_min = (dev_ms / 1000.0 - time.time()) / 60.0
        if abs(diff_min) >= 5:
            log("  주의: 장비 시각이 이 PC 와 %.0f분 다릅니다 (time_synced=%s) — 하루 경계가 어긋날 수 있습니다." % (diff_min, info.get("time_synced")))


def _meta_rows(path, table):
    """하루 파일 export_meta 의 rows.<표> (읽지 못하면 None)."""
    try:
        con = sqlite3.connect(path)
        try:
            con.execute("PRAGMA query_only=1")
            row = con.execute("SELECT value FROM export_meta WHERE key = ?", ("rows." + table,)).fetchone()
        finally:
            con.close()
        return int(row[0]) if row else None
    except (sqlite3.Error, ValueError, TypeError):
        return None


def pull(dev, out, photos="rep", since=None, force_days=(), records=True, dictionary=True, retries=2, log=None, allow_shrink=False):
    """받기 한 번. 돌려줌: PullResult (code = 끝 코드). 장비 정보부터 실패하면 PullError."""
    log = log or dev.log
    res = PullResult()
    info = dev.json("/api/v1/info")
    _check_info(info, log)
    device_id = info.get("device_id") or ""
    major = _major(info.get("export_schema"))
    root = os.path.join(out, ROOT_DIR, device_folder(device_id))
    res.device_id, res.root = device_id, root
    modes = {"always_on": "상시", "temporary": "임시", "both": "상시 + 임시", "off": "꺼짐"}
    log(
        "장비 %s · 앱 %s · 내보내기 스키마 %s · 시간대 %s · 모드 %s (%s)"
        % (device_id or "?", info.get("app_version") or "?", info.get("export_schema") or "?",
           info.get("timezone") or "장비 OS", modes.get(info.get("mode"), info.get("mode") or "?"),
           "키 「%s」" % info.get("key_name") if info.get("auth") == "key" else "임시 코드")
    )
    if info.get("files_available") is False:
        why = info.get("files_unavailable")
        if why == "simulation":
            raise PullError(SIMULATION_MSG, EXIT_UNAVAILABLE)
        raise PullError("장비가 지금 파일을 만들 수 없습니다 (DB: %s) — 잠시 뒤 다시 하세요." % why, EXIT_UNAVAILABLE)
    os.makedirs(root, exist_ok=True)
    log("받는 곳: %s" % root)

    mpath = os.path.join(root, MANIFEST)
    manifest = Manifest.load(mpath, log)
    had = manifest.header.get("device_id")
    if had is not None and had != device_id:
        # 폴더 이름에 못 쓰는 글자는 _ 로 바뀌어 다른 장비 ID 가 같은 폴더가 될 수 있다 (「농장 A」 · 「농장_A」)
        raise PullError(
            "이 폴더는 다른 장비(%s)의 자료입니다 — 지금 장비는 %s 입니다. 덮어쓰지 않게 멈춥니다. --out 을 다른 폴더로 하거나 장비 ID 를 바꾸세요: %s"
            % (had or "ID 없음", device_id or "ID 없음", root), EXIT_USAGE)
    prev_app = manifest.header.get("app_version")  # 저장하면 바뀌므로 먼저 (데이터 사전을 다시 받을지)
    if manifest.header.get("export_schema") not in (None, major):
        log("  주의: 내보내기 스키마 판이 %s → %s 로 바뀌었습니다 (파일 이름 _x%d). merge 는 --schema 로 고르세요."
            % (manifest.header.get("export_schema"), major, major))
    if since is None:
        since = manifest.auto_since(photos=photos != "none")
    q = "?since=" + since if since else ""
    listing = dev.json("/api/v1/days" + q, timeout=max(dev.timeout, 600))
    days = [d for d in (listing.get("days") or []) if isinstance(d, dict) and _DAY_RE.match(str(d.get("day", "")))]
    total_est = sum(int(d.get("estimated_bytes") or 0) for d in days)
    log("날짜 목록: %d일 (since %s) · 하루 파일 예상 합계 %s" % (len(days), since or "처음부터", _size(total_est)))

    listed = {d["day"] for d in days}
    targets = list(days)
    for day in force_days:
        if day not in listed:
            targets.append({"day": day, "file": None, "day_version": None, "complete": None, "photos": None})
    targets.sort(key=lambda d: d["day"])

    done_days = []
    stopped = False
    for i, d in enumerate(targets, 1):
        day = d["day"]
        label = "[%d/%d] %s" % (i, len(targets), day)
        try:
            rel = d.get("file") or day_file(device_id, day, major)
            _safe_rel(rel)
            dest = _local(root, rel)
            old = manifest.files.get(rel)
            have = os.path.isfile(dest) and old is not None and old.get("bytes") == os.path.getsize(dest)
            if have and d.get("day_version") and old.get("day_version") == d.get("day_version"):
                res.days_same += 1
                log("  %s  그대로 (판 %s)" % (label, d.get("day_version")))
                done_days.append(d)
                continue
            headers = {}
            if have and old.get("day_version"):
                headers["If-None-Match"] = '"%s"' % old.get("day_version")

            fresh = dest + ".new"

            def fetch():
                return download(dev, "/api/v1/day/%s.sqlite" % day, fresh, log, day, headers=headers)

            r = _with_retries(fetch, retries, log, label)
            if r["status"] != 304 and os.path.isfile(dest) and not allow_shrink:
                # 장비 보관 기한(1초 값 약 125일)이 지나 지워진 날은 판이 바뀌어 줄이 적은 파일이 온다 — PC 의 것을 지킨다
                old_n, new_n = _meta_rows(dest, "raw_1s"), _meta_rows(fresh, "raw_1s")
                if old_n is not None and new_n is not None and new_n < old_n:
                    _remove(fresh)
                    res.days_kept += 1
                    log("  %s  장비 파일의 1초 값이 더 적음 (%d → %d줄 — 장비 보관 기한으로 지워진 듯) → PC 파일을 그대로 둠 (--allow-shrink 로 바꿈)"
                        % (label, old_n, new_n))
                    done_days.append(d)
                    continue
            if r["status"] != 304:
                _replace(fresh, dest)
            if r["status"] == 304:
                complete = d.get("complete") if isinstance(d.get("complete"), bool) else old.get("complete")
                manifest.set_file(rel, old["bytes"], old.get("sha256"), day, r.get("etag") or old.get("day_version"), complete)
                res.days_304 += 1
                log("  %s  그대로 (304 · 판 %s)" % (label, r.get("etag") or old.get("day_version")))
            else:
                complete = r.get("complete") == "1" if r.get("complete") in ("0", "1") else d.get("complete")
                manifest.set_file(rel, r["bytes"], r["sha256"], day, r.get("etag") or d.get("day_version"), complete)
                res.days_new += 1
                res.days_bytes += r["bytes"]
                log("  %s  받음 %s · %.1f s · %s" % (label, _size(r["bytes"]), r["seconds"], "마감" if complete else "아직 쌓이는 중"))
            if photos != "none" and d.get("photos") != 0:
                manifest.photos_pending.add(day)  # 사진까지 받으면 지운다 — 그 전에 끊겨도 다음 받기가 이 날을 다시 본다
            manifest.save(mpath, info)
            done_days.append(d)
        except PullError as e:
            if e.code in (EXIT_AUTH, EXIT_UNAVAILABLE):
                raise  # 다음 날도 같다 — 까닭은 main 이 한 번 출력
            res.fail(label, e)
            log.error("  %s  실패 — %s" % (label, e.message))
            # 여기서 멈춘다 — 다음 받기의 since(마지막으로 받은 날의 전날)가 이 날을 다시 덮게
            stopped = True
            break
    if stopped and len(done_days) < len(targets):
        log("  남은 %d일은 다음 받기에서 이어 받습니다." % (len(targets) - len(done_days)))

    if photos != "none":
        for d in done_days:
            if d.get("photos") != 0:
                try:
                    _sync_photos(dev, root, d["day"], photos, manifest, res, log)
                except PullError as e:
                    manifest.photos_pending.add(d["day"])
                    manifest.save(mpath, info)
                    res.fail("사진 %s" % d["day"], e)
                    log.error("  사진 %s 실패 — %s" % (d["day"], e.message))
                    if e.code == EXIT_AUTH:
                        raise
                    log("  남은 사진은 다음 받기에서 이어 받습니다.")
                    break
            manifest.photos_pending.discard(d["day"])
        # 물은 범위인데 장비 목록에 없는 날은 장비가 이미 지운 날 — 더 기다리지 않는다
        manifest.photos_pending = {p for p in manifest.photos_pending if p in listed or (since and p < since)}
        manifest.save(mpath, info)

    if records:
        try:
            _pull_records(dev, root, device_id, major, manifest, retries, res, log)
            manifest.save(mpath, info)
        except PullError as e:
            res.fail("기록 파일", e)
            log.error("  기록 파일 실패 — %s" % e.message)
            if e.code == EXIT_AUTH:
                raise

    if dictionary:
        try:
            _pull_dictionary(dev, root, major, manifest, prev_app, info, log)
        except PullError as e:
            res.fail("데이터 사전", e)
            log.error("  데이터 사전 실패 — %s" % e.message)

    manifest.save(mpath, info)
    log(
        "끝 — 하루 파일 받음 %d (%s) · 그대로 %d%s%s · 사진 받음 %d (%s) · 있던 사진 %d%s · 기록 파일 %s%s"
        % (res.days_new, _size(res.days_bytes), res.days_same + res.days_304, (" (304 %d)" % res.days_304) if res.days_304 else "",
           (" · PC 파일을 지킨 날 %d" % res.days_kept) if res.days_kept else "",
           res.photos_new, _size(res.photos_bytes), res.photos_same,
           (" · 장비에 없는 사진 %d" % res.photos_gone) if res.photos_gone else "",
           "받음" if res.records else "안 받음", (" · 실패 %d" % len(res.failed)) if res.failed else "")
    )
    return res


def _sync_photos(dev, root, day, mode, manifest, res, log):
    lst = dev.json("/api/v1/photos/" + day)
    items = [p for p in (lst.get("photos") or []) if isinstance(p, dict)]
    if mode == "rep":
        items = [p for p in items if p.get("representative")]
    if not items:
        return
    new = 0
    for p in items:
        name = p.get("name") or str(p.get("file", "")).split("/")[-1]
        if not _PHOTO_RE.match(name) or ".." in name:
            log("  사진 이름이 이상해 건너뜀: %r" % (name,))
            continue
        rel = "photos/%s/%s" % (day, name)
        dest = _local(root, rel)
        size = p.get("bytes")
        if os.path.isfile(dest) and (size is None or os.path.getsize(dest) == size):
            manifest.set_file(rel, os.path.getsize(dest))
            res.photos_same += 1
            continue
        if not p.get("url") or not p.get("on_device", True):
            res.photos_gone += 1
            continue
        path = "/api/v1/photos/%s/%s" % (day, urllib.parse.quote(name))
        try:
            r = download(dev, path, dest, log, name, expect_sha=False, expect_bytes=size if isinstance(size, int) else None)
        except PullError as e:
            if e.status != 404:
                raise
            res.photos_gone += 1  # 목록을 받은 뒤 장비가 지운 사진 — 다시 해도 없다
            continue
        manifest.set_file(rel, r["bytes"])
        res.photos_new += 1
        res.photos_bytes += r["bytes"]
        new += 1
    if new:
        log("  사진 %s  %d장 받음 (%s)" % (day, new, "대표만" if mode == "rep" else "전부"))


def _pull_records(dev, root, device_id, major, manifest, retries, res, log):
    fallback = "%s_records_x%d.sqlite" % (device_folder(device_id), major)
    tmp_dest = _local(root, "records/" + fallback)

    def fetch():
        return download(dev, "/api/v1/records.sqlite", tmp_dest, log, "records")

    r = _with_retries(fetch, retries, log, "기록 파일")
    name = r.get("filename") or fallback
    if not _PART_RE.match(name) or not name.endswith(".sqlite"):
        name = fallback
    rel = "records/" + name
    if name != fallback:
        _replace(tmp_dest, _local(root, rel))
    manifest.set_file(rel, r["bytes"], r["sha256"])
    res.records = True
    log("  기록 파일  받음 %s · %.1f s" % (_size(r["bytes"]), r["seconds"]))


def _pull_dictionary(dev, root, major, manifest, prev_app, info, log):
    fallback = "데이터사전_v%d.md" % major
    known = [p for p in manifest.files if p.startswith("데이터사전_") or p == fallback]
    have = bool(known) and all(os.path.isfile(_local(root, p)) for p in known)
    if have and prev_app == info.get("app_version"):
        return  # 앱 판이 같으면 사전도 같다
    r = dev.open("/api/v1/dictionary")
    try:
        data = r.read()
        name = _disposition_name(r.headers.get("Content-Disposition")) or fallback
    finally:
        r.close()
    if not _DICT_RE.match(name):
        name = fallback  # 정해진 이름만 — 경로 · 드라이브(C:) · 대체 스트림(:)이 든 이름으로 폴더 밖에 쓰지 않게
    dest = _local(root, name)
    old = None
    if os.path.isfile(dest):
        with open(dest, "rb") as f:
            old = f.read()
    if old != data:
        with open(dest + ".part", "wb") as f:
            f.write(data)
        _replace(dest + ".part", dest)
        log("  데이터 사전  %s (%s)" % (name, _size(len(data))))
    manifest.set_file(name, len(data))


# ───────────────────────── 웹훅 받기 (listen)


def signature(secret, body):
    """`sha256=<HMAC-SHA256(secret, body)>` (16진 소문자) — 장비 WebhookSender.signature 와 같음."""
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def verify_signature(secret, body, header):
    """X-Methanics-Signature 가 맞는지 — 같은 시간에 견준다."""
    if not header or not secret:
        return False
    want = signature(secret, body).encode("ascii")
    got = header.strip().lower().encode("ascii", "replace")
    return hmac.compare_digest(want, got)


class Puller:
    """웹훅이 맡긴 받기를 하나씩 차례로 (같은 날이 이미 기다리면 합친다)."""

    def __init__(self, make_device, out, photos="rep", log=None, retries=2, records=True, allow_shrink=False, since=None):
        self.make_device = make_device
        self.out = out
        self.photos = photos
        self.log = log or Log()
        self.retries = retries
        self.records = records
        self.allow_shrink = allow_shrink
        self.since = since  # 켤 때 한 번 받기에만
        self.q = queue.Queue()
        self._pending = set()
        self._lock = threading.Lock()
        self.results = []
        self._thread = threading.Thread(target=self._run, name="methanics-pull", daemon=True)
        self._thread.start()

    def submit(self, day=None, why=""):
        key = day or "*"
        with self._lock:
            if key in self._pending:
                return False
            self._pending.add(key)
        self.q.put((day, why))
        return True

    def wait_idle(self, timeout=30.0):
        end = time.time() + timeout
        while time.time() < end:
            if self.q.unfinished_tasks == 0:
                return True
            time.sleep(0.05)
        return False

    def _run(self):
        while True:
            day, why = self.q.get()
            try:
                with self._lock:
                    self._pending.discard(day or "*")
                self.log("── 받기 시작%s%s" % ((" · " + why) if why else "", (" · " + day) if day else ""))
                dev = self.make_device()
                since = None
                if not day:
                    since, self.since = self.since, None  # --since 는 켤 때 한 번 받기에만
                res = pull(dev, self.out, photos=self.photos, since=since, force_days=[day] if day else (), retries=self.retries,
                           log=self.log, records=self.records, allow_shrink=self.allow_shrink)
                self.results.append(res)
            except PullError as e:
                self.log.error("── 받기 실패 — %s" % e.message)
                self.results.append(e)
            except Exception as e:  # noqa: BLE001 — 수신기는 계속 돌아야 한다
                self.log.error("── 받기 중 예상 못 한 오류 — %r" % (e,))
                self.results.append(e)
            finally:
                self.q.task_done()


class WebhookListener:
    """장비 웹훅을 받는 작은 HTTP 수신기 — 서명이 맞으면 바로 200 으로 답하고, 일은 [on_event] (빨리 끝나야 함)로 넘긴다."""

    def __init__(self, secret, port=9000, bind="0.0.0.0", path="/methanics", on_event=None, log=None, max_body=64 * 1024):
        self.secret = secret
        self.path = "/" + path.strip("/") if path.strip("/") else "/"
        self.on_event = on_event
        self.log = log or Log()
        self.max_body = max_body
        self._seen = collections.OrderedDict()
        self._seen_lock = threading.Lock()
        listener = self

        class Handler(http.server.BaseHTTPRequestHandler):
            server_version = "methanics_pull/" + __version__
            sys_version = ""

            def log_message(self, fmt, *args):  # http.server 기본 stderr 출력 끔
                pass

            def _reply(self, status, body):
                data = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path.split("?")[0] == listener.path:
                    return self._reply(200, {"ok": True, "service": "methanics_pull listen", "version": __version__})
                return self._reply(404, {"error": "not_found"})

            def do_POST(self):
                listener._handle(self)

        self._server = http.server.ThreadingHTTPServer((bind, port), Handler)
        self._server.daemon_threads = True
        self._thread = None

    @property
    def port(self):
        return self._server.server_address[1]

    def _handle(self, h):
        peer = h.client_address[0]
        try:
            n = int(h.headers.get("Content-Length") or -1)
        except ValueError:
            n = -1
        if n < 0:
            h.close_connection = True
            return h._reply(411, {"error": "length_required"})
        if n > self.max_body:
            h.close_connection = True
            return h._reply(413, {"error": "too_large"})
        body = h.rfile.read(n)  # 경로가 틀려도 본문을 먼저 읽는다 (안 읽고 답하면 윈도에서 연결이 끊김)
        if h.path.split("?")[0] != self.path:
            return h._reply(404, {"error": "not_found"})
        if not verify_signature(self.secret, body, h.headers.get("X-Methanics-Signature")):
            self.log("[웹훅] 서명이 맞지 않아 버림 — %s (비밀값 · 등록을 확인)" % peer)
            return h._reply(401, {"error": "bad_signature"})
        try:
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("not an object")
        except (ValueError, UnicodeDecodeError):
            return h._reply(400, {"error": "bad_json"})
        # 서명은 본문만 덮는다 — 머리글(X-Methanics-Event · X-Methanics-Delivery)은 바꿔 보낼 수 있어 쓰지 않는다
        event = payload.get("event")
        delivery = payload.get("delivery_id")
        if not isinstance(event, str) or not event or not isinstance(delivery, str) or not delivery:
            return h._reply(400, {"error": "bad_json"})
        h._reply(200, {"ok": True})  # 장비는 5초 안에 2xx 를 기다린다 — 일은 뒤에서
        with self._seen_lock:
            dup = delivery in self._seen
            self._seen[delivery] = True
            while len(self._seen) > 1000:
                self._seen.popitem(last=False)
        if dup:
            self.log("[웹훅] %s — 이미 받은 알림 (다시 보냄 · %s)" % (event, delivery))
            return
        if self.on_event:
            try:
                self.on_event(event, payload)
            except Exception as e:  # noqa: BLE001 — 수신기는 계속 돌아야 한다
                self.log.error("[웹훅] 처리 중 오류 — %r" % (e,))

    def start(self):
        self._thread = threading.Thread(target=self._server.serve_forever, name="methanics-listen", daemon=True)
        self._thread.start()
        return self

    def serve_forever(self):
        self._server.serve_forever()

    def stop(self):
        self._server.shutdown()
        self._server.server_close()


def describe_event(event, p):
    """알림 한 줄."""
    dev = p.get("device_id") or "?"
    if event in ("day.complete", "day.updated"):
        return "%s %s %s · 판 %s · 방문 %s · 사진 %s · rev %s" % (dev, event, p.get("day"), p.get("day_version"), p.get("visits"), p.get("photos"), p.get("rev"))
    if event == "visit.closed":
        return "%s 방문 끝 %s · 급이 %s g · CH4 %s g/d · CO2 %s g/d · valid %s · qc %s" % (
            dev, p.get("record_key"), p.get("feed_mass_g"), p.get("ch4_g_d"), p.get("co2_g_d"), p.get("valid"), p.get("qc_flags"))
    if event == "calibration.done":
        return "%s 교정 끝 %s · ok %s · 판 cal_ver %s%s" % (dev, p.get("record_key"), p.get("ok"), p.get("cal_ver"),
                                                    (" · 중단 " + str(p.get("aborted"))) if p.get("aborted") else "")
    if event == "recovery.done":
        return "%s CO2 Recovery 끝 %s · 판정 %s · FF %s → %s" % (dev, p.get("record_key"), p.get("verdict"), p.get("ff_old"), p.get("ff_new"))
    if event == "alarm":
        return "%s 경보 %s %s" % (dev, p.get("code"), "켜짐" if p.get("active") else "풀림")
    if event == "ping":
        return "%s 시험 알림(ping) 받음 — 웹훅이 잘 닿습니다" % dev
    return "%s %s" % (dev, event)


def make_event_handler(puller, log, pull_on_visit=False):
    def on_event(event, payload):
        log("[웹훅] " + describe_event(event, payload))
        day = payload.get("day")
        if event in ("day.complete", "day.updated") and isinstance(day, str) and _DAY_RE.match(day):
            puller.submit(day, event)
        elif event == "visit.closed" and pull_on_visit and isinstance(day, str) and _DAY_RE.match(day):
            puller.submit(day, event)

    return on_event


# ───────────────────────── merge


def _q(name):
    return '"' + name.replace('"', '""') + '"'


def _version_tuple(v):
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return (0,)


def merge(in_dir, out_path, day_from=None, day_to=None, overwrite=False, strict=False, schema=None, log=None):
    """하루 파일들 → SQLite 하나 (같은 스키마 · 표마다 INSERT OR IGNORE). 돌려줌: 끝 코드."""
    log = log or Log()
    base = os.path.join(in_dir, "days")
    if not os.path.isdir(base):
        raise PullError("'%s' 에 days 폴더가 없습니다 — --in 은 <out>/METHANICS/<장비 ID> 폴더입니다." % in_dir, EXIT_USAGE)
    files = []
    for dirpath, _dirs, names in os.walk(base):
        for n in names:
            m = _DAY_FILE_RE.match(n)
            if not m:
                continue
            day = m.group("day")
            if day_from and day < day_from or day_to and day > day_to:
                continue
            if schema is not None and int(m.group("x")) != schema:
                continue
            files.append((day, int(m.group("x")), m.group("dev"), os.path.join(dirpath, n)))
    files.sort()
    if not files:
        raise PullError("합칠 하루 파일이 없습니다 (%s · %s ~ %s)." % (base, day_from or "처음", day_to or "끝"), EXIT_FAIL)
    majors = sorted({f[1] for f in files})
    if len(majors) > 1:
        raise PullError("스키마 판이 다른 파일이 섞여 있습니다 (_x%s) — --schema N 으로 하나를 고르세요." % ", _x".join(map(str, majors)), EXIT_USAGE)
    devices = sorted({f[2] for f in files})
    if len(devices) > 1:
        raise PullError("다른 장비의 파일이 섞여 있습니다 (%s) — 장비마다 따로 합치세요." % ", ".join(devices), EXIT_USAGE)
    dupdays = [d for d, c in collections.Counter(f[0] for f in files).items() if c > 1]
    if dupdays:
        log("  주의: 같은 날 파일이 둘 이상 있습니다 (%s) — 겹치는 줄은 건너뜁니다." % ", ".join(sorted(dupdays)))
    if os.path.exists(out_path) and not overwrite:
        raise PullError("'%s' 가 이미 있습니다 — 새로 만들려면 --overwrite." % out_path, EXIT_USAGE)
    out_dir = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(out_dir, exist_ok=True)
    part = out_path + ".part"
    _remove(part)

    log("합치기: %d일 (%s ~ %s) → %s" % (len(files), files[0][0], files[-1][0], out_path))
    con = sqlite3.connect(part, isolation_level=None)
    try:
        con.execute("PRAGMA journal_mode=OFF")
        con.execute("PRAGMA synchronous=OFF")
        tables = collections.OrderedDict()  # 이름 → 열 목록 (만든 표)
        pending_views = collections.OrderedDict()  # 뷰는 표를 다 채운 뒤 만든다

        def create_from(alias):
            rows = con.execute(
                "SELECT type, name, sql FROM %s.sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%%' "
                "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END, rowid" % alias
            ).fetchall()
            for typ, name, sql in rows:
                if typ == "table" and name not in tables:
                    con.execute(sql)
                    tables[name] = [r[1] for r in con.execute("PRAGMA main.table_info(%s)" % _q(name))]
                elif typ == "index":
                    exists = con.execute("SELECT 1 FROM main.sqlite_master WHERE type='index' AND name=?", (name,)).fetchone()
                    if not exists:
                        con.execute(sql)
                elif typ in ("view", "trigger") and name not in pending_views:
                    pending_views[name] = sql

        metas = []
        dups = collections.Counter()
        dup_notes = []
        totals = collections.Counter()
        no_pk_warned = set()
        for idx, (day, _x, _dev, path) in enumerate(files, 1):
            con.execute("ATTACH DATABASE ? AS src", (path,))
            try:
                create_from("src")  # 첫 파일에서 만들고, 뒤 파일에 새 표가 있으면 더한다
                src_tables = {r[0] for r in con.execute("SELECT name FROM src.sqlite_master WHERE type='table'")}
                meta = dict(con.execute("SELECT key, value FROM src.export_meta").fetchall()) if "export_meta" in src_tables else {}
                meta["_day"] = day
                metas.append(meta)
                con.execute("BEGIN")
                for t, cols in tables.items():
                    if t == "export_meta" or t not in src_tables:
                        continue
                    info = con.execute("PRAGMA src.table_info(%s)" % _q(t)).fetchall()
                    src_cols = [r[1] for r in info]
                    for r in info:  # 뒤 판(부판 + 1)에 더해진 열
                        if r[1] not in cols:
                            con.execute("ALTER TABLE main.%s ADD COLUMN %s %s" % (_q(t), _q(r[1]), r[2] or ""))
                            cols.append(r[1])
                            log("  %s: 열 %s.%s 를 더함 (뒤 판 파일)" % (day, t, r[1]))
                    use = [c for c in cols if c in src_cols]
                    col_sql = ", ".join(_q(c) for c in use)
                    n_src = con.execute("SELECT COUNT(*) FROM src.%s" % _q(t)).fetchone()[0]
                    cur = con.execute("INSERT OR IGNORE INTO main.%s (%s) SELECT %s FROM src.%s" % (_q(t), col_sql, col_sql, _q(t)))
                    inserted = cur.rowcount if cur.rowcount >= 0 else n_src
                    if t.startswith("export_"):
                        continue  # 사전 표는 한 번만 (기본 키로 겹침 제거)
                    totals[t] += inserted
                    if t not in no_pk_warned and not any(r[5] for r in info):
                        no_pk_warned.add(t)
                        log("  주의: 표 %s 에 기본 키가 없어 겹침을 가릴 수 없습니다." % t)
                    want = meta.get("rows." + t)
                    if want is not None and str(n_src) != str(want):
                        log("  주의: %s %s 줄 수 %d 가 export_meta rows.%s=%s 와 다릅니다 (파일이 깨졌을 수 있음)." % (day, t, n_src, t, want))
                    if n_src - inserted > 0:
                        dups[t] += n_src - inserted
                        dup_notes.append("%s %s %d줄" % (day, t, n_src - inserted))
                con.execute("COMMIT")
            finally:
                con.execute("DETACH DATABASE src")
            if idx % 10 == 0 or idx == len(files):
                log.progress("  %d/%d  %s" % (idx, len(files), day))
        for sql in pending_views.values():
            con.execute(sql)

        # export_meta — 하루 파일들의 줄 대신 요약
        first, last = metas[0], metas[-1]
        offsets = sorted({m.get("utc_offset_min") for m in metas if m.get("utc_offset_min") is not None}, key=lambda v: int(v))
        summary = collections.OrderedDict()
        summary["format"] = first.get("format", FORMAT)
        versions = [m.get("export_schema_version") for m in metas if m.get("export_schema_version")]
        summary["export_schema_version"] = max(versions, key=_version_tuple) if versions else ""
        summary["file_kind"] = "merged"
        for k in ("device_id", "site_id", "app_version", "algo_ver", "timezone"):
            if last.get(k) is not None:
                summary[k] = last.get(k)
        summary["utc_offset_min"] = first.get("utc_offset_min", offsets[0] if offsets else "0")
        if len(offsets) > 1:
            summary["utc_offset_min_values"] = ",".join(offsets)
        summary["from_day"] = files[0][0]
        summary["to_day"] = files[-1][0]
        summary["days"] = str(len({f[0] for f in files}))
        incomplete = [m["_day"] for m in metas if m.get("complete") == "0"]
        if incomplete:
            summary["days_incomplete"] = ",".join(incomplete)
        summary["merged_utc_ms"] = str(int(time.time() * 1000))
        summary["merged_by"] = "methanics_pull.py " + __version__
        for t in tables:
            if not t.startswith("export_"):
                summary["rows." + t] = str(con.execute("SELECT COUNT(*) FROM main.%s" % _q(t)).fetchone()[0])
        for t, n in dups.items():
            summary["duplicates." + t] = str(n)
        if "export_meta" in tables:
            con.execute("BEGIN")
            con.executemany("INSERT OR REPLACE INTO export_meta (key, value) VALUES (?, ?)", list(summary.items()))
            con.execute("COMMIT")
    finally:
        con.close()
    os.replace(part, out_path)

    log("끝 — " + " · ".join("%s %d" % (t, totals[t]) for t in totals if totals[t]))
    if len(offsets) > 1:
        log("  주의: 날마다 UTC 차이가 다릅니다 (%s분 — 일광 절약 시간). v_* 뷰의 현지 시각은 첫 날 값을 씁니다." % ", ".join(offsets))
    if dups:
        log("  겹친 줄 %d (건너뜀): %s" % (sum(dups.values()), "; ".join(dup_notes[:20]) + (" …" if len(dup_notes) > 20 else "")))
        log("  하루 파일은 서로 겹치지 않아야 합니다 — 지난 날 파일이 옛 판이면 그날을 다시 받으세요 (pull --since YYYY-MM-DD).")
        return EXIT_FAIL if strict else EXIT_OK
    log("  겹친 줄 없음 (기본 키 기준).")
    return EXIT_OK


# ───────────────────────── now · stream · info


def _fmt_live(j):
    ts = j.get("ts")
    when = dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%H:%M:%SZ") if isinstance(ts, (int, float)) else "--:--:--"

    def num(k, fmt):
        v = j.get(k)
        return fmt % v if isinstance(v, (int, float)) else "—"

    visit = j.get("visit") or {}
    alarms = j.get("alarms") or []
    return "%s %-8s CH4 %s ppm  CO2 %s ppm  Q %s L/s  T %s C  head %s%s%s" % (
        when, j.get("state") or "?", num("ch4_ppm", "%.2f"), num("co2_ppm", "%.1f"), num("q_stp", "%.2f"),
        num("pipe_t", "%.1f"), j.get("head") if j.get("head") is not None else "—",
        ("  방문 %s (%ss)" % (visit.get("record_key"), visit.get("seconds"))) if visit else "",
        ("  경보 " + ",".join(map(str, alarms))) if alarms else "",
    )


def stream(dev, log, count=None, raw=False, reconnect=True):
    """SSE /api/v1/stream — 1초마다 한 줄. 끊기면 다시 붙는다 (Ctrl+C 로 끝)."""
    seen = 0
    wait = 3.0
    while True:
        try:
            r = dev.open("/api/v1/stream", headers={"Accept": "text/event-stream"}, timeout=30, retry=False)
        except PullError as e:
            if not reconnect or e.code in (EXIT_AUTH,) or e.error == "too_many_streams":
                raise
            log.error("흐름 연결 실패 — %s · %.0f초 뒤 다시" % (e.message, wait))
            _sleep(wait)
            continue
        try:
            data = []
            while True:
                line = r.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").rstrip("\r\n")
                if text.startswith("retry:"):
                    try:
                        wait = int(text[6:].strip()) / 1000.0
                    except ValueError:
                        pass
                elif text.startswith("data:"):
                    data.append(text[5:].lstrip())
                elif text == "" and data:
                    payload = "\n".join(data)
                    data = []
                    if raw:
                        log(payload)
                    else:
                        try:
                            log(_fmt_live(json.loads(payload)))
                        except ValueError:
                            log(payload)
                    seen += 1
                    if count is not None and seen >= count:
                        return EXIT_OK
        except (OSError, http.client.HTTPException) as e:
            log.error("흐름이 끊김 — %s" % e)
        finally:
            r.close()
        if not reconnect:
            return EXIT_OK
        log.error("흐름이 끝남 — %.0f초 뒤 다시 붙습니다" % wait)
        _sleep(wait)


# ───────────────────────── 웹훅 등록


def _local_ip_for(host, port):
    """장비로 가는 길의 이 PC 주소 (UDP connect — 실제로 보내지는 않음)."""
    try:
        fam, _t, _p, _c, addr = socket.getaddrinfo(host, port, 0, socket.SOCK_DGRAM)[0]
        s = socket.socket(fam, socket.SOCK_DGRAM)
        try:
            s.connect(addr)
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return None


def register_webhook(dev, url, events=None, log=None):
    log = log or dev.log
    payload = {"url": url}
    if events:
        payload["events"] = list(events)
    return dev.json("/api/v1/webhook", method="PUT", payload=payload, retry=False)


# ───────────────────────── 명령줄


EPILOG = r"""
예:
  python methanics_pull.py pull --host mtx-0001.local --key mtx_XXXX --out D:\methanics
  python methanics_pull.py pull --host 192.168.1.50 --code 123456 --out D:\methanics --photos all
  python methanics_pull.py register-webhook --host 192.168.1.50 --key mtx_XXXX --url http://192.168.1.20:9000/methanics
  python methanics_pull.py listen --port 9000 --secret <비밀값> --host 192.168.1.50 --key mtx_XXXX --out D:\methanics
  python methanics_pull.py merge --in D:\methanics\METHANICS\MTX-0001 --out D:\methanics\all.sqlite --from 2026-12-01
  python methanics_pull.py now --host 192.168.1.50 --key mtx_XXXX

웹훅을 curl 로 등록 (Windows cmd — PowerShell 은 curl.exe):
  curl -X PUT -H "X-Api-Key: mtx_XXXX" -H "Content-Type: application/json" ^
       -d "{\"url\":\"http://192.168.1.20:9000/methanics\",\"events\":[\"day.complete\",\"day.updated\"]}" ^
       http://192.168.1.50:8787/api/v1/webhook
  → 답의 "secret" 을 listen --secret 에 (한 번만 보임)

끝 코드: 0 성공 · 1 실패 · 2 쓰는 법 · 3 인증(401/403/429) · 4 장비가 파일을 못 만듦(503 시뮬레이션 · DB) · 5 받은 파일이 깨짐
안내: docs/3_로컬_데이터_받기_PC.md (공개 저장소 Methanics-HMI-Public)
"""


def _day_arg(text):
    t = text.strip()
    try:
        if _DAY_RE.match(t) and dt.date.fromisoformat(t).isoformat() == t:
            return t
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("날짜는 YYYY-MM-DD (예: 2026-12-01)")


def _read_secret_file(path, what):
    try:
        with open(path, "r", encoding="utf-8") as f:
            v = f.read().strip()
    except OSError as e:
        raise PullError("%s 파일을 읽지 못했습니다: %s" % (what, e), EXIT_USAGE)
    if not v:
        raise PullError("%s 파일이 비었습니다: %s" % (what, path), EXIT_USAGE)
    return v


def _conn_parent(port_flags=("--port",)):
    conn = argparse.ArgumentParser(add_help=False)
    g = conn.add_argument_group("장비 연결")
    g.add_argument("--host", required=True, help="장비 주소 — mtx-0001.local 또는 IP (안 찾아지면 IP) · 192.168.1.50:8787 꼴도 됨")
    g.add_argument(*port_flags, dest="port", type=int, default=DEFAULT_PORT, help="장비 포트 (기본 8787 · 설정 local_data.port)")
    g.add_argument("--key", help="상시 받기 API 키 (X-Api-Key). 환경 변수 METHANICS_API_KEY 도 됨")
    g.add_argument("--key-file", help="키를 담은 파일 (작업 스케줄러 명령줄에 키가 보이지 않게)")
    g.add_argument("--code", help="임시 받기 6자리 코드 (장비 화면 · HTTP Basic 아이디 data)")
    g.add_argument("--timeout", type=float, default=180.0, help="응답 기다림 초 (기본 180 — 하루 파일을 만드는 시간 포함)")
    g.add_argument("--log", help="출력을 이 파일에도 덧붙임 (UTF-8)")
    g.add_argument("--quiet", action="store_true", help="오류만 출력")
    return conn


def build_parser():
    conn = _conn_parent()
    conn_listen = _conn_parent(("--device-port",))  # listen 의 --port 는 이 PC 가 듣는 포트

    pullopt = argparse.ArgumentParser(add_help=False)
    p = pullopt.add_argument_group("받기")
    p.add_argument("--out", required=True, help=r"받을 폴더 — 그 안에 METHANICS\<장비 ID>\ 를 만듦 (USB 내보내기와 같은 구조)")
    p.add_argument("--photos", choices=("none", "rep", "all"), default="rep", help="사진: none 안 받음 · rep 방문 대표 사진만(기본) · all 전부")
    p.add_argument("--since", type=_day_arg, help="이 날부터 다시 확인 (YYYY-MM-DD · 기본: manifest 의 마지막으로 받은 날의 전날)")
    p.add_argument("--no-records", action="store_true", help="기록 파일(records.sqlite)을 받지 않음")
    p.add_argument("--no-gzip", action="store_true", help="gzip 으로 받지 않음")
    p.add_argument("--retries", type=int, default=2, help="SHA-256 이 다르면 다시 받는 횟수 (기본 2)")
    p.add_argument("--allow-shrink", action="store_true",
                   help="장비 파일의 1초 값이 PC 파일보다 적어도 바꿈 (기본은 PC 파일을 지킴 — 장비 보관 기한 뒤)")

    ap = argparse.ArgumentParser(
        prog="methanics_pull.py",
        description="메타닉스 장비의 로컬 데이터 HTTP API(포트 8787)에서 같은 망의 PC 로 데이터를 받습니다 — USB 내보내기와 같은 폴더.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--version", action="version", version="%(prog)s " + __version__)
    sub = ap.add_subparsers(dest="cmd", metavar="명령")
    sub.required = True

    sp = sub.add_parser("pull", parents=[conn, pullopt], help="받기 (바뀐 날만 · 작업 스케줄러로 하루 한 번)",
                        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=EPILOG)
    sp.add_argument("--day", action="append", type=_day_arg, default=[], help="이 날을 꼭 확인 (여러 번 줄 수 있음)")

    sl = sub.add_parser("listen", parents=[conn_listen, pullopt], help="웹훅 수신기 — 하루 마감 알림이 오면 그날을 바로 받음",
                        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=EPILOG)
    sl.add_argument("--port", "--listen-port", dest="listen_port", type=int, default=9000,
                    help="이 PC 에서 들을 포트 (기본 9000). 장비 포트는 --device-port (기본 8787)")
    sl.add_argument("--bind", default="0.0.0.0", help="들을 주소 (기본 0.0.0.0 — 모든 인터페이스)")
    sl.add_argument("--path", default="/methanics", help="받을 경로 (기본 /methanics — 등록한 URL 과 같게)")
    sl.add_argument("--secret", help="register-webhook 가 준 서명용 비밀값")
    sl.add_argument("--secret-file", help="비밀값을 담은 파일")
    sl.add_argument("--no-initial-pull", action="store_true", help="켤 때 한 번 받기를 하지 않음")
    sl.add_argument("--pull-on-visit", action="store_true", help="visit.closed 알림에도 그날을 받음 (기본은 기록만)")

    sr = sub.add_parser("register-webhook", parents=[conn], help="이 PC 를 장비 웹훅으로 등록 · 비밀값을 한 번 보여 줌")
    sr.add_argument("--url", help="알림을 받을 주소 (기본: 장비로 가는 이 PC 주소 + --listen-port + --path)")
    sr.add_argument("--listen-port", dest="listen_port", type=int, default=9000)
    sr.add_argument("--path", default="/methanics")
    sr.add_argument("--events", help="받을 이벤트 (쉼표로) — 기본 전부: " + ",".join(WEBHOOK_EVENTS))
    sr.add_argument("--secret-file", help="받은 비밀값을 이 파일에도 씀 (listen --secret-file 로 읽음)")
    sr.add_argument("--test", action="store_true", help="등록한 뒤 ping 을 한 번 보내 봄 (listen 이 켜져 있어야)")

    sw = sub.add_parser("webhook", parents=[conn], help="등록된 웹훅 보기 · 시험(ping) · 지우기")
    sw.add_argument("action", choices=("show", "test", "delete"))

    sm = sub.add_parser("merge", help="하루 파일들을 SQLite 하나로 합침")
    sm.add_argument("--in", dest="in_dir", required=True, help=r"<out>\METHANICS\<장비 ID> 폴더")
    sm.add_argument("--out", required=True, help="만들 SQLite 파일")
    sm.add_argument("--from", dest="day_from", type=_day_arg, help="이 날부터 (YYYY-MM-DD)")
    sm.add_argument("--to", dest="day_to", type=_day_arg, help="이 날까지 (YYYY-MM-DD)")
    sm.add_argument("--schema", type=int, help="내보내기 스키마 판 (파일 이름 _xN) — 판이 섞여 있을 때")
    sm.add_argument("--overwrite", action="store_true", help="--out 이 있으면 새로 만듦")
    sm.add_argument("--strict", action="store_true", help="겹친 줄이 있으면 끝 코드 1")
    sm.add_argument("--log", help="출력을 이 파일에도 덧붙임")
    sm.add_argument("--quiet", action="store_true")

    sub.add_parser("info", parents=[conn], help="장비 정보 (/api/v1/info)")
    sn = sub.add_parser("now", parents=[conn], help="지금 1초 값 한 줄 (/api/v1/now)")
    sn.add_argument("--raw", action="store_true", help="JSON 한 줄로")
    ss = sub.add_parser("stream", parents=[conn], help="1초 값을 따라 봄 (SSE /api/v1/stream · Ctrl+C 로 끝)")
    ss.add_argument("--count", type=int, help="이만큼 받고 끝")
    ss.add_argument("--raw", action="store_true", help="JSON 그대로")
    return ap


def _device_from(args, log):
    key = args.key
    if not key and getattr(args, "key_file", None):
        key = _read_secret_file(args.key_file, "키")
    if not key and not args.code:
        key = os.environ.get("METHANICS_API_KEY") or None
    if key and args.code:
        raise PullError("--key 와 --code 중 하나만 주세요.", EXIT_USAGE)
    return Device(args.host, args.port, key=key, code=args.code, timeout=args.timeout,
                  use_gzip=not getattr(args, "no_gzip", False), log=log)


def _require_auth(dev):
    if not dev.key and not dev.code:
        raise PullError("인증 정보가 없습니다 — --key / --key-file (상시 받기 키) 또는 --code (임시 6자리 코드)를 주세요.", EXIT_USAGE)


def main(argv=None):
    _setup_console()
    parser = build_parser()
    args = parser.parse_args(argv)
    log = Log(getattr(args, "log", None), getattr(args, "quiet", False))
    try:
        return _run(args, log)
    except PullError as e:
        log.error("오류: " + e.message)
        return e.code
    except KeyboardInterrupt:
        log.error("멈춤 (Ctrl+C)")
        return EXIT_FAIL
    finally:
        log.close()


def _run(args, log):
    cmd = args.cmd
    if cmd == "merge":
        return merge(args.in_dir, args.out, args.day_from, args.day_to, args.overwrite, args.strict, args.schema, log)

    dev = _device_from(args, log)
    _require_auth(dev)

    if cmd == "pull":
        res = pull(dev, args.out, photos=args.photos, since=args.since, force_days=args.day,
                   records=not args.no_records, retries=args.retries, log=log, allow_shrink=args.allow_shrink)
        return res.code

    if cmd == "info":
        log(json.dumps(dev.json("/api/v1/info"), ensure_ascii=False, indent=2))
        return EXIT_OK

    if cmd == "now":
        j = dev.json("/api/v1/now")
        log(json.dumps(j, ensure_ascii=False) if args.raw else json.dumps(j, ensure_ascii=False, indent=2))
        return EXIT_OK

    if cmd == "stream":
        return stream(dev, log, count=args.count, raw=args.raw)

    if cmd in ("register-webhook", "webhook"):
        if not dev.key:
            raise PullError(_API_MESSAGES["key_required"], EXIT_USAGE)

    if cmd == "register-webhook":
        url = args.url
        if not url:
            ip = _local_ip_for(dev.host, dev.port)
            if not ip:
                raise PullError("장비로 가는 이 PC 주소를 찾지 못했습니다 — --url http://<이 PC IP>:9000/methanics 를 주세요.", EXIT_USAGE)
            url = "http://%s:%d/%s" % (_url_host(ip), args.listen_port, args.path.strip("/"))
        events = None
        if args.events:
            events = [e.strip() for e in args.events.split(",") if e.strip()]
            bad = [e for e in events if e not in WEBHOOK_EVENTS]
            if bad:
                raise PullError("모르는 이벤트: %s — 쓸 수 있는 것: %s" % (", ".join(bad), ", ".join(WEBHOOK_EVENTS)), EXIT_USAGE)
        j = register_webhook(dev, url, events, log)
        secret = j.get("secret")
        log("웹훅을 등록했습니다 — 키 「%s」 · 주소 %s · 이벤트 %s" % (j.get("key_name"), j.get("url"), ", ".join(j.get("events") or [])))
        if secret:
            log("")
            log("서명용 비밀값 (화면에 지금 한 번만 보입니다 · --log 파일에는 쓰지 않음 — 잃어버리면 register-webhook 를 다시 하세요):")
            log.secret("    " + secret)
            if args.secret_file:
                with open(args.secret_file, "w", encoding="utf-8") as f:
                    f.write(secret + "\n")
                log("  → %s 에도 썼습니다 (이 파일은 남이 보지 않게 두세요)." % args.secret_file)
            port = urllib.parse.urlsplit(url).port or 80
            log("")
            log("받기 (이 PC 에서 켜 둠):")
            log("    python methanics_pull.py listen --port %d --%s --host %s%s --key-file <키 파일> --out <받을 폴더>"
                % (port, ("secret-file " + args.secret_file) if args.secret_file else "secret <위 비밀값>", dev.host,
                   "" if dev.port == DEFAULT_PORT else " --device-port %d" % dev.port))
        if args.test:
            t = dev.json("/api/v1/webhook/test", method="POST", payload={}, retry=False)
            r = t.get("result") or {}
            log("시험 ping: %s (HTTP %s%s)" % ("닿음" if t.get("ok") else "실패", r.get("status"), (" · " + str(r.get("error"))) if r.get("error") else ""))
            return EXIT_OK if t.get("ok") else EXIT_FAIL
        return EXIT_OK

    if cmd == "webhook":
        if args.action == "show":
            log(json.dumps(dev.json("/api/v1/webhook"), ensure_ascii=False, indent=2))
            return EXIT_OK
        if args.action == "delete":
            dev.json("/api/v1/webhook", method="DELETE", retry=False)
            log("웹훅을 지웠습니다.")
            return EXIT_OK
        t = dev.json("/api/v1/webhook/test", method="POST", payload={}, retry=False)
        r = t.get("result") or {}
        log("시험 ping: %s (HTTP %s%s)" % ("닿음" if t.get("ok") else "실패", r.get("status"), (" · " + str(r.get("error"))) if r.get("error") else ""))
        return EXIT_OK if t.get("ok") else EXIT_FAIL

    if cmd == "listen":
        secret = args.secret or (_read_secret_file(args.secret_file, "비밀값") if args.secret_file else None)
        if not secret:
            raise PullError("--secret 또는 --secret-file 이 필요합니다 (register-webhook 가 준 비밀값).", EXIT_USAGE)
        out, photos, retries = args.out, args.photos, args.retries

        def make_device():
            return _device_from(args, log)

        puller = Puller(make_device, out, photos=photos, log=log, retries=retries, records=not args.no_records,
                        allow_shrink=args.allow_shrink, since=args.since)
        try:
            listener = WebhookListener(secret, port=args.listen_port, bind=args.bind, path=args.path,
                                       on_event=make_event_handler(puller, log, args.pull_on_visit), log=log)
        except OSError as e:
            raise PullError("포트 %d 를 열지 못했습니다 — 다른 프로그램이 쓰는지 확인하세요 (%s)." % (args.listen_port, e), EXIT_FAIL)
        log("웹훅 수신기: http://%s:%d%s (장비 %s:%d · 받을 폴더 %s) — Ctrl+C 로 끝"
            % (args.bind, listener.port, listener.path, dev.host, dev.port, out))
        log("  윈도 방화벽이 묻거나 막으면 이 포트를 「개인 네트워크」에서 허용하세요 (안내서 문제 해결).")
        if not args.no_initial_pull:
            puller.submit(None, "켤 때 한 번")
        try:
            listener.serve_forever()
        finally:
            listener.stop()
        return EXIT_OK

    raise PullError("모르는 명령: %s" % cmd, EXIT_USAGE)


if __name__ == "__main__":
    sys.exit(main())
