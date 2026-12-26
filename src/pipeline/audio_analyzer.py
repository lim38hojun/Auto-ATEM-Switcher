"""
Unified Broadcast Audio Analyzer (`src/pipeline/audio_analyzer.py`).

Bridges two operation modes seamlessly:
  1. **Real-Time Audio DSP Mode** (`pcm_chunk` provided from `AudioIngestor` — Live WASAPI/ASIO
     or synchronized MP4 concert audio track):
     - Runs `RealTimeAudioDSP` for real dBFS Stereo VU metering, Spectral Flux onset & BPM
       tracking, Beat Anticipation (~65ms ahead), Song Section detection (`QUIET`/`GROOVE`/
       `CLIMAX`/`SOLO`), and Role/Multi-Channel per-camera audio bonuses.
  2. **Synthetic / Metadata Fallback Mode** (`pcm_chunk is None`):
     - Reads structured `scene_meta` (for deterministic synthetic 30s benchmarks and unit tests)
       and derives realistic fallback VU levels & song sections so UI meters stay responsive.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Dict, Optional

import numpy as np

from src.pipeline.audio_dsp import RealTimeAudioDSP


@dataclass
class AudioFeatures:
    timestamp: float
    bpm: float
    is_beat_peak: bool
    audio_rms: float
    high_freq_energy: float
    solo_cam_id: Optional[int]
    camera_audio_bonuses: Dict[int, float]
    # Extended Pro Broadcast Audio Telemetry (backward-compatible defaults)
    is_beat_anticipated: bool = False
    beat_phase: float = 0.0
    left_dbfs: float = -60.0
    right_dbfs: float = -60.0
    peak_l_dbfs: float = -60.0
    peak_r_dbfs: float = -60.0
    is_clipping: bool = False
    song_section: str = "GROOVE"  # "QUIET" | "GROOVE" | "CLIMAX" | "SOLO"
    band_energies: Dict[str, float] = field(
        default_factory=lambda: {"drum": 0.0, "vocal": 0.0, "guitar": 0.0, "overall": 0.0}
    )
    source_mode: str = "metadata"  # "stereo_dsp" | "multichannel_asio" | "metadata"

    def to_dict(self) -> Dict:
        return asdict(self)


class AudioAnalyzer:
    """Computes real-time audio beat peaks, VU levels, song sections, and per-camera bonuses."""

    def __init__(
        self,
        bpm: float = 120.0,
        solo_boost_weight: float = 0.85,
        sample_rate: int = 48000,
        channel_cam_map: Optional[Dict[int, int]] = None,
    ) -> None:
        self.bpm = bpm
        self.solo_boost_weight = solo_boost_weight
        self.dsp = RealTimeAudioDSP(
            sample_rate=sample_rate,
            solo_boost_weight=solo_boost_weight,
            channel_cam_map=channel_cam_map,
        )

    def reset(self) -> None:
        self.dsp.reset()

    def set_channel_cam_map(self, mapping: Dict[int, int]) -> None:
        self.dsp.set_channel_cam_map(mapping)

    def analyze(
        self,
        timestamp: float,
        scene_meta: Optional[Dict] = None,
        pcm_chunk: Optional[np.ndarray] = None,
        camera_roles: Optional[Dict[int, str]] = None,
    ) -> AudioFeatures:
        # 1. Real-Time DSP Path (Live Audio Hardware or Real MP4 Audio Track)
        if pcm_chunk is not None and pcm_chunk.size > 0:
            tel = self.dsp.process(pcm_chunk, timestamp=timestamp, camera_roles=camera_roles)
            return AudioFeatures(
                timestamp=round(timestamp, 3),
                bpm=tel.bpm,
                is_beat_peak=tel.is_beat_peak,
                audio_rms=tel.audio_rms,
                high_freq_energy=tel.high_freq_energy,
                solo_cam_id=tel.solo_cam_id,
                camera_audio_bonuses=tel.camera_audio_bonuses,
                is_beat_anticipated=tel.is_beat_anticipated,
                beat_phase=tel.beat_phase,
                left_dbfs=tel.left_dbfs,
                right_dbfs=tel.right_dbfs,
                peak_l_dbfs=tel.peak_l_dbfs,
                peak_r_dbfs=tel.peak_r_dbfs,
                is_clipping=tel.is_clipping,
                song_section=tel.song_section,
                band_energies=tel.band_energies,
                source_mode=tel.source_mode,
            )

        # 2. Metadata / Synthetic Benchmark Fallback Path
        meta = scene_meta or {}
        bpm = float(meta.get("bpm", 0.0))
        is_beat = bool(meta.get("is_beat_peak", False))
        rms = float(meta.get("audio_rms", 0.0))
        hi_freq = float(meta.get("audio_high_freq_energy", 0.0))
        solo_cam = meta.get("solo_instrument_cam")

        bonuses: Dict[int, float] = {1: 0.0, 2: 0.0, 3: 0.0, 4: 0.0}
        if solo_cam in (1, 2, 3, 4):
            bonuses[int(solo_cam)] = self.solo_boost_weight

        # Derive broadcast VU dBFS and song section from metadata RMS
        dbfs = -60.0 if rms <= 1e-4 else max(-60.0, min(-1.0, round(20.0 * math.log10(min(1.0, rms)), 1)))
        beat_period = 60.0 / bpm if bpm > 30.0 else 0.5
        beat_phase = round((timestamp % beat_period) / beat_period, 3) if bpm > 30.0 else 0.0

        if solo_cam in (1, 2, 3, 4):
            section = "SOLO"
        elif rms >= 0.72:
            section = "CLIMAX"
        elif rms <= 0.15:
            section = "QUIET"
        else:
            section = "GROOVE"

        return AudioFeatures(
            timestamp=round(timestamp, 3),
            bpm=bpm,
            is_beat_peak=is_beat,
            audio_rms=round(rms, 3),
            high_freq_energy=round(hi_freq, 3),
            solo_cam_id=int(solo_cam) if solo_cam in (1, 2, 3, 4) else None,
            camera_audio_bonuses=bonuses,
            is_beat_anticipated=False,
            beat_phase=beat_phase,
            left_dbfs=dbfs,
            right_dbfs=max(-60.0, round(dbfs - 0.6, 1)),
            peak_l_dbfs=dbfs,
            peak_r_dbfs=max(-60.0, round(dbfs - 0.6, 1)),
            is_clipping=False,
            song_section=section,
            band_energies={
                "drum": round(min(1.0, rms * (1.2 if is_beat else 0.7)), 3),
                "vocal": round(min(1.0, rms * 0.8), 3),
                "guitar": round(min(1.0, hi_freq), 3),
                "overall": round(rms, 3),
            },
            source_mode="metadata",
        )
