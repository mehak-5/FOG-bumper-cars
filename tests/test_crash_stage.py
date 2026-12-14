"""Crash detection stage: world-space detections.parquet -> crashes.json, wired into segmenting."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

from backend.app.config import DetectionConfig, GeometryConfig, KinematicsConfig
from backend.app.processing.crash.detect import detect_session_crashes
from backend.app.processing.extraction import DETECTIONS_COLUMNS
from backend.app.processing.pipeline import execute_stage
from backend.app.processing.settings import ProcessingSettings
from tests.geometry_helpers import BC1

FPS = 30.0


def head_on_rows(camera_id: str, settings: ProcessingSettings) -> list[dict]:
    """Two cars meet at x=10 ft, then stop: one crash. Pixel boxes are consistent with the floor."""
    mapper = settings.mapper_for("camera_1")
    rows = []
    for f in range(25):
        if f <= 10:
            cars = {1: (5.0 + f * 0.5, 10.0), 2: (15.0 - f * 0.5, 10.0)}
        else:
            cars = {1: (10.0 + (f - 10) * 0.05, 10.0), 2: (10.5 - (f - 10) * 0.05, 10.0)}
        for tid, (x, y) in cars.items():
            u, v = mapper.floor_to_pixel((x, y))
            rows.append(
                {
                    "camera_id": camera_id,
                    "frame_idx": f,
                    "video_time_sec": f / FPS,
                    "ride_time_sec": f / FPS,
                    "track_id": tid,
                    "class_id": 0,
                    "class_name": "car_0",
                    "confidence": 0.9,
                    "x1": u - 20,
                    "y1": v - 40,
                    "x2": u + 20,
                    "y2": v,
                    "center_x": u,
                    "center_y": v - 20,
                    "width": 40.0,
                    "height": 40.0,
                    "world_x_ft": x,
                    "world_y_ft": y,
                    "in_floor": True,
                }
            )
    return rows


def make_settings(tmp_path: Path, **calib) -> ProcessingSettings:
    return ProcessingSettings(
        tmp_path,
        DetectionConfig(),
        GeometryConfig(calibration={k: str(v) for k, v in calib.items()}),
        KinematicsConfig(),
    )


def write_session(tmp_path: Path, rows: list[dict]) -> Path:
    sdir = tmp_path / "ride_20260101_120000_crash1"
    sdir.mkdir()
    pd.DataFrame(rows, columns=DETECTIONS_COLUMNS).to_parquet(sdir / "detections.parquet")
    return sdir


def test_head_on_collision_is_reported_with_its_camera(tmp_path):
    settings = make_settings(tmp_path, camera_1=BC1)
    sdir = write_session(tmp_path, head_on_rows("camera_1", settings))

    out = detect_session_crashes(sdir, {"session_id": "s1"}, settings=settings)

    crashes = json.loads(out.read_text(encoding="utf-8"))["crashes"]
    assert len(crashes) == 1
    assert crashes[0]["camera_id"] == "camera_1"
    assert crashes[0]["closing_speed_ft_s"] >= 1.5
    assert crashes[0]["speed_drop_ratio"] >= 0.40


def test_camera_without_calibration_is_skipped(tmp_path):
    with_calib = make_settings(tmp_path, camera_1=BC1)
    sdir = write_session(tmp_path, head_on_rows("camera_9", with_calib))  # camera_9 not mapped

    out = detect_session_crashes(sdir, {}, settings=with_calib)

    assert json.loads(out.read_text(encoding="utf-8"))["crashes"] == []


def test_detections_off_the_floor_are_ignored(tmp_path):
    settings = make_settings(tmp_path, camera_1=BC1)
    rows = head_on_rows("camera_1", settings)
    for r in rows:
        r["in_floor"] = False
    out = detect_session_crashes(write_session(tmp_path, rows), {}, settings=settings)
    assert json.loads(out.read_text(encoding="utf-8"))["crashes"] == []


def test_missing_or_empty_parquet_writes_empty_crash_list(tmp_path):
    sdir = tmp_path / "ride_20260101_120000_none11"
    sdir.mkdir()
    out = detect_session_crashes(sdir, {}, settings=make_settings(tmp_path))
    assert json.loads(out.read_text(encoding="utf-8"))["crashes"] == []


def test_segmenting_stage_also_writes_crashes_json(tmp_path):
    """execute_stage('segmenting') uses the repo's config/venue.yaml (camera_1 -> bc1)."""
    from backend.app.processing.settings import load_settings

    settings = load_settings()
    sdir = write_session(tmp_path, head_on_rows("camera_1", settings))

    execute_stage("segmenting", sdir, {"session_id": "s1", "duration_seconds": 1.0})

    assert (sdir / "moments.json").is_file()
    crashes = json.loads((sdir / "crashes.json").read_text(encoding="utf-8"))["crashes"]
    assert len(crashes) == 1
