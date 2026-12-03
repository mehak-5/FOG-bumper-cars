"""Crash state machine: Savitzky-Golay kinematics and the 3-condition crash criteria.

Ported from the processing repo (tests/test_kinematics.py). Its driver-reaction test is not
ported: those methods were not brought over. test_sprint4_kinematics.py there covers only the
track relinker and trajectory smoother, which are out of scope for this phase.
"""

from __future__ import annotations

import numpy as np

from backend.app.processing.crash import CrashStateMachine
from backend.app.processing.geometry import SpatialMapper
from backend.app.processing.types import Tracklet, TrackPoint
from tests.geometry_helpers import RING_CAR

FPS = 30.0


def point(
    spatial: SpatialMapper, f: int, xy: tuple[float, float], conf: float = 0.95
) -> TrackPoint:
    u, v = spatial.floor_to_pixel(xy)
    return TrackPoint(
        frame_idx=f,
        timestamp_sec=f / FPS,
        box_xyxy=np.array([u - 20, v - 20, u + 20, v + 20]),
        ground_point=(u, v),
        confidence=conf,
        world_point_ft=xy,
    )


def test_savgol_kinematics_velocity():
    spatial = SpatialMapper(RING_CAR)
    engine = CrashStateMachine(spatial_mapper=spatial)
    track = Tracklet(track_id=1)
    for i in range(20):  # 10 ft/s along +X
        track.add_point(point(spatial, i, (10.0 + i * (10.0 / FPS), 20.0)))

    kin = engine.compute_smoothed_kinematics(track)
    assert kin is not None
    assert abs(kin.speed_ft_s - 10.0) < 1.0
    assert abs(kin.heading_deg) < 5.0


def test_too_little_history_gives_no_kinematics():
    spatial = SpatialMapper(RING_CAR)
    track = Tracklet(track_id=1)
    track.add_point(point(spatial, 0, (10.0, 10.0)))
    assert CrashStateMachine(spatial_mapper=spatial).compute_smoothed_kinematics(track) is None


def test_refractory_period_defaults_to_two_seconds():
    assert CrashStateMachine(spatial_mapper=SpatialMapper(RING_CAR)).refractory_period_sec == 2.0


def test_3_condition_crash_detection():
    spatial = SpatialMapper(RING_CAR)  # contact threshold 2 * 2.75 + 0.5 = 6.0 ft
    engine = CrashStateMachine(spatial_mapper=spatial)
    track1, track2 = Tracklet(track_id=1), Tracklet(track_id=2)

    confirmed = []
    for f in range(25):
        if f <= 10:  # head-on approach, ~15 ft/s each
            p1, p2 = (15.0 + f * 0.5, 20.0), (25.0 - f * 0.5, 20.0)
        else:  # halted after impact
            p1, p2 = (20.0 + (f - 10) * 0.05, 20.0), (20.5 - (f - 10) * 0.05, 20.0)
        track1.add_point(point(spatial, f, p1))
        track2.add_point(point(spatial, f, p2))
        confirmed.extend(engine.process_frame([track1, track2], f, f / FPS))

    assert len(confirmed) == 1
    event = confirmed[0]
    assert {event.primary_car_id, event.secondary_car_id} == {1, 2}
    assert event.closing_speed_ft_s >= 1.5
    assert event.speed_drop_ratio >= 0.40
    assert event.pileup_count == 2
    assert event.to_dict()["event_id"] == event.event_id


def test_glancing_pass_no_false_alarm():
    spatial = SpatialMapper(RING_CAR)
    engine = CrashStateMachine(spatial_mapper=spatial)
    track1, track2 = Tracklet(track_id=1), Tracklet(track_id=2)

    confirmed = []
    for f in range(25):  # parallel, 15 ft apart: never in contact
        track1.add_point(point(spatial, f, (10.0 + f * 0.4, 10.0), 0.9))
        track2.add_point(point(spatial, f, (10.0 + f * 0.4, 25.0), 0.9))
        confirmed.extend(engine.process_frame([track1, track2], f, f / FPS))

    assert confirmed == []


def test_second_hit_inside_refractory_window_is_suppressed():
    spatial = SpatialMapper(RING_CAR)
    engine = CrashStateMachine(spatial_mapper=spatial)
    track1, track2 = Tracklet(track_id=1), Tracklet(track_id=2)

    def run(start: int) -> int:
        n = 0
        for k in range(25):
            f = start + k
            if k <= 10:
                p1, p2 = (15.0 + k * 0.5, 20.0), (25.0 - k * 0.5, 20.0)
            else:
                p1, p2 = (20.0 + (k - 10) * 0.05, 20.0), (20.5 - (k - 10) * 0.05, 20.0)
            track1.add_point(point(spatial, f, p1))
            track2.add_point(point(spatial, f, p2))
            n += len(engine.process_frame([track1, track2], f, f / FPS))
        return n

    assert run(0) == 1
    assert run(25) == 0  # starts < 2.0 s after the first crash (25 frames = 0.83 s)
