"""
Multi-Threaded Broadcast Director Engine Worker (`src/core/worker_engine.py`).

Decouples all heavy real-time processing from the PyQt5 GUI thread:
  - Frame capture (DirectShow capture card / ATEM Multiview crop / MP4 video)
  - Synchronized audio ingestion (WASAPI/ASIO live input or FFmpeg MP4 real audio track)
  - Real-time Audio DSP (VU meter, onset/BPM/anticipation, section & solo detection)
  - Role-aware Computer Vision (YuNet round-robin, illumination-invariant motion, pan/settle, blur)
  - Pro Broadcast Grammar State Machine & Switcher I/O (ATEM / vMix / OBS)

Prevents UI freezing during live broadcasts and guarantees immediate operator manual override.
"""

from __future__ import annotations

import queue
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

import numpy as np
from PyQt5.QtCore import QThread, pyqtSignal

from scripts.generate_synthetic_scene import FPS
from src.capture.audio_ingestor import AudioIngestor
from src.capture.ingestor import MultiCamIngestor
from src.engine.state_machine import BroadcastStateMachine, SwitchDecision
from src.pipeline.audio_analyzer import AudioAnalyzer, AudioFeatures
from src.pipeline.vision_scorer import ChannelMetrics, VisionScorer
from src.switcher.adapters import UnifiedSwitcherHub


@dataclass
class FramePacket:
    """Immutable snapshot pushed from `DirectorWorkerThread` to the PyQt5 UI at ~30fps."""

    timestamp: float
    elapsed_ms: float
    channels: Dict[int, np.ndarray]
    metrics: Dict[int, ChannelMetrics]
    audio_features: AudioFeatures
    decision: SwitchDecision
    prev_program_cam: int
    atem_style: str
    atem_ftb: bool
    atem_pip: bool
    atem_dsk: bool
    atem_dry_run: bool
    atem_mode: str
    tbar_position: float
    active_platform: str
    hires_channels: Optional[Dict[int, np.ndarray]] = None


class DirectorWorkerThread(QThread):
    """Background 30fps broadcast director pipeline worker."""

    frame_ready = pyqtSignal(object)  # Emits FramePacket
    log_event = pyqtSignal(str)
    status_event = pyqtSignal(str)

    def __init__(
        self,
        ingestor: MultiCamIngestor,
        audio_ingestor: Optional[AudioIngestor],
        scorer: VisionScorer,
        audio_analyzer: AudioAnalyzer,
        state_machine: BroadcastStateMachine,
        switcher_hub: UnifiedSwitcherHub,
        active_channels: List[int],
        target_fps: float = 30.0,
    ) -> None:
        super().__init__()
        self.ingestor = ingestor
        self.audio_ingestor = audio_ingestor
        self.scorer = scorer
        self.audio_analyzer = audio_analyzer
        self.state_machine = state_machine
        self.switcher_hub = switcher_hub
        self.active_channels: List[int] = list(active_channels)
        self.target_fps = float(target_fps)

        self._running: bool = False
        self._cmd_queue: "queue.Queue[Callable[[], None]]" = queue.Queue()
        self._last_tally_poll: float = 0.0
        self._clock_origin_wall: float = 0.0

    def reset_wall_clock(self) -> None:
        """Resets the shared playback wall-clock origin so all file sources align to t=0."""
        self._clock_origin_wall = time.perf_counter()

    def post_command(self, fn: Callable[[], None]) -> None:
        """Queues a state/configuration command to execute safely on the worker thread."""
        if self.isRunning():
            self._cmd_queue.put(fn)
        else:
            fn()

    def stop_worker(self) -> None:
        self._running = False
        if self.isRunning():
            self.wait(1500)

    def _drain_commands(self) -> None:
        while True:
            try:
                fn = self._cmd_queue.get_nowait()
                try:
                    fn()
                except Exception as exc:
                    self.log_event.emit(f"⚠️ 명령 실행 오류: {exc}")
            except queue.Empty:
                break

    def run(self) -> None:
        self._running = True
        frame_period = 1.0 / max(10.0, self.target_fps)
        self._clock_origin_wall = time.perf_counter()

        while self._running:
            t_wall_start = time.perf_counter()
            self._drain_commands()

            try:
                # True monotonic wall-clock time (eliminates 20fps vs 30fps 1.5x drift!)
                t = max(0.0, t_wall_start - self._clock_origin_wall)

                # 1. Bidirectional hardware/vMix tally + vMix position(ms) poll (~4Hz)
                if t_wall_start - self._last_tally_poll >= 0.25:
                    self._last_tally_poll = t_wall_start
                    ext_tally = self.switcher_hub.poll_external_tally()
                    if ext_tally is not None:
                        ext_pgm, ext_pvw = ext_tally
                        if ext_pgm in (1, 2, 3, 4) and ext_pgm != self.state_machine.program_cam:
                            self.state_machine.sync_external_tally(ext_pgm, ext_pvw, t)
                            self.log_event.emit(
                                f"🎛️ [외부 스위처 감지] 물리 버튼/외부에서 [{ext_pgm}번 카메라]로 전환되어 상태를 동기화했습니다."
                            )

                prev_pgm = self.state_machine.program_cam

                # 2. Wall-Clock + Interpolated vMix position(ms) Synchronized Video Capture (Pure Vision by default)
                ext_positions_ms = self.switcher_hub.get_external_cam_positions_ms()
                channels, meta, _ = self.ingestor.read_next(
                    wall_time_sec=t,
                    external_positions_ms=ext_positions_ms,
                )
                pcm_chunk = None
                if self.audio_ingestor is not None:
                    per_cam_ts = (
                        {cid: ms / 1000.0 for cid, ms in ext_positions_ms.items()}
                        if ext_positions_ms
                        else None
                    )
                    audio_t = t
                    if per_cam_ts:
                        first_t = per_cam_ts.get(self.state_machine.program_cam) or next(iter(per_cam_ts.values()), t)
                        if first_t >= 0.0:
                            audio_t = first_t
                    pcm_chunk = self.audio_ingestor.get_audio_chunk_at(
                        audio_t,
                        window_sec=0.064,
                        active_program_cam=self.state_machine.program_cam,
                        per_cam_timestamps=per_cam_ts,
                    )
                    self.audio_ingestor.feed_monitor_output(pcm_chunk, step_sec=frame_period)

                # 3. Real-Time Audio DSP (or Synthetic Metadata Fallback)
                audio_feat = self.audio_analyzer.analyze(
                    t,
                    scene_meta=meta,
                    pcm_chunk=pcm_chunk,
                    camera_roles=self.scorer.camera_roles,
                )

                # 4. Role-Aware Computer Vision Scoring
                metrics = self.scorer.score_all_channels(
                    channels,
                    audio_bonuses=audio_feat.camera_audio_bonuses,
                    active_channels=self.active_channels,
                    camera_roles=self.scorer.camera_roles,
                )

                # 5. Pro Broadcast Grammar State Machine Decision
                # Auto-freeze switching while vMix mapped videos are ALL Paused so AI waits for vMix Play!
                if self.switcher_hub.is_external_playback_paused():
                    # Keep hold timer frozen at 0 while waiting for vMix Play
                    self.state_machine.last_switch_time = t
                    decision = SwitchDecision(
                        timestamp=round(t, 3),
                        state="VMIX_PAUSED_HOLD",
                        program_cam=self.state_machine.program_cam,
                        preview_cam=self.state_machine.preview_cam,
                        active_cam_count=len(self.active_channels),
                        switched=False,
                        switch_reason="vMix 일시정지 대기 중 (vMix에서 Play를 누르면 자동 스위칭 시작)",
                        current_shot_duration=0.0,
                        candidate_score_gap=0.0,
                        recommended_transition="CUT",
                        song_section=audio_feat.song_section,
                        effective_min_hold=self.state_machine.config.min_hold_sec,
                        effective_max_hold=self.state_machine.config.max_hold_sec,
                        locked_cam=self.state_machine.locked_cam,
                    )
                else:
                    decision = self.state_machine.step(
                        t,
                        metrics,
                        is_beat_peak=audio_feat.is_beat_peak,
                        active_channels=self.active_channels,
                        song_section=audio_feat.song_section,
                        is_beat_anticipated=audio_feat.is_beat_anticipated,
                        camera_roles=self.scorer.camera_roles,
                    )

                # 6. Switcher I/O Dispatch (ATEM / vMix / OBS)
                st = self.switcher_hub.sync_bus(
                    program_cam=decision.program_cam,
                    preview_cam=decision.preview_cam,
                    switched=decision.switched,
                    reason=decision.switch_reason,
                    effective_style=decision.recommended_transition,
                )

                elapsed_ms = (time.perf_counter() - t_wall_start) * 1000.0
                pkt = FramePacket(
                    timestamp=t,
                    elapsed_ms=elapsed_ms,
                    channels=channels,
                    metrics=metrics,
                    audio_features=audio_feat,
                    decision=decision,
                    prev_program_cam=prev_pgm,
                    atem_style=st.last_executed_style,
                    atem_ftb=st.ftb_active,
                    atem_pip=st.pip_enabled,
                    atem_dsk=st.dsk_enabled,
                    atem_dry_run=st.dry_run,
                    atem_mode=st.mode,
                    tbar_position=st.tbar_position,
                    active_platform=self.switcher_hub.active_platform,
                    hires_channels=dict(getattr(self.ingestor, "last_hires_channels", channels)),
                )
                self.frame_ready.emit(pkt)
            except Exception as exc:
                self.log_event.emit(f"⚠️ 파이프라인 프레임 처리 경고: {exc}")

            # Pace to target FPS without busy-spinning
            spent = time.perf_counter() - t_wall_start
            sleep_sec = frame_period - spent
            if sleep_sec > 0.002:
                time.sleep(sleep_sec)
