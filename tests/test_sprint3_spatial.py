"""Sprint 3 spatial checks on the shipped bc1 calibration (floor polygon, reprojection, KR 2.5).

Ported from the processing repo. Its BEV-image benchmark is not ported (no BEV visualizer here).
"""

from __future__ import annotations

import json

import numpy as np

from backend.app.processing.geometry import SpatialMapper
from tests.geometry_helpers import BC1, RING_CAR


def test_floor_polygon_filtering():
    mapper = SpatialMapper(RING_CAR, calibration_path=BC1)
    assert mapper.is_playable((640.0, 500.0)) is True, "center floor must be inside"
    assert mapper.is_playable((350.0, 300.0)) is True, "upper arena floor must be inside"
    assert mapper.is_playable((50.0, 100.0)) is False, "top-left crowd area must be outside"
    assert mapper.is_playable((1200.0, 100.0)) is False, "top-right stands must be outside"
    assert mapper.is_playable((640.0, 100.0)) is False, "far upper barrier must be outside"
    assert mapper.is_playable((15.0, 10.0), is_floor=True) is True
    assert mapper.is_playable((-5.0, 10.0), is_floor=True) is False
    assert mapper.is_playable((15.0, 45.0), is_floor=True) is False


def test_homography_reprojection_accuracy():
    mapper = SpatialMapper(RING_CAR, calibration_path=BC1)
    calib = json.loads(BC1.read_text(encoding="utf-8"))
    errors = [
        float(np.hypot(*(np.array(mapper.pixel_to_floor(uv)) - np.array(xy))))
        for uv, xy in zip(
            calib["image_reference_pts_uv"], calib["world_reference_pts_ft"], strict=True
        )
    ]
    assert float(np.sqrt(np.mean(np.square(errors)))) < 0.50


def test_kr25_lens_undistortion_exploration():
    mapper = SpatialMapper(RING_CAR, calibration_path=BC1)
    points = [(640.0, 600.0), (640.0, 300.0), (1100.0, 240.0), (200.0, 240.0)]
    comparisons = mapper.compare_projection_methods(points)
    assert len(comparisons) == 4
    assert [c for c in comparisons if "far" in c.zone or "mid" in c.zone]
    assert all(c.discrepancy_ft >= 0.0 for c in comparisons)
