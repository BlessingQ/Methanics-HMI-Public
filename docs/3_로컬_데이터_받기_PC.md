# 로컬 데이터 받기 — 같은 망의 PC 로 (HTTP API · `methanics_pull.py`)

장비 앱은 같은 망(현장 LTE 라우터의 Wi-Fi · LAN)에 있는 PC 가 데이터를 받아 갈 수 있게 **읽기 전용 HTTP API**(포트 8787)를 엽니다.
받는 PC 에서 이 저장소의 **`tools/methanics_pull.py`** 를 돌리면 **USB 내보내기와 똑같은 폴더**가 PC 에 생깁니다 — 1초 원시값 · 1분 평균 · 방문 · 하루 평균 · 교정 · 경보 · 사진.
관제 서버로 올리는 길(인터넷)과는 따로입니다. 서로 영향을 주지 않습니다.

| 단계 | 할 일 | 걸리는 시간 |
|---|---|---|
| 1 | 장비에서 켜기 — 상시 받기 · API 키 (또는 임시 코드) | 5분 |
| 2 | PC 준비 — 파이썬 · 스크립트 | 10분 |
| 3 | 받기 (`pull`) | 처음 한 번은 장비에 있는 만큼 (하루 약 11 MB) |
| 4 | 매일 자동 — 작업 스케줄러 **또는** 웹훅 수신기 (`listen`) | 10분 |
| 5 | 필요할 때 — 하루 파일 합치기 (`merge`) · 실시간 값 (`now` · `stream`) | — |

---

## 1. API 한눈에

- **장비가 서버, PC 가 가져갑니다 (pull).** 장비가 데이터를 밀어 보내지 않습니다. PC 가 꺼져 있었으면 다음에 켤 때 빠진 날까지 받습니다.
- **웹훅**은 알림만 보냅니다 — 하루가 마감되면 장비가 PC 에 짧은 알림을 보내고, PC 는 알림을 받고 API 로 그날을 가져갑니다 (6장).
- **읽기만** 합니다. 장비 설정 · 제어 명령은 없습니다. 쓰는 요청은 받는 쪽이 자기 웹훅을 등록 · 지우는 것뿐입니다.
- **사설 주소(192.168.x · 10.x · 172.16~31.x · 169.254.x)에서 온 요청만** 받습니다. 라우터에서 포트 포워딩을 하지 않습니다.
- 인증을 5번 틀리면 그 PC 주소를 5분 막습니다. 동시에 처리하는 요청은 4개, 실시간 흐름은 4개까지입니다. HTTP 평문입니다 (같은 망 안 · 읽기 전용).

### 두 모드

| | 상시 받기 (프로그램용 · 주로 이것) | 임시 받기 (사람용) |
|---|---|---|
| 켜기 | 장비 화면 [기록] → [데이터 제공] → 「상시 받기」 켜기 (관리자 PIN) | 장비 화면 [기록] → [데이터 제공] → 「임시 받기」 [켜기] |
| 인증 | 머리글 `X-Api-Key: <키>` — 기관마다 따로 · 화면에서 만들고 지움 · `--key` | HTTP Basic — 아이디 `data` · 비밀번호는 6자리 코드 (켤 때마다 새로) · `--code` |
| 꺼짐 | 끌 때까지 (앱을 다시 켜도 켜진 채) | 60분 뒤 · [30분 더] · [끄기] · 앱 재시작 |
| 웹훅 | 됨 | 안 됨 |

설정 파일 `/etc/methanics/config.yaml` 의 `local_data:` 에는 포트(`port`, 기본 8787)와 임시 받기 시간(`auto_off_min`, 기본 60분)만 있습니다. 켜기 · 끄기 · 키는 화면에서 합니다 (키는 설정 파일에 두지 않음).

### 요청 (v1)

| 요청 | 내용 |
|---|---|
| `GET /` | 사람용 쪽 (브라우저 · 임시 코드로) — 최근 날짜 목록 · [받기] · 데이터 사전 |
| `GET /api/v1/info` | 장비 ID · 현장 · 앱 버전 · 내보내기 스키마 판 · 시간대 · 장비 시각 · `time_synced` · 모드 · 받을 수 있는 날짜 |
| `GET /api/v1/days?since=YYYY-MM-DD` | 날짜마다 `day_version` · `complete` · 예상 크기 · 방문 수 · 사진 수 (`since` 가 없으면 전부) |
| `GET /api/v1/day/YYYY-MM-DD.sqlite` | 하루 파일 — `ETag` = `day_version` · `X-Content-SHA256` · `X-Day-Complete` · `If-None-Match` 가 같으면 `304` · `Accept-Encoding: gzip` 이면 gzip |
| `GET /api/v1/records.sqlite` | 기록 파일 (1초 · 1분을 뺀 모든 표, 장비에 있는 전체 기간) |
| `GET /api/v1/photos/YYYY-MM-DD` | 그날 사진 목록 (JSON — 이름 · 방문 · 순번 · 크기 · 대표 여부 · 장비에 있나) |
| `GET /api/v1/photos/YYYY-MM-DD/<이름>.jpg` | 사진 한 장 |
| `GET /api/v1/dictionary` | 데이터 사전 (`데이터사전_v1.md`) |
| `GET /api/v1/now` | 지금 1초 값 한 줄 (JSON · `raw_1s` 열 이름 그대로 + 상태 · 진행 중 방문 · 켜진 경보) |
| `GET /api/v1/stream` | 1초마다 한 줄 (SSE `data: {…}`) |
| `PUT` · `GET` · `DELETE /api/v1/webhook` · `POST /api/v1/webhook/test` | 웹훅 등록 · 보기 · 지우기 · 시험 (상시 키로만 · 6장) |

---

## 2. 장비에서 켜기

1. 장비 화면 **[기록] → [데이터 제공]** 에서 **「상시 받기」** 를 켭니다 (관리자 PIN).
2. **[키 만들기]** → 받아 갈 기관 이름(예: `기관 A`)을 넣습니다. 키(`mtx_` 로 시작)가 **한 번만** 보입니다 — 적어 두세요. 잃어버리면 그 키를 지우고 새로 만듭니다.
3. 화면에 보이는 **장비 주소**를 적어 둡니다 — `http://mtx-0001.local:8787` 과 IP 주소(예: `192.168.1.50`).
   - `.local` 이름은 윈도 10 · 11 · 맥에서 대개 됩니다. 안 되면 IP 를 씁니다 (11장).
4. **LTE 라우터에서 장비 IP 를 고정**합니다 (DHCP 고정 할당) — 주소가 바뀌면 스크립트 · 작업 스케줄러를 고쳐야 합니다 (11장).

현장 노트북에서 그때그때 받을 때는 같은 화면의 「임시 받기」 [켜기] → 브라우저에서 `http://<장비 IP>:8787/` → 아이디 `data`, 비밀번호 = 화면의 6자리 코드.

---

## 3. PC 준비 — 파이썬 · 스크립트

1. **파이썬 3.8 이상**을 설치합니다 (3.12 권장 · 추가 패키지 없음).
   - 윈도: <https://www.python.org/downloads/> 설치 파일을 실행하고 첫 화면에서 **「Add python.exe to PATH」** 를 체크합니다. 또는 명령 프롬프트에서 `winget install Python.Python.3.12`.
   - 확인: 새 명령 프롬프트에서 `python --version` (또는 `py --version`). `python` 을 쳤는데 Microsoft Store 가 열리면 아직 설치가 안 된 것입니다.
   - 맥 · 리눅스는 대개 이미 있습니다 — 아래 명령의 `python` 을 `python3` 로.
2. **작업 폴더**를 만들고(예: `D:\methanics`) 스크립트를 받습니다.

   ```bat
   mkdir D:\methanics
   cd /d D:\methanics
   curl.exe -L -o methanics_pull.py https://raw.githubusercontent.com/BlessingQ/Methanics-HMI-Public/main/tools/methanics_pull.py
   ```

   (GitHub 저장소 `tools/methanics_pull.py` 를 열어 [Download raw file] 로 받아도 됩니다.)
3. **키 파일** — 메모장으로 `D:\methanics\key.txt` 에 키 한 줄만 적어 저장합니다. 명령줄 · 작업 스케줄러에 키가 보이지 않게 `--key-file` 로 읽습니다. 이 폴더는 남이 보지 않게 둡니다.
4. **연결 확인**

   ```bat
   python methanics_pull.py info --host 192.168.1.50 --key-file key.txt
   ```

   장비 ID · 앱 버전 · `"mode": "always_on"` 이 보이면 됩니다. 안 되면 11장.

---

## 4. 받기 (`pull`)

```bat
python methanics_pull.py pull --host 192.168.1.50 --key-file key.txt --out D:\methanics
```

하는 일:

1. `info` 로 장비 ID 를 확인하고 `D:\methanics\METHANICS\<장비 ID>\` 에 받습니다 (10장 폴더 — USB 내보내기와 같음).
2. `days?since=<마지막으로 받은 날의 전날>` 을 묻습니다 (처음에는 전부). 마지막으로 받은 날은 `manifest.json` 에서 읽습니다.
3. **`day_version` 이 바뀐 날만** 받습니다. PC 에 파일이 있으면 `If-None-Match` 를 보내 내용이 같으면 `304` (장비가 파일을 만들지도 않음).
4. `.part` 로 받아 **SHA-256 이 `X-Content-SHA256` 과 맞으면** 이름을 바꿉니다. 다르면 2번 더 받고, 그래도 다르면 그날에서 멈춥니다 (끝 코드 5 — 다음 받기가 그날부터 이어 받음).
5. `records.sqlite`(기록 파일)를 새로 받습니다.
6. 사진은 고른 만큼(`--photos`), **PC 에 없는 것만** 받습니다 (이름 · 크기로 봄). 받다가 실패한 날은 `manifest.json` 의 `photos_pending` 에 남아 다음 받기가 그날부터 다시 봅니다.
7. 데이터 사전을 받고 (앱 판이 바뀌었거나 없을 때만) `manifest.json` 을 고쳐 씁니다 (`"channel": "http"`).

| 옵션 | 내용 |
|---|---|
| `--host` | 장비 주소 — `mtx-0001.local` 또는 IP. `192.168.1.50:8787` 꼴도 됨 |
| `--port` | 장비 포트 (기본 8787) |
| `--key` · `--key-file` · `--code` | 상시 키 · 키 파일 · 임시 6자리 코드 (환경 변수 `METHANICS_API_KEY` 도 됨) |
| `--out` | 받을 폴더 — 그 안에 `METHANICS\<장비 ID>\` |
| `--photos none\|rep\|all` | 사진 안 받음 · **방문 대표 사진만 (기본)** · 전부 |
| `--since YYYY-MM-DD` | 이 날부터 다시 확인 (사진을 `all` 로 바꿔 지난 날까지 채울 때 등) |
| `--day YYYY-MM-DD` | 이 날을 꼭 확인 (여러 번 줄 수 있음) |
| `--no-records` | 기록 파일을 받지 않음 |
| `--allow-shrink` | 장비 파일의 1초 값이 PC 파일보다 적어도 바꿈 (아래 주의) |
| `--no-gzip` · `--retries N` · `--timeout 초` | gzip 끔 · SHA-256 이 다를 때 다시 받는 횟수 (기본 2) · 응답 기다림 (기본 180 s) |
| `--log 파일` · `--quiet` | 출력을 UTF-8 파일에도 덧붙임 · 오류만 출력 |

출력 예:

```text
장비 MTX-0001 · 앱 0.4.0 · 내보내기 스키마 1.0 · 시간대 Asia/Bishkek · 모드 상시 (키 「기관 A」)
받는 곳: D:\methanics\METHANICS\MTX-0001
날짜 목록: 2일 (since 2026-12-13) · 하루 파일 예상 합계 21.4 MB
  [1/2] 2026-12-13  받음 11.2 MB · 4.1 s · 마감
  [2/2] 2026-12-14  받음 10.2 MB · 3.8 s · 아직 쌓이는 중
  사진 2026-12-13  187장 받음 (대표만)
  기록 파일  받음 2.3 MB · 1.2 s
끝 — 하루 파일 받음 2 (21.4 MB) · 그대로 0 · 사진 받음 187 (19.8 MB) · 있던 사진 0 · 기록 파일 받음
```

| 끝 코드 | 뜻 |
|---|---|
| 0 | 성공 |
| 1 | 실패 — 망 · 장비 오류 · 파일을 쓰지 못함 (출력에 까닭) |
| 2 | 명령을 잘못 씀 |
| 3 | 인증 — 키 · 코드가 틀림 (401) · 사설 주소가 아님 (403) · 막힘 (429) |
| 4 | 장비가 파일을 만들 수 없음 — 시뮬레이션 · DB (503) |
| 5 | 받은 파일이 깨짐 — SHA-256 이 계속 다름 |

주의:

- **처음 받기는 장비에 있는 전부**입니다 — 1초 원시값은 장비에 약 125일 남습니다 (하루 약 11 MB · 다 받으면 1 GB 넘음 · Wi-Fi 로 수십 분). 사진(대표만 하루 수십 MB)은 그 위에 더해집니다.
- 장비는 보관 기한(1초 값 약 125일 · 사진 최대 90일)이 지나면 지웁니다. 그 뒤 그날을 다시 받으면 줄이 적은 파일이 오므로, **PC 의 하루 파일보다 1초 값이 적은 파일은 받지 않고 PC 파일을 지킵니다** (출력에 「PC 파일을 그대로 둠」). 바꾸려면 `--allow-shrink`.
- 기록 파일(`records/…_records_x1.sqlite`)은 받을 때마다 장비에 지금 있는 기간으로 바뀝니다. 오래 남길 기록은 하루 파일에 있습니다.
- 받는 중에 망이 끊기면 그날에서 멈추고, 다음 받기가 그날부터 이어 받습니다. 끝난 날은 다시 받지 않습니다.

---

## 5. 매일 자동으로 — 윈도 작업 스케줄러

1. `D:\methanics\pull.cmd` 를 메모장으로 만듭니다 (IP · 폴더는 현장에 맞게).

   ```bat
   @echo off
   cd /d D:\methanics
   python methanics_pull.py pull --host 192.168.1.50 --key-file key.txt --out D:\methanics --log pull.log
   ```

   작업 스케줄러에서 `python` 을 못 찾으면 전체 경로로 씁니다 — `where python` 으로 확인 (예: `C:\Users\<사용자>\AppData\Local\Programs\Python\Python312\python.exe`).
2. 관리자가 아닌 명령 프롬프트에서 등록합니다.

   ```bat
   schtasks /Create /TN "Methanics 받기" /SC DAILY /ST 04:00 /TR "D:\methanics\pull.cmd"
   ```

   또는 「작업 스케줄러」 → [기본 작업 만들기] → 매일 · 시각 → 프로그램 시작 `D:\methanics\pull.cmd`.
3. 만든 작업의 [속성] → [설정] 에서 **「예약된 시작 시간을 놓친 경우 가능한 대로 빨리 작업 시작」** 을 켭니다 (그 시각에 PC 가 꺼져 있었을 때).

- **시각**: 장비의 하루는 **장비 현지 0시 + 10분**에 마감됩니다 (그날 시작한 방문이 끝난 뒤). 장비 현지 01:00 이후로 잡습니다. PC 와 시간대가 다르면 맞춰 계산합니다 — 예: 장비 `Asia/Bishkek`(UTC+6) · PC 한국(UTC+9) → 장비 01:00 = PC 04:00.
- 결과는 `D:\methanics\pull.log` 와 작업 스케줄러의 「마지막 실행 결과」(0x0 성공 · 0x3 인증 · 0x4 시뮬레이션 등 — 4장 끝 코드)에 남습니다.
- 마감 전에 받은 오늘 파일은 다음 날 받기에서 마감본으로 다시 받습니다 (`day_version` 이 바뀜).

---

## 6. 웹훅 — 알림이 오면 바로 받기 (`listen`)

작업 스케줄러 대신, PC 에 작은 수신기를 켜 두면 장비가 하루 마감 때 알림을 보내고 수신기가 그날을 바로 받습니다.
PC 가 늘 켜져 있는 곳에 맞습니다. 알림이 빠져도(PC 가 꺼져 있었음 등) 수신기를 켤 때 한 번 받기가 빠진 날을 메웁니다.

- 상시 키로만 됩니다 (임시 코드로는 안 됨).
- **PC 의 IP 도 바뀌지 않게** 합니다 (라우터의 DHCP 고정 할당) — 장비는 등록한 주소로만 보냅니다.
- 같은 폴더에 `listen` 과 작업 스케줄러 `pull` 을 **동시에 돌리지 않습니다** (manifest 를 서로 덮을 수 있음). 둘 중 하나만 씁니다.

1. **방화벽** — 관리자 PowerShell 에서 수신 포트(9000)를 「개인」 네트워크에 엽니다. PC 의 Wi-Fi 네트워크 프로필도 「개인」이어야 합니다 (설정 → 네트워크 → Wi-Fi → 속성).

   ```powershell
   New-NetFirewallRule -DisplayName "Methanics webhook 9000" -Direction Inbound -Protocol TCP -LocalPort 9000 -Action Allow -Profile Private
   ```

2. **등록** — 장비에 이 PC 주소를 등록하고 서명용 비밀값을 받습니다. `--url` 을 빼면 장비로 가는 이 PC 주소 + `:9000/methanics` 를 씁니다.

   ```bat
   python methanics_pull.py register-webhook --host 192.168.1.50 --key-file key.txt --secret-file secret.txt
   python methanics_pull.py register-webhook --host 192.168.1.50 --key-file key.txt --url http://192.168.1.20:9000/methanics --events day.complete,day.updated --secret-file secret.txt
   ```

   비밀값은 화면에 **한 번만** 보입니다 (`--secret-file` 이면 그 파일에도 씀 · `--log` 파일에는 쓰지 않음). 다시 등록하면 새 비밀값이 나오고 옛 것은 안 맞습니다. `--events` 를 빼면 모든 이벤트를 받습니다.
3. **수신기 켜기**

   ```bat
   python methanics_pull.py listen --port 9000 --secret-file secret.txt --host 192.168.1.50 --key-file key.txt --out D:\methanics --log listen.log
   ```

   `--port` 는 이 PC 가 듣는 포트입니다 (장비 포트는 `--device-port`, 기본 8787). 받기 옵션(`--photos` · `--no-records` 등)은 `pull` 과 같습니다.
4. **시험** — 다른 창에서:

   ```bat
   python methanics_pull.py webhook test --host 192.168.1.50 --key-file key.txt
   ```

   「시험 ping: 닿음」 · 수신기 창에 「시험 알림(ping) 받음」이 보이면 됩니다. `webhook show` 는 등록 내용 · 마지막으로 보낸 결과, `webhook delete` 는 지웁니다.
5. **늘 켜 두기** — `listen.cmd` 를 만들어(5장 1번처럼) 작업 스케줄러 트리거를 「로그온할 때」로 등록합니다.

| 이벤트 | 언제 | 본문 (JSON) | `listen` 이 하는 일 |
|---|---|---|---|
| `day.complete` | 하루 마감 (하루 평균을 처음 저장할 때) | `day` · `rev` · `day_version` · `complete` · `url` · `visits` · `photos` | 그날을 받음 (+ 기록 파일) |
| `day.updated` | 지난 날이 바뀜 (하루 평균 `rev` 2 부터) | 위와 같음 | 그날을 받음 |
| `visit.closed` | 방문이 끝남 (하루 수백 번) | `record_key` · `start_ms` · `end_ms` · `feed_mass_g` · `ch4_g_d` · `co2_g_d` · `valid` · `qc_flags` · `day` · `url` | 기록만 (`--pull-on-visit` 이면 그날을 받음) |
| `calibration.done` | 교정 끝 (판정 · 중단) | `record_key` · 시각 · `trigger` · `aborted` · `ok` · `cal_ver` · `ch4` · `co2` | 기록만 |
| `recovery.done` | CO₂ Recovery 끝 | `record_key` · 시각 · `trigger` · `verdict` · `aborted` · `ff_old` · `ff_new` · `injected_g` · `recovery_pct` | 기록만 |
| `alarm` | 경보가 생김 · 풀림 | `record_key` · `code` · `start_ms` · `end_ms` · `active` | 기록만 |
| `ping` | `webhook test` | 공통 필드만 | 기록만 |

- 공통 필드: `event` · `device_id` · `site_id` · `delivery_id` · `sent_utc_ms`. 머리글: `X-Methanics-Event` · `X-Methanics-Delivery` · `X-Methanics-Signature: sha256=<HMAC-SHA256(비밀값, 본문)>` (16진 소문자).
- 장비는 5초 안에 2xx 가 오지 않으면 1분 · 5분 · 30분 뒤 다시 보내고, 그래도 안 되면 버립니다 (대기열은 메모리에 500건 · 상시 받기가 켜져 있을 때만). 다시 보낼 때 `delivery_id` 는 같고 `sent_utc_ms` · 서명은 바뀝니다 — 수신기는 같은 `delivery_id` 를 한 번만 처리합니다. 서명은 본문만 지키므로 `event` · `delivery_id` 는 머리글이 아니라 **본문의 값**을 씁니다.
- 자기 프로그램으로 받을 때는 **받은 본문 바이트 그대로** 서명을 견줍니다 (JSON 을 다시 만들지 않음):

  ```python
  import hashlib, hmac
  def signed(secret: str, body: bytes, header: str) -> bool:
      want = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
      return hmac.compare_digest(want, (header or "").strip().lower())
  ```

---

## 7. 하루 파일 합치기 (`merge`)

USB 로 옮긴 몇 달치나 받아 둔 하루 파일들을 SQLite 하나로 합칩니다 — 분석 프로그램에서 한 파일로 열 때.

```bat
python methanics_pull.py merge --in D:\methanics\METHANICS\MTX-0001 --out D:\methanics\MTX-0001_all.sqlite
python methanics_pull.py merge --in D:\methanics\METHANICS\MTX-0001 --out D:\methanics\12월.sqlite --from 2026-12-01 --to 2026-12-31 --overwrite
```

- 첫 파일의 표 · 색인 · 뷰를 그대로 만들고, 표마다 `INSERT OR IGNORE` 로 넣습니다. 뒤 파일에 더해진 열 · 표(스키마 부판 + 1)는 더합니다.
- `export_columns` · `export_codes` (사전 표)는 한 번만, `export_meta` 는 하루 파일들의 줄 대신 **요약**(`file_kind = merged` · `from_day` · `to_day` · `days` · `days_incomplete` · `rows.<표>` · `duplicates.<표>`)을 넣습니다.
- 하루 파일들은 서로 겹치지 않습니다 (기록은 시작한 날에만). 그래도 **기본 키가 겹친 줄**이 있으면 건너뛰고 알립니다 — 대개 지난 날 파일이 옛 판인 경우라 그날을 다시 받습니다 (`pull --since 그날`). `--strict` 면 끝 코드 1.
- 다른 장비 · 다른 스키마 판(`_x1` · `_x2`) 파일이 섞여 있으면 멈춥니다 (`--schema N` 으로 판을 고름). `--out` 이 이미 있으면 `--overwrite` 가 필요합니다.
- 뷰 `v_raw_1s` · `v_visit` 등의 현지 시각은 첫 날의 UTC 차이(`utc_offset_min`)를 씁니다 — 일광 절약 시간이 있는 곳은 주의.

예 — 날마다 유효 방문의 CH₄ 평균 (`sqlite3` 명령줄이나 DB 보기 프로그램에서):

```sql
SELECT date(start_ms / 1000, 'unixepoch', '+6 hours') AS day_local, COUNT(*) AS visits, ROUND(AVG(ch4_g_d), 1) AS ch4_g_d
FROM visit WHERE valid = 1 GROUP BY day_local ORDER BY day_local;
```

표 · 열 · 단위 · 코드의 뜻은 같은 폴더의 `데이터사전_v1.md` (또는 파일 안의 `export_columns` · `export_codes` 표)에 있습니다.

---

## 8. 실시간 값 (`now` · `stream`)

빠른 확인용입니다. 끊긴 동안의 값은 메울 수 없으니 기록은 하루 파일로 받습니다.

```bat
python methanics_pull.py now --host 192.168.1.50 --key-file key.txt
python methanics_pull.py stream --host 192.168.1.50 --key-file key.txt
```

```text
05:31:07Z RUN      CH4 523.41 ppm  CO2 812.0 ppm  Q 25.31 L/s  T 12.5 C  head 1  방문 MTX-0001-20261214T052800-37 (187s)
```

`stream` 은 Ctrl+C 로 끝냅니다 (`--count N` 이면 N 줄 뒤 끝 · `--raw` 면 JSON 그대로). 끊기면 3초 뒤 다시 붙습니다. 시각은 UTC 입니다.

---

## 9. `curl` 로 직접

윈도 PowerShell 에서는 `curl` 이 다른 명령이라 **`curl.exe`** 로 씁니다 (명령 프롬프트는 `curl` 그대로).

```bat
curl.exe -H "X-Api-Key: <키>" http://192.168.1.50:8787/api/v1/info
curl.exe -H "X-Api-Key: <키>" "http://192.168.1.50:8787/api/v1/days?since=2026-12-01"
curl.exe -H "X-Api-Key: <키>" --compressed -D - -o MTX-0001_2026-12-01_x1.sqlite http://192.168.1.50:8787/api/v1/day/2026-12-01.sqlite
certutil -hashfile MTX-0001_2026-12-01_x1.sqlite SHA256
curl.exe -H "X-Api-Key: <키>" -H "If-None-Match: \"<day_version>\"" -i http://192.168.1.50:8787/api/v1/day/2026-12-01.sqlite
curl.exe -u data:<6자리 코드> -O http://192.168.1.50:8787/api/v1/records.sqlite
curl.exe -H "X-Api-Key: <키>" http://192.168.1.50:8787/api/v1/photos/2026-12-01
curl.exe -N -H "X-Api-Key: <키>" http://192.168.1.50:8787/api/v1/stream
```

- `-D -` 로 머리글을 보면 `X-Content-SHA256` 이 있습니다 — `certutil` 값과 같아야 온전히 받은 것입니다 (`--compressed` 로 gzip 을 받아도 풀린 파일의 값).
- 다섯 번째 줄의 `If-None-Match` 가 지금 판과 같으면 `HTTP/1.1 304` 만 옵니다.

웹훅:

```bat
curl.exe -X PUT -H "X-Api-Key: <키>" -H "Content-Type: application/json" -d "{\"url\":\"http://192.168.1.20:9000/methanics\",\"events\":[\"day.complete\",\"day.updated\"]}" http://192.168.1.50:8787/api/v1/webhook
curl.exe -H "X-Api-Key: <키>" http://192.168.1.50:8787/api/v1/webhook
curl.exe -X POST -H "X-Api-Key: <키>" http://192.168.1.50:8787/api/v1/webhook/test
curl.exe -X DELETE -H "X-Api-Key: <키>" http://192.168.1.50:8787/api/v1/webhook
```

`PUT` 의 답에 있는 `"secret"` 이 서명용 비밀값입니다 (한 번만 보임).

---

## 10. 받은 폴더 · `manifest.json`

USB 내보내기와 같은 구조입니다. 망으로 받든 USB 로 받든 같은 폴더가 됩니다.

```text
D:\methanics\
├─ methanics_pull.py · key.txt · secret.txt · pull.log      ← 작업 폴더 (내가 둔 것)
└─ METHANICS\
   └─ MTX-0001\                                    ← 장비 ID — 여러 장비를 한곳에 모아도 섞이지 않음
      ├─ manifest.json                             ← 파일마다 크기 · SHA-256 · day_version
      ├─ 데이터사전_v1.md                           ← 표 · 열 · 단위 · 뜻 (한국어 · 영어)
      ├─ records\MTX-0001_records_x1.sqlite        ← 1초 · 1분을 뺀 기록, 장비에 있는 전체 기간
      ├─ days\2026-12\MTX-0001_2026-12-01_x1.sqlite ← 현지 하루마다 하나
      └─ photos\2026-12-01\<방문>_<순번>.jpg
```

```json
{
  "format": "methanics-export",
  "export_schema": 1,
  "device_id": "MTX-0001",
  "site_id": "SITE-1",
  "app_version": "0.4.0",
  "timezone": "Asia/Bishkek",
  "updated_utc": "2026-12-14T05:30:00Z",
  "channel": "http",
  "files": [
    { "path": "days/2026-12/MTX-0001_2026-12-01_x1.sqlite", "bytes": 11834368, "sha256": "…", "day": "2026-12-01", "day_version": "…", "complete": true },
    { "path": "photos/2026-12-01/MTX-0001-20261201T031500-12_0.jpg", "bytes": 106000 },
    { "path": "records/MTX-0001_records_x1.sqlite", "bytes": 2412544, "sha256": "…" },
    { "path": "데이터사전_v1.md", "bytes": 61234 }
  ]
}
```

- `day_version` — 그날 내용이 같은지 가립니다. 바뀐 날만 다시 받습니다. `complete` — 마감됨(true) · 오늘이라 아직 쌓이는 중(false).
- `photos_pending` — 하루 파일은 받았지만 사진을 다 받지 못한 날 (있을 때만 · 망으로 받은 폴더에만).
- `sha256` 은 SQLite 파일에만 있습니다. 같은 날도 만들 때마다 값이 다릅니다 (만든 시각이 파일 안에 있음). 사진은 크기만 봅니다.
- 하루 파일 하나가 약 11~15 MB 라 FAT32 USB 의 4 GB 한계에 걸리지 않습니다.

---

## 11. 문제 해결

| 증상 | 확인 |
|---|---|
| `장비 주소 'mtx-0001.local' 를 찾지 못했습니다` | `.local`(mDNS) 이름은 **안드로이드 · 일부 공유기 · 회사망 · VPN** 에서 안 될 수 있습니다 → 장비 화면의 **IP 주소**를 `--host` 에 씁니다. 장비 호스트 이름이 장비 번호인지도 확인 ([초기 설정 안내서](1_초기설정_SD카드.md) 2장 — 아니면 `raspberry.local` 등) |
| 어제까지 되다가 「응답 없음」 · 「연결 거절」 | 장비 IP 가 바뀌었을 수 있습니다 → **LTE 라우터 관리 화면의 LAN DHCP 고정 할당(Static Leases)** 에 장비의 MAC 주소와 IP 를 넣습니다 (메뉴 위치는 라우터 · 펌웨어 판마다 다름 · DHCP 임대 목록에서 호스트 이름 `mtx-0001` 을 찾으면 MAC 이 보임). 웹훅을 쓰면 PC 도 고정 |
| 밖(인터넷)에서 받고 싶음 | 하지 않습니다 — **라우터에 포트 포워딩을 하지 않습니다.** 장비는 사설 주소에서 온 요청만 받습니다. 밖에서는 관제 서버(1분 측정 기록)를 봅니다 |
| `연결을 거절했습니다` | 장비 화면 [데이터 제공]에서 상시 받기(또는 임시 받기)가 켜져 있는지 · 포트(기본 8787 · 설정 `local_data.port`) · 앱이 돌고 있는지 |
| `답하지 않습니다` (시간 초과) | PC 와 장비가 **같은 망**인지 (PC 가 다른 Wi-Fi · 게스트 Wi-Fi — 게스트망은 기기끼리 막혀 있음) · 장비 전원. 첫 받기의 날짜 목록은 몇십 초 걸릴 수 있음 (`--timeout`) |
| `API 키가 맞지 않습니다` (401 · 끝 코드 3) | 키 파일 내용(앞뒤 빈칸 · 다른 키) · 화면 키 목록에서 그 키가 지워졌는지. **5번 틀리면 5분 막힙니다** |
| `키는 맞지만 「상시 받기」가 꺼져 있습니다` | 장비 화면에서 상시 받기를 켭니다 |
| `임시 받기가 꺼져 있습니다` · `6자리 코드가 맞지 않습니다` | 임시 받기는 60분 뒤 저절로 꺼지고 켤 때마다 코드가 바뀝니다 → 화면에서 다시 켜고 새 코드 |
| `이 PC 주소를 받지 않습니다` (403) | PC 가 사설 주소가 아님 — VPN · 프록시를 끄고 같은 Wi-Fi 에 붙습니다. (스크립트는 윈도 시스템 프록시를 쓰지 않습니다) |
| `막았습니다 — n초 뒤` (429) | 인증을 5번 틀려 5분 막힘 → 키 · 코드를 고친 뒤 기다렸다가 |
| `시뮬레이션으로 돌고 있어 파일을 만들 수 없습니다` (503 · 끝 코드 4) | 장비가 시뮬레이션이라 DB 가 메모리에만 있습니다. 장비 정보 · 실시간 값 · 웹훅은 됩니다. 현장 장비는 `/etc/methanics/config.yaml` 의 `simulate: false` 를 확인하고 앱을 다시 시작 |
| `장비가 바쁨 (busy)` | 다른 PC 가 함께 받는 중 (동시 4개) — 스크립트가 기다렸다 다시 합니다 |
| `SHA-256 이 다릅니다` (끝 코드 5) | 망이 불안정해 깨져 받음 — 다시 돌리면 그날부터 이어 받습니다. 계속되면 아이온텍에 알려 주세요 |
| `'…' 를 바꾸지 못했습니다 — 다른 프로그램에서 열려 있으면` | 하루 파일을 DB 보기 · 엑셀 등에서 열어 둔 채 — 닫고 다시 |
| `이 폴더는 다른 장비(…)의 자료입니다` | 장비 ID 의 빈칸 · 한글은 폴더 이름에서 `_` 로 바뀌어 다른 장비와 같은 폴더가 될 수 있습니다 — 덮어쓰지 않고 멈춘 것입니다. `--out` 을 다른 폴더로 하거나 장비 ID 를 서로 다르게 정합니다 |
| 「PC 파일을 그대로 둠」 | 장비가 보관 기한으로 그날 1초 값을 지워 줄이 적은 파일이 왔습니다 — PC 에 받은 것을 지켰습니다 (4장 주의) |
| 웹훅이 안 옴 | `webhook test` 로 시험 · `webhook show` 의 `last_delivery` (`timeout` · `socket …` 이면 PC 에 안 닿음) → 방화벽 규칙 · Wi-Fi 프로필 「개인」 · PC IP 가 바뀌었으면 `register-webhook` 다시 · 수신기가 켜져 있는지 |
| 수신기에 「서명이 맞지 않아 버림」 | 비밀값이 다름 — 다시 등록하면 새 비밀값이 나오므로 `listen` 도 새 값으로 |
| 비밀값을 잃어버림 | `register-webhook` 를 다시 합니다 (새 비밀값) |
| 터미널 한글이 깨짐 | 윈도 10 이전 콘솔 — `--log` 파일(UTF-8)을 메모장으로 봅니다 |

---
㈜아이온텍 · Methanics CH₄ 측정 급이기
