"""
Real-Time Broadcast Audio DSP Engine (`src/pipeline/audio_dsp.py`).

Pure NumPy FFT / Envelope DSP (< 1ms per frame, zero heavy ML dependency) designed for live
band concert broadcast switching:
  1. Broadcast-Standard Stereo Master VU Metering (`left_dbfs`, `right_dbfs`, `peak_hold`, `clip`).
  2. Spectral Flux Onset Detection, Adaptive BPM Estimation, and **Beat Anticipation**
     (predicts beat ~60ms ahead to cancel ATEM UDP + capture latency for crisp on-beat cuts).
  3. Musical Energy & Section Classifier (`QUIET` | `GROOVE` | `CLIMAX` | `SOLO`).
  4. Dual Instrument/Vocal Activity Mapping:
     - **Stereo Mix Mode**: Splits 48kHz spectrum into Drum/Sub (40-180Hz), Vocal (300Hz-3kHz),
       and Lead Guitar/Solo (1.2kHz-4.8kHz) bands with adaptive running baselines.
     - **Pro Multi-Channel ASIO/FOH Mode**: Maps individual hardware mixer channels directly
       to cameras (`channel_cam_map`), enabling near-100% accurate solo/vocal gating!
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import asdict, dataclass
from typing import Deque, Dict, Optional

import numpy as np


@dataclass
class DSPTelemetry:
    bpm: float
    is_beat_peak: bool
    is_beat_anticipated: bool
    beat_phase: float  # [0.0, 1.0)
    audio_rms: float
    high_freq_energy: float
    left_dbfs: float
    right_dbfs: float
    peak_l_dbfs: float
    peak_r_dbfs: float
    is_clipping: bool
    song_section: str  # "QUIET" | "GROOVE" | "CLIMAX" | "SOLO"
    solo_cam_id: Optional[int]
    camera_audio_bonuses: Dict[int, float]
    band_energies: Dict[str, float]  # {"drum", "vocal", "guitar", "overall"}
    source_mode: str  # "stereo_dsp" | "multichannel_asio"

    def to_dict(self) -> Dict:
        return asdict(self)


def _linear_to_dbfs(rms: float, floor_db: float = -60.0) -> float:
    if rms <= 1e-6:
        return floor_db
    return max(floor_db, min(0.0, round(20.0 * math.log10(rms), 1)))


class RealTimeAudioDSP:
    """Low-latency spectral & envelope analyzer for live band performance camera direction."""

    def __init__(
        self,
        sample_rate: int = 48000,
        anticipation_sec: float = 0.065,
        solo_boost_weight: float = 0.85,
        channel_cam_map: Optional[Dict[int, int]] = None,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self.anticipation_sec = float(anticipation_sec)
        self.solo_boost_weight = float(solo_boost_weight)
        # Optional Pro Multi-Channel mapping: {audio_ch_idx (0-based): cam_id (1..4)}
        # Example: {0: 4, 1: 4, 2: 2, 3: 3} -> Ch1-2 Drum->Cam4, Ch3 Vocal->Cam2, Ch4 Guitar->Cam3
        self.channel_cam_map: Dict[int, int] = dict(channel_cam_map) if channel_cam_map else {}

        self._prev_mag: Optional[np.ndarray] = None
        self._flux_history: Deque[float] = deque(maxlen=48)
        self._rms_history: Deque[float] = deque(maxlen=150)  # ~5 seconds at 30fps
        self._band_ema: Dict[str, float] = {"drum": 0.05, "vocal": 0.05, "guitar": 0.05}
        self._ch_ema: Dict[int, float] = {}

        # Beat tracking & phase prediction state
        self._onset_times: Deque[float] = deque(maxlen=16)
        self._last_onset_t: float = -10.0
        self._bpm_estimate: float = 120.0
        self._last_predicted_beat_t: float = -10.0

        # Peak-hold VU metering
        self._peak_l_db: float = -60.0
        self._peak_r_db: float = -60.0
        self._peak_decay_per_step: float = 0.45

    def reset(self) -> None:
        self._prev_mag = None
        self._flux_history.clear()
        self._rms_history.clear()
        self._onset_times.clear()
        self._last_onset_t = -10.0
        self._bpm_estimate = 120.0
        self._last_predicted_beat_t = -10.0
        self._peak_l_db = -60.0
        self._peak_r_db = -60.0
        self._band_ema = {"drum": 0.05, "vocal": 0.05, "guitar": 0.05}
        self._ch_ema.clear()

    def set_channel_cam_map(self, mapping: Dict[int, int]) -> None:
        self.channel_cam_map = {int(k): int(v) for k, v in mapping.items() if int(v) in (1, 2, 3, 4)}

    def process(
        self,
        pcm_chunk: np.ndarray,
        timestamp: float,
        camera_roles: Optional[Dict[int, str]] = None,
    ) -> DSPTelemetry:
        """
        Analyzes a `(samples, channels)` float32 PCM chunk at `timestamp` and returns
        full broadcast audio telemetry, beat flags, song section, and per-camera audio bonuses.
        """
        if pcm_chunk.ndim == 1:
            pcm = np.stack([pcm_chunk, pcm_chunk], axis=-1).astype(np.float32)
        else:
            pcm = pcm_chunk.astype(np.float32)

        n_samples, n_ch = pcm.shape
        roles = camera_roles or {1: "WIDE", 2: "VOCAL", 3: "INSTRUMENT", 4: "ROAMING"}

        # Handle timestamp wrap-around (looping MP4 test files)
        if timestamp < self._last_onset_t - 0.5:
            self._onset_times.clear()
            self._last_onset_t = -10.0
            self._last_predicted_beat_t = -10.0

        # 1. Broadcast Stereo Master VU Metering
        left = pcm[:, 0]
        right = pcm[:, 1] if n_ch >= 2 else pcm[:, 0]
        rms_l = float(np.sqrt(np.mean(left * left) + 1e-12))
        rms_r = float(np.sqrt(np.mean(right * right) + 1e-12))
        peak_abs = float(max(np.max(np.abs(left)), np.max(np.abs(right))))

        left_db = _linear_to_dbfs(rms_l)
        right_db = _linear_to_dbfs(rms_r)
        self._peak_l_db = max(left_db, self._peak_l_db - self._peak_decay_per_step)
        self._peak_r_db = max(right_db, self._peak_r_db - self._peak_decay_per_step)
        is_clipping = peak_abs >= 0.98

        mono = 0.5 * (left + right)
        overall_rms = float(np.sqrt(np.mean(mono * mono) + 1e-12))
        self._rms_history.append(overall_rms)

        # 2. Hann-Windowed FFT Spectrum Analysis
        fft_len = min(2048, n_samples)
        seg = mono[-fft_len:]
        window = np.hanning(len(seg)).astype(np.float32)
        spec = np.abs(np.fft.rfft(seg * window)) / (len(seg) * 0.5 + 1e-6)
        freqs = np.fft.rfftfreq(len(seg), d=1.0 / float(self.sample_rate))

        # Band masks
        m_drum = (freqs >= 40.0) & (freqs < 180.0)
        m_snare = (freqs >= 180.0) & (freqs < 450.0)
        m_vocal = (freqs >= 300.0) & (freqs < 2800.0)
        m_guitar = (freqs >= 1200.0) & (freqs < 4800.0)
        m_hi = (freqs >= 2000.0) & (freqs < 8000.0)

        e_drum = float(np.mean(spec[m_drum])) if np.any(m_drum) else 0.0
        e_vocal = float(np.mean(spec[m_vocal])) if np.any(m_vocal) else 0.0
        e_guitar = float(np.mean(spec[m_guitar])) if np.any(m_guitar) else 0.0
        e_hi = float(np.mean(spec[m_hi])) if np.any(m_hi) else 0.0

        # 3. Spectral Flux Onset Detection (Kick + Snare focus)
        flux_mask = m_drum | m_snare
        if self._prev_mag is not None and len(self._prev_mag) == len(spec):
            diff = np.maximum(0.0, spec - self._prev_mag)
            flux = float(np.sum(diff[flux_mask]))
        else:
            flux = 0.0
        self._prev_mag = spec.copy()
        self._flux_history.append(flux)

        is_beat_peak = False
        if len(self._flux_history) >= 8:
            arr = np.array(self._flux_history, dtype=np.float32)
            adaptive_thresh = float(np.median(arr) + 1.45 * np.std(arr))
            min_ioi = 0.27  # Max ~220 BPM refractory period
            if flux > max(0.015, adaptive_thresh) and overall_rms > 0.012 and (timestamp - self._last_onset_t) >= min_ioi:
                is_beat_peak = True
                if self._last_onset_t >= 0.0:
                    ioi = timestamp - self._last_onset_t
                    if 0.28 <= ioi <= 1.10:  # 55..214 BPM valid range
                        self._onset_times.append(ioi)
                        med_ioi = float(np.median(list(self._onset_times)))
                        inst_bpm = 60.0 / med_ioi
                        # Fold half/double-time into typical live band range [75, 175]
                        while inst_bpm < 75.0:
                            inst_bpm *= 2.0
                        while inst_bpm > 175.0:
                            inst_bpm *= 0.5
                        self._bpm_estimate = round(0.75 * self._bpm_estimate + 0.25 * inst_bpm, 1)
                self._last_onset_t = timestamp

        # 4. Beat Phase & Anticipation (~65ms ahead of predicted next beat)
        beat_period = 60.0 / max(60.0, self._bpm_estimate)
        if self._last_onset_t >= 0.0:
            elapsed_since_beat = max(0.0, timestamp - self._last_onset_t)
            beat_phase = (elapsed_since_beat % beat_period) / beat_period
            time_to_next = beat_period - (elapsed_since_beat % beat_period)
            is_beat_anticipated = (
                time_to_next <= self.anticipation_sec
                and overall_rms > 0.015
                and (timestamp - self._last_predicted_beat_t) >= beat_period * 0.65
            )
            if is_beat_anticipated:
                self._last_predicted_beat_t = timestamp
        else:
            beat_phase = 0.0
            is_beat_anticipated = False

        # 5. Rolling EMA Baselines & Song Section Classification
        alpha = 0.06
        self._band_ema["drum"] = (1.0 - alpha) * self._band_ema["drum"] + alpha * max(e_drum, 1e-4)
        self._band_ema["vocal"] = (1.0 - alpha) * self._band_ema["vocal"] + alpha * max(e_vocal, 1e-4)
        self._band_ema["guitar"] = (1.0 - alpha) * self._band_ema["guitar"] + alpha * max(e_guitar, 1e-4)

        drum_ratio = e_drum / max(self._band_ema["drum"], 1e-4)
        vocal_ratio = e_vocal / max(self._band_ema["vocal"], 1e-4)
        guitar_ratio = e_guitar / max(self._band_ema["guitar"], 1e-4)

        norm_drum = float(np.clip(drum_ratio / 2.2, 0.0, 1.0))
        norm_vocal = float(np.clip(vocal_ratio / 2.2, 0.0, 1.0))
        norm_guitar = float(np.clip(guitar_ratio / 2.2, 0.0, 1.0))
        norm_rms = float(np.clip(overall_rms * 3.8, 0.0, 1.0))

        # Section detection from rolling RMS percentile + solo prominence
        avg_rms = float(np.mean(self._rms_history)) if self._rms_history else overall_rms
        is_guitar_solo = (guitar_ratio > 1.38 and guitar_ratio > vocal_ratio * 1.18 and overall_rms > 0.02)
        if overall_rms < 0.025 or (avg_rms > 0.02 and overall_rms < avg_rms * 0.68):
            song_section = "QUIET"
        elif is_guitar_solo:
            song_section = "SOLO"
        elif overall_rms > max(0.14, avg_rms * 1.24):
            song_section = "CLIMAX"
        else:
            song_section = "GROOVE"

        # 6. Per-Camera Audio Bonus Assignment
        bonuses: Dict[int, float] = {1: 0.0, 2: 0.0, 3: 0.0, 4: 0.0}
        solo_cam_id: Optional[int] = None
        source_mode = "stereo_dsp"

        if n_ch > 2 and self.channel_cam_map:
            # Pro Multi-Channel FOH / ASIO Isolation Mode
            source_mode = "multichannel_asio"
            ch_prominence: Dict[int, float] = {}
            for ch_idx, cid in self.channel_cam_map.items():
                if 0 <= ch_idx < n_ch and cid in (1, 2, 3, 4):
                    ch_sig = pcm[:, ch_idx]
                    ch_rms = float(np.sqrt(np.mean(ch_sig * ch_sig) + 1e-12))
                    prev_ema = self._ch_ema.get(ch_idx, max(ch_rms, 0.02))
                    self._ch_ema[ch_idx] = 0.94 * prev_ema + 0.06 * max(ch_rms, 1e-4)
                    prom = float(np.clip((ch_rms / max(self._ch_ema[ch_idx], 1e-4) - 0.8) / 1.4, 0.0, 1.0))
                    if ch_rms < 0.015:
                        prom = 0.0
                    ch_prominence[cid] = max(ch_prominence.get(cid, 0.0), prom)
            for cid, prom in ch_prominence.items():
                bonuses[cid] = round(prom * self.solo_boost_weight, 4)
            if ch_prominence:
                top_cid = max(ch_prominence, key=ch_prominence.get)  # type: ignore
                if ch_prominence[top_cid] >= 0.45:
                    solo_cam_id = top_cid
                    song_section = "SOLO"
        else:
            # Stereo Mix Role-Mapped Mode
            for cid, role in roles.items():
                if cid not in bonuses:
                    continue
                r_up = role.upper()
                if r_up == "VOCAL" and vocal_ratio > 1.12 and not is_guitar_solo:
                    bonuses[cid] = round(float(np.clip((vocal_ratio - 1.0) * 0.75, 0.0, 0.75)) * self.solo_boost_weight, 4)
                elif r_up == "INSTRUMENT" and is_guitar_solo:
                    bonuses[cid] = round(float(np.clip((guitar_ratio - 1.1) * 0.95, 0.35, 1.0)) * self.solo_boost_weight, 4)
                    solo_cam_id = cid
                elif r_up == "DRUM" and (is_beat_peak or drum_ratio > 1.35):
                    bonuses[cid] = round(float(np.clip((drum_ratio - 1.0) * 0.80, 0.2, 0.85)) * self.solo_boost_weight, 4)
                elif r_up == "WIDE" and song_section == "CLIMAX":
                    bonuses[cid] = round(0.40 * self.solo_boost_weight, 4)

        return DSPTelemetry(
            bpm=round(self._bpm_estimate, 1),
            is_beat_peak=bool(is_beat_peak),
            is_beat_anticipated=bool(is_beat_anticipated),
            beat_phase=round(beat_phase, 3),
            audio_rms=round(norm_rms, 3),
            high_freq_energy=round(float(np.clip(e_hi * 12.0, 0.0, 1.0)), 3),
            left_dbfs=left_db,
            right_dbfs=right_db,
            peak_l_dbfs=round(self._peak_l_db, 1),
            peak_r_dbfs=round(self._peak_r_db, 1),
            is_clipping=is_clipping,
            song_section=song_section,
            solo_cam_id=solo_cam_id,
            camera_audio_bonuses=bonuses,
            band_energies={
                "drum": round(norm_drum, 3),
                "vocal": round(norm_vocal, 3),
                "guitar": round(norm_guitar, 3),
                "overall": round(norm_rms, 3),
            },
            source_mode=source_mode,
        )
