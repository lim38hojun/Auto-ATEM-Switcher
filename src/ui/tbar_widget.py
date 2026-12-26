"""
ATEM Software Control Style Vertical T-Bar Transition Fader (`src/ui/tbar_widget.py`).

Allows:
  - Visual real-time playback of `MIX` / `DIP` / `WIPE` / `DVE` transition progress (0..100%)
  - Interactive manual mouse drag to perform live manual crossfades on ATEM ME0 (`setTransitionPosition`)
"""

from __future__ import annotations

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QColor, QLinearGradient, QPainter, QPen
from PyQt5.QtWidgets import QWidget


class ATEMTBarWidget(QWidget):
    """Machined vertical ATEM-style T-Bar fader with LED transition progress track."""

    position_changed = pyqtSignal(float)  # Emits 0.0 .. 1.0 when user drags handle
    transition_completed = pyqtSignal()  # Emits when user drags handle all the way to 1.0

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(46, 132)
        self.setCursor(Qt.OpenHandCursor)
        self._pos: float = 0.0  # 0.0 (top) .. 1.0 (bottom)
        self._dragging: bool = False
        self._completed_fired: bool = False
        self.setToolTip("ATEM T-Bar 수동 전환 페이더: 마우스로 위아래로 끌어 부드럽게 전환합니다")

    def set_visual_position(self, pos: float) -> None:
        """Updates T-Bar position programmatically during AUTO transition animations."""
        if not self._dragging:
            self._pos = max(0.0, min(1.0, float(pos)))
            self.update()

    def _y_to_pos(self, y: int) -> float:
        margin = 16
        usable = max(1, self.height() - 2 * margin)
        return max(0.0, min(1.0, (y - margin) / float(usable)))

    def mousePressEvent(self, event) -> None:  # type: ignore
        if event.button() == Qt.LeftButton:
            self._dragging = True
            self._completed_fired = False
            self.setCursor(Qt.ClosedHandCursor)
            self._update_from_mouse(event.y())

    def mouseMoveEvent(self, event) -> None:  # type: ignore
        if self._dragging:
            self._update_from_mouse(event.y())

    def mouseReleaseEvent(self, event) -> None:  # type: ignore
        if self._dragging:
            self._dragging = False
            self.setCursor(Qt.OpenHandCursor)
            if self._pos >= 0.92 and not self._completed_fired:
                self._completed_fired = True
                self.transition_completed.emit()
            # Snap back to 0.0 (ready state) after release
            self._pos = 0.0
            self.position_changed.emit(0.0)
            self.update()

    def _update_from_mouse(self, y: int) -> None:
        self._pos = self._y_to_pos(y)
        self.position_changed.emit(self._pos)
        if self._pos >= 0.98 and not self._completed_fired:
            self._completed_fired = True
            self.transition_completed.emit()
        self.update()

    def paintEvent(self, event) -> None:  # type: ignore
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()

        # Housing
        p.fillRect(0, 0, w, h, QColor("#151820"))
        p.setPen(QPen(QColor("#323848"), 1))
        p.drawRoundedRect(1, 1, w - 2, h - 2, 6, 6)

        # Center rail groove
        rail_x = w // 2 - 3
        p.fillRect(rail_x, 14, 6, h - 28, QColor("#0a0c10"))

        # Side LED progress dots (10 LEDs like ATEM Software Control)
        n_leds = 10
        for i in range(n_leds):
            frac = i / float(n_leds - 1)
            ly = int(16 + frac * (h - 32))
            lit = self._pos > 0.02 and frac <= self._pos + 0.05
            col = QColor("#ef4444") if (lit and i in (0, n_leds - 1)) else (QColor("#f59e0b") if lit else QColor("#242936"))
            p.fillRect(5, ly - 2, 6, 4, col)
            p.fillRect(w - 11, ly - 2, 6, 4, col)

        # Metallic T-Bar handle
        margin = 16
        hy = int(margin + self._pos * (h - 2 * margin))
        grad = QLinearGradient(0, hy - 8, 0, hy + 8)
        grad.setColorAt(0.0, QColor("#e2e8f0"))
        grad.setColorAt(0.5, QColor("#94a3b8"))
        grad.setColorAt(1.0, QColor("#475569"))
        p.setBrush(grad)
        p.setPen(QPen(QColor("#1e293b"), 1))
        p.drawRoundedRect(6, hy - 8, w - 12, 16, 4, 4)

        # Center grip line
        p.setPen(QPen(QColor("#ef4444") if self._pos > 0.05 else QColor("#38bdf8"), 2))
        p.drawLine(11, hy, w - 11, hy)
