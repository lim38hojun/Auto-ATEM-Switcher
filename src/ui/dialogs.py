"""
Broadcast Studio Dialogs (`src/ui/dialogs.py`).

Includes:
  - `DependencyInstallDialog`: One-click pip inspector & installer (`PyATEMMax`, `sounddevice`, `obsws-python`, etc.)
  - `ConnectionGuideDialog`: Complete ATEM Mini Pro + OBS / vMix + Band Audio Routing setup guide
  - `ATEMVerificationDialog`: Formal DirectShow/WMI hardware video & audio discovery + Active Tally loopback test
  - `ShortcutHelpDialog`: Live PD Keyboard Shortcut reference card
"""

from __future__ import annotations

from typing import List

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QFont, QTextCursor
from PyQt5.QtWidgets import (
    QApplication,
    QDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from src.atem.verifier import ATEMSignalVerifier
from src.capture.audio_ingestor import discover_audio_input_devices
from src.capture.device_manager import WindowsDeviceManager
from src.capture.ingestor import MultiCamIngestor
from src.utils.dependency_manager import DependencyManager


GLOBAL_SCROLLBAR_CSS = """
QScrollBar:vertical {
    background-color: #14161b;
    width: 11px;
    margin: 0px;
    border: 1px solid #282c37;
    border-radius: 5px;
}
QScrollBar::handle:vertical {
    background-color: #475569;
    min-height: 28px;
    border-radius: 4px;
    margin: 1px;
}
QScrollBar::handle:vertical:hover {
    background-color: #60a5fa;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
    width: 0px;
    border: none;
    background: none;
    subcontrol-origin: margin;
}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    background: none;
}
QScrollBar:horizontal {
    background-color: #14161b;
    height: 11px;
    margin: 0px;
    border: 1px solid #282c37;
    border-radius: 5px;
}
QScrollBar::handle:horizontal {
    background-color: #475569;
    min-width: 28px;
    border-radius: 4px;
    margin: 1px;
}
QScrollBar::handle:horizontal:hover {
    background-color: #60a5fa;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0px;
    height: 0px;
    border: none;
    background: none;
    subcontrol-origin: margin;
}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {
    background: none;
}
QSlider::groove:horizontal {
    border: 1px solid #323746;
    height: 6px;
    background: #14161b;
    border-radius: 3px;
}
QSlider::sub-page:horizontal {
    background: #3b82f6;
    border-radius: 3px;
}
QSlider::handle:horizontal {
    background: #60a5fa;
    border: 1px solid #eff6ff;
    width: 14px;
    margin: -5px 0;
    border-radius: 7px;
}
QSlider::handle:horizontal:hover {
    background: #93c5fd;
}
"""


def set_text_at_top(text_edit: QTextEdit, content: str) -> None:
    """Sets plain text on `text_edit` and guarantees cursor and scrollbar start strictly at the top (0)."""
    text_edit.setPlainText(content)
    cursor = text_edit.textCursor()
    cursor.movePosition(QTextCursor.Start)
    text_edit.setTextCursor(cursor)
    bar = text_edit.verticalScrollBar()
    bar.setValue(0)
    QTimer.singleShot(0, lambda: bar.setValue(0))


def append_log_preserving_scroll(text_edit: QTextEdit, line: str) -> None:
    """Appends a log line while preserving the user's scroll position when reading earlier entries."""
    bar = text_edit.verticalScrollBar()
    prev_val = bar.value()
    prev_max = bar.maximum()
    was_at_bottom = (prev_max > 0) and (prev_val >= prev_max - 14)

    doc = text_edit.document()
    cursor = QTextCursor(doc)
    cursor.movePosition(QTextCursor.End)
    if doc.characterCount() > 1:
        cursor.insertText("\n" + line)
    else:
        cursor.insertText(line)

    if was_at_bottom:
        bar.setValue(bar.maximum())
    else:
        bar.setValue(prev_val)


class DependencyInstallDialog(QDialog):
    """One-click Pip Package Status & Automatic Installer Dialog."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("📦 필수 및 확장 모듈(PyATEMMax / sounddevice / OBS) 점검")
        self.resize(700, 500)
        self.setStyleSheet(
            """
            QDialog { background-color: #161922; color: #eceff4; font-family: 'Malgun Gothic', sans-serif; }
            QLabel { font-size: 12.5px; }
            QTextEdit { background-color: #0f1218; border: 1px solid #2e3440; border-radius: 6px; padding: 8px; font-family: Consolas, 'Malgun Gothic', monospace; font-size: 12px; color: #e2e8f0; }
            QPushButton { background-color: #2563eb; color: white; border: none; border-radius: 6px; padding: 9px 18px; font-weight: bold; font-size: 12.5px; }
            QPushButton:hover { background-color: #1d4ed8; }
            """
            + GLOBAL_SCROLLBAR_CSS
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        title = QLabel("📦 ATEM · OBS · vMix · 라이브 오디오 DSP 모듈 점검")
        title.setFont(QFont("Malgun Gothic", 14, QFont.Bold))
        title.setStyleSheet("color: #60a5fa;")
        layout.addWidget(title)

        desc = QLabel(
            "ATEM 하드웨어 제어(PyATEMMax), 라이브 오디오 입력(sounddevice), OBS WebSocket(obsws-python) 등 "
            "누락된 모듈을 아래 버튼 한 번으로 자동 설치할 수 있습니다."
        )
        desc.setWordWrap(True)
        desc.setStyleSheet("color: #cbd5e1;")
        layout.addWidget(desc)

        self.txt_status = QTextEdit()
        self.txt_status.setReadOnly(True)
        self.txt_status.setLineWrapMode(QTextEdit.WidgetWidth)
        layout.addWidget(self.txt_status, stretch=1)

        btn_row = QHBoxLayout()
        self.btn_install = QPushButton("⚡ 누락 모듈 지금 자동 설치하기 (pip install)")
        self.btn_install.setStyleSheet("background-color: #16a34a;")
        self.btn_install.clicked.connect(self._run_auto_install)
        btn_row.addWidget(self.btn_install)

        btn_close = QPushButton("닫기")
        btn_close.setStyleSheet("background-color: #475569;")
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)
        layout.addLayout(btn_row)

        self._refresh_status()

    def showEvent(self, event) -> None:  # type: ignore
        super().showEvent(event)
        self.txt_status.verticalScrollBar().setValue(0)

    def _refresh_status(self) -> None:
        pkgs = DependencyManager.check_all_packages()
        missing = [p.pip_name for p in pkgs if not p.installed]

        lines: List[str] = ["[방송 제어 & 오디오 DSP 패키지 설치 현황]\n"]
        for p in pkgs:
            mark = "✅ 설치 완료" if p.installed else "⚪ 미설치 (원클릭 설치 가능)"
            lines.append(f"• {p.pip_name} ({mark} | 버전: {p.version})\n   ↳ 역할: {p.description_kr}\n")

        if not missing:
            lines.append("🎉 모든 핵심 및 확장 방송 모듈이 완벽하게 준비되어 있습니다!")
            self.btn_install.setText("✅ 모든 모듈 준비 완료 (재점검)")
            self.btn_install.setStyleSheet("background-color: #2563eb;")
        else:
            lines.append(f"ℹ️ 미설치 항목: {', '.join(missing)}")
            self.btn_install.setText(f"⚡ 미설치 모듈({', '.join(missing)}) 자동 설치하기")
            self.btn_install.setStyleSheet("background-color: #16a34a;")

        set_text_at_top(self.txt_status, "\n".join(lines))

    def _run_auto_install(self) -> None:
        missing = [p.pip_name for p in DependencyManager.get_missing_packages()]
        target_list = missing if missing else ["PyATEMMax"]
        append_log_preserving_scroll(
            self.txt_status, f"\n⏳ 자동 설치 중: pip install {' '.join(target_list)} ...\n"
        )
        QApplication.processEvents()
        _ok, out_log = DependencyManager.install_packages(target_list)
        self._refresh_status()
        append_log_preserving_scroll(self.txt_status, "\n[pip 실행 상세 로그]\n" + out_log)


class ConnectionGuideDialog(QDialog):
    """Comprehensive ATEM Mini Pro + OBS / vMix + Band Concert Audio Routing Guide."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("❓ ATEM · OBS · vMix 영상 & 밴드 공연 오디오 연결 가이드")
        self.resize(780, 580)
        self.setStyleSheet(
            """
            QDialog { background-color: #161922; color: #eceff4; font-family: 'Malgun Gothic', sans-serif; }
            QScrollArea { border: none; background-color: transparent; }
            QGroupBox { background-color: #1f2430; border: 1px solid #333b4d; border-radius: 8px; margin-top: 10px; padding: 14px; font-weight: bold; color: #60a5fa; font-size: 13px; }
            QLabel { font-size: 12.5px; color: #e2e8f0; }
            QPushButton { background-color: #2563eb; color: white; border: none; border-radius: 6px; padding: 8px 20px; font-weight: bold; }
            """
            + GLOBAL_SCROLLBAR_CSS
        )
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 14)
        outer.setSpacing(10)

        header = QLabel("🎥 프로 밴드공연: ATEM Mini Pro + OBS / vMix 영상·오디오 완벽 연동 안내")
        header.setFont(QFont("Malgun Gothic", 14, QFont.Bold))
        header.setStyleSheet("color: #60a5fa;")
        outer.addWidget(header)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        content = QWidget()
        c_layout = QVBoxLayout(content)
        c_layout.setContentsMargins(4, 4, 12, 4)
        c_layout.setSpacing(10)

        steps = [
            (
                "1. OBS / vMix와 ATEM Mini Pro 동시 병행 배선 (가장 추천하는 현업 표준)",
                "• ATEM USB-C → PC 연결: OBS 또는 vMix에서 'Blackmagic Design' 웹캠/오디오 소스로 인식(최종 송출·녹화·자막 담당).\n"
                "• ATEM HDMI OUT (Multiview 10분할 모드) → USB 3.0 HDMI 캡처보드 → 본 AI 디렉터 앱에서 4개 카메라 자동 크롭 분석.\n"
                "• ATEM 이더넷(LAN) → 공유기/PC: 본 앱이 UDP 9910(PyATEMMax)으로 ATEM 본체에 CUT / MIX / T-Bar / PiP / DSK 명령을 전송합니다.",
            ),
            (
                "2. 밴드 공연 오디오 라우팅 (중요: AFV는 끄고 FOH 마스터 오디오 고정!)",
                "• 방송 송출음: 공연장 FOH 콘솔 메인 아웃(Line Out)을 ATEM Mic 1/2 또는 메인 오디오 인터페이스에 연결하세요. (카메라별 마이크 AFV는 컷마다 음색이 튀므로 밴드 공연에서는 꺼두는 것이 정석입니다.)\n"
                "• AI 분석용 오디오 경로 1 (간편): ATEM HDMI 멀티뷰 캡처보드의 USB 오디오 입력을 [🎙️ 오디오] 탭에서 선택하면 추가 배선 없이 실시간 BPM·비트·보컬·솔로를 분석합니다.\n"
                "• AI 분석용 오디오 경로 2 (프로 멀티트랙): FOH 믹서/오디오 인터페이스(ASIO 4~16ch)를 연결하고 Ch1-2=드럼, Ch3=보컬, Ch4=기타로 매핑하면 99% 정확도로 솔로 카메라를 자동 전환합니다.",
            ),
            (
                "3. OBS Studio / vMix 직접 스위칭 모드 (ATEM 없이 또는 미러링 사용 시)",
                "• vMix: 설정 → Web Controller 활성화(기본 포트 8088) 후 [🔌 스위처] 탭에서 'vMix 연결'을 누르면 Cut / Fade / Wipe / Slide / Tally 동기화가 작동합니다.\n"
                "• OBS Studio: 도구 → WebSocket 서버 설정(포트 4455)을 켜고, OBS 씬 이름을 'Cam 1' ~ 'Cam 4'로 맞춘 뒤 연결하세요.",
            ),
            (
                "4. 실전 리허설 팁: Dry-Run 모드 & 카메라 역할(Role) 지정",
                "• 각 카메라 카드 상단에서 역할(전체 풀샷 WIDE / 보컬 VOCAL / 기타 솔로 / 드럼 / 무빙)을 지정하면 보컬 클로즈업 편향을 막고 진짜 방송 PD처럼 연출합니다.\n"
                "• 리허설 중 상단의 [🛡️ Dry-Run]을 켜두면 ATEM 본체에 실제 전환 신호를 보내지 않고 AI 판단과 박자 타이밍만 안전하게 검증할 수 있습니다.",
            ),
        ]

        for step_title, step_body in steps:
            box = QGroupBox(step_title)
            bl = QVBoxLayout(box)
            lbl = QLabel(step_body)
            lbl.setWordWrap(True)
            lbl.setStyleSheet("line-height: 1.55; padding-top: 2px;")
            bl.addWidget(lbl)
            c_layout.addWidget(box)

        c_layout.addStretch()
        self.scroll.setWidget(content)
        outer.addWidget(self.scroll, stretch=1)

        btn_close = QPushButton("확인 (창 닫기)")
        btn_close.clicked.connect(self.accept)
        outer.addWidget(btn_close, alignment=Qt.AlignRight)

    def showEvent(self, event) -> None:  # type: ignore
        super().showEvent(event)
        self.scroll.verticalScrollBar().setValue(0)


class ATEMVerificationDialog(QDialog):
    """Formal Video/Audio Device Enumeration & ATEM Active Tally Loopback Diagnostic Dialog."""

    def __init__(self, ingestor: MultiCamIngestor, active_channels: List[int], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ingestor = ingestor
        self.active_channels = active_channels
        self.setWindowTitle("🔬 ATEM 영상·오디오 장치 탐색 & 탈리 루프백 정식 진단")
        self.resize(780, 560)
        self.setStyleSheet(
            """
            QDialog { background-color: #161922; color: #eceff4; font-family: 'Malgun Gothic', sans-serif; }
            QTextEdit { background-color: #0f1218; border: 1px solid #2e3440; border-radius: 6px; padding: 10px; font-family: Consolas, 'Malgun Gothic', monospace; font-size: 12px; color: #e2e8f0; }
            QPushButton { background-color: #2563eb; color: white; border: none; border-radius: 6px; padding: 8px 16px; font-weight: bold; }
            """
            + GLOBAL_SCROLLBAR_CSS
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        header = QLabel("🔬 비디오/오디오 캡처 장비 탐색 & ATEM 멀티뷰 수신 정식 진단")
        header.setFont(QFont("Malgun Gothic", 14, QFont.Bold))
        header.setStyleSheet("color: #60a5fa;")
        layout.addWidget(header)

        self.report_box = QTextEdit()
        self.report_box.setReadOnly(True)
        self.report_box.setLineWrapMode(QTextEdit.WidgetWidth)
        layout.addWidget(self.report_box, stretch=1)

        btn_row = QHBoxLayout()
        btn_rerun = QPushButton("🔄 정식 장비 탐색 & 진단 다시 실행")
        btn_rerun.clicked.connect(self.run_diagnostics)
        btn_row.addWidget(btn_rerun)

        btn_close = QPushButton("닫기")
        btn_close.setStyleSheet("background-color: #475569;")
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)
        layout.addLayout(btn_row)

        self.run_diagnostics()

    def showEvent(self, event) -> None:  # type: ignore
        super().showEvent(event)
        self.report_box.verticalScrollBar().setValue(0)

    def run_diagnostics(self) -> None:
        lines: List[str] = []
        lines.append("■ 1단계: Windows DirectShow / WMI 비디오 캡처 장치 탐색")
        lines.append("-" * 68)
        devices = WindowsDeviceManager.discover_all_video_devices(max_probe=5)
        if not devices:
            lines.append("• 현재 연결된 외부 USB 캡처보드/웹캠이 없습니다.")
        else:
            for d in devices:
                avail = "사용 가능" if d.is_available else "다른 앱(OBS 등)에서 점유 중"
                lines.append(f"• 비디오 #{d.index}: {d.friendly_name} ({d.resolution}, {d.fps}fps) [{avail}]")
                lines.append(f"  ↳ {d.role_label_kr}")

        lines.append("\n■ 2단계: 오디오 입력 장치 탐색 (WASAPI / ASIO / DirectShow)")
        lines.append("-" * 68)
        audio_devs = discover_audio_input_devices()
        if not audio_devs:
            lines.append("• 탐지된 라이브 오디오 입력 장치가 없습니다 (MP4 실음원 동기 모드는 정상 작동).")
        else:
            for ad in audio_devs[:10]:
                lines.append(f"• 오디오 #{ad.index}: {ad.name} [{ad.hostapi} | {ad.max_input_channels}ch | {int(ad.default_samplerate)}Hz]")
                lines.append(f"  ↳ {ad.role_hint_kr}")

        lines.append("\n■ 3단계: ATEM 멀티뷰 카메라(1~4번) 분리 & 능동형 탈리 루프백 검증")
        lines.append("-" * 68)
        ver = ATEMSignalVerifier.run_full_verification(self.ingestor, self.active_channels)
        lines.append(f"• 기준 해상도: {ver['multiview_resolution']} | 활성 카메라: {ver['active_camera_count']}대 | 검증 시간: {ver['total_verification_ms']}ms\n")

        for s in ver["slots"]:
            pvw_ok = "통과(#00FF00)" if s["green_tally_detected_on_pvw"] else "미검출"
            pgm_ok = "통과(#FF0000)" if s["red_tally_detected_on_pgm"] else "미검출"
            lines.append(f"▶ [{s['cam_id']}번 카메라] {s['source_desc']}")
            lines.append(f"   - 해상도: {s['resolution']} | PVW 탈리: {pvw_ok} | PGM 탈리: {pgm_ok}")
            lines.append(f"   - 판정: {s['verdict_kr']}\n")

        set_text_at_top(self.report_box, "\n".join(lines))


class ShortcutHelpDialog(QDialog):
    """Broadcast PD Keyboard Shortcuts Quick Reference."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("⌨️ 라이브 방송 디렉터 단축키 안내")
        self.resize(460, 340)
        self.setStyleSheet(
            """
            QDialog { background-color: #161922; color: #eceff4; font-family: 'Malgun Gothic', sans-serif; }
            QLabel { font-size: 12.5px; color: #e2e8f0; }
            QPushButton { background-color: #2563eb; color: white; border: none; border-radius: 6px; padding: 7px 18px; font-weight: bold; }
            """
        )
        v = QVBoxLayout(self)
        v.setContentsMargins(18, 16, 18, 16)
        v.setSpacing(10)

        h = QLabel("⌨️ 프로 PD 즉시 개입 키보드 단축키")
        h.setFont(QFont("Malgun Gothic", 14, QFont.Bold))
        h.setStyleSheet("color: #60a5fa;")
        v.addWidget(h)

        body = QLabel(
            "• [1] ~ [4]          : 다음 대기 화면(Preview) 카메라 선택\n"
            "• [Ctrl + 1] ~ [4]   : 해당 카메라로 방송 화면(Program) 즉시 CUT\n"
            "• [Space]            : 즉각 CUT 전환 (Preview ➔ Program)\n"
            "• [Enter]            : 부드러운 AUTO 전환 (MIX / DIP / WIPE / DVE)\n"
            "• [A]                : AI 자동 연출 켜기 / 일시정지 토글\n"
            "• [L]                : 현재 송출 카메라 핀 고정(Lock) / 해제\n"
            "• [H]                : Program 모니터 Clean Feed ↔ AI HUD 오버레이 토글\n"
            "• [F]                : Fade-to-Black (FTB) 부드러운 암전 토글\n"
            "• 카메라 화면 클릭   : 해당 카메라 Preview 선택 (더블클릭: 즉시 CUT)"
        )
        body.setStyleSheet("font-family: Consolas, 'Malgun Gothic', monospace; line-height: 1.7;")
        v.addWidget(body)
        v.addStretch()

        btn = QPushButton("닫기")
        btn.clicked.connect(self.accept)
        v.addWidget(btn, alignment=Qt.AlignRight)
