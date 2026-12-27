# vMix 영상 싱크 불일치 원인 분석 & vMix 4소스 원클릭 연동 기술 보고서

> [!IMPORTANT]
> 현재 코드베이스([ingestor.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/capture/ingestor.py), [worker_engine.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/core/worker_engine.py), [adapters.py](file:///c:/Users/ddosu/antigravity_workspace/first/src/switcher/adapters.py))를 전수 점검한 결과, **영상을 지정했을 때 vMix와 싱크가 어긋나는 결정적 버그 5건**과 **vMix의 4개 영상 소스를 원클릭으로 가져오지 못하는 구조적 공백 2건**을 코드 레벨에서 정확히 확인했습니다.

---

## 1. 영상 싱크가 vMix와 일치하지 않는 5가지 코드 레벨 원인

### 🔴 원인 1 (가장 치명적): 원본 영상 FPS 무시 + 30fps 고정 1프레임 스텝
- **문제 위치**: [worker_engine.py L112](file:///c:/Users/ddosu/antigravity_workspace/first/src/core/worker_engine.py#L112), [ingestor.py L377](file:///c:/Users/ddosu/antigravity_workspace/first/src/capture/ingestor.py#L377)
- **현상**: 워커 스레드는 원본 MP4의 실제 FPS(`CAP_PROP_FPS`)를 확인하지 않고 **무조건 초당 30회 `cap.read()`로 1프레임씩** 읽습니다.
  - **60fps 영상**인 경우: vMix는 정상 속도(1.0x)로 재생하지만, 우리 앱은 **0.5배속(슬로우 모션)**으로 밀려 **10초만 지나도 5초 차이**가 납니다.
  - **24fps / 20fps 영상**인 경우: 우리 앱이 **1.25~1.5배속(빨리감기)**으로 앞서갑니다.
  - 게다가 프레임 분석이 33ms를 초과할 때마다 건너뛰지 않고 계속 뒤로 밀려 **누적 드리프트(Drift)**가 발생합니다.
- **시간축 버그**: [worker_engine.py L116](file:///c:/Users/ddosu/antigravity_workspace/first/src/core/worker_engine.py#L116)에서 `t = (self.ingestor.frame_idx % 1200) / float(FPS)`(`FPS = 20` 하드코딩)로 계산하고 있어, 30fps 실행 시 내부 시계 `t`가 **실제 벽시계보다 1.5배 빠르게** 진행됩니다.

### 🔴 원인 2 (매우 치명적): 매 프레임(초당 30회) vMix `PreviewInput` 동기 HTTP 폭주
- **문제 위치**: [adapters.py L134-L135](file:///c:/Users/ddosu/antigravity_workspace/first/src/switcher/adapters.py#L134-L135)
  ```python
  elif self.connected and not dry_run:
      self._send_func("PreviewInput", input_num=pvw_in)  # Preview 변화 없어도 매 프레임 호출!
  ```
- **현상**: Preview 카메라가 바뀌지 않았는데도 **초당 30번씩** `requests.get("http://127.0.0.1:8088/api/?Function=PreviewInput...")`을 **동기 블로킹 호출**합니다.
- **결과**: 매 프레임 HTTP 왕복 지연(5~20ms)이 누적되어 워커 FPS가 불규칙하게 출렁이고, vMix Web Controller에 과부하를 주며 영상 재생 속도와 컷 타이밍이 심하게 어긋납니다.

### 🔴 원인 3: 4개 영상 파일 개별 지정 시 시작 위치 미정렬 & vMix `position(ms)` 미동기화
- **문제 위치**: [ingestor.py L250-L282](file:///c:/Users/ddosu/antigravity_workspace/first/src/capture/ingestor.py#L250-L282)
- **현상**:
  - `CAM 1`에 MP4를 지정한 뒤 몇 초 후 `CAM 2`에 MP4를 지정하면 두 파일의 재생 프레임이 서로 어긋난 채로 따로 재생됩니다.
  - vMix의 XML API(`/api/`)는 재생 중인 각 영상 Input의 현재 재생 위치(`position="12450"` ms, `state="Running"`)를 실시간으로 제공하지만, 현재 우리 앱은 이 값을 읽어서 맞추는(Slave Sync) 로직이 전혀 없습니다.

### 🟠 원인 4: vMix `Input 1~4` 하드코딩으로 인한 탤리/제어 불일치
- **문제 위치**: [adapters.py L59](file:///c:/Users/ddosu/antigravity_workspace/first/src/switcher/adapters.py#L59), [adapters.py L81-L97](file:///c:/Users/ddosu/antigravity_workspace/first/src/switcher/adapters.py#L81-L97)
- **현상**: `input_map`이 `{1: 1, 2: 2, 3: 3, 4: 4}`로 고정되어 있어, vMix에서 영상 소스가 1~4번 외의 슬롯에 있거나 오디오/자막 Input이 끼어 있으면 잘못된 소스를 전환하거나 탤리 역매핑이 깨집니다.

### 🟡 원인 5: DirectShow 캡처 버퍼 지연 및 이종 소스 간 시간축 불일치
- 라이브 캡처/가상카메라와 MP4 파일을 혼합할 때, DirectShow 드라이버 내부 큐가 2~6프레임(66~200ms) 쌓일 수 있으며 최신 프레임 드레인(Grab-Flush) 로직이 없습니다.

---

## 2. 왜 현재 "원클릭으로 vMix 영상 소스 4개 가져오기"가 안 되는가?

### 현재 구조의 한계
1. **vMix XML `<inputs>` 목록 파싱 부재**: 현재 `VMixHTTPAdapter`는 XML에서 `<active>`와 `<preview>` 숫자 2개만 읽고, vMix에 등록된 영상 소스 목록(`number`, `key`, `title`, `type`, `state`, `position`, `duration`)을 전혀 읽어오지 않습니다.
2. **vMix 전용 멀티뷰 영상 수신 경로 부재**: vMix HTTP API(포트 8088)는 **제어/상태 XML 전용**이며 비디오 픽셀 스트림을 직접 전송하지 않습니다. 현재 우리 앱에는 **ATEM 10분할 크롭 좌표**만 있고, **vMix 2×2 4분할 가상카메라(`vMix Video`) 자동 탐지·크롭**이나 **vMix 프리셋(`.vmix`) 파일 경로 자동 로드** 기능이 없습니다.

---

## 3. 해결 아키텍처: vMix 4소스 원클릭 연동 & 0-프레임 싱크 구현 계획

vMix의 **실시간 라이브 카메라 4대**와 **녹화 MP4 파일 4개** 모두에서 싱크 오차를 없애기 위해 아래 **2가지 원클릭 경로 + 핵심 싱크 엔진 수정**을 제안합니다.

```mermaid
flowchart LR
    subgraph VMIX["vMix (마스터 영상 엔진)"]
        I1["Input A (Cam 1 / Video)"]
        I2["Input B (Cam 2 / Video)"]
        I3["Input C (Cam 3 / Video)"]
        I4["Input D (Cam 4 / Video)"]
        MV["2x2 MultiView 출력 (vMix Video 가상카메라)"]
        API["vMix HTTP XML API (:8088/api/)"]
        I1 & I2 & I3 & I4 --> MV
    end

    API -->|"1. 4개 영상 Input 목록 + position(ms) 자동 읽기"| AI["AI Broadcast Director"]
    MV -->|"2. vMix Video 단일 1080p 스트림 -> 2x2 동시 크롭 (싱크 오차 0ms!)"| AI
    AI -->|"3. 전환/Preview 변경 시에만 1회 HTTP 전송 (폭주 제거)"| API
```

### 구현 항목 (Phase별 정리)

#### ✅ Fix 1: 벽시계(Wall-Clock) + 원본 FPS 동기화 & HTTP 폭주 즉시 제거 (싱크 버그 근절)
1. **원본 FPS + 벽시계 기반 파일 재생기 (`src/capture/ingestor.py`)**:
   - 각 MP4 파일의 실제 `CAP_PROP_FPS`를 읽어 벽시계 경과 시간(`wall_elapsed_sec`)에 정확히 해당하는 프레임으로 동기화 (60fps는 2프레임 스킵으로 1.0x 정상 속도 유지, 24fps는 중복 없이 1.0x 정상 속도 유지 → **누적 드리프트 0**).
   - 4개 파일 슬롯이 공통 `master_clock_sec`를 공유하여 **어느 시점에 파일을 지정해도 4채널이 동일한 타임코드로 정렬**.
   - 하드코딩된 `t = (frame_idx % 1200) / 20.0` 제거 → 실제 단조 시계(Monotonic Wall Clock) 기반으로 `state_machine` / `audio_analyzer` 구동.
2. **vMix `PreviewInput` 변경 시 1회만 전송 (`src/switcher/adapters.py`)**:
   - `_last_sent_preview` 캐시를 두어 Preview가 **실제로 바뀔 때만** HTTP 요청 전송 (초당 30회 블로킹 폭주 완전 제거!).
   - `input_map` 양방향 매핑(Cam 1~4 ↔ vMix Input 번호) 및 역변환(`vmix_input_to_cam`) 지원.

#### ✅ Fix 2: `[⚡ vMix 4소스 원클릭 가져오기]` 기능 구현 (2가지 모드 자동 지원)
1. **vMix XML 전체 Input 목록 자동 조회 (`VMixHTTPAdapter.fetch_inputs()`)**:
   - `http://<host>:8088/api/` XML을 파싱해 모든 Input의 `number`, `key`, `title`, `type` (`Capture`, `Video`, `NDI`, `SRT`, `Camera` 등), `state`, `position`(ms), `duration`(ms)을 가져옵니다.
   - 영상 타입 Input 상위 4개(또는 사용자가 드롭다운으로 고른 4개)를 `CAM 1~4 ↔ vMix Input`에 **자동 매핑**합니다.
2. **경로 A — `vMix 2×2 멀티뷰 (vMix Video 가상카메라)` 원클릭 수신 (라이브 카메라 & MP4 모두 0-프레임 싱크 — 최우선 추천)**:
   - `src/capture/ingestor.py`에 **`VMIX_2X2_ROIS`** (좌상=Cam1, 우상=Cam2, 좌하=Cam3, 우하=Cam4) 크롭 엔진 추가.
   - 원클릭 버튼 클릭 시:
     1) vMix HTTP API로 4개 영상 Input을 감지해 `input_map` 자동 바인딩,
     2) Windows DirectShow 장치 중 **`vMix Video`** (vMix External Output 가상카메라)를 자동 탐색·연결해 4화면을 단일 프레임에서 동시 크롭!
     3) *(보너스)* vMix에 `MultiView` 전용 Input이 있다면 `SetMultiViewOverlay` API로 4개 소스를 2×2로 배치하는 원클릭 도우미 + 3줄 설정 가이드 제공.
   - **장점**: vMix가 4개 소스를 한 프레임에 합성해 보내주므로 **4개 카메라 간 싱크 및 vMix와의 싱크 오차가 0프레임**이며, DirectShow 장치 독점 충돌도 전혀 발생하지 않습니다!
3. **경로 B — vMix `.vmix` 프리셋 파일 불러오기 + vMix `position(ms)` 실시간 슬레이브 싱크 (가상카메라 없이 MP4 파일 직접 연동 시)**:
   - vMix에서 저장한 프리셋(`.vmix` XML)을 열면 그 안에 들어있는 **4개 영상 파일 경로를 원클릭으로 자동 로드**!
   - 재생 중에는 vMix XML의 `position`(ms) 값을 주기적으로 읽어 우리 앱의 재생 위치가 vMix와 `±120ms` 이상 벌어지면 즉시 `CAP_PROP_POS_MSEC`로 자동 재동기화(Slave Lock)합니다.

---

## 4. 검토 및 다음 단계

위 보고서대로 **① 싱크 버그 5건(원본 FPS 벽시계 동기화 + HTTP 폭주 제거) 수정**과 **② `[⚡ vMix 4소스 원클릭 가져오기]` (XML 자동 매핑 + `vMix Video` 2×2 크롭 + `.vmix` 프리셋 로드 & `position(ms)` 실시간 싱크)** 구현을 바로 진행할까요?
*(계획서 상단의 **Proceed**를 누르시거나 "진행해줘"라고 답해주시면 바로 구현 → 테스트 → `.exe` 재빌드 → GitHub 푸시까지 완료해 드리겠습니다.)*
