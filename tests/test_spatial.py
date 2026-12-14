"""SpatialMapper: projection round-trip, floor polygon, venue profiles, calibration files.

Ported from the processing repo (tests/test_spatial.py) onto explicit calibration paths.
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from backend.app.config import load_config
from backend.app.processing.geometry import SpatialMapper
from tests.geometry_helpers import BC1, BC2, BODY_CAR, RING_CAR, ROOT


def test_spatial_mapper_roundtrip():
    mapper = SpatialMapper(RING_CAR)
    for u, v in [(400.0, 300.0), (640.0, 500.0), (800.0, 600.0), (250.0, 450.0)]:
        x, y = mapper.pixel_to_floor((u, v))
        u_back, v_back = mapper.floor_to_pixel((x, y))
        assert abs(u - u_back) < 0.05
        assert abs(v - v_back) < 0.05


def test_roundtrip_with_lens_undistortion():
    mapper = SpatialMapper(RING_CAR, calibration_path=BC1)
    assert mapper.apply_undistortion  # bc1 carries non-zero distortion coefficients
    for u, v in [(400.0, 300.0), (640.0, 500.0), (800.0, 600.0)]:
        u_back, v_back = mapper.floor_to_pixel(mapper.pixel_to_floor((u, v)))
        assert abs(u - u_back) < 0.5
        assert abs(v - v_back) < 0.5


def test_venue_profiles_come_from_venue_yaml():
    cfg = load_config(ROOT / "config" / "venue.yaml", ROOT, ROOT)
    ring, body = cfg.geometry.profiles["ring_car"], cfg.geometry.profiles["body_car"]
    assert (ring.car_radius_ft, ring.ground_offset_ft, ring.contact_slack_ft) == (2.75, 0.15, 0.50)
    assert (body.car_radius_ft, body.ground_offset_ft, body.contact_slack_ft) == (3.25, 0.45, 0.50)
    assert SpatialMapper(RING_CAR).contact_distance_threshold_ft == pytest.approx(6.0)
    assert SpatialMapper(BODY_CAR).contact_distance_threshold_ft == pytest.approx(7.0)


def test_floor_boundary_containment():
    mapper = SpatialMapper(RING_CAR)  # default 60 x 40 ft rectangle
    assert mapper.is_playable((30.0, 20.0), is_floor=True) is True
    assert mapper.is_playable((10.0, 10.0), is_floor=True) is True
    assert mapper.is_playable((-5.0, 20.0), is_floor=True) is False
    assert mapper.is_playable((75.0, 20.0), is_floor=True) is False
    assert mapper.is_playable((30.0, 55.0), is_floor=True) is False


def test_homography_calibration_from_points():
    mapper = SpatialMapper(RING_CAR)
    pixel_pts = [(100.0, 100.0), (500.0, 100.0), (500.0, 500.0), (100.0, 500.0)]
    world_pts = [(0.0, 0.0), (40.0, 0.0), (40.0, 40.0), (0.0, 40.0)]
    assert mapper.calibrate_from_points(pixel_pts, world_pts).shape == (3, 3)
    wx, wy = mapper.pixel_to_floor((300.0, 300.0))
    assert abs(wx - 20.0) < 0.5
    assert abs(wy - 20.0) < 0.5
    with pytest.raises(ValueError):
        mapper.calibrate_from_points(pixel_pts[:3], world_pts[:3])


def test_calibration_file_loading_and_floor_filter():
    mapper = SpatialMapper(RING_CAR, calibration_path=BC1)
    assert mapper.is_calibrated
    assert mapper.calib_resolution == (1280, 720)
    assert mapper.is_playable((640.0, 500.0)) is True
    assert mapper.is_playable((350.0, 300.0)) is True
    assert mapper.is_playable((50.0, 100.0)) is False  # crowd
    assert mapper.is_playable((1200.0, 100.0)) is False  # stands
    assert mapper.is_playable((640.0, 100.0)) is False  # far barrier
    assert mapper.is_playable((15.0, 10.0), is_floor=True) is True
    assert mapper.is_playable((-5.0, 10.0), is_floor=True) is False
    assert mapper.is_playable((15.0, 45.0), is_floor=True) is False


@pytest.mark.parametrize("calib", [BC1, BC2])
def test_reprojection_error_under_half_a_foot(calib):
    mapper = SpatialMapper(RING_CAR, calibration_path=calib)
    data = json.loads(calib.read_text(encoding="utf-8"))
    errors = [
        np.hypot(*(np.array(mapper.pixel_to_floor(uv)) - np.array(xy)))
        for uv, xy in zip(
            data["image_reference_pts_uv"], data["world_reference_pts_ft"], strict=True
        )
    ]
    assert float(np.sqrt(np.mean(np.square(errors)))) < 0.50


def test_missing_calibration_file_is_an_error_not_a_silent_fallback(tmp_path):
    with pytest.raises(FileNotFoundError):
        SpatialMapper(RING_CAR, calibration_path=tmp_path / "nope.json")


def test_no_calibration_is_flagged_uncalibrated():
    assert SpatialMapper(RING_CAR).is_calibrated is False
    assert SpatialMapper(RING_CAR, calibration_path=BC1).is_calibrated is True


def test_lens_undistortion_comparison():
    mapper = SpatialMapper(RING_CAR, calibration_path=BC1)
    points = [(640.0, 600.0), (640.0, 300.0), (1100.0, 240.0), (200.0, 240.0)]
    results = mapper.compare_projection_methods(points)
    assert len(results) == 4
    assert any("far" in r.zone or "mid" in r.zone for r in results)
    assert all(r.discrepancy_ft >= 0.0 for r in results)
