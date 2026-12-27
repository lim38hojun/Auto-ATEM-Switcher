"""
Comprehensive Tests for Pro Band Concert AI Broadcast Director Upgrades:
  1. Real-Time Audio DSP (VU Metering, Clipping, Onset/BPM/Anticipation, Stereo Solo & Multi-Channel ASIO)
  2. Synchronized MP4 Real Audio Ingestion (`AudioIngestor`)
  3. Role-Aware Vision Pipeline (WIDE/VOCAL/INSTRUMENT/DRUM, Strobe-Invariant Motion, Panning & Settling)
  4. Pro Broadcast Grammar State Machine (Energy Tempo, Pin/Lock, Exclude/Mute, PD Priority, Genre Presets)
  5. Unified Multi-Platform Switcher Hub (ATEM T-Bar/DSK/Dry-Run, vMix HTTP API, OBS WebSocket)
  6. Broadcast Cockpit UI Widget Smoke Tests (`StereoVUMeterWidget`, `ATEMTBarWidget`, `OBSDirectorWindow`)
"""

from __future__ import annotations

import math
from pathlib import Path

import cv2
import numpy as np

from src.atem.controller import ATEMController
from src.capture.audio_ingestor import AudioIngestor, discover_audio_input_devices
from src.engine.state_machine import BroadcastStateMachine, RuleEngineConfig
from src.pipeline.audio_analyzer import AudioAnalyzer
from src.pipeline.audio_dsp import RealTimeAudioDSP
from src.pipeline.vision_scorer import ChannelMetrics, VisionScorer
from src.switcher.adapters import OBSWebSocketAdapter, UnifiedSwitcherHub, VMixHTTPAdapter


def _make_sine_pcm(freq_hz: float, amp: float, sr: int = 48000, n_samples: int = 3072) -> np.ndarray:
    t = np.arange(n_samples, dtype=np.float32) / float(sr)
    wave = (amp * np.sin(2.0 * math.pi * freq_hz * t)).astype(np.float32)
    return np.stack([wave, wave], axis=-1)


def test_realtime_audio_dsp_vu_meter_clipping_and_beat_detection() -> None:
    dsp = RealTimeAudioDSP(sample_rate=48000)

    # 1. Quiet signal -> low dBFS, not clipping
    quiet = _make_sine_pcm(440.0, 0.02)
    tel_q = dsp.process(quiet, timestamp=0.1)
    assert -42.0 < tel_q.left_dbfs < -25.0
    assert tel_q.is_clipping is False

    # 2. Loud clipping signal -> near 0 dBFS, clipping True
    loud = _make_sine_pcm(100.0, 0.99)
    tel_l = dsp.process(loud, timestamp=0.2)
    assert tel_l.left_dbfs > -5.0
    assert tel_l.is_clipping is True

    # 3. Synthesize a 120 BPM (0.5s period) kick drum pulse train over 5 seconds
    dsp2 = RealTimeAudioDSP(sample_rate=48000)
    beats_detected = 0
    anticipated_count = 0
    sr = 48000
    step_sec = 0.05  # 20fps
    for i in range(100):  # 5.0 seconds
        t = i * step_sec
        phase = t % 0.5
        # Strong 80Hz kick burst right at beat onset
        amp = 0.75 if phase < 0.06 else 0.05
        chunk = _make_sine_pcm(80.0, amp, sr=sr, n_samples=3072)
        tel = dsp2.process(chunk, timestamp=t)
        if tel.is_beat_peak:
            beats_detected += 1
        if tel.is_beat_anticipated:
            anticipated_count += 1

    assert beats_detected >= 5, f"Expected >=5 kick beats detected, got {beats_detected}"
    assert anticipated_count >= 1, "Expected beat anticipation to fire ahead of predicted beats"
    assert 100.0 <= tel.bpm <= 140.0, f"BPM estimate out of expected 120 BPM range: {tel.bpm}"


def test_realtime_audio_dsp_multichannel_asio_solo_isolation() -> None:
    # 4-channel FOH ASIO setup: Ch0=Drum(Cam4), Ch2=Vocal(Cam2), Ch3=Guitar(Cam3)
    analyzer = AudioAnalyzer(channel_cam_map={0: 4, 2: 2, 3: 3})
    sr = 48000
    n = 3072
    t_arr = np.arange(n, dtype=np.float32) / float(sr)

    # Warm up baseline with balanced quiet channels
    for k in range(12):
        pcm = np.zeros((n, 4), dtype=np.float32)
        pcm[:, 0] = 0.06 * np.sin(2 * math.pi * 80 * t_arr)
        pcm[:, 2] = 0.06 * np.sin(2 * math.pi * 600 * t_arr)
        pcm[:, 3] = 0.06 * np.sin(2 * math.pi * 2200 * t_arr)
        analyzer.analyze(k * 0.05, pcm_chunk=pcm)

    # Now blast Ch3 (Guitar -> Cam 3)
    pcm_solo = np.zeros((n, 4), dtype=np.float32)
    pcm_solo[:, 0] = 0.06 * np.sin(2 * math.pi * 80 * t_arr)
    pcm_solo[:, 2] = 0.05 * np.sin(2 * math.pi * 600 * t_arr)
    pcm_solo[:, 3] = 0.65 * np.sin(2 * math.pi * 2200 * t_arr)
    af = analyzer.analyze(0.70, pcm_chunk=pcm_solo)

    assert af.source_mode == "multichannel_asio"
    assert af.solo_cam_id == 3
    assert af.camera_audio_bonuses[3] > af.camera_audio_bonuses[2]
    assert af.camera_audio_bonuses[3] > 0.4


def test_mp4_audio_ingestor_decodes_real_concert_audio(tmp_path: Path) -> None:
    import wave

    # 1. Create a genuine stereo 48kHz WAV/audio file and verify FFmpeg PCM pipe decode
    wav_path = tmp_path / "band_test_audio.wav"
    sr = 48000
    n = sr * 2  # 2 seconds
    t = np.arange(n, dtype=np.float32) / float(sr)
    sig = (0.5 * np.sin(2.0 * math.pi * 440.0 * t) * 32767.0).astype(np.int16)
    stereo = np.stack([sig, sig], axis=-1).tobytes()
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(stereo)

    ing = AudioIngestor(sample_rate=48000)
    ok = ing.load_mp4_audio(wav_path, max_duration_sec=5.0)
    assert ok is True, f"Failed to decode real audio via FFmpeg: {ing.last_error}"
    chunk = ing.get_audio_chunk_at(0.5, window_sec=0.064)
    assert chunk is not None
    assert chunk.ndim == 2 and chunk.shape[1] == 2
    assert float(np.max(np.abs(chunk))) > 0.2

    # 2. Verify graceful handling of video-only MP4 (no crash) + demo band track fallback
    src_mp4 = Path("data/real_concert/source_live_concert_60s.mp4")
    if src_mp4.exists():
        ing.load_mp4_audio(src_mp4, max_duration_sec=3.0)
    assert ing.load_demo_band_track(bpm=124.0, duration_sec=10.0) is True
    demo_chunk = ing.get_audio_chunk_at(2.0, window_sec=0.064)
    assert demo_chunk is not None and demo_chunk.shape[1] == 2

    devs = discover_audio_input_devices()
    assert isinstance(devs, list)
    ing.close()


def test_vision_scorer_panning_detection_and_strobe_invariance() -> None:
    scorer = VisionScorer()

    # Build a rich textured stage canvas (480x270)
    rng = np.random.default_rng(42)
    canvas = np.zeros((270, 560, 3), dtype=np.uint8)
    for x in range(10, 550, 22):
        cv2.rectangle(canvas, (x, 40), (x + 12, 230), (int(rng.integers(80, 220)), 140, 180), -1)
    cv2.putText(canvas, "LIVE BAND STAGE", (80, 150), cv2.FONT_HERSHEY_SIMPLEX, 1.4, (240, 240, 240), 3)

    # 1. Steady frame then sudden uniform strobe flash (+45 brightness) -> should NOT look like whip-pan
    f1 = canvas[:, 40:520].copy()
    f1_strobe = np.clip(f1.astype(np.int16) + 45, 0, 255).astype(np.uint8)
    scorer.score_channel(1, f1, role="WIDE")
    m_strobe = scorer.score_channel(1, f1_strobe, role="WIDE")
    assert m_strobe.is_panning is False
    assert m_strobe.motion_score < 0.45, f"Strobe flash caused excessive motion score: {m_strobe.motion_score}"

    # 2. Fast horizontal camera whip-pan (shift 36px on 480px frame = 12px at 160px pan resolution)
    f_pan = canvas[:, 4:484].copy()
    m_pan = scorer.score_channel(1, f_pan, role="ROAMING")
    assert m_pan.is_panning is True, f"Expected fast horizontal shift to flag is_panning (vel={m_pan.pan_velocity})"
    assert m_pan.is_settled is False

    # 3. Hold steady for pan_settle_frames -> settles cleanly
    for _ in range(scorer.config.pan_settle_frames + 1):
        m_set = scorer.score_channel(1, f_pan, role="ROAMING")
    assert m_set.is_panning is False
    assert m_set.is_settled is True


def test_broadcast_grammar_energy_tempo_pin_exclude_and_pd_priority() -> None:
    sm = BroadcastStateMachine(RuleEngineConfig(min_hold_sec=2.5, max_hold_sec=7.5, beat_sync_enabled=False))

    def _m(cid: int, sc: float, role: str = "WIDE", panning: bool = False) -> ChannelMetrics:
        return ChannelMetrics(
            cam_id=cid,
            enabled=True,
            has_signal=True,
            framing_score=sc,
            motion_score=sc,
            sharpness_score=0.9,
            laplacian_var=180.0,
            audio_bonus=0.0,
            is_blurry=False,
            edge_clipped=False,
            face_detected=(role == "VOCAL"),
            composite_score=sc,
            subject_bbox=(60, 40, 120, 100),
            camera_role=role,
            is_panning=panning,
            pan_velocity=(9.0 if panning else 0.0),
            is_settled=(not panning),
        )

    metrics = {1: _m(1, 0.55, "WIDE"), 2: _m(2, 0.85, "VOCAL"), 3: _m(3, 0.60, "INSTRUMENT"), 4: _m(4, 0.50, "DRUM")}

    # 1. QUIET section stretches min_hold (~3.38s) -> at t=2.8s still locked
    d_quiet = sm.step(2.8, metrics, song_section="QUIET")
    assert d_quiet.switched is False
    assert d_quiet.effective_min_hold > 2.5

    # 2. CLIMAX section tightens min_hold (~1.95s) -> at t=2.8s switches with CUT!
    d_climax = sm.step(2.8, metrics, song_section="CLIMAX")
    assert d_climax.switched is True
    assert d_climax.program_cam == 2
    assert d_climax.recommended_transition == "CUT"

    # 3. Pin / Lock Cam 3 forces immediate pin switch and holds Cam 3
    sm.set_locked_cam(3)
    d_pin = sm.step(3.0, metrics, song_section="GROOVE")
    assert d_pin.switched is True
    assert d_pin.program_cam == 3
    assert d_pin.state == "PIN_LOCK_CUT"

    d_held = sm.step(12.0, metrics, song_section="CLIMAX")
    assert d_held.switched is False
    assert d_held.program_cam == 3
    assert d_held.state == "CAM_LOCKED"
    sm.set_locked_cam(None)

    # 4. Exclude Cam 3 while it is on air -> instant recovery to best non-excluded camera (Cam 2)
    sm.set_camera_excluded(3, True)
    d_excl = sm.step(12.2, metrics, song_section="GROOVE")
    assert d_excl.switched is True
    assert d_excl.program_cam == 2
    sm.set_camera_excluded(3, False)

    # 5. PD Manual Cut activates PD Priority grace window
    sm.manual_cut(1, timestamp=15.0, style="CUT")
    d_grace = sm.step(17.8, metrics, song_section="CLIMAX")
    assert d_grace.switched is False
    assert d_grace.state == "PD_PRIORITY_HOLD"
    assert d_grace.program_cam == 1

    # 6. Genre presets apply cleanly
    sm.apply_genre_preset("BALLAD")
    assert sm.config.transition_mode == "MIX"
    assert sm.config.min_hold_sec >= 3.5


def test_unified_switcher_hub_atem_tbar_dsk_dryrun_vmix_obs() -> None:
    atem = ATEMController()
    hub = UnifiedSwitcherHub(atem=atem)

    # Dry-run safety mode
    st = hub.set_dry_run(True)
    assert st.dry_run is True
    st_tbar = atem.set_tbar_position(0.65)
    assert st_tbar.tbar_position == 0.65
    st_dsk = atem.set_dsk_enabled(True)
    assert st_dsk.dsk_enabled is True

    # vMix & OBS offline routing safety (never crashes without running daemon)
    hub.set_platform("VMIX")
    st_sw = hub.sync_bus(program_cam=3, preview_cam=1, switched=True, reason="Guitar Solo", effective_style="MIX")
    assert st_sw.program_input == 3
    assert "[DRY-RUN]" in st_sw.last_command
    assert "[DRY-RUN] vMix Fade" in hub.vmix.last_command

    hub.set_platform("OBS")
    hub.sync_bus(program_cam=2, preview_cam=3, switched=True, reason="Vocal", effective_style="CUT")
    assert "[DRY-RUN] OBS Switch" in hub.obs.last_command
    assert isinstance(VMixHTTPAdapter().get_status().to_dict(), dict)
    assert isinstance(OBSWebSocketAdapter().get_status().to_dict(), dict)


def test_ui_widgets_smoke_headless() -> None:
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtWidgets import QApplication
    from src.desktop_app import OBSDirectorWindow
    from src.ui.audio_meter import StereoVUMeterWidget
    from src.ui.tbar_widget import ATEMTBarWidget

    app = QApplication.instance() or QApplication([])
    vu = StereoVUMeterWidget()
    vu.update_levels(-12.0, -14.0, -6.0, -8.0, False, {"drum": 0.8, "vocal": 0.5, "guitar": 0.3}, "STEREO_DSP")
    vu.repaint()

    tb = ATEMTBarWidget()
    tb.set_visual_position(0.5)
    tb.repaint()

    # Full cockpit window + all 4 dialogs instantiation & clean teardown smoke test
    from src.ui.dialogs import (
        ATEMVerificationDialog,
        ConnectionGuideDialog,
        DependencyInstallDialog,
        ShortcutHelpDialog,
    )

    win = OBSDirectorWindow()
    assert not hasattr(win, "vu_meter")  # Pure-vision cockpit: audio UI removed cleanly
    assert win.tabs.count() == 3
    assert win.worker.audio_ingestor is None
    assert win.chk_vmix_master_clk.isChecked() is True
    assert win.switcher_hub.vmix.use_cam1_master_clock is True
    assert win.tbar is not None
    assert win.popout_win is not None
    assert len(win.pgm_bus_btns) == 4
    assert len(win.pvw_bus_btns) == 4

    # Verify exact 16:9 dimensions on Preview, Program, and Cam 1..4 monitors
    assert win.lbl_pvw_screen.width() * 9 == win.lbl_pvw_screen.height() * 16
    assert win.lbl_pgm_screen.width() * 9 == win.lbl_pgm_screen.height() * 16
    assert win.cam_img_labels[1].width() * 9 == win.cam_img_labels[1].height() * 16

    # Verify Clean 16:9 Program Pop-out window renders cleanly
    win.popout_win.update_frame(np.zeros((720, 1280, 3), dtype=np.uint8))
    win.popout_win.show()
    win.popout_win.close()

    # Verify black_standby mode outputs pure black frames with zero synthetic fallback
    from src.capture.ingestor import MultiCamIngestor
    blk_ing = MultiCamIngestor(mode="black_standby", allow_synthetic_fallback=False)
    blk_ch, _, _ = blk_ing.read_next()
    for cid in range(1, 5):
        assert int(blk_ch[cid].max()) == 0
    blk_ing.close()

    for dlg in (
        DependencyInstallDialog(win),
        ConnectionGuideDialog(win),
        ATEMVerificationDialog(win.ingestor, win.active_channels, win),
        ShortcutHelpDialog(win),
    ):
        dlg.show()
        dlg.close()

    win.close()
    assert app is not None
