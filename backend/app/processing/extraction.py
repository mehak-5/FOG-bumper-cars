"""Stage 1: Extraction - YOLO + ByteTrack object detection and tracking.

Extracts bounding boxes and persistent tracking IDs for bumper cars and persons
across all cameras, aligned to a shared ride timeline using camera offset_sec.
Saves detections to detections.parquet.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import cv2
import numpy as np
import pandas as pd

from backend.app.processing.geometry import SpatialMapper
from backend.app.processing.settings import ProcessingSettings, load_settings

log = logging.getLogger("processing.extraction")

DEFAULT_FRAME_STRIDE = 3
GROUND_OFFSET_RATIO = 0.05  # floor contact sits slightly above the bottom edge of the box
WEIGHT_SUFFIXES = (".pt", ".onnx", ".engine")

DETECTIONS_COLUMNS = [
    "camera_id",
    "frame_idx",
    "video_time_sec",
    "ride_time_sec",
    "track_id",
    "class_id",
    "class_name",
    "confidence",
    "x1",
    "y1",
    "x2",
    "y2",
    "center_x",
    "center_y",
    "width",
    "height",
    "world_x_ft",
    "world_y_ft",
    "in_floor",
]


@dataclass
class DetectionBox:
    track_id: int
    class_id: int
    class_name: str
    confidence: float
    x1: float
    y1: float
    x2: float
    y2: float


class Detector(Protocol):
    def track_frame(self, frame: Any) -> list[DetectionBox]: ...
    def reset(self) -> None: ...


class DummyDetector:
    """Fallback detector when no weights are on disk (offline resilience, test environments)."""

    def track_frame(self, _frame: Any) -> list[DetectionBox]:
        return []

    def reset(self) -> None:
        pass


class YOLODetector:
    """Ultralytics YOLO wrapper with ByteTrack tracking (.pt, .onnx or .engine weights)."""

    def __init__(
        self,
        model_path: str | Path,
        tracker_config: str | Path,
        conf: float = 0.15,
        iou: float = 0.75,
        imgsz: int = 640,
    ) -> None:
        p, tracker = Path(model_path), Path(tracker_config)
        if p.suffix.lower() not in WEIGHT_SUFFIXES:
            raise ValueError(f"Unsupported model file {p.name}: use one of {WEIGHT_SUFFIXES}")
        if not p.is_file():
            raise FileNotFoundError(f"Model weights not found at {p}")
        if not tracker.is_file():
            raise FileNotFoundError(f"Tracker config not found at {tracker}")
        from ultralytics import YOLO

        self.conf, self.iou, self.imgsz = conf, iou, imgsz
        self.tracker = str(tracker)
        self.model = YOLO(str(p), task="detect")

    def track_frame(self, frame: Any) -> list[DetectionBox]:
        results = self.model.track(
            source=frame,
            tracker=self.tracker,
            conf=self.conf,
            iou=self.iou,
            imgsz=self.imgsz,
            persist=True,
            verbose=False,
        )
        if not results:
            return []
        res = results[0]
        # No id means ByteTrack did not confirm a track: drop the box. A shared id would make
        # segmentation treat unrelated cars as one track.
        if res.boxes is None or len(res.boxes) == 0 or res.boxes.id is None:
            return []

        names = res.names or {}
        boxes_out: list[DetectionBox] = []
        for box in res.boxes:
            if box.id is None:
                continue
            class_id = int(box.cls[0]) if box.cls is not None else 0
            x1, y1, x2, y2 = (float(v) for v in box.xyxy[0])
            boxes_out.append(
                DetectionBox(
                    track_id=int(box.id[0]),
                    class_id=class_id,
                    class_name=str(names.get(class_id, class_id)),
                    confidence=float(box.conf[0]) if box.conf is not None else 0.0,
                    x1=x1,
                    y1=y1,
                    x2=x2,
                    y2=y2,
                )
            )
        return boxes_out

    def reset(self) -> None:
        """Reset internal tracker state between videos."""
        if hasattr(self.model, "predictor") and self.model.predictor is not None:
            if hasattr(self.model.predictor, "trackers"):
                self.model.predictor.trackers = []


def build_default_detector(settings: ProcessingSettings) -> Detector:
    """Detector from venue.yaml. Missing weights fall back to DummyDetector (no detections)."""
    det = settings.detection
    model_path = settings.resolve(det.model_path)
    if not model_path.is_file():
        log.warning("YOLO weights not found at %s - using fallback detector", model_path)
        return DummyDetector()
    return YOLODetector(
        model_path,
        settings.resolve(det.tracker_config),
        conf=det.conf,
        iou=det.iou,
        imgsz=det.imgsz,
    )


def make_empty_detections_df() -> pd.DataFrame:
    """Return an empty DataFrame with canonical types."""
    return pd.DataFrame(
        {
            "camera_id": pd.Series(dtype="str"),
            "frame_idx": pd.Series(dtype="int64"),
            "video_time_sec": pd.Series(dtype="float64"),
            "ride_time_sec": pd.Series(dtype="float64"),
            "track_id": pd.Series(dtype="int64"),
            "class_id": pd.Series(dtype="int64"),
            "class_name": pd.Series(dtype="str"),
            "confidence": pd.Series(dtype="float64"),
            "x1": pd.Series(dtype="float64"),
            "y1": pd.Series(dtype="float64"),
            "x2": pd.Series(dtype="float64"),
            "y2": pd.Series(dtype="float64"),
            "center_x": pd.Series(dtype="float64"),
            "center_y": pd.Series(dtype="float64"),
            "width": pd.Series(dtype="float64"),
            "height": pd.Series(dtype="float64"),
            "world_x_ft": pd.Series(dtype="float64"),
            "world_y_ft": pd.Series(dtype="float64"),
            "in_floor": pd.Series(dtype="bool"),
        }
    )


def _floor_fields(
    b: DetectionBox, frame: Any, mapper: SpatialMapper | None
) -> tuple[float, float, bool]:
    """(world_x_ft, world_y_ft, in_floor) for one box; NaN/True when there is no calibration."""
    if mapper is None:
        return float("nan"), float("nan"), True
    u = (b.x1 + b.x2) / 2.0
    v = b.y2 - (b.y2 - b.y1) * GROUND_OFFSET_RATIO
    if mapper.calib_resolution is not None:
        # The calibration was made at its own resolution; scale pixels from this video to it.
        cw, ch = mapper.calib_resolution
        h, w = frame.shape[:2]
        u, v = u * cw / w, v * ch / h
    x_ft, y_ft = mapper.pixel_to_floor((u, v))
    if not (np.isfinite(x_ft) and np.isfinite(y_ft)):
        return float("nan"), float("nan"), False
    return round(x_ft, 3), round(y_ft, 3), mapper.is_playable((x_ft, y_ft), is_floor=True)


def extract_camera_video(
    video_path: Path,
    camera_id: str,
    offset_sec: float,
    detector: Detector,
    frame_stride: int = DEFAULT_FRAME_STRIDE,
    mapper: SpatialMapper | None = None,
) -> list[dict[str, Any]]:
    """Sample frames from a video, run detector, and align to ride timeline.

    With a calibrated `mapper`, each box's floor-contact point is projected to feet. Without one,
    world_x_ft/world_y_ft are NaN and in_floor is True (no floor filter can be applied).
    """
    use_floor = mapper is not None and mapper.is_calibrated
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        log.warning("Could not open video file: %s", video_path)
        return []

    fps = cap.get(cv2.CAP_PROP_FPS)
    if not fps or fps <= 0 or fps > 240:
        fps = 25.0

    records: list[dict[str, Any]] = []
    frame_idx = 0
    detector.reset()

    try:
        while True:
            ret, frame = cap.read()
            if not ret:
                break

            if frame_idx % frame_stride == 0:
                video_time_sec = round(frame_idx / fps, 3)
                ride_time_sec = round(video_time_sec + offset_sec, 3)
                boxes = detector.track_frame(frame)
                for b in boxes:
                    wx, wy, in_floor = _floor_fields(b, frame, mapper if use_floor else None)
                    cx = round((b.x1 + b.x2) / 2.0, 2)
                    cy = round((b.y1 + b.y2) / 2.0, 2)
                    w = round(b.x2 - b.x1, 2)
                    h = round(b.y2 - b.y1, 2)
                    records.append(
                        {
                            "camera_id": camera_id,
                            "frame_idx": frame_idx,
                            "video_time_sec": video_time_sec,
                            "ride_time_sec": ride_time_sec,
                            "track_id": b.track_id,
                            "class_id": b.class_id,
                            "class_name": b.class_name,
                            "confidence": round(b.confidence, 3),
                            "x1": round(b.x1, 2),
                            "y1": round(b.y1, 2),
                            "x2": round(b.x2, 2),
                            "y2": round(b.y2, 2),
                            "center_x": cx,
                            "center_y": cy,
                            "width": w,
                            "height": h,
                            "world_x_ft": wx,
                            "world_y_ft": wy,
                            "in_floor": in_floor,
                        }
                    )
            frame_idx += 1
    finally:
        cap.release()

    return records


def extract_session_detections(
    session_dir: Path,
    meta: dict[str, Any],
    detector: Detector | None = None,
    frame_stride: int = DEFAULT_FRAME_STRIDE,
    settings: ProcessingSettings | None = None,
) -> Path:
    """Extract detections for all cameras in session and save detections.parquet."""
    out_parquet = session_dir / "detections.parquet"
    settings = settings or load_settings()

    cameras = meta.get("cameras", [])
    all_records: list[dict[str, Any]] = []

    for cam in cameras:
        cam_id = cam.get("id")
        file_name = cam.get("file")
        if not cam_id or not file_name:
            continue
        video_path = session_dir / file_name
        if not video_path.is_file():
            log.warning("Video file missing for camera %s: %s", cam_id, video_path)
            continue

        if detector is None:  # built lazily: a session with no videos needs no model
            detector = build_default_detector(settings)
        offset = float(cam.get("offset_sec") or 0.0)
        recs = extract_camera_video(
            video_path=video_path,
            camera_id=cam_id,
            offset_sec=offset,
            detector=detector,
            frame_stride=frame_stride,
            mapper=settings.mapper_for(cam_id),
        )
        all_records.extend(recs)

    if all_records:
        df = pd.DataFrame(all_records)
    else:
        df = make_empty_detections_df()

    # Sort deterministically by ride time, then camera, then track_id
    if not df.empty:
        df = df.sort_values(by=["ride_time_sec", "camera_id", "track_id"])
        df = df.reset_index(drop=True)

    df.to_parquet(out_parquet, engine="pyarrow", index=False)
    log.info("Wrote %d detections to %s", len(df), out_parquet.name)
    return out_parquet
