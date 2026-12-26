"""
Real-Time & File-Synchronized Audio Ingestion Engine (`src/capture/audio_ingestor.py`).

Supports three professional broadcast audio capture pathways:
  1. Live Audio Input Device (`sounddevice` WASAPI / ASIO):
     - Captures Stereo Master Mix from ATEM HDMI Multiview Capture Card USB Audio,
       ATEM USB-C Audio ("Blackmagic Design"), or FOH Audio Interface.
     - Supports Multi-Channel ASIO/WASAPI (up to 16 channels) for direct instrument/vocal
       isolation (e.g., Ch1-2 Drum, Ch3 Vocal, Ch4 Guitar).
  2. Synchronized MP4 File Audio Track (`FFmpeg` PCM decode):
     - Extracts the actual 48kHz stereo float32 PCM audio stream from any MP4 concert video
       so `real_concert_mp4` and custom MP4 tests use genuine live concert audio rather than
       silent/fake metadata!
  3. DirectShow Audio Device Discovery (`sounddevice` + `ffmpeg -list_devices` fallback):
     - Lists Windows audio capture devices with broadcast role hints even when `sounddevice`
       is not yet installed.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np


@dataclass
class AudioDeviceInfo:
    index: int
    name: str
    hostapi: str
    max_input_channels: int
    default_samplerate: float
    role_hint_kr: str
    backend: str  # "sounddevice" | "dshow_ffmpeg"

    def to_dict(self) -> Dict:
        return asdict(self)


def _find_ffmpeg() -> Optional[str]:
    ff = shutil.which("ffmpeg")
    if ff:
        return ff
    win_packages = Path.home() / "AppData" / "Local" / "Microsoft" / "WinGet" / "Packages"
    if win_packages.exists():
        candidates = list(win_packages.glob("**/ffmpeg.exe"))
        if candidates:
            return str(candidates[0])
    return None


def _classify_audio_device(name: str, channels: int) -> str:
    lower = name.lower()
    if "blackmagic" in lower or "atem" in lower:
        return "🎛️ ATEM USB-C 마스터 오디오 (방송 송출음 직접 분석)"
    if any(k in lower for k in ("capture", "hdmi", "cam link", "usb3.0", "elgato", "magewell", "avermedia")):
        return "✅ HDMI 멀티뷰 캡처보드 오디오 (추가 케이블 없이 ATEM 음향 수신)"
    if any(k in lower for k in ("asio", "x32", "wing", "scarlett", "behringer", "yamaha", "focusrite", "motu", "rme", "audient")) or channels >= 4:
        return f"🎚️ 프로 오디오 인터페이스 / FOH 믹서 ({channels}ch 멀티트랙 채널 매핑 가능)"
    if "virtual" in lower or "vb-audio" in lower or "cable" in lower or "voicemeeter" in lower:
        return "🔄 가상 오디오 케이블 (OBS/vMix 출력 루프백 분석용)"
    return "🎙️ 일반 오디오 입력 장치 (마이크 / 라인 입력)"


@dataclass
class AudioOutputDeviceInfo:
    index: int
    name: str
    hostapi: str
    max_output_channels: int
    default_samplerate: float
    is_virtual_cable: bool

    def to_dict(self) -> Dict:
        return asdict(self)


def discover_audio_output_devices() -> List[AudioOutputDeviceInfo]:
    """Enumerates audio output devices (including VB-Cable / VoiceMeeter for vMix audio routing)."""
    devices: List[AudioOutputDeviceInfo] = []
    try:
        import sounddevice as sd  # type: ignore

        hostapis = sd.query_hostapis()
        for idx, dev in enumerate(sd.query_devices()):
            max_out = int(dev.get("max_output_channels", 0))
            if max_out <= 0:
                continue
            name = str(dev.get("name", f"Audio Output #{idx}"))
            api_idx = int(dev.get("hostapi", 0))
            api_name = str(hostapis[api_idx]["name"]) if api_idx < len(hostapis) else "AudioAPI"
            sr = float(dev.get("default_samplerate", 48000.0))
            low = name.lower()
            is_virt = any(k in low for k in ("cable", "vb-audio", "voicemeeter", "virtual", "ndi"))
            devices.append(
                AudioOutputDeviceInfo(
                    index=idx,
                    name=name,
                    hostapi=api_name,
                    max_output_channels=max_out,
                    default_samplerate=sr,
                    is_virtual_cable=is_virt,
                )
            )
    except Exception:
        pass
    return devices


def discover_audio_input_devices() -> List[AudioDeviceInfo]:
    """Enumerates available Windows/cross-platform audio input devices (WASAPI, ASIO, DirectShow)."""
    devices: List[AudioDeviceInfo] = []

    try:
        import sounddevice as sd  # type: ignore

        hostapis = sd.query_hostapis()
        for idx, dev in enumerate(sd.query_devices()):
            max_in = int(dev.get("max_input_channels", 0))
            if max_in <= 0:
                continue
            name = str(dev.get("name", f"Audio Input #{idx}"))
            api_idx = int(dev.get("hostapi", 0))
            api_name = str(hostapis[api_idx]["name"]) if api_idx < len(hostapis) else "AudioAPI"
            sr = float(dev.get("default_samplerate", 48000.0))
            devices.append(
                AudioDeviceInfo(
                    index=idx,
                    name=name,
                    hostapi=api_name,
                    max_input_channels=max_in,
                    default_samplerate=sr,
                    role_hint_kr=_classify_audio_device(name, max_in),
                    backend="sounddevice",
                )
            )
        if devices:
            return devices
    except Exception:
        pass

    # Fallback: enumerate Windows DirectShow audio devices via FFmpeg
    ff = _find_ffmpeg()
    if not ff:
        return devices

    try:
        proc = subprocess.run(
            [ff, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
        )
        stderr = proc.stderr or ""
        dshow_idx = 0
        for line in stderr.splitlines():
            if "(audio)" in line:
                m = re.search(r'"([^"]+)"\s*\(audio\)', line)
                if m:
                    name = m.group(1)
                    devices.append(
                        AudioDeviceInfo(
                            index=dshow_idx,
                            name=name,
                            hostapi="DirectShow",
                            max_input_channels=2,
                            default_samplerate=48000.0,
                            role_hint_kr=_classify_audio_device(name, 2),
                            backend="dshow_ffmpeg",
                        )
                    )
                    dshow_idx += 1
    except Exception:
        pass

    return devices


class AudioIngestor:
    """
    Provides frame-aligned PCM audio buffers (`float32`, shape `(N, C)`) from either:
      - A live audio hardware input stream (`sounddevice` ring buffer), or
      - An MP4 concert video's embedded audio track (decoded via FFmpeg into float32 PCM).
    """

    def __init__(
        self,
        sample_rate: int = 48000,
        ring_seconds: float = 4.0,
        sync_offset_ms: float = 0.0,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self.sync_offset_ms = float(sync_offset_ms)
        self.mode: str = "off"  # "off" | "mp4_file" | "live_device"
        self.audio_routing_mode: str = "single_video_lock"  # "per_video_follow" | "single_video_lock" | "live_mic"
        self.locked_audio_cam: int = 1
        self.source_label: str = "오디오 꺼짐 (메타데이터 모드)"
        self.num_channels: int = 2

        # File PCM storage (single fallback + per-camera 4-slot independent audio tracks!)
        self._file_pcm: Optional[np.ndarray] = None
        self._file_path: Optional[str] = None
        self._file_duration_sec: float = 0.0
        self._slot_pcms: Dict[int, np.ndarray] = {}
        self._slot_labels: Dict[int, str] = {}
        self._last_follow_cam: Optional[int] = None

        # Live capture ring buffer
        self._ring_len = max(4096, int(self.sample_rate * ring_seconds))
        self._ring = np.zeros((self._ring_len, 2), dtype=np.float32)
        self._ring_pos: int = 0
        self._ring_lock = threading.Lock()
        self._sd_stream = None
        self.live_device_index: Optional[int] = None
        self.last_error: str = ""

        # Optional Audio Monitor / Virtual Cable Output (for routing test audio to vMix/speakers)
        self._out_stream = None
        self._out_ring = np.zeros((max(8192, int(self.sample_rate * 2.0)), 2), dtype=np.float32)
        self._out_write_pos: int = 0
        self._out_read_pos: int = 0
        self._out_lock = threading.Lock()
        self.monitor_output_enabled: bool = False
        self.monitor_output_label: str = "출력 꺼짐"

    @property
    def is_active(self) -> bool:
        if self.mode == "mp4_file":
            return self._file_pcm is not None and len(self._file_pcm) > 0
        if self.mode == "live_device":
            return self._sd_stream is not None
        return False

    def set_sync_offset_ms(self, offset_ms: float) -> None:
        """Sets audio-video sync compensation in milliseconds (-300ms .. +300ms)."""
        self.sync_offset_ms = max(-300.0, min(300.0, float(offset_ms)))

    def set_audio_routing_mode(self, routing_mode: str) -> str:
        """
        Switches between the 3 intuitive audio routing modes:
          - `"per_video_follow"`  : Follow active Program video's audio (with 15ms crossfade)
          - `"single_video_lock"` : Lock audio to one chosen video (`locked_audio_cam`)
          - `"live_mic"`          : Capture live Windows microphone / ATEM / HDMI / FOH ASIO device
        """
        m = str(routing_mode).lower()
        if m in ("per_video_follow", "single_video_lock", "live_mic"):
            self.audio_routing_mode = m
            if m != "live_mic":
                self.stop_live_stream()
                if self._slot_pcms or self._file_pcm is not None:
                    self.mode = "mp4_file"
        return self.audio_routing_mode

    def set_locked_audio_cam(self, cam_id: int) -> int:
        if int(cam_id) in (1, 2, 3, 4):
            self.locked_audio_cam = int(cam_id)
        return self.locked_audio_cam

    def get_slot_audio_status(self) -> Dict[int, bool]:
        """Returns `{1: has_audio, 2: ..., 3: ..., 4: ...}` for UI track badges."""
        return {cid: (cid in self._slot_pcms and len(self._slot_pcms[cid]) > 0) for cid in range(1, 5)}

    def get_slot_audio_label(self, cam_id: int) -> str:
        return self._slot_labels.get(int(cam_id), "오디오 없음")

    def set_slot_pcm(self, cam_id: int, pcm: np.ndarray, label: str = "") -> None:
        """Directly stores a stereo float32 PCM track for camera slot `cam_id` (1..4)."""
        cid = int(cam_id)
        if cid not in (1, 2, 3, 4):
            return
        if pcm.ndim == 1:
            stereo = np.stack([pcm, pcm], axis=-1).astype(np.float32)
        elif pcm.shape[1] >= 2:
            stereo = pcm[:, :2].astype(np.float32)
        else:
            stereo = np.repeat(pcm[:, :1], 2, axis=1).astype(np.float32)
        self._slot_pcms[cid] = stereo.copy()
        self._slot_labels[cid] = label or f"CAM {cid} 오디오"
        if self.audio_routing_mode != "live_mic":
            self.mode = "mp4_file"

    def clear_slot_audio(self, cam_id: int) -> None:
        self._slot_pcms.pop(int(cam_id), None)
        self._slot_labels.pop(int(cam_id), None)

    def _decode_file_to_pcm(self, video_path: str | Path, max_duration_sec: float = 180.0) -> Optional[np.ndarray]:
        p = Path(video_path)
        if not p.exists():
            self.last_error = f"오디오 원본 파일을 찾을 수 없음: {p}"
            return None

        ff = _find_ffmpeg()
        if not ff:
            self.last_error = "FFmpeg 미설치 — MP4 오디오 추출 불가"
            return None

        cmd = [
            ff,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(p),
            "-t",
            str(max_duration_sec),
            "-vn",
            "-ac",
            "2",
            "-ar",
            str(self.sample_rate),
            "-f",
            "f32le",
            "pipe:1",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=20.0)
            if proc.returncode != 0 or not proc.stdout:
                self.last_error = proc.stderr.decode("utf-8", errors="replace").strip() or "MP4에 오디오 트랙이 없음"
                return None
            raw = np.frombuffer(proc.stdout, dtype=np.float32)
            usable = (len(raw) // 2) * 2
            if usable < 1024:
                self.last_error = "오디오 트랙 길이가 너무 짧음"
                return None
            self.last_error = ""
            return raw[:usable].reshape(-1, 2).copy()
        except Exception as exc:
            self.last_error = f"MP4 오디오 디코딩 실패: {exc}"
            return None

    def load_slot_audio(self, cam_id: int, video_path: str | Path, max_duration_sec: float = 180.0) -> bool:
        """Extracts & stores the embedded audio track for an individual camera slot (`1..4`)."""
        cid = int(cam_id)
        if cid not in (1, 2, 3, 4):
            return False
        pcm = self._decode_file_to_pcm(video_path, max_duration_sec=max_duration_sec)
        if pcm is None:
            self.clear_slot_audio(cid)
            return False
        dur = len(pcm) / float(self.sample_rate)
        self.set_slot_pcm(cid, pcm, label=f"{Path(video_path).name} ({dur:.1f}s)")
        self.num_channels = 2
        if self.audio_routing_mode != "live_mic":
            self.mode = "mp4_file"
            self.source_label = f"🎵 CAM {cid} 실음원 ({Path(video_path).name})"
        return True

    def load_mp4_audio(self, video_path: str | Path, max_duration_sec: float = 180.0) -> bool:
        """
        Extracts the real audio track from an MP4/MOV/MKV file via FFmpeg into memory
        as 48kHz stereo float32 PCM so every video timestamp `t` receives exact audio samples.
        """
        self.stop_live_stream()
        p = Path(video_path)
        pcm = self._decode_file_to_pcm(p, max_duration_sec=max_duration_sec)
        if pcm is None:
            self._file_pcm = None
            if not self._slot_pcms:
                self.mode = "off"
            return False

        self._file_pcm = pcm
        self._file_path = str(p)
        self._file_duration_sec = len(pcm) / float(self.sample_rate)
        self.num_channels = 2
        self.mode = "mp4_file"
        self.source_label = f"🎵 MP4 실음원 ({p.name}, {self._file_duration_sec:.1f}s)"
        self.last_error = ""
        return True

    def start_live_device(
        self,
        device_index: Optional[int] = None,
        channels: int = 2,
        device_name: str = "",
    ) -> bool:
        """Starts real-time low-latency audio capture via `sounddevice` (WASAPI / ASIO)."""
        self.stop_live_stream()
        try:
            import sounddevice as sd  # type: ignore
        except Exception:
            self.last_error = "sounddevice 모듈 미설치 — [📦 필수 모듈 설치]에서 설치하거나 MP4 실음원 모드를 사용하세요."
            self.mode = "off"
            return False

        try:
            dev_info = sd.query_devices(device_index, kind="input")
            max_ch = int(dev_info.get("max_input_channels", 2))
            ch = max(1, min(int(channels), max_ch, 16))
            sr = int(dev_info.get("default_samplerate", self.sample_rate))
            self.sample_rate = sr
            self.num_channels = ch
            self._ring_len = max(4096, int(sr * 4.0))
            with self._ring_lock:
                self._ring = np.zeros((self._ring_len, ch), dtype=np.float32)
                self._ring_pos = 0

            def _audio_cb(indata: np.ndarray, frames: int, _time_info, _status) -> None:
                with self._ring_lock:
                    n = len(indata)
                    if n >= self._ring_len:
                        self._ring[:] = indata[-self._ring_len :, :ch]
                        self._ring_pos = 0
                        return
                    end = self._ring_pos + n
                    if end <= self._ring_len:
                        self._ring[self._ring_pos : end] = indata[:, :ch]
                    else:
                        first = self._ring_len - self._ring_pos
                        self._ring[self._ring_pos :] = indata[:first, :ch]
                        self._ring[: n - first] = indata[first:, :ch]
                    self._ring_pos = end % self._ring_len

            stream = sd.InputStream(
                device=device_index,
                channels=ch,
                samplerate=sr,
                dtype="float32",
                blocksize=1024,
                callback=_audio_cb,
            )
            stream.start()
            self._sd_stream = stream
            self.live_device_index = device_index
            self.mode = "live_device"
            self.audio_routing_mode = "live_mic"
            dname = device_name or str(dev_info.get("name", f"Device #{device_index}"))
            self.source_label = f"🎙️ 라이브 입력: {dname} ({ch}ch @ {sr // 1000}kHz)"
            self.last_error = ""
            return True
        except Exception as exc:
            self.last_error = f"라이브 오디오 열기 실패: {exc}"
            self.mode = "off"
            return False

    def stop_live_stream(self) -> None:
        if self._sd_stream is not None:
            try:
                self._sd_stream.stop()
                self._sd_stream.close()
            except Exception:
                pass
            self._sd_stream = None
        if self.mode == "live_device":
            self.mode = "off"
            self.source_label = "오디오 꺼짐"

    def set_off(self) -> None:
        self.stop_live_stream()
        self._file_pcm = None
        self.mode = "off"
        self.source_label = "오디오 꺼짐 (메타데이터 모드)"

    def load_demo_band_track(self, bpm: float = 124.0, duration_sec: float = 60.0) -> bool:
        """
        Generates a realistic 60-second 48kHz stereo band-concert rehearsal PCM track
        (Kick/Snare groove + Verse vocal mid-band + Chorus climax + Guitar solo lead)
        so users can test real FFT DSP, VU metering, and beat-synced cuts even with
        video-only MP4 files.
        """
        self.stop_live_stream()
        sr = self.sample_rate
        n = int(sr * duration_sec)
        t = np.arange(n, dtype=np.float32) / float(sr)
        beat_period = 60.0 / max(60.0, float(bpm))

        # 1. Kick drum (65Hz decaying pitch envelope on every beat)
        beat_phase = (t % beat_period) / beat_period
        kick_env = np.exp(-beat_phase * 14.0).astype(np.float32)
        kick = 0.42 * kick_env * np.sin(2.0 * np.pi * (55.0 + 45.0 * kick_env) * t)

        # 2. Snare transient on beats 2 & 4 (off-beat phase)
        two_beat = (t % (2.0 * beat_period)) / (2.0 * beat_period)
        snare_env = np.where(two_beat >= 0.5, np.exp(-(two_beat - 0.5) * 26.0), 0.0).astype(np.float32)
        rng = np.random.default_rng(2026)
        noise = rng.standard_normal(n).astype(np.float32)
        snare = 0.22 * snare_env * (0.6 * np.sin(2.0 * np.pi * 220.0 * t) + 0.4 * noise)

        # 3. Section dynamics: 0-10s Quiet Intro, 10-24s Vocal Verse, 24-38s Chorus Climax, 38-50s Guitar Solo, 50-60s Finale
        sec_gain = np.ones(n, dtype=np.float32)
        sec_gain[t < 10.0] = 0.35
        sec_gain[(t >= 24.0) & (t < 38.0)] = 1.25
        sec_gain[t >= 50.0] = 1.20

        # Vocal harmonic bed (440-1100Hz during verse & chorus)
        vocal_mask = (((t >= 10.0) & (t < 38.0)) | (t >= 50.0)).astype(np.float32)
        vocal = 0.24 * vocal_mask * (
            0.6 * np.sin(2.0 * np.pi * 520.0 * t) + 0.4 * np.sin(2.0 * np.pi * 1040.0 * t)
        )

        # Lead Guitar solo prominence (1800-3200Hz during 38-50s)
        solo_mask = ((t >= 38.0) & (t < 50.0)).astype(np.float32)
        solo_vib = 2200.0 + 380.0 * np.sin(2.0 * np.pi * 3.5 * t)
        guitar = 0.36 * solo_mask * np.sin(2.0 * np.pi * solo_vib * t)

        mix_l = np.clip((kick + snare + vocal + guitar) * sec_gain, -0.95, 0.95)
        mix_r = np.clip((kick + 0.95 * snare + 0.92 * vocal + 1.05 * guitar) * sec_gain, -0.95, 0.95)
        self._file_pcm = np.stack([mix_l, mix_r], axis=-1).astype(np.float32)
        self._file_path = "<demo_band_track>"
        self._file_duration_sec = float(duration_sec)
        self.num_channels = 2
        self.mode = "mp4_file"
        self.source_label = f"🎸 내장 밴드 리허설 트랙 ({bpm:.0f} BPM, 60s)"
        self.last_error = ""
        return True

    def _slice_pcm_window(self, pcm: np.ndarray, timestamp: float, win_samples: int) -> np.ndarray:
        total = len(pcm)
        eff_t = max(0.0, float(timestamp) + (self.sync_offset_ms / 1000.0))
        end_idx = int(round(eff_t * self.sample_rate)) % total
        start_idx = (end_idx - win_samples) % total
        if start_idx < end_idx:
            return pcm[start_idx:end_idx].copy()
        return np.concatenate([pcm[start_idx:], pcm[:end_idx]], axis=0).copy()

    def get_audio_chunk_at(
        self,
        timestamp: float,
        window_sec: float = 0.064,
        active_program_cam: Optional[int] = None,
        per_cam_timestamps: Optional[Dict[int, float]] = None,
    ) -> Optional[np.ndarray]:
        """
        Returns a `(window_samples, channels)` float32 PCM window according to the active
        3-mode audio routing setting:
          1. `live_mic`          : Live Windows microphone / ATEM / HDMI / ASIO hardware input
          2. `per_video_follow`  : Audio track of currently ON-AIR `active_program_cam` (with 15ms pop-free crossfade)
          3. `single_video_lock` : Audio track locked to `locked_audio_cam` (or fallback master track)
        """
        win_samples = max(256, int(round(window_sec * self.sample_rate)))

        # Mode 3: Live Hardware Microphone / Audio Interface
        if (self.audio_routing_mode == "live_mic" or self.mode == "live_device") and self._sd_stream is not None:
            offset_samples = int(round((max(0.0, self.sync_offset_ms) / 1000.0) * self.sample_rate))
            with self._ring_lock:
                end = (self._ring_pos - offset_samples) % self._ring_len
                start = (end - win_samples) % self._ring_len
                if start < end:
                    return self._ring[start:end].copy()
                return np.concatenate([self._ring[start:], self._ring[:end]], axis=0).copy()

        if self.audio_routing_mode == "live_mic":
            return None

        cam_ts = per_cam_timestamps or {}

        # Mode 1: Follow Active Program Video Audio (with smooth 15ms cosine crossfade)
        if self.audio_routing_mode == "per_video_follow":
            target_cam = active_program_cam if active_program_cam in (1, 2, 3, 4) else (self._last_follow_cam or 1)
            prev_cam = self._last_follow_cam
            self._last_follow_cam = target_cam

            target_pcm = self._slot_pcms.get(target_cam)
            if target_pcm is not None and len(target_pcm) >= win_samples:
                t_cam = float(cam_ts.get(target_cam, timestamp))
                new_chunk = self._slice_pcm_window(target_pcm, t_cam, win_samples)
                if prev_cam is not None and prev_cam != target_cam and prev_cam in self._slot_pcms:
                    prev_pcm = self._slot_pcms[prev_cam]
                    if len(prev_pcm) >= win_samples:
                        t_prev = float(cam_ts.get(prev_cam, timestamp))
                        old_chunk = self._slice_pcm_window(prev_pcm, t_prev, win_samples)
                        fade_n = min(win_samples, max(64, int(round(0.015 * self.sample_rate))))
                        ramp = (0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, fade_n, dtype=np.float32))))[:, None]
                        new_chunk[:fade_n] = old_chunk[:fade_n] * (1.0 - ramp) + new_chunk[:fade_n] * ramp
                return new_chunk
            if self._slot_pcms:
                # Active slot has no audio track -> clean silence while other slots have audio
                return np.zeros((win_samples, 2), dtype=np.float32)

        # Mode 2: Single Video Audio Master Lock (`single_video_lock`)
        if self.audio_routing_mode == "single_video_lock":
            locked_pcm = self._slot_pcms.get(self.locked_audio_cam)
            if locked_pcm is not None and len(locked_pcm) >= win_samples:
                t_lock = float(cam_ts.get(self.locked_audio_cam, timestamp))
                return self._slice_pcm_window(locked_pcm, t_lock, win_samples)

        # Fallback to global `_file_pcm` (demo band track or `load_mp4_audio`)
        if self.mode == "mp4_file" and self._file_pcm is not None and len(self._file_pcm) >= win_samples:
            return self._slice_pcm_window(self._file_pcm, timestamp, win_samples)

        return None

    def start_monitor_output(self, device_index: Optional[int] = None, device_name: str = "") -> bool:
        """
        Starts real-time stereo PCM output to a chosen Windows audio device (e.g. speakers or
        VB-Audio Virtual Cable Input so vMix can capture test/MP4 audio cleanly).
        """
        self.stop_monitor_output()
        try:
            import sounddevice as sd  # type: ignore
        except Exception:
            self.last_error = "sounddevice 미설치 — 오디오 모니터 출력을 사용할 수 없습니다."
            return False

        try:
            dev_info = sd.query_devices(device_index, kind="output")
            sr = int(self.sample_rate)
            out_len = len(self._out_ring)
            with self._out_lock:
                self._out_ring[:] = 0.0
                self._out_write_pos = 0
                self._out_read_pos = 0

            def _out_cb(outdata: np.ndarray, frames: int, _time_info, _status) -> None:
                with self._out_lock:
                    avail = (self._out_write_pos - self._out_read_pos) % out_len
                    take = min(frames, avail)
                    if take > 0:
                        end = self._out_read_pos + take
                        if end <= out_len:
                            outdata[:take] = self._out_ring[self._out_read_pos : end]
                        else:
                            first = out_len - self._out_read_pos
                            outdata[:first] = self._out_ring[self._out_read_pos :]
                            outdata[first:take] = self._out_ring[: take - first]
                        self._out_read_pos = end % out_len
                    if take < frames:
                        outdata[take:] = 0.0

            stream = sd.OutputStream(
                device=device_index,
                channels=2,
                samplerate=sr,
                dtype="float32",
                blocksize=1024,
                callback=_out_cb,
            )
            stream.start()
            self._out_stream = stream
            self.monitor_output_enabled = True
            self.monitor_output_label = device_name or str(dev_info.get("name", f"Output #{device_index}"))
            return True
        except Exception as exc:
            self.last_error = f"오디오 모니터 출력 열기 실패: {exc}"
            self.monitor_output_enabled = False
            return False

    def stop_monitor_output(self) -> None:
        if self._out_stream is not None:
            try:
                self._out_stream.stop()
                self._out_stream.close()
            except Exception:
                pass
            self._out_stream = None
        self.monitor_output_enabled = False
        self.monitor_output_label = "출력 꺼짐"

    def feed_monitor_output(self, pcm_chunk: Optional[np.ndarray], step_sec: float = 1.0 / 30.0) -> None:
        """Pushes the newest `step_sec` slice of `pcm_chunk` into the monitor output ring buffer."""
        if not self.monitor_output_enabled or self._out_stream is None or pcm_chunk is None or pcm_chunk.size == 0:
            return
        n_push = max(64, min(len(pcm_chunk), int(round(step_sec * self.sample_rate))))
        tail = pcm_chunk[-n_push:]
        if tail.ndim == 1:
            stereo = np.stack([tail, tail], axis=-1).astype(np.float32)
        elif tail.shape[1] >= 2:
            stereo = tail[:, :2].astype(np.float32)
        else:
            stereo = np.repeat(tail[:, :1], 2, axis=1).astype(np.float32)

        out_len = len(self._out_ring)
        with self._out_lock:
            end = self._out_write_pos + len(stereo)
            if end <= out_len:
                self._out_ring[self._out_write_pos : end] = stereo
            else:
                first = out_len - self._out_write_pos
                self._out_ring[self._out_write_pos :] = stereo[:first]
                self._out_ring[: len(stereo) - first] = stereo[first:]
            self._out_write_pos = end % out_len

    def close(self) -> None:
        self.stop_live_stream()
        self.stop_monitor_output()
        self._file_pcm = None
        self._slot_pcms.clear()
        self._slot_labels.clear()
