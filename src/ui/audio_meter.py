"""
Broadcast-Grade Stereo Master Audio VU Meter Widget (`src/ui/audio_meter.py`).

Modeled after Blackmagic ATEM Software Control (Fairlight) & vMix Master Audio Meters:
  - Horizontal dual L/R segmented dBFS bar (-60dB .. 0dB)
  - Green (-60..-18dB), Amber (-18..-6dB), Red (-6..0dB) broadcast color zones
  - Bright white Peak-Hold indicators + Red CLIP warning badge
  - Real-time Drum / Vocal / Guitar Solo band activity strip
"""

from __future__ import annotations

from typing import Dict

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QColor, QFont, QPainter, QPen
from PyQt5.QtWidgets import QWidget


class StereoVUMeterWidget(QWidget):
    """High-visibility real-time Stereo dBFS VU Meter + Band Activity Strip."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(56)
        self.setMaximumHeight(64)
        self._left_db: float = -60.0
        self._right_db: float = -60.0
        self._peak_l_db: float = -60.0
        self._peak_r_db: float = -60.0
        self._clipping: bool = False
        self._bands: Dict[str, float] = {"drum": 0.0, "vocal": 0.0, "guitar": 0.0}
        self._source_tag: str = "STANDBY"

    def update_levels(
        self,
        left_db: float,
        right_db: float,
        peak_l_db: float,
        peak_r_db: float,
        is_clipping: bool,
        bands: Dict[str, float],
        source_tag: str = "",
    ) -> None:
        self._left_db = max(-60.0, min(0.0, float(left_db)))
        self._right_db = max(-60.0, min(0.0, float(right_db)))
        self._peak_l_db = max(-60.0, min(0.0, float(peak_l_db)))
        self._peak_r_db = max(-60.0, min(0.0, float(peak_r_db)))
        self._clipping = bool(is_clipping)
        self._bands = bands or {"drum": 0.0, "vocal": 0.0, "guitar": 0.0}
        if source_tag:
            self._source_tag = source_tag
        self.update()

    def set_standby(self) -> None:
        self.update_levels(-60.0, -60.0, -60.0, -60.0, False, {"drum": 0.0, "vocal": 0.0, "guitar": 0.0}, "STANDBY")

    @staticmethod
    def _db_to_ratio(db: float) -> float:
        return max(0.0, min(1.0, (db + 60.0) / 60.0))

    def _draw_channel_bar(self, p: QPainter, x: int, y: int, w: int, h: int, db: float, peak_db: float, label: str) -> None:
        # Label
        p.setPen(QColor("#94a3b8"))
        p.drawText(x, y + h - 1, label)
        bx = x + 16
        bw = max(40, w - 72)

        # Dark trough
        p.fillRect(bx, y, bw, h, QColor("#0f1218"))
        p.setPen(QPen(QColor("#282e3c"), 1))
        p.drawRect(bx, y, bw, h)

        # Segmented LED meter (30 LEDs)
        n_seg = 30
        seg_gap = 2
        seg_w = max(2, (bw - (n_seg + 1) * seg_gap) / float(n_seg))
        fill_ratio = self._db_to_ratio(db)
        lit_count = int(round(fill_ratio * n_seg))

        for i in range(n_seg):
            frac = (i + 1) / float(n_seg)
            sx = int(bx + seg_gap + i * (seg_w + seg_gap))
            sw = max(2, int(seg_w))
            if i < lit_count:
                if frac > 0.90:
                    col = QColor("#ef4444")  # Red (-6..0dB)
                elif frac > 0.70:
                    col = QColor("#f59e0b")  # Amber (-18..-6dB)
                else:
                    col = QColor("#22c55e")  # Green (-60..-18dB)
            else:
                col = QColor("#1b202b")
            p.fillRect(sx, y + 2, sw, h - 4, col)

        # Peak hold marker
        if peak_db > -59.0:
            px = int(bx + self._db_to_ratio(peak_db) * (bw - 3))
            p.fillRect(px, y + 1, 3, h - 2, QColor("#f8fafc"))

        # Numeric dB readout
        p.setPen(QColor("#f87171") if db > -6.0 else QColor("#cbd5e1"))
        txt = f"{db:+.0f}dB" if db > -59.5 else "-∞ dB"
        p.drawText(bx + bw + 6, y + h - 1, txt)

    def paintEvent(self, event) -> None:  # type: ignore
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()

        p.fillRect(0, 0, w, h, QColor("#161922"))
        p.setPen(QPen(QColor("#2d3343"), 1))
        p.drawRoundedRect(0, 0, w - 1, h - 1, 6, 6)

        font_sm = QFont("Consolas", 8, QFont.Bold)
        p.setFont(font_sm)

        # L & R Bars
        self._draw_channel_bar(p, 8, 6, w - 16, 12, self._left_db, self._peak_l_db, "L")
        self._draw_channel_bar(p, 8, 22, w - 16, 12, self._right_db, self._peak_r_db, "R")

        # Bottom telemetry strip: Band energies + CLIP LED + Source tag
        y_bot = 40
        items = [
            ("DRUM", float(self._bands.get("drum", 0.0)), "#38bdf8"),
            ("VOCAL", float(self._bands.get("vocal", 0.0)), "#4ade80"),
            ("SOLO", float(self._bands.get("guitar", 0.0)), "#fb923c"),
        ]
        cx = 10
        for name, val, hex_col in items:
            p.setPen(QColor("#94a3b8"))
            p.drawText(cx, y_bot + 11, name)
            mx = cx + 40
            mw = 48
            p.fillRect(mx, y_bot + 3, mw, 8, QColor("#0f1218"))
            p.fillRect(mx, y_bot + 3, int(mw * max(0.0, min(1.0, val))), 8, QColor(hex_col))
            cx += 98

        # Clip LED
        clip_col = QColor("#dc2626") if self._clipping else QColor("#252a36")
        p.fillRect(w - 50, y_bot + 1, 42, 13, clip_col)
        p.setPen(QColor("#ffffff") if self._clipping else QColor("#64748b"))
        p.drawText(w - 44, y_bot + 11, "CLIP")

        # Source tag in remaining space
        if cx + 20 < w - 58:
            p.setPen(QColor("#60a5fa"))
            p.drawText(cx, y_bot + 11, self._source_tag[:22])
