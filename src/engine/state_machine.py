"""
Pro Band Concert Broadcast Direction Rule Engine (`src/engine/state_machine.py`).

Implements authentic live music television / concert PD switching grammar on top of variable
camera counts (2, 3, or 4+ active cameras):
  1. Energy-Adaptive Tempo:
     - `QUIET` (Ballad/Verse) -> stretches hold duration (~1.35x) and prefers smooth `MIX` dissolve.
     - `GROOVE` (Standard)    -> exact user-configured `min_hold_sec` / `max_hold_sec`.
     - `CLIMAX` / `SOLO`      -> tightens hold duration (~0.75x) and prefers crisp on-beat `CUT`.
  2. Broadcast Shot Grammar:
     - **Establishing Shot**: boosts `WIDE` camera briefly upon entering `CLIMAX` from `QUIET`.
     - **Recency Penalty (Anti-Ping-Pong)**: decays recently used cameras so 3-4 cam rigs flow
       naturally around the band instead of oscillating 1 <-> 2.
     - **Camera Panning Protection**: excludes mid-pan/unsettled cameras from cut candidates and
       escapes if the live Program camera enters prolonged whip-pan (`PAN_EVASION_CUT`).
  3. PD Operator Priority & Safety Controls:
     - Per-camera **Pin/Lock** (`locked_cam`) and **Exclude/Mute** (`excluded_cams`).
     - Manual override grace window (`pd_override_grace_sec`) so AI never fights a human director.
  4. Genre Presets: `BALLAD`, `ROCK_BAND`, `FESTIVAL`.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Dict, Iterable, List, Optional, Set

from src.pipeline.vision_scorer import ChannelMetrics


GENRE_PRESETS: Dict[str, Dict] = {
    "BALLAD": {
        "label_kr": "🎹 발라드 / 어쿠스틱 (차분한 MIX 디졸브)",
        "min_hold_sec": 3.8,
        "max_hold_sec": 9.5,
        "switch_margin": 0.11,
        "transition_mode": "MIX",
        "transition_duration_sec": 1.0,
        "beat_sync_enabled": False,
    },
    "ROCK_BAND": {
        "label_kr": "🎸 록 / 밴드 라이브 (정박 CUT + 에너지 연동)",
        "min_hold_sec": 2.4,
        "max_hold_sec": 7.0,
        "switch_margin": 0.09,
        "transition_mode": "AI_AUTO",
        "transition_duration_sec": 0.6,
        "beat_sync_enabled": True,
    },
    "FESTIVAL": {
        "label_kr": "⚡ 페스티벌 / EDM (빠른 정박 CUT)",
        "min_hold_sec": 1.6,
        "max_hold_sec": 4.6,
        "switch_margin": 0.07,
        "transition_mode": "CUT",
        "transition_duration_sec": 0.4,
        "beat_sync_enabled": True,
    },
}


@dataclass
class RuleEngineConfig:
    min_hold_sec: float = 2.5
    max_hold_sec: float = 7.5
    switch_margin: float = 0.09
    beat_sync_enabled: bool = True
    beat_wait_window_sec: float = 0.45
    emergency_blur_frames: int = 2
    transition_mode: str = "AI_AUTO"  # "AI_AUTO" | "CUT" | "MIX" | "DIP" | "WIPE" | "DVE"
    transition_duration_sec: float = 0.7
    # Pro Band Broadcast Grammar Parameters
    energy_adaptive_tempo: bool = True
    recency_penalty_weight: float = 0.12
    recency_decay_sec: float = 6.0
    establishing_wide_boost: float = 0.16
    pd_override_grace_sec: float = 4.0
    pan_evasion_frames: int = 4


@dataclass
class SwitchDecision:
    timestamp: float
    state: str
    program_cam: int
    preview_cam: int
    active_cam_count: int
    switched: bool
    switch_reason: str
    current_shot_duration: float
    candidate_score_gap: float
    recommended_transition: str = "CUT"
    song_section: str = "GROOVE"
    effective_min_hold: float = 2.5
    effective_max_hold: float = 7.5
    locked_cam: Optional[int] = None

    def to_dict(self) -> Dict:
        return asdict(self)


class BroadcastStateMachine:
    """Finite State Machine governing ATEM/OBS/vMix Program/Preview selection for 2, 3, or 4 cameras."""

    def __init__(
        self,
        config: Optional[RuleEngineConfig] = None,
        initial_program: int = 1,
        initial_preview: int = 2,
    ) -> None:
        self.config = config or RuleEngineConfig()
        self.program_cam: int = initial_program
        self.preview_cam: int = initial_preview
        self.last_switch_time: float = 0.0
        self.state: str = "HOLD_LOCKED"
        self.armed_since: Optional[float] = None
        self.consecutive_blur_count: int = 0
        self.consecutive_pan_count: int = 0
        self.switch_history: List[Dict] = []
        self.auto_director_enabled: bool = True

        # Pro Broadcast Grammar & PD Priority State
        self.locked_cam: Optional[int] = None
        self.excluded_cams: Set[int] = set()
        self.pd_priority_enabled: bool = True
        self._pd_override_until: float = -1.0
        self._last_exit_time: Dict[int, float] = {}
        self._prev_song_section: str = "GROOVE"
        self._establishing_until: float = -1.0

    def reset(self, initial_program: int = 1) -> None:
        self.program_cam = initial_program
        self.preview_cam = 2 if initial_program != 2 else 1
        self.last_switch_time = 0.0
        self.state = "HOLD_LOCKED"
        self.armed_since = None
        self.consecutive_blur_count = 0
        self.consecutive_pan_count = 0
        self.switch_history.clear()
        self._pd_override_until = -1.0
        self._last_exit_time.clear()
        self._prev_song_section = "GROOVE"
        self._establishing_until = -1.0

    def set_locked_cam(self, cam_id: Optional[int]) -> None:
        """Pins a specific camera (`1..4`) so AI will hold it until unlocked, or `None` to release."""
        if cam_id is None:
            self.locked_cam = None
        elif int(cam_id) in (1, 2, 3, 4):
            self.locked_cam = int(cam_id)
            self.excluded_cams.discard(self.locked_cam)

    def set_camera_excluded(self, cam_id: int, excluded: bool) -> None:
        """Temporarily mutes/excludes a camera from AI selection (e.g., cameraman repositioning)."""
        cid = int(cam_id)
        if excluded:
            self.excluded_cams.add(cid)
            if self.locked_cam == cid:
                self.locked_cam = None
        else:
            self.excluded_cams.discard(cid)

    def apply_genre_preset(self, preset_key: str) -> Dict:
        preset = GENRE_PRESETS.get(preset_key.upper(), GENRE_PRESETS["ROCK_BAND"])
        self.config.min_hold_sec = float(preset["min_hold_sec"])
        self.config.max_hold_sec = float(preset["max_hold_sec"])
        self.config.switch_margin = float(preset["switch_margin"])
        self.config.transition_mode = str(preset["transition_mode"])
        self.config.transition_duration_sec = float(preset["transition_duration_sec"])
        self.config.beat_sync_enabled = bool(preset["beat_sync_enabled"])
        return preset

    def sync_external_tally(self, program_cam: int, preview_cam: int, timestamp: float) -> None:
        """Syncs internal state when an operator presses physical buttons on ATEM Mini Pro."""
        if program_cam in (1, 2, 3, 4) and program_cam != self.program_cam:
            self._last_exit_time[self.program_cam] = timestamp
            self.program_cam = program_cam
            self.last_switch_time = timestamp
            self.state = "EXTERNAL_OVERRIDE"
            self.armed_since = None
            if self.pd_priority_enabled:
                self._pd_override_until = timestamp + self.config.pd_override_grace_sec
        if preview_cam in (1, 2, 3, 4) and preview_cam != self.program_cam:
            self.preview_cam = preview_cam

    def _effective_hold_window(self, song_section: str) -> tuple[float, float]:
        min_h = self.config.min_hold_sec
        max_h = self.config.max_hold_sec
        if not self.config.energy_adaptive_tempo:
            return min_h, max_h

        sec = (song_section or "GROOVE").upper()
        if sec == "QUIET":
            return round(min_h * 1.35, 2), round(max_h * 1.30, 2)
        if sec in ("CLIMAX", "SOLO"):
            eff_min = max(1.0, round(min_h * 0.78, 2))
            eff_max = max(eff_min + 1.2, round(max_h * 0.78, 2))
            return eff_min, eff_max
        return min_h, max_h

    def _resolve_transition_style(
        self,
        state: str,
        score_gap: float = 0.0,
        song_section: str = "GROOVE",
    ) -> str:
        """Determines whether to use CUT or a smooth transition (MIX/DIP/WIPE/DVE)."""
        mode = (self.config.transition_mode or "AI_AUTO").upper()
        if mode in ("CUT", "MIX", "DIP", "WIPE", "DVE"):
            return mode
        if state in ("EMERGENCY_CUT", "SIGNAL_LOSS_CUT", "PAN_EVASION_CUT", "BEAT_SYNC_CUT") or score_gap >= 0.24:
            return "CUT"
        if (song_section or "GROOVE").upper() == "QUIET":
            return "MIX"
        if (song_section or "GROOVE").upper() in ("CLIMAX", "SOLO") and state != "FORCED_ROTATION":
            return "CUT"
        return "MIX"

    def _adjusted_candidate_score(
        self,
        m: ChannelMetrics,
        timestamp: float,
        song_section: str,
        camera_roles: Optional[Dict[int, str]],
    ) -> float:
        """Applies broadcast shot grammar (recency penalty & establishing wide boost) to raw score."""
        score = m.composite_score
        cid = m.cam_id

        # 1. Anti-Ping-Pong Recency Penalty (for non-current cameras that just left Program)
        if cid != self.program_cam and cid in self._last_exit_time and self.config.recency_penalty_weight > 0.0:
            dt = max(0.0, timestamp - self._last_exit_time[cid])
            if dt < self.config.recency_decay_sec:
                penalty = self.config.recency_penalty_weight * math.exp(-dt / max(1.0, self.config.recency_decay_sec * 0.45))
                score -= penalty

        # 2. Establishing Shot Boost (boost WIDE shot briefly on section climax transition)
        role = (camera_roles.get(cid) if camera_roles else getattr(m, "camera_role", "WIDE")) or "WIDE"
        if role.upper() == "WIDE" and timestamp <= self._establishing_until and cid != self.program_cam:
            score += self.config.establishing_wide_boost

        # 3. Mild preference for settled cameras over unsettled roaming cameras
        if not getattr(m, "is_settled", True):
            score -= 0.12

        return float(max(0.0, min(1.0, score)))

    def manual_cut(
        self,
        target_cam: int,
        timestamp: float,
        style: Optional[str] = None,
        active_cam_count: int = 4,
    ) -> SwitchDecision:
        """Executes an immediate manual transition to `target_cam` and activates PD Priority grace."""
        prev_pgm = self.program_cam
        if prev_pgm != target_cam:
            self._last_exit_time[prev_pgm] = timestamp
        self.program_cam = target_cam
        self.preview_cam = prev_pgm if prev_pgm != target_cam else (1 if target_cam != 1 else 2)
        self.last_switch_time = timestamp
        self.state = "MANUAL_OVERRIDE"
        self.armed_since = None
        self.consecutive_blur_count = 0
        self.consecutive_pan_count = 0
        if self.pd_priority_enabled:
            self._pd_override_until = timestamp + self.config.pd_override_grace_sec

        used_style = style or (
            "CUT" if self.config.transition_mode == "AI_AUTO" else self.config.transition_mode
        )

        event = {
            "timestamp": round(timestamp, 3),
            "from_cam": prev_pgm,
            "to_cam": target_cam,
            "state": "MANUAL_OVERRIDE",
            "reason": "Manual Operator Switch",
            "transition": used_style,
        }
        self.switch_history.append(event)
        return SwitchDecision(
            timestamp=round(timestamp, 3),
            state="MANUAL_OVERRIDE",
            program_cam=self.program_cam,
            preview_cam=self.preview_cam,
            active_cam_count=active_cam_count,
            switched=True,
            switch_reason="Manual Operator Switch",
            current_shot_duration=0.0,
            candidate_score_gap=0.0,
            recommended_transition=used_style,
            effective_min_hold=self.config.min_hold_sec,
            effective_max_hold=self.config.max_hold_sec,
            locked_cam=self.locked_cam,
        )

    def step(
        self,
        timestamp: float,
        metrics: Dict[int, ChannelMetrics],
        is_beat_peak: bool = False,
        active_channels: Optional[Iterable[int]] = None,
        song_section: str = "GROOVE",
        is_beat_anticipated: bool = False,
        camera_roles: Optional[Dict[int, str]] = None,
    ) -> SwitchDecision:
        """
        Evaluates current camera scores, audio triggers, and broadcast grammar for `timestamp`
        across any active subset of cameras (2, 3, or 4 cameras).
        """
        if timestamp < self.last_switch_time:
            self.last_switch_time = timestamp
            self._pd_override_until = -1.0
            self._last_exit_time.clear()

        shot_duration = max(0.0, timestamp - self.last_switch_time)
        sec = (song_section or "GROOVE").upper()
        if sec == "CLIMAX" and self._prev_song_section == "QUIET":
            self._establishing_until = timestamp + 3.0
        self._prev_song_section = sec

        eff_min_hold, eff_max_hold = self._effective_hold_window(sec)
        beat_trigger = bool(is_beat_peak or is_beat_anticipated)

        active_set: Optional[Set[int]] = set(active_channels) if active_channels is not None else None
        connected_cams = [
            m
            for m in metrics.values()
            if getattr(m, "enabled", True)
            and getattr(m, "has_signal", True)
            and (active_set is None or m.cam_id in active_set)
            and (m.cam_id not in self.excluded_cams)
        ]
        if not connected_cams:
            # Fallback if operator excluded all cameras accidentally
            connected_cams = [
                m
                for m in metrics.values()
                if getattr(m, "enabled", True) and getattr(m, "has_signal", True)
            ] or list(metrics.values())

        active_cam_count = len(connected_cams)

        # Rank non-blurry, non-panning connected cameras by grammar-adjusted score
        clean_cams = [m for m in connected_cams if (not m.is_blurry) and (not getattr(m, "is_panning", False))]
        if not clean_cams:
            clean_cams = [m for m in connected_cams if not m.is_blurry]
        if not clean_cams:
            clean_cams = connected_cams

        adj_scores: Dict[int, float] = {
            m.cam_id: self._adjusted_candidate_score(m, timestamp, sec, camera_roles)
            for m in connected_cams
        }
        ranked = sorted(clean_cams, key=lambda m: adj_scores[m.cam_id], reverse=True)

        best_overall = ranked[0].cam_id
        alternatives = [m for m in ranked if m.cam_id != self.program_cam]
        best_alt_metric = alternatives[0] if alternatives else ranked[0]
        self.preview_cam = best_alt_metric.cam_id

        # 0. Immediate recovery if current program_cam was disabled, excluded, or lost HDMI signal
        connected_ids = {m.cam_id for m in connected_cams}
        if self.program_cam not in connected_ids and best_overall != self.program_cam:
            return self._execute_switch(
                timestamp=timestamp,
                target_cam=best_overall,
                state="SIGNAL_LOSS_CUT",
                reason=f"Cam {self.program_cam} Disconnected/Excluded -> Auto Recovery to Cam {best_overall}",
                score_gap=best_alt_metric.composite_score,
                active_cam_count=active_cam_count,
                song_section=sec,
                eff_min=eff_min_hold,
                eff_max=eff_max_hold,
            )

        current_metric = metrics.get(self.program_cam, ranked[0])
        score_gap = round(adj_scores.get(best_alt_metric.cam_id, best_alt_metric.composite_score) - adj_scores.get(self.program_cam, current_metric.composite_score), 4)

        # 0b. Per-Camera Pin / Lock Mode
        if self.locked_cam is not None and self.locked_cam in connected_ids:
            if self.program_cam != self.locked_cam:
                return self._execute_switch(
                    timestamp=timestamp,
                    target_cam=self.locked_cam,
                    state="PIN_LOCK_CUT",
                    reason=f"Camera {self.locked_cam} Pinned/Locked by Operator",
                    score_gap=score_gap,
                    active_cam_count=active_cam_count,
                    song_section=sec,
                    eff_min=eff_min_hold,
                    eff_max=eff_max_hold,
                )
            return SwitchDecision(
                timestamp=round(timestamp, 3),
                state="CAM_LOCKED",
                program_cam=self.program_cam,
                preview_cam=self.preview_cam,
                active_cam_count=active_cam_count,
                switched=False,
                switch_reason=f"Cam {self.locked_cam} Pinned (AI Locked)",
                current_shot_duration=round(shot_duration, 2),
                candidate_score_gap=score_gap,
                recommended_transition=self._resolve_transition_style("HOLD_LOCKED", score_gap, sec),
                song_section=sec,
                effective_min_hold=eff_min_hold,
                effective_max_hold=eff_max_hold,
                locked_cam=self.locked_cam,
            )

        if not self.auto_director_enabled or active_cam_count <= 1:
            return SwitchDecision(
                timestamp=round(timestamp, 3),
                state="MANUAL_HOLD" if not self.auto_director_enabled else "SINGLE_CAM_LOCK",
                program_cam=self.program_cam,
                preview_cam=self.preview_cam,
                active_cam_count=active_cam_count,
                switched=False,
                switch_reason="Auto Director Paused" if not self.auto_director_enabled else "Single Active Camera Hold",
                current_shot_duration=round(shot_duration, 2),
                candidate_score_gap=score_gap,
                recommended_transition=self._resolve_transition_style("HOLD_LOCKED", score_gap, sec),
                song_section=sec,
                effective_min_hold=eff_min_hold,
                effective_max_hold=eff_max_hold,
                locked_cam=self.locked_cam,
            )

        # 1. Check Emergency Blur Evasion on current Program camera (always active even during PD grace)
        if current_metric.is_blurry:
            self.consecutive_blur_count += 1
        else:
            self.consecutive_blur_count = 0

        if (
            self.consecutive_blur_count >= self.config.emergency_blur_frames
            and best_alt_metric.cam_id != self.program_cam
        ):
            return self._execute_switch(
                timestamp=timestamp,
                target_cam=best_alt_metric.cam_id,
                state="EMERGENCY_CUT",
                reason=f"Emergency Blur Evasion (Cam {self.program_cam} Lap={current_metric.laplacian_var:.1f})",
                score_gap=score_gap,
                active_cam_count=active_cam_count,
                song_section=sec,
                eff_min=eff_min_hold,
                eff_max=eff_max_hold,
            )

        # 1b. Check Prolonged Whip-Pan Evasion on live Program camera
        if getattr(current_metric, "is_panning", False):
            self.consecutive_pan_count += 1
        else:
            self.consecutive_pan_count = 0

        if (
            self.consecutive_pan_count >= self.config.pan_evasion_frames
            and best_alt_metric.cam_id != self.program_cam
        ):
            return self._execute_switch(
                timestamp=timestamp,
                target_cam=best_alt_metric.cam_id,
                state="PAN_EVASION_CUT",
                reason=f"Whip-Pan Evasion (Cam {self.program_cam} Pan={getattr(current_metric, 'pan_velocity', 0.0):.1f}px)",
                score_gap=score_gap,
                active_cam_count=active_cam_count,
                song_section=sec,
                eff_min=eff_min_hold,
                eff_max=eff_max_hold,
            )

        # 1c. PD Operator Priority Grace Window (respects recent manual cuts)
        if self.pd_priority_enabled and timestamp < self._pd_override_until:
            rem = self._pd_override_until - timestamp
            self.state = "PD_PRIORITY_HOLD"
            return SwitchDecision(
                timestamp=round(timestamp, 3),
                state="PD_PRIORITY_HOLD",
                program_cam=self.program_cam,
                preview_cam=self.preview_cam,
                active_cam_count=active_cam_count,
                switched=False,
                switch_reason=f"PD Priority Hold ({rem:.1f}s remaining)",
                current_shot_duration=round(shot_duration, 2),
                candidate_score_gap=score_gap,
                recommended_transition=self._resolve_transition_style("HOLD_LOCKED", score_gap, sec),
                song_section=sec,
                effective_min_hold=eff_min_hold,
                effective_max_hold=eff_max_hold,
                locked_cam=self.locked_cam,
            )

        # 2. Enforce Minimum Shot Hold Time (`eff_min_hold`)
        if shot_duration < eff_min_hold:
            self.state = "HOLD_LOCKED"
            self.armed_since = None
            return SwitchDecision(
                timestamp=round(timestamp, 3),
                state=self.state,
                program_cam=self.program_cam,
                preview_cam=self.preview_cam,
                active_cam_count=active_cam_count,
                switched=False,
                switch_reason=f"Min Hold Lock ({shot_duration:.1f}s / {eff_min_hold:.1f}s) [{sec}]",
                current_shot_duration=round(shot_duration, 2),
                candidate_score_gap=score_gap,
                recommended_transition=self._resolve_transition_style("HOLD_LOCKED", score_gap, sec),
                song_section=sec,
                effective_min_hold=eff_min_hold,
                effective_max_hold=eff_max_hold,
                locked_cam=self.locked_cam,
            )

        # 3. Enforce Maximum Shot Duration Limit (`eff_max_hold` -> FORCED_ROTATION)
        if shot_duration >= eff_max_hold and best_alt_metric.cam_id != self.program_cam:
            return self._execute_switch(
                timestamp=timestamp,
                target_cam=best_alt_metric.cam_id,
                state="FORCED_ROTATION",
                reason=f"Max Hold Limit ({shot_duration:.1f}s >= {eff_max_hold:.1f}s) -> Cam {best_alt_metric.cam_id}",
                score_gap=score_gap,
                active_cam_count=active_cam_count,
                song_section=sec,
                eff_min=eff_min_hold,
                eff_max=eff_max_hold,
            )

        # 4. Standard Eligible Window (`eff_min_hold <= shot_duration < eff_max_hold`)
        if best_overall != self.program_cam and score_gap >= self.config.switch_margin:
            if not self.config.beat_sync_enabled or beat_trigger:
                beat_tag = " [Anticipated Beat]" if (is_beat_anticipated and not is_beat_peak) else (" [Beat Peak Sync]" if is_beat_peak else "")
                return self._execute_switch(
                    timestamp=timestamp,
                    target_cam=best_overall,
                    state="BEAT_SYNC_CUT" if beat_trigger else "SCORE_SWITCH",
                    reason=f"Best Shot Cam {best_overall} (+{score_gap:.2f} gap){beat_tag}",
                    score_gap=score_gap,
                    active_cam_count=active_cam_count,
                    song_section=sec,
                    eff_min=eff_min_hold,
                    eff_max=eff_max_hold,
                )
            else:
                if self.armed_since is None:
                    self.armed_since = timestamp
                self.state = "BEAT_ARMED"
                if (timestamp - self.armed_since) >= self.config.beat_wait_window_sec:
                    return self._execute_switch(
                        timestamp=timestamp,
                        target_cam=best_overall,
                        state="BEAT_WINDOW_CUT",
                        reason=f"Best Shot Cam {best_overall} (+{score_gap:.2f} gap, beat window elapsed)",
                        score_gap=score_gap,
                        active_cam_count=active_cam_count,
                        song_section=sec,
                        eff_min=eff_min_hold,
                        eff_max=eff_max_hold,
                    )
                return SwitchDecision(
                    timestamp=round(timestamp, 3),
                    state="BEAT_ARMED",
                    program_cam=self.program_cam,
                    preview_cam=best_overall,
                    active_cam_count=active_cam_count,
                    switched=False,
                    switch_reason=f"Armed for Beat Peak -> Cam {best_overall} (+{score_gap:.2f})",
                    current_shot_duration=round(shot_duration, 2),
                    candidate_score_gap=score_gap,
                    recommended_transition=self._resolve_transition_style("BEAT_ARMED", score_gap, sec),
                    song_section=sec,
                    effective_min_hold=eff_min_hold,
                    effective_max_hold=eff_max_hold,
                    locked_cam=self.locked_cam,
                )

        self.state = "ELIGIBLE"
        self.armed_since = None
        return SwitchDecision(
            timestamp=round(timestamp, 3),
            state=self.state,
            program_cam=self.program_cam,
            preview_cam=self.preview_cam,
            active_cam_count=active_cam_count,
            switched=False,
            switch_reason=f"Keeping Cam {self.program_cam} ({active_cam_count}-Cam | {sec})",
            current_shot_duration=round(shot_duration, 2),
            candidate_score_gap=score_gap,
            recommended_transition=self._resolve_transition_style("ELIGIBLE", score_gap, sec),
            song_section=sec,
            effective_min_hold=eff_min_hold,
            effective_max_hold=eff_max_hold,
            locked_cam=self.locked_cam,
        )

    def _execute_switch(
        self,
        timestamp: float,
        target_cam: int,
        state: str,
        reason: str,
        score_gap: float,
        active_cam_count: int = 4,
        song_section: str = "GROOVE",
        eff_min: float = 2.5,
        eff_max: float = 7.5,
    ) -> SwitchDecision:
        prev_cam = self.program_cam
        self._last_exit_time[prev_cam] = timestamp
        self.program_cam = target_cam
        self.preview_cam = prev_cam
        self.last_switch_time = timestamp
        self.state = "HOLD_LOCKED"
        self.armed_since = None
        self.consecutive_blur_count = 0
        self.consecutive_pan_count = 0
        used_style = self._resolve_transition_style(state, score_gap, song_section)

        self.switch_history.append(
            {
                "timestamp": round(timestamp, 3),
                "from_cam": prev_cam,
                "to_cam": target_cam,
                "state": state,
                "reason": reason,
                "score_gap": score_gap,
                "active_cam_count": active_cam_count,
                "transition": used_style,
                "song_section": song_section,
            }
        )
        return SwitchDecision(
            timestamp=round(timestamp, 3),
            state=state,
            program_cam=self.program_cam,
            preview_cam=self.preview_cam,
            active_cam_count=active_cam_count,
            switched=True,
            switch_reason=reason,
            current_shot_duration=0.0,
            candidate_score_gap=score_gap,
            recommended_transition=used_style,
            song_section=song_section,
            effective_min_hold=eff_min,
            effective_max_hold=eff_max,
            locked_cam=self.locked_cam,
        )
