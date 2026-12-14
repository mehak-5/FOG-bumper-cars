"""Tests for floor_homography calibration import and normalized SpatialMapper calibration."""

from __future__ import annotations

import json

import cv2
import numpy as np
import pytest

from backend.app.processing.geometry import (
    SpatialMapper,
    import_floor_homography_bundle,
    scale_homography_to_feet,
    unit_to_feet_scale,
)
from tests.geometry_helpers import RING_CAR
from tools.import_floor_homography import main as import_cli_main


def test_unit_to_feet_scale():
    assert unit_to_feet_scale("ft") == pytest.approx(1.0)
    assert unit_to_feet_scale("m") == pytest.approx(1.0 / 0.3048)
    assert unit_to_feet_scale("mm") == pytest.approx(0.001 / 0.3048)
    with pytest.raises(ValueError, match="Unsupported unit"):
        unit_to_feet_scale("yards")


def test_scale_homography_to_feet():
    # Simple homography: 100 px = 1 m -> 100 px = 3.28084 ft
    h_meters = np.array([[0.01, 0.0, 0.0], [0.0, 0.01, 0.0], [0.0, 0.0, 1.0]])
    h_ft, h_inv_ft = scale_homography_to_feet(h_meters, "m")
    pt = cv2.perspectiveTransform(np.array([[[100.0, 200.0]]]), h_ft)[0, 0]
    assert pt[0] == pytest.approx(1.0 / 0.3048, rel=1e-5)
    assert pt[1] == pytest.approx(2.0 / 0.3048, rel=1e-5)
    back = cv2.perspectiveTransform(np.array([[[pt[0], pt[1]]]]), h_inv_ft)[0, 0]
    assert back[0] == pytest.approx(100.0, abs=1e-4)
    assert back[1] == pytest.approx(200.0, abs=1e-4)


def test_calibrate_from_points_rejects_outlier():
    world_pts = [
        (0.0, 0.0),
        (32.0, 0.0),
        (32.0, 15.0),
        (0.0, 15.0),
        (16.0, 0.0),
        (16.0, 15.0),
        (16.0, 7.5),
    ]
    h_true = np.array(
        [
            [0.04, 0.005, -8.0],
            [0.0, -0.04, 28.0],
            [0.0, 0.0005, 1.0],
        ],
        dtype=np.float64,
    )
    h_true_inv = np.linalg.inv(h_true)
    px_arr = cv2.perspectiveTransform(
        np.array(world_pts, dtype=np.float64).reshape(-1, 1, 2), h_true_inv
    ).reshape(-1, 2)
    pixel_pts = [(float(u), float(v)) for u, v in px_arr]
    # Corrupt one interior point by 120 px so RANSAC must reject it
    pixel_pts[6] = (pixel_pts[6][0] + 120.0, pixel_pts[6][1] - 90.0)

    mapper = SpatialMapper(RING_CAR)
    mapper.calibrate_from_points(pixel_pts, world_pts, ransac_threshold_px=3.0)
    wx, wy = mapper.pixel_to_floor(pixel_pts[0])
    assert (wx, wy) == pytest.approx(world_pts[0], abs=0.05)
    wx2, wy2 = mapper.pixel_to_floor(pixel_pts[2])
    assert (wx2, wy2) == pytest.approx(world_pts[2], abs=0.05)


def test_calibrate_from_points_mismatched_length_raises():
    mapper = SpatialMapper(RING_CAR)
    with pytest.raises(ValueError, match="same length"):
        mapper.calibrate_from_points([(0.0, 0.0)] * 4, [(0.0, 0.0)] * 5)


def test_import_session_bundle_loads_into_spatial_mapper(tmp_path):
    # Simulate a 32 ft x 14.7638 ft (9.7536 m x 4.5 m) arena calibrated in meters
    world_m = {
        "A": (0.0, 0.0),
        "B": (9.7536, 0.0),
        "C": (9.7536, 4.5),
        "D": (0.0, 4.5),
        "J": (4.8768, 2.25),
        "E": (4.8768, 0.0),
    }
    h_true_m = np.array(
        [
            [0.012, 0.002, -3.5],
            [0.0, -0.012, 8.2],
            [0.0, 0.0003, 1.0],
        ],
        dtype=np.float64,
    )
    h_inv_m = np.linalg.inv(h_true_m)

    sdir = tmp_path / "session"
    sdir.mkdir()
    (sdir / "H.json").write_text(
        json.dumps({"H": h_true_m.tolist(), "H_inv": h_inv_m.tolist(), "unit": "m"}),
        encoding="utf-8",
    )

    pts_lines = ["point_id,x,y,unit"] + [f"{pid},{xy[0]},{xy[1]},m" for pid, xy in world_m.items()]
    (sdir / "points.csv").write_text("\n".join(pts_lines), encoding="utf-8")

    pairs_lines = ["point_id,pixel_x,pixel_y"]
    for pid, xy in world_m.items():
        uv = cv2.perspectiveTransform(np.array([[[xy[0], xy[1]]]]), h_inv_m)[0, 0]
        pairs_lines.append(f"{pid},{uv[0]:.4f},{uv[1]:.4f}")
    (sdir / "pairs.csv").write_text("\n".join(pairs_lines), encoding="utf-8")

    (sdir / "floor.json").write_text(
        json.dumps({"unit": "m", "polygon_order": ["A", "B", "C", "D"]}),
        encoding="utf-8",
    )
    (sdir / "session_state.json").write_text(
        json.dumps({"image_width": 1280, "image_height": 720, "unit": "m"}),
        encoding="utf-8",
    )

    out_json = tmp_path / "arena_cam1.json"
    payload = import_floor_homography_bundle(
        session_dir=sdir,
        venue_id="ring_car",
        video_id="camera_1",
        output_path=out_json,
    )

    assert payload["reprojection_rmse_ft"] < 0.01
    assert payload["arena_dimensions_ft"]["width"] == pytest.approx(32.0, abs=0.01)
    assert payload["arena_dimensions_ft"]["length"] == pytest.approx(4.5 / 0.3048, abs=0.01)

    mapper = SpatialMapper(RING_CAR, calibration_path=out_json)
    assert mapper.is_calibrated
    assert mapper.calib_resolution == (1280, 720)
    assert mapper.is_playable((16.0, 7.0), is_floor=True) is True
    assert mapper.is_playable((-1.0, 7.0), is_floor=True) is False
    # Center point J in feet should round-trip through floor_to_pixel -> pixel_to_floor
    uv_j = mapper.floor_to_pixel((16.0, 2.25 / 0.3048))
    x_ft, y_ft = mapper.pixel_to_floor(uv_j)
    assert x_ft == pytest.approx(16.0, abs=0.02)
    assert y_ft == pytest.approx(2.25 / 0.3048, abs=0.02)


def test_cli_import_explicit_files(tmp_path):
    h_ft = np.array([[0.05, 0.0, 0.0], [0.0, 0.05, 0.0], [0.0, 0.0, 1.0]])
    h_path = tmp_path / "H.json"
    pts_path = tmp_path / "points.csv"
    pairs_path = tmp_path / "pairs.csv"
    out_path = tmp_path / "out_calib.json"

    h_path.write_text(
        json.dumps({"H": h_ft.tolist(), "H_inv": np.linalg.inv(h_ft).tolist(), "unit": "ft"}),
        encoding="utf-8",
    )
    pts_path.write_text(
        "point_id,x,y,unit\nA,0,0,ft\nB,20,0,ft\nC,20,10,ft\nD,0,10,ft\n",
        encoding="utf-8",
    )
    pairs_path.write_text(
        "point_id,pixel_x,pixel_y\nA,0,0\nB,400,0\nC,400,200\nD,0,200\n",
        encoding="utf-8",
    )

    rc = import_cli_main(
        [
            "--h-json",
            str(h_path),
            "--points",
            str(pts_path),
            "--pairs",
            str(pairs_path),
            "--width",
            "1280",
            "--height",
            "720",
            "--out",
            str(out_path),
        ]
    )
    assert rc == 0
    assert out_path.is_file()
    mapper = SpatialMapper(RING_CAR, calibration_path=out_path)
    assert mapper.pixel_to_floor((200.0, 100.0)) == pytest.approx((10.0, 5.0), abs=0.01)


def test_import_with_intrinsics_roundtrip(tmp_path):
    cam_k = np.array([[950.0, 0.0, 640.0], [0.0, 950.0, 360.0], [0.0, 0.0, 1.0]])
    dist = np.array([-0.12, 0.03, 0.0, 0.0, 0.0])
    world_ft = np.array([[0.0, 0.0], [30.0, 0.0], [30.0, 20.0], [0.0, 20.0]], dtype=np.float64)
    h_ft = np.array([[0.05, 0.0, -10.0], [0.0, -0.05, 32.0], [0.0, 0.001, 1.0]], dtype=np.float64)
    h_inv_ft = np.linalg.inv(h_ft)

    rect = cv2.perspectiveTransform(world_ft.reshape(-1, 1, 2), h_inv_ft).reshape(-1, 2)
    norm_x = (rect[:, 0] - cam_k[0, 2]) / cam_k[0, 0]
    norm_y = (rect[:, 1] - cam_k[1, 2]) / cam_k[1, 1]
    obj = np.column_stack([norm_x, norm_y, np.ones(len(rect))]).astype(np.float32)
    distorted_uv, _ = cv2.projectPoints(
        obj.reshape(-1, 1, 3), np.zeros(3), np.zeros(3), cam_k, dist
    )
    distorted_uv = distorted_uv.reshape(-1, 2)

    h_path = tmp_path / "H.json"
    pts_path = tmp_path / "points.csv"
    pairs_path = tmp_path / "pairs.csv"
    out_path = tmp_path / "calib_intrinsics.json"

    h_path.write_text(
        json.dumps(
            {
                "H": h_ft.tolist(),
                "H_inv": h_inv_ft.tolist(),
                "unit": "ft",
                "camera_matrix": cam_k.tolist(),
                "dist_coeffs": dist.tolist(),
            }
        ),
        encoding="utf-8",
    )
    pts_path.write_text(
        "point_id,x,y,unit\nA,0,0,ft\nB,30,0,ft\nC,30,20,ft\nD,0,20,ft\n",
        encoding="utf-8",
    )
    pairs_lines = ["point_id,pixel_x,pixel_y"] + [
        f"{pid},{uv[0]:.4f},{uv[1]:.4f}"
        for pid, uv in zip(["A", "B", "C", "D"], distorted_uv, strict=True)
    ]
    pairs_path.write_text("\n".join(pairs_lines), encoding="utf-8")

    payload = import_floor_homography_bundle(
        h_json_path=h_path,
        points_csv_path=pts_path,
        pairs_csv_path=pairs_path,
        resolution=(1280, 720),
        output_path=out_path,
    )
    assert payload["reprojection_rmse_ft"] < 0.05

    mapper = SpatialMapper(RING_CAR, calibration_path=out_path)
    assert mapper.apply_undistortion is True
    for uv, xy in zip(distorted_uv, world_ft, strict=True):
        wx, wy = mapper.pixel_to_floor((float(uv[0]), float(uv[1])))
        assert (wx, wy) == pytest.approx((float(xy[0]), float(xy[1])), abs=0.1)
