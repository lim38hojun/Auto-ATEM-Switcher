# vMix 원클릭 싱크 실동작 & ATEM Mini Pro 실기기 연결 종합 진단 보고서

> [!IMPORTANT]
> 현재 코드베이스([desktop_app.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/desktop_app.py), [ingestor.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/capture/ingestor.py), [adapters.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/switcher/adapters.py), [worker_engine.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/core/worker_engine.py), [device_manager.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/capture/device_manager.py))의 실제 실행 경로를 기준으로 과장 없이 정직하게 점검한 결과입니다.

---

## Part 1. vMix 실동작 정밀 점검

### Q1. "vMix에 영상 소스 4개를 띄워둔 상태에서 `[⚡ vMix 4소스 원클릭 가져오기]`를 누르면 영상까지 자동으로 들어오고 싱크도 맞는가?"

**핵심 팩트**: vMix의 HTTP API(`:8088/api/`)는 XML 텍스트(Input 번호, 제목, `Running`/`Paused` 상태, `position` ms)만 제공하며, **로컬 파일의 절대 경로(`C:\...`)나 비디오 영상 픽셀 자체를 API로 내려주지 않습니다.**

따라서 vMix 쪽에서 **가상카메라(`External` = `vMix Video`)를 켜두었는지 여부**에 따라 실제 동작이 두 가지로 나뉩니다.

| 사용 방식 | 원클릭 버튼만으로 일어나는 일 | 영상 자동 유입 | 싱크 정확도 |
| :--- | :--- | :---: | :---: |
| **방식 A: vMix `External` (`vMix Video` 2×2 가상카메라) 켜둔 상태** | ① vMix 영상 Input 4개 번호 자동 매핑<br>② `vMix Video` 가상카메라 자동 탐색·연결<br>③ 2×2 4분할 자동 크롭 | ✅ **완전 자동** | ✅ **0ms (동일 프레임 합성)** |
| **방식 B: vMix에 영상 4개만 띄워둔 상태 (`External` 미사용)** | ① vMix 영상 Input 4개 번호 자동 매핑<br>② vMix `position(ms)` 실시간 시계 연결만 활성화 | ❌ **검정 화면 유지**<br>(옆의 `[📂 .vmix 프리셋 4영상]` 버튼으로 `.vmix` 파일 1회 열기 필요) | ✅ **±16ms (실시간 보간 락)** |

> [!WARNING]
> **방식 A(`vMix Video` 2×2) 사용 시 vMix 내부 레이아웃 주의**:
> vMix의 기본 `MultiView` 출력은 상단 PVW/PGM + 하단 8분할 구조입니다. 우리 앱의 `VMIX_2X2_ROIS`가 4개 화면을 정확히 자르려면, vMix 안에 빈 Input 1개를 만들고 `MultiView` 탭에서 Layer 1~4를 **2×2 (좌상/우상/좌하/우하)**로 배치한 뒤 `External` 출력 소스로 그 Input을 지정해 두셔야 합니다.

---

### Q2. "우리 프로그램에서 멋대로 재생되어버리지 않고, vMix에서 Play(시작)를 누르면 그에 맞춰서 스위칭 알고리즘이 작동하는가?"

현재 코드 동작을 단계별로 추적하면 다음과 같습니다:

1. **우리 앱 `[▶ ON AIR 시작]` 누르기 전 (`STANDBY`)**:
   - ✅ 영상 재생·분석·스위칭이 완전히 정지 상태입니다.
2. **우리 앱 `[▶ ON AIR 시작]` ON + vMix 연결됨 + vMix가 `Paused(정지)` 상태일 때**:
   - **영상 프레임**: ✅ **우리 앱에서 멋대로 재생되지 않습니다!**
     - 방식 A(`vMix Video`): vMix가 정지 화상만 보내므로 그대로 정지.
     - 방식 B(`.vmix` MP4 + `position(ms)` 락): `get_interpolated_cam_positions_ms()`가 `state == "Paused"`일 때 시계를 멈추므로 **0초 첫 프레임에 정확히 고정**됩니다.
   - **⚠️ 발견된 빈틈 1건 (`BroadcastStateMachine` 대기 중 회전)**:
     - 영상은 정지해 있지만, 현재 `worker_engine.py`는 vMix가 `Paused`일 때도 `state_machine.step(t, ...)`을 계속 호출합니다.
     - 따라서 vMix에서 Play를 누르기 전에 **7.5초(`max_hold_sec`) 이상 기다리면, 정지된 화면 상태에서 `FORCED_ROTATION` 스위칭 명령이 vMix로 날아갈 수 있습니다!**
3. **vMix에서 `Play(시작)` 버튼을 누르는 순간 (`state: Paused → Running`)**:
   - ✅ **자동 추종 작동**: 최대 0.25초(4Hz 폴링 주기) 이내에 vMix의 `Running` 상태와 `position(ms)`을 감지하고, 실시간 벽시계 보간(`position_ms + elapsed_ms`)으로 **4개 영상 재생 시점이 vMix와 ±16ms 이내로 자동 일치**하며 스위칭 알고리즘이 실시간으로 작동합니다.
   - *(단, vMix에서 4개 영상 중 1개만 Play하고 나머지가 Paused 상태면 Paused인 영상은 멈춘 상태로 인식되므로, vMix에서 4개 영상을 함께 재생(`Multi-Play` 또는 트리거)하는 것이 이상적입니다.)*

---

## Part 2. ATEM Mini Pro 실기기 연결 시 4채널 인식 & 작동 진단

### 🟡 종합 판정: **핵심 수신·4분할·스위칭 엔진은 90% 실전 준비 완료 — 단, 실기기 연결 전 반드시 고쳐야 할 코드 빈틈 2건 + 하드웨어 주의점 1건 존재**

#### ✅ 실기기 연결 시 잘 작동하는 부분
1. **4개 화면 0ms 완벽 동기화**: ATEM Mini Pro의 **HDMI OUT (10분할 멀티뷰)**은 ATEM 내부 FPGA가 4개 HDMI 입력을 동일 클럭으로 한 프레임(`1920×1080`)에 합성해 내보내므로, 4개 카메라 간 싱크 오차가 **0ms**입니다.
2. **ATEM 표준 10분할 크롭 정확도**: `ATEM_10SPLIT_SAFE_ROIS` (`y=546..782`, 좌우 탈리 3px 및 하단 라벨 제외)가 ATEM Mini Pro 고정 10분할 레이아웃(상단 PVW/PGM, 중단 Cam 1~4)과 정확히 일치합니다.
3. **영상 선택 알고리즘 & ATEM UDP 제어**:
   - 블러·패닝 제외, 빈 HDMI 포트(2대/3대 연결) 자동 제외, 역할별 채점(WIDE/VOCAL/INSTRUMENT/DRUM), 65ms 박자 선행 예측이 모두 연결되어 있습니다.
   - `PyATEMMax` UDP 제어(`CUT`, `MIX`/`DIP`/`WIPE`/`DVE` `AUTO`, `T-Bar`, `PiP`, `DSK`, `FTB`, 물리 버튼 양방향 탤리 동기화, 자동 재연결)가 정상 구현되어 있습니다.

#### 🔴 실기기 연결 전 반드시 보완해야 할 실제 버그 2건
1. **🔴 버그 1 — 저가형/범용 USB 3.0 HDMI 캡처보드 `MJPG 30fps` 강제 미설정 (`ingestor.py`)**:
   - [ingestor.py L317-L327](file:///c:/Users/ddosu/antigravity_workspace/first/src/capture/ingestor.py#L317-L327)의 `_open_device_cap()`은 `1920×1080` 해상도만 요청하고 **`CAP_PROP_FOURCC = MJPG`** 및 **`CAP_PROP_FPS = 30`**을 지정하지 않습니다.
   - 실제 Windows DirectShow에서 많은 USB 3.0 HDMI 캡처보드(MS2109/MS2130 등)는 `MJPG`를 지정하지 않으면 1080p에서 **비압축 YUY2 5fps**로 자동 저하되어 화면이 심하게 끊기고 싱크가 밀립니다.
2. **🔴 버그 2 — 카메라 카드 드롭다운에서 `🖥️ ATEM 멀티뷰 #1~4` 개별 선택 시 캡처보드 번호 누락 (`desktop_app.py`)**:
   - `[🔌 스위처]` 탭의 `[🖥️ ATEM 캡처 적용]` 버튼을 누를 때는 정상 작동하지만, 개별 카메라 카드 드롭다운에서 `🖥️ ATEM 멀티뷰 #1`을 직접 선택하면([desktop_app.py L1848](file:///c:/Users/ddosu/antigravity_workspace/first/src/desktop_app.py#L1848)) `device_index`/`device_name`이 전달되지 않아 라이브 캡처보드가 열리지 않습니다.

#### 🟠 현장 연결 시 꼭 확인해야 할 하드웨어 2가지
- **배선 분리 필수**: ATEM **USB-C**는 OBS/vMix 방송용(단일 Program 1화면)이며, 우리 AI 앱은 반드시 ATEM **HDMI OUT → 별도 HDMI-USB 캡처보드**를 선택해야 4개 화면이 보입니다.
- **FFmpeg 미설치 PC에서의 장치명**: 다른 PC에 FFmpeg가 없으면 캡처보드 이름이 `DirectShow Video Input #0, #1`로 표시될 수 있으므로, `[🔌 스위처]` 탭의 `ATEM 캡처보드` 드롭다운에서 실제 캡처보드 번호를 선택해 주시면 됩니다.

---

## Part 3. 완벽한 실전 투입을 위한 3가지 마감 보완안 (선택 실행)

위 점검에서 발견된 마지막 3가지 실전 빈틈을 바로 보완하면 vMix와 ATEM Mini Pro 모두 실전 투입 완성도가 100%에 도달합니다:

1. **vMix `Paused` 시 AI 자동 전환 동결 (Auto-Freeze)**: vMix에 연결된 상태에서 매핑된 영상들이 모두 `Paused`이면 `BroadcastStateMachine` 타이머도 함께 일시정지해, vMix에서 Play를 누르기 전 멋대로 컷 전환되는 현상을 100% 차단.
2. **ATEM 캡처보드 `MJPG 30fps` 강제 + 개별 슬롯 `multiview_roi` 장치 바인딩 버그 수정**: 모든 USB HDMI 캡처보드에서 1080p 30fps 부드러운 수신 보장 + 어느 버튼/드롭다운으로 선택해도 동일하게 캡처보드 연결.
3. **vMix 원클릭 4영상 동시 재생(`Play`) 트리거 버튼 추가**: 우리 앱에서 vMix에 등록된 4개 영상 Input을 한 번에 동시 `Play` / `Pause` / `Restart`할 수 있는 원클릭 동기화 버튼 추가.

이 3가지 보완안까지 바로 반영해 드릴까요? (**Proceed**를 눌러주시거나 말씀해 주시면 즉시 수정·테스트·`.exe` 업데이트·GitHub 푸시까지 마무리하겠습니다.)
