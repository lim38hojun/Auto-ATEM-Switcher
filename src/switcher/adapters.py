"""
Multi-Platform Broadcast Switcher Adapters (`src/switcher/adapters.py`).

Unifies three live broadcast production switchers behind a single interface (`UnifiedSwitcherHub`):
  1. **Blackmagic ATEM Mini Pro** (`ATEMController` via `PyATEMMax` UDP 9910) — Primary Hardware
  2. **vMix** (`VMixHTTPAdapter` via official HTTP/XML API `http://<host>:8088/api/`):
       - Persistent keep-alive HTTP session + change-only `PreviewInput` dispatch (ZERO 30Hz flooding!)
       - Full `<inputs>` XML parsing (`number`, `key`, `title`, `type`, `state`, `position_ms`, `duration_ms`)
       - Automatic 4-video-input discovery & bidirectional `Cam 1..4 <-> vMix Input` mapping
       - Live per-camera `position_ms` extraction for exact millisecond sync with vMix playback
  3. **OBS Studio** (`OBSWebSocketAdapter` via `obs-websocket` v5 `obsws-python`)
"""

from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from typing import Dict, List, Optional, Tuple

from src.atem.controller import ATEMController, ATEMStatus


VMIX_NON_VIDEO_TYPES = {
    "audio",
    "audiofile",
    "blank",
    "colour",
    "color",
    "title",
    "gt",
    "xaml",
    "callaudio",
}


@dataclass
class VMixInputInfo:
    number: int
    key: str
    input_type: str
    title: str
    state: str  # "Running" | "Paused" | "Completed"
    position_ms: float
    duration_ms: float
    is_video_source: bool

    def to_dict(self) -> Dict:
        return asdict(self)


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
    Supports Cut, Fade/Wipe/Slide transitions, change-only PreviewInput (zero HTTP flood),
    full XML input list discovery, bidirectional input mapping, and live position(ms) sync.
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
        self.input_map: Dict[int, int] = dict(input_map) if input_map else {1: 1, 2: 2, 3: 3, 4: 4}
        self.connected: bool = False
        self.program_input: int = 1
        self.preview_input: int = 2
        self.last_command: str = "vMix Standby (Not Connected)"
        self.discovered_inputs: List[VMixInputInfo] = []
        self.last_cam_positions_ms: Dict[int, float] = {}
        self.last_cam_durations_ms: Dict[int, float] = {}
        self.last_cam_states: Dict[int, str] = {}
        self._last_poll_wall_time: float = 0.0
        # Optional: when True, all 4 cameras follow Cam 1's vMix timeline position (single-slider scrubbing!)
        self.use_cam1_master_clock: bool = False

        # Change-only HTTP dispatch caches (eliminates 30Hz PreviewInput flooding!)
        self._last_sent_preview_input: Optional[int] = None
        self._last_sent_program_input: Optional[int] = None
        self._session = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}/api/"

    def _get_session(self):
        if self._session is None:
            import requests  # type: ignore

            self._session = requests.Session()
        return self._session

    def set_input_map(self, mapping: Dict[int, int]) -> None:
        """Sets `Cam 1..4 -> vMix Input Number` mapping and resets cached preview state."""
        for cid, vmix_num in mapping.items():
            if int(cid) in (1, 2, 3, 4) and int(vmix_num) >= 1:
                self.input_map[int(cid)] = int(vmix_num)
        self._last_sent_preview_input = None

    def vmix_input_to_cam(self, vmix_input_num: int) -> Optional[int]:
        """Reverse-maps a vMix Input number back to our `Cam 1..4` slot."""
        for cid, num in self.input_map.items():
            if num == vmix_input_num:
                return cid
        return vmix_input_num if vmix_input_num in (1, 2, 3, 4) else None

    @staticmethod
    def parse_vmix_xml(xml_text: str) -> Tuple[int, int, List[VMixInputInfo]]:
        """Parses vMix `/api/` XML into `(active_input_num, preview_input_num, inputs_list)`."""
        root = ET.fromstring(xml_text)
        active_el = root.find("active")
        preview_el = root.find("preview")
        pgm = int(active_el.text) if (active_el is not None and active_el.text) else 1
        pvw = int(preview_el.text) if (preview_el is not None and preview_el.text) else 2

        inputs: List[VMixInputInfo] = []
        inputs_node = root.find("inputs")
        if inputs_node is not None:
            for el in inputs_node.findall("input"):
                try:
                    num = int(el.attrib.get("number", "0"))
                except ValueError:
                    continue
                if num <= 0:
                    continue
                key = str(el.attrib.get("key", ""))
                itype = str(el.attrib.get("type", "Unknown"))
                title = str(el.attrib.get("title", "") or (el.text or "")).strip() or f"Input {num}"
                state = str(el.attrib.get("state", "Paused"))
                try:
                    pos_ms = float(el.attrib.get("position", "0"))
                except ValueError:
                    pos_ms = 0.0
                try:
                    dur_ms = float(el.attrib.get("duration", "0"))
                except ValueError:
                    dur_ms = 0.0

                is_vid = itype.lower() not in VMIX_NON_VIDEO_TYPES
                inputs.append(
                    VMixInputInfo(
                        number=num,
                        key=key,
                        input_type=itype,
                        title=title,
                        state=state,
                        position_ms=pos_ms,
                        duration_ms=dur_ms,
                        is_video_source=is_vid,
                    )
                )
        return pgm, pvw, inputs

    def connect(self, host: str = "127.0.0.1", port: int = 8088) -> bool:
        self.host = host.strip() or "127.0.0.1"
        self.port = int(port)
        self._last_sent_preview_input = None
        self._last_sent_program_input = None
        state = self.poll_state()
        if state is not None:
            self.connected = True
            self.program_input = state["program_cam"]
            self.preview_input = state["preview_cam"]
            self.last_command = f"CONNECTED vMix @ {self.host}:{self.port} ({len(self.discovered_inputs)} inputs)"
            return True
        self.connected = False
        self.last_command = f"vMix unreachable @ {self.host}:{self.port}"
        return False

    def disconnect(self) -> None:
        """Cleanly disconnects vMix control and clears cached playback/tally state."""
        self.connected = False
        self._last_sent_preview_input = None
        self._last_sent_program_input = None
        self.last_cam_positions_ms.clear()
        self.last_cam_durations_ms.clear()
        self.last_cam_states.clear()
        self.last_command = "vMix Disconnected"

    def poll_state(self) -> Optional[Dict]:
        """
        Polls vMix `/api/` XML once, updating `discovered_inputs`, per-camera live playback
        positions (`last_cam_positions_ms`), and reverse-mapped Program/Preview cams.
        """
        try:
            sess = self._get_session()
            resp = sess.get(self.base_url, timeout=0.6)
            if resp.status_code != 200:
                return None
            raw_pgm, raw_pvw, inputs = self.parse_vmix_xml(resp.text)
            self.discovered_inputs = inputs

            # Extract live position_ms, duration_ms, and Running/Paused state for each mapped camera slot
            by_num = {inp.number: inp for inp in inputs}
            cam_pos: Dict[int, float] = {}
            cam_dur: Dict[int, float] = {}
            cam_states: Dict[int, str] = {}
            for cid, vmix_num in self.input_map.items():
                info = by_num.get(vmix_num)
                if info is not None and info.duration_ms > 0:
                    cam_pos[cid] = info.position_ms
                    cam_dur[cid] = info.duration_ms
                    cam_states[cid] = info.state
            self.last_cam_positions_ms = cam_pos
            self.last_cam_durations_ms = cam_dur
            self.last_cam_states = cam_states
            self._last_poll_wall_time = time.perf_counter()

            pgm_cam = self.vmix_input_to_cam(raw_pgm) or self.program_input
            pvw_cam = self.vmix_input_to_cam(raw_pvw) or self.preview_input
            self.program_input = pgm_cam
            self.preview_input = pvw_cam
            return {
                "raw_program_input": raw_pgm,
                "raw_preview_input": raw_pvw,
                "program_cam": pgm_cam,
                "preview_cam": pvw_cam,
                "inputs": inputs,
                "cam_positions_ms": cam_pos,
                "cam_states": cam_states,
            }
        except Exception:
            return None

    def get_interpolated_cam_positions_ms(self, now_wall: Optional[float] = None) -> Dict[int, float]:
        """
        Smoothly interpolates vMix `position(ms)` between 4Hz HTTP polls using monotonic wall clock
        so video playback runs smoothly at 30/60fps without 250ms stair-step stuttering, while
        freezing accurately whenever a vMix input's state is `Paused`.
        """
        if not self.last_cam_positions_ms:
            return {}
        now = time.perf_counter() if now_wall is None else float(now_wall)
        dt_ms = max(0.0, min(1500.0, (now - self._last_poll_wall_time) * 1000.0)) if self._last_poll_wall_time > 0 else 0.0
        out: Dict[int, float] = {}
        for cid, base_ms in self.last_cam_positions_ms.items():
            state = self.last_cam_states.get(cid, "Running")
            dur = self.last_cam_durations_ms.get(cid, 0.0)
            if state.lower() == "running":
                pos = base_ms + dt_ms
                if dur > 0.0:
                    pos = pos % dur
                out[cid] = pos
            else:
                out[cid] = base_ms
        if self.use_cam1_master_clock and 1 in out:
            master_ms = out[1]
            for cid in (1, 2, 3, 4):
                out[cid] = master_ms
        return out

    def fetch_inputs(self) -> List[VMixInputInfo]:
        """Refreshes and returns all vMix inputs discovered from `/api/` XML."""
        state = self.poll_state()
        if state is not None:
            return state["inputs"]
        return list(self.discovered_inputs)

    def auto_map_four_video_inputs(self) -> Dict[int, VMixInputInfo]:
        """
        Automatically selects the first up-to-4 video/camera inputs from vMix XML and
        binds them to `Cam 1..4` in `input_map`. Returns `{cam_id: VMixInputInfo}`.
        """
        inputs = self.discovered_inputs or self.fetch_inputs()
        video_inputs = [inp for inp in inputs if inp.is_video_source]
        if not video_inputs:
            video_inputs = list(inputs)

        mapped: Dict[int, VMixInputInfo] = {}
        new_map: Dict[int, int] = dict(self.input_map)
        for idx, inp in enumerate(video_inputs[:4], start=1):
            new_map[idx] = inp.number
            mapped[idx] = inp
        self.set_input_map(new_map)
        return mapped

    def poll_tally(self) -> Optional[Tuple[int, int]]:
        """Polls vMix XML state and returns reverse-mapped `(program_cam, preview_cam)`."""
        state = self.poll_state()
        if state is None:
            return None
        return int(state["program_cam"]), int(state["preview_cam"])

    def _send_func(self, func: str, input_num: Optional[int] = None, duration_ms: Optional[int] = None) -> bool:
        params: Dict[str, str] = {"Function": func}
        if input_num is not None:
            params["Input"] = str(input_num)
        if duration_ms is not None:
            params["Duration"] = str(int(duration_ms))
        try:
            sess = self._get_session()
            resp = sess.get(self.base_url, params=params, timeout=0.5)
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
        """
        Dispatches vMix transitions and **change-only** Preview updates (never floods HTTP
        at 30Hz when Preview has not changed!).
        """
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
                self._last_sent_program_input = pgm_in
                if pvw_in != pgm_in:
                    self._send_func("PreviewInput", input_num=pvw_in)
                    self._last_sent_preview_input = pvw_in
        elif self.connected and not dry_run:
            # CRITICAL SYNC FIX: Only send PreviewInput when Preview ACTUALLY changes!
            if pvw_in != self._last_sent_preview_input:
                self._send_func("PreviewInput", input_num=pvw_in)
                self._last_sent_preview_input = pvw_in

        return self.get_status()

    def is_all_mapped_videos_paused(self) -> bool:
        """
        Returns True when vMix is connected and ALL mapped finite-duration video inputs
        are currently Paused/Completed (not Running), so AI auto-switching freezes cleanly
        until the user hits Play in vMix!
        """
        if not self.connected or not self.last_cam_states:
            return False
        return not any(st.lower() == "running" for st in self.last_cam_states.values())

    def play_all_mapped_inputs(self, restart: bool = False) -> bool:
        """Triggers synchronized Play (or Restart+Play from 0s) on all mapped vMix inputs."""
        if not self.connected:
            return False
        ok_all = True
        for cid in sorted(self.input_map.keys()):
            in_num = self.input_map[cid]
            if restart:
                self._send_func("Restart", input_num=in_num)
            if not self._send_func("Play", input_num=in_num):
                ok_all = False
        self.last_command = f"vMix {'RESTART+PLAY' if restart else 'PLAY'} ALL ({list(self.input_map.values())})"
        return ok_all

    def pause_all_mapped_inputs(self) -> bool:
        """Triggers synchronized Pause on all mapped vMix inputs."""
        if not self.connected:
            return False
        ok_all = True
        for cid in sorted(self.input_map.keys()):
            if not self._send_func("Pause", input_num=self.input_map[cid]):
                ok_all = False
        self.last_command = f"vMix PAUSE ALL ({list(self.input_map.values())})"
        return ok_all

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
    Studio Mode Preview/Program transitions with change-only Preview updates.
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
        self._last_sent_preview_scene: Optional[str] = None

    def connect(self, host: str = "127.0.0.1", port: int = 4455, password: str = "") -> bool:
        self.host = host.strip() or "127.0.0.1"
        self.port = int(port)
        self.password = password
        self._last_sent_preview_scene = None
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

    def disconnect(self) -> None:
        """Cleanly disconnects OBS WebSocket client."""
        if self._client is not None:
            try:
                if hasattr(self._client, "disconnect"):
                    self._client.disconnect()
            except Exception:
                pass
        self._client = None
        self.connected = False
        self._last_sent_preview_scene = None
        self.last_command = "OBS Disconnected"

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
                        self._last_sent_preview_scene = pvw_scene
                except Exception:
                    self.connected = False
        elif self.connected and self._client is not None and not dry_run:
            if pvw_scene != self._last_sent_preview_scene:
                try:
                    if hasattr(self._client, "set_current_preview_scene"):
                        self._client.set_current_preview_scene(pvw_scene)
                        self._last_sent_preview_scene = pvw_scene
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
        status = self.atem.sync_switcher_bus(
            program_cam=program_cam,
            preview_cam=preview_cam,
            switched=switched,
            reason=reason,
            effective_style=effective_style,
        )
        style = status.last_executed_style
        dur = status.transition_duration_sec

        if self.active_platform == "VMIX":
            self.vmix.sync_bus(program_cam, preview_cam, switched=switched, style=style, duration_sec=dur, dry_run=self.dry_run)
        if self.active_platform in ("OBS", "ATEM_OBS"):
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

    def get_external_cam_positions_ms(self) -> Optional[Dict[int, float]]:
        """Returns smoothly interpolated per-camera playback timestamps (ms) from vMix when active & connected."""
        if self.active_platform == "VMIX" and self.vmix.connected and self.vmix.last_cam_positions_ms:
            return self.vmix.get_interpolated_cam_positions_ms()
        return None

    def is_external_playback_paused(self) -> bool:
        """Returns True when vMix is active/connected and all mapped video files are paused."""
        if self.active_platform == "VMIX" and self.vmix.connected and self.vmix.is_all_mapped_videos_paused():
            return True
        return False
