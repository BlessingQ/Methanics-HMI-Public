# Methanics HMI — 설치 안내서

㈜아이온텍 **Methanics(메타닉스) CH₄ 측정 급이기**의 터치 화면 · 장치 제어 앱을 **Raspberry Pi 5**에 설치하고, 자동으로 시작하고, 원격으로 업데이트하는 저장소입니다.

> 이 저장소에는 **설치 스크립트 · PC 용 데이터 받기 프로그램(`tools/`)과 빌드된 앱 패키지(Releases)만** 있습니다. 앱 소스 코드는 들어 있지 않습니다.

처음 설치하는 장비는 **[초기 설정 안내서 (SD 카드)](docs/1_초기설정_SD카드.md)** 를 순서대로 따라 하세요.
측정 데이터를 같은 망의 PC 로 받으려면 **[로컬 데이터 받기 안내서](docs/3_로컬_데이터_받기_PC.md)** 를 보세요.

## 1. 대상 환경

| 항목 | 요구 사항 |
|---|---|
| 보드 | Raspberry Pi 5 (4 GB 이상) + **고내구성 microSD 64 GB 이상** (SD 카드로 부팅 · 저장, 2026-11-16 — 사진을 90일 다 남기려면 128 GB 이상) |
| OS | Raspberry Pi OS **64-bit, Desktop** (Bookworm 이상). Lite 는 안 됨 — 화면이 필요 |
| 화면 | 10.1" 1280×800 정전식 터치 (HDMI + USB 터치) |
| 통신 | USB-RS485 2채널 (FUS-1T: ① Modbus 센서 — CO₂ · 풍속 · 펌프 속도 컨트롤러 · ② IOC-100 + BPC-100 공용) + **CH₄ 센서 Axetris USB-C 케이블 직결** (허브 거치지 않음) |
| 네트워크 | 설치 · 업데이트 · 관제 서버 연결에 인터넷 (현장은 LTE 라우터 — Wi-Fi 또는 유선 LAN). 측정 · 제어는 인터넷 없이 동작. 앱 상단에 Wi-Fi · 인터넷 상태 |

제어함 온도는 JPF4816 프로브로 읽습니다. JPF4816 24V는 늘 켜 두고, 펌프는 통신으로 듀티 0을 보내 멈춥니다 (v0.3.20부터 — IOC 출력 2는 쓰지 않습니다). 2026-12-16부터 함 습도, NH₃, 필터 차압은 새 기록에서 비웁니다.

## 2. 설치 (한 줄)

Raspberry Pi 5 의 터미널에서:

```bash
curl -fsSL https://raw.githubusercontent.com/BlessingQ/Methanics-HMI-Public/main/bootstrap.sh | bash
sudo reboot
```

이 명령이 하는 일:

1. `git` 설치 → 이 저장소를 `~/Methanics-HMI-Public` 에 클론
2. `install.sh` 를 `sudo` 로 실행
   - 필수 패키지 · **한글 글꼴**(`fonts-noto-cjk`) · 한국어 로캘 설치, 사용자를 `dialout` 그룹에 추가, **ModemManager 제거** (USB 시리얼 변환기 · CH₄ 센서 보호)
   - `/opt/methanics/` 구성 (`releases/`, `current` 링크, `bin/`, `downloads/`, `health/`), 데이터 `/var/lib/methanics`
   - GitHub **Releases 의 최신 패키지**를 받아 **sha256 검증** 후 설치
   - `/etc/methanics/config.yaml` 설정 파일 생성 (이미 있으면 유지)
   - 시리얼 udev 규칙 템플릿 (`/dev/mtx-*`, 선택 — 보통은 앱 「통신 포트」 화면으로 지정)
   - `config.txt` 에 `usb_max_current_enable=1` (CH₄ 센서 USB 5 V · USB 허브 · 카메라 · 터치 전원) · **RTC 배터리 충전** (공식 충전식 배터리 전제) · NTP 켬
   - 시각 권한 규칙(polkit) — 앱 [설정] → 「시간 · RTC」 에서 인터넷 없이도 시각을 맞출 수 있게 (RTC 에도 기록)
   - 네트워크 권한 규칙(polkit `50-methanics-network.rules`) — Wi-Fi 는 붙어 있는데 인터넷이 안 되면 앱이 스스로 연결 다시 걸기 · Wi-Fi 끄고 켜기 · Wi-Fi 절전 끄기 (앱 설정 `net:`), 화면에서 Wi-Fi 찾기 · 연결 (설정 → 시스템 → 「Wi-Fi 설정」 · v0.3.20부터). **v0.3.0 까지 설치한 장비는 `install.sh` 를 다시 실행**해야 이 규칙이 생깁니다 (없으면 앱 「자동 복구」 줄에 「권한 없음」). v0.3.19 까지 설치한 장비에서 Wi-Fi 를 찾을 때 「권한 없음」이 나오면 이때도 다시 실행
   - 데스크톱 **자동 로그인**, **화면 꺼짐 방지**
   - **systemd 사용자 서비스** → 부팅 때 앱 자동 시작, 죽으면 5초 뒤 재시작
   - 멈춤 감지는 **앱 안에 내장** (제어 틱 · 화면이 3분 멈추면 앱이 스스로 끝내고 서비스가 다시 켬). 업데이트 뒤 새 버전이 뜨지 않으면 **자동 롤백**
3. 재부팅하면 자동 로그인 → 앱이 전체화면으로 시작합니다.

수동 설치도 같습니다:

```bash
git clone https://github.com/BlessingQ/Methanics-HMI-Public.git ~/Methanics-HMI-Public
cd ~/Methanics-HMI-Public
sudo ./install.sh --user $USER
```

| 옵션 | 설명 |
|---|---|
| `--local app.tar.gz` | GitHub 대신 직접 빌드한 패키지를 설치 |
| `--user pi` | 앱을 실행할 데스크톱 사용자 (기본: sudo 를 호출한 사용자) |
| `--no-kiosk` | 자동 로그인 · 화면 꺼짐 설정을 건드리지 않음 |
| `--keep-modemmanager` | ModemManager 를 지우지 않음 |
| `--no-rtc-charge` | RTC 배터리 충전을 켜지 않음 — **충전식이 아닌 코인 전지(CR2032 등)를 단 경우 반드시** |

## 3. 설치 뒤 반드시 할 일

1. **설정 파일** `/etc/methanics/config.yaml` — `device_id` · `admin_pin`(기본 1234 → 바꿈) · `simulate: false`. 고친 뒤 `systemctl --user restart methanics-hmi`.
2. **통신 포트 지정** — 앱 [설정] → **「통신 포트」** 에서 왼쪽 회선을 고르고 오른쪽에서 USB 변환기(필요하면 보레이트)를 고른 뒤 **[저장 · 재연결]** (관리자 PIN · 앱이 다시 시작). 칩 시리얼 번호로 기억하므로(`/var/lib/methanics/ports.json`) USB 번호가 바뀌거나 다른 구멍에 꽂아도 그대로 열립니다. 시리얼이 없는 변환기는 꽂은 구멍 위치로 기억합니다.
3. **관제 서버 승인** — 앱이 IONTEC IoT 관제 서버에 처음 연결하면 대시보드에 「승인 대기」(장치 종류 「메타닉스」)로 나타납니다. 관리자가 승인하면 원격 진단 · 원격 업데이트를 쓸 수 있고, **1분 평균 측정 기록**이 대시보드 「측정 기록」 표에 쌓이기 시작합니다.

자세한 순서와 확인 체크리스트: [초기 설정 안내서](docs/1_초기설정_SD카드.md) 5 · 6장.

## 4. 설정 파일 `/etc/methanics/config.yaml`

`config/config.example.yaml` 이 처음에 복사됩니다. 업데이트를 해도 이 파일은 덮어쓰지 않습니다. 관리자 PIN 이 들어가므로 앱 사용자만 읽을 수 있습니다(0640).

| 묶음 | 키 | 내용 |
|---|---|---|
| 장비 | `device_id` · `site_id` · `timezone` · `admin_pin` · `simulate` | 장비 번호 · 농장 · 시간대 · 관리자 PIN · 시뮬레이션(현장은 false) |
| 포트 | `ports.modbus` · `iontec` · `ch4` (CH₄ Axetris USB 직결 · 9600) | 보통은 고치지 않음 — 화면 「통신 포트」에서 지정한 것이 먼저. 번호 경로(`/dev/ttyUSB0`)를 적으면 처음 기동 때 시리얼 경로로 바꿔 기억 |
| 업데이트 | `update.repo` · `channel` · `auto` · `check_interval_h` | 기본 이 저장소 · stable · **수동** · 6시간 |
| 관제 서버 | `iot.enabled` · `iot.server_url` · `iot.upload` | 기본 켬 · `wss://iot.ionteclab.com/ws/device` · 1분 평균 측정 기록 업로드 켬 |
| 로컬 데이터 | `local_data.port` · `local_data.auto_off_min` | 같은 망의 PC 가 데이터를 받아 가는 포트(기본 8787) · 임시 받기가 저절로 꺼지는 시간(기본 60분). 켜기 · 끄기 · 키는 화면 [기록] → [데이터 제공] — [안내서](docs/3_로컬_데이터_받기_PC.md) |
| CO₂ Recovery | `site_alt_m` · `recovery_*` · `kcheck_s` · `addresses.p1` | 신규 설치는 꺼짐. SV5와 P1이 설치된 장비에서만 설정 → 설정값 → CO₂ Recovery를 켜고 **설치 고도 `site_alt_m` 을 넣어야 함**(비우면 Recovery 안 함) · 기본 30일마다 03:00 · `recovery_k_verified: false` 면 결과만 기록하고 FF 는 그대로 · P1 압력 센서 SSG-C 주소 31 (앞면 키로 맞춤) |

측정 · 교정 파라미터(명세 15장)는 예시 파일의 주석을 보세요.

## 5. 운영 명령

| 명령 | 설명 |
|---|---|
| `methanics-status` | 버전 · 서비스 · 헬스 · 포트 · 관제 서버 설정 · 시각(RTC · NTP) · SD 카드 남은 용량 · 네트워크 요약 |
| `methanics-list-serial` | USB 시리얼 변환기 식별 정보 (칩 시리얼 · USB 구멍 위치) |
| `journalctl --user -u methanics-hmi -f` | 앱 로그 실시간 보기 |
| `systemctl --user restart methanics-hmi` | 앱 재시작 |
| `methanics-fetch-release --activate` | 최신 릴리스 받아 적용 (앱 화면 업데이트 버튼과 같음) |
| `methanics-fetch-release --tag v0.2.0 --activate` | 특정 버전 적용 (되돌리기에도 사용) |
| `methanics-rollback` | 직전 버전으로 되돌리기 |
| `sudo methanics-guard` | 자동 시작 유닛 점검 · 복구 (부팅마다 자동 실행) |
| `sudo ~/Methanics-HMI-Public/uninstall.sh [--purge]` | 제거 (`--purge`: 설정 · 데이터까지) |

## 6. 업데이트 (OTA)

새 버전은 이 저장소의 **Releases** 에 올라옵니다. 기기는 토큰 없이 공개 저장소를 조회합니다. 업데이트 방법은 세 가지이고, 모두 같은 절차로 적용됩니다.

| 방법 | 동작 |
|---|---|
| **현장 화면** (기본) | 앱 [설정] → 시스템 → 업데이트 **[확인] → [받기] → [적용]**. 누르지 않으면 네트워크에 접근하지 않음 |
| **자동** | `update.auto: true` 면 `check_interval_h` 마다 확인 → 받기 → 적용 |
| **원격 (관제 대시보드)** | IONTEC IoT 관제 서버 대시보드에서 장비를 골라 [업데이트] → 버전 선택. 진행률 · 결과(성공 · 롤백)가 대시보드에 남음 |

공통 절차:

1. `methanics-hmi-linux-arm64-vX.Y.Z.tar.gz` 와 `.sha256` 을 받아 검증하고 `/opt/methanics/releases/vX.Y.Z` 에 풉니다.
2. `current` 링크를 바꾸고 앱을 재시작합니다 (약 30초). 재시작 동안 IOC-100 출력은 마지막 상태를 유지하고, 새 앱은 IOC 상태를 읽고 이어 받습니다.
3. 재시작 뒤 90초 안에 정상 기동 마커(`/opt/methanics/health/boot_ok`)가 없으면 **이전 버전으로 자동 롤백**합니다.
4. **교정 중에는 적용하지 않습니다** — 끝난 뒤 다시 합니다.

## 7. 릴리스 패키지 규격 (빌드 담당자용)

```
methanics-hmi-linux-arm64-v0.2.0.tar.gz
├── manifest.json   {"version":"0.2.0","min_from":"0.1.0","notes":"","built":"…","arch":"linux-arm64","commit":"abc1234"}
└── bundle/         flutter build linux --release 의 bundle 폴더 그대로
    ├── methanics_hmi   실행 파일
    ├── lib/            libflutter_linux_gtk.so, libserialport.so 등
    └── data/
methanics-hmi-linux-arm64-v0.2.0.tar.gz.sha256   (sha256sum 출력 형식)
```

Release 태그는 `vX.Y.Z` (prerelease 는 `vX.Y.Z-beta.N`, `update.channel: beta` 기기만 받음). 자산 이름이 `methanics-hmi-linux-arm64-*.tar.gz` 가 아니면 기기가 찾지 못합니다.

## 8. 문제 해결

| 증상 | 확인 |
|---|---|
| 「저장 공간이 10 % 미만」 경보 | 정상 동작 — 오래된 사진부터 지우는 중. 더 오래 남기려면 큰 SD 카드로 (안내서 7장 복사) |
| 상단 Wi-Fi · 지구 아이콘이 빨강 | Wi-Fi(또는 LAN) 연결 · LTE 라우터의 인터넷. Wi-Fi 는 앱 설정 → 시스템 → 「Wi-Fi 설정」에서 다시 연결 (안내서 8장) |
| 설치할 때 터미널 한글이 □ 로 깨짐 | 새 OS 에 한글 글꼴이 없어서 — `bootstrap.sh` 가 맨 먼저 글꼴(`fonts-noto-cjk`)을 깐다. 그래도 깨지면 터미널을 닫았다 열고 같은 명령을 한 번 더 (반복해도 안전) |
| 부팅 뒤 바탕화면만 보임 | `methanics-status` → `current` 링크, `journalctl --user -u methanics-hmi -n 50` |
| 서비스가 **masked** / 유닛 파일 0바이트 | 전원 급차단 흔적. `sudo methanics-guard` (재부팅 때 자동) |
| 앱이 멈췄다가 저절로 재시작 | 정상 동작 — 앱 안 감시가 제어 틱 · 화면이 3분 멈춘 것을 보고 앱을 끝냄 → 서비스가 다시 켬 (`/opt/methanics/health/hang_restarts.log`) |
| 업데이트 뒤 이전 버전으로 돌아감 | 새 버전이 정상 기동하지 않아 자동 롤백 (`/opt/methanics/health/rollback.log`). 로그 확인 후 다시 시도 |
| 포트 열기 실패 (Permission denied) | `groups` 에 dialout → 재부팅 |
| 「통신 포트」 빨간 점 · 「오프라인」 | 그 변환기가 안 꽂혔거나 바뀜 → 그 회선을 골라 변환기를 다시 고르고 [저장 · 재연결]. `methanics-list-serial` 로 시리얼 확인 |
| BPC-100 만 통신 오류 | IOC-100 과 같은 회선(9600)을 쓰려면 BPC-100 이 공용 회선 펌웨어여야 함 (현 v1.8 은 115200 · J13 전용) |
| 터치 · 전체화면이 안 됨 | `sudo raspi-config` → Advanced → Wayland → X11 로 바꿔 재부팅 |
| 관제 서버 「재시도 대기」 | 인터넷, `iot.server_url`. 「토큰 불일치 (401)」 이면 대시보드 「등록 초기화」 |
| 측정 기록 업로드 「승인 뒤 시작」 | 대시보드에서 장비 승인. 「서버에 운전 기록 API 없음 (404)」 이면 서버 v0.8.0 이상 필요 |

## 9. 저장소 구성

```
bootstrap.sh                 curl 한 줄 설치 진입점
install.sh                   설치 스크립트
uninstall.sh                 제거
docs/1_초기설정_SD카드.md     처음 설치 안내서 (SD 카드에 OS → 앱 설치 → 현장 설정 → 예비 카드)
docs/3_로컬_데이터_받기_PC.md 같은 망의 PC 로 측정 데이터 받기 (HTTP API · 자동 받기 · 웹훅 · 합치기)
tools/
  methanics_pull.py            PC 에서 돌리는 받기 프로그램 (파이썬 3.8 이상 · 추가 패키지 없음)
  test_methanics_pull.py       위 프로그램의 시험 (가짜 장비 서버)
scripts/
  methanics-fetch-release.sh   Releases 다운로드 · sha256 검증 · 설치
  methanics-apply-update.sh    current 링크 교체 · 재시작 · 헬스 대기 · 실패 시 롤백
  methanics-rollback.sh        직전 버전 복귀
  methanics-run.sh             디스플레이 준비 대기 후 앱 실행 (systemd ExecStart)
  methanics-guard.sh           부팅 때 자동 시작 유닛 점검 · 복구 (root)
  (멈춤 감지 · 재시작은 앱 안 감시 — 별도 스크립트 없음)
  methanics-status.sh          상태 요약
  methanics-list-serial.sh     USB 시리얼 식별 정보
config/
  methanics-hmi.service          systemd 사용자 서비스
  methanics-guard.service        root 보호 서비스
  99-methanics-serial.rules      udev 템플릿 (선택)
  config.example.yaml            설정 초기값
```

---
㈜아이온텍 (IONTEC Co., Ltd.) · Methanics CH₄ 측정 급이기
