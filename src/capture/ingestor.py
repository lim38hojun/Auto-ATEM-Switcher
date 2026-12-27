"""
Unified Multi-Camera Ingestion, Wall-Clock FPS Sync & vMix 2x2 / ATEM 10-Split Router (`src/capture/ingestor.py`).

Key Sync & Multi-Platform Capabilities:
  1. True Wall-Clock + Native FPS Video File Playback (`wall_time_sec`):
     - Reads each file's true `CAP_PROP_FPS` so 20fps, 24fps, 29.97fps, 30fps, and 60fps MP4s
       ALL play at exact 1.0x real-time speed with ZERO slow-motion / fast-forward drift.
     - Supports `external_positions_ms` (vMix XML live `position` ms) slave-lock synchronization:
       automatically re-aligns file frames to vMix's exact playback clock when drift > 4 frames.
  2. vMix 2x2 Quad Multiview Crop (`VMIX_2X2_ROIS`, `vmix_2x2_roi`):
     - Splits a single `vMix Video` (External Output / Virtual Camera) 1080p 2x2 quad stream
       into Cam 1 (TL), Cam 2 (TR), Cam 3 (BL), Cam 4 (BR) from the EXACT same frame -> 0ms sync drift!
  3. `.vmix` XML Preset Video Path Extractor (`parse_vmix_preset_video_paths`):
     - Reads saved `.vmix` presets to auto-import up to 4 local video files in one click.
  4. ATEM Mini Pro 10-Split Multiview Safe Inner ROI Crop (`ATEM_10SPLIT_SAFE_ROIS`).
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

import cv2
import numpy as np

from scripts.generate_synthetic_scene import (
    CAM_H,
    CAM_W,
    FPS,
    TOTAL_FRAMES,
    compose_atem_10split_multiview,
    render_four_cameras_at_time,
)
from src.capture.device_manager import CameraSlotBinding, WindowsDeviceManager


@dataclass(frozen=True)
class NormalizedROI:
    x1: float
    y1: float
    x2: float
    y2: float

    def to_pixel_slice(self, width: int, height: int) -> Tuple[int, int, int, int]:
        px1 = max(0, min(width - 1, int(round(self.x1 * width))))
        py1 = max(0, min(height - 1, int(round(self.y1 * height))))
        px2 = max(px1 + 1, min(width, int(round(self.x2 * width))))
        py2 = max(py1 + 1, min(height, int(round(self.y2 * height))))
        return px1, py1, px2, py2


ATEM_10SPLIT_SAFE_ROIS: Dict[int, NormalizedROI] = {
    1: NormalizedROI(8 / 1920.0, 546 / 1080.0, 472 / 1920.0, 782 / 1080.0),
    2: NormalizedROI(488 / 1920.0, 546 / 1080.0, 952 / 1920.0, 782 / 1080.0),
    3: NormalizedROI(968 / 1920.0, 546 / 1080.0, 1432 / 1920.0, 782 / 1080.0),
    4: NormalizedROI(1448 / 1920.0, 546 / 1080.0, 1912 / 1920.0, 782 / 1080.0),
}

# Exact 2x2 Quad Multiview ROIs for vMix Virtual Camera ("vMix Video") / 4-split feeds
VMIX_2X2_ROIS: Dict[int, NormalizedROI] = {
    1: NormalizedROI(0.0, 0.0, 0.5, 0.5),  # Top-Left  (Cam 1)
    2: NormalizedROI(0.5, 0.0, 1.0, 0.5),  # Top-Right (Cam 2)
    3: NormalizedROI(0.0, 0.5, 0.5, 1.0),  # Bot-Left  (Cam 3)
    4: NormalizedROI(0.5, 0.5, 1.0, 1.0),  # Bot-Right (Cam 4)
}


REAL_CONCERT_DEFAULT_FILES: Dict[int, str] = {
    1: "data/real_concert/cam1_real_wide.mp4",
    2: "data/real_concert/cam2_real_vocal.mp4",
    3: "data/real_concert/cam3_real_instrument.mp4",
    4: "data/real_concert/cam4_real_roaming.mp4",
}


def make_no_signal_frame(width: int = CAM_W, height: int = CAM_H) -> np.ndarray:
    return np.zeros((height, width, 3), dtype=np.uint8)


def crop_atem_multiview_frame(
    multiview_frame: np.ndarray,
    target_size: Tuple[int, int] = (640, 360),
    custom_rois: Optional[Dict[int, NormalizedROI]] = None,
) -> Dict[int, np.ndarray]:
    h, w = multiview_frame.shape[:2]
    rois = custom_rois or ATEM_10SPLIT_SAFE_ROIS
    channels: Dict[int, np.ndarray] = {}

    for cam_id in range(1, 5):
        roi = rois[cam_id]
        x1, y1, x2, y2 = roi.to_pixel_slice(w, h)
        cropped = multiview_frame[y1:y2, x1:x2]
        if target_size is not None and (cropped.shape[1], cropped.shape[0]) != target_size:
            cropped = cv2.resize(cropped, target_size, interpolation=cv2.INTER_LINEAR)
        channels[cam_id] = cropped.copy()

    return channels


def crop_vmix_2x2_frame(
    quad_frame: np.ndarray,
    target_size: Optional[Tuple[int, int]] = (640, 360),
) -> Dict[int, np.ndarray]:
    """Splits a 2x2 vMix MultiView / Virtual Camera frame into 4 synchronized camera channels."""
    h, w = quad_frame.shape[:2]
    channels: Dict[int, np.ndarray] = {}
    for cam_id in range(1, 5):
        x1, y1, x2, y2 = VMIX_2X2_ROIS[cam_id].to_pixel_slice(w, h)
        cropped = quad_frame[y1:y2, x1:x2]
        if target_size is not None and (cropped.shape[1], cropped.shape[0]) != target_size:
            cropped = cv2.resize(cropped, target_size, interpolation=cv2.INTER_LINEAR)
        channels[cam_id] = cropped.copy()
    return channels


def parse_vmix_preset_video_paths(preset_path: str | Path) -> List[Dict[str, str]]:
    """
    Parses a saved vMix `.vmix` XML preset file and extracts local video file paths & titles
    for one-click 4-camera file import with exact vMix input ordering.
    """
    p = Path(preset_path)
    if not p.exists():
        return []
    try:
        tree = ET.parse(str(p))
        root = tree.getroot()
    except Exception:
        return []

    video_exts = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v", ".ts", ".mts", ".wmv"}
    results: List[Dict[str, str]] = []
    idx = 0
    for el in root.iter("Input"):
        idx += 1
        itype = str(el.attrib.get("Type", el.attrib.get("type", ""))).lower()
        title = str(el.attrib.get("Title", el.attrib.get("title", "")) or "").strip()
        raw_path = ""
        # vMix stores file paths in the element text or OriginalTitle / Path attribute
        for cand in (
            (el.text or "").strip(),
            str(el.attrib.get("Path", "")).strip(),
            str(el.attrib.get("FileName", "")).strip(),
            str(el.attrib.get("OriginalTitle", "")).strip(),
        ):
            if cand and Path(cand).suffix.lower() in video_exts:
                raw_path = cand
                break
        if raw_path and (itype in ("", "video", "videolist") or Path(raw_path).suffix.lower() in video_exts):
            results.append(
                {
                    "input_number": str(idx),
                    "title": title or Path(raw_path).name,
                    "file_path": raw_path,
                    "exists": "1" if Path(raw_path).exists() else "0",
                }
            )
    return results


def scan_local_capture_devices(max_index: int = 5) -> List[Dict]:
    """Uses `WindowsDeviceManager` to return formal DirectShow/WMI device information."""
    hw_list = WindowsDeviceManager.discover_all_video_devices(max_probe=max_index)
    return [
        {
            "device_index": d.index,
            "name": f"{d.friendly_name} [{d.resolution}]",
            "friendly_name": d.friendly_name,
            "role": d.device_role,
            "role_kr": d.role_label_kr,
            "resolution": d.resolution,
            "is_available": d.is_available,
        }
        for d in hw_list
    ]


class MultiCamIngestor:
    """
    Unified multi-camera frame provider with:
      - True native-FPS wall-clock file playback + vMix `position(ms)` slave sync
      - vMix 2x2 Virtual Camera (`vMix Video`) 0-drift 4-quadrant auto-crop
      - ATEM 10-split Multiview auto-crop
      - Per-camera slot routing (`slot_bindings`)
    """

    def __init__(
        self,
        mode: str = "real_concert_mp4",
        data_dir: str | Path = "data/synthetic",
        quad_paths: Optional[Dict[int, str]] = None,
        multiview_path: Optional[str] = None,
        webcam_index: int = 0,
        active_channels: Optional[Iterable[int]] = None,
        allow_synthetic_fallback: bool = True,
    ) -> None:
        self.mode = mode
        self.data_dir = Path(data_dir)
        self.quad_paths = quad_paths or {}
        self.multiview_path = multiview_path
        self.webcam_index = webcam_index
        self.allow_synthetic_fallback = bool(allow_synthetic_fallback)
        self.active_channels: Set[int] = set(active_channels) if active_channels is not None else {1, 2, 3, 4}
        self.frame_idx = 0
        self.fps = float(FPS)

        self.slot_bindings: Dict[int, CameraSlotBinding] = {}
        self._slot_file_caps: Dict[int, cv2.VideoCapture] = {}
        self._slot_file_fps: Dict[int, float] = {}
        self._slot_file_total_frames: Dict[int, int] = {}
        self._slot_file_cur_idx: Dict[int, int] = {}
        self._slot_file_cached: Dict[int, Tuple[np.ndarray, np.ndarray]] = {}
        self._device_caps: Dict[int, cv2.VideoCapture] = {}
        self._mv_cap: Optional[cv2.VideoCapture] = None
        self.last_hires_channels: Dict[int, np.ndarray] = {}

        self._apply_mode_to_slot_bindings(self.mode)

    def _apply_mode_to_slot_bindings(self, mode: str) -> None:
        self.close()
        self.mode = mode

        for cid in range(1, 5):
            if cid not in self.active_channels:
                self.slot_bindings[cid] = CameraSlotBinding(
                    cam_id=cid,
                    source_type="disabled",
                    display_label="사용 안 함 (꺼짐)",
                )
                continue

            if mode == "real_concert_mp4":
                fpath = self.quad_paths.get(cid, REAL_CONCERT_DEFAULT_FILES[cid])
                if not Path(fpath).exists():
                    fpath = str(
                        self.data_dir
                        / f"cam{cid}_{'wide' if cid==1 else 'vocal' if cid==2 else 'guitar_solo' if cid==3 else 'roaming'}.mp4"
                    )
                self.slot_bindings[cid] = CameraSlotBinding(
                    cam_id=cid,
                    source_type="video_file",
                    display_label=f"실제 공연 MP4 ({Path(fpath).name})",
                    file_path=fpath,
                )
            elif mode == "quad_files":
                default_synth = {
                    1: str(self.data_dir / "cam1_wide.mp4"),
                    2: str(self.data_dir / "cam2_vocal.mp4"),
                    3: str(self.data_dir / "cam3_guitar_solo.mp4"),
                    4: str(self.data_dir / "cam4_roaming.mp4"),
                }
                fpath = self.quad_paths.get(cid, default_synth[cid])
                self.slot_bindings[cid] = CameraSlotBinding(
                    cam_id=cid,
                    source_type="video_file",
                    display_label=f"MP4 파일 ({Path(fpath).name})",
                    file_path=fpath,
                )
            elif mode == "black_standby":
                self.slot_bindings[cid] = CameraSlotBinding(
                    cam_id=cid,
                    source_type="black_standby",
                    display_label="신호 대기 (검정 화면 — 장비/파일 연결 대기)",
                )
            elif mode == "vmix_2x2":
                self.slot_bindings[cid] = CameraSlotBinding(
                    cam_id=cid,
                    source_type="vmix_2x2_roi",
                    display_label=f"vMix 2x2 멀티뷰 #{cid}번 구역",
                    device_index=self.webcam_index,
                    multiview_slot=cid,
                )
            elif mode in ("multiview_crop", "live_webcam"):
                self.slot_bindings[cid] = CameraSlotBinding(
                    cam_id=cid,
                    source_type="multiview_roi",
                    display_label=f"ATEM 멀티뷰 #{cid}번 구역 크롭",
                    device_index=self.webcam_index,
                    multiview_slot=cid,
                )
            else:
                self.slot_bindings[cid] = CameraSlotBinding(
                    cam_id=cid,
                    source_type="synthetic" if self.allow_synthetic_fallback else "black_standby",
                    display_label=(f"가상 공연 카메라 #{cid}" if self.allow_synthetic_fallback else "신호 대기 (검정 화면)"),
                )

        self._open_bound_resources()

    def _open_device_cap(self, dev_idx: int, want_1080p: bool = False) -> None:
        if dev_idx in self._device_caps:
            return
        cap = cv2.VideoCapture(dev_idx, cv2.CAP_DSHOW)
        if not cap.isOpened():
            cap = cv2.VideoCapture(dev_idx)
        if cap.isOpened():
            if want_1080p:
                # Request MJPG + 30fps BEFORE resolution so USB 3.0 HDMI capture cards
                # (MS2109/MS2130/Elgato/etc.) run at full 1080p30 instead of dropping to 5fps YUY2!
                cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1920)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 1080)
                cap.set(cv2.CAP_PROP_FPS, 30.0)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            self._device_caps[dev_idx] = cap

    def _open_bound_resources(self) -> None:
        for cid, binding in self.slot_bindings.items():
            if binding.source_type == "video_file" and binding.file_path and Path(binding.file_path).exists():
                if cid not in self._slot_file_caps:
                    cap = cv2.VideoCapture(binding.file_path)
                    if cap.isOpened():
                        native_fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
                        if native_fps < 5.0 or native_fps > 240.0:
                            native_fps = 30.0
                        total_f = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
                        self._slot_file_caps[cid] = cap
                        self._slot_file_fps[cid] = native_fps
                        self._slot_file_total_frames[cid] = max(0, total_f)
                        self._slot_file_cur_idx[cid] = -1
                        self._slot_file_cached.pop(cid, None)
            elif binding.source_type == "direct_device":
                self._open_device_cap(binding.device_index, want_1080p=False)
            elif binding.source_type == "vmix_2x2_roi":
                self._open_device_cap(binding.device_index, want_1080p=True)
            elif binding.source_type == "multiview_roi":
                # Open live DirectShow HDMI Multiview capture card when in live_webcam mode OR when a hardware device name is bound
                if self.mode == "live_webcam" or bool(binding.device_name):
                    self._open_device_cap(binding.device_index, want_1080p=True)
                elif self._mv_cap is None:
                    mv_p = self.multiview_path or str(self.data_dir / "multiview_10split.mp4")
                    if Path(mv_p).exists():
                        self._mv_cap = cv2.VideoCapture(mv_p)

    def bind_camera_slot(
        self,
        cam_id: int,
        source_type: str,
        device_index: int = 0,
        device_name: str = "",
        file_path: str = "",
        multiview_slot: Optional[int] = None,
    ) -> CameraSlotBinding:
        """Directly assigns a video capture device, MP4 file, vMix 2x2 ROI, or ATEM Multiview ROI slot."""
        if cam_id in self._slot_file_caps:
            self._slot_file_caps[cam_id].release()
            del self._slot_file_caps[cam_id]
        self._slot_file_fps.pop(cam_id, None)
        self._slot_file_total_frames.pop(cam_id, None)
        self._slot_file_cur_idx.pop(cam_id, None)
        self._slot_file_cached.pop(cam_id, None)

        mv_slot = multiview_slot or cam_id
        if source_type == "disabled":
            self.active_channels.discard(cam_id)
            label = "꺼짐 (사용 안 함)"
        else:
            self.active_channels.add(cam_id)
            if source_type == "direct_device":
                label = f"장치 연결: {device_name or f'DirectShow #{device_index}'}"
            elif source_type == "video_file":
                label = f"파일: {Path(file_path).name}"
            elif source_type == "vmix_2x2_roi":
                label = f"vMix 2x2 #{mv_slot} ({device_name or f'Device #{device_index}'})"
            elif source_type == "multiview_roi":
                label = f"ATEM 멀티뷰 #{mv_slot}번 구역"
            elif source_type == "black_standby":
                label = "신호 대기 (검정 화면)"
            else:
                label = f"가상 카메라 #{cam_id}"

        binding = CameraSlotBinding(
            cam_id=cam_id,
            source_type=source_type,
            display_label=label,
            device_index=device_index,
            device_name=device_name,
            file_path=file_path,
            multiview_slot=mv_slot,
        )
        self.slot_bindings[cam_id] = binding
        self._open_bound_resources()
        return binding

    def set_active_channels(self, active_channels: Iterable[int]) -> None:
        valid = {int(c) for c in active_channels if int(c) in (1, 2, 3, 4)}
        if valid:
            self.active_channels = valid
            for cid in range(1, 5):
                if cid not in self.active_channels:
                    self.slot_bindings[cid] = CameraSlotBinding(
                        cam_id=cid,
                        source_type="disabled",
                        display_label="사용 안 함 (꺼짐)",
                    )
                elif self.slot_bindings.get(cid) and self.slot_bindings[cid].source_type == "disabled":
                    self._apply_mode_to_slot_bindings(self.mode)
                    break

    def set_mode(
        self,
        mode: str,
        quad_paths: Optional[Dict[int, str]] = None,
        multiview_path: Optional[str] = None,
        webcam_index: Optional[int] = None,
    ) -> None:
        if quad_paths:
            self.quad_paths = quad_paths
        if multiview_path:
            self.multiview_path = multiview_path
        if webcam_index is not None:
            self.webcam_index = int(webcam_index)
        self.frame_idx = 0
        self._apply_mode_to_slot_bindings(mode)

    def seek_frame(self, frame_idx: int) -> None:
        self.frame_idx = max(0, frame_idx)
        for cid, cap in self._slot_file_caps.items():
            cap.set(cv2.CAP_PROP_POS_FRAMES, self.frame_idx)
            self._slot_file_cur_idx[cid] = self.frame_idx - 1
            self._slot_file_cached.pop(cid, None)
        if self._mv_cap is not None:
            self._mv_cap.set(cv2.CAP_PROP_POS_FRAMES, self.frame_idx % TOTAL_FRAMES)

    def _read_video_file_synced(
        self,
        cid: int,
        wall_time_sec: Optional[float],
        ext_pos_ms: Optional[float],
    ) -> Tuple[np.ndarray, np.ndarray]:
        """
        Reads the exact frame for file slot `cid`:
          - Deterministic step mode (`wall_time_sec is None` and `ext_pos_ms is None`): reads next frame.
          - Real-time synced mode: computes target frame from `ext_pos_ms` (vMix Master Clock) or
            `wall_time_sec * native_fps` so 20/24/30/60fps files play at exact 1.0x speed with zero drift!
        """
        cap = self._slot_file_caps[cid]
        native_fps = self._slot_file_fps.get(cid, 30.0)
        total_f = self._slot_file_total_frames.get(cid, 0)
        cur_idx = self._slot_file_cur_idx.get(cid, -1)

        if ext_pos_ms is None and wall_time_sec is None:
            ok, frame = cap.read()
            if not ok or frame is None:
                cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                ok, frame = cap.read()
                cur_idx = 0
            else:
                cur_idx += 1
            self._slot_file_cur_idx[cid] = cur_idx
            if ok and frame is not None:
                lo = cv2.resize(frame, (CAM_W, CAM_H))
                self._slot_file_cached[cid] = (lo, frame)
                return lo, frame
            blk = make_no_signal_frame()
            return blk, blk

        # Compute exact target frame index from vMix ms clock (priority) or monotonic wall clock
        if ext_pos_ms is not None and ext_pos_ms >= 0.0:
            raw_target = int(round((ext_pos_ms / 1000.0) * native_fps))
        else:
            raw_target = int(round(max(0.0, float(wall_time_sec or 0.0)) * native_fps))

        target_idx = (raw_target % total_f) if total_f > 0 else raw_target

        # Reuse cached frame if target_idx hasn't advanced yet OR we ran slightly ahead (< ~100ms)
        # of the latest 4Hz vMix XML poll (time-normalized PLL phase-hold avoids costly H.264 seek jitter!)
        delta = target_idx - cur_idx
        hold_tol_frames = max(2, int(round(native_fps * 0.10)))
        if -hold_tol_frames <= delta <= 0 and cid in self._slot_file_cached:
            return self._slot_file_cached[cid]

        grab_max_frames = max(4, int(round(native_fps * 0.20)))
        if 1 <= delta <= grab_max_frames:
            # Smoothly grab intermediate frames (prevents 60fps slow-motion without costly keyframe seek!)
            for _ in range(delta - 1):
                cap.grab()
            ok, frame = cap.read()
        else:
            # Real timeline scrub / large jump (> 200ms) / loop wrap -> seek directly
            cap.set(cv2.CAP_PROP_POS_FRAMES, target_idx)
            ok, frame = cap.read()

        if not ok or frame is None:
            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ok, frame = cap.read()
            target_idx = 0

        self._slot_file_cur_idx[cid] = target_idx
        if ok and frame is not None:
            lo = cv2.resize(frame, (CAM_W, CAM_H))
            self._slot_file_cached[cid] = (lo, frame)
            return lo, frame

        blk = make_no_signal_frame()
        return blk, blk

    def read_next(
        self,
        wall_time_sec: Optional[float] = None,
        external_positions_ms: Optional[Dict[int, float]] = None,
    ) -> Tuple[Dict[int, np.ndarray], Dict, Optional[np.ndarray]]:
        t = float(wall_time_sec) if wall_time_sec is not None else ((self.frame_idx % 1200) / self.fps)
        ext_pos = external_positions_ms or {}

        needs_synthetic = any(b.source_type == "synthetic" for b in self.slot_bindings.values())
        raw_mv: Optional[np.ndarray] = None
        mv_cropped: Optional[Dict[int, np.ndarray]] = None
        vmix_2x2_lo: Optional[Dict[int, np.ndarray]] = None
        vmix_2x2_hi: Optional[Dict[int, np.ndarray]] = None

        # 1. Pre-read vMix 2x2 Virtual Camera (`vMix Video`) once for all slots -> 0ms drift!
        vmix_slots = [b for b in self.slot_bindings.values() if b.source_type == "vmix_2x2_roi"]
        if vmix_slots:
            dev_idx = vmix_slots[0].device_index
            if dev_idx in self._device_caps:
                ok, quad_f = self._device_caps[dev_idx].read()
                if ok and quad_f is not None:
                    raw_mv = quad_f
                    vmix_2x2_hi = crop_vmix_2x2_frame(quad_f, target_size=None)
                    vmix_2x2_lo = crop_vmix_2x2_frame(quad_f, target_size=(CAM_W, CAM_H))

        # 2. Pre-read ATEM 10-Split Multiview frame if any slot uses `multiview_roi`
        mv_slots = [b for b in self.slot_bindings.values() if b.source_type == "multiview_roi"]
        if mv_slots:
            mv_dev_idx = mv_slots[0].device_index if mv_slots[0].device_name else self.webcam_index
            want_live_mv = (self.mode == "live_webcam") or bool(mv_slots[0].device_name)
            if want_live_mv and mv_dev_idx in self._device_caps:
                ok, live_f = self._device_caps[mv_dev_idx].read()
                if ok and live_f is not None:
                    raw_mv = cv2.resize(live_f, (1920, 1080)) if live_f.shape[:2] != (1080, 1920) else live_f
                    mv_cropped = crop_atem_multiview_frame(raw_mv)
            if mv_cropped is None and self._mv_cap is not None and self._mv_cap.isOpened():
                ok, mv_f = self._mv_cap.read()
                if not ok or mv_f is None:
                    self._mv_cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    ok, mv_f = self._mv_cap.read()
                if ok and mv_f is not None:
                    raw_mv = mv_f
                    mv_cropped = crop_atem_multiview_frame(raw_mv)
            if mv_cropped is None and self.allow_synthetic_fallback:
                needs_synthetic = True

        if needs_synthetic:
            synth_frames, meta = render_four_cameras_at_time(t % 30.0)
        else:
            synth_frames = {}
            meta = {
                "gt_recommended_cams": [1, 2],
                "bpm": 0.0,
                "is_beat_peak": False,
                "audio_rms": 0.0,
                "audio_high_freq_energy": 0.0,
                "solo_instrument_cam": None,
                "phase_name": "Live",
                "beat_idx": 0,
                "downbeat": False,
            }

        if any(b.source_type == "multiview_roi" for b in self.slot_bindings.values()):
            if mv_cropped is None and self.allow_synthetic_fallback and synth_frames:
                pgm = meta["gt_recommended_cams"][0]
                pvw = meta["gt_recommended_cams"][1] if len(meta["gt_recommended_cams"]) > 1 else pgm
                raw_mv = compose_atem_10split_multiview(synth_frames, pgm, pvw, meta)
                mv_cropped = crop_atem_multiview_frame(raw_mv)

        channels: Dict[int, np.ndarray] = {}
        hires_channels: Dict[int, np.ndarray] = {}
        for cid in range(1, 5):
            binding = self.slot_bindings.get(cid)
            if cid not in self.active_channels or (binding and binding.source_type in ("disabled", "black_standby")):
                blk = make_no_signal_frame()
                channels[cid] = blk
                hires_channels[cid] = blk
                continue

            stype = binding.source_type if binding else "black_standby"
            if stype == "video_file" and cid in self._slot_file_caps:
                lo, hi = self._read_video_file_synced(cid, wall_time_sec, ext_pos.get(cid))
                channels[cid] = lo
                hires_channels[cid] = hi
            elif stype == "direct_device" and binding and binding.device_index in self._device_caps:
                cap = self._device_caps[binding.device_index]
                ok, frame = cap.read()
                if ok and frame is not None:
                    hires_channels[cid] = frame
                    channels[cid] = cv2.resize(frame, (CAM_W, CAM_H))
                else:
                    blk = make_no_signal_frame()
                    channels[cid] = blk
                    hires_channels[cid] = blk
            elif stype == "vmix_2x2_roi" and vmix_2x2_lo is not None and vmix_2x2_hi is not None:
                slot_idx = binding.multiview_slot if binding else cid
                channels[cid] = vmix_2x2_lo.get(slot_idx, make_no_signal_frame())
                hires_channels[cid] = vmix_2x2_hi.get(slot_idx, make_no_signal_frame())
            elif stype == "multiview_roi" and mv_cropped is not None:
                slot_idx = binding.multiview_slot if binding else cid
                f_mv = mv_cropped.get(slot_idx, make_no_signal_frame())
                channels[cid] = f_mv
                hires_channels[cid] = f_mv
            elif stype == "synthetic" and self.allow_synthetic_fallback:
                f_sy = synth_frames.get(cid, make_no_signal_frame())
                channels[cid] = f_sy
                hires_channels[cid] = f_sy
            else:
                blk = make_no_signal_frame()
                channels[cid] = blk
                hires_channels[cid] = blk

        self.last_hires_channels = hires_channels

        gt_filtered = [c for c in meta.get("gt_recommended_cams", [1, 2]) if c in self.active_channels]
        if not gt_filtered:
            gt_filtered = sorted(list(self.active_channels))
        meta_copy = dict(meta)
        meta_copy["gt_recommended_cams"] = gt_filtered
        meta_copy["active_channels"] = sorted(list(self.active_channels))

        self.frame_idx = (self.frame_idx + 1) % 1200
        return channels, meta_copy, raw_mv

    def close(self) -> None:
        for cap in self._slot_file_caps.values():
            cap.release()
        self._slot_file_caps.clear()
        self._slot_file_fps.clear()
        self._slot_file_total_frames.clear()
        self._slot_file_cur_idx.clear()
        self._slot_file_cached.clear()
        for cap in self._device_caps.values():
            cap.release()
        self._device_caps.clear()
        if self._mv_cap is not None:
            self._mv_cap.release()
            self._mv_cap = None
