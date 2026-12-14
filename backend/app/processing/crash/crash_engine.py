"""Kinematics and the 3-condition crash state machine.

1. Savitzky-Golay smoothing of floor positions (feet) gives velocity, acceleration and heading.
2. A crash needs all three:
   - contact: distance <= r_i + r_j + slack for >= min_contact_frames frames,
   - closing speed >= min_closing_speed_ft_s before impact,
   - response within response_window_sec: speed drop >= min_speed_change_ratio, or heading
     change >= min_direction_change_deg.
3. A refractory period per car stops one collision being reported twice.
"""

from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from scipy.signal import savgol_filter

from backend.app.processing.geometry import SpatialMapper
from backend.app.processing.types import Tracklet

log = logging.getLogger(__name__)


@dataclass
class CarKinematics:
    """Kinematic state of a single bumper car at a specific frame."""

    track_id: int
    frame_idx: int
    timestamp_sec: float
    position_ft: tuple[float, float]  # (X_ft, Y_ft)
    velocity_xy_ft_s: tuple[float, float]  # (vx, vy)
    speed_ft_s: float
    acceleration_ft_s2: float
    heading_deg: float


@dataclass
class CrashEvent:
    """Represents a validated physical collision between bumper cars."""

    event_id: str
    timestamp_sec: float
    frame_idx: int
    primary_car_id: int
    secondary_car_id: int
    impact_point_world_ft: tuple[float, float]
    impact_point_pixel: tuple[float, float]
    closing_speed_ft_s: float
    speed_drop_ratio: float
    heading_deflection_deg: float
    pre_impact_speeds: dict[int, float]
    post_impact_speeds: dict[int, float]
    cars_involved: list[int] = field(default_factory=list)
    pileup_count: int = 2

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "timestamp_sec": round(self.timestamp_sec, 3),
            "frame_idx": self.frame_idx,
            "primary_car_id": self.primary_car_id,
            "secondary_car_id": self.secondary_car_id,
            "impact_point_world_ft": [round(c, 2) for c in self.impact_point_world_ft],
            "impact_point_pixel": [round(c, 1) for c in self.impact_point_pixel],
            "closing_speed_ft_s": round(self.closing_speed_ft_s, 2),
            "speed_drop_ratio": round(self.speed_drop_ratio, 3),
            "heading_deflection_deg": round(self.heading_deflection_deg, 1),
            "pre_impact_speeds": {k: round(v, 2) for k, v in self.pre_impact_speeds.items()},
            "post_impact_speeds": {k: round(v, 2) for k, v in self.post_impact_speeds.items()},
            "cars_involved": self.cars_involved,
            "pileup_count": self.pileup_count,
        }


class CrashStateMachine:
    """
    Evaluates multi-car kinematic state streams to detect, validate,
    and log crash events using the 3-condition physical state machine.
    """

    def __init__(
        self,
        spatial_mapper: SpatialMapper,
        savgol_window_len: int = 9,
        savgol_polyorder: int = 2,
        min_contact_frames: int = 2,
        min_closing_speed_ft_s: float = 1.5,
        min_speed_change_ratio: float = 0.40,
        min_direction_change_deg: float = 30.0,
        response_window_sec: float = 0.50,
        refractory_period_sec: float = 2.0,
    ) -> None:
        self.spatial = spatial_mapper
        self.savgol_window_len = (
            savgol_window_len if savgol_window_len % 2 == 1 else savgol_window_len + 1
        )
        self.savgol_polyorder = savgol_polyorder
        self.min_contact_frames = min_contact_frames
        self.min_closing_speed = min_closing_speed_ft_s
        self.min_speed_drop = min_speed_change_ratio
        self.min_direction_deflection = min_direction_change_deg
        self.response_window_sec = response_window_sec
        self.refractory_period_sec = refractory_period_sec

        # Pair contact tracker: (car_i, car_j) -> consecutive contact frames
        self.contact_duration: dict[tuple[int, int], int] = {}

        # Candidate collisions awaiting confirmation over response window:
        # (car_i, car_j) -> { 'init_time', 'init_frame', 'closing_speed', 'pre_speeds', ... }
        self.pending_crashes: dict[tuple[int, int], dict[str, Any]] = {}

        # Confirmed crashes list
        self.confirmed_crashes: list[CrashEvent] = []

        # Last confirmed collision timestamp per car ID to prevent duplicate triggers
        self.last_crash_time: dict[int, float] = {}

    def _get_car_pair_key(self, id1: int, id2: int) -> tuple[int, int]:
        """Returns sorted canonical tuple key for car pairs."""
        return (min(id1, id2), max(id1, id2))

    def _compute_closing_speed(self, kin1: CarKinematics, kin2: CarKinematics) -> float:
        """Condition 2: Computes line-of-centers approach closing speed in ft/s."""
        rx = kin2.position_ft[0] - kin1.position_ft[0]
        ry = kin2.position_ft[1] - kin1.position_ft[1]
        r_norm = math.sqrt(rx * rx + ry * ry)
        if r_norm < 1e-3:
            return 0.0
        rvx = kin2.velocity_xy_ft_s[0] - kin1.velocity_xy_ft_s[0]
        rvy = kin2.velocity_xy_ft_s[1] - kin1.velocity_xy_ft_s[1]
        return -(rx * rvx + ry * rvy) / r_norm

    def _evaluate_reaction(
        self,
        cand: dict[str, Any],
        kin1: CarKinematics,
        kin2: CarKinematics,
    ) -> tuple[bool, float, float]:
        """
        Condition 3: Evaluates post-impact kinetic response within the response window.
        Returns:
            tuple[bool, float, float]: (is_confirmed, max_speed_drop_ratio, max_deflection_deg)
        """
        id1, id2 = kin1.track_id, kin2.track_id
        pre_s1 = cand["pre_speeds"][id1]
        pre_s2 = cand["pre_speeds"][id2]
        curr_s1 = kin1.speed_ft_s
        curr_s2 = kin2.speed_ft_s

        delta_s1 = (pre_s1 - curr_s1) / max(pre_s1, 0.1)
        delta_s2 = (pre_s2 - curr_s2) / max(pre_s2, 0.1)
        max_speed_drop = float(max(delta_s1, delta_s2))

        deflect1 = abs((kin1.heading_deg - cand["pre_headings"][id1] + 180) % 360 - 180)
        deflect2 = abs((kin2.heading_deg - cand["pre_headings"][id2] + 180) % 360 - 180)
        max_deflection = float(max(deflect1, deflect2))

        is_confirmed = (max_speed_drop >= self.min_speed_drop) or (
            max_deflection >= self.min_direction_deflection
        )
        return is_confirmed, max_speed_drop, max_deflection

    def _detect_pileup_cluster(
        self,
        impact_world: tuple[float, float],
        threshold_dist: float,
        pair_key: tuple[int, int],
        kinematics_map: dict[int, CarKinematics],
    ) -> list[int]:
        """Detects multi-car pileups within contact range of impact midpoint."""
        cars_in_cluster = set(pair_key)
        for cid, kin_other in kinematics_map.items():
            if cid not in cars_in_cluster:
                d_other = self.spatial.compute_distance_ft(kin_other.position_ft, impact_world)
                if d_other <= threshold_dist * 1.5:
                    cars_in_cluster.add(cid)
        return sorted(list(cars_in_cluster))

    def compute_smoothed_kinematics(self, track: Tracklet) -> CarKinematics | None:
        """
        Applies Savitzky-Golay filtering to the tracklet's metric floor positions
        to calculate velocity (ft/s), acceleration (ft/s^2), and heading angle.
        """
        history_len = len(track.history)
        if history_len < 3:
            return None

        # Extract timestamps and world coordinates (X_ft, Y_ft)
        pts = list(track.history)
        times = np.array([p.timestamp_sec for p in pts], dtype=np.float64)

        # Convert ground points to world points if not already cached
        world_pts = []
        for p in pts:
            if p.world_point_ft is None:
                p.world_point_ft = self.spatial.pixel_to_floor(
                    (p.ground_point[0], p.ground_point[1])
                )
            world_pts.append(p.world_point_ft)

        xy_arr = np.array(world_pts, dtype=np.float64)  # (N, 2)

        # Adjust window size if history is shorter than configured window
        window = min(self.savgol_window_len, history_len)
        if window % 2 == 0:
            window -= 1
        poly = min(self.savgol_polyorder, window - 1)

        if window < 3 or poly < 1:
            dt = times[-1] - times[-2] if len(times) > 1 else 0.033
            dt = max(dt, 1e-4)
            vx = (xy_arr[-1, 0] - xy_arr[-2, 0]) / dt
            vy = (xy_arr[-1, 1] - xy_arr[-2, 1]) / dt
            speed = float(math.sqrt(vx * vx + vy * vy))
            heading = float(math.degrees(math.atan2(vy, vx)))
            return CarKinematics(
                track_id=track.track_id,
                frame_idx=pts[-1].frame_idx,
                timestamp_sec=times[-1],
                position_ft=(xy_arr[-1, 0], xy_arr[-1, 1]),
                velocity_xy_ft_s=(vx, vy),
                speed_ft_s=speed,
                acceleration_ft_s2=0.0,
                heading_deg=heading,
            )

        # Savitzky-Golay filtering on X and Y trajectories
        smoothed_x = savgol_filter(xy_arr[:, 0], window_length=window, polyorder=poly)
        smoothed_y = savgol_filter(xy_arr[:, 1], window_length=window, polyorder=poly)

        dt = np.mean(np.diff(times)) if len(times) > 1 else 0.033
        dt = max(float(dt), 1e-4)

        vx_arr = np.gradient(smoothed_x, dt)
        vy_arr = np.gradient(smoothed_y, dt)
        speed_arr = np.sqrt(vx_arr**2 + vy_arr**2)

        acc_arr = np.gradient(speed_arr, dt)

        curr_x, curr_y = smoothed_x[-1], smoothed_y[-1]
        curr_vx, curr_vy = vx_arr[-1], vy_arr[-1]
        curr_speed = float(speed_arr[-1])
        curr_acc = float(acc_arr[-1])
        curr_heading = float(math.degrees(math.atan2(curr_vy, curr_vx)))

        return CarKinematics(
            track_id=track.track_id,
            frame_idx=pts[-1].frame_idx,
            timestamp_sec=times[-1],
            position_ft=(curr_x, curr_y),
            velocity_xy_ft_s=(curr_vx, curr_vy),
            speed_ft_s=curr_speed,
            acceleration_ft_s2=curr_acc,
            heading_deg=curr_heading,
        )

    def process_frame(
        self,
        active_tracks: list[Tracklet],
        frame_idx: int,
        timestamp_sec: float,
    ) -> list[CrashEvent]:
        """
        Main kinematic evaluation loop executed per frame.
        Evaluates active car pairs against the 3-condition physical state machine.

        Returns:
            List of newly confirmed CrashEvent instances.
        """
        new_confirmed: list[CrashEvent] = []

        # 1. Compute kinematics for all active cars
        kinematics_map: dict[int, CarKinematics] = {}
        for tr in active_tracks:
            kin = self.compute_smoothed_kinematics(tr)
            if kin is not None:
                kinematics_map[tr.track_id] = kin

        car_ids = list(kinematics_map.keys())
        r_car = self.spatial.config.car_radius_ft
        slack = self.spatial.config.contact_slack_ft
        threshold_dist = (r_car + r_car) + slack  # r_i + r_j + slack

        # 2. Check all pairwise interactions
        observed_contacts: set[tuple[int, int]] = set()

        for i in range(len(car_ids)):
            for j in range(i + 1, len(car_ids)):
                id1, id2 = car_ids[i], car_ids[j]
                pair_key = self._get_car_pair_key(id1, id2)

                kin1 = kinematics_map[id1]
                kin2 = kinematics_map[id2]

                dist = self.spatial.compute_distance_ft(kin1.position_ft, kin2.position_ft)

                # Condition 1: Contact Proximity
                if dist <= threshold_dist:
                    observed_contacts.add(pair_key)
                    self.contact_duration[pair_key] = self.contact_duration.get(pair_key, 0) + 1

                    # Contact held long enough and neither car is in its refractory cool-down
                    if self.contact_duration[pair_key] >= self.min_contact_frames:
                        last_t1 = self.last_crash_time.get(id1, -999.0)
                        last_t2 = self.last_crash_time.get(id2, -999.0)

                        if (timestamp_sec - last_t1 >= self.refractory_period_sec) and (
                            timestamp_sec - last_t2 >= self.refractory_period_sec
                        ):
                            # Condition 2: Closing Speed
                            closing_speed = self._compute_closing_speed(kin1, kin2)

                            if pair_key not in self.pending_crashes:
                                if closing_speed >= self.min_closing_speed:
                                    mid_world = (
                                        (kin1.position_ft[0] + kin2.position_ft[0]) / 2.0,
                                        (kin1.position_ft[1] + kin2.position_ft[1]) / 2.0,
                                    )
                                    mid_px = self.spatial.floor_to_pixel(mid_world)

                                    self.pending_crashes[pair_key] = {
                                        "init_frame": frame_idx,
                                        "init_time": timestamp_sec,
                                        "closing_speed": closing_speed,
                                        "impact_world": mid_world,
                                        "impact_pixel": mid_px,
                                        "pre_speeds": {id1: kin1.speed_ft_s, id2: kin2.speed_ft_s},
                                        "pre_headings": {
                                            id1: kin1.heading_deg,
                                            id2: kin2.heading_deg,
                                        },
                                    }
                else:
                    if pair_key in self.contact_duration:
                        del self.contact_duration[pair_key]

        # 3. Evaluate Condition 3 (Response Window) for pending candidate crashes
        for pair_key, cand in list(self.pending_crashes.items()):
            id1, id2 = pair_key
            elapsed = timestamp_sec - cand["init_time"]

            if id1 in kinematics_map and id2 in kinematics_map:
                kin1 = kinematics_map[id1]
                kin2 = kinematics_map[id2]

                is_confirmed, max_speed_drop, max_deflection = self._evaluate_reaction(
                    cand, kin1, kin2
                )

                if is_confirmed:
                    cars_in_cluster = self._detect_pileup_cluster(
                        cand["impact_world"], threshold_dist, pair_key, kinematics_map
                    )

                    crash = CrashEvent(
                        event_id=f"crash_{uuid.uuid4().hex[:8]}",
                        timestamp_sec=cand["init_time"],
                        frame_idx=cand["init_frame"],
                        primary_car_id=id1,
                        secondary_car_id=id2,
                        impact_point_world_ft=cand["impact_world"],
                        impact_point_pixel=cand["impact_pixel"],
                        closing_speed_ft_s=cand["closing_speed"],
                        speed_drop_ratio=float(max(max_speed_drop, 0.0)),
                        heading_deflection_deg=float(max_deflection),
                        pre_impact_speeds=cand["pre_speeds"],
                        post_impact_speeds={id1: kin1.speed_ft_s, id2: kin2.speed_ft_s},
                        cars_involved=cars_in_cluster,
                        pileup_count=len(cars_in_cluster),
                    )

                    self.confirmed_crashes.append(crash)
                    new_confirmed.append(crash)

                    # Update 2.0s refractory timers for all involved cars
                    for cid in cars_in_cluster:
                        self.last_crash_time[cid] = timestamp_sec

                    log.info(
                        f"CRASH CONFIRMED: Cars {pair_key} @ t={cand['init_time']:.2f}s | "
                        f"Closing Speed: {cand['closing_speed']:.2f} ft/s | "
                        f"Speed Drop: {max_speed_drop * 100:.1f}% | "
                        f"Deflection: {max_deflection:.1f} deg | Pileup: {len(cars_in_cluster)}"
                    )

                    del self.pending_crashes[pair_key]
                    continue

            # Expire pending crash if response window exceeded without confirmation
            if elapsed > self.response_window_sec:
                del self.pending_crashes[pair_key]

        return new_confirmed
