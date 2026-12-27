"""
Pro Band Concert Broadcast Cockpit (`src/desktop_app.py`).

ATEM Software Control + vMix Hybrid Zero-Scroll Native PyQt5 Studio UI (Pure-Vision Director):
  - Multithreaded Worker Engine (`DirectorWorkerThread`): zero GUI freezing during capture,
    YuNet ONNX face/subject inference, optical flow motion energy, or ATEM/vMix/OBS network I/O.
  - Pure-Vision Architecture: broadcast audio is handled directly by vMix or ATEM -> vMix
    with zero latency / zero lip-sync drift.
  - High-Visibility Broadcast Cockpit:
      1. Top Master Status & Telemetry Bar (ON AIR/STANDBY, Dry-Run Rehearsal Mode, Switcher
         LED, Latency ms, Clean 16:9 Pop-Out Window).
      2. Dual Broadcast Monitors (PREVIEW Green Tally + PROGRAM Red Tally Clean Feed with
         optional AI HUD toggle) + ATEM Center Transition Column (Interactive Vertical T-Bar,
         CUT / AUTO, MIX/DIP/WIPE/DVE, PiP / DSK / FTB).
      3. 4-Channel vMix/ATEM Multiview Camera Grid with Role Profiles (`WIDE`, `VOCAL`,
         `INSTRUMENT`, `DRUM`, `ROAMING`), 3-Metric Mini Bars (Framing/Motion/Sharpness),
         one-click Pin/Lock (`📌`) & Exclude/Mute (`🚫`), and click-to-Preview / dblclick-to-CUT.
      4. Bottom ATEM M/E Bus Deck (Red Program Row + Green Preview Row + Keyboard Shortcuts)
         paired with a Zero-Scroll 3-Tab Studio Control Dock (`연출/장르`,
         `스위처 ATEM·vMix·OBS`, `로그/벤치마크`).
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")

import cv2
import numpy as np
from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QFont, QImage, QKeySequence, QPixmap
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QProgressBar,
    QPushButton,
    QShortcut,
    QSizePolicy,
    QSlider,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from scripts.download_real_concert_cams import prepare_real_concert_4cam_mp4s
from scripts.generate_synthetic_scene import FPS, generate_synthetic_dataset
from src.atem.controller import ATEMController
from src.capture.device_manager import VideoHardwareDevice, WindowsDeviceManager
from src.capture.ingestor import (
    REAL_CONCERT_DEFAULT_FILES,
    MultiCamIngestor,
    parse_vmix_preset_video_paths,
)
from src.core.worker_engine import DirectorWorkerThread, FramePacket
from src.engine.state_machine import BroadcastStateMachine, RuleEngineConfig
from src.pipeline.audio_analyzer import AudioAnalyzer
from src.pipeline.vision_scorer import (
    CAMERA_ROLE_LABELS_KR,
    CAMERA_ROLES,
    DEFAULT_CAMERA_ROLES,
    ChannelMetrics,
    VisionScorer,
)
from src.server.app import run_full_scene_benchmark
from src.switcher.adapters import UnifiedSwitcherHub
from src.ui.dialogs import (
    ATEMVerificationDialog,
    ConnectionGuideDialog,
    DependencyInstallDialog,
    GLOBAL_SCROLLBAR_CSS,
    ShortcutHelpDialog,
    append_log_preserving_scroll,
    set_text_at_top,
)
from src.ui.program_popout import CleanProgramPopoutWindow
from src.ui.tbar_widget import ATEMTBarWidget
from src.utils.dependency_manager import DependencyManager

# Exact 16:9 broadcast monitor dimensions (zero aspect-ratio distortion)
PVW_W, PVW_H = 384, 216
PGM_W, PGM_H = 384, 216
CAM_UI_W, CAM_UI_H = 320, 180


# =============================================================================
# Frame Conversion & Real-Time ATEM Program Transition Composite Renderer
# =============================================================================


def bgr_to_qpixmap(bgr: np.ndarray, width: int, height: int, keep_aspect: bool = True) -> QPixmap:
    """Converts BGR ndarray to QPixmap, preserving exact aspect ratio (letterbox/pillarbox) by default."""
    if not keep_aspect:
        resized = cv2.resize(bgr, (width, height), interpolation=cv2.INTER_AREA)
    else:
        src_h, src_w = bgr.shape[:2]
        scale = min(width / float(max(1, src_w)), height / float(max(1, src_h)))
        dst_w = max(1, int(round(src_w * scale)))
        dst_h = max(1, int(round(src_h * scale)))
        interp = cv2.INTER_CUBIC if scale > 1.0 else cv2.INTER_AREA
        scaled = cv2.resize(bgr, (dst_w, dst_h), interpolation=interp)
        if dst_w == width and dst_h == height:
            resized = scaled
        else:
            resized = np.zeros((height, width, 3), dtype=np.uint8)
            resized[:] = (14, 16, 22)
            ox = (width - dst_w) // 2
            oy = (height - dst_h) // 2
            resized[oy : oy + dst_h, ox : ox + dst_w] = scaled
    rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
    h, w, ch = rgb.shape
    qimg = QImage(rgb.data, w, h, ch * w, QImage.Format_RGB888)
    return QPixmap.fromImage(qimg)


def make_standby_pixmap(width: int, height: int, title: str, subtitle: str) -> QPixmap:
    """Renders a calm dark broadcast Standby monitor card."""
    canvas = np.zeros((height, width, 3), dtype=np.uint8)
    canvas[:] = (18, 21, 29)
    cv2.rectangle(canvas, (2, 2), (width - 3, height - 3), (44, 51, 66), 2)

    cx, cy = width // 2, int(height * 0.38)
    cv2.circle(canvas, (cx, cy), 18, (38, 45, 60), -1, cv2.LINE_AA)
    cv2.circle(canvas, (cx, cy), 18, (80, 96, 125), 2, cv2.LINE_AA)
    cv2.rectangle(canvas, (cx - 6, cy - 7), (cx - 2, cy + 7), (148, 163, 184), -1)
    cv2.rectangle(canvas, (cx + 2, cy - 7), (cx + 6, cy + 7), (148, 163, 184), -1)

    t_size = cv2.getTextSize(title, cv2.FONT_HERSHEY_SIMPLEX, 0.52, 2)[0]
    cv2.putText(
        canvas,
        title,
        (max(8, (width - t_size[0]) // 2), int(height * 0.66)),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.52,
        (185, 198, 218),
        2,
        cv2.LINE_AA,
    )
    s_size = cv2.getTextSize(subtitle, cv2.FONT_HERSHEY_SIMPLEX, 0.40, 1)[0]
    cv2.putText(
        canvas,
        subtitle,
        (max(8, (width - s_size[0]) // 2), int(height * 0.81)),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.40,
        (110, 124, 148),
        1,
        cv2.LINE_AA,
    )
    return bgr_to_qpixmap(canvas, width, height)


def render_atem_program_composite(
    from_bgr: Optional[np.ndarray],
    to_bgr: np.ndarray,
    style: str,
    progress: float,
    pip_enabled: bool = False,
    pip_bgr: Optional[np.ndarray] = None,
    ftb_alpha: float = 0.0,
    dsk_enabled: bool = False,
) -> np.ndarray:
    """
    Renders real-time ATEM Mini Pro transition effects (`MIX`, `DIP`, `WIPE`, `DVE`),
    Upstream Keyer Picture-in-Picture (`PiP`), Downstream Keyer (`DSK`), and Fade-to-Black (`FTB`).
    """
    h, w = to_bgr.shape[:2]
    alpha = max(0.0, min(1.0, float(progress)))

    if from_bgr is None or alpha >= 0.999 or style == "CUT":
        out = to_bgr.copy()
    else:
        src_a = cv2.resize(from_bgr, (w, h)) if from_bgr.shape[:2] != (h, w) else from_bgr
        src_b = to_bgr
        st = style.upper()

        if st == "MIX":
            out = cv2.addWeighted(src_a, 1.0 - alpha, src_b, alpha, 0.0)
        elif st == "DIP":
            dip_color = np.full_like(src_b, (235, 240, 250))
            if alpha < 0.5:
                local_a = alpha * 2.0
                out = cv2.addWeighted(src_a, 1.0 - local_a, dip_color, local_a, 0.0)
            else:
                local_a = (alpha - 0.5) * 2.0
                out = cv2.addWeighted(dip_color, 1.0 - local_a, src_b, local_a, 0.0)
        elif st == "WIPE":
            out = src_a.copy()
            split_x = max(1, min(w - 1, int(w * alpha)))
            out[:, :split_x] = src_b[:, :split_x]
            cv2.line(out, (split_x, 0), (split_x, h), (96, 165, 250), 3)
        elif st == "DVE":
            out = np.zeros_like(src_b)
            shift_x = max(1, min(w - 1, int(w * alpha)))
            out[:, : w - shift_x] = src_a[:, shift_x:]
            out[:, w - shift_x :] = src_b[:, :shift_x]
            cv2.line(out, (w - shift_x, 0), (w - shift_x, h), (59, 130, 246), 3)
        else:
            out = cv2.addWeighted(src_a, 1.0 - alpha, src_b, alpha, 0.0)

        cv2.rectangle(out, (w - 205, 8), (w - 8, 34), (30, 58, 138), -1)
        cv2.putText(
            out,
            f"ATEM {st} ({int(alpha * 100)}%)",
            (w - 196, 26),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.46,
            (255, 255, 255),
            2,
            cv2.LINE_AA,
        )

    # Upstream Keyer 0 DVE Picture-in-Picture (PiP)
    if pip_enabled and pip_bgr is not None:
        pw, ph = int(w * 0.30), int(h * 0.30)
        px, py = w - pw - 12, h - ph - 12
        pip_small = cv2.resize(pip_bgr, (pw, ph), interpolation=cv2.INTER_AREA)
        out[py : py + ph, px : px + pw] = pip_small
        cv2.rectangle(out, (px, py), (px + pw, py + ph), (96, 165, 250), 2)
        cv2.rectangle(out, (px, py), (px + 70, py + 19), (37, 99, 235), -1)
        cv2.putText(out, "ATEM PiP", (px + 5, py + 14), cv2.FONT_HERSHEY_SIMPLEX, 0.38, (255, 255, 255), 1, cv2.LINE_AA)

    # Downstream Keyer 0 (DSK Band Lower Third / Bug)
    if dsk_enabled:
        overlay = out.copy()
        cv2.rectangle(overlay, (14, h - 54), (270, h - 14), (15, 23, 42), -1)
        cv2.addWeighted(overlay, 0.78, out, 0.22, 0, out)
        cv2.rectangle(out, (14, h - 54), (20, h - 14), (229, 37, 42), -1)
        cv2.putText(out, "LIVE CONCERT", (28, h - 36), cv2.FONT_HERSHEY_SIMPLEX, 0.46, (255, 255, 255), 2, cv2.LINE_AA)
        cv2.putText(out, "ATEM DSK0 ON AIR", (28, h - 20), cv2.FONT_HERSHEY_SIMPLEX, 0.35, (148, 163, 184), 1, cv2.LINE_AA)

    # Fade-to-Black (FTB)
    if ftb_alpha > 0.01:
        black = np.zeros_like(out)
        out = cv2.addWeighted(out, 1.0 - ftb_alpha, black, ftb_alpha, 0.0)
        if ftb_alpha > 0.4:
            cv2.putText(
                out,
                "FADE TO BLACK (FTB ON AIR)",
                (int(w * 0.24), int(h * 0.52)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.56,
                (110, 120, 145),
                2,
                cv2.LINE_AA,
            )

    return out


def draw_friendly_camera_hud(
    frame_bgr: np.ndarray,
    metric: ChannelMetrics,
    is_program: bool,
    is_preview: bool,
    solo_active: bool,
    show_overlay: bool = True,
    is_locked: bool = False,
    is_excluded: bool = False,
) -> np.ndarray:
    vis = frame_bgr.copy()
    h, w = vis.shape[:2]

    if not getattr(metric, "enabled", True) or not getattr(metric, "has_signal", True):
        vis[:] = (18, 21, 28)
        cv2.rectangle(vis, (3, 3), (w - 4, h - 4), (55, 62, 78), 2)
        cv2.putText(
            vis,
            f"CAM {metric.cam_id} - NO SIGNAL / OFF",
            (int(w * 0.24), int(h * 0.52)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.62,
            (130, 140, 160),
            2,
            cv2.LINE_AA,
        )
        return vis

    if show_overlay:
        bx, by, bw, bh = metric.subject_bbox
        box_col = (
            (50, 50, 235)
            if metric.is_blurry
            else (
                (25, 165, 245)
                if getattr(metric, "is_panning", False)
                else ((30, 185, 255) if solo_active else (65, 220, 110))
            )
        )
        if bw > 4 and bh > 4:
            cv2.rectangle(vis, (bx, by), (bx + bw, by + bh), box_col, 2)

        if is_excluded:
            cv2.rectangle(vis, (8, 8), (185, 34), (71, 85, 105), -1)
            cv2.putText(vis, "EXCLUDED (MUTED)", (14, 26), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 1, cv2.LINE_AA)
        elif is_locked:
            cv2.rectangle(vis, (8, 8), (165, 34), (37, 99, 235), -1)
            cv2.putText(vis, "PINNED (LOCKED)", (14, 26), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 1, cv2.LINE_AA)
        elif metric.is_blurry:
            cv2.rectangle(vis, (8, 8), (210, 34), (35, 35, 215), -1)
            cv2.putText(vis, "BLUR / SHAKE (SKIP)", (14, 26), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 2, cv2.LINE_AA)
        elif getattr(metric, "is_panning", False):
            cv2.rectangle(vis, (8, 8), (215, 34), (15, 130, 215), -1)
            cv2.putText(vis, "CAMERA PANNING...", (14, 26), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 2, cv2.LINE_AA)
        elif solo_active:
            cv2.rectangle(vis, (8, 8), (195, 34), (195, 105, 20), -1)
            cv2.putText(vis, "SOLO HIGHLIGHT", (14, 26), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 2, cv2.LINE_AA)

        # Compact bottom role + score bar on multiview card
        role_txt = getattr(metric, "camera_role", "WIDE")
        score_100 = int(round(metric.composite_score * 100))
        cv2.rectangle(vis, (6, h - 28), (185, h - 6), (14, 17, 24), -1)
        cv2.putText(
            vis,
            f"CAM {metric.cam_id} [{role_txt}] {score_100}",
            (12, h - 12),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.44,
            (235, 240, 250),
            1,
            cv2.LINE_AA,
        )

    if is_program:
        cv2.rectangle(vis, (2, 2), (w - 3, h - 3), (42, 37, 229), 6)
    elif is_preview:
        cv2.rectangle(vis, (2, 2), (w - 3, h - 3), (94, 197, 34), 4)

    return vis


class ClickableVideoLabel(QLabel):
    """Clickable video monitor: single click selects Preview, double click triggers direct CUT."""

    clicked = pyqtSignal(int)
    double_clicked = pyqtSignal(int)

    def __init__(self, cam_id: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.cam_id = cam_id
        self.setCursor(Qt.PointingHandCursor)

    def mousePressEvent(self, event) -> None:  # type: ignore
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.cam_id)

    def mouseDoubleClickEvent(self, event) -> None:  # type: ignore
        if event.button() == Qt.LeftButton:
            self.double_clicked.emit(self.cam_id)


# =============================================================================
# Main Zero-Scroll Broadcast Cockpit Window
# =============================================================================


class OBSDirectorWindow(QMainWindow):
    """ATEM Software Control + vMix Hybrid Zero-Scroll Local AI Broadcast Director."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("ATEM · OBS · vMix AI 방송 디렉터 — 프로 밴드공연 자동 카메라 스위처")
        self.resize(1520, 910)
        self.setMinimumSize(1340, 820)
        self.setStyleSheet(
            """
            QMainWindow, QWidget {
                background-color: #12151c;
                color: #e5e9f0;
                font-family: 'Malgun Gothic', 'Segoe UI', sans-serif;
                font-size: 11.5px;
            }
            QGroupBox {
                background-color: #1b1f2a;
                border: 1px solid #2d3344;
                border-radius: 7px;
                margin-top: 8px;
                padding: 8px 8px 6px 8px;
                font-weight: bold;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 10px;
                padding: 1px 8px;
                background-color: #252b39;
                border-radius: 4px;
                color: #dbe4f0;
                font-size: 11px;
            }
            QPushButton {
                background-color: #272d3b;
                border: 1px solid #3c4457;
                border-radius: 5px;
                padding: 4px 9px;
                color: #eceff4;
                font-weight: bold;
                font-size: 11px;
            }
            QPushButton:hover {
                background-color: #353e52;
                border-color: #60a5fa;
            }
            QPushButton:checked {
                background-color: #2563eb;
                border-color: #93c5fd;
                color: #ffffff;
            }
            QComboBox, QLineEdit, QSpinBox {
                background-color: #0f1218;
                border: 1px solid #343b4c;
                border-radius: 4px;
                padding: 3px 6px;
                color: #eceff4;
                font-size: 11px;
            }
            QProgressBar {
                background-color: #0f1218;
                border: 1px solid #2d3344;
                border-radius: 4px;
                text-align: center;
                height: 13px;
                font-size: 10px;
                color: #ffffff;
            }
            QProgressBar::chunk {
                background-color: #3b82f6;
                border-radius: 3px;
            }
            QTabWidget::pane {
                border: 1px solid #2d3344;
                background-color: #1b1f2a;
                border-radius: 6px;
                top: -1px;
            }
            QTabBar::tab {
                background-color: #161922;
                border: 1px solid #2d3344;
                padding: 5px 12px;
                border-top-left-radius: 5px;
                border-top-right-radius: 5px;
                color: #94a3b8;
                font-weight: bold;
            }
            QTabBar::tab:selected {
                background-color: #2563eb;
                color: #ffffff;
                border-color: #60a5fa;
            }
            QTextEdit {
                background-color: #0f1218;
                border: 1px solid #282e3d;
                border-radius: 5px;
                padding: 6px;
                color: #d8dee9;
                font-family: Consolas, 'Malgun Gothic', monospace;
                font-size: 11px;
            }
            """
            + GLOBAL_SCROLLBAR_CSS
        )

        # In frozen standalone .exe mode (lean build without bundled mock MP4s), never generate/download mock videos!
        self.is_frozen: bool = bool(getattr(sys, "frozen", False))
        self.has_bundled_real_mp4s: bool = (not self.is_frozen) and all(
            Path(p).exists() for p in REAL_CONCERT_DEFAULT_FILES.values()
        )
        data_dir = Path("data/synthetic")
        if not self.is_frozen:
            if not (data_dir / "cam1_wide.mp4").exists():
                try:
                    generate_synthetic_dataset(data_dir)
                except Exception:
                    pass
            if not self.has_bundled_real_mp4s:
                try:
                    prepare_real_concert_4cam_mp4s("data/real_concert")
                    self.has_bundled_real_mp4s = all(Path(p).exists() for p in REAL_CONCERT_DEFAULT_FILES.values())
                except Exception:
                    self.has_bundled_real_mp4s = False

        # Core Hardware Discovery & Engine Components (Pure-Vision Mode)
        self.discovered_devices: List[VideoHardwareDevice] = WindowsDeviceManager.discover_all_video_devices(max_probe=8)
        self.active_channels: List[int] = [1, 2, 3, 4]

        initial_mode = "real_concert_mp4" if self.has_bundled_real_mp4s else "black_standby"
        self.ingestor = MultiCamIngestor(
            mode=initial_mode,
            data_dir=data_dir,
            active_channels=self.active_channels,
            allow_synthetic_fallback=(not self.is_frozen),
        )
        self.scorer = VisionScorer(camera_roles=dict(DEFAULT_CAMERA_ROLES))
        self.audio = AudioAnalyzer()
        self.state_machine = BroadcastStateMachine(
            config=RuleEngineConfig(beat_sync_enabled=False, energy_adaptive_tempo=False)
        )
        self.atem = ATEMController()
        self.switcher_hub = UnifiedSwitcherHub(atem=self.atem)
        self.switcher_hub.vmix.use_cam1_master_clock = True

        # Clean 16:9 Program Pop-out Window for vMix / OBS Window Capture
        self.popout_win = CleanProgramPopoutWindow(self)

        # Multithreaded Pipeline Worker (Pure-Vision: audio_ingestor=None)
        self.worker = DirectorWorkerThread(
            ingestor=self.ingestor,
            audio_ingestor=None,
            scorer=self.scorer,
            audio_analyzer=self.audio,
            state_machine=self.state_machine,
            switcher_hub=self.switcher_hub,
            active_channels=self.active_channels,
            target_fps=30.0,
        )
        self.worker.frame_ready.connect(self._on_frame_packet)
        self.worker.log_event.connect(self._append_log)

        # Runtime UI Visual State
        self.system_running: bool = False
        self.show_pgm_hud: bool = False  # Clean Feed by default on Program monitor!
        self.show_mv_hud: bool = True
        self.trans_from_cam: Optional[int] = None
        self.trans_style: str = "CUT"
        self.trans_start_wall: float = 0.0
        self.manual_tbar_alpha: float = 0.0
        self.ftb_visual_alpha: float = 0.0
        self._last_packet: Optional[FramePacket] = None

        self._build_cockpit_ui()
        self._setup_shortcuts()
        self._render_standby_screens()
        self._refresh_pip_button_badge()

    def closeEvent(self, event) -> None:  # type: ignore
        self.worker.stop_worker()
        self.ingestor.close()
        if self.popout_win.isVisible():
            self.popout_win.close()
        super().closeEvent(event)

    # =========================================================================
    # Zero-Scroll 16:9 Broadcast Cockpit Layout
    # =========================================================================

    def _build_cockpit_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(6)

        # ---------------------------------------------------------------------
        # ROW 1: TOP MASTER STATUS & TELEMETRY STRIP
        # ---------------------------------------------------------------------
        top_bar = QFrame()
        top_bar.setFixedHeight(44)
        top_bar.setStyleSheet("QFrame { background-color: #191d27; border: 1px solid #2d3344; border-radius: 7px; }")
        th = QHBoxLayout(top_bar)
        th.setContentsMargins(10, 4, 10, 4)
        th.setSpacing(8)

        self.btn_power = QPushButton("▶ ON AIR 시작")
        self.btn_power.setCheckable(True)
        self.btn_power.setMinimumWidth(138)
        self.btn_power.setFixedHeight(32)
        self.btn_power.setStyleSheet(
            """
            QPushButton { background-color: #16a34a; border: 2px solid #4ade80; color: white; font-size: 12px; }
            QPushButton:hover { background-color: #15803d; }
            QPushButton:checked { background-color: #dc2626; border: 2px solid #f87171; color: white; }
            """
        )
        self.btn_power.clicked.connect(self._on_toggle_master_power)
        th.addWidget(self.btn_power)

        self.btn_dry_run = QPushButton("🛡️ 리허설 Dry-Run")
        self.btn_dry_run.setCheckable(True)
        self.btn_dry_run.setFixedHeight(30)
        self.btn_dry_run.setToolTip("켜두면 실제 ATEM/vMix/OBS로 명령을 보내지 않고 AI 전환 판단만 안전하게 테스트합니다")
        self.btn_dry_run.clicked.connect(self._on_toggle_dry_run)
        th.addWidget(self.btn_dry_run)

        self.lbl_switcher_pill = QLabel("● ATEM (Mock)")
        self.lbl_switcher_pill.setStyleSheet(
            "background-color: #1e293b; border: 1px solid #3b82f6; border-radius: 4px; padding: 3px 8px; color: #93c5fd; font-weight: bold;"
        )
        th.addWidget(self.lbl_switcher_pill)

        self.lbl_master_status = QLabel("⏸ 대기 모드(OFF) — [▶ ON AIR 시작]을 누르면 멀티스레드 순수 비전 AI 스위칭이 가동됩니다.")
        self.lbl_master_status.setStyleSheet("color: #cbd5e1; font-size: 11.5px;")
        self.lbl_master_status.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        th.addWidget(self.lbl_master_status, stretch=1)

        self.btn_popout = QPushButton("📺 vMix Clean 출력창 (P)")
        self.btn_popout.setCheckable(True)
        self.btn_popout.setFixedHeight(28)
        self.btn_popout.setStyleSheet("background-color: #0f766e; border-color: #2dd4bf; color: white;")
        self.btn_popout.setToolTip("테두리·HUD 없는 순수 16:9 HD Clean Program 창을 열어 vMix / OBS Window Capture로 원본 비율 캡처")
        self.btn_popout.clicked.connect(self._on_toggle_clean_popout)
        th.addWidget(self.btn_popout)

        self.btn_pip = QPushButton("📦 모듈")
        self.btn_pip.setFixedHeight(28)
        self.btn_pip.clicked.connect(self._open_pip_installer)
        th.addWidget(self.btn_pip)

        btn_verify = QPushButton("🔬 진단")
        btn_verify.setFixedHeight(28)
        btn_verify.clicked.connect(self._open_verification_wizard)
        th.addWidget(btn_verify)

        btn_guide = QPushButton("❓ 연결 안내")
        btn_guide.setFixedHeight(28)
        btn_guide.setStyleSheet("background-color: #1d4ed8; border-color: #3b82f6; color: white;")
        btn_guide.clicked.connect(lambda: ConnectionGuideDialog(self).exec_())
        th.addWidget(btn_guide)

        btn_keys = QPushButton("⌨️ 단축키")
        btn_keys.setFixedHeight(28)
        btn_keys.clicked.connect(lambda: ShortcutHelpDialog(self).exec_())
        th.addWidget(btn_keys)

        root.addWidget(top_bar)

        # ---------------------------------------------------------------------
        # ROW 2: DUAL STUDIO MONITORS + ATEM T-BAR CENTER + MASTER VU METER
        # ---------------------------------------------------------------------
        studio_row = QHBoxLayout()
        studio_row.setSpacing(8)

        # Left: PREVIEW Monitor (Green Tally)
        pvw_box = QGroupBox("🟢 PREVIEW (다음 대기 화면)")
        pvw_box.setStyleSheet("QGroupBox { border: 2px solid #22c55e; }")
        pvw_v = QVBoxLayout(pvw_box)
        pvw_v.setContentsMargins(6, 10, 6, 6)
        pvw_v.setSpacing(4)
        self.lbl_pvw_screen = QLabel()
        self.lbl_pvw_screen.setFixedSize(PVW_W, PVW_H)
        self.lbl_pvw_screen.setAlignment(Qt.AlignCenter)
        self.lbl_pvw_screen.setStyleSheet("background-color: #0e1016; border-radius: 5px;")
        pvw_v.addWidget(self.lbl_pvw_screen, alignment=Qt.AlignCenter)

        pvw_info = QHBoxLayout()
        self.lbl_pvw_desc = QLabel("대기 중 — 다음 추천 카메라 표시")
        self.lbl_pvw_desc.setStyleSheet("color: #4ade80; font-weight: bold;")
        pvw_info.addWidget(self.lbl_pvw_desc, stretch=1)

        self.btn_mv_hud = QPushButton("👁️ 멀티뷰 HUD")
        self.btn_mv_hud.setCheckable(True)
        self.btn_mv_hud.setChecked(True)
        self.btn_mv_hud.setFixedHeight(22)
        self.btn_mv_hud.clicked.connect(lambda: setattr(self, "show_mv_hud", self.btn_mv_hud.isChecked()))
        pvw_info.addWidget(self.btn_mv_hud)
        pvw_v.addLayout(pvw_info)
        studio_row.addWidget(pvw_box, stretch=4)

        # Center: ATEM Transition & Keyer Control Column (Vertical T-Bar + CUT/AUTO)
        center = QFrame()
        center.setFixedWidth(295)
        center.setStyleSheet("QFrame { background-color: #1b1f2a; border: 1px solid #2d3344; border-radius: 7px; }")
        cv = QVBoxLayout(center)
        cv.setContentsMargins(8, 8, 8, 6)
        cv.setSpacing(5)

        ai_row = QHBoxLayout()
        ai_row.setSpacing(4)
        self.btn_ai_toggle = QPushButton("🤖 AI 자동 [ON]")
        self.btn_ai_toggle.setCheckable(True)
        self.btn_ai_toggle.setChecked(True)
        self.btn_ai_toggle.setFixedHeight(30)
        self.btn_ai_toggle.setStyleSheet(
            """
            QPushButton { background-color: #1d4ed8; border: 1px solid #60a5fa; color: white; }
            QPushButton:!checked { background-color: #334155; border: 1px solid #64748b; color: #cbd5e1; }
            """
        )
        self.btn_ai_toggle.clicked.connect(self._on_toggle_ai_director)
        ai_row.addWidget(self.btn_ai_toggle, stretch=2)

        self.btn_pd_prio = QPushButton("🛡️ PD우선")
        self.btn_pd_prio.setCheckable(True)
        self.btn_pd_prio.setChecked(True)
        self.btn_pd_prio.setFixedHeight(30)
        self.btn_pd_prio.setToolTip("PD가 수동 전환 시 4초간 AI가 덮어쓰지 않도록 보호합니다")
        self.btn_pd_prio.clicked.connect(self._on_toggle_pd_priority)
        ai_row.addWidget(self.btn_pd_prio, stretch=1)
        cv.addLayout(ai_row)

        # Middle section: T-Bar on left, CUT / AUTO / Style on right
        tbar_row = QHBoxLayout()
        tbar_row.setSpacing(8)
        self.tbar = ATEMTBarWidget()
        self.tbar.position_changed.connect(self._on_tbar_dragged)
        self.tbar.transition_completed.connect(lambda: self._manual_cut(self.state_machine.preview_cam, force_style="AUTO"))
        tbar_row.addWidget(self.tbar)

        btn_col = QVBoxLayout()
        btn_col.setSpacing(5)

        cut_auto = QHBoxLayout()
        cut_auto.setSpacing(5)
        btn_cut = QPushButton("⚡ CUT\n(Space)")
        btn_cut.setFixedHeight(44)
        btn_cut.setStyleSheet("QPushButton { background-color: #b91c1c; border: 2px solid #f87171; color: white; font-size: 11.5px; } QPushButton:hover { background-color: #dc2626; }")
        btn_cut.clicked.connect(lambda: self._manual_cut(self.state_machine.preview_cam, force_style="CUT"))
        cut_auto.addWidget(btn_cut)

        btn_auto = QPushButton("🌊 AUTO\n(Enter)")
        btn_auto.setFixedHeight(44)
        btn_auto.setStyleSheet("QPushButton { background-color: #0369a1; border: 2px solid #38bdf8; color: white; font-size: 11.5px; } QPushButton:hover { background-color: #0284c7; }")
        btn_auto.clicked.connect(lambda: self._manual_cut(self.state_machine.preview_cam, force_style="AUTO"))
        cut_auto.addWidget(btn_auto)
        btn_col.addLayout(cut_auto)

        self.cmb_trans_style = QComboBox()
        self.cmb_trans_style.addItem("🤖 AI 자동 (긴급/박자=CUT · 일반=MIX)", "AI_AUTO")
        self.cmb_trans_style.addItem("🌊 디졸브 MIX", "MIX")
        self.cmb_trans_style.addItem("✨ 플래시 DIP", "DIP")
        self.cmb_trans_style.addItem("🚪 와이프 WIPE", "WIPE")
        self.cmb_trans_style.addItem("📐 3D 슬라이드 DVE", "DVE")
        self.cmb_trans_style.addItem("⚡ 즉각 컷 CUT", "CUT")
        self.cmb_trans_style.currentIndexChanged.connect(self._on_atem_transition_settings_changed)
        btn_col.addWidget(self.cmb_trans_style)

        rate_h = QHBoxLayout()
        self.lbl_trans_rate = QLabel("속도 0.7s")
        self.lbl_trans_rate.setFixedWidth(58)
        self.lbl_trans_rate.setStyleSheet("color: #4ade80; font-size: 10.5px;")
        rate_h.addWidget(self.lbl_trans_rate)
        self.slider_trans_rate = QSlider(Qt.Horizontal)
        self.slider_trans_rate.setRange(2, 20)
        self.slider_trans_rate.setValue(7)
        self.slider_trans_rate.valueChanged.connect(self._on_atem_transition_settings_changed)
        rate_h.addWidget(self.slider_trans_rate)
        btn_col.addLayout(rate_h)

        # Hardware Keyers: PiP / DSK / FTB
        hw_row = QHBoxLayout()
        hw_row.setSpacing(4)
        self.btn_atem_pip = QPushButton("🖼️ PiP")
        self.btn_atem_pip.setCheckable(True)
        self.btn_atem_pip.clicked.connect(self._on_toggle_atem_pip)
        hw_row.addWidget(self.btn_atem_pip)

        self.btn_atem_dsk = QPushButton("🏷️ DSK")
        self.btn_atem_dsk.setCheckable(True)
        self.btn_atem_dsk.setToolTip("Downstream Keyer 0: 방송 하단 밴드 로고/타이틀 자막 ON/OFF")
        self.btn_atem_dsk.clicked.connect(self._on_toggle_atem_dsk)
        hw_row.addWidget(self.btn_atem_dsk)

        self.btn_atem_ftb = QPushButton("🌑 FTB")
        self.btn_atem_ftb.setCheckable(True)
        self.btn_atem_ftb.setToolTip("Fade-to-Black (단축키 F): 방송 화면 부드러운 암전")
        self.btn_atem_ftb.clicked.connect(self._on_toggle_atem_ftb)
        hw_row.addWidget(self.btn_atem_ftb)
        btn_col.addLayout(hw_row)

        tbar_row.addLayout(btn_col, stretch=1)
        cv.addLayout(tbar_row)

        self.lbl_hold_friendly = QLabel("⏱️ 유지 타이머 (대기)")
        self.lbl_hold_friendly.setAlignment(Qt.AlignCenter)
        self.lbl_hold_friendly.setStyleSheet("color: #93c5fd; font-size: 10.5px;")
        cv.addWidget(self.lbl_hold_friendly)

        self.bar_hold = QProgressBar()
        self.bar_hold.setRange(0, 100)
        self.bar_hold.setValue(0)
        cv.addWidget(self.bar_hold)

        studio_row.addWidget(center)

        # Right: PROGRAM Monitor (Red ON AIR Tally, Clean Feed Default) + Stereo Master VU Meter
        pgm_box = QGroupBox("🔴 PROGRAM (ON AIR 방송 송출 화면 — Clean Feed 기본)")
        pgm_box.setStyleSheet("QGroupBox { border: 2px solid #e5252a; }")
        pgm_v = QVBoxLayout(pgm_box)
        pgm_v.setContentsMargins(6, 10, 6, 6)
        pgm_v.setSpacing(4)

        self.lbl_pgm_screen = QLabel()
        self.lbl_pgm_screen.setFixedSize(PGM_W, PGM_H)
        self.lbl_pgm_screen.setAlignment(Qt.AlignCenter)
        self.lbl_pgm_screen.setStyleSheet("background-color: #0e1016; border-radius: 5px;")
        pgm_v.addWidget(self.lbl_pgm_screen, alignment=Qt.AlignCenter)

        pgm_info = QHBoxLayout()
        self.lbl_pgm_desc = QLabel("대기 중 — ON AIR 시작 시 Clean Feed 표시")
        self.lbl_pgm_desc.setStyleSheet("color: #f87171; font-weight: bold;")
        pgm_info.addWidget(self.lbl_pgm_desc, stretch=1)

        self.btn_pgm_hud = QPushButton("👁️ AI HUD (H)")
        self.btn_pgm_hud.setCheckable(True)
        self.btn_pgm_hud.setChecked(False)
        self.btn_pgm_hud.setFixedHeight(22)
        self.btn_pgm_hud.setToolTip("Program 모니터에 AI 바운딩 박스 오버레이 표시 토글 (기본: Clean Feed)")
        self.btn_pgm_hud.clicked.connect(lambda: setattr(self, "show_pgm_hud", self.btn_pgm_hud.isChecked()))
        pgm_info.addWidget(self.btn_pgm_hud)
        pgm_v.addLayout(pgm_info)

        studio_row.addWidget(pgm_box, stretch=4)
        root.addLayout(studio_row)

        # ---------------------------------------------------------------------
        # ROW 3: 4-CHANNEL vMix/ATEM MULTIVIEW GRID WITH ROLES & PIN/EXCLUDE
        # ---------------------------------------------------------------------
        cams_row = QHBoxLayout()
        cams_row.setSpacing(8)

        self.cam_cards: Dict[int, QGroupBox] = {}
        self.cam_role_combos: Dict[int, QComboBox] = {}
        self.cam_source_combos: Dict[int, QComboBox] = {}
        self.cam_img_labels: Dict[int, ClickableVideoLabel] = {}
        self.cam_badge_labels: Dict[int, QLabel] = {}
        self.cam_mini_bars: Dict[int, tuple[QProgressBar, QProgressBar, QProgressBar]] = {}
        self.cam_lock_btns: Dict[int, QPushButton] = {}
        self.cam_mute_btns: Dict[int, QPushButton] = {}

        for cid in range(1, 5):
            card = QGroupBox(f"CAM {cid}")
            cvb = QVBoxLayout(card)
            cvb.setContentsMargins(6, 10, 6, 5)
            cvb.setSpacing(4)

            # Role selector + Status badge
            hdr = QHBoxLayout()
            hdr.setSpacing(4)
            cmb_role = QComboBox()
            for r_code in CAMERA_ROLES:
                cmb_role.addItem(CAMERA_ROLE_LABELS_KR[r_code], r_code)
            default_role = DEFAULT_CAMERA_ROLES[cid]
            cmb_role.setCurrentIndex(CAMERA_ROLES.index(default_role))
            cmb_role.currentIndexChanged.connect(lambda _, c=cid: self._on_cam_role_changed(c))
            self.cam_role_combos[cid] = cmb_role
            hdr.addWidget(cmb_role, stretch=1)

            lbl_badge = QLabel("⏸ 대기")
            lbl_badge.setStyleSheet("color: #94a3b8; font-weight: bold; font-size: 10.5px;")
            self.cam_badge_labels[cid] = lbl_badge
            hdr.addWidget(lbl_badge)
            cvb.addLayout(hdr)

            # Clickable Multiview video surface (exact 16:9)
            img_lbl = ClickableVideoLabel(cid)
            img_lbl.setFixedSize(CAM_UI_W, CAM_UI_H)
            img_lbl.setAlignment(Qt.AlignCenter)
            img_lbl.setStyleSheet("background-color: #0e1016; border-radius: 5px;")
            img_lbl.clicked.connect(self._on_select_preview_cam)
            img_lbl.double_clicked.connect(lambda c: self._manual_cut(c, force_style="CUT"))
            cvb.addWidget(img_lbl, alignment=Qt.AlignCenter)

            # Compact 3-Metric Mini Bar Strip (Framing / Motion / Sharpness)
            bars_h = QHBoxLayout()
            bars_h.setSpacing(4)
            mb_list = []
            for lbl_txt, col in (("구도", "#4ade80"), ("모션", "#38bdf8"), ("선명", "#a78bfa")):
                pb = QProgressBar()
                pb.setRange(0, 100)
                pb.setValue(0)
                pb.setFixedHeight(11)
                pb.setFormat(f"{lbl_txt} %p%")
                pb.setStyleSheet(
                    f"QProgressBar {{ font-size: 8.5px; height: 11px; background: #0f1218; border: 1px solid #262c3a; }}"
                    f"QProgressBar::chunk {{ background-color: {col}; }}"
                )
                bars_h.addWidget(pb)
                mb_list.append(pb)
            self.cam_mini_bars[cid] = (mb_list[0], mb_list[1], mb_list[2])
            cvb.addLayout(bars_h)

            # Source selector + MP4 picker + Pin/Lock + Exclude/Mute
            ctrl = QHBoxLayout()
            ctrl.setSpacing(3)
            cmb_src = QComboBox()
            self._populate_slot_combo(cmb_src, cid)
            cmb_src.currentIndexChanged.connect(lambda _, c=cid: self._on_slot_source_combo_changed(c))
            self.cam_source_combos[cid] = cmb_src
            ctrl.addWidget(cmb_src, stretch=1)

            btn_file = QPushButton("📂")
            btn_file.setFixedWidth(28)
            btn_file.setToolTip(f"{cid}번 카메라에 MP4 동영상 지정")
            btn_file.clicked.connect(lambda _, c=cid: self._pick_custom_mp4_for_slot(c))
            ctrl.addWidget(btn_file)

            btn_lock = QPushButton("📌")
            btn_lock.setCheckable(True)
            btn_lock.setFixedWidth(28)
            btn_lock.setToolTip(f"{cid}번 카메라 고정(Pin Lock): 해제 전까지 이 화면 유지")
            btn_lock.clicked.connect(lambda _, c=cid: self._on_toggle_cam_lock(c))
            self.cam_lock_btns[cid] = btn_lock
            ctrl.addWidget(btn_lock)

            btn_mute = QPushButton("🚫")
            btn_mute.setCheckable(True)
            btn_mute.setFixedWidth(28)
            btn_mute.setToolTip(f"{cid}번 카메라 임시 제외(Mute): 카메라맨 이동/교체 시 AI 후보에서 제외")
            btn_mute.clicked.connect(lambda _, c=cid: self._on_toggle_cam_exclude(c))
            self.cam_mute_btns[cid] = btn_mute
            ctrl.addWidget(btn_mute)
            cvb.addLayout(ctrl)

            self.cam_cards[cid] = card
            self.cam_img_labels[cid] = img_lbl
            cams_row.addWidget(card)

        root.addLayout(cams_row)

        # ---------------------------------------------------------------------
        # ROW 4: ATEM HARDWARE M/E BUS DECK (LEFT) + ZERO-SCROLL 4-TAB DOCK (RIGHT)
        # ---------------------------------------------------------------------
        bottom_row = QHBoxLayout()
        bottom_row.setSpacing(8)

        # Left: ATEM Style M/E Control Deck (Program Red Bus / Preview Green Bus)
        me_box = QGroupBox("🎛️ ATEM M/E 스위처 데크 (단축키 연동)")
        me_box.setFixedWidth(455)
        me_v = QVBoxLayout(me_box)
        me_v.setContentsMargins(8, 10, 8, 6)
        me_v.setSpacing(6)

        self.pgm_bus_btns: Dict[int, QPushButton] = {}
        self.pvw_bus_btns: Dict[int, QPushButton] = {}

        pgm_row = QHBoxLayout()
        pgm_row.setSpacing(5)
        lbl_pg = QLabel("PGM\n(방송)")
        lbl_pg.setFixedWidth(44)
        lbl_pg.setStyleSheet("color: #f87171; font-weight: bold; font-size: 10.5px;")
        pgm_row.addWidget(lbl_pg)
        for cid in range(1, 5):
            b = QPushButton(f"CAM {cid}\nCtrl+{cid}")
            b.setCheckable(True)
            b.setFixedHeight(42)
            b.setStyleSheet(
                """
                QPushButton { background-color: #242936; border: 1px solid #3f4759; color: #cbd5e1; }
                QPushButton:checked { background-color: #dc2626; border: 2px solid #fca5a5; color: #ffffff; }
                """
            )
            b.clicked.connect(lambda _, c=cid: self._manual_cut(c, force_style="CUT"))
            self.pgm_bus_btns[cid] = b
            pgm_row.addWidget(b)
        me_v.addLayout(pgm_row)

        pvw_row = QHBoxLayout()
        pvw_row.setSpacing(5)
        lbl_pv = QLabel("PVW\n(대기)")
        lbl_pv.setFixedWidth(44)
        lbl_pv.setStyleSheet("color: #4ade80; font-weight: bold; font-size: 10.5px;")
        pvw_row.addWidget(lbl_pv)
        for cid in range(1, 5):
            b = QPushButton(f"CAM {cid}\nKey {cid}")
            b.setCheckable(True)
            b.setFixedHeight(42)
            b.setStyleSheet(
                """
                QPushButton { background-color: #242936; border: 1px solid #3f4759; color: #cbd5e1; }
                QPushButton:checked { background-color: #16a34a; border: 2px solid #86efac; color: #ffffff; }
                """
            )
            b.clicked.connect(lambda _, c=cid: self._on_select_preview_cam(c))
            self.pvw_bus_btns[cid] = b
            pvw_row.addWidget(b)
        me_v.addLayout(pvw_row)

        cam_cnt_row = QHBoxLayout()
        cam_cnt_row.setSpacing(5)
        cam_cnt_row.addWidget(QLabel("연결 대수:"))
        self.btn_p2 = QPushButton("2대 (1·2)")
        self.btn_p3 = QPushButton("3대 (1~3)")
        self.btn_p4 = QPushButton("4대 (1~4)")
        for b in (self.btn_p2, self.btn_p3, self.btn_p4):
            b.setCheckable(True)
            b.setFixedHeight(26)
        self.btn_p4.setChecked(True)
        self.btn_p2.clicked.connect(lambda: self._apply_cam_count_preset([1, 2], self.btn_p2))
        self.btn_p3.clicked.connect(lambda: self._apply_cam_count_preset([1, 2, 3], self.btn_p3))
        self.btn_p4.clicked.connect(lambda: self._apply_cam_count_preset([1, 2, 3, 4], self.btn_p4))
        cam_cnt_row.addWidget(self.btn_p2)
        cam_cnt_row.addWidget(self.btn_p3)
        cam_cnt_row.addWidget(self.btn_p4)
        me_v.addLayout(cam_cnt_row)

        hint_lbl = QLabel("⌨️ 1~4:Preview | Ctrl+1~4:Cut | Space:CUT | Enter:AUTO | A:AI | L:Lock")
        hint_lbl.setStyleSheet("color: #64748b; font-size: 10px;")
        me_v.addWidget(hint_lbl)

        bottom_row.addWidget(me_box)

        # Right: Zero-Scroll 3-Tab Studio Control Dock (Pure-Vision)
        self.tabs = QTabWidget()
        self.tabs.setFixedHeight(178)

        # ---- TAB 1: 연출 / 장르 프리셋 & 템포 ----
        tab_dir = QWidget()
        td_v = QVBoxLayout(tab_dir)
        td_v.setContentsMargins(10, 8, 10, 6)
        td_v.setSpacing(6)

        genre_row = QHBoxLayout()
        genre_row.setSpacing(6)
        btn_g_ballad = QPushButton("🎹 발라드/어쿠스틱 (3.8~9.5s MIX)")
        btn_g_rock = QPushButton("🎸 록/밴드 라이브 (2.4~7.0s 표준)")
        btn_g_fest = QPushButton("⚡ 페스티벌/빠른 전환 (1.6~4.6s CUT)")
        btn_g_ballad.clicked.connect(lambda: self._apply_genre_preset("BALLAD"))
        btn_g_rock.clicked.connect(lambda: self._apply_genre_preset("ROCK_BAND"))
        btn_g_fest.clicked.connect(lambda: self._apply_genre_preset("FESTIVAL"))
        genre_row.addWidget(btn_g_ballad)
        genre_row.addWidget(btn_g_rock)
        genre_row.addWidget(btn_g_fest)
        td_v.addLayout(genre_row)

        sliders_grid = QGridLayout()
        sliders_grid.setSpacing(6)
        self.lbl_min_sec = QLabel("⏱️ 최소 유지: 2.5초")
        self.lbl_min_sec.setStyleSheet("color: #93c5fd; font-weight: bold;")
        self.slider_min_hold = QSlider(Qt.Horizontal)
        self.slider_min_hold.setRange(5, 100)
        self.slider_min_hold.setValue(25)
        self.slider_min_hold.valueChanged.connect(self._on_hold_sliders_changed)

        self.lbl_max_sec = QLabel("🔄 최대 순환: 7.5초")
        self.lbl_max_sec.setStyleSheet("color: #60a5fa; font-weight: bold;")
        self.slider_max_hold = QSlider(Qt.Horizontal)
        self.slider_max_hold.setRange(20, 200)
        self.slider_max_hold.setValue(75)
        self.slider_max_hold.valueChanged.connect(self._on_hold_sliders_changed)

        sliders_grid.addWidget(self.lbl_min_sec, 0, 0)
        sliders_grid.addWidget(self.slider_min_hold, 0, 1)
        sliders_grid.addWidget(self.lbl_max_sec, 0, 2)
        sliders_grid.addWidget(self.slider_max_hold, 0, 3)
        td_v.addLayout(sliders_grid)

        opt_row = QHBoxLayout()
        lbl_pv_info = QLabel("🎯 순수 비전 AI 분석 (구도·모션·블러/패닝 회피)  |  🎙️ 방송 오디오는 vMix · ATEM에서 직접 관리")
        lbl_pv_info.setStyleSheet("color: #94a3b8; font-size: 10.5px;")
        opt_row.addWidget(lbl_pv_info)

        opt_row.addStretch()
        btn_sync_zero = QPushButton("🔄 4영상 싱크 정렬")
        btn_sync_zero.setToolTip("지정한 MP4 영상 4개의 재생 위치와 시계를 0초 기준으로 즉시 동기화합니다")
        btn_sync_zero.clicked.connect(self._sync_all_video_files_now)
        opt_row.addWidget(btn_sync_zero)

        btn_real_mp4 = QPushButton("🎸 실제 공연 1분 MP4 일괄 배치")
        btn_real_mp4.clicked.connect(self._load_real_concert_mp4_preset)
        opt_row.addWidget(btn_real_mp4)

        btn_atem_mv = QPushButton("🖥️ ATEM 멀티뷰 크롭 모드")
        btn_atem_mv.clicked.connect(self._load_atem_multiview_preset)
        opt_row.addWidget(btn_atem_mv)
        td_v.addLayout(opt_row)
        self.tabs.addTab(tab_dir, "🎛️ 연출 · 장르 템포")

        # ---- TAB 2: 스위처 플랫폼 (ATEM / vMix / OBS) + vMix 4소스 원클릭 가져오기 ----
        tab_sw = QWidget()
        ts_g = QGridLayout(tab_sw)
        ts_g.setContentsMargins(8, 6, 8, 5)
        ts_g.setSpacing(5)

        ts_g.addWidget(QLabel("활성 플랫폼:"), 0, 0)
        self.cmb_platform = QComboBox()
        self.cmb_platform.addItem("🎛️ ATEM Mini Pro (UDP)", "ATEM")
        self.cmb_platform.addItem("📺 vMix 직접 스위칭 (HTTP/XML)", "VMIX")
        self.cmb_platform.addItem("🎥 OBS Studio (WebSocket v5)", "OBS")
        self.cmb_platform.addItem("🔗 ATEM + OBS 동시 미러링", "ATEM_OBS")
        self.cmb_platform.currentIndexChanged.connect(self._on_platform_changed)
        ts_g.addWidget(self.cmb_platform, 0, 1, 1, 2)

        btn_vmix_oneclick = QPushButton("⚡ vMix 4소스 원클릭 가져오기")
        btn_vmix_oneclick.setStyleSheet("background-color: #0284c7; border-color: #38bdf8; color: white;")
        btn_vmix_oneclick.setToolTip(
            "vMix XML에서 영상 소스 4개를 자동 매핑하고, vMix Video(2x2 가상카메라)가 켜져 있으면 즉시 4분할 동기화 수신합니다"
        )
        btn_vmix_oneclick.clicked.connect(self._oneclick_import_vmix_4sources)
        ts_g.addWidget(btn_vmix_oneclick, 0, 3, 1, 2)

        btn_vmix_preset = QPushButton("📂 .vmix 프리셋 4영상")
        btn_vmix_preset.setToolTip("vMix에서 저장한 .vmix 프리셋 파일을 열어 4개 영상 경로를 한 번에 불러오고 vMix 시계와 싱크합니다")
        btn_vmix_preset.clicked.connect(self._load_vmix_preset_4videos)
        ts_g.addWidget(btn_vmix_preset, 0, 5)

        ts_g.addWidget(QLabel("ATEM IP:"), 1, 0)
        self.txt_ip = QLineEdit("192.168.10.240")
        ts_g.addWidget(self.txt_ip, 1, 1)
        btn_atem_conn = QPushButton("ATEM 연결")
        btn_atem_conn.clicked.connect(self._connect_atem_switcher)
        ts_g.addWidget(btn_atem_conn, 1, 2)

        ts_g.addWidget(QLabel("vMix:"), 1, 3)
        self.txt_vmix = QLineEdit("127.0.0.1:8088")
        ts_g.addWidget(self.txt_vmix, 1, 4)
        self.btn_vmix_conn = QPushButton("vMix 연결")
        self.btn_vmix_conn.clicked.connect(self._connect_vmix)
        ts_g.addWidget(self.btn_vmix_conn, 1, 5)

        ts_g.addWidget(QLabel("OBS:"), 2, 0)
        self.txt_obs = QLineEdit("127.0.0.1:4455")
        ts_g.addWidget(self.txt_obs, 2, 1)
        self.txt_obs_pw = QLineEdit("")
        self.txt_obs_pw.setPlaceholderText("OBS 암호")
        self.txt_obs_pw.setEchoMode(QLineEdit.Password)
        ts_g.addWidget(self.txt_obs_pw, 2, 2)
        self.btn_obs_conn = QPushButton("OBS 연결")
        self.btn_obs_conn.clicked.connect(self._connect_obs)
        ts_g.addWidget(self.btn_obs_conn, 2, 3)

        # Live ATEM HDMI Multiview Capture Device Selector + Hot-Plug Refresh Button
        cap_row = QHBoxLayout()
        cap_row.setContentsMargins(0, 0, 0, 0)
        cap_row.setSpacing(3)
        self.cmb_atem_capture = QComboBox()
        self._populate_atem_capture_combo()
        self.cmb_atem_capture.setToolTip("ATEM HDMI OUT(10분할 멀티뷰)에 연결된 USB 캡처보드를 선택하세요")
        cap_row.addWidget(self.cmb_atem_capture, stretch=1)
        btn_refresh_devs = QPushButton("🔄")
        btn_refresh_devs.setFixedWidth(28)
        btn_refresh_devs.setToolTip("연결된 HDMI 캡처보드 / 카메라 장치 목록을 다시 스캔합니다")
        btn_refresh_devs.clicked.connect(self._refresh_video_devices)
        cap_row.addWidget(btn_refresh_devs)
        ts_g.addLayout(cap_row, 2, 4)

        btn_atem_live_mv = QPushButton("🖥️ ATEM 캡처 적용")
        btn_atem_live_mv.setStyleSheet("background-color: #1e40af; border-color: #60a5fa; color: white;")
        btn_atem_live_mv.clicked.connect(self._load_atem_multiview_preset)
        ts_g.addWidget(btn_atem_live_mv, 2, 5)

        # Row 3: Live CAM 1~4 <-> vMix Input Mapping + One-Click vMix 4-Video Play/Pause/Restart
        vm_map_row = QHBoxLayout()
        vm_map_row.setSpacing(4)
        vm_map_row.addWidget(QLabel("vMix 매핑:"))
        self.vmix_map_combos: Dict[int, QComboBox] = {}
        for cid in range(1, 5):
            cmb_vm = QComboBox()
            cmb_vm.addItem(f"C{cid}→In {cid}", cid)
            cmb_vm.currentIndexChanged.connect(lambda _, c=cid: self._on_vmix_input_map_changed(c))
            self.vmix_map_combos[cid] = cmb_vm
            vm_map_row.addWidget(cmb_vm, stretch=1)

        self.chk_vmix_master_clk = QCheckBox("🔗 1번시계통합")
        self.chk_vmix_master_clk.setChecked(True)
        self.chk_vmix_master_clk.setToolTip(
            "켜두면 vMix에서 1번 영상의 재생 시점을 드래그할 때 4개 카메라 모두 1번 시계에 맞춰 동시 이동합니다"
        )
        self.chk_vmix_master_clk.stateChanged.connect(self._on_toggle_vmix_master_clock)
        vm_map_row.addWidget(self.chk_vmix_master_clk)

        btn_vm_play = QPushButton("▶ 4재생")
        btn_vm_play.setFixedWidth(56)
        btn_vm_play.setStyleSheet("background-color: #15803d; border-color: #4ade80; color: white;")
        btn_vm_play.setToolTip("vMix에 매핑된 4개 영상을 한 번에 동시 Play 합니다")
        btn_vm_play.clicked.connect(lambda: self._vmix_transport_all("play"))
        vm_map_row.addWidget(btn_vm_play)

        btn_vm_restart = QPushButton("⏮ 0초시작")
        btn_vm_restart.setFixedWidth(68)
        btn_vm_restart.setToolTip("vMix에 매핑된 4개 영상을 0초부터 동시에 처음부터 재생(Restart+Play)합니다")
        btn_vm_restart.clicked.connect(lambda: self._vmix_transport_all("restart"))
        vm_map_row.addWidget(btn_vm_restart)

        btn_vm_pause = QPushButton("⏸ 정지")
        btn_vm_pause.setFixedWidth(52)
        btn_vm_pause.setToolTip("vMix에 매핑된 4개 영상을 동시 일시정지합니다 (AI 자동전환도 함께 대기)")
        btn_vm_pause.clicked.connect(lambda: self._vmix_transport_all("pause"))
        vm_map_row.addWidget(btn_vm_pause)

        ts_g.addLayout(vm_map_row, 3, 0, 1, 6)

        self.tabs.addTab(tab_sw, "🔌 스위처 (ATEM · vMix · OBS)")

        # ---- TAB 4: 방송 이벤트 로그 & 벤치마크 채점 ----
        tab_log = QWidget()
        tl_v = QVBoxLayout(tab_log)
        tl_v.setContentsMargins(8, 6, 8, 6)
        tl_v.setSpacing(4)

        log_hdr = QHBoxLayout()
        btn_bench = QPushButton("🎯 동일 공연(2·3·4대) AI 선택 정확도 벤치마크 실행")
        btn_bench.setStyleSheet("background-color: #b91c1c; border-color: #f87171; color: white;")
        btn_bench.clicked.connect(self._run_friendly_benchmark)
        log_hdr.addWidget(btn_bench)
        log_hdr.addStretch()
        btn_clear_log = QPushButton("로그 비우기")
        btn_clear_log.clicked.connect(lambda: set_text_at_top(self.txt_friendly_log, ""))
        log_hdr.addWidget(btn_clear_log)
        tl_v.addLayout(log_hdr)

        self.txt_friendly_log = QTextEdit()
        self.txt_friendly_log.setReadOnly(True)
        set_text_at_top(
            self.txt_friendly_log,
            "⏸ [대기 모드] ATEM · OBS · vMix 순수 비전 AI 방송 디렉터가 준비되었습니다.\n"
            "• 상단의 [▶ ON AIR 시작]을 누르면 별도 워커 스레드에서 초저지연 비전 분석 및 자동 스위칭이 시작됩니다.\n"
            "• 방송 오디오는 vMix 또는 ATEM → vMix에서 직접 관리하고, 이 앱은 영상 스위칭과 싱크에만 집중합니다.",
        )
        tl_v.addWidget(self.txt_friendly_log)
        self.tabs.addTab(tab_log, "📊 방송 로그 · 벤치마크")

        bottom_row.addWidget(self.tabs, stretch=1)
        root.addLayout(bottom_row)

    def _setup_shortcuts(self) -> None:
        for cid in range(1, 5):
            QShortcut(QKeySequence(str(cid)), self, activated=lambda c=cid: self._on_select_preview_cam(c))
            QShortcut(QKeySequence(f"Ctrl+{cid}"), self, activated=lambda c=cid: self._manual_cut(c, force_style="CUT"))
        QShortcut(QKeySequence(Qt.Key_Space), self, activated=lambda: self._manual_cut(self.state_machine.preview_cam, force_style="CUT"))
        QShortcut(QKeySequence(Qt.Key_Return), self, activated=lambda: self._manual_cut(self.state_machine.preview_cam, force_style="AUTO"))
        QShortcut(QKeySequence(Qt.Key_Enter), self, activated=lambda: self._manual_cut(self.state_machine.preview_cam, force_style="AUTO"))
        QShortcut(QKeySequence("A"), self, activated=lambda: self.btn_ai_toggle.click())
        QShortcut(QKeySequence("H"), self, activated=lambda: self.btn_pgm_hud.click())
        QShortcut(QKeySequence("F"), self, activated=lambda: self.btn_atem_ftb.click())
        QShortcut(QKeySequence("P"), self, activated=lambda: self.btn_popout.click())
        QShortcut(QKeySequence("L"), self, activated=self._toggle_lock_current_program)

    def _append_log(self, msg: str) -> None:
        append_log_preserving_scroll(self.txt_friendly_log, msg)

    # =========================================================================
    # Standby Screens & Master Power Control
    # =========================================================================

    def _render_standby_screens(self) -> None:
        if self.is_frozen or not self.has_bundled_real_mp4s:
            # Clean pure broadcast black screen when no mock videos are bundled
            black_pvw = np.zeros((PVW_H, PVW_W, 3), dtype=np.uint8)
            black_pgm = np.zeros((PGM_H, PGM_W, 3), dtype=np.uint8)
            black_cam = np.zeros((CAM_UI_H, CAM_UI_W, 3), dtype=np.uint8)
            self.lbl_pvw_screen.setPixmap(bgr_to_qpixmap(black_pvw, PVW_W, PVW_H))
            self.lbl_pgm_screen.setPixmap(bgr_to_qpixmap(black_pgm, PGM_W, PGM_H))
            for cid in range(1, 5):
                enabled = cid in self.active_channels
                self.cam_img_labels[cid].setPixmap(bgr_to_qpixmap(black_cam, CAM_UI_W, CAM_UI_H))
                self.cam_badge_labels[cid].setText("⬛ 신호 대기" if enabled else "🔌 꺼짐")
                self.cam_badge_labels[cid].setStyleSheet("color: #94a3b8; font-weight: bold;")
                self.cam_cards[cid].setStyleSheet("QGroupBox { border: 1px solid #2d3344; }")
                for pb in self.cam_mini_bars[cid]:
                    pb.setValue(0)
        else:
            self.lbl_pvw_screen.setPixmap(make_standby_pixmap(PVW_W, PVW_H, "PREVIEW - STANDBY", "Press [ON AIR] or Space/Enter"))
            self.lbl_pgm_screen.setPixmap(make_standby_pixmap(PGM_W, PGM_H, "PROGRAM - STANDBY (OFF)", "Clean Feed 16:9 Output"))
            for cid in range(1, 5):
                enabled = cid in self.active_channels
                role_txt = self.scorer.camera_roles.get(cid, "WIDE")
                self.cam_img_labels[cid].setPixmap(
                    make_standby_pixmap(CAM_UI_W, CAM_UI_H, f"CAM {cid} [{role_txt}]", "Ready" if enabled else "Disabled")
                )
                self.cam_badge_labels[cid].setText("⏸ 대기" if enabled else "🔌 꺼짐")
                self.cam_badge_labels[cid].setStyleSheet("color: #94a3b8; font-weight: bold;")
                self.cam_cards[cid].setStyleSheet("QGroupBox { border: 1px solid #2d3344; }")
                for pb in self.cam_mini_bars[cid]:
                    pb.setValue(0)

        self.popout_win.set_black_frame()
        self.tbar.set_visual_position(0.0)
        self.bar_hold.setValue(0)
        self.lbl_hold_friendly.setText("⏱️ 유지 타이머 (대기)")
        self._update_me_bus_buttons(self.state_machine.program_cam, self.state_machine.preview_cam)

    def _update_me_bus_buttons(self, pgm: int, pvw: int) -> None:
        for cid in range(1, 5):
            self.pgm_bus_btns[cid].blockSignals(True)
            self.pvw_bus_btns[cid].blockSignals(True)
            self.pgm_bus_btns[cid].setChecked(cid == pgm)
            self.pvw_bus_btns[cid].setChecked(cid == pvw)
            self.pgm_bus_btns[cid].blockSignals(False)
            self.pvw_bus_btns[cid].blockSignals(False)

    def _on_toggle_master_power(self) -> None:
        self.system_running = self.btn_power.isChecked()
        if self.system_running:
            self.btn_power.setText("⏹ ON AIR 정지")
            self.lbl_master_status.setText("🟢 [멀티스레드 가동 중] 순수 비전 실시간 분석 및 자동 스위칭 작동")
            self.lbl_master_status.setStyleSheet("color: #4ade80; font-weight: bold;")
            self.worker.active_channels = list(self.active_channels)
            if not self.worker.isRunning():
                self.worker.start()
            self._append_log("▶ [ON AIR] 멀티스레드 방송 엔진 가동 — 순수 비전 실시간 스위칭을 시작했습니다.")
        else:
            self.worker.stop_worker()
            self.btn_power.setText("▶ ON AIR 시작")
            self.lbl_master_status.setText("⏸ 대기 모드(OFF) — 모든 영상 분석이 안전하게 정지되었습니다.")
            self.lbl_master_status.setStyleSheet("color: #cbd5e1;")
            self._render_standby_screens()
            self._append_log("⏹ [STANDBY] 시스템을 대기 모드로 전환했습니다.")

    def _on_toggle_dry_run(self) -> None:
        en = self.btn_dry_run.isChecked()
        self.worker.post_command(lambda: self.switcher_hub.set_dry_run(en))
        if en:
            self.btn_dry_run.setStyleSheet("background-color: #d97706; border: 1px solid #fbbf24; color: white;")
            self._append_log("🛡️ [리허설 Dry-Run 켜짐] 실제 스위처에 전환 명령을 보내지 않고 AI 판단만 시뮬레이션합니다.")
        else:
            self.btn_dry_run.setStyleSheet("")
            self._append_log("🔴 [리허설 Dry-Run 꺼짐] 실전 라이브 스위처 제어 모드로 복귀했습니다.")

    def _refresh_pip_button_badge(self) -> None:
        missing = DependencyManager.get_missing_packages()
        if not missing:
            self.btn_pip.setText("✅ 모듈")
            self.btn_pip.setStyleSheet("background-color: #1e3a8a; border-color: #3b82f6; color: #93c5fd;")
        else:
            self.btn_pip.setText(f"📦 모듈({len(missing)})")
            self.btn_pip.setStyleSheet("background-color: #b45309; border-color: #fbbf24; color: white;")

    def _open_pip_installer(self) -> None:
        DependencyInstallDialog(self).exec_()
        self._refresh_pip_button_badge()

    def _open_verification_wizard(self) -> None:
        ATEMVerificationDialog(self.ingestor, self.active_channels, self).exec_()

    # =========================================================================
    # Clean 16:9 Pop-Out Window
    # =========================================================================

    def _on_toggle_clean_popout(self) -> None:
        if self.btn_popout.isChecked():
            self.popout_win.show()
            self.popout_win.raise_()
            self._append_log("📺 [16:9 Clean Program 팝아웃 창]을 열었습니다. vMix/OBS에서 Window Capture로 선택하세요 (우클릭: 1080p/테두리 없음).")
        else:
            self.popout_win.hide()

    # =========================================================================
    # Director Grammar, Roles, Lock/Exclude, T-Bar & Switcher Controls
    # =========================================================================

    def _apply_genre_preset(self, key: str) -> None:
        preset = self.state_machine.apply_genre_preset(key)
        self.state_machine.config.beat_sync_enabled = False
        self.state_machine.config.energy_adaptive_tempo = False
        self.slider_min_hold.blockSignals(True)
        self.slider_max_hold.blockSignals(True)
        self.slider_trans_rate.blockSignals(True)
        self.slider_min_hold.setValue(int(round(preset["min_hold_sec"] * 10)))
        self.slider_max_hold.setValue(int(round(preset["max_hold_sec"] * 10)))
        self.slider_trans_rate.setValue(int(round(preset["transition_duration_sec"] * 10)))
        self.slider_min_hold.blockSignals(False)
        self.slider_max_hold.blockSignals(False)
        self.slider_trans_rate.blockSignals(False)

        idx = self.cmb_trans_style.findData(preset["transition_mode"])
        if idx >= 0:
            self.cmb_trans_style.setCurrentIndex(idx)
        self._on_hold_sliders_changed()
        self._on_atem_transition_settings_changed()
        self._append_log(f"🎸 장르 연출 프리셋 적용: {preset['label_kr']}")

    def _on_hold_sliders_changed(self) -> None:
        min_sec = round(self.slider_min_hold.value() / 10.0, 1)
        max_sec = round(self.slider_max_hold.value() / 10.0, 1)
        if max_sec < min_sec + 0.5:
            max_sec = round(min_sec + 0.5, 1)
            self.slider_max_hold.blockSignals(True)
            self.slider_max_hold.setValue(int(round(max_sec * 10)))
            self.slider_max_hold.blockSignals(False)
        self.lbl_min_sec.setText(f"⏱️ 최소 유지: {min_sec:.1f}초")
        self.lbl_max_sec.setText(f"🔄 최대 순환: {max_sec:.1f}초")

        def _upd() -> None:
            self.state_machine.config.min_hold_sec = min_sec
            self.state_machine.config.max_hold_sec = max_sec

        self.worker.post_command(_upd)

    def _on_atem_transition_settings_changed(self) -> None:
        style_code = str(self.cmb_trans_style.currentData() or "AI_AUTO")
        dur_sec = round(self.slider_trans_rate.value() / 10.0, 1)
        self.lbl_trans_rate.setText(f"속도 {dur_sec:.1f}s")

        def _upd() -> None:
            self.state_machine.config.transition_mode = style_code
            self.state_machine.config.transition_duration_sec = dur_sec
            self.atem.set_transition_style_and_rate(style_code, dur_sec)

        self.worker.post_command(_upd)

    def _on_tbar_dragged(self, pos: float) -> None:
        self.manual_tbar_alpha = pos
        self.worker.post_command(lambda: self.atem.set_tbar_position(pos))

    def _on_toggle_ai_director(self) -> None:
        enabled = self.btn_ai_toggle.isChecked()
        self.btn_ai_toggle.setText("🤖 AI 자동 [ON]" if enabled else "✋ 수동 모드 [OFF]")
        self.worker.post_command(lambda: setattr(self.state_machine, "auto_director_enabled", enabled))

    def _on_toggle_pd_priority(self) -> None:
        enabled = self.btn_pd_prio.isChecked()
        self.worker.post_command(lambda: setattr(self.state_machine, "pd_priority_enabled", enabled))

    def _on_toggle_atem_pip(self) -> None:
        enabled = self.btn_atem_pip.isChecked()
        self.worker.post_command(lambda: self.atem.set_pip_enabled(enabled, fill_cam=self.state_machine.preview_cam))
        self._append_log(f"🖼️ ATEM PiP: {'ON' if enabled else 'OFF'}")

    def _on_toggle_atem_dsk(self) -> None:
        enabled = self.btn_atem_dsk.isChecked()
        self.worker.post_command(lambda: self.atem.set_dsk_enabled(enabled))
        self._append_log(f"🏷️ ATEM DSK0 (하단 자막/로고): {'ON AIR' if enabled else 'OFF'}")

    def _on_toggle_atem_ftb(self) -> None:
        self.worker.post_command(lambda: self.atem.toggle_fade_to_black(self.state_machine.config.transition_duration_sec))
        self._append_log(f"🌑 Fade-to-Black (FTB): {'암전 작동' if not self.atem.ftb_active else '암전 해제'}")

    def _on_cam_role_changed(self, cid: int) -> None:
        role = str(self.cam_role_combos[cid].currentData() or "WIDE")
        self.worker.post_command(lambda: self.scorer.set_camera_role(cid, role))
        self._append_log(f"🎯 [{cid}번 카메라] 역할을 [{CAMERA_ROLE_LABELS_KR.get(role, role)}](으)로 변경했습니다.")

    def _on_toggle_cam_lock(self, cid: int) -> None:
        checked = self.cam_lock_btns[cid].isChecked()
        for other_id, btn in self.cam_lock_btns.items():
            if other_id != cid:
                btn.blockSignals(True)
                btn.setChecked(False)
                btn.blockSignals(False)
        target = cid if checked else None
        self.worker.post_command(lambda: self.state_machine.set_locked_cam(target))
        self._append_log(f"📌 [{cid}번 카메라] 핀 고정 {'설정 (Lock)' if checked else '해제 (Unlock)'}")

    def _toggle_lock_current_program(self) -> None:
        cur = self.state_machine.program_cam
        if cur in self.cam_lock_btns:
            self.cam_lock_btns[cur].click()

    def _on_toggle_cam_exclude(self, cid: int) -> None:
        excluded = self.cam_mute_btns[cid].isChecked()
        self.worker.post_command(lambda: self.state_machine.set_camera_excluded(cid, excluded))
        self._append_log(f"🚫 [{cid}번 카메라] AI 후보에서 {'임시 제외 (Muted)' if excluded else '복귀 (Active)'}")

    def _on_select_preview_cam(self, cid: int) -> None:
        def _set_pvw() -> None:
            self.state_machine.preview_cam = cid
            self.switcher_hub.sync_bus(self.state_machine.program_cam, cid, switched=False)

        self.worker.post_command(_set_pvw)
        self._update_me_bus_buttons(self.state_machine.program_cam, cid)
        self._append_log(f"🟢 Preview 대기 화면을 [{cid}번 카메라]로 설정했습니다.")

    def _manual_cut(self, target_cam: int, force_style: Optional[str] = None) -> None:
        prev_cam = self.state_machine.program_cam
        cfg_mode = self.state_machine.config.transition_mode
        if force_style == "AUTO":
            eff_style = "MIX" if cfg_mode in ("AI_AUTO", "CUT") else cfg_mode
        elif force_style == "CUT":
            eff_style = "CUT"
        else:
            eff_style = "MIX" if cfg_mode == "AI_AUTO" else cfg_mode

        def _do_cut() -> None:
            t = (
                max(0.0, time.perf_counter() - self.worker._clock_origin_wall)
                if self.worker._clock_origin_wall > 0.0
                else (self.ingestor.frame_idx % 1200) / float(FPS)
            )
            dec = self.state_machine.manual_cut(target_cam, t, style=eff_style, active_cam_count=len(self.active_channels))
            self.switcher_hub.sync_bus(
                dec.program_cam,
                dec.preview_cam,
                switched=True,
                reason="PD Manual Switch",
                effective_style=eff_style,
            )

        self.worker.post_command(_do_cut)
        if prev_cam != target_cam and eff_style != "CUT":
            self.trans_from_cam = prev_cam
            self.trans_style = eff_style
            self.trans_start_wall = time.perf_counter()
        self._update_me_bus_buttons(target_cam, prev_cam if prev_cam != target_cam else self.state_machine.preview_cam)
        self._append_log(f"👆 [PD 수동 전환] CAM {target_cam} ({eff_style})")

    # =========================================================================
    # Per-Slot Source Binding & Switcher Platform Connections
    # =========================================================================

    def _populate_slot_combo(self, cmb: QComboBox, cid: int) -> None:
        cmb.blockSignals(True)
        cmb.clear()
        if self.has_bundled_real_mp4s:
            real_name = Path(REAL_CONCERT_DEFAULT_FILES[cid]).name
            cmb.addItem(f"🎸 실제공연 MP4 ({real_name})", ("real_mp4", REAL_CONCERT_DEFAULT_FILES[cid]))
        else:
            cmb.addItem("⬛ 신호 대기 (검정 화면 — 장비/파일 선택)", ("black_standby", cid))
        cmb.addItem(f"🖥️ ATEM 멀티뷰 #{cid}", ("multiview_roi", cid))
        cmb.addItem(f"📺 vMix 2x2 멀티뷰 #{cid}", ("vmix_2x2_roi", cid))
        for dev in self.discovered_devices:
            cmb.addItem(f"🎥 {dev.friendly_name} (#{dev.index})", ("direct_device", dev.index, dev.friendly_name))
        if not self.is_frozen:
            cmb.addItem(f"🎭 가상 시뮬 #{cid}", ("synthetic", cid))
        cmb.addItem("🚫 꺼짐 (OFF)", ("disabled", 0))
        cmb.blockSignals(False)

    def _on_slot_source_combo_changed(self, cid: int) -> None:
        data = self.cam_source_combos[cid].currentData()
        if not data:
            return
        kind = data[0]

        def _bind() -> None:
            if kind in ("real_mp4", "custom_mp4"):
                self.ingestor.bind_camera_slot(cid, "video_file", file_path=data[1])
            elif kind == "black_standby":
                self.ingestor.bind_camera_slot(cid, "black_standby")
            elif kind == "multiview_roi":
                # Use selected (or auto-detected) ATEM HDMI capture card so per-slot selection opens live hardware too!
                sel = self.cmb_atem_capture.currentData() if hasattr(self, "cmb_atem_capture") else None
                if sel is not None:
                    dev_idx, dev_name = int(sel[0]), str(sel[1])
                else:
                    hdmi = next((d for d in self.discovered_devices if d.device_role == "HDMI_MULTIVIEW_CAPTURE"), None)
                    dev_idx, dev_name = (hdmi.index, hdmi.friendly_name) if hdmi is not None else (0, "")
                self.ingestor.bind_camera_slot(
                    cid, "multiview_roi", device_index=dev_idx, device_name=dev_name, multiview_slot=int(data[1])
                )
            elif kind == "vmix_2x2_roi":
                vmix_dev = next((d for d in self.discovered_devices if "vmix" in d.friendly_name.lower()), None)
                dev_idx = vmix_dev.index if vmix_dev is not None else 0
                dev_name = vmix_dev.friendly_name if vmix_dev is not None else "vMix Video"
                self.ingestor.bind_camera_slot(
                    cid, "vmix_2x2_roi", device_index=dev_idx, device_name=dev_name, multiview_slot=int(data[1])
                )
            elif kind == "direct_device":
                self.ingestor.bind_camera_slot(cid, "direct_device", device_index=int(data[1]), device_name=str(data[2]))
            elif kind == "synthetic":
                self.ingestor.bind_camera_slot(cid, "synthetic")
            else:
                self.ingestor.bind_camera_slot(cid, "disabled")
            self.active_channels = sorted(list(self.ingestor.active_channels))
            self.worker.active_channels = list(self.active_channels)

        self.worker.post_command(_bind)
        if not self.system_running:
            self._render_standby_screens()

    def _pick_custom_mp4_for_slot(self, cid: int) -> None:
        fpath, _ = QFileDialog.getOpenFileName(
            self,
            f"CAM {cid} MP4 파일 선택",
            str(Path("data/real_concert").resolve()),
            "Video Files (*.mp4 *.mov *.avi *.mkv *.webm)",
        )
        if not fpath:
            return
        cmb = self.cam_source_combos[cid]
        cmb.blockSignals(True)
        cmb.insertItem(0, f"🎬 {Path(fpath).name}", ("custom_mp4", fpath))
        cmb.setCurrentIndex(0)
        cmb.blockSignals(False)
        self.worker.post_command(lambda: self.ingestor.bind_camera_slot(cid, "video_file", file_path=fpath))
        self._append_log(f"📂 [CAM {cid}] 파일 지정: {Path(fpath).name}")

    def _populate_atem_capture_combo(self) -> None:
        prev_data = self.cmb_atem_capture.currentData() if self.cmb_atem_capture.count() > 0 else None
        self.cmb_atem_capture.blockSignals(True)
        self.cmb_atem_capture.clear()
        self.cmb_atem_capture.addItem("🖥️ ATEM HDMI 캡처보드 자동 감지", None)

        role_priority = {
            "HDMI_MULTIVIEW_CAPTURE": 0,
            "USB_CAMERA": 1,
            "ATEM_USB_PROGRAM": 2,
            "OBS_VIRTUAL_CAM": 3,
        }
        role_icon = {
            "HDMI_MULTIVIEW_CAPTURE": "✅",
            "USB_CAMERA": "📹",
            "ATEM_USB_PROGRAM": "⚠️",
            "OBS_VIRTUAL_CAM": "🔄",
        }
        sorted_devs = sorted(
            self.discovered_devices,
            key=lambda d: (role_priority.get(d.device_role, 9), d.index),
        )

        best_idx = 0
        restored_idx = -1
        for i, dev in enumerate(sorted_devs, start=1):
            tag = role_icon.get(dev.device_role, "🎥")
            busy = "" if dev.is_available else " [점유중]"
            item_data = (dev.index, dev.friendly_name)
            self.cmb_atem_capture.addItem(f"{tag} #{dev.index} {dev.friendly_name}{busy}", item_data)
            if prev_data is not None and item_data == prev_data:
                restored_idx = i
            if dev.device_role == "HDMI_MULTIVIEW_CAPTURE" and dev.is_available and best_idx == 0:
                best_idx = i

        if restored_idx >= 0:
            self.cmb_atem_capture.setCurrentIndex(restored_idx)
        elif best_idx > 0:
            self.cmb_atem_capture.setCurrentIndex(best_idx)
        self.cmb_atem_capture.blockSignals(False)

    def _refresh_video_devices(self) -> None:
        """Re-scans Windows DirectShow/WMI video devices (e.g. after plugging in a USB HDMI capture card)."""
        self.discovered_devices = WindowsDeviceManager.discover_all_video_devices(max_probe=8)
        self._populate_atem_capture_combo()
        for cid in range(1, 5):
            if cid in self.cam_source_combos:
                cur_data = self.cam_source_combos[cid].currentData()
                self._populate_slot_combo(self.cam_source_combos[cid], cid)
                if cur_data is not None:
                    idx = self.cam_source_combos[cid].findData(cur_data)
                    if idx >= 0:
                        self.cam_source_combos[cid].blockSignals(True)
                        self.cam_source_combos[cid].setCurrentIndex(idx)
                        self.cam_source_combos[cid].blockSignals(False)
        hw_cnt = sum(1 for d in self.discovered_devices if d.device_role != "OBS_VIRTUAL_CAM")
        hdmi_cnt = sum(1 for d in self.discovered_devices if d.device_role == "HDMI_MULTIVIEW_CAPTURE")
        self._append_log(
            f"🔄 비디오 장치 재스캔 완료: 총 {len(self.discovered_devices)}개 감지 "
            f"(물리 장치 {hw_cnt}개 / HDMI 캡처보드 {hdmi_cnt}개)"
        )

    def _load_real_concert_mp4_preset(self) -> None:
        prepare_real_concert_4cam_mp4s("data/real_concert")
        self.worker.post_command(lambda: self.ingestor.set_mode("real_concert_mp4"))
        for cid in range(1, 5):
            cmb = self.cam_source_combos[cid]
            cmb.blockSignals(True)
            cmb.setCurrentIndex(0 if cid in self.active_channels else cmb.count() - 1)
            cmb.blockSignals(False)
        self._append_log("🎸 실제 공연 1분 멀티캠 MP4 4채널을 일괄 배치했습니다.")

    def _load_atem_multiview_preset(self) -> None:
        """
        Binds CAM 1~4 to ATEM 10-Split Multiview ROI using the selected (or auto-detected)
        live HDMI-USB capture board! Fixes the bug where `multiview_crop` ignored live capture cards.
        """
        sel = self.cmb_atem_capture.currentData() if hasattr(self, "cmb_atem_capture") else None

        def _apply_atem_mv() -> None:
            if sel is not None:
                dev_idx, dev_name = int(sel[0]), str(sel[1])
            else:
                devs = WindowsDeviceManager.discover_all_video_devices(max_probe=8)
                self.discovered_devices = devs
                QTimer.singleShot(0, self._populate_atem_capture_combo)
                # Auto-detect ONLY genuine HDMI capture boards (never hijack laptop Web Camera or vMix/OBS virtual cam!)
                hdmi = next((d for d in devs if d.device_role == "HDMI_MULTIVIEW_CAPTURE" and d.is_available), None)
                if hdmi is None:
                    hdmi = next((d for d in devs if d.device_role == "HDMI_MULTIVIEW_CAPTURE"), None)
                if hdmi is not None:
                    dev_idx, dev_name = hdmi.index, hdmi.friendly_name
                else:
                    dev_idx, dev_name = -1, ""

            if dev_idx >= 0:
                self.ingestor.set_mode("live_webcam", webcam_index=dev_idx)
                for cid in range(1, 5):
                    if cid in self.active_channels:
                        self.ingestor.bind_camera_slot(
                            cid, "multiview_roi", device_index=dev_idx, device_name=dev_name, multiview_slot=cid
                        )
                self.worker.log_event.emit(
                    f"🖥️ [ATEM 라이브 멀티뷰 연결] 캡처보드 #{dev_idx} ({dev_name}) 1080p → 4카메라 0ms 동시 크롭 가동!"
                )
            else:
                self.ingestor.set_mode("multiview_crop")
                self.worker.log_event.emit(
                    "⚠️ 외부 HDMI 캡처보드가 감지되지 않았습니다(내장 웹캠/가상카메라는 자동 선택에서 제외됨). "
                    "USB HDMI 캡처보드를 연결한 뒤 옆의 [🔄] 새로고침을 누르거나, 드롭다운에서 장치를 직접 선택하세요."
                )

        self.worker.post_command(_apply_atem_mv)
        for cid in range(1, 5):
            cmb = self.cam_source_combos[cid]
            cmb.blockSignals(True)
            cmb.setCurrentIndex(1 if cid in self.active_channels else cmb.count() - 1)
            cmb.blockSignals(False)

    def _apply_cam_count_preset(self, active_cams: List[int], clicked_btn: QPushButton) -> None:
        for b in (self.btn_p2, self.btn_p3, self.btn_p4):
            b.setChecked(b is clicked_btn)
        self.active_channels = list(active_cams)
        self.worker.active_channels = list(active_cams)
        self.worker.post_command(lambda: self.ingestor.set_active_channels(active_cams))
        for cid in range(1, 5):
            cmb = self.cam_source_combos[cid]
            cmb.blockSignals(True)
            if cid not in active_cams:
                cmb.setCurrentIndex(cmb.count() - 1)
            elif cmb.currentIndex() == cmb.count() - 1:
                cmb.setCurrentIndex(0)
            cmb.blockSignals(False)
        if not self.system_running:
            self._render_standby_screens()
        self._append_log(f"📹 활성 카메라 대수 변경: {len(active_cams)}대 ({active_cams})")

    def _sync_platform_combo_ui(self, platform_code: str) -> None:
        idx = self.cmb_platform.findData(platform_code)
        if idx >= 0:
            self.cmb_platform.blockSignals(True)
            self.cmb_platform.setCurrentIndex(idx)
            self.cmb_platform.blockSignals(False)

    def _on_toggle_vmix_master_clock(self) -> None:
        use_master = self.chk_vmix_master_clk.isChecked()
        self.worker.post_command(lambda: setattr(self.switcher_hub.vmix, "use_cam1_master_clock", use_master))
        self._append_log(
            "🔗 [vMix 1번시계통합 켜짐] vMix에서 1번 영상 타임라인을 움직이면 4개 채널이 함께 동기 이동합니다."
            if use_master
            else "🔓 [vMix 개별시계 모드] 1~4번 각 영상의 개별 재생 위치를 독립 추적합니다."
        )

    def _on_platform_changed(self) -> None:
        plat = str(self.cmb_platform.currentData() or "ATEM")
        self.worker.post_command(lambda: self.switcher_hub.set_platform(plat))
        self.lbl_switcher_pill.setText(f"● {plat}")
        self._append_log(f"🔌 스위처 제어 플랫폼 전환: {plat}")

    def _connect_atem_switcher(self) -> None:
        ip = self.txt_ip.text().strip()

        def _conn() -> None:
            ok = self.atem.connect_hardware(ip)
            if ok:
                self.switcher_hub.set_platform("ATEM")
                QTimer.singleShot(0, lambda: self._sync_platform_combo_ui("ATEM"))
            txt = f"● ATEM LIVE ({ip})" if ok else f"● ATEM Mock ({ip})"
            QTimer.singleShot(0, lambda: self.lbl_switcher_pill.setText(txt))
            self.worker.log_event.emit(
                f"🎉 실제 ATEM Mini Pro({ip}) 연결 성공!" if ok else f"ℹ️ ATEM({ip}) 미응답 — 안전 Mock 모드로 동작 중"
            )

        self.worker.post_command(_conn)

    def _sync_all_video_files_now(self) -> None:
        def _do_sync() -> None:
            self.worker.reset_wall_clock()
            self.ingestor.seek_frame(0)
            self.audio.reset()

        self.worker.post_command(_do_sync)
        self._append_log("🔄 모든 영상 파일의 시계와 재생 위치를 0초 기준으로 완벽 동기화했습니다.")

    def _refresh_vmix_map_combos(self) -> None:
        inputs = self.switcher_hub.vmix.discovered_inputs
        if not inputs:
            return
        cur_map = self.switcher_hub.vmix.input_map
        for cid in range(1, 5):
            cmb = self.vmix_map_combos[cid]
            cmb.blockSignals(True)
            cmb.clear()
            selected_idx = 0
            for idx, inp in enumerate(inputs):
                tag = "🎥" if inp.is_video_source else "🔊"
                cmb.addItem(f"C{cid}→{tag}#{inp.number} {inp.title[:12]}", inp.number)
                if cur_map.get(cid) == inp.number:
                    selected_idx = idx
            cmb.setCurrentIndex(selected_idx)
            cmb.blockSignals(False)

    def _on_vmix_input_map_changed(self, cid: int) -> None:
        vmix_num = self.vmix_map_combos[cid].currentData()
        if vmix_num is not None:
            self.worker.post_command(lambda: self.switcher_hub.vmix.set_input_map({cid: int(vmix_num)}))

    def _vmix_transport_all(self, action: str) -> None:
        """Simultaneously triggers Play / Restart+Play / Pause on all 4 mapped vMix video inputs."""
        def _do() -> None:
            if not self.switcher_hub.vmix.connected:
                raw = self.txt_vmix.text().strip()
                host, port = (raw.split(":") + ["8088"])[:2]
                if not self.switcher_hub.vmix.connect(host, int(port)):
                    self.worker.log_event.emit("⚠️ vMix가 연결되어 있지 않습니다. 먼저 [vMix 연결]을 눌러주세요.")
                    return
            if action == "play":
                self.switcher_hub.vmix.play_all_mapped_inputs(restart=False)
            elif action == "restart":
                self.switcher_hub.vmix.play_all_mapped_inputs(restart=True)
                self.worker.reset_wall_clock()
                self.ingestor.seek_frame(0)
            else:
                self.switcher_hub.vmix.pause_all_mapped_inputs()
            self.switcher_hub.vmix.poll_state()
            self.worker.log_event.emit(f"🎬 {self.switcher_hub.vmix.last_command}")

        self.worker.post_command(_do)

    def _connect_vmix(self) -> None:
        if self.switcher_hub.vmix.connected:
            def _disc() -> None:
                self.switcher_hub.vmix.disconnect()
                if self.switcher_hub.active_platform == "VMIX":
                    self.switcher_hub.set_platform("ATEM")
                    QTimer.singleShot(0, lambda: self._sync_platform_combo_ui("ATEM"))
                    ip = self.txt_ip.text().strip()
                    pill = f"● ATEM LIVE ({ip})" if self.atem.mode == "pyatemmax" else f"● ATEM Mock ({ip})"
                    QTimer.singleShot(0, lambda: self.lbl_switcher_pill.setText(pill))
                QTimer.singleShot(0, lambda: self.btn_vmix_conn.setText("vMix 연결"))
                self.worker.log_event.emit("🔌 vMix 연결을 해제했습니다 (이제 vMix 인풋을 건드리지 않습니다).")

            self.worker.post_command(_disc)
            return

        raw = self.txt_vmix.text().strip()
        host, port = (raw.split(":") + ["8088"])[:2]

        def _conn() -> None:
            ok = self.switcher_hub.vmix.connect(host, int(port))
            if ok:
                self.switcher_hub.set_platform("VMIX")
                QTimer.singleShot(0, lambda: self._sync_platform_combo_ui("VMIX"))
                QTimer.singleShot(0, lambda: self.lbl_switcher_pill.setText(f"● vMix LIVE ({host}:{port})"))
                QTimer.singleShot(0, lambda: self.btn_vmix_conn.setText("vMix 해제"))
                QTimer.singleShot(0, self._refresh_vmix_map_combos)
            self.worker.log_event.emit(f"📺 {self.switcher_hub.vmix.last_command}")

        self.worker.post_command(_conn)

    def _oneclick_import_vmix_4sources(self) -> None:
        """
        One-click vMix 4-source import:
          1. Connects to vMix XML API and auto-maps the top 4 video/camera inputs to Cam 1..4.
          2. Re-scans Windows DirectShow devices for `vMix Video` (External 2x2 Virtual Camera):
             - If found: binds Cam 1..4 to `vmix_2x2_roi` (0-frame drift simultaneous 4-quadrant crop!).
             - If not found: keeps vMix Input mapping + live vMix `position(ms)` clock sync active and guides user.
        """
        raw = self.txt_vmix.text().strip()
        host, port = (raw.split(":") + ["8088"])[:2]

        def _do_import() -> None:
            ok = self.switcher_hub.vmix.connect(host, int(port))
            if not ok:
                self.worker.log_event.emit(
                    f"⚠️ vMix({host}:{port})에 연결할 수 없습니다. vMix [Settings → Web Controller]가 켜져 있는지 확인하세요."
                )
                return

            self.switcher_hub.set_platform("VMIX")
            QTimer.singleShot(0, lambda: self._sync_platform_combo_ui("VMIX"))
            mapped = self.switcher_hub.vmix.auto_map_four_video_inputs()
            mapped_summary = ", ".join(f"CAM{c}=#{inp.number}({inp.title[:14]})" for c, inp in mapped.items())
            self.worker.log_event.emit(f"⚡ [vMix 4소스 자동 매핑 완료] {mapped_summary}")

            # Refresh DirectShow device list to detect `vMix Video` virtual camera
            devs = WindowsDeviceManager.discover_all_video_devices(max_probe=6)
            self.discovered_devices = devs
            vmix_cam = next((d for d in devs if "vmix" in d.friendly_name.lower()), None)

            if vmix_cam is not None:
                self.ingestor.set_mode("vmix_2x2", webcam_index=vmix_cam.index)
                for cid in range(1, 5):
                    self.ingestor.bind_camera_slot(
                        cid,
                        "vmix_2x2_roi",
                        device_index=vmix_cam.index,
                        device_name=vmix_cam.friendly_name,
                        multiview_slot=cid,
                    )
                self.active_channels = [1, 2, 3, 4]
                self.worker.active_channels = [1, 2, 3, 4]
                self.worker.log_event.emit(
                    f"🎉 [{vmix_cam.friendly_name}] 가상카메라 자동 감지! 2×2 멀티뷰 4화면을 0ms 싱크로 자동 분할 수신합니다."
                )
                QTimer.singleShot(0, lambda: self.lbl_switcher_pill.setText(f"● vMix 2x2 SYNC ({host}:{port})"))
            else:
                self.worker.log_event.emit(
                    "ℹ️ vMix Input 1~4 스위칭 매핑 + 실시간 position(ms) 시계 싱크가 활성화되었습니다!\n"
                    "   ↳ 영상 화면까지 원클릭 수신하려면: (1) vMix에서 [External] 출력(2x2 MultiView → vMix Video)을 켜고 다시 누르거나, "
                    "(2) 옆의 [📂 .vmix 프리셋 4영상] 버튼으로 저장된 .vmix 파일을 열어 4개 영상을 한 번에 불러오세요."
                )
                QTimer.singleShot(0, lambda: self.lbl_switcher_pill.setText(f"● vMix LIVE ({host}:{port})"))

            QTimer.singleShot(0, lambda: self.btn_vmix_conn.setText("vMix 해제"))
            QTimer.singleShot(0, self._refresh_vmix_map_combos)

        self.worker.post_command(_do_import)

    def _load_vmix_preset_4videos(self) -> None:
        """Loads up to 4 local video files directly from a saved vMix `.vmix` XML preset in one click."""
        fpath, _ = QFileDialog.getOpenFileName(
            self,
            "vMix 프리셋 파일(.vmix) 선택 — 4개 영상 경로 자동 불러오기",
            str(Path.home()),
            "vMix Presets (*.vmix *.xml);;All Files (*.*)",
        )
        if not fpath:
            return
        entries = parse_vmix_preset_video_paths(fpath)
        valid_entries = [e for e in entries if e["exists"] == "1"]
        if not valid_entries:
            self._append_log(f"⚠️ [{Path(fpath).name}] 프리셋에서 로컬에 존재하는 영상 파일 경로를 찾지 못했습니다.")
            return

        chosen = valid_entries[:4]
        loaded_cids: List[int] = []
        vmix_num_map: Dict[int, int] = {}

        def _bind_all() -> None:
            for idx, entry in enumerate(chosen, start=1):
                self.ingestor.bind_camera_slot(idx, "video_file", file_path=entry["file_path"])
                loaded_cids.append(idx)
                try:
                    vmix_num_map[idx] = int(entry["input_number"])
                except ValueError:
                    pass
            if vmix_num_map:
                self.switcher_hub.vmix.set_input_map(vmix_num_map)
            self.active_channels = list(loaded_cids)
            self.worker.active_channels = list(loaded_cids)
            self.worker.reset_wall_clock()
            self.ingestor.seek_frame(0)

        self.worker.post_command(_bind_all)
        for idx, entry in enumerate(chosen, start=1):
            cmb = self.cam_source_combos[idx]
            cmb.blockSignals(True)
            cmb.insertItem(0, f"📺 vMix: {Path(entry['file_path']).name}", ("custom_mp4", entry["file_path"]))
            cmb.setCurrentIndex(0)
            cmb.blockSignals(False)
        self._append_log(
            f"📂 [.vmix 프리셋 4영상 원클릭 로드 완료] 총 {len(chosen)}개 영상 로드 & 0초 싱크 정렬: "
            + ", ".join(f"CAM{i}={Path(e['file_path']).name}" for i, e in enumerate(chosen, 1))
        )

    def _connect_obs(self) -> None:
        if self.switcher_hub.obs.connected:
            def _disc() -> None:
                self.switcher_hub.obs.disconnect()
                if self.switcher_hub.active_platform in ("OBS", "ATEM_OBS"):
                    self.switcher_hub.set_platform("ATEM")
                    QTimer.singleShot(0, lambda: self._sync_platform_combo_ui("ATEM"))
                    ip = self.txt_ip.text().strip()
                    pill = f"● ATEM LIVE ({ip})" if self.atem.mode == "pyatemmax" else f"● ATEM Mock ({ip})"
                    QTimer.singleShot(0, lambda: self.lbl_switcher_pill.setText(pill))
                QTimer.singleShot(0, lambda: self.btn_obs_conn.setText("OBS 연결"))
                self.worker.log_event.emit("🔌 OBS 연결을 해제했습니다.")

            self.worker.post_command(_disc)
            return

        raw = self.txt_obs.text().strip()
        host, port = (raw.split(":") + ["4455"])[:2]
        pw = self.txt_obs_pw.text()

        def _conn() -> None:
            ok = self.switcher_hub.obs.connect(host, int(port), pw)
            if ok:
                self.switcher_hub.set_platform("OBS")
                QTimer.singleShot(0, lambda: self._sync_platform_combo_ui("OBS"))
                QTimer.singleShot(0, lambda: self.lbl_switcher_pill.setText(f"● OBS LIVE ({host}:{port})"))
                QTimer.singleShot(0, lambda: self.btn_obs_conn.setText("OBS 해제"))
            self.worker.log_event.emit(f"🎥 {self.switcher_hub.obs.last_command}")

        self.worker.post_command(_conn)

    def _run_friendly_benchmark(self) -> None:
        self.tabs.setCurrentIndex(2)
        self._append_log("\n[🎯 동일 공연 장면(2대·3대·4대) AI 카메라 선택 벤치마크]")
        QApplication.processEvents()
        for label, chans in [("2대(1·2번)", [1, 2]), ("3대(1~3번)", [1, 2, 3]), ("4대(1~4번)", [1, 2, 3, 4])]:
            rep = run_full_scene_benchmark(
                vision_cfg=self.scorer.config,
                rule_cfg=self.state_machine.config,
                mode="synthetic",
                active_channels=chans,
            )
            m = rep["metrics"]
            self._append_log(
                f"• {label}: 베스트 샷 일치 {m['gt_alignment_accuracy_pct']}% | "
                f"블러/무신호 차단 {m['blur_avoidance_rate_pct']}% | 평균 {m['mean_shot_duration_sec']}초"
            )

    # =========================================================================
    # UI Frame Paint Callback (Receives FramePacket from DirectorWorkerThread)
    # =========================================================================

    def _on_frame_packet(self, pkt: FramePacket) -> None:
        if not self.system_running:
            return
        self._last_packet = pkt
        dec = pkt.decision

        if dec.switched and pkt.prev_program_cam != dec.program_cam:
            self.trans_from_cam = pkt.prev_program_cam
            self.trans_style = dec.recommended_transition
            self.trans_start_wall = time.perf_counter()

        # Smooth FTB alpha
        target_ftb = 1.0 if pkt.atem_ftb else 0.0
        self.ftb_visual_alpha += (target_ftb - self.ftb_visual_alpha) * 0.18

        dry_tag = " [DRY-RUN]" if pkt.atem_dry_run else ""
        pause_tag = " [⏸ vMix 정지 대기]" if dec.state == "VMIX_PAUSED_HOLD" else ""
        self.lbl_master_status.setText(
            f"🟢 ON AIR ({pkt.elapsed_ms:.1f}ms){dry_tag}{pause_tag} | CAM {dec.program_cam} 송출 ({pkt.atem_style}) | 순수 비전 AI"
        )

        # Update 4 Multiview Camera Cards
        hud_frames: Dict[int, np.ndarray] = {}
        for cid in range(1, 5):
            m = pkt.metrics[cid]
            is_locked = dec.locked_cam == cid
            is_excl = cid in self.state_machine.excluded_cams
            hud = draw_friendly_camera_hud(
                pkt.channels[cid],
                m,
                is_program=(cid == dec.program_cam),
                is_preview=(cid == dec.preview_cam),
                solo_active=False,
                show_overlay=self.show_mv_hud,
                is_locked=is_locked,
                is_excluded=is_excl,
            )
            hud_frames[cid] = hud
            self.cam_img_labels[cid].setPixmap(bgr_to_qpixmap(hud, CAM_UI_W, CAM_UI_H))

            pb_f, pb_m, pb_s = self.cam_mini_bars[cid]
            pb_f.setValue(int(round(m.framing_score * 100)))
            pb_m.setValue(int(round(m.motion_score * 100)))
            pb_s.setValue(int(round(m.sharpness_score * 100)))

            if not m.enabled or not m.has_signal:
                self.cam_badge_labels[cid].setText("🔌 꺼짐")
                self.cam_badge_labels[cid].setStyleSheet("color: #64748b;")
                self.cam_cards[cid].setStyleSheet("QGroupBox { border: 1px dashed #2d3344; }")
            else:
                s100 = int(round(m.composite_score * 100))
                if is_excl:
                    self.cam_badge_labels[cid].setText("🚫 제외됨")
                    self.cam_badge_labels[cid].setStyleSheet("color: #94a3b8; font-weight: bold;")
                elif is_locked:
                    self.cam_badge_labels[cid].setText(f"📌 고정 ({s100})")
                    self.cam_badge_labels[cid].setStyleSheet("color: #60a5fa; font-weight: bold;")
                elif m.is_blurry:
                    self.cam_badge_labels[cid].setText("⚠️ 블러 제외")
                    self.cam_badge_labels[cid].setStyleSheet("color: #f87171; font-weight: bold;")
                elif getattr(m, "is_panning", False):
                    self.cam_badge_labels[cid].setText("🔄 패닝 보호")
                    self.cam_badge_labels[cid].setStyleSheet("color: #fbbf24; font-weight: bold;")
                elif cid == dec.program_cam:
                    self.cam_badge_labels[cid].setText(f"🔴 ON AIR ({s100})")
                    self.cam_badge_labels[cid].setStyleSheet("color: #f87171; font-weight: bold;")
                elif cid == dec.preview_cam:
                    self.cam_badge_labels[cid].setText(f"🟢 NEXT ({s100})")
                    self.cam_badge_labels[cid].setStyleSheet("color: #4ade80; font-weight: bold;")
                else:
                    self.cam_badge_labels[cid].setText(f"✨ {s100}점")
                    self.cam_badge_labels[cid].setStyleSheet("color: #93c5fd; font-weight: bold;")

                if cid == dec.program_cam:
                    self.cam_cards[cid].setStyleSheet("QGroupBox { border: 2px solid #e5252a; }")
                elif cid == dec.preview_cam:
                    self.cam_cards[cid].setStyleSheet("QGroupBox { border: 2px solid #22c55e; }")
                elif is_locked:
                    self.cam_cards[cid].setStyleSheet("QGroupBox { border: 2px solid #3b82f6; }")
                else:
                    self.cam_cards[cid].setStyleSheet("QGroupBox { border: 1px solid #2d3344; }")

        # Update Preview Monitor (exact 16:9)
        pvw_frame = hud_frames[dec.preview_cam] if self.show_mv_hud else pkt.channels[dec.preview_cam]
        self.lbl_pvw_screen.setPixmap(bgr_to_qpixmap(pvw_frame, PVW_W, PVW_H))
        pvw_role = pkt.metrics[dec.preview_cam].camera_role
        self.lbl_pvw_desc.setText(f"🟢 NEXT: CAM {dec.preview_cam} [{pvw_role}] (점수차 {dec.candidate_score_gap:+.2f})")

        # Update Program Monitor (Clean Feed 16:9 by default; optional AI HUD toggle)
        dur_sec = max(0.15, self.state_machine.config.transition_duration_sec)
        if self.manual_tbar_alpha > 0.02:
            trans_progress = self.manual_tbar_alpha
            from_cam = dec.program_cam
            to_cam = dec.preview_cam
            use_style = "MIX" if self.state_machine.config.transition_mode in ("AI_AUTO", "CUT") else self.state_machine.config.transition_mode
        else:
            trans_progress = (
                (time.perf_counter() - self.trans_start_wall) / dur_sec
                if self.trans_from_cam is not None
                else 1.0
            )
            from_cam = self.trans_from_cam if self.trans_from_cam is not None else dec.program_cam
            to_cam = dec.program_cam
            use_style = self.trans_style
            if 0.0 < trans_progress < 1.0 and use_style != "CUT":
                self.tbar.set_visual_position(trans_progress)
            else:
                self.tbar.set_visual_position(0.0)

        src_dict = hud_frames if self.show_pgm_hud else pkt.channels
        from_frame = src_dict.get(from_cam) if (self.trans_from_cam is not None or self.manual_tbar_alpha > 0.02) else None
        pgm_composite = render_atem_program_composite(
            from_bgr=from_frame,
            to_bgr=src_dict[to_cam],
            style=use_style,
            progress=trans_progress,
            pip_enabled=pkt.atem_pip,
            pip_bgr=pkt.channels.get(dec.preview_cam),
            ftb_alpha=self.ftb_visual_alpha,
            dsk_enabled=pkt.atem_dsk,
        )
        self.lbl_pgm_screen.setPixmap(bgr_to_qpixmap(pgm_composite, PGM_W, PGM_H))

        # Feed native high-res 16:9 Clean Program directly to Pop-Out Window for vMix / OBS capture
        if self.popout_win.isVisible():
            hires_dict = pkt.hires_channels or pkt.channels
            hr_from = hires_dict.get(from_cam) if (self.trans_from_cam is not None or self.manual_tbar_alpha > 0.02) else None
            hr_to = hires_dict[to_cam]
            popout_comp = render_atem_program_composite(
                from_bgr=hr_from,
                to_bgr=hr_to,
                style=use_style,
                progress=trans_progress,
                pip_enabled=pkt.atem_pip,
                pip_bgr=hires_dict.get(dec.preview_cam),
                ftb_alpha=self.ftb_visual_alpha,
                dsk_enabled=pkt.atem_dsk,
            )
            self.popout_win.update_frame(popout_comp)
        pgm_role = pkt.metrics[dec.program_cam].camera_role
        self.lbl_pgm_desc.setText(
            f"🔴 ON AIR: CAM {dec.program_cam} [{pgm_role}] — {dec.switch_reason[:48]}"
        )

        # Update dynamic effective hold gauge & ATEM M/E Bus LEDs
        eff_max = max(1.0, dec.effective_max_hold)
        self.bar_hold.setValue(min(100, int((dec.current_shot_duration / eff_max) * 100)))
        self.lbl_hold_friendly.setText(
            f"⏱️ {dec.current_shot_duration:.1f}s (최소 {dec.effective_min_hold:.1f}s ~ 최대 {eff_max:.1f}s)"
        )
        self._update_me_bus_buttons(dec.program_cam, dec.preview_cam)

        if dec.switched:
            self._append_log(
                f"🎬 [{pkt.timestamp:05.1f}s] "
                f"CAM {pkt.prev_program_cam} ➔ CAM {dec.program_cam} ({dec.recommended_transition}) — {dec.switch_reason}"
            )


def main() -> None:
    app = QApplication(sys.argv)
    win = OBSDirectorWindow()
    win.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
