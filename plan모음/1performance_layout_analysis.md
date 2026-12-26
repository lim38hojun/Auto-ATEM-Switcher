# 🔍 성능 저하 & UI 레이아웃 문제 종합 분석 보고서

> **환경**: Windows / 삼성 노트북 (구형 8년 전) | 영상 재생 모드 (농구 MP4 ×4)

---

## ❶ 문제 1 — 영상 재생이 느린 렉 현상

### 원인 분석 (심각도 순)

#### 🔴 [원인 A] 모든 프레임마다 4개 영상을 동시 디코딩 + CV 처리
[`_tick_frame()`](file:///c:/Users/ddosu/antigravity_workspace/first/src/desktop_app.py#L1479-L1601) 은 `QTimer(33ms)` 마다 다음 작업을 순차적으로 **메인 UI 스레드**에서 실행합니다:

```
[1] ingestor.read_next()  → cv2.VideoCapture.read() × 4개 동시 디코딩
[2] audio.analyze()
[3] scorer.score_all_channels()  → cv2.resize × 4 + Laplacian × 4 + HSV 컨투어 × 4 + GaussianBlur × 4
[4] state_machine.step()
[5] draw_friendly_camera_hud() × 4  → 매 프레임 numpy.copy × 4 + cv2.rectangle × 수십 회
[6] bgr_to_qpixmap() × 6  → cv2.resize × 6 + cv2.cvtColor × 6 (카메라 4개 + PVW + PGM)
[7] render_atem_program_composite()  → MIX/WIPE/DVE 복합 연산
```

모든 연산이 **UI 스레드 블로킹** 방식으로 실행되어, 처리 시간이 33ms를 초과하면 타이머가 밀리고 화면이 버벅입니다.

#### 🔴 [원인 B] 영상 디코딩을 실시간 속도로 제어하는 로직이 없음
[`ingestor.py` L369~375](file:///c:/Users/ddosu/antigravity_workspace/first/src/capture/ingestor.py#L369-L375):

```python
ok, frame = cap.read()  # 매번 즉시 read — VideoCapture 내부 속도에 맡김
```

`cv2.VideoCapture`는 파일 재생 시 **최대한 빠르게** 프레임을 읽습니다. 30fps 영상을 33ms 타이머 안에서 읽으면 타이머 자체가 실제 영상 재생 타임라인과 무관하게 동작하여 **영상이 느리게 재생되거나 과도한 CPU를 소모**합니다.

> [!IMPORTANT]
> `VideoCapture`는 파일 디코딩을 CPU에서 처리합니다. 4개 영상 × 1080p 디코딩을 동시에 하면 구형 노트북 CPU(8년 전)에서는 쉽게 한계를 넘어섭니다.

#### 🟠 [원인 C] `bgr_to_qpixmap()` 에서 매 프레임 풀 해상도 리사이즈 × 6회
[`desktop_app.py` L185-190](file:///c:/Users/ddosu/antigravity_workspace/first/src/desktop_app.py#L185-L190):

```python
def bgr_to_qpixmap(bgr: np.ndarray, width: int, height: int) -> QPixmap:
    resized = cv2.resize(bgr, (width, height), interpolation=cv2.INTER_AREA)  # 매 프레임!
    rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
    ...
```

`INTER_AREA`는 고품질이지만 느립니다. 카메라 4개 + PVW + PGM = **6회/프레임** 풀 리사이즈 + RGB 변환.

#### 🟡 [원인 D] `draw_friendly_camera_hud()` 에서 매 프레임 `frame_bgr.copy()` × 4회
[`desktop_app.py` L330](file:///c:/Users/ddosu/antigravity_workspace/first/src/desktop_app.py#L330):

```python
vis = frame_bgr.copy()  # 매 프레임 4개 카메라 full 해상도 복사
```

640×360 프레임 기준으로 4채널이면 매 프레임 약 **3.5MB numpy 복사**.

#### 🟡 [원인 E] `render_atem_program_composite()` 의 MIX/WIPE/DVE 연산
전환 효과 중 `cv2.addWeighted`, `cv2.resize`, numpy 슬라이싱 등이 매 프레임 실행되며, 구형 CPU에서는 무시할 수 없는 부하입니다.

---

### ✅ 권장 수정 방향

| 수정 사항 | 예상 효과 |
|---|---|
| **[필수] 영상 디코딩 스레드 분리** — `QThread`/`threading.Thread`로 프레임 읽기를 백그라운드화, UI스레드는 표시만 담당 | 렉 원인 A 제거 → 가장 큰 효과 |
| **[필수] 카메라 카드 썸네일 해상도 축소** — `cam_img_labels` 표시 크기(330×168)에 맞게 인제스터에서 이미 작게 리사이즈된 프레임(320×180) 재활용 | bgr_to_qpixmap 부하 60% 감소 |
| **[권장] `INTER_AREA` → `INTER_LINEAR`로 변경** — 소형 썸네일에서 육안 차이 없음, 속도 약 2배 빠름 | CV 처리 부하 감소 |
| **[권장] PVW/PGM 모니터 업데이트를 2프레임에 1회로 제한** — 모니터는 30fps 불필요, 15fps도 충분 | UI 렌더링 부하 50% 감소 |
| **[선택] `hud_frames` 계산을 비활성 카메라는 스킵** — `enabled=False`인 카메라는 HUD 그리기 생략 | 소규모 개선 |
| **[선택] 영상 파일 미리 480p로 다운스케일** — 원본 1080p 대신 640×360 파일 사용 시 디코딩 부하 대폭 감소 | 구형 PC에서 효과 큼 |

---

## ❷ 문제 2 — 맨 오른쪽 UI가 잘리는 레이아웃 문제

### 원인 분석

#### 🔴 [원인 A] 고정 너비(Fixed Width) UI가 창 크기에 반응 안 함

핵심 원인: 창 크기가 콘텐츠 최소 너비보다 작을 때 스크롤이 적용되지 않고 잘립니다.

**수평 레이아웃의 고정 너비 합산:**
```
PVW GroupBox         = stretch=4  (최소 약 500px)
Center Control Frame = fixedWidth=235px  ← 하드코딩
PGM GroupBox         = stretch=4  (최소 약 500px)
────────────────────────────────
합계 최소 요구폭     ≈ 1240px + 여백
```

카메라 4개 카드 행:
```
cam_img_labels[cid].setFixedSize(330, 168)  × 4개 = 1320px + 여백·간격 ≈ 1400px+
```

[`desktop_app.py` L639](file:///c:/Users/ddosu/antigravity_workspace/first/src/desktop_app.py#L639): `self.resize(1520, 950)` 으로 초기 창은 충분히 넓지만, **화면 해상도가 낮거나 창을 줄이면 즉시 잘립니다**.

#### 🔴 [원인 B] `main_scroll`이 수직 스크롤만 가능
[`desktop_app.py` L754-755](file:///c:/Users/ddosu/antigravity_workspace/first/src/desktop_app.py#L754-L755):

```python
self.main_scroll = QScrollArea()
self.main_scroll.setWidgetResizable(True)
```

`setWidgetResizable(True)`는 위젯이 스크롤 영역에 맞게 **자동 리사이즈**되도록 합니다. 가로 방향에서는 위젯이 스크롤 영역보다 작게 압축되어 내부 고정 크기 위젯들이 잘립니다. **수평 스크롤바가 나타나지 않습니다**.

#### 🟠 [원인 C] 카메라 카드 이미지 레이블의 하드코딩 고정 크기

```python
img_lbl.setFixedSize(330, 168)   # 4개 × 330 = 1320px 최소 너비 요구
self.lbl_pvw_screen.setFixedSize(455, 225)  # PVW 고정
self.lbl_pgm_screen.setFixedSize(455, 225)  # PGM 고정
```

이 고정 크기들이 창 너비보다 클 때 잘림 현상이 발생합니다.

#### 🟡 [원인 D] 하단 독(Dock) 섹션의 `stretch` 비율
```python
docks_hbox.addWidget(dock_conn,  stretch=3)
docks_hbox.addWidget(dock_style, stretch=4)
docks_hbox.addWidget(dock_eval,  stretch=4)
```
3+4+4 = 11 비율로 세 섹션이 가로를 나눠 갖습니다. 창이 좁아지면 가장 오른쪽 `dock_eval`(채점 + 알림창)이 먼저 밀려납니다.

---

### ✅ 권장 수정 방향

| 수정 사항 | 효과 |
|---|---|
| **[필수] 수평 스크롤바 활성화** — `QScrollArea`에 `setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)` + `setWidgetResizable(False)` 조합으로 최소 너비 이하에서 수평 스크롤 허용 | 오른쪽 잘림 즉시 해결 |
| **[권장] 카메라 카드 이미지를 `setFixedSize` → `setMinimumSize` + `setSizePolicy`로 변경** — 창이 작을 때 자동 축소 허용 | 반응형 레이아웃 |
| **[권장] 창 최소 크기 지정** — `self.setMinimumSize(1100, 750)` 등으로 UI 최소 너비 보장 | 스크롤 없이도 기본 레이아웃 보존 |
| **[선택] PVW/PGM 모니터 비율 유지 리사이즈** — `QLabel.setScaledContents(True)` + `setMinimumSize` 조합 | 창 크기 변경 시 모니터 비율 유지 |
| **[선택] 하단 독 섹션을 탭(QTabWidget)으로 전환** — 좁은 화면에서 탭으로 접근 | 공간 효율 향상 |

---

## 📊 종합 우선순위 및 수정 계획

```mermaid
flowchart TD
    A["🐛 렉 문제\n(느린 재생 속도)"] --> A1["① 영상 디코딩\n백그라운드 스레드 분리\n★★★★★ 최우선"]
    A --> A2["② 썸네일 리사이즈\nINTER_AREA→INTER_LINEAR\n★★★☆☆"]
    A --> A3["③ 카드 업데이트 주기\n30fps→15fps 썸네일\n★★★☆☆"]

    B["🐛 레이아웃 잘림\n(오른쪽 UI 짤림)"] --> B1["① 수평 스크롤바 활성화\n★★★★★ 최우선"]
    B --> B2["② 창 최소 크기 지정\nsetMinimumSize()\n★★★★☆"]
    B --> B3["③ 이미지 레이블 반응형\nsetMinimumSize() 전환\n★★★☆☆"]
```

> [!NOTE]
> **단기 즉시 적용 (코드 3~5줄 수정)**:
> - 수평 스크롤바 활성화 → 레이아웃 잘림 즉시 해결
> - `INTER_LINEAR` 변경 → 렉 소폭 완화
>
> **중기 작업 (스레드 분리 리팩토링)**:
> - `_tick_frame()` 의 `read_next()` + `score_all_channels()` 를 `QThread`로 분리
> - UI 스레드는 이미 계산된 결과만 받아서 `setPixmap()` 만 호출

---

## 🔧 즉시 적용 가능한 Quick Fix 코드

### Fix 1: 수평 스크롤바 활성화 (레이아웃 잘림 해결)
[`desktop_app.py` L754-755](file:///c:/Users/ddosu/antigravity_workspace/first/src/desktop_app.py#L754-L755):
```python
# 현재
self.main_scroll = QScrollArea()
self.main_scroll.setWidgetResizable(True)

# 변경
self.main_scroll = QScrollArea()
self.main_scroll.setWidgetResizable(True)
self.main_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
self.main_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
self.setMinimumSize(1100, 700)  # 창 최소 크기 보장
```

### Fix 2: 렌더링 인터폴레이션 고속화 (렉 완화)
[`desktop_app.py` L186](file:///c:/Users/ddosu/antigravity_workspace/first/src/desktop_app.py#L185-L190):
```python
# 현재
resized = cv2.resize(bgr, (width, height), interpolation=cv2.INTER_AREA)

# 변경 (소형 썸네일엔 육안 차이 없음)
resized = cv2.resize(bgr, (width, height), interpolation=cv2.INTER_LINEAR)
```

### Fix 3: 타이머 간격 조정 (구형 PC 대응)
[`desktop_app.py` L1194](file:///c:/Users/ddosu/antigravity_workspace/first/src/desktop_app.py#L1194):
```python
# 현재 (30fps 목표)
self.timer.start(33)

# 변경 (구형 PC에서 15fps로 낮춰 렉 감소, 스위칭 판단엔 충분)
self.timer.start(66)  # 또는 50ms (20fps)
```
