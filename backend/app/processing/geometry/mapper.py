"""Spatial mapping: planar homography from image pixels to arena-floor feet, optional lens
undistortion, and floor-polygon filtering.

Public seam: pixel_to_floor(), floor_to_pixel(), is_playable(). Calibration files and venue
specs are passed in explicitly (see config/venue.yaml); nothing is looked up by relative path.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
from shapely.geometry import Point, Polygon

log = logging.getLogger(__name__)

Pt = tuple[float, float]


@dataclass
class ArenaGeometryConfig:
    """Venue-specific physical constants."""

    venue_id: str
    car_radius_ft: float
    ground_offset_ft: float
    contact_slack_ft: float = 0.50
    arena_width_ft: float = 60.0
    arena_length_ft: float = 40.0


@dataclass
class ProjectionComparisonResult:
    """Standard homography vs lens-undistorted homography for one pixel."""

    point_uv: Pt
    standard_world_ft: Pt
    undistorted_world_ft: Pt
    distance_from_camera_ft: float
    discrepancy_ft: float
    zone: str  # "near (<15 ft)", "mid (15-30 ft)", "far (>30 ft)"


class SpatialMapper:
    """Projects floor-contact pixels to feet and rejects points outside the playable floor.

    With no calibration_path and no homography_matrix it falls back to a synthetic default
    homography and logs a warning; `is_calibrated` is then False so callers can skip floor logic.
    """

    def __init__(
        self,
        config: ArenaGeometryConfig,
        calibration_path: str | Path | None = None,
        homography_matrix: np.ndarray | None = None,
        floor_polygon_coords: list[Pt] | None = None,
    ) -> None:
        self.config = config
        self.venue_id = config.venue_id
        self.car_radius_ft = config.car_radius_ft
        self.ground_offset_ft = config.ground_offset_ft
        self.contact_slack_ft = config.contact_slack_ft
        self.arena_width_ft = config.arena_width_ft
        self.arena_length_ft = config.arena_length_ft

        self.H: np.ndarray | None = None
        self.H_inv: np.ndarray | None = None
        self.H_undistorted: np.ndarray | None = None
        self.H_undistorted_inv: np.ndarray | None = None
        self.camera_k: np.ndarray | None = None
        self.dist_coeffs: np.ndarray | None = None
        self.has_intrinsics = False
        self.apply_undistortion = False
        self.calib_resolution: tuple[int, int] | None = None  # (width, height) the file was made at
        self.floor_polygon_uv: Polygon | None = None
        self.floor_polygon_world: Polygon | None = None
        self.is_calibrated = True

        if calibration_path is not None:
            self._load_calibration_file(Path(calibration_path))  # raises if missing/invalid
        elif homography_matrix is not None:
            self.set_homography_matrix(homography_matrix)
        else:
            log.warning(
                "No calibration for venue %s: using synthetic default homography", self.venue_id
            )
            self.is_calibrated = False
            self.set_homography_matrix(self._default_homography())

        if floor_polygon_coords:
            self.floor_polygon_world = Polygon(floor_polygon_coords)
        elif self.floor_polygon_world is None:
            w, length = self.arena_width_ft, self.arena_length_ft
            self.floor_polygon_world = Polygon([(0.0, 0.0), (w, 0.0), (w, length), (0.0, length)])

    # ---------------- loading ----------------
    def _load_calibration_file(self, calib_file: Path) -> None:
        if not calib_file.is_file():
            raise FileNotFoundError(f"Calibration file not found: {calib_file}")
        log.info("Loading arena calibration from %s", calib_file)
        data = json.loads(calib_file.read_text(encoding="utf-8"))

        dims = data.get("arena_dimensions_ft") or {}
        if dims:
            self.arena_width_ft = self.config.arena_width_ft = float(
                dims.get("width", self.arena_width_ft)
            )
            self.arena_length_ft = self.config.arena_length_ft = float(
                dims.get("length", self.arena_length_ft)
            )
        res = data.get("resolution")
        if res:
            self.calib_resolution = (int(res["width"]), int(res["height"]))

        if "homography_matrix" not in data:
            raise ValueError(f"{calib_file} has no homography_matrix")
        self.H = np.array(data["homography_matrix"], dtype=np.float64)
        self.H_inv = np.linalg.inv(self.H)
        self.H_undistorted, self.H_undistorted_inv = self.H, self.H_inv

        raw_k, raw_d = data.get("camera_matrix_k"), data.get("dist_coeffs")
        if raw_k and np.any(np.array(raw_k) != 0):
            self.camera_k = np.array(raw_k, dtype=np.float64)
            self.dist_coeffs = np.array(raw_d if raw_d else np.zeros(5), dtype=np.float64)
            self.has_intrinsics = True
            if "image_reference_pts_uv" in data and "world_reference_pts_ft" in data:
                ref_uv = np.array(data["image_reference_pts_uv"], dtype=np.float32)
                ref_ft = np.array(data["world_reference_pts_ft"], dtype=np.float32)
                undist = cv2.undistortPoints(
                    ref_uv.reshape(-1, 1, 2), self.camera_k, self.dist_coeffs, P=self.camera_k
                ).reshape(-1, 2)
                h_un, _ = cv2.findHomography(undist, ref_ft, cv2.RANSAC, 3.0)
                if h_un is not None:
                    self.H_undistorted = h_un.astype(np.float64)
                    self.H_undistorted_inv = np.linalg.inv(self.H_undistorted)
            self.apply_undistortion = bool(np.any(self.dist_coeffs != 0))

        if data.get("floor_polygon_uv"):
            self.floor_polygon_uv = Polygon(data["floor_polygon_uv"])
        if data.get("floor_polygon_ft"):
            self.floor_polygon_world = Polygon(data["floor_polygon_ft"])

    def _default_homography(self) -> np.ndarray:
        src = np.float32([[150, 680], [1130, 680], [950, 240], [330, 240]])
        dst = np.float32(
            [
                [0.0, 0.0],
                [self.arena_width_ft, 0.0],
                [self.arena_width_ft, self.arena_length_ft],
                [0.0, self.arena_length_ft],
            ]
        )
        h, _ = cv2.findHomography(src, dst, cv2.RANSAC, 5.0)
        return h

    def set_homography_matrix(self, h: np.ndarray) -> None:
        if h.shape != (3, 3):
            raise ValueError("Homography matrix must be 3x3")
        self.H = h.astype(np.float64)
        self.H_inv = np.linalg.inv(self.H)
        self.H_undistorted, self.H_undistorted_inv = self.H.copy(), self.H_inv.copy()
        self.apply_undistortion = False

    @property
    def contact_distance_threshold_ft(self) -> float:
        """Two car radii plus slack."""
        return float(2.0 * self.car_radius_ft + self.contact_slack_ft)

    # ---------------- projection ----------------
    def pixel_to_floor(self, point_uv: Pt | list[float]) -> Pt:
        """(u, v) pixels -> (X_ft, Y_ft). Undistorts first when the calibration has lens data."""
        u, v = float(point_uv[0]), float(point_uv[1])
        if self.apply_undistortion and self.camera_k is not None:
            return self.undistort_and_project(u, v)
        out = cv2.perspectiveTransform(np.array([[[u, v]]], dtype=np.float64), self.H)
        return (float(out[0, 0, 0]), float(out[0, 0, 1]))

    def floor_to_pixel(self, point_xy_ft: Pt | list[float]) -> Pt:
        """Inverse of pixel_to_floor, re-applying lens distortion when active."""
        pt = np.array([[[float(point_xy_ft[0]), float(point_xy_ft[1])]]], dtype=np.float64)
        if self.apply_undistortion and self.camera_k is not None:
            rect = cv2.perspectiveTransform(pt, self.H_undistorted_inv)
            norm_x = (rect[0, 0, 0] - self.camera_k[0, 2]) / self.camera_k[0, 0]
            norm_y = (rect[0, 0, 1] - self.camera_k[1, 2]) / self.camera_k[1, 1]
            obj = np.array([[[norm_x, norm_y, 1.0]]], dtype=np.float32)
            proj, _ = cv2.projectPoints(
                obj, np.zeros(3), np.zeros(3), self.camera_k, self.dist_coeffs
            )
            return (float(proj[0, 0, 0]), float(proj[0, 0, 1]))
        out = cv2.perspectiveTransform(pt, self.H_inv)
        return (float(out[0, 0, 0]), float(out[0, 0, 1]))

    def is_playable(self, point: Pt | list[float], is_floor: bool = False) -> bool:
        """True if on the playable floor. `point` is (u, v) pixels, or feet when is_floor."""
        x, y = float(point[0]), float(point[1])
        if is_floor:
            if self.floor_polygon_world is not None:
                pt = Point(x, y)
                return bool(
                    self.floor_polygon_world.contains(pt) or self.floor_polygon_world.touches(pt)
                )
            return 0.0 <= x <= self.arena_width_ft and 0.0 <= y <= self.arena_length_ft
        if self.floor_polygon_uv is not None:
            pt = Point(x, y)
            return bool(self.floor_polygon_uv.contains(pt) or self.floor_polygon_uv.touches(pt))
        return self.is_playable(self.pixel_to_floor((x, y)), is_floor=True)

    def compute_distance_ft(self, pt1: Pt, pt2: Pt) -> float:
        return float(np.hypot(float(pt1[0]) - float(pt2[0]), float(pt1[1]) - float(pt2[1])))

    # ---------------- undistortion ----------------
    def undistort_point_uv(self, u: float, v: float) -> Pt:
        if not self.has_intrinsics or self.camera_k is None:
            return (float(u), float(v))
        pts = np.array([[[float(u), float(v)]]], dtype=np.float32)
        out = cv2.undistortPoints(pts, self.camera_k, self.dist_coeffs, P=self.camera_k)
        return (float(out[0, 0, 0]), float(out[0, 0, 1]))

    def undistort_and_project(self, u: float, v: float) -> Pt:
        u_rect, v_rect = self.undistort_point_uv(u, v)
        h = self.H_undistorted if self.H_undistorted is not None else self.H
        out = cv2.perspectiveTransform(np.array([[[u_rect, v_rect]]], dtype=np.float64), h)
        return (float(out[0, 0, 0]), float(out[0, 0, 1]))

    def compare_projection_methods(
        self, test_points_uv: list[Pt]
    ) -> list[ProjectionComparisonResult]:
        """Standard vs lens-undistorted homography for each pixel."""
        results: list[ProjectionComparisonResult] = []
        for u, v in test_points_uv:
            out = cv2.perspectiveTransform(
                np.array([[[float(u), float(v)]]], dtype=np.float64), self.H
            )
            std = (float(out[0, 0, 0]), float(out[0, 0, 1]))
            und = self.undistort_and_project(u, v)
            dist = float(np.hypot(*std))
            zone = (
                "near (<15 ft)"
                if dist < 15.0
                else "mid (15-30 ft)"
                if dist <= 30.0
                else "far (>30 ft)"
            )
            results.append(
                ProjectionComparisonResult(
                    point_uv=(u, v),
                    standard_world_ft=std,
                    undistorted_world_ft=und,
                    distance_from_camera_ft=dist,
                    discrepancy_ft=float(np.hypot(std[0] - und[0], std[1] - und[1])),
                    zone=zone,
                )
            )
        return results

    def calibrate_from_points(
        self,
        pixel_points: list[Pt],
        world_points: list[Pt],
        *,
        ransac_threshold_px: float = 3.0,
        refine_inliers: bool = True,
        camera_matrix: np.ndarray | None = None,
        dist_coeffs: np.ndarray | None = None,
    ) -> np.ndarray:
        """Fit pixel -> floor homography via normalized pixel-space RANSAC (>= 4 pairs)."""
        if len(pixel_points) < 4 or len(world_points) < 4:
            raise ValueError("Homography calibration requires at least 4 point correspondences.")
        if len(pixel_points) != len(world_points):
            raise ValueError("pixel_points and world_points must have the same length.")

        px = np.asarray(pixel_points, dtype=np.float64)
        world = np.asarray(world_points, dtype=np.float64)

        cam_k: np.ndarray | None = None
        dist: np.ndarray | None = None
        if camera_matrix is not None and dist_coeffs is not None:
            cam_k = np.asarray(camera_matrix, dtype=np.float64)
            dist = np.asarray(dist_coeffs, dtype=np.float64)
            px = cv2.undistortPoints(px.reshape(-1, 1, 2), cam_k, dist, P=cam_k).reshape(-1, 2)

        # Normalize world coords to zero-mean, unit-RMS so findHomography is well-conditioned.
        mu = world.mean(axis=0)
        rms = float(np.sqrt(((world - mu) ** 2).sum(axis=1).mean())) + 1e-12
        scale = float(np.sqrt(2.0) / rms)
        t_world = np.array(
            [[scale, 0.0, -scale * mu[0]], [0.0, scale, -scale * mu[1]], [0.0, 0.0, 1.0]],
            dtype=np.float64,
        )
        world_h = np.hstack([world, np.ones((world.shape[0], 1), dtype=np.float64)])
        world_n = (t_world @ world_h.T).T[:, :2]

        # Run RANSAC in world -> pixel direction so the threshold is enforced in pixels.
        h_inv_n, mask = cv2.findHomography(world_n, px, cv2.RANSAC, ransac_threshold_px)
        if h_inv_n is None or mask is None:
            raise RuntimeError("Homography estimation failed with RANSAC.")

        inlier_idx = np.where(mask.ravel() == 1)[0]
        if refine_inliers and len(inlier_idx) >= 4:
            h_inv_ref, _ = cv2.findHomography(world_n[inlier_idx], px[inlier_idx], 0)
            if h_inv_ref is not None:
                h_inv_n = h_inv_ref

        try:
            h_n = np.linalg.inv(h_inv_n)
        except np.linalg.LinAlgError as exc:
            raise RuntimeError("Homography matrix is singular.") from exc

        h = np.linalg.inv(t_world) @ h_n
        if abs(h[2, 2]) > 1e-12:
            h /= h[2, 2]

        self.set_homography_matrix(h)
        if cam_k is not None and dist is not None:
            self.camera_k = cam_k
            self.dist_coeffs = dist
            self.has_intrinsics = bool(np.any(cam_k != 0))
            self.apply_undistortion = bool(self.has_intrinsics and np.any(dist != 0))
        else:
            self.camera_k = None
            self.dist_coeffs = None
            self.has_intrinsics = False
            self.apply_undistortion = False
        self.is_calibrated = True
        log.info("Homography calibrated: %d/%d inliers", len(inlier_idx), len(pixel_points))
        return self.H
