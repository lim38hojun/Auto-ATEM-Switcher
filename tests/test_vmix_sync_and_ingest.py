"""
Tests for vMix Sync Bug Fixes & One-Click 4-Source Import:
  1. Native FPS + Wall-Clock Playback (60fps & 20fps MP4s play at exact 1.0x speed, zero drift!)
  2. vMix `position(ms)` External Clock Slave-Lock Synchronization
  3. vMix HTTP Adapter: Zero 30Hz PreviewInput Flooding (change-only HTTP dispatch!)
  4. vMix XML `<inputs>` Parsing, Non-1..4 Auto-Mapping, and Reverse Tally Mapping
  5. vMix 2x2 Quad Multiview Cropping (`VMIX_2X2_ROIS`)
  6. `.vmix` Preset XML Video Path Auto-Extraction (`parse_vmix_preset_video_paths`)
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import cv2
import numpy as np

from src.capture.ingestor import (
    MultiCamIngestor,
    crop_vmix_2x2_frame,
    parse_vmix_preset_video_paths,
)
from src.switcher.adapters import UnifiedSwitcherHub, VMixHTTPAdapter


def _write_numbered_mp4(path: Path, fps: float, num_frames: int, size: tuple[int, int] = (320, 180)) -> None:
    """Creates a synthetic MP4 where pixel `(10, 10)` encodes the exact frame index (for exact sync verification)."""
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(path), fourcc, fps, size)
    for i in range(num_frames):
        # Encode frame index cleanly into uniform brightness (survives lossy mp4v compression cleanly)
        val = int(min(250, 20 + i * 3))
        frame = np.full((size[1], size[0], 3), val, dtype=np.uint8)
        writer.write(frame)
    writer.release()


def test_wall_clock_native_fps_sync_eliminates_60fps_slowmo_and_20fps_fastforward(tmp_path: Path) -> None:
    p60 = tmp_path / "cam_60fps.mp4"
    p20 = tmp_path / "cam_20fps.mp4"
    _write_numbered_mp4(p60, fps=60.0, num_frames=60)  # 1.0 second @ 60fps
    _write_numbered_mp4(p20, fps=20.0, num_frames=20)  # 1.0 second @ 20fps

    ing = MultiCamIngestor(mode="black_standby", allow_synthetic_fallback=False)
    ing.bind_camera_slot(1, "video_file", file_path=str(p60))
    ing.bind_camera_slot(2, "video_file", file_path=str(p20))

    # At wall_time = 0.50s:
    #   60fps video MUST be at frame ~30 (NOT frame 15!)
    #   20fps video MUST be at frame ~10 (NOT frame 15!)
    ing.read_next(wall_time_sec=0.0)
    ing.read_next(wall_time_sec=0.50)

    assert abs(ing._slot_file_cur_idx[1] - 30) <= 1, f"60fps drifted: got idx {ing._slot_file_cur_idx[1]}"
    assert abs(ing._slot_file_cur_idx[2] - 10) <= 1, f"20fps drifted: got idx {ing._slot_file_cur_idx[2]}"

    # Now test vMix external `position(ms)` slave lock override:
    # vMix reports Cam 1 at 750ms (frame 45) and Cam 2 at 250ms (frame 5)
    ing.read_next(wall_time_sec=0.53, external_positions_ms={1: 750.0, 2: 250.0})
    assert abs(ing._slot_file_cur_idx[1] - 45) <= 1
    assert abs(ing._slot_file_cur_idx[2] - 5) <= 1

    # PLL negative-delta hold check:
    # If vMix's next 4Hz XML poll lands 2 frames BEHIND our current index (delta = -2),
    # ingestor MUST hold cached frame instead of firing heavy cap.set(CAP_PROP_POS_FRAMES)!
    cur_c1 = ing._slot_file_cur_idx[1]
    spy_cap = ing._slot_file_caps[1]
    orig_set = spy_cap.set
    set_calls = []

    class _CapProxy:
        def __init__(self, inner):
            self._inner = inner
        def set(self, prop, val):
            set_calls.append((prop, val))
            return self._inner.set(prop, val)
        def __getattr__(self, name):
            return getattr(self._inner, name)

    ing._slot_file_caps[1] = _CapProxy(spy_cap)  # type: ignore
    # Slightly behind by 2 frames (~33ms at 60fps) -> should hold cached frame with ZERO cap.set calls!
    behind_ms = max(0.0, (cur_c1 - 2) * (1000.0 / 60.0))
    ing.read_next(wall_time_sec=0.56, external_positions_ms={1: behind_ms, 2: 250.0})
    assert len(set_calls) == 0, f"Unexpected keyframe seek on small negative delta: {set_calls}"
    assert ing._slot_file_cur_idx[1] == cur_c1

    # Large backward scrub (e.g. user dragged vMix timeline back to 100ms, delta << -5) -> MUST seek immediately!
    ing.read_next(wall_time_sec=0.59, external_positions_ms={1: 100.0, 2: 250.0})
    assert len(set_calls) >= 1, "Expected backward timeline scrub to trigger cap.set seek!"
    assert abs(ing._slot_file_cur_idx[1] - 6) <= 1
    ing._slot_file_caps[1] = spy_cap
    ing.close()


def test_vmix_cam1_master_clock_broadcasts_timeline_scrub_to_all_4_cams() -> None:
    xml_data = """<vmix>
      <inputs>
        <input key="k1" number="1" type="Video" title="Cam1.mp4" state="Running" position="32000" duration="60000">Cam1.mp4</input>
        <input key="k2" number="2" type="Video" title="Cam2.mp4" state="Running" position="10000" duration="60000">Cam2.mp4</input>
        <input key="k3" number="3" type="Video" title="Cam3.mp4" state="Running" position="10000" duration="60000">Cam3.mp4</input>
        <input key="k4" number="4" type="Video" title="Cam4.mp4" state="Running" position="10000" duration="60000">Cam4.mp4</input>
      </inputs>
      <active>1</active>
      <preview>2</preview>
    </vmix>"""

    adapter = VMixHTTPAdapter()
    mock_sess = MagicMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.text = xml_data
    mock_sess.get.return_value = mock_resp
    adapter._session = mock_sess

    assert adapter.connect("127.0.0.1", 8088) is True
    adapter.use_cam1_master_clock = True
    base_wall = adapter._last_poll_wall_time
    pos = adapter.get_interpolated_cam_positions_ms(now_wall=base_wall + 0.100)
    # All 4 cameras MUST follow Cam 1's 32100ms master clock!
    for cid in (1, 2, 3, 4):
        assert abs(pos[cid] - 32100.0) < 1.0, f"Cam {cid} did not follow Cam 1 master clock: {pos[cid]}"


def test_vmix_adapter_change_only_preview_no_http_flood_and_xml_automap() -> None:
    sample_xml = """<vmix>
      <version>27.0.0.80</version>
      <inputs>
        <input key="k1" number="1" type="AudioFile" title="BGM.wav" state="Running" position="5000" duration="180000">BGM.wav</input>
        <input key="k2" number="2" type="Capture" title="Cam Wide" state="Running" position="0" duration="0">Cam Wide</input>
        <input key="k3" number="3" type="Title" title="Lower Third" state="Paused" position="0" duration="0">Lower Third</input>
        <input key="k4" number="4" type="Video" title="Vocal.mp4" state="Running" position="12500" duration="60000">Vocal.mp4</input>
        <input key="k5" number="5" type="Video" title="Guitar.mp4" state="Running" position="12520" duration="60000">Guitar.mp4</input>
        <input key="k6" number="6" type="NDI" title="Drum NDI" state="Running" position="0" duration="0">Drum NDI</input>
      </inputs>
      <active>4</active>
      <preview>5</preview>
    </vmix>"""

    adapter = VMixHTTPAdapter(host="127.0.0.1", port=8088)
    mock_sess = MagicMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.text = sample_xml
    mock_sess.get.return_value = mock_resp
    adapter._session = mock_sess

    # 1. Connect & auto-map 4 real video inputs (skips AudioFile #1 and Title #3!)
    assert adapter.connect("127.0.0.1", 8088) is True
    mapped = adapter.auto_map_four_video_inputs()
    assert [mapped[c].number for c in (1, 2, 3, 4)] == [2, 4, 5, 6]
    assert adapter.input_map == {1: 2, 2: 4, 3: 5, 4: 6}

    # 2. Reverse tally mapping: vMix active=4 -> Cam 2, preview=5 -> Cam 3
    st = adapter.poll_state()
    assert st is not None
    assert st["program_cam"] == 2
    assert st["preview_cam"] == 3
    assert st["cam_positions_ms"][2] == 12500.0
    assert st["cam_positions_ms"][3] == 12520.0

    # 3. Change-only PreviewInput: 30 consecutive frames with same preview must fire ONLY ONCE!
    mock_sess.get.reset_mock()
    for _ in range(30):
        adapter.sync_bus(program_cam=2, preview_cam=3, switched=False, style="CUT", dry_run=False)
    assert mock_sess.get.call_count == 1, f"HTTP Preview flood! Expected 1 call, got {mock_sess.get.call_count}"

    # Changing preview to Cam 4 sends 1 more call
    adapter.sync_bus(program_cam=2, preview_cam=4, switched=False, style="CUT", dry_run=False)
    assert mock_sess.get.call_count == 2


def test_vmix_2x2_quad_crop_and_preset_xml_parser(tmp_path: Path) -> None:
    # 1. Build a 1920x1080 2x2 frame with distinct colors per quadrant
    quad = np.zeros((1080, 1920, 3), dtype=np.uint8)
    quad[0:540, 0:960] = (10, 20, 200)      # Cam 1 TL
    quad[0:540, 960:1920] = (20, 200, 10)   # Cam 2 TR
    quad[540:1080, 0:960] = (200, 20, 10)   # Cam 3 BL
    quad[540:1080, 960:1920] = (180, 180, 30)  # Cam 4 BR

    cropped = crop_vmix_2x2_frame(quad, target_size=(640, 360))
    assert set(cropped.keys()) == {1, 2, 3, 4}
    assert tuple(cropped[1][100, 100]) == (10, 20, 200)
    assert tuple(cropped[2][100, 100]) == (20, 200, 10)
    assert tuple(cropped[3][100, 100]) == (200, 20, 10)
    assert tuple(cropped[4][100, 100]) == (180, 180, 30)

    # 2. Test `.vmix` preset parser
    v1 = tmp_path / "band_cam1.mp4"
    v2 = tmp_path / "band_cam2.mp4"
    v1.write_bytes(b"fake")
    v2.write_bytes(b"fake")
    preset = tmp_path / "live_concert.vmix"
    preset.write_text(
        f"""<XML>
          <Input Type="Video" Title="Cam1 Wide">{v1}</Input>
          <Input Type="Audio" Title="FOH Audio">C:\\audio.wav</Input>
          <Input Type="Video" Title="Cam2 Vocal">{v2}</Input>
        </XML>""",
        encoding="utf-8",
    )
    parsed = parse_vmix_preset_video_paths(preset)
    assert len(parsed) == 2
    assert parsed[0]["file_path"] == str(v1)
    assert parsed[0]["exists"] == "1"
    assert parsed[1]["file_path"] == str(v2)


def test_atem_platform_does_not_leak_switch_commands_to_connected_vmix() -> None:
    hub = UnifiedSwitcherHub()
    mock_sess = MagicMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.text = "<vmix><inputs></inputs><active>1</active><preview>2</preview></vmix>"
    mock_sess.get.return_value = mock_resp
    hub.vmix._session = mock_sess

    assert hub.vmix.connect("127.0.0.1", 8088) is True
    mock_sess.get.reset_mock()

    # In ATEM mode, switching MUST NOT send any HTTP calls to vMix even though vMix is still connected!
    hub.set_platform("ATEM")
    hub.sync_bus(program_cam=2, preview_cam=1, switched=True, reason="Manual CUT", effective_style="CUT")
    assert mock_sess.get.call_count == 0, "ATEM mode leaked switch command to vMix!"

    # In VMIX mode, switching SHOULD send HTTP calls to vMix
    hub.set_platform("VMIX")
    hub.sync_bus(program_cam=1, preview_cam=2, switched=True, reason="Manual CUT", effective_style="CUT")
    assert mock_sess.get.call_count >= 1

    # Disconnect cleanly resets connected flag
    hub.vmix.disconnect()
    assert hub.vmix.connected is False
