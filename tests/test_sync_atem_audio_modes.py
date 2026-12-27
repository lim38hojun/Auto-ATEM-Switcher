"""
Verification Tests for:
  1. vMix Real-Time Clock Interpolation (`Running` smooth advance vs `Paused` freeze)
  2. ATEM Live HDMI Multiview Capture Board Routing (fixes `multiview_crop` ignoring capture card)
  3. 3-Mode Audio Routing (`per_video_follow` + 15ms crossfade / `single_video_lock` / `live_mic`)
  4. Intuitive 3-Mode Audio Tab UI (`QStackedWidget`) & ATEM Capture Device Dropdown Smoke Test
"""

from __future__ import annotations

import math
from unittest.mock import MagicMock

import numpy as np

from src.capture.audio_ingestor import AudioIngestor
from src.capture.ingestor import MultiCamIngestor
from src.switcher.adapters import VMixHTTPAdapter


def _dominant_freq_hz(pcm_stereo: np.ndarray, sr: int = 48000) -> float:
    mono = pcm_stereo[:, 0].astype(np.float32)
    spec = np.abs(np.fft.rfft(mono * np.hanning(len(mono))))
    freqs = np.fft.rfftfreq(len(mono), d=1.0 / float(sr))
    return float(freqs[int(np.argmax(spec))])


def test_vmix_realtime_position_interpolation_running_vs_paused() -> None:
    xml_data = """<vmix>
      <inputs>
        <input key="k1" number="1" type="Video" title="Cam1.mp4" state="Running" position="10000" duration="60000">Cam1.mp4</input>
        <input key="k2" number="2" type="Video" title="Cam2.mp4" state="Paused" position="25000" duration="60000">Cam2.mp4</input>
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
    base_wall = adapter._last_poll_wall_time

    # 120ms after the 4Hz poll:
    #   Cam 1 (Running) MUST smoothly advance to ~10120ms (NO 250ms stair-step stall!)
    #   Cam 2 (Paused)  MUST stay frozen at exactly 25000ms!
    interp = adapter.get_interpolated_cam_positions_ms(now_wall=base_wall + 0.120)
    assert abs(interp[1] - 10120.0) < 1.0, f"Running cam failed smooth interpolation: {interp[1]}"
    assert abs(interp[2] - 25000.0) < 0.1, f"Paused cam should freeze, got: {interp[2]}"
    # Not all paused (Cam 1 is Running) -> Auto-Freeze is False
    assert adapter.is_all_mapped_videos_paused() is False

    # Now simulate ALL mapped videos Paused -> Auto-Freeze MUST return True!
    mock_resp.text = xml_data.replace('state="Running"', 'state="Paused"')
    adapter.poll_state()
    assert adapter.is_all_mapped_videos_paused() is True

    # Test one-click Play / Restart+Play / Pause across all mapped inputs
    mock_sess.get.reset_mock()
    assert adapter.play_all_mapped_inputs(restart=True) is True
    assert mock_sess.get.call_count == 8  # 4 Restart + 4 Play calls
    mock_sess.get.reset_mock()
    assert adapter.pause_all_mapped_inputs() is True
    assert mock_sess.get.call_count == 4  # 4 Pause calls


def test_atem_multiview_live_capture_board_opens_hardware_device() -> None:
    ing = MultiCamIngestor(mode="black_standby", allow_synthetic_fallback=False)

    # Mock `_open_device_cap` & inject a synthetic 1080p frame into `_device_caps[2]`
    opened_calls = []

    def _fake_open(dev_idx: int, want_1080p: bool = False) -> None:
        opened_calls.append((dev_idx, want_1080p))
        fake_cap = MagicMock()
        mv = np.zeros((1080, 1920, 3), dtype=np.uint8)
        mv[546:782, 8:472] = (30, 60, 210)     # Cam 1 ROI
        mv[546:782, 488:952] = (40, 210, 60)   # Cam 2 ROI
        mv[546:782, 968:1432] = (210, 60, 40)  # Cam 3 ROI
        mv[546:782, 1448:1912] = (200, 200, 50)  # Cam 4 ROI
        fake_cap.read.return_value = (True, mv)
        ing._device_caps[dev_idx] = fake_cap

    ing._open_device_cap = _fake_open  # type: ignore

    # Bind Cam 1..4 to `multiview_roi` on hardware capture device #2 (NOT #0!)
    for cid in range(1, 5):
        ing.bind_camera_slot(
            cid, "multiview_roi", device_index=2, device_name="USB3.0 HD Video Capture", multiview_slot=cid
        )

    assert (2, True) in opened_calls, "Expected live ATEM Multiview capture card #2 to open at 1080p!"
    channels, _, _ = ing.read_next()
    assert tuple(channels[1][180, 320]) == (30, 60, 210)
    assert tuple(channels[2][180, 320]) == (40, 210, 60)
    assert tuple(channels[3][180, 320]) == (210, 60, 40)
    assert tuple(channels[4][180, 320]) == (200, 200, 50)
    ing.close()


def test_three_mode_audio_routing_follow_lock_and_live_mic() -> None:
    sr = 48000
    t = np.arange(sr * 2, dtype=np.float32) / float(sr)
    tone_cam1 = 0.5 * np.sin(2.0 * math.pi * 440.0 * t)   # 440 Hz on CAM 1
    tone_cam2 = 0.5 * np.sin(2.0 * math.pi * 1760.0 * t)  # 1760 Hz on CAM 2

    ing = AudioIngestor(sample_rate=sr)
    ing.set_slot_pcm(1, tone_cam1, label="cam1.mp4")
    ing.set_slot_pcm(2, tone_cam2, label="cam2.mp4")
    assert ing.get_slot_audio_status() == {1: True, 2: True, 3: False, 4: False}

    # Mode 1: Follow Active Program Video (`per_video_follow`)
    ing.set_audio_routing_mode("per_video_follow")
    c1 = ing.get_audio_chunk_at(0.5, window_sec=0.064, active_program_cam=1)
    assert c1 is not None
    assert abs(_dominant_freq_hz(c1, sr) - 440.0) < 35.0

    # Switch Program from Cam 1 -> Cam 2: crossfades first 15ms then plays 1760Hz cleanly
    c2_trans = ing.get_audio_chunk_at(0.6, window_sec=0.064, active_program_cam=2)
    assert c2_trans is not None
    # Tail (after 15ms fade) must be pure 1760Hz Cam 2 tone
    assert abs(_dominant_freq_hz(c2_trans[1000:], sr) - 1760.0) < 40.0

    # Mode 2: Single Video Audio Master Lock (`single_video_lock` on CAM 1)
    ing.set_audio_routing_mode("single_video_lock")
    ing.set_locked_audio_cam(1)
    c_locked = ing.get_audio_chunk_at(0.8, window_sec=0.064, active_program_cam=2)
    assert c_locked is not None
    # Even though Program is CAM 2, audio stays locked to CAM 1 (440Hz)!
    assert abs(_dominant_freq_hz(c_locked, sr) - 440.0) < 35.0

    # Lock CAM 2 -> switches locked audio to 1760Hz
    ing.set_locked_audio_cam(2)
    c_locked2 = ing.get_audio_chunk_at(0.8, window_sec=0.064, active_program_cam=1)
    assert c_locked2 is not None
    assert abs(_dominant_freq_hz(c_locked2, sr) - 1760.0) < 35.0

    # Mode 3: Live Mic (`live_mic`) when no live stream opened returns None cleanly (not stale file audio)
    ing.set_audio_routing_mode("live_mic")
    assert ing.get_audio_chunk_at(0.9, window_sec=0.064, active_program_cam=1) is None
    ing.close()


def test_pure_vision_ui_vmix_master_clock_and_atem_capture_selector_smoke() -> None:
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtWidgets import QApplication
    from src.desktop_app import OBSDirectorWindow

    app = QApplication.instance() or QApplication([])
    win = OBSDirectorWindow()

    # Verify Pure-Vision 3-tab UI (no audio tab/VU meter), vMix master clock toggle, platform sync, & ATEM capture selector
    assert win.tabs.count() == 3
    assert not hasattr(win, "aud_mode_stack")
    assert win.worker.audio_ingestor is None
    assert win.cmb_atem_capture is not None
    assert win.chk_vmix_master_clk.isChecked() is True

    # Platform dropdown auto-sync helper
    win._sync_platform_combo_ui("VMIX")
    assert win.cmb_platform.currentData() == "VMIX"
    win._sync_platform_combo_ui("ATEM")
    assert win.cmb_platform.currentData() == "ATEM"

    # Toggle vMix Cam-1 Master Clock option
    win.chk_vmix_master_clk.setChecked(False)
    assert win.chk_vmix_master_clk.isChecked() is False

    win.close()
    assert app is not None
