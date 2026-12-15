"""Tests for Step 14: Object detection and tracking extraction."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pandas as pd
import pytest

from backend.app.core.atomic import atomic_write_json
from backend.app.processing.extraction import (
    DETECTIONS_COLUMNS,
    DetectionBox,
    extract_camera_video,
    extract_session_detections,
    make_empty_detections_df,
)
from backend.app.processing.pipeline import (
    execute_stage,
    set_detector_factory,
)


class FakeDetector:
    def __init__(self, boxes: list[DetectionBox] | None = None) -> None:
        self.boxes = (
            boxes
            if boxes is not None
            else [
                DetectionBox(
                    track_id=1,
                    class_id=0,
                    class_name="bumper_car",
                    confidence=0.88,
                    x1=100.0,
                    y1=150.0,
                    x2=200.0,
                    y2=250.0,
                ),
                DetectionBox(
                    track_id=2,
                    class_id=1,
                    class_name="person",
                    confidence=0.75,
                    x1=300.0,
                    y1=200.0,
                    x2=350.0,
                    y2=320.0,
                ),
            ]
        )
        self.reset_called = False

    def track_frame(self, _frame: Any) -> list[DetectionBox]:
        return list(self.boxes)

    def reset(self) -> None:
        self.reset_called = True


def make_test_video(path: Path, num_frames: int = 15, fps: float = 25.0) -> Path:
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    out = cv2.VideoWriter(str(path), fourcc, fps, (320, 240))
    for i in range(num_frames):
        frame = np.full((240, 320, 3), (i * 15) % 256, dtype=np.uint8)
        out.write(frame)
    out.release()
    return path


def test_empty_dataframe_has_canonical_schema():
    df = make_empty_detections_df()
    assert list(df.columns) == DETECTIONS_COLUMNS
    assert len(df) == 0


def test_extract_camera_video_frame_stride_and_geometry(tmp_path):
    vid = make_test_video(tmp_path / "cam1.mp4", num_frames=15, fps=25.0)
    detector = FakeDetector()

    records = extract_camera_video(
        video_path=vid,
        camera_id="camera_1",
        offset_sec=0.5,
        detector=detector,
        frame_stride=3,
    )

    # 15 frames with stride 3 -> sampled frames: 0, 3, 6, 9, 12 (5 sampled frames)
    # 2 boxes per sampled frame -> 10 records
    assert len(records) == 10
    assert detector.reset_called is True

    frame_indices = sorted({r["frame_idx"] for r in records})
    assert frame_indices == [0, 3, 6, 9, 12]

    # Verify first detection geometry and center coordinates
    r0 = records[0]
    assert r0["camera_id"] == "camera_1"
    assert r0["video_time_sec"] == 0.0
    assert r0["ride_time_sec"] == 0.5  # 0.0 + offset (0.5)
    assert r0["center_x"] == 150.0  # (100 + 200) / 2
    assert r0["center_y"] == 200.0  # (150 + 250) / 2
    assert r0["width"] == 100.0
    assert r0["height"] == 100.0


def test_extract_session_detections_multi_camera_alignment(tmp_path):
    sdir = tmp_path / "ride_20260101_120000_123456"
    sdir.mkdir(parents=True, exist_ok=True)

    make_test_video(sdir / "cam1.mp4", num_frames=10, fps=25.0)
    make_test_video(sdir / "cam2.mp4", num_frames=10, fps=25.0)

    meta = {
        "session_id": "20260101_120000_123456",
        "cameras": [
            {"id": "camera_1", "file": "cam1.mp4", "offset_sec": 0.0},
            {"id": "camera_2", "file": "cam2.mp4", "offset_sec": 1.25},
        ],
    }
    atomic_write_json(sdir / "session.json", meta)

    detector = FakeDetector()
    parquet_path = extract_session_detections(sdir, meta, detector=detector, frame_stride=3)
    assert parquet_path.is_file()

    df = pd.read_parquet(parquet_path)
    assert list(df.columns) == DETECTIONS_COLUMNS
    assert set(df["camera_id"].unique()) == {"camera_1", "camera_2"}

    # Camera 2 ride times should be shifted by offset_sec 1.25
    cam2_rows = df[df["camera_id"] == "camera_2"]
    assert pytest.approx(cam2_rows.iloc[0]["ride_time_sec"], rel=1e-3) == (
        cam2_rows.iloc[0]["video_time_sec"] + 1.25
    )


def test_extract_session_with_missing_files_writes_empty_parquet(tmp_path):
    sdir = tmp_path / "ride_20260101_120000_empty"
    sdir.mkdir(parents=True, exist_ok=True)
    meta = {
        "session_id": "20260101_120000_empty",
        "cameras": [
            {"id": "cam_a", "file": "missing.mp4", "offset_sec": 0.0},
        ],
    }
    detector = FakeDetector()
    parquet_path = extract_session_detections(sdir, meta, detector=detector)
    assert parquet_path.is_file()

    df = pd.read_parquet(parquet_path)
    assert len(df) == 0
    assert list(df.columns) == DETECTIONS_COLUMNS


def test_pipeline_stage_extracting_integration(tmp_path):
    sdir = tmp_path / "ride_20260101_120000_pipe"
    sdir.mkdir(parents=True, exist_ok=True)
    make_test_video(sdir / "cam.mp4", num_frames=6, fps=25.0)
    meta = {
        "session_id": "20260101_120000_pipe",
        "cameras": [{"id": "c1", "file": "cam.mp4", "offset_sec": 0.1}],
    }

    try:
        set_detector_factory(FakeDetector)
        execute_stage("extracting", sdir, meta)
        parquet_file = sdir / "detections.parquet"
        assert parquet_file.is_file()
        df = pd.read_parquet(parquet_file)
        assert len(df) > 0
    finally:
        set_detector_factory(None)


def test_yolo_detector_with_best_pt(tmp_path):
    from backend.app.processing.extraction import DEFAULT_MODEL_PATH, YOLODetector

    if not DEFAULT_MODEL_PATH.is_file():
        pytest.skip("backend/models/best.pt not present")

    detector = YOLODetector(DEFAULT_MODEL_PATH)
    vid = make_test_video(tmp_path / "yolo.mp4", num_frames=4, fps=25.0)
    records = extract_camera_video(
        video_path=vid,
        camera_id="camera_1",
        offset_sec=0.0,
        detector=detector,
        frame_stride=2,
    )
    assert isinstance(records, list)
    detector.reset()


# ---- Step 4/5: tuned detector, null-ID drop, geometry columns ----


class _Box:
    """One ultralytics-like box; `id` None means ByteTrack gave no track."""

    def __init__(self, track_id, xyxy):
        self.id = None if track_id is None else [track_id]
        self.cls = [0]
        self.conf = [0.9]
        self.xyxy = [xyxy]


class _Boxes(list):
    def __init__(self, items, ids_present=True):
        super().__init__(items)
        self.id = object() if ids_present else None


class _Result:
    names = {0: "car_0"}

    def __init__(self, boxes):
        self.boxes = boxes


def _detector_with(results):
    from backend.app.processing.extraction import YOLODetector

    det = YOLODetector.__new__(YOLODetector)  # skip loading real weights
    det.conf, det.iou, det.imgsz, det.tracker = 0.15, 0.75, 640, "bytetrack_bumper.yaml"
    calls = []

    class _Model:
        def track(self, **kwargs):
            calls.append(kwargs)
            return results

    det.model = _Model()
    return det, calls


def test_yolo_detector_passes_tuned_settings_and_tracker_path():
    det, calls = _detector_with([_Result(_Boxes([_Box(7, (1, 2, 3, 4))]))])
    boxes = det.track_frame(np.zeros((10, 10, 3), dtype=np.uint8))
    assert [b.track_id for b in boxes] == [7]
    assert calls[0]["conf"] == 0.15
    assert calls[0]["iou"] == 0.75
    assert calls[0]["imgsz"] == 640
    assert calls[0]["tracker"] == "bytetrack_bumper.yaml"
    assert "quantize" not in calls[0]


def test_untracked_boxes_are_dropped_not_given_a_shared_id():
    frame = np.zeros((10, 10, 3), dtype=np.uint8)
    det, _ = _detector_with([_Result(_Boxes([_Box(None, (1, 2, 3, 4))], ids_present=False))])
    assert det.track_frame(frame) == []

    det, _ = _detector_with([_Result(_Boxes([_Box(5, (1, 2, 3, 4)), _Box(None, (5, 6, 7, 8))]))])
    assert [b.track_id for b in det.track_frame(frame)] == [5]


def test_detector_rejects_unknown_weight_type_and_missing_files(tmp_path):
    from backend.app.processing.extraction import YOLODetector

    (tmp_path / "w.txt").write_text("x")
    with pytest.raises(ValueError):
        YOLODetector(tmp_path / "w.txt", tmp_path / "t.yaml")
    with pytest.raises(FileNotFoundError):
        YOLODetector(tmp_path / "missing.onnx", tmp_path / "t.yaml")
    (tmp_path / "ok.onnx").write_text("x")
    with pytest.raises(FileNotFoundError):  # weights present, tracker config missing
        YOLODetector(tmp_path / "ok.onnx", tmp_path / "t.yaml")


def test_default_detector_raises_when_weights_missing(tmp_path, monkeypatch):
    from backend.app.config import DetectionConfig, GeometryConfig, KinematicsConfig
    from backend.app.processing.extraction import build_default_detector
    from backend.app.processing.settings import ProcessingSettings

    monkeypatch.chdir(tmp_path)
    settings = ProcessingSettings(
        tmp_path / "nowhere", DetectionConfig(), GeometryConfig(), KinematicsConfig()
    )
    with pytest.raises(FileNotFoundError):
        build_default_detector(settings)


def test_empty_dataframe_has_world_columns_with_dtypes():
    df = make_empty_detections_df()
    assert str(df["world_x_ft"].dtype) == "float64"
    assert str(df["world_y_ft"].dtype) == "float64"
    assert str(df["in_floor"].dtype) == "bool"


def _settings_with_bc1(tmp_path):
    from backend.app.config import DetectionConfig, GeometryConfig, KinematicsConfig
    from backend.app.processing.settings import ProcessingSettings
    from tests.geometry_helpers import BC1

    return ProcessingSettings(
        tmp_path,
        DetectionConfig(),
        GeometryConfig(calibration={"camera_1": str(BC1)}),
        KinematicsConfig(),
    )


def test_uncalibrated_camera_gets_nan_world_and_in_floor_true(tmp_path):
    vid = make_test_video(tmp_path / "cam.mp4", num_frames=3)
    records = extract_camera_video(vid, "camera_1", 0.0, FakeDetector(), frame_stride=1)
    df = pd.DataFrame(records)
    assert df["world_x_ft"].isna().all()
    assert df["in_floor"].all()


def test_calibrated_camera_gets_world_feet_and_floor_flag(tmp_path):
    settings = _settings_with_bc1(tmp_path)
    mapper = settings.mapper_for("camera_1")
    assert settings.mapper_for("camera_9") is None  # no calibration mapped

    vid = make_test_video(tmp_path / "cam.mp4", num_frames=3)  # 320x240 vs 1280x720 calibration
    on_floor = DetectionBox(1, 0, "car_0", 0.9, 100.0, 120.0, 200.0, 200.0)
    off_floor = DetectionBox(2, 0, "car_0", 0.9, 0.0, 0.0, 20.0, 20.0)  # top-left corner
    det = FakeDetector([on_floor, off_floor])
    df = pd.DataFrame(
        extract_camera_video(vid, "camera_1", 0.0, det, frame_stride=1, mapper=mapper)
    )

    row = df[df["track_id"] == 1].iloc[0]
    u, v = 150.0 * 4, (200.0 - 80.0 * 0.05) * 3  # 320x240 -> 1280x720, ground point
    expected = mapper.pixel_to_floor((u, v))
    assert (row["world_x_ft"], row["world_y_ft"]) == pytest.approx(expected, abs=0.01)
    assert bool(row["in_floor"]) is mapper.is_playable(expected, is_floor=True)
    assert bool(df[df["track_id"] == 2].iloc[0]["in_floor"]) is False


def test_session_parquet_carries_world_columns_and_segmentation_still_runs(tmp_path):
    from backend.app.processing.segmentation import segment_session

    sdir = tmp_path / "ride_20260101_120000_geo123"
    sdir.mkdir()
    make_test_video(sdir / "cam.mp4", num_frames=6)
    meta = {
        "session_id": "20260101_120000_geo123",
        "duration_seconds": 5.0,
        "cameras": [{"id": "camera_1", "file": "cam.mp4", "offset_sec": 0.0}],
    }
    path = extract_session_detections(
        sdir, meta, detector=FakeDetector(), settings=_settings_with_bc1(tmp_path)
    )
    df = pd.read_parquet(path)
    assert list(df.columns) == DETECTIONS_COLUMNS
    assert df["world_x_ft"].notna().all()
    segment_session(sdir, meta)  # the wider schema must not break the next stage
    assert (sdir / "moments.json").is_file()


def test_compute_frame_stride_adapts_to_fps(tmp_path):
    from backend.app.processing.extraction import compute_frame_stride

    assert compute_frame_stride(25.0) == 2
    assert compute_frame_stride(30.0) == 3
    assert compute_frame_stride(60.0) == 6
    assert compute_frame_stride(60.0, frame_stride=3) == 3

    vid60 = make_test_video(tmp_path / "cam60.mp4", num_frames=12, fps=60.0)
    recs = extract_camera_video(vid60, "camera_1", 0.0, FakeDetector())
    assert sorted({r["frame_idx"] for r in recs}) == [0, 6]
