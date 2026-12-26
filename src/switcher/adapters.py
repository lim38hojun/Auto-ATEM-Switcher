"""
Multi-Platform Broadcast Switcher Adapters (`src/switcher/adapters.py`).

Unifies three live broadcast production switchers behind a single interface (`UnifiedSwitcherHub`):
  1. **Blackmagic ATEM Mini Pro** (`ATEMController` via `PyATEMMax` UDP 9910) — Primary Hardware
  2. **vMix** (`VMixHTTPAdapter` via official HTTP/XML API `http://<host>:8088/api/`)
  3. **OBS Studio** (`OBSWebSocketAdapter` via `obs-websocket` v5 `obsws-python`)

Allows the AI Broadcast Director to drive ATEM directly, drive vMix/OBS directly when cameras are
ingested into those platforms, or mirror ATEM + OBS/vMix simultaneously with Dry-Run rehearsal safety.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from typing import Dict, Optional, Tuple

from src.atem.controller import ATEMController, ATEMStatus


@dataclass
class ExternalAdapterStatus:
    platform: str  # "VMIX" | "OBS"
    connected: bool
    endpoint: str
    program_input: int
    preview_input: int
    last_command: str

    def to_dict(self) -> Dict:
        return asdict(self)


class VMixHTTPAdapter:
    """
    Official vMix HTTP/XML API Controller (`http://<host>:8088/api/`).
    Supports Cut, Fade/Merge/Wipe/Slide transitions, PreviewInput, FadeToBlack, and XML Tally polling.
    """

    STYLE_TO_VMIX = {
        "CUT": "CutDirect",
        "MIX": "Fade",
        "DIP": "Fade",
        "WIPE": "Wipe",
        "DVE": "Slide",
    }

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8088,
        input_map: Optional[Dict[int, int]] = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.input_map: Dict[int, int] = input_map or {1: 1, 2: 2, 3: 3, 4: 4}
        self.connected: bool = False
        self.program_input: int = 1
        self.preview_input: int = 2
        self.last_command: str = "vMix Standby (Not Connected)"

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}/api/"

    def connect(self, host: str = "127.0.0.1", port: int = 8088) -> bool:
        self.host = host.strip() or "127.0.0.1"
        self.port = int(port)
        tally = self.poll_tally()
        if tally is not None:
            self.connected = True
            self.program_input, self.preview_input = tally
            self.last_command = f"CONNECTED vMix @ {self.host}:{self.port}"
            return True
        self.connected = False
        self.last_command = f"vMix unreachable @ {self.host}:{self.port}"
        return False

    def poll_tally(self) -> Optional[Tuple[int, int]]:
        """Polls vMix XML state (`/api/`) and returns `(active_input, preview_input)`."""
        try:
            import requests  # type: ignore

            resp = requests.get(self.base_url, timeout=0.6)
            if resp.status_code != 200:
                return None
            root = ET.fromstring(resp.text)
            active_el = root.find("active")
            preview_el = root.find("preview")
            pgm = int(active_el.text) if (active_el is not None and active_el.text) else self.program_input
            pvw = int(preview_el.text) if (preview_el is not None and preview_el.text) else self.preview_input
            return pgm, pvw
        except Exception:
            return None

    def _send_func(self, func: str, input_num: Optional[int] = None, duration_ms: Optional[int] = None) -> bool:
        params: Dict[str, str] = {"Function": func}
        if input_num is not None:
            params["Input"] = str(input_num)
        if duration_ms is not None:
            params["Duration"] = str(int(duration_ms))
        try:
            import requests  # type: ignore

            resp = requests.get(self.base_url, params=params, timeout=0.5)
            return resp.status_code == 200
        except Exception:
            self.connected = False
            return False

    def sync_bus(
        self,
        program_cam: int,
        preview_cam: int,
        switched: bool = False,
        style: str = "CUT",
        duration_sec: float = 0.7,
        dry_run: bool = False,
    ) -> ExternalAdapterStatus:
        pvw_in = self.input_map.get(preview_cam, preview_cam)
        pgm_in = self.input_map.get(program_cam, program_cam)
        self.preview_input = preview_cam

        if switched or program_cam != self.program_input:
            self.program_input = program_cam
            vmix_fn = self.STYLE_TO_VMIX.get(style.upper(), "Fade")
            dur_ms = int(round(duration_sec * 1000.0))
            prefix = "[DRY-RUN] " if dry_run else ""
            self.last_command = f"{prefix}vMix {vmix_fn} -> Input {pgm_in} ({dur_ms}ms)"
            if self.connected and not dry_run:
                self._send_func(vmix_fn, input_num=pgm_in, duration_ms=(None if vmix_fn == "CutDirect" else dur_ms))
                self._send_func("PreviewInput", input_num=pvw_in)
        elif self.connected and not dry_run:
            self._send_func("PreviewInput", input_num=pvw_in)

        return self.get_status()

    def toggle_ftb(self, dry_run: bool = False) -> ExternalAdapterStatus:
        self.last_command = f"{'[DRY-RUN] ' if dry_run else ''}vMix FadeToBlack"
        if self.connected and not dry_run:
            self._send_func("FadeToBlack")
        return self.get_status()

    def get_status(self) -> ExternalAdapterStatus:
        return ExternalAdapterStatus(
            platform="VMIX",
            connected=self.connected,
            endpoint=f"{self.host}:{self.port}",
            program_input=self.program_input,
            preview_input=self.preview_input,
            last_command=self.last_command,
        )


class OBSWebSocketAdapter:
    """
    OBS Studio WebSocket v5 Controller (using `obsws-python` when installed).
    Maps Camera 1..4 to OBS Scene names (`Cam 1`, `Cam 2`, `Cam 3`, `Cam 4`) and triggers
    Studio Mode Preview/Program transitions.
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 4455,
        password: str = "",
        scene_map: Optional[Dict[int, str]] = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.password = password
        self.scene_map: Dict[int, str] = scene_map or {1: "Cam 1", 2: "Cam 2", 3: "Cam 3", 4: "Cam 4"}
        self.connected: bool = False
        self.program_input: int = 1
        self.preview_input: int = 2
        self.last_command: str = "OBS WebSocket Standby (Not Connected)"
        self._client = None

    def connect(self, host: str = "127.0.0.1", port: int = 4455, password: str = "") -> bool:
        self.host = host.strip() or "127.0.0.1"
        self.port = int(port)
        self.password = password
        try:
            import obsws_python as obs  # type: ignore

            client = obs.ReqClient(host=self.host, port=self.port, password=self.password, timeout=1.5)
            client.get_version()
            self._client = client
            self.connected = True
            self.last_command = f"CONNECTED OBS WebSocket v5 @ {self.host}:{self.port}"
            return True
        except ImportError:
            self.connected = False
            self._client = None
            self.last_command = "obsws-python 미설치 ([📦 필수 모듈 설치]에서 설치 가능)"
            return False
        except Exception as exc:
            self.connected = False
            self._client = None
            self.last_command = f"OBS WebSocket 연결 실패 ({exc.__class__.__name__})"
            return False

    def sync_bus(
        self,
        program_cam: int,
        preview_cam: int,
        switched: bool = False,
        style: str = "CUT",
        duration_sec: float = 0.7,
        dry_run: bool = False,
    ) -> ExternalAdapterStatus:
        self.preview_input = preview_cam
        pvw_scene = self.scene_map.get(preview_cam, f"Cam {preview_cam}")
        pgm_scene = self.scene_map.get(program_cam, f"Cam {program_cam}")

        if switched or program_cam != self.program_input:
            self.program_input = program_cam
            prefix = "[DRY-RUN] " if dry_run else ""
            self.last_command = f"{prefix}OBS Switch ({style}) -> Scene '{pgm_scene}'"
            if self.connected and self._client is not None and not dry_run:
                try:
                    self._client.set_current_program_scene(pgm_scene)
                    if hasattr(self._client, "set_current_preview_scene"):
                        self._client.set_current_preview_scene(pvw_scene)
                except Exception:
                    self.connected = False
        elif self.connected and self._client is not None and not dry_run:
            try:
                if hasattr(self._client, "set_current_preview_scene"):
                    self._client.set_current_preview_scene(pvw_scene)
            except Exception:
                pass

        return self.get_status()

    def get_status(self) -> ExternalAdapterStatus:
        return ExternalAdapterStatus(
            platform="OBS",
            connected=self.connected,
            endpoint=f"{self.host}:{self.port}",
            program_input=self.program_input,
            preview_input=self.preview_input,
            last_command=self.last_command,
        )


class UnifiedSwitcherHub:
    """
    Central broadcast switcher router supporting:
      - `"ATEM"` (default: ATEM Mini Pro via PyATEMMax / Mock)
      - `"VMIX"` (vMix HTTP/XML API)
      - `"OBS"`  (OBS Studio WebSocket v5)
      - `"ATEM_OBS"` (ATEM Hardware + OBS Scene Mirroring)
    """

    def __init__(self, atem: Optional[ATEMController] = None) -> None:
        self.atem = atem or ATEMController()
        self.vmix = VMixHTTPAdapter()
        self.obs = OBSWebSocketAdapter()
        self.active_platform: str = "ATEM"  # "ATEM" | "VMIX" | "OBS" | "ATEM_OBS"

    def set_platform(self, platform: str) -> str:
        p = str(platform).upper()
        if p in ("ATEM", "VMIX", "OBS", "ATEM_OBS"):
            self.active_platform = p
        return self.active_platform

    def set_dry_run(self, enabled: bool) -> ATEMStatus:
        return self.atem.set_dry_run(enabled)

    @property
    def dry_run(self) -> bool:
        return self.atem.dry_run

    def sync_bus(
        self,
        program_cam: int,
        preview_cam: int,
        switched: bool = False,
        reason: str = "",
        effective_style: Optional[str] = None,
    ) -> ATEMStatus:
        # Always keep ATEM controller state updated (handles local preview/tally & ATEM HW)
        status = self.atem.sync_switcher_bus(
            program_cam=program_cam,
            preview_cam=preview_cam,
            switched=switched,
            reason=reason,
            effective_style=effective_style,
        )
        style = status.last_executed_style
        dur = status.transition_duration_sec

        if self.active_platform == "VMIX" or self.vmix.connected:
            self.vmix.sync_bus(program_cam, preview_cam, switched=switched, style=style, duration_sec=dur, dry_run=self.dry_run)
        if self.active_platform in ("OBS", "ATEM_OBS") or self.obs.connected:
            self.obs.sync_bus(program_cam, preview_cam, switched=switched, style=style, duration_sec=dur, dry_run=self.dry_run)

        return status

    def poll_external_tally(self) -> Optional[Tuple[int, int]]:
        """Polls active hardware/software switcher for operator-initiated external switches."""
        if self.active_platform in ("ATEM", "ATEM_OBS"):
            self.atem.check_connection_health()
            st = self.atem.poll_hardware_state()
            if st is not None:
                return st[0], st[1]
        elif self.active_platform == "VMIX" and self.vmix.connected:
            return self.vmix.poll_tally()
        return None
