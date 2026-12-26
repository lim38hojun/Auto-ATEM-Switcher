"""
ATEM Mini Pro Switcher Controller (`src/atem/controller.py`).

Supports:
  1. `MockATEMSwitcher`: Full in-memory hardware state simulator (Program/Preview tally,
     Cut / Mix / Dip / Wipe / DVE Auto transitions, T-Bar position, PiP DVE Keyer, DSK, FTB, AFV).
  2. `PyATEMMaxAdapter`: Real Blackmagic Design ATEM Mini Pro hardware socket control over UDP/IP:
       - `execCutME(0)` / `execAutoME(0)` / `setTransitionPosition(0, pos)` (T-Bar 0..10000)
       - `setTransitionStyle(0, "mix" | "dip" | "wipe" | "dVE")` + matching Rate only
       - `setKeyerType(0, 0, "dVE")`, `setKeyerFillSource(0, 0, cam)`, `setKeyerOnAirEnabled(0, 0, enabled)` (PiP)
       - `setDownstreamKeyerOnAir(0, enabled)` (DSK Band Logo / Lower Thirds)
       - `setFadeToBlackRate(0, frames)` + `execFadeToBlackME(0)` (FTB)
       - Bidirectional hardware state polling (`poll_hardware_state()`) for physical ATEM button sync
       - Safe Dry-Run Rehearsal Mode (`dry_run=True` suppresses outgoing hardware commands)
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from typing import Dict, List, Optional, Tuple


@dataclass
class ATEMStatus:
    mode: str  # "mock" | "pyatemmax"
    connected: bool
    atem_ip: str
    program_input: int
    preview_input: int
    transition_style: str  # "AI_AUTO" | "CUT" | "MIX" | "DIP" | "WIPE" | "DVE"
    last_executed_style: str  # "CUT" | "MIX" | "DIP" | "WIPE" | "DVE"
    transition_duration_sec: float
    pip_enabled: bool
    pip_fill_cam: int
    ftb_active: bool
    afv_enabled: bool
    total_switches: int
    last_command: str
    dsk_enabled: bool = False
    tbar_position: float = 0.0
    dry_run: bool = False

    def to_dict(self) -> Dict:
        return asdict(self)


class ATEMController:
    """Unified ATEM Mini Pro controller with bidirectional PyATEMMax hardware protocol & Mock fallback."""

    STYLE_TO_PYATEM = {
        "MIX": "mix",
        "DIP": "dip",
        "WIPE": "wipe",
        "DVE": "dVE",
    }

    def __init__(self, atem_ip: str = "192.168.10.240", prefer_hardware: bool = False) -> None:
        self.atem_ip = atem_ip
        self.mode = "mock"
        self.connected = True
        self.program_input = 1
        self.preview_input = 2
        self.transition_style = "AI_AUTO"
        self.last_executed_style = "CUT"
        self.transition_duration_sec: float = 0.7
        self.pip_enabled: bool = False
        self.pip_fill_cam: int = 2
        self.ftb_active: bool = False
        self.afv_enabled: bool = False
        self.dsk_enabled: bool = False
        self.tbar_position: float = 0.0
        self.dry_run: bool = False
        self.total_switches = 0
        self.last_command = "INIT MockATEMSwitcher Ready"
        self.command_log: List[Dict] = []
        self._hw_switcher = None
        self._transition_end_time: float = 0.0
        self._last_health_check: float = 0.0

        if prefer_hardware:
            self.connect_hardware(atem_ip)

    def set_dry_run(self, enabled: bool) -> ATEMStatus:
        """Enables/disables Dry-Run Rehearsal Mode (logs & simulates without firing real ATEM commands)."""
        self.dry_run = bool(enabled)
        self.last_command = f"DRY_RUN {'ENABLED (Rehearsal Safe Mode)' if self.dry_run else 'DISABLED (LIVE HW Control)'}"
        self._append_cmd_log(self.last_command)
        return self.get_status()

    def connect_hardware(self, atem_ip: str) -> bool:
        """Attempts to connect to a physical ATEM Mini Pro via PyATEMMax; falls back to Mock on failure."""
        self.atem_ip = atem_ip
        try:
            import PyATEMMax  # type: ignore

            switcher = PyATEMMax.ATEMMax()
            switcher.connect(atem_ip)
            if switcher.waitForConnection(infinite=False, timeout=1.5):
                self._hw_switcher = switcher
                self.mode = "pyatemmax"
                self.connected = True
                self.last_command = f"CONNECTED PyATEMMax @ {atem_ip}"
                self.set_transition_style_and_rate(self.transition_style, self.transition_duration_sec)
                return True
        except Exception as exc:
            self.last_command = f"Hardware unreachable ({exc.__class__.__name__}) -> Active MockATEMSwitcher"

        self.mode = "mock"
        self.connected = True
        self._hw_switcher = None
        return False

    def check_connection_health(self, min_interval_sec: float = 3.0) -> bool:
        """Periodically checks hardware UDP connection health and attempts one auto-reconnect if dropped."""
        now = time.time()
        if now - self._last_health_check < min_interval_sec:
            return self.connected
        self._last_health_check = now

        if self._hw_switcher is not None:
            if not getattr(self._hw_switcher, "connected", False):
                self.last_command = "ATEM connection lost — attempting reconnect..."
                self._append_cmd_log(self.last_command)
                self.connect_hardware(self.atem_ip)
            else:
                self.connected = True
        return self.connected

    def poll_hardware_state(self) -> Optional[Tuple[int, int, bool, float]]:
        """
        Bidirectional hardware sync: reads physical ATEM Mini Pro Program/Preview tally,
        in-transition status, and T-Bar position (0.0..1.0). Returns None in mock mode.
        """
        if self._hw_switcher is None or not getattr(self._hw_switcher, "connected", False):
            return None
        try:
            pgm_obj = self._hw_switcher.programInput[0].videoSource
            pvw_obj = self._hw_switcher.previewInput[0].videoSource
            pgm = int(getattr(pgm_obj, "value", pgm_obj))
            pvw = int(getattr(pvw_obj, "value", pvw_obj))
            in_trans = bool(getattr(self._hw_switcher.transition[0], "inTransition", False))
            pos_raw = float(getattr(self._hw_switcher.transition[0], "position", 0))
            pos = max(0.0, min(1.0, pos_raw / 10000.0))
            self.tbar_position = pos
            return pgm, pvw, in_trans, pos
        except Exception:
            return None

    def set_tbar_position(self, pos_0_to_1: float) -> ATEMStatus:
        """Drives ATEM Mini Pro M/E 0 manual T-Bar transition position (`0.0` .. `1.0`)."""
        pos = max(0.0, min(1.0, float(pos_0_to_1)))
        self.tbar_position = round(pos, 3)
        raw_pos = int(round(pos * 10000.0))

        if self._hw_switcher is not None and not self.dry_run:
            try:
                if hasattr(self._hw_switcher, "setTransitionPosition"):
                    self._hw_switcher.setTransitionPosition(0, raw_pos)
            except Exception:
                pass

        self.last_command = f"ATEM T-BAR ME0: {int(pos * 100)}%"
        return self.get_status()

    def set_dsk_enabled(self, enabled: bool) -> ATEMStatus:
        """Toggles ATEM Downstream Keyer 0 (e.g., Band Logo / Song Title Lower Third)."""
        self.dsk_enabled = bool(enabled)
        if self._hw_switcher is not None and not self.dry_run:
            try:
                if hasattr(self._hw_switcher, "setDownstreamKeyerOnAir"):
                    self._hw_switcher.setDownstreamKeyerOnAir(0, self.dsk_enabled)
            except Exception:
                pass
        self.last_command = f"ATEM_DSK0 {'ON AIR' if self.dsk_enabled else 'OFF'}"
        self._append_cmd_log(self.last_command)
        return self.get_status()

    def set_transition_style_and_rate(self, style: str, duration_sec: float = 0.7) -> ATEMStatus:
        """Configures ATEM transition style (`AI_AUTO`, `CUT`, `MIX`, `DIP`, `WIPE`, `DVE`) and duration."""
        valid = {"AI_AUTO", "CUT", "MIX", "DIP", "WIPE", "DVE"}
        self.transition_style = style.upper() if style.upper() in valid else "AI_AUTO"
        self.transition_duration_sec = max(0.2, min(2.5, round(float(duration_sec), 2)))
        frames = max(6, min(75, int(round(self.transition_duration_sec * 30.0))))

        if self._hw_switcher is not None and not self.dry_run:
            try:
                resolved_style = "MIX" if self.transition_style in ("AI_AUTO", "CUT") else self.transition_style
                hw_key = self.STYLE_TO_PYATEM.get(resolved_style, "mix")
                self._hw_switcher.setTransitionStyle(0, hw_key)
                if resolved_style == "MIX":
                    self._hw_switcher.setTransitionMixRate(0, frames)
                elif resolved_style == "DIP":
                    self._hw_switcher.setTransitionDipRate(0, frames)
                elif resolved_style == "WIPE":
                    self._hw_switcher.setTransitionWipeRate(0, frames)
                elif resolved_style == "DVE":
                    self._hw_switcher.setTransitionDVERate(0, frames)
            except Exception:
                pass

        self.last_command = f"SET_TRANSITION style={self.transition_style} rate={self.transition_duration_sec:.1f}s ({frames}f)"
        return self.get_status()

    def set_pip_enabled(self, enabled: bool, fill_cam: Optional[int] = None) -> ATEMStatus:
        """Toggles ATEM Mini Pro Upstream Keyer 0 DVE Picture-in-Picture (PiP) overlay."""
        self.pip_enabled = bool(enabled)
        if fill_cam is not None:
            self.pip_fill_cam = int(fill_cam)
        else:
            self.pip_fill_cam = self.preview_input

        if self._hw_switcher is not None and not self.dry_run:
            try:
                self._hw_switcher.setKeyerType(0, 0, "dVE")
                self._hw_switcher.setKeyerFillSource(0, 0, self.pip_fill_cam)
                self._hw_switcher.setKeyerFlyEnabled(0, 0, True)
                self._hw_switcher.setKeyerOnAirEnabled(0, 0, self.pip_enabled)
            except Exception:
                pass

        self.last_command = f"ATEM_PIP {'ON' if self.pip_enabled else 'OFF'} (Sub Cam {self.pip_fill_cam})"
        self._append_cmd_log(self.last_command)
        return self.get_status()

    def toggle_fade_to_black(self, duration_sec: float = 1.0) -> ATEMStatus:
        """Executes ATEM Mini Pro Fade-to-Black (`execFadeToBlackME(0)`)."""
        self.ftb_active = not self.ftb_active
        frames = max(6, min(75, int(round(duration_sec * 30.0))))

        if self._hw_switcher is not None and not self.dry_run:
            try:
                if hasattr(self._hw_switcher, "setFadeToBlackRate"):
                    self._hw_switcher.setFadeToBlackRate(0, frames)
                self._hw_switcher.execFadeToBlackME(0)
            except Exception:
                pass

        self.last_command = f"ATEM_FTB {'ACTIVE (Fade Out)' if self.ftb_active else 'RELEASED (Fade In)'} ({frames}f)"
        self._append_cmd_log(self.last_command)
        return self.get_status()

    def set_afv_enabled(self, enabled: bool) -> ATEMStatus:
        """
        Toggles Audio-Follow-Video (`afv`) across HDMI inputs 1~4.
        Note: For live band concerts, keep AFV OFF (Master FOH Lock) to prevent audio jumps!
        Note: ATEM Mini Pro uses Fairlight audio internally; PyATEMMax Classic Audio API is guarded safely.
        """
        self.afv_enabled = bool(enabled)
        mix_opt = "afv" if self.afv_enabled else "on"

        if self._hw_switcher is not None and not self.dry_run:
            try:
                for cid in range(1, 5):
                    if hasattr(self._hw_switcher, "setAudioMixerInputMixOption"):
                        self._hw_switcher.setAudioMixerInputMixOption(cid, mix_opt)
            except Exception:
                pass

        self.last_command = f"ATEM_AUDIO_AFV {'ENABLED (afv)' if self.afv_enabled else 'MASTER_LOCK (on)'}"
        self._append_cmd_log(self.last_command)
        return self.get_status()

    def sync_switcher_bus(
        self,
        program_cam: int,
        preview_cam: int,
        switched: bool = False,
        reason: str = "",
        effective_style: Optional[str] = None,
    ) -> ATEMStatus:
        """Updates ATEM Preview/Program buses and executes Cut or Auto (`MIX`/`DIP`/`WIPE`/`DVE`)."""
        self.preview_input = preview_cam
        if self.pip_enabled:
            self.pip_fill_cam = preview_cam

        hw_in_trans = False
        if self._hw_switcher is not None and not self.dry_run:
            try:
                hw_in_trans = bool(getattr(self._hw_switcher.transition[0], "inTransition", False))
            except Exception:
                hw_in_trans = False

        if self._hw_switcher is not None and not self.dry_run and not switched:
            if (not hw_in_trans) and time.time() >= self._transition_end_time:
                try:
                    self._hw_switcher.setPreviewInputVideoSource(0, preview_cam)
                    if self.pip_enabled:
                        self._hw_switcher.setKeyerFillSource(0, 0, preview_cam)
                except Exception:
                    pass

        if switched or program_cam != self.program_input:
            prev_pgm = self.program_input
            self.program_input = program_cam
            self.total_switches += 1

            if self.transition_style == "AI_AUTO":
                exec_style = (effective_style or "MIX").upper()
            else:
                exec_style = self.transition_style

            if exec_style not in ("CUT", "MIX", "DIP", "WIPE", "DVE"):
                exec_style = "CUT"
            self.last_executed_style = exec_style

            frames = max(6, min(75, int(round(self.transition_duration_sec * 30.0))))
            prefix = "[DRY-RUN] " if self.dry_run else ""
            cmd_str = (
                f"{prefix}ATEM {exec_style} ({self.transition_duration_sec:.1f}s) ME0: "
                f"Cam {prev_pgm} -> Cam {program_cam} ({reason})"
                if exec_style != "CUT"
                else f"{prefix}ATEM CUT ME0: Cam {prev_pgm} -> Cam {program_cam} ({reason})"
            )
            self.last_command = cmd_str
            self._append_cmd_log(cmd_str)

            if self._hw_switcher is not None and not self.dry_run:
                try:
                    if exec_style == "CUT":
                        self._hw_switcher.setPreviewInputVideoSource(0, program_cam)
                        self._hw_switcher.execCutME(0)
                        self._hw_switcher.setPreviewInputVideoSource(0, preview_cam)
                    else:
                        hw_key = self.STYLE_TO_PYATEM.get(exec_style, "mix")
                        self._hw_switcher.setTransitionStyle(0, hw_key)
                        if exec_style == "MIX":
                            self._hw_switcher.setTransitionMixRate(0, frames)
                        elif exec_style == "DIP":
                            self._hw_switcher.setTransitionDipRate(0, frames)
                        elif exec_style == "WIPE":
                            self._hw_switcher.setTransitionWipeRate(0, frames)
                        elif exec_style == "DVE":
                            self._hw_switcher.setTransitionDVERate(0, frames)
                        self._hw_switcher.setPreviewInputVideoSource(0, program_cam)
                        self._hw_switcher.execAutoME(0)
                        self._transition_end_time = time.time() + self.transition_duration_sec + 0.08
                except Exception:
                    pass

        return self.get_status()

    def _append_cmd_log(self, cmd_str: str) -> None:
        self.command_log.append(
            {
                "wall_time": round(time.time(), 2),
                "command": cmd_str,
                "program": self.program_input,
                "preview": self.preview_input,
                "style": self.last_executed_style,
            }
        )
        if len(self.command_log) > 80:
            self.command_log = self.command_log[-80:]

    def get_status(self) -> ATEMStatus:
        return ATEMStatus(
            mode=self.mode,
            connected=self.connected,
            atem_ip=self.atem_ip,
            program_input=self.program_input,
            preview_input=self.preview_input,
            transition_style=self.transition_style,
            last_executed_style=self.last_executed_style,
            transition_duration_sec=self.transition_duration_sec,
            pip_enabled=self.pip_enabled,
            pip_fill_cam=self.pip_fill_cam,
            ftb_active=self.ftb_active,
            afv_enabled=self.afv_enabled,
            total_switches=self.total_switches,
            last_command=self.last_command,
            dsk_enabled=self.dsk_enabled,
            tbar_position=self.tbar_position,
            dry_run=self.dry_run,
        )
