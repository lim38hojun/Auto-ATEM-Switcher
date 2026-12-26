"""
Clean 16:9 Broadcast Program Pop-Out Window (`src/ui/program_popout.py`).

Purpose-built for **vMix Window Capture**, **OBS Window Capture**, and secondary-monitor
fullscreen program projection:
  - Pure 16:9 Clean Feed (zero AI bounding boxes, zero buttons, zero UI chrome).
  - Exact aspect-ratio preservation (never squashes or stretches 16:9 video).
  - Default `1280x720` (720p HD) with right-click context menu for `1920x1080` (1080p Full HD),
    Frameless Borderless mode (ideal for zero-crop vMix Window Capture), and Fullscreen (`F11`
    or Double-Click).
"""

from __future__ import annotations

import cv2
import numpy as np
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QImage, QPixmap
from PyQt5.QtWidgets import QAction, QLabel, QMenu, QVBoxLayout, QWidget


class CleanProgramPopoutWindow(QWidget):
    """Dedicated pure 16:9 Clean Feed broadcast output window for vMix / OBS Window Capture."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.Window)
        self.setWindowTitle("ATEM AI Director - Clean Program Output (16:9)")
        self.resize(1280, 720)
        self.setMinimumSize(640, 360)
        self.setStyleSheet("background-color: #000000;")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._label = QLabel()
        self._label.setAlignment(Qt.AlignCenter)
        self._label.setStyleSheet("background-color: #000000;")
        layout.addWidget(self._label)

        self._frameless: bool = False
        self._last_bgr: np.ndarray | None = None
        self.set_black_frame()

    def set_black_frame(self) -> None:
        """Displays a pure broadcast black 16:9 frame (Standby / No Signal)."""
        black = np.zeros((720, 1280, 3), dtype=np.uint8)
        self.update_frame(black)

    def update_frame(self, frame_bgr: np.ndarray) -> None:
        """Renders `frame_bgr` preserving exact 16:9 aspect ratio inside the window."""
        if frame_bgr is None or frame_bgr.size == 0:
            return
        self._last_bgr = frame_bgr
        w = max(2, self._label.width())
        h = max(2, self._label.height())

        src_h, src_w = frame_bgr.shape[:2]
        scale = min(w / float(src_w), h / float(src_h))
        dst_w = max(2, int(round(src_w * scale)))
        dst_h = max(2, int(round(src_h * scale)))

        interp = cv2.INTER_CUBIC if scale > 1.0 else cv2.INTER_AREA
        resized = cv2.resize(frame_bgr, (dst_w, dst_h), interpolation=interp)
        rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
        qimg = QImage(rgb.data, dst_w, dst_h, dst_w * 3, QImage.Format_RGB888)
        self._label.setPixmap(QPixmap.fromImage(qimg))

    def resizeEvent(self, event) -> None:  # type: ignore
        super().resizeEvent(event)
        if self._last_bgr is not None:
            self.update_frame(self._last_bgr)

    def mouseDoubleClickEvent(self, event) -> None:  # type: ignore
        if event.button() == Qt.LeftButton:
            self.toggle_fullscreen()

    def keyPressEvent(self, event) -> None:  # type: ignore
        if event.key() == Qt.Key_F11:
            self.toggle_fullscreen()
        elif event.key() == Qt.Key_Escape and self.isFullScreen():
            self.showNormal()

    def toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def toggle_frameless(self) -> None:
        was_visible = self.isVisible()
        self._frameless = not self._frameless
        flags = Qt.Window | Qt.FramelessWindowHint if self._frameless else Qt.Window
        self.setWindowFlags(flags)
        if was_visible:
            self.show()

    def contextMenuEvent(self, event) -> None:  # type: ignore
        menu = QMenu(self)
        act_720 = QAction("1280 × 720 (HD 16:9)", self)
        act_720.triggered.connect(lambda: (self.showNormal(), self.resize(1280, 720)))
        act_1080 = QAction("1920 × 1080 (Full HD 16:9)", self)
        act_1080.triggered.connect(lambda: (self.showNormal(), self.resize(1920, 1080)))
        act_border = QAction("테두리 없음(Borderless) 토글 — vMix 캡처 추천", self)
        act_border.triggered.connect(self.toggle_frameless)
        act_fs = QAction("전체화면 토글 (F11 / 더블클릭)", self)
        act_fs.triggered.connect(self.toggle_fullscreen)
        menu.addAction(act_720)
        menu.addAction(act_1080)
        menu.addSeparator()
        menu.addAction(act_border)
        menu.addAction(act_fs)
        menu.exec_(event.globalPos())
