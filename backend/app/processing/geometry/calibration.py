"""Import and convert floor_homography calibration artifacts into SpatialMapper format."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from backend.app.core.atomic import atomic_write_json

UNIT_TO_METERS: dict[str, float] = {
    "mm": 0.001,
    "cm": 0.01,
    "m": 1.0,
    "ft": 0.3048,
    "in": 0.0254,
}


def unit_to_feet_scale(unit: str) -> float:
    """Return multiplicative scale factor converting *unit* into feet."""
    norm = unit.strip().lower()
    if norm not in UNIT_TO_METERS:
        supported = ", ".join(sorted(UNIT_TO_METERS))
        raise ValueError(f"Unsupported unit '{unit}'. Expected one of: {supported}")
    return UNIT_TO_METERS[norm] / UNIT_TO_METERS["ft"]


def scale_homography_to_feet(H: np.ndarray, unit: str) -> tuple[np.ndarray, np.ndarray]:
    """Scale a pixel -> world homography from *unit* to feet and compute its inverse."""
    h_arr = np.asarray(H, dtype=np.float64)
    if h_arr.shape != (3, 3):
        raise ValueError(f"Expected 3x3 homography matrix, got {h_arr.shape}")

    scale = unit_to_feet_scale(unit)
    s_mat = np.diag([scale, scale, 1.0])
    h_ft = s_mat @ h_arr
    if abs(h_ft[2, 2]) > 1e-12:
        h_ft = h_ft / h_ft[2, 2]

    h_inv_ft = np.linalg.inv(h_ft)
    if abs(h_inv_ft[2, 2]) > 1e-12:
        h_inv_ft = h_inv_ft / h_inv_ft[2, 2]
    return h_ft, h_inv_ft


def load_points_csv(path: str | Path) -> tuple[dict[str, tuple[float, float]], str]:
    """Load world points CSV (point_id, x, y[, unit]) produced by floor_homography."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Points CSV not found: {p}")

    points: dict[str, tuple[float, float]] = {}
    unit = "m"
    with p.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            pid = str(row["point_id"]).strip()
            points[pid] = (float(row["x"]), float(row["y"]))
            if row.get("unit"):
                unit = str(row["unit"]).strip()
    if not points:
        raise ValueError(f"No points found in {p}")
    return points, unit


def load_pairs_csv(path: str | Path) -> list[tuple[str, float, float]]:
    """Load pixel correspondence CSV (point_id, pixel_x, pixel_y)."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Pairs CSV not found: {p}")

    pairs: list[tuple[str, float, float]] = []
    with p.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            pairs.append(
                (
                    str(row["point_id"]).strip(),
                    float(row["pixel_x"]),
                    float(row["pixel_y"]),
                )
            )
    if not pairs:
        raise ValueError(f"No correspondence pairs found in {p}")
    return pairs


def load_homography_json(path: str | Path) -> dict[str, Any]:
    """Load floor_homography H.json (supports either 'H' or 'homography_matrix')."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Homography JSON not found: {p}")
    data = json.loads(p.read_text(encoding="utf-8"))
    raw_h = data.get("H") or data.get("homography_matrix")
    if raw_h is None:
        raise ValueError(f"{p} does not contain 'H' or 'homography_matrix'")
    h = np.array(raw_h, dtype=np.float64)
    if h.shape != (3, 3):
        raise ValueError(f"{p} homography matrix must be 3x3, got {h.shape}")

    raw_k = data.get("camera_matrix") or data.get("camera_matrix_k")
    raw_d = data.get("dist_coeffs")
    return {
        "H": h,
        "unit": data.get("unit"),
        "camera_matrix": np.array(raw_k, dtype=np.float64) if raw_k is not None else None,
        "dist_coeffs": np.array(raw_d, dtype=np.float64) if raw_d is not None else None,
    }


def _project_world_to_pixel(
    world_pts_ft: list[list[float]],
    h_inv_ft: np.ndarray,
    camera_matrix: np.ndarray | None,
    dist_coeffs: np.ndarray | None,
) -> list[list[float]]:
    if not world_pts_ft:
        return []
    pts = np.array(world_pts_ft, dtype=np.float64).reshape(-1, 1, 2)
    rect = cv2.perspectiveTransform(pts, h_inv_ft).reshape(-1, 2)
    if camera_matrix is not None and dist_coeffs is not None and np.any(dist_coeffs != 0):
        norm_x = (rect[:, 0] - camera_matrix[0, 2]) / camera_matrix[0, 0]
        norm_y = (rect[:, 1] - camera_matrix[1, 2]) / camera_matrix[1, 1]
        obj = np.column_stack([norm_x, norm_y, np.ones(len(rect))]).astype(np.float32)
        proj, _ = cv2.projectPoints(
            obj.reshape(-1, 1, 3),
            np.zeros(3),
            np.zeros(3),
            camera_matrix,
            dist_coeffs,
        )
        rect = proj.reshape(-1, 2)
    return [[round(float(u), 2), round(float(v), 2)] for u, v in rect]


def build_calibration_payload(
    *,
    H: np.ndarray,
    unit: str,
    resolution: tuple[int, int],
    venue_id: str = "ring_car",
    video_id: str = "camera_1",
    world_points_by_id: dict[str, tuple[float, float]] | None = None,
    pixel_pairs: list[tuple[str, float, float]] | None = None,
    polygon_order: list[str] | None = None,
    camera_matrix: np.ndarray | None = None,
    dist_coeffs: np.ndarray | None = None,
) -> dict[str, Any]:
    """Build a SpatialMapper calibration JSON dict in feet from floor_homography outputs."""
    width_px, height_px = int(resolution[0]), int(resolution[1])
    if width_px <= 0 or height_px <= 0:
        raise ValueError(f"Resolution must be positive, got {resolution}")

    scale = unit_to_feet_scale(unit)
    h_ft, h_inv_ft = scale_homography_to_feet(H, unit)

    points_ft: dict[str, tuple[float, float]] = {}
    if world_points_by_id:
        points_ft = {
            pid: (float(xy[0]) * scale, float(xy[1]) * scale)
            for pid, xy in world_points_by_id.items()
        }

    image_ref_uv: list[list[float]] = []
    world_ref_ft: list[list[float]] = []
    if pixel_pairs:
        for pid, px, py in pixel_pairs:
            if pid not in points_ft:
                raise ValueError(f"Correspondence '{pid}' is missing from world points")
            wx, wy = points_ft[pid]
            image_ref_uv.append([round(float(px), 3), round(float(py), 3)])
            world_ref_ft.append([round(wx, 4), round(wy, 4)])

    floor_poly_ft: list[list[float]] = []
    if polygon_order and points_ft:
        missing = [pid for pid in polygon_order if pid not in points_ft]
        if missing:
            raise ValueError(f"polygon_order references unknown points: {missing}")
        floor_poly_ft = [
            [round(points_ft[pid][0], 4), round(points_ft[pid][1], 4)] for pid in polygon_order
        ]

    extent_pts = floor_poly_ft or world_ref_ft or [[x, y] for x, y in points_ft.values()]
    if extent_pts:
        arr = np.array(extent_pts, dtype=np.float64)
        arena_w = float(arr[:, 0].max() - arr[:, 0].min())
        arena_l = float(arr[:, 1].max() - arr[:, 1].min())
    else:
        arena_w = 0.0
        arena_l = 0.0

    floor_poly_uv = _project_world_to_pixel(floor_poly_ft, h_inv_ft, camera_matrix, dist_coeffs)

    rmse_ft = 0.0
    if image_ref_uv:
        uv_arr = np.array(image_ref_uv, dtype=np.float64).reshape(-1, 1, 2)
        if camera_matrix is not None and dist_coeffs is not None and np.any(dist_coeffs != 0):
            uv_arr = cv2.undistortPoints(uv_arr, camera_matrix, dist_coeffs, P=camera_matrix)
        pred_ft = cv2.perspectiveTransform(uv_arr, h_ft).reshape(-1, 2)
        gt_ft = np.array(world_ref_ft, dtype=np.float64)
        rmse_ft = float(np.sqrt(np.mean(np.sum((pred_ft - gt_ft) ** 2, axis=1))))

    payload: dict[str, Any] = {
        "version": "1.0.0",
        "video_id": video_id,
        "venue_id": venue_id,
        "resolution": {"width": width_px, "height": height_px},
        "arena_dimensions_ft": {
            "width": round(arena_w, 4),
            "length": round(arena_l, 4),
        },
        "image_reference_pts_uv": image_ref_uv,
        "world_reference_pts_ft": world_ref_ft,
        "floor_polygon_uv": floor_poly_uv,
        "floor_polygon_ft": floor_poly_ft,
        "homography_matrix": h_ft.tolist(),
        "homography_inv_matrix": h_inv_ft.tolist(),
        "reprojection_rmse_ft": round(rmse_ft, 6),
    }
    if camera_matrix is not None:
        payload["camera_matrix_k"] = np.asarray(camera_matrix, dtype=np.float64).tolist()
    if dist_coeffs is not None:
        payload["dist_coeffs"] = np.asarray(dist_coeffs, dtype=np.float64).tolist()
    return payload


def _resolve_image_resolution(image_path: Path) -> tuple[int, int]:
    img = cv2.imread(str(image_path))
    if img is None:
        raise ValueError(f"Could not read image for resolution: {image_path}")
    h, w = img.shape[:2]
    return int(w), int(h)


def import_floor_homography_bundle(
    *,
    session_dir: str | Path | None = None,
    h_json_path: str | Path | None = None,
    points_csv_path: str | Path | None = None,
    pairs_csv_path: str | Path | None = None,
    floor_json_path: str | Path | None = None,
    image_path: str | Path | None = None,
    resolution: tuple[int, int] | None = None,
    venue_id: str = "ring_car",
    video_id: str = "camera_1",
    output_path: str | Path | None = None,
) -> dict[str, Any]:
    """Load artifacts from a floor_homography session or explicit files and convert to ft JSON."""
    sdir = Path(session_dir) if session_dir is not None else None
    state: dict[str, Any] = {}
    if sdir is not None:
        state_file = sdir / "session_state.json"
        if state_file.is_file():
            state = json.loads(state_file.read_text(encoding="utf-8"))

    h_path = Path(h_json_path) if h_json_path else (sdir / "H.json" if sdir else None)
    if h_path is None:
        raise ValueError("Provide either session_dir or h_json_path")
    h_bundle = load_homography_json(h_path)

    pts_path = Path(points_csv_path) if points_csv_path else (sdir / "points.csv" if sdir else None)
    world_points: dict[str, tuple[float, float]] | None = None
    pts_unit: str | None = None
    if pts_path is not None and pts_path.is_file():
        world_points, pts_unit = load_points_csv(pts_path)
    elif state.get("points"):
        world_points = {k: (float(v[0]), float(v[1])) for k, v in state["points"].items()}
        pts_unit = state.get("unit")

    pairs_path = Path(pairs_csv_path) if pairs_csv_path else (sdir / "pairs.csv" if sdir else None)
    pixel_pairs: list[tuple[str, float, float]] | None = None
    if pairs_path is not None and pairs_path.is_file():
        pixel_pairs = load_pairs_csv(pairs_path)
    elif state.get("pairs"):
        pixel_pairs = [
            (str(p["point_id"]).strip(), float(p["pixel_x"]), float(p["pixel_y"]))
            for p in state["pairs"]
        ]

    floor_path = (
        Path(floor_json_path) if floor_json_path else (sdir / "floor.json" if sdir else None)
    )
    polygon_order: list[str] | None = state.get("polygon_order")
    floor_unit: str | None = None
    if floor_path is not None and floor_path.is_file():
        floor_cfg = json.loads(floor_path.read_text(encoding="utf-8"))
        polygon_order = floor_cfg.get("polygon_order") or polygon_order
        floor_unit = floor_cfg.get("unit")

    res = resolution
    if res is None and image_path is not None:
        res = _resolve_image_resolution(Path(image_path))
    if res is None and state.get("image_width") and state.get("image_height"):
        res = (int(state["image_width"]), int(state["image_height"]))
    if res is None and sdir is not None and state.get("image_file"):
        img_p = sdir / str(state["image_file"])
        if img_p.is_file():
            res = _resolve_image_resolution(img_p)
    if res is None:
        raise ValueError("Calibration image resolution is required (pass resolution or image_path)")

    unit = h_bundle.get("unit") or pts_unit or floor_unit or state.get("unit")
    if not unit:
        raise ValueError(
            "Could not determine world coordinate unit from H.json, points.csv, or floor.json"
        )

    payload = build_calibration_payload(
        H=h_bundle["H"],
        unit=str(unit),
        resolution=res,
        venue_id=venue_id,
        video_id=video_id,
        world_points_by_id=world_points,
        pixel_pairs=pixel_pairs,
        polygon_order=polygon_order,
        camera_matrix=h_bundle["camera_matrix"],
        dist_coeffs=h_bundle["dist_coeffs"],
    )

    if output_path is not None:
        atomic_write_json(Path(output_path), payload)
    return payload
