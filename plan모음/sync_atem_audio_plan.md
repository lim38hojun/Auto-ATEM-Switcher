# vMix·ATEM 4채널 싱크 정밀 진단 보고서 & 3모드 오디오 UI 고도화 계획

> [!IMPORTANT]
> 현재 코드베이스를 실제 실행 경로 기준으로 한 줄씩 점검한 결과, **(1) vMix 4영상 동기화에서의 250ms 계단식 끊김(Interpolator 누락)**, **(2) 실제 ATEM 캡처보드 연결 시 화면이 열리지 않는 치명적 버그 2건**을 발견했습니다. 본 문서는 두 점검 결과와 함께 요청하신 **3가지 오디오 선택 모드 + 직관적 오디오 UI 리디자인 실행 계획**을 정리합니다.

---

## Part 1. 점검 결과 A — vMix 4개 영상 재생 시점 자동 일치 여부

### 🟡 현재 판정: **시점은 잡히지만, 250ms 계단식 끊김(스터터링) + 상태(`Paused`) 미반영 문제가 남아 있음**

| 점검 항목 | 현재 코드 동작 | 실제 결과 및 문제점 |
| :--- | :--- | :--- |
| **원본 FPS 속도 일치** | `CAP_PROP_FPS` × 벽시계 기반 계산 ([ingestor.py L468](file:///c:/Users/ddosu/antigravity_workspace/first/src/capture/ingestor.py#L468)) | ✅ 20/24/30/60fps 영상 모두 1.0x 정상 속도 유지 |
| **vMix `position(ms)` 연동** | [worker_engine.py L129](file:///c:/Users/ddosu/antigravity_workspace/first/src/core/worker_engine.py#L129)에서 **0.25초(4Hz)마다** 폴링 후 직전 `position_ms`를 매 프레임 그대로 전달 | 🔴 **계단식 멈춤/점프 버그**: 폴링 사이 7~8프레임 동안 `ext_pos_ms`가 고정되어 화면이 0.25초 멈췄다가 한 번에 7프레임 점프함 (4fps처럼 끊김) |
| **vMix 일시정지(`Paused`) 연동** | `position_ms`만 읽고 `state` (`Running` / `Paused`)를 시계 보간에 활용하지 않음 | 🟠 vMix에서 영상을 일시정지하거나 4개 중 일부만 정지했을 때 정확한 정지/재생 추종 불가 |
| **4영상 동시 시작 정렬** | `.vmix` 프리셋 로드 시에는 0초 정렬되나, 개별 슬롯에 MP4를 순차 지정할 때는 기존 시계와 따로 열릴 수 있음 | 🟠 4개 MP4를 개별 지정한 뒤 vMix에서 재생 시작 시 즉각 추종하려면 `Running` 보간 + `Sync` 필요 |

### ✅ 해결 설계 (Part 1)
1. **실시간 밀리초 보간(Smooth Clock Interpolation)**:
   - `VMixHTTPAdapter`에 폴링 시각(`last_poll_wall`)과 각 Input의 `state` (`Running` / `Paused`)를 함께 저장합니다.
   - `get_external_cam_positions_ms()` 호출 시 `state == "Running"`인 채널은 `position_ms + (now - last_poll_wall) * 1000.0`을 계산해 반환합니다.
   - 결과: **30/60fps 부드러운 재생을 유지하면서 vMix의 4개 영상 재생 시점과 ±16ms(1프레임 이내) 자동 일치!** (`Paused`일 때는 정확히 그 프레임에 정지.)

---

## Part 2. 점검 결과 B — ATEM Mini Pro 실제 영상 수신·알고리즘 인식·싱크 여부

### 🔴 현재 판정: **4분할 인식·싱크 구조는 정상이지만, 실제 ATEM 캡처보드를 여는 배선에 치명적 버그 2건 존재!**

#### 발견된 치명적 버그 2건
1. **🔴 버그 1 — `[🖥️ ATEM 멀티뷰 크롭 모드]`가 실제 HDMI 캡처보드를 열지 않음!**
   - [desktop_app.py L1745](file:///c:/Users/ddosu/antigravity_workspace/first/src/desktop_app.py#L1745)에서 버튼을 누르면 `ingestor.set_mode("multiview_crop")`을 호출합니다.
   - 그런데 [ingestor.py L345-L351](file:///c:/Users/ddosu/antigravity_workspace/first/src/capture/ingestor.py#L345-L351)은 **`self.mode == "live_webcam"`일 때만** DirectShow 캡처보드를 열고, `"multiview_crop"`일 때는 로컬 파일 `data/synthetic/multiview_10split.mp4`만 찾습니다!
   - 따라서 **단독 `.exe`나 실제 공연 현장에서 ATEM HDMI 캡처보드를 꽂고 `[🖥️ ATEM 멀티뷰 크롭 모드]`를 눌러도 캡처보드가 열리지 않고 검정 화면만 나오는 상태**입니다.
2. **🔴 버그 2 — HDMI 캡처보드 장치 번호(`device_index`) 선택 불가 (`#0` 고정)**
   - 노트북처럼 내장 웹캠이 `#0`, ATEM HDMI 캡처보드가 `#1` 또는 `#2`에 잡히는 환경에서, 현재는 멀티뷰 캡처보드 번호를 고르는 UI가 없어 무조건 `#0`(노트북 웹캠)만 열려고 합니다.

#### ATEM 영상 인식 & 싱크 자체 검증 결과
- **4개 카메라 간 싱크**: ✅ **완벽(0ms 오차)**. ATEM Mini Pro 내부 FPGA가 4개 HDMI 카메라를 동일 클럭으로 `1920×1080` 10분할 단일 프레임에 합성해 보내므로 4개 카메라가 100% 동일 시점으로 들어옵니다.
- **알고리즘 4개 인식**: ✅ `ATEM_10SPLIT_SAFE_ROIS` (`y=546..782`, 테두리 탈리 3px 및 하단 라벨 제외)가 ATEM Mini Pro 표준 10분할 레이아웃(상단 PVW/PGM, 중단 Cam 1~4)과 일치하며, 블러·패닝·역할별 채점이 정상 작동합니다.
- **스위칭 지연 싱크**: ✅ 캡처보드 지연(35~70ms) + 분석(5~10ms) + ATEM UDP 전환(16~33ms) ≈ **60~110ms**이며, `RealTimeAudioDSP`의 **65ms 박자 선행 예측(Beat Anticipation)**으로 정박 컷 보정이 작동합니다.

### ✅ 해결 설계 (Part 2)
1. **`multiview_roi` 라이브 캡처보드 우선 열기 수정 (`src/capture/ingestor.py`)**:
   - `multiview_roi` 슬롯이 지정된 `device_index`(실제 HDMI 캡처보드)를 갖고 있으면 `mode` 이름과 무관하게 **즉시 DirectShow 1920×1080 캡처보드를 열어** 실시간 크롭하도록 수정합니다.
2. **ATEM 멀티뷰 캡처보드 자동 감지 + 선택 드롭다운 추가 (`src/desktop_app.py`)**:
   - `[🖥️ ATEM 멀티뷰 크롭 모드]` 클릭 시 `WindowsDeviceManager`로 연결된 장치 중 `HDMI_MULTIVIEW_CAPTURE` 역할(Cam Link / USB3.0 HD Video Capture / Elgato / Magewell 등)을 **자동 선택**해 바인딩하고, `[🔌 스위처]` 탭에서 **ATEM 멀티뷰 입력 캡처보드 드롭다운**으로 원하는 장치를 수동 변경할 수도 있게 합니다.

---

## Part 3. 3가지 오디오 선택 모드 & 직관적 오디오 UI 리디자인 계획

### 3-1. 3가지 오디오 모드 아키텍처 (`src/capture/audio_ingestor.py` & `src/core/worker_engine.py`)

```mermaid
flowchart LR
    subgraph MODES["3가지 오디오 입력 모드 선택"]
        M1["모드 1: 각 영상 오디오 자동 전환 (Follow On-Air Video)"]
        M2["모드 2: 한 영상 오디오 고정 (Lock CAM 1 / 2 / 3 / 4)"]
        M3["모드 3: 외부 마이크 / 오디오 장치 지정 (Live Mic / HDMI / ASIO)"]
    end

    M1 -->|"Program CAM 변경 시 15ms 팝방지 크로스페이드"| MIX["AudioIngestor 통합 PCM 출력"]
    M2 -->|"선택한 1개 CAM의 영상 오디오만 계속 유지"| MIX
    M3 -->|"선택한 마이크/캡처보드/FOH 장치 실시간 수신"| MIX

    MIX --> DSP["RealTimeAudioDSP (VU 미터 · BPM · 솔로 감지)"]
    MIX --> OUT["오디오 모니터 출력 (스피커 / VB-Cable -> vMix)"]
```

1. **모드 1 — `🎬 각 영상 오디오 따라가기` (`per_video_follow`)**:
   - `CAM 1~4`에 MP4 영상을 지정할 때마다 `AudioIngestor`가 각 슬롯의 오디오 트랙을 **`_slot_pcms[cam_id]`**에 백그라운드로 로드합니다(최대 4트랙 독립 보관).
   - 현재 방송 송출 중인 `Program` 카메라(`decision.program_cam`)에 해당하는 영상의 오디오를 자동으로 읽어 DSP 분석 + 모니터/vMix 출력으로 보냅니다.
   - 카메라가 전환될 때 **15ms 코사인 크로스페이드**를 적용해 "틱!" 하는 팝 노이즈 없이 부드럽게 전환됩니다.
2. **모드 2 — `🔒 한 영상 오디오 고정` (`single_video_lock`)**:
   - 사용자가 `[CAM 1]` `[CAM 2]` `[CAM 3]` `[CAM 4]` 버튼 중 하나를 선택하면, 화면이 어떤 카메라로 전환되든 **항상 그 1개 영상의 오디오만 고정 재생·분석**합니다.
   - 밴드 공연 멀티캠 MP4 4개 중 메인 음원이 들어있는 1번 영상의 소리를 고정할 때 이상적입니다.
3. **모드 3 — `🎙️ 외부 마이크 / 오디오 장치 지정` (`live_mic`)**:
   - PC에 연결된 **마이크, ATEM USB-C 오디오, HDMI 캡처보드 오디오, FOH 오디오 인터페이스(ASIO/WASAPI)**를 드롭다운에서 직접 고르고 `[🔄 새로고침]`으로 실시간 연결 장치를 갱신할 수 있습니다.
   - 4채널 이상 프로 오디오 인터페이스 선택 시 드럼/보컬/기타 채널 매핑도 바로 설정할 수 있습니다.

---

### 3-2. 직관적 오디오 탭 UI 레이아웃 (`QStackedWidget` 기반 — 한눈에 3단계)

기존 오디오 탭의 복잡한 컨트롤을 **상단 3개 큰 모드 버튼 + 중단 모드별 전용 1줄 컨트롤 + 하단 공통 출력/싱크 1줄**로 정리합니다.

```text
+-----------------------------------------------------------------------------------------+
| 오디오 모드:  [ ● 🎬 각 영상 오디오 따라가기 ]  [ ○ 🔒 한 영상 오디오 고정 ]  [ ○ 🎙️ 마이크/장치 지정 ] |
+-----------------------------------------------------------------------------------------+
| (모드 1 화면) 🎬 현재 송출(Program) 카메라의 영상 오디오를 자동 재생·분석합니다.                 |
|              트랙 상태: [CAM1 ✅] [CAM2 ✅] [CAM3 ✅] [CAM4 🔇무음]  (전환 시 15ms 부드러운 페이드)|
|                                                                                         |
| (모드 2 화면) 🔒 오디오를 고정할 영상 선택:  [ ● CAM 1 ] [ CAM 2 ] [ CAM 3 ] [ CAM 4 ]         |
|              현재 고정: CAM 1 (cam1_wide.mp4) — 화면이 바뀌어도 이 영상의 소리만 유지됩니다.     |
|                                                                                         |
| (모드 3 화면) 🎙️ 마이크/장치: [ USB Mic / ATEM / HDMI Capture / ASIO ▾ ] [🔄 새로고침]         |
|              FOH 멀티채널(선택): 드럼[1] 보컬[3] 기타[4] [적용]                              |
+-----------------------------------------------------------------------------------------+
| 🔊 출력(vMix/스피커): [ CABLE Input (VB-Audio) / 스피커 ▾ ] | 싱크보정: [───●───] 0ms | AFV  |
+-----------------------------------------------------------------------------------------+
```

---

## Part 4. 변경 대상 파일 및 검증 계획

### 수정할 파일
1. [adapters.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/switcher/adapters.py): `VMixHTTPAdapter`에 `last_poll_wall` 및 Input `state` 기반 **실시간 `position(ms)` 보간기** 추가.
2. [ingestor.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/capture/ingestor.py): `multiview_roi`가 실제 DirectShow ATEM 캡처보드를 즉시 열도록 버그 수정 + 캡처보드 장치 인덱스 바인딩 지원.
3. [audio_ingestor.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/capture/audio_ingestor.py): 4채널 개별 영상 오디오 트랙 보관(`_slot_pcms`), **3가지 오디오 모드(`per_video_follow` / `single_video_lock` / `live_mic`)**, 카메라 전환 시 **15ms 크로스페이드** 구현.
4. [worker_engine.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/core/worker_engine.py): 현재 `program_cam` 및 보간된 vMix `position(ms)`를 `AudioIngestor`에 전달해 3모드 오디오가 영상과 프레임 단위로 정확히 맞물려 동작하도록 연동.
5. [desktop_app.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/desktop_app.py):
   - 오디오 탭을 **3-버튼 모드 전환 + `QStackedWidget` 직관적 UI**로 리디자인 + MP4 개별/일괄 지정 시 해당 슬롯 오디오 자동 로드.
   - ATEM 멀티뷰 캡처보드 자동 선택 및 장치 선택 드롭다운 추가.

### 자동화 검증 계획 (`tests/`)
- **vMix 실시간 보간 싱크 테스트**: 0.25초 폴링 사이에서도 `position_ms`가 부드럽게 증가(30fps 무스터터링)하고 `Paused` 시 정확히 정지하는지 검증.
- **ATEM 라이브 캡처보드 바인딩 테스트**: `multiview_roi` + `device_index` 지정 시 파일 폴백 없이 하드웨어 캡처 경로를 정상 호출하는지 검증.
- **3모드 오디오 전환 테스트**:
  - `per_video_follow`: Program이 Cam 1→Cam 2로 바뀔 때 출력 PCM 주파수/신호가 Cam 2 오디오로 전환되며 크로스페이드가 동작하는지 검증.
  - `single_video_lock`: Program이 Cam 1→Cam 3으로 바뀌어도 Lock된 Cam 1 오디오가 그대로 유지되는지 검증.
  - `live_mic`: 라이브 장치 모드 전환 및 오디오 장치 목록 갱신 검증.
- 전체 `pytest tests/ -v` 통과 + 경량 단독 `.exe` 재빌드 + GitHub 푸시.
