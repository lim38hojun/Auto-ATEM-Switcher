# ATEM Mini Pro AI 밴드공연 디렉터 — 종합 기술 진단 및 전문가급 고도화 마스터 플랜

> [!IMPORTANT]
> 본 계획서는 현재 코드베이스의 실제 구현 상태를 전수 조사한 결과를 바탕으로, **(1) vMix/OBS에서의 ATEM식 영상·음성 인식 구조**, **(2) 현재 기술 스택 및 부족한 부분 정밀 진단**, **(3) 실제 프로 밴드공연 중계 PD 수준의 퀄리티와 ATEM/vMix급 시인성을 달성하기 위한 단계별 구현 계획**을 정리한 문서입니다.

---

## 1. vMix / OBS에서 ATEM Mini Pro 기본 작동과 같이 영상·음성을 인식하는 방법

### 1-1. 영상 인식 구조: ATEM 하드웨어의 현실적 제약과 3가지 연동 아키텍처

**핵심 팩트**: Blackmagic ATEM Mini Pro의 **USB-C 포트**는 PC(Windows/macOS)에 **단일 UVC 웹캠(`Blackmagic Design`) 1개**로만 인식됩니다. 즉, OBS나 vMix에 USB-C만 연결하면 **최종 전환된 Program 화면 1개만** 들어오며, 카메라 1~4번이 개별 소스로 따로 잡히지 않습니다(ATEM Mini Pro ISO도 PC 실시간 USB 출력은 Program 1채널이며, 4개 ISO는 외장 SSD 녹화 전용입니다).

따라서 vMix/OBS 환경에서 ATEM 기본 작동과 동일하거나 그 이상의 멀티캠 인식·스위칭을 구현하는 실전 방식은 다음 **3가지 패턴**입니다.

```mermaid
flowchart LR
    subgraph CAMS["카메라 입력 (2~4대)"]
        C1["Cam 1 (Wide)"]
        C2["Cam 2 (Vocal)"]
        C3["Cam 3 (Guitar/Solo)"]
        C4["Cam 4 (Drum/Roaming)"]
    end

    C1 & C2 & C3 & C4 --> ATEM["ATEM Mini Pro 본체"]

    ATEM -->|"USB-C (Program 영상 + 스테레오 오디오)"| OBS["OBS Studio / vMix (최종 송출·녹화·자막)"]
    ATEM -->|"HDMI OUT (10분할 멀티뷰 + 오디오)"| CAP["USB 3.0 HDMI 캡처보드"]
    CAP -->|"1080p60 멀티뷰 & 오디오"| AI["AI Broadcast Director (우리 앱)"]
    FOH["공연장 FOH 믹서 / 오디오 인터페이스 (ASIO/WASAPI)"] -.->|"멀티트랙 또는 메인 스테레오"| AI
    AI -->|"이더넷 LAN (UDP 9910 PyATEMMax)"| ATEM
    AI -.->|"선택 연동 (obs-websocket / vMix HTTP API)"| OBS
```

| 구성 패턴 | 영상 인식 경로 | 스위칭 실행 주체 | 장점 및 추천 용도 |
| :--- | :--- | :--- | :--- |
| **패턴 A: ATEM 하이브리드 (가장 추천 — 현업 표준)** | **OBS/vMix**: ATEM USB-C (Program 1채널)<br>**AI 디렉터**: ATEM HDMI OUT(멀티뷰) → 보조 HDMI-USB 캡처보드 → 4분할 크롭 | **ATEM Mini Pro 본체** (`PyATEMMax` UDP 제어) | OBS/vMix CPU 부하 0, ATEM 물리 버튼/ATEM Software Control과 완벽 양방향 동기화, 최단 지연 |
| **패턴 B: vMix / OBS 자체 멀티캠 스위처화** | 카메라 4대를 개별 캡처카드(DeckLink Quad 2, USB 캡처 4개, NDI 등)로 vMix/OBS에 직접 입력 → AI 디렉터는 **NDI / Spout2 / 가상 멀티뷰**로 4화면 수신 | **vMix HTTP/TCP API** (`/api/?Function=Cut&Input=2`) 또는 **OBS WebSocket v5** | ATEM 하드웨어 없이 소프트웨어 스위처만으로 AI 자동 연출 가능 |
| **패턴 C: 단일 캡처보드 충돌 회피 (DirectShow 공유)** | Windows `CAP_DSHOW`는 1개 캡처보드를 두 앱이 동시 점유 불가 → AI 디렉터가 캡처보드를 열고 필요 시 **Spout2 / NDI / VirtualCam**으로 OBS/vMix에 공유 | ATEM 또는 OBS/vMix | 추가 캡처보드 없이 OBS/vMix 테스트 및 단일 PC 운영 가능 |

---

### 1-2. 영상의 음성(Audio)은 어떻게 가져가야 하는가?

실제 밴드 공연에서는 오디오를 **① 시청자에게 송출되는 방송 오디오(Program Audio)**와 **② AI가 박자·보컬·솔로를 판단하는 분석용 오디오(Analysis Audio)**로 명확히 분리해서 설계해야 합니다.

> [!WARNING]
> **밴드 공연에서 AFV(Audio-Follow-Video) 사용 금지 원칙**: 현재 UI에 있는 `AFV` 버튼은 토크쇼·인터뷰용 기능입니다. 밴드 공연에서 카메라를 바꿀 때마다 각 카메라 마이크 소리가 따라 바뀌면 음색·공간감·위상이 깨져 방송 사고가 됩니다. 밴드 공연에서는 **FOH 믹서 메인 음향(또는 오디오 인터페이스)을 마스터 오디오로 고정**해야 합니다.

#### (1) 방송 송출 오디오 경로 (ATEM 기본 앱 & OBS/vMix)
- **ATEM Mini Pro 기본 작동**: 내장 **Fairlight 오디오 믹서**가 HDMI 1~4 오디오 + **3.5mm Mic 1/2 입력**(FOH 믹서 Line-In 연결)을 믹싱하여 **USB-C 오디오 장치(`Blackmagic Design`, 48kHz PCM)** 및 **HDMI OUT 임베디드 오디오**로 동시 출력합니다.
- **OBS / vMix에서의 처리**:
  - OBS/vMix는 `Blackmagic Design` USB 오디오 또는 FOH 직결 오디오 인터페이스(ASIO/WASAPI)를 캡처합니다.
  - 캡처보드/ATEM 영상 처리 지연(보통 33~100ms, 1~3프레임)을 맞추기 위해 **Audio Sync Offset (ms 지연 보정)** 설정이 필수입니다.

#### (2) AI 디렉터가 음성을 실시간으로 가져가는 3가지 경로 (신규 구현 대상)
1. **경로 1 — HDMI 멀티뷰 캡처보드 USB 오디오 (가장 간편, 케이블 추가 0)**:
   - ATEM HDMI OUT에는 멀티뷰 영상과 함께 **Program 스테레오 오디오가 임베디드**되어 나옵니다.
   - Windows `WASAPI` (`sounddevice` / `PyAudioWPatch`)로 캡처보드의 오디오 입력 장치를 열면 추가 배선 없이 ATEM의 마스터 공연 음향을 그대로 수신할 수 있습니다.
2. **경로 2 — FOH 오디오 인터페이스 멀티채널 ASIO/WASAPI 직결 (프로급 최강 정확도)**:
   - 공연장 디지털 믹서(X32, Wing, SQ 등)나 멀티채널 USB 오디오 인터페이스를 PC에 연결하고 채널을 매핑합니다:
     - 예: `Ch 1-2 = Kick/Drum`, `Ch 3 = Main Vocal`, `Ch 4 = Electric Guitar`, `Ch 5 = Bass/Keys`
   - 스테레오 믹스에서 AI로 악기를 힘들게 분리할 필요 없이, **채널별 실시간 RMS/엔벨로프 게이트만으로 99% 정확도로 보컬/기타솔로/드럼 브레이크를 즉시 감지**할 수 있습니다.
3. **경로 3 — MP4 파일 테스트벤치 오디오 동기 디코딩 (`PyAV` / `FFmpeg`)**:
   - 현재 `cv2.VideoCapture`는 영상 프레임만 읽고 **오디오 트랙을 완전히 무시**합니다.
   - `FFmpeg` 파이프 또는 `PyAV`로 MP4의 PCM 오디오 스트림을 영상 타임스탬프(`t`)와 동기화하여 읽어와야 실제 공연 MP4 테스트에서도 비트 동기화·솔로 감지가 진짜로 작동합니다.

---

## 2. 현재 프로젝트 기술 스택 진단 및 부족한 부분 정밀 분석

### 2-1. 현재 실제로 쓰이고 있는 기술 스택 (코드베이스 실사 결과)

질문하신 *"PyATEM과 OpenCV만 쓰고 있는가?"*에 대한 정확한 실사 결과는 다음과 같습니다.

| 계층 | 실제 사용 기술 | 구현 파일 | 상태 |
| :--- | :--- | :--- | :--- |
| **스위처 제어** | `PyATEMMax` (UDP 9910) + 자체 `MockATEMSwitcher` | [controller.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/atem/controller.py) | 기본 제어 작동 (양방향 동기화/Fairlight 미완) |
| **영상 캡처/장치 탐색** | `OpenCV (cv2.CAP_DSHOW)` + `FFmpeg -list_devices` + `PowerShell WMI` | [ingestor.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/capture/ingestor.py), [device_manager.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/capture/device_manager.py) | 기본 동작 (단일 스레드 블로킹 위험) |
| **비전 분석** | `OpenCV` + `NumPy` + **YuNet ONNX 얼굴 검출기 (`cv2.FaceDetectorYN`)** | [vision_scorer.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/pipeline/vision_scorer.py) | 라운드 로빈(7.5fps) 얼굴 + HSV 컨투어 + 라플라시안 블러 |
| **오디오 분석** | **실제 기술 스택 없음 (메타데이터 패스스루 스텁 53줄)** | [audio_analyzer.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/pipeline/audio_analyzer.py) | **❌ 미구현 (`w_audio = 0.0`)** |
| **연출 룰 엔진** | 순수 Python FSM (최소/최대 유지, 마진, 블러/무신호 탈출) | [state_machine.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/engine/state_machine.py) | 기본 뼈대만 존재 (공연 문법 부재) |
| **데스크톱 GUI** | **PyQt5** (단일 메인 스레드 `QTimer(33ms)` 루프) | [desktop_app.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/desktop_app.py) | 스크롤형 레이아웃, 오디오/T-Bar/단축키 부재 |
| **보조 웹 서버** | `FastAPI` + `Uvicorn` + `WebSocket` + Vanilla JS | [app.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/server/app.py) | 테스트벤치용 (실전 로컬 앱과 이원화됨) |

> [!NOTE]
> `requirements.txt`에는 현재 `PyQt5`와 `PyATEMMax`가 누락되어 있으며([requirements.txt](file:///c:/Users/ddosu/antigravity_workspace/first/requirements.txt)), 런타임에서 [dependency_manager.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/utils/dependency_manager.py)가 별도로 점검하는 구조입니다.

---

### 2-2. 실제 전문가 밴드공연 스위칭 대비 치명적 부족 사항 (Gap Analysis)

#### 🔴 치명적 결함 (P0 — 라이브 불가 / 품질 직결)
1. **오디오 입력 및 실시간 DSP가 완전히 비어 있음**:
   - [audio_analyzer.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/pipeline/audio_analyzer.py)는 실제 마이크/캡처보드/MP4 소리를 전혀 듣지 않고 외부 `scene_meta` 딕셔너리만 그대로 넘깁니다.
   - 심지어 [vision_scorer.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/pipeline/vision_scorer.py#L26)에서 `w_audio: float = 0.0`으로 설정되어 있어 오디오 보너스가 최종 점수에 0% 반영됩니다.
   - 실제 밴드 공연의 핵심인 **"드럼 비트에 맞춘 정박 컷"**, **"보컬 진입 시 클로즈업"**, **"기타 솔로 하이라이트"**, **"곡 클라이맥스(후렴) 템포 가속"**이 실제 영상/라이브에서 전혀 작동하지 않습니다.
2. **Qt 메인 GUI 스레드 단일 루프 블로킹**:
   - [desktop_app.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/desktop_app.py#L1486-L1579)의 `_tick_frame()`이 GUI 스레드에서 `캡처 → YuNet 추론 → CV 연산 → ATEM UDP 전송 → 6개 모니터 리사이즈`를 순차 실행합니다.
   - 캡처보드 프레임 드랍이나 ATEM 네트워크 지연이 발생하면 버튼 클릭이 먹통이 되어 라이브 중 수동 개입(Manual Override)이 불가능해집니다.
3. **ATEM Mini Pro Fairlight 오디오 프로토콜 불일치 및 단방향 제어**:
   - [controller.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/atem/controller.py#L186)는 구형 ATEM용 `setAudioMixerInputMixOption`을 호출하지만, ATEM Mini Pro는 **Fairlight 오디오 믹서 아키텍처**를 사용합니다.
   - 또한 ATEM 본체 물리 버튼이나 ATEM Software Control에서 PD가 직접 누른 전환 상태를 앱이 역방향으로 읽어오지 않아 상태가 어긋날 수 있으며, `check_connection_health()`가 주기적으로 호출되지 않습니다.

#### 🟠 연출 알고리즘 한계 (P1 — "아마추어 자동 전환" vs "프로 PD 연출"의 격차)
4. **카메라 역할(Role) 개념 부재로 인한 편향**:
   - 현재 모든 카메라를 동일한 공식(`얼굴 크기 +0.15 + 밝기 + 모션`)으로 채점합니다.
   - 결과적으로 **얼굴이 크게 잡히는 보컬 카메라가 거의 항상 1등**을 독점하고, **전체 풀샷(Wide)**이나 **기타 지판/드럼 연주 손 클로즈업**은 얼굴이 작거나 없어서 소외됩니다.
5. **무대 조명(스트로보/무빙라이트)에 취약한 모션 점수**:
   - `cv2.absdiff(gray, prev)`는 무대 조명이 깜빡이면 화면 전체 밝기 변화가 모션으로 오인되어 점수가 폭등합니다.
6. **카메라 패닝(Panning / 리프레이밍) 중 컷 방지 및 안착(Settling) 감지 부재**:
   - 프로 PD는 카메라맨이 앵글을 급히 옮기는 중에는 절대 컷을 치지 않고, 앵글이 피사체에 멈춰 안착한 직후(0.3~0.5초)에 컷합니다. 현재는 심한 블러가 날 때만 제외합니다.
7. **박자 선행 예측(Beat Anticipation) 부재**:
   - 드럼 킥이 터진 *뒤에* 감지해서 UDP 명령을 보내면 캡처 지연 + 분석 + ATEM 처리(총 60~120ms) 때문에 시청자 눈에는 항상 **반 박자 늦은 엇박자 컷**으로 보입니다. BPM 위상을 추적해 박자 도래 ~60ms 전에 선행 트리거해야 칼박자 컷이 됩니다.
8. **방송 문법(Broadcast Shot Grammar) 부재**:
   - 곡의 에너지(조용한 Verse vs 폭발적인 Chorus)에 따른 컷 템포 및 전환 효과(`MIX` vs `CUT`) 자동 가변 부재.
   - Establishing Shot(곡 시작·섹션 전환 시 와이드 샷 제시), Recency Penalty(방금 송출한 카메라 즉시 재선택 억제), 샷 사이즈 리듬(Wide → Medium → Close-up) 로직 부재.

#### 🟡 UI/UX 방송 시인성 부족 (P2 — ATEM Software Control & vMix 대비)
9. **스크롤이 필요한 화면 구조 & Program 모니터 HUD 오염**:
   - 라이브 중에는 화면 스크롤 없이 모든 상태가 한눈에 들어와야 합니다(Zero-Scroll Cockpit).
   - 현재 Program 모니터([desktop_app.py L1555](file:///c:/Users/ddosu/antigravity_workspace/first/src/desktop_app.py#L1555))에 초록/빨강 AI 바운딩 박스가 덮인 `hud_frames`가 출력되어 실제 송출 화면의 구도·노출을 깨끗하게 확인할 수 없습니다.
10. **핵심 방송 계기판 누락**:
    - 실시간 오디오 레벨 미터(dBFS VU Meter + Peak/Clip), BPM 비트 펄스 LED, ATEM 스타일 M/E Bus 버튼 열(Program 적색 / Preview 녹색), 수직 T-Bar, 키보드 단축키, 카메라별 원클릭 Lock/Exclude 버튼이 없습니다.

---

## 3. ATEM Software Control + vMix 스타일 고시인성 UI/UX 설계안

라이브 현장에서 **1초 만에 상황을 파악하고 0.2초 만에 수동 개입**할 수 있도록, ATEM Software Control의 물리 스위처 직관성과 vMix의 멀티뷰·오디오 시인성을 결합한 **Zero-Scroll 16:9 Broadcast Cockpit**을 설계합니다.

```text
+===================================================================================================+
| [● ON AIR / STANDBY] | 스위처: ATEM 192.168.10.240 (●연결) [ATEM|OBS|vMix] | 🥁 124 BPM [●] CHORUS |
| AI: [🤖 AUTO ON] [🛡️ PD우선권] | 분석: 4.2ms | 오디오: ASIO 6ch / HDMI | [⚙️ 설정] [🔬 진단] [⌨️ 단축키] |
+===================================================================================================+
| +-----------------------------------+  +-------------------+  +---------------------------------+ |
| | 🟢 PREVIEW (NEXT: CAM 3 GUITAR)   |  |  [  T-BAR  ]  ▲   |  | 🔴 PROGRAM (ON AIR: CAM 2 VOCAL)| |
| |                                   |  |      ┃┃┃      ┃   |  |     (Clean Feed / [HUD] 토글)   | |
| |        (16:9 Clean / HUD)         |  |      [═══]    ┃   |  |                                 | |
| |                                   |  |      ┃┃┃      ▼   |  |   [● LIVE]  03.4s / 6.0s        | |
| +-----------------------------------+  | [⚡ CUT] [🌊 AUTO] |  +---------------------------------+ |
| | 사유: 기타 솔로 +0.34 | 다음박자 0.2s|  | [MIX][DIP][WP][DV]|  | 🔊 MASTER AUDIO VU METER (dBFS) | |
| +-----------------------------------+  | 0.6s | [PiP][FTB] |  | L ██████████████████░░░ -6.2dB  | |
|                                        +-------------------+  | R █████████████████░░░░ -6.8dB  | |
+===================================================================================================+
|  [1] WIDE (풀샷)         [2] VOCAL (보컬) ●ON AIR   [3] GUITAR (솔로) ●NEXT  [4] DRUM (드럼)      |
|  +-------------------+   +-------------------+      +-------------------+    +-------------------+ |
|  |   카메라 1 영상    |   |   카메라 2 영상    |      |   카메라 3 영상    |    |   카메라 4 영상    | |
|  | [구도■ 모션■ 음■]  |   | [구도■ 모션■ 음■]  |      | [구도■ 모션■ 음■]  |    | [구도■ 모션■ 음■]  | |
|  +-------------------+   +-------------------+      +-------------------+    +-------------------+ |
|  [📌고정][🚫제외][역할▾]   [📌고정][🚫제외][역할▾]    [📌고정][🚫제외][역할▾]  [📌고정][🚫제외][역할▾] |
+===================================================================================================+
| ATEM M/E CONTROL DECK (단축키 연동)              | 하단 콤팩트 탭 (스크롤 없음)                      |
| PGM (적색): [ 1 ] [●2●] [ 3 ] [ 4 ] [MP1] [BLK] | [🎛️ 연출/장르프리셋] [🎙️ 오디오/채널매핑]        |
| PVW (녹색): [ 1 ] [ 2 ] [●3●] [ 4 ] [MP1] [BLK] | [🔌 스위처(ATEM/OBS/vMix)] [📊 타임라인/로그]    |
| ⌨️ 1~4:PVW | Ctrl+1~4:PGM | Space:CUT | Ent:AUTO|  └ 곡 에너지 파형 + 샷 유지 게이지 + 최근 컷 로그  |
+===================================================================================================+
```

### UI 시인성 핵심 원칙 5가지
1. **Color-Coded Broadcast Tally 표준 준수**: `PROGRAM = #E5252A(적색 6px + 발광 버튼)`, `PREVIEW = #22C55E(녹색 4px + 발광 버튼)`, `WARNING/BLUR/PAN = #F59E0B(황색)`, `LOCKED = #3B82F6(청색)`.
2. **Program Clean Feed 기본화**: 송출 모니터(Program)에는 AI 디버그 박스를 기본적으로 끄고 깨끗한 방송 화면을 보여주며, 필요 시 우측 상단 `[AI HUD]` 토글로만 오버레이합니다.
3. **실시간 오디오 시각화 (vMix/Fairlight 수준)**: 스테레오 마스터 VU 미터(그린/옐로우/레드 클립 존 + 피크 홀드)와 각 채널(또는 주파수 대역: Drum/Vocal/Guitar)의 활성 인디케이터를 화면에서 즉시 확인합니다.
4. **즉각적인 PD 수동 개입 (Zero-Friction Override)**:
   - 키보드 단축키: `1~4`(Preview 선택), `Shift/Ctrl+1~4`(Program 즉시 컷), `Space`(CUT), `Enter`(AUTO), `A`(AI 자동 일시정지/재개), `L`(현재 카메라 락).
   - 각 카메라 카드의 `[📌 고정 Lock]`(AI 전환 잠시 잠금), `[🚫 제외 Mute]`(카메라맨 이동/배터리 교체 시 즉시 후보 제외).
5. **실시간 수직 T-Bar & 전환 진행률 표시**: `MIX`/`WIPE`/`DVE` 전환 중 T-Bar가 실시간으로 움직이며, 사용자가 마우스로 T-Bar를 직접 드래그해 수동 크로스페이드도 수행할 수 있습니다.

---

## 4. 전문가급 밴드공연 퀄리티 달성을 위한 단계별 구현 로드맵

### Phase 1: 멀티스레드 엔진 아키텍처 & 통합 스위처/오디오 I/O 계층 구축
UI 프리징을 원천 차단하고 ATEM·OBS·vMix 및 실시간 오디오를 동시에 다룰 수 있는 기반을 세웁니다.

- **스레드 분리 (`src/core/engine_runner.py` 신규)**:
  - `CaptureWorker (QThread)`: DirectShow / 멀티뷰 크롭 / MP4 영상+오디오 동기 디코딩 (최신 프레임 링 버퍼 유지, 프레임 드랍 시 지연 누적 방지).
  - `AnalysisWorker (QThread)`: Vision + Audio DSP + State Machine 연산 (목표 `< 10ms/frame`).
  - `SwitcherIOWorker (QThread)`: ATEM UDP / OBS WebSocket / vMix HTTP 비동기 명령 전송 및 **10Hz 양방향 상태 폴링(ATEM 물리 버튼 상태 동기화 + 자동 재연결)**.
- **통합 스위처 어댑터 (`src/switcher/` 패키지 확장)**:
  - `BaseSwitcherAdapter` 추상화 → `ATEMAdapter` (`PyATEMMax` + **Fairlight 오디오 API 보정** + `inTransition` 실시간 확인 + T-Bar `setTransitionPosition` + DSK/MP1 지원), `OBSAdapter` (`obsws-python` Scene/Transition 연동), `vMixAdapter` (vMix HTTP API `/api` XML 상태 파싱 + Cut/Fade/Preview 제어).
- **실제 오디오 인제스터 (`src/capture/audio_ingestor.py` 신규)**:
  - Live 모드: `sounddevice` (WASAPI / ASIO 멀티채널 선택, HDMI 캡처카드 오디오, ATEM USB 오디오 지원, Sync Offset 조절).
  - File 모드: `FFmpeg` 서브프로세스 PCM 파이프(또는 `PyAV`)로 MP4 파일의 실제 오디오 트랙을 프레임 타임스탬프와 1:1 동기화 디코딩.

### Phase 2: 실시간 오디오 DSP & 카메라 역할 기반(Role-Aware) AI 연출 엔진
"아무 카메라나 얼굴 크면 컷"하는 수준을 넘어 **실제 공연 중계 PD의 사고 과정**을 알고리즘화합니다.

- **실시간 오디오 DSP (`src/pipeline/audio_dsp.py` 신규)**:
  - **Onset / BPM / Beat Phase 추적기**: 저역(40~150Hz) + 중역(150~400Hz) Spectral Flux로 킥/스네어 온셋 검출, 실시간 BPM 추정 및 **박자 선행 예측(Beat Anticipation: ~60ms 전 트리거)**으로 하드웨어 지연을 상쇄한 칼박자 컷 구현.
  - **2가지 오디오 분석 모드**:
    - *Pro Multi-Channel 모드 (FOH ASIO/멀티트랙)*: 오디오 채널 ↔ 카메라 직접 매핑 (`Ch3 Vocal → Cam2`, `Ch4 Guitar → Cam3`, `Ch1-2 Drum → Cam4`). 채널별 Envelope가 임계값을 돌파하면 해당 카메라에 즉각 가산점.
    - *Stereo Mix 모드 (HDMI/USB 스테레오)*: 주파수 대역 에너지 + Spectral Centroid/Flatness로 곡 섹션 에너지(`QUIET` / `GROOVE` / `CLIMAX`) 및 보컬 대역(300Hz~3kHz) vs 기타 솔로 대역(1.2~5kHz) 돌출도를 실시간 추정.
- **역할 기반 비전 파이프라인 (`src/pipeline/vision_scorer.py` 고도화)**:
  - 카메라별 역할 프로필 (`WIDE`, `VOCAL`, `INSTRUMENT`, `DRUM`, `ROAMING`) 도입 및 **역할별 전용 채점 가중치** 적용:
    - `WIDE`: 무대 전체 균형·수평 안정성·조명 변화 시 강점 (얼굴 크기 패널티 제거!).
    - `VOCAL`: YuNet 얼굴 검출 + 골든 룰 + 정면 응시 + 상반신 헤드룸 + 보컬 오디오 매칭.
    - `INSTRUMENT / DRUM`: 얼굴 의존도 축소, 피사체 영역 내 **조명 불변 광학 흐름(Optical Flow / Edge Motion)**으로 연주 손동작·드럼 스틱 에너지 측정.
  - **카메라 패닝(Panning) & 안착(Settling) 감지기**:
    - 전역 Optical Flow 벡터의 일관된 방향성(Global Pan Velocity)을 계산하여 카메라맨이 앵글을 이동 중일 때는 `PANNING` 상태로 후보 제외 → 이동이 멈추고 0.35초 안착한 뒤 선명도가 회복되면 컷 후보로 승격.
  - **조명 불변 전처리**: CLAHE / 정규화 그레이스케일 + 에지 기반 차분으로 무대 스트로보·LED 깜빡임에 의한 모션 오탐 차단.
- **방송 연출 문법 State Machine (`src/engine/state_machine.py` 고도화)**:
  - **에너지 연동 동적 템포**: 조용한 구간(발라드/벌스) → 유지 시간 1.4배 연장 + 부드러운 `MIX (0.8~1.2s)`; 클라이맥스(코러스/솔로) → 유지 시간 0.7배 단축 + 정박 `CUT`.
  - **Shot Grammar 규칙**:
    - *Establishing Shot*: 곡 시작·에너지 급변(Verse→Chorus) 시 `WIDE` 샷 우선 삽입.
    - *Recency Penalty & Cooldown*: 방금 전 내려온 카메라에 지수 감쇠 페널티를 주어 1↔2 핑퐁(Ping-Pong) 방지.
    - *PD Priority Lock*: 운영자가 수동 컷 실행 시 설정된 보호 시간(예: 5초) 동안 AI 개입 유예.

### Phase 3: ATEM + vMix 하이브리드 Zero-Scroll 방송 콕핏 UI 리디자인
- [desktop_app.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/desktop_app.py)를 모듈화(`src/ui/` 패키지로 분리: `monitors.py`, `multiview_grid.py`, `me_deck.py`, `audio_meter.py`, `settings_tabs.py`)하여 유지보수성과 성능을 대폭 개선합니다.
- 위 3장의 콕핏 레이아웃(Dual Monitor Clean Feed + Vertical T-Bar + Stereo VU Meter + 4-Cam Role Cards + ATEM M/E Bus + 키보드 단축키)을 적용합니다.
- **드라이런(Dry-Run) 리허설 모드**: 실제 ATEM에 명령을 보내지 않고 AI의 전환 판단과 타이밍만 실시간 모니터링·녹화해 리허설에서 안전하게 검증할 수 있게 합니다.

### Phase 4: 전문가 밴드공연 정량 벤치마크 및 검증 체계
- `data/real_concert` 실제 1분 공연 영상의 **실제 오디오 트랙**을 연동해 End-to-End 벤치마크 고도화:
  - **정박 컷 일치율 (On-Beat Cut Alignment %)**: 실제 드럼 온셋 ±80ms 이내 전환 비율.
  - **블러/패닝 송출 차단율 (Target ≥ 99.5%)**.
  - **카메라 역할 배분 균형도 (Wide / Vocal / Solo / Drum 엔트로피)**.
  - **프레임 처리 지연 (End-to-End Pipeline Latency < 15ms, UI 30fps 무드랍)**.
- 단위/통합 테스트 추가 (`tests/test_audio_dsp.py`, `tests/test_role_vision.py`, `tests/test_switcher_adapters.py`, `tests/test_broadcast_grammar.py`).

---

## 5. 확정 필요한 설계 결정 사항 (User Decisions)

구현에 착수하기 전에 아래 3가지 환경/선호 사항을 알려주시면 해당 환경에 100% 최적화하여 Phase 1부터 바로 개발을 진행하겠습니다.

1. **주력 스위칭 플랫폼 우선순위**:
   - **A안 (추천)**: ATEM Mini Pro(`PyATEMMax`)를 1순위로 완성하고, OBS(`obs-websocket`) / vMix(`HTTP API`) 어댑터를 옵션으로 함께 제공
   - **B안**: vMix 또는 OBS 단독 멀티캠 스위칭을 1순위로 우선 개발
2. **실제 밴드 공연 현장의 오디오 입력 환경**:
   - **A안**: ATEM HDMI OUT 캡처보드 또는 USB-C에서 들어오는 **스테레오 마스터 믹스** 기준 (추가 장비 불필요)
   - **B안**: 공연장 디지털 믹서(X32 등) / 멀티채널 USB 오디오 인터페이스를 통한 **ASIO 멀티채널 입력**도 함께 지원 (보컬/기타/드럼 채널별 초정밀 감지)
3. **비전 모델 경량화 vs 정확도 목표 (PC 사양)**:
   - **CPU 전용 초경량 (권장 기본값)**: OpenCV + YuNet ONNX + 광학 흐름(Optical Flow) — 일반 노트북에서도 30fps, `< 10ms`
   - **GPU 가속 확장 옵션 (NVIDIA CUDA/ONNX Runtime)**: 경량 포즈/인물 모델(`YOLOv8n-pose` ONNX) 추가하여 기타/드럼 연주 자세까지 정밀 인식
