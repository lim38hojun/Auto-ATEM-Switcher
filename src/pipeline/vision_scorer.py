"""
Role-Aware Broadcast Computer Vision Scoring Pipeline (`src/pipeline/vision_scorer.py`).

Evaluates active camera streams (2, 3, or 4+) in real time (< 10ms total on CPU):
  1. Automatic No-Signal / Disconnected HDMI Port Detection (`has_signal`)
  2. Camera Role Profiles (`WIDE`, `VOCAL`, `INSTRUMENT`, `DRUM`, `ROAMING`):
     - Prevents Vocal face close-ups from permanently starving Wide stage shots or Drum/Guitar close-ups.
  3. Illumination-Invariant Performer Motion Energy:
     - Blends gradient-edge delta with mean-normalized luminance delta so concert strobes & moving
       stage lights do not trigger false motion spikes.
  4. Global Camera Panning & Settling Detection (`cv2.phaseCorrelate` at 160x90):
     - Flags mid-pan reframing cameras (`is_panning = True`) and waits for camera settling
       (`is_settled = True`) before allowing a clean broadcast cut.
  5. Sharpness & Blur Exclusion via Laplacian Variance (`cv2.Laplacian(gray, cv2.CV_64F).var()`)
  6. Round-Robin YuNet ONNX Face Detection (`cv2.FaceDetectorYN`, 7.5fps/channel at 30fps).
"""

from __future__ import annotations

import math
import os
from dataclasses import asdict, dataclass
from typing import Dict, Iterable, Optional, Set, Tuple

import cv2
import numpy as np


CAMERA_ROLES = ("WIDE", "VOCAL", "INSTRUMENT", "DRUM", "ROAMING")

CAMERA_ROLE_LABELS_KR: Dict[str, str] = {
    "WIDE": "전체 풀샷 (WIDE)",
    "VOCAL": "보컬 클로즈업 (VOCAL)",
    "INSTRUMENT": "기타/악기 솔로 (SOLO)",
    "DRUM": "드럼/리듬 (DRUM)",
    "ROAMING": "무빙/관객 (ROAMING)",
}

DEFAULT_CAMERA_ROLES: Dict[int, str] = {
    1: "WIDE",
    2: "VOCAL",
    3: "INSTRUMENT",
    4: "ROAMING",
}


@dataclass
class VisionConfig:
    w_framing: float = 0.48
    w_motion: float = 0.32
    w_sharpness: float = 0.20
    w_audio: float = 0.28
    blur_threshold: float = 45.0
    reference_sharpness: float = 220.0
    no_signal_luma_threshold: float = 7.5
    no_signal_std_threshold: float = 3.5
    pan_velocity_threshold: float = 4.5  # px/frame at 160x90
    pan_settle_frames: int = 8  # ~0.3-0.4s settling window


@dataclass
class ChannelMetrics:
    cam_id: int
    enabled: bool
    has_signal: bool
    framing_score: float
    motion_score: float
    sharpness_score: float
    laplacian_var: float
    audio_bonus: float
    is_blurry: bool
    edge_clipped: bool
    face_detected: bool
    composite_score: float
    subject_bbox: Tuple[int, int, int, int]
    # Extended Role & Camera-Motion Telemetry (backward-compatible defaults)
    camera_role: str = "WIDE"
    is_panning: bool = False
    pan_velocity: float = 0.0
    is_settled: bool = True

    def to_dict(self) -> Dict:
        return asdict(self)


class VisionScorer:
    """Computes normalized role-aware vision & audio composite scores for 2, 3, or 4 cameras."""

    YUNET_MODEL_PATH = "data/models/face_detection_yunet_2023mar.onnx"
    _FACE_DET_W, _FACE_DET_H = 320, 180
    _PAN_W, _PAN_H = 160, 90

    def __init__(
        self,
        config: Optional[VisionConfig] = None,
        camera_roles: Optional[Dict[int, str]] = None,
    ) -> None:
        self.config = config or VisionConfig()
        self.camera_roles: Dict[int, str] = dict(DEFAULT_CAMERA_ROLES)
        if camera_roles:
            for cid, role in camera_roles.items():
                self.set_camera_role(cid, role)

        self._prev_grays: Dict[int, np.ndarray] = {}
        self._prev_edges: Dict[int, np.ndarray] = {}
        self._prev_pan_frames: Dict[int, np.ndarray] = {}
        self._pan_cooldown: Dict[int, int] = {}
        self._hann_win = cv2.createHanningWindow((self._PAN_W, self._PAN_H), cv2.CV_32F)

        self._face_detector = None
        self._face_rr_counter: int = 0
        self._face_cache: Dict[int, list] = {}

        # Resolve YuNet ONNX path for both normal Python execution and PyInstaller frozen .exe
        import sys
        model_candidates = [self.YUNET_MODEL_PATH]
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            model_candidates.insert(0, os.path.join(meipass, self.YUNET_MODEL_PATH))
        model_path = next((p for p in model_candidates if os.path.exists(p)), None)

        if hasattr(cv2, "FaceDetectorYN") and model_path is not None:
            try:
                self._face_detector = cv2.FaceDetectorYN.create(
                    model_path,
                    "",
                    (self._FACE_DET_W, self._FACE_DET_H),
                    score_threshold=0.6,
                    nms_threshold=0.3,
                    top_k=5,
                )
            except Exception:
                self._face_detector = None

    def set_camera_role(self, cam_id: int, role: str) -> None:
        r_up = str(role).upper()
        if r_up in CAMERA_ROLES and cam_id in (1, 2, 3, 4):
            self.camera_roles[int(cam_id)] = r_up

    def reset_state(self) -> None:
        self._prev_grays.clear()
        self._prev_edges.clear()
        self._prev_pan_frames.clear()
        self._pan_cooldown.clear()
        self._face_cache.clear()
        self._face_rr_counter = 0

    def _check_has_video_signal(self, gray: np.ndarray) -> bool:
        """Detects unplugged ATEM HDMI ports (near-black static frames)."""
        mean_val = float(np.mean(gray))
        std_val = float(np.std(gray))
        if mean_val < self.config.no_signal_luma_threshold and std_val < self.config.no_signal_std_threshold:
            return False
        return True

    def _estimate_camera_pan(self, cam_id: int, gray: np.ndarray) -> Tuple[bool, float, bool]:
        """
        Estimates global camera pan/tilt velocity using fast 160x90 Phase Correlation.
        Returns `(is_panning, pan_velocity, is_settled)`.
        """
        tiny = cv2.resize(gray, (self._PAN_W, self._PAN_H), interpolation=cv2.INTER_AREA).astype(np.float32)
        prev = self._prev_pan_frames.get(cam_id)
        self._prev_pan_frames[cam_id] = tiny

        if prev is None or prev.shape != tiny.shape:
            self._pan_cooldown[cam_id] = 0
            return False, 0.0, True

        try:
            (dx, dy), response = cv2.phaseCorrelate(prev, tiny, self._hann_win)
            velocity = float(math.hypot(dx, dy)) if response >= 0.16 else 0.0
        except Exception:
            velocity = 0.0

        is_panning = velocity >= self.config.pan_velocity_threshold
        if is_panning:
            self._pan_cooldown[cam_id] = self.config.pan_settle_frames
        else:
            self._pan_cooldown[cam_id] = max(0, self._pan_cooldown.get(cam_id, 0) - 1)

        is_settled = (not is_panning) and (self._pan_cooldown.get(cam_id, 0) == 0)
        return is_panning, round(velocity, 2), is_settled

    def _detect_subject_and_framing(
        self,
        small_bgr: np.ndarray,
        role: str,
        cached_faces: Optional[list] = None,
    ) -> Tuple[float, Tuple[int, int, int, int], bool, bool]:
        """
        Role-aware framing scorer:
          - WIDE: evaluates balanced horizontal stage coverage & ensemble symmetry without
            penalizing small face sizes.
          - VOCAL: rewards centered YuNet face detection + clean headroom in Golden Rule zone.
          - INSTRUMENT / DRUM: blends face detection (if visible) with bright illuminated
            performer/instrument silhouette centering so close-ups of hands/drums score fairly.
          - ROAMING: rewards centered subject and penalizes edge clipping heavily.
        """
        h, w = small_bgr.shape[:2]
        faces = cached_faces if cached_faces is not None else []
        r_up = role.upper()

        # 1. WIDE Master Shot Role: score horizontal stage balance & visual richness
        if r_up == "WIDE":
            hsv = cv2.cvtColor(small_bgr, cv2.COLOR_BGR2HSV)
            fg_mask = cv2.inRange(hsv, (0, 30, 55), (180, 255, 255))
            fg_mask[: int(h * 0.12), :] = 0
            fg_mask[int(h * 0.88) :, :] = 0

            # Measure illuminated stage distribution across left/center/right thirds
            t1 = float(np.mean(fg_mask[:, : w // 3] > 0))
            t2 = float(np.mean(fg_mask[:, w // 3 : 2 * w // 3] > 0))
            t3 = float(np.mean(fg_mask[:, 2 * w // 3 :] > 0))
            total_occ = (t1 + t2 + t3) / 3.0
            symmetry = 1.0 - min(1.0, abs(t1 - t3) * 2.5)
            center_weight = min(1.0, t2 * 3.5)
            coverage_score = float(np.clip(1.0 - abs(total_occ - 0.28) * 2.2, 0.35, 1.0))

            face_bonus = 0.08 if len(faces) > 0 else 0.0
            framing = float(np.clip(0.45 * coverage_score + 0.30 * symmetry + 0.25 * center_weight + face_bonus, 0.25, 0.90))
            bbox = (int(w * 0.12), int(h * 0.18), int(w * 0.76), int(h * 0.64))
            return framing, bbox, False, len(faces) > 0

        # 2. Face-based framing (strongest for VOCAL and close-up shots)
        if len(faces) > 0:
            largest_face = max(faces, key=lambda f: f[2] * f[3])
            x, y, bw, bh = largest_face
            cx = x + bw * 0.5
            cy = y + bh * 0.5

            norm_dx = (cx - 0.50 * w) / (0.32 * w)
            norm_dy = (cy - 0.42 * h) / (0.34 * h)
            dist_sq = norm_dx * norm_dx + norm_dy * norm_dy
            center_score = math.exp(-1.15 * dist_sq)

            occupancy = (bw * bh) / float(w * h)
            size_bonus = min(1.0, max(0.45, occupancy * 15.0))

            edge_clipped = (cx > 0.76 * w) or (cx < 0.24 * w) or (x + bw > 0.96 * w) or (x < 0.04 * w)
            face_bonus = 0.16 if r_up == "VOCAL" else 0.10
            framing = 0.68 * center_score + 0.32 * size_bonus + face_bonus
            if edge_clipped:
                framing = max(0.12, framing - 0.40)

            return float(np.clip(framing, 0.0, 1.0)), (int(x), int(y), int(bw), int(bh)), edge_clipped, True

        # 3. Illuminated Performer Silhouette Contour Fallback (key for INSTRUMENT / DRUM / ROAMING)
        hsv = cv2.cvtColor(small_bgr, cv2.COLOR_BGR2HSV)
        fg_mask = cv2.inRange(hsv, (0, 35, 65), (180, 255, 255))
        fg_mask[: int(h * 0.14), :] = 0
        fg_mask[int(h * 0.86) :, :] = 0

        contours, _ = cv2.findContours(fg_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            return 0.30, (int(w * 0.3), int(h * 0.25), int(w * 0.4), int(h * 0.5)), False, False

        largest = max(contours, key=cv2.contourArea)
        area = cv2.contourArea(largest)
        if area < 40:
            return 0.32, (int(w * 0.3), int(h * 0.25), int(w * 0.4), int(h * 0.5)), False, False

        x, y, bw, bh = cv2.boundingRect(largest)
        cx = x + bw * 0.5
        cy = y + bh * 0.45

        norm_dx = (cx - 0.50 * w) / (0.32 * w)
        norm_dy = (cy - 0.44 * h) / (0.35 * h)
        dist_sq = norm_dx * norm_dx + norm_dy * norm_dy
        center_score = math.exp(-1.15 * dist_sq)

        occupancy = (bw * bh) / float(w * h)
        size_bonus = min(1.0, max(0.45, occupancy * 6.5))

        edge_clipped = (cx > 0.76 * w) or (cx < 0.24 * w) or (x + bw > 0.96 * w) or (x < 0.04 * w)
        role_offset = 0.06 if r_up in ("INSTRUMENT", "DRUM") else 0.0
        framing = 0.68 * center_score + 0.32 * size_bonus + role_offset
        if edge_clipped:
            framing = max(0.12, framing - 0.40)

        return float(np.clip(framing, 0.0, 1.0)), (x, y, bw, bh), edge_clipped, False

    def _compute_motion_energy(
        self, cam_id: int, gray: np.ndarray, bbox: Tuple[int, int, int, int]
    ) -> Tuple[float, float]:
        """
        Measures illumination-invariant net performer motion energy:
          - Combines mean-normalized luminance diff with Sobel edge-map diff so stage strobe
            flashes don't cause false motion spikes.
          - Subtracts border background camera shake from foreground subject motion.
        """
        # Mean-shifted luminance (cancels global strobe brightness jump)
        g_float = gray.astype(np.float32)
        g_norm = g_float - float(np.mean(g_float))

        # Fast Sobel edge magnitude (inherently invariant to uniform lighting shifts)
        gx = cv2.Sobel(gray, cv2.CV_16S, 1, 0, ksize=3)
        gy = cv2.Sobel(gray, cv2.CV_16S, 0, 1, ksize=3)
        edge_mag = cv2.convertScaleAbs(cv2.addWeighted(cv2.convertScaleAbs(gx), 0.5, cv2.convertScaleAbs(gy), 0.5, 0))

        prev_norm = self._prev_grays.get(cam_id)
        prev_edge = self._prev_edges.get(cam_id)
        self._prev_grays[cam_id] = g_norm
        self._prev_edges[cam_id] = edge_mag

        if prev_norm is None or prev_edge is None or prev_norm.shape != g_norm.shape:
            return 0.30, 0.0

        lum_diff = np.abs(g_norm - prev_norm)
        lum_diff[lum_diff < 7.0] = 0.0

        edge_diff = cv2.absdiff(edge_mag, prev_edge).astype(np.float32)
        edge_diff[edge_diff < 10.0] = 0.0

        # Blend illumination-normalized luminance delta (55%) + edge structure delta (45%)
        combined_diff = 0.55 * lum_diff + 0.45 * edge_diff

        h, w = gray.shape[:2]
        x, y, bw, bh = bbox
        x1, y1 = max(0, x), max(0, y)
        x2, y2 = min(w, x + bw), min(h, y + bh)

        fg_region = combined_diff[y1:y2, x1:x2]
        fg_energy = float(np.mean(fg_region)) if fg_region.size > 0 else float(np.mean(combined_diff))

        border_mask = np.ones_like(combined_diff, dtype=bool)
        border_mask[int(h * 0.15) : int(h * 0.85), int(w * 0.15) : int(w * 0.85)] = False
        bg_shake = float(np.mean(combined_diff[border_mask])) if np.any(border_mask) else 0.0

        net_energy = max(0.0, fg_energy - 0.85 * bg_shake)
        motion_score = float(np.clip(net_energy / 11.0, 0.08, 1.0))
        return motion_score, bg_shake

    def score_channel(
        self,
        cam_id: int,
        frame_bgr: np.ndarray,
        audio_bonus: float = 0.0,
        enabled: bool = True,
        cached_faces: Optional[list] = None,
        role: Optional[str] = None,
    ) -> ChannelMetrics:
        """Evaluates a single camera frame with role-aware framing, motion, pan, and blur analysis."""
        cam_role = (role or self.camera_roles.get(cam_id, "WIDE")).upper()
        small = cv2.resize(frame_bgr, (320, 180), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)

        has_signal = self._check_has_video_signal(gray)
        if not enabled or not has_signal:
            return ChannelMetrics(
                cam_id=cam_id,
                enabled=enabled,
                has_signal=has_signal,
                framing_score=0.0,
                motion_score=0.0,
                sharpness_score=0.0,
                laplacian_var=0.0,
                audio_bonus=0.0,
                is_blurry=True,
                edge_clipped=False,
                face_detected=False,
                composite_score=0.0,
                subject_bbox=(0, 0, 0, 0),
                camera_role=cam_role,
                is_panning=False,
                pan_velocity=0.0,
                is_settled=False,
            )

        lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        framing_score, small_bbox, edge_clipped, face_detected = self._detect_subject_and_framing(
            small, role=cam_role, cached_faces=cached_faces
        )
        motion_score, bg_shake = self._compute_motion_energy(cam_id, gray, small_bbox)
        is_panning, pan_velocity, is_settled = self._estimate_camera_pan(cam_id, gray)

        is_blurry = (lap_var < self.config.blur_threshold) or (
            bg_shake > 18.0 and lap_var < self.config.blur_threshold * 1.6
        )
        sharpness_score = float(np.clip(lap_var / self.config.reference_sharpness, 0.0, 1.0))

        sx = frame_bgr.shape[1] / 320.0
        sy = frame_bgr.shape[0] / 180.0
        scaled_bbox = (
            int(small_bbox[0] * sx),
            int(small_bbox[1] * sy),
            int(small_bbox[2] * sx),
            int(small_bbox[3] * sy),
        )

        # Role-aware weight balancing (always sums w_f + w_m + w_s = 1.0)
        wf, wm, ws = self.config.w_framing, self.config.w_motion, self.config.w_sharpness
        if cam_role in ("INSTRUMENT", "DRUM"):
            # Emphasize live fret/drumstick action slightly more than face framing
            wf, wm, ws = 0.36, 0.44, 0.20
        elif cam_role == "WIDE":
            # Emphasize clean stage framing & crisp sharpness over chaotic motion
            wf, wm, ws = 0.54, 0.20, 0.26

        if is_blurry:
            composite = round(0.05 * sharpness_score, 4)
        else:
            raw_score = (
                wf * framing_score
                + wm * motion_score
                + ws * sharpness_score
                + self.config.w_audio * audio_bonus
            )
            # Penalize camera mid-pan or unsettled roaming whip-pan
            if is_panning:
                raw_score *= 0.45
            elif not is_settled:
                raw_score *= 0.78
            composite = round(float(np.clip(raw_score, 0.0, 1.0)), 4)

        return ChannelMetrics(
            cam_id=cam_id,
            enabled=True,
            has_signal=True,
            framing_score=round(framing_score, 4),
            motion_score=round(motion_score, 4),
            sharpness_score=round(sharpness_score, 4),
            laplacian_var=round(lap_var, 2),
            audio_bonus=round(audio_bonus, 4),
            is_blurry=bool(is_blurry),
            edge_clipped=bool(edge_clipped),
            face_detected=bool(face_detected),
            composite_score=composite,
            subject_bbox=scaled_bbox,
            camera_role=cam_role,
            is_panning=bool(is_panning),
            pan_velocity=pan_velocity,
            is_settled=bool(is_settled),
        )

    def score_all_channels(
        self,
        channels: Dict[int, np.ndarray],
        audio_bonuses: Optional[Dict[int, float]] = None,
        active_channels: Optional[Iterable[int]] = None,
        camera_roles: Optional[Dict[int, str]] = None,
    ) -> Dict[int, ChannelMetrics]:
        """Scores all active channels with round-robin YuNet face detection and role profiles."""
        bonuses = audio_bonuses or {}
        active_set: Optional[Set[int]] = set(active_channels) if active_channels is not None else None
        roles_map = camera_roles or self.camera_roles

        sorted_cids = sorted(channels.keys())

        # Round-robin YuNet: run on ONE enabled channel per frame
        if self._face_detector is not None and sorted_cids:
            rr_cid = sorted_cids[self._face_rr_counter % len(sorted_cids)]
            if active_set is None or rr_cid in active_set:
                frame_small = cv2.resize(
                    channels[rr_cid],
                    (self._FACE_DET_W, self._FACE_DET_H),
                    interpolation=cv2.INTER_AREA,
                )
                _, detections = self._face_detector.detect(frame_small)
                if detections is not None and len(detections) > 0:
                    self._face_cache[rr_cid] = detections[:, :4].astype(int).tolist()
                else:
                    self._face_cache[rr_cid] = []
            self._face_rr_counter += 1

        return {
            cid: self.score_channel(
                cid,
                frame,
                audio_bonus=bonuses.get(cid, 0.0),
                enabled=(True if active_set is None else (cid in active_set)),
                cached_faces=self._face_cache.get(cid, None),
                role=roles_map.get(cid, self.camera_roles.get(cid, "WIDE")),
            )
            for cid, frame in sorted(channels.items())
        }
