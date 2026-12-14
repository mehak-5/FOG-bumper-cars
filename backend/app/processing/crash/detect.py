"""Crash detection stage: detections.parquet (world feet) -> crashes.json.

Runs inside the segmenting stage. Each camera is replayed frame by frame through its own
CrashStateMachine. Cameras with no calibration have no world coordinates and are skipped.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from backend.app.core.atomic import atomic_write_json
from backend.app.processing.crash.crash_engine import CrashStateMachine
from backend.app.processing.settings import ProcessingSettings, load_settings
from backend.app.processing.types import Tracklet, TrackPoint

log = logging.getLogger("processing.crash")


def detect_camera_crashes(
    cam_df: pd.DataFrame, engine: CrashStateMachine, camera_id: str
) -> list[dict[str, Any]]:
    """Replay one camera's on-floor detections through the state machine."""
    tracks: dict[int, Tracklet] = {}
    events: list[dict[str, Any]] = []
    for (frame_idx, ride_t), frame_df in cam_df.groupby(["frame_idx", "ride_time_sec"], sort=True):
        present: list[Tracklet] = []
        for row in frame_df.itertuples():
            tid = int(row.track_id)
            track = tracks.setdefault(tid, Tracklet(track_id=tid, class_id=int(row.class_id)))
            track.add_point(
                TrackPoint(
                    frame_idx=int(frame_idx),
                    timestamp_sec=float(ride_t),
                    box_xyxy=row_box(row),
                    ground_point=(float(row.center_x), float(row.y2)),
                    confidence=float(row.confidence),
                    world_point_ft=(float(row.world_x_ft), float(row.world_y_ft)),
                )
            )
            present.append(track)
        for crash in engine.process_frame(present, int(frame_idx), float(ride_t)):
            events.append({"camera_id": camera_id, **crash.to_dict()})
    return events


def row_box(row: Any) -> np.ndarray:
    return np.array([row.x1, row.y1, row.x2, row.y2], dtype=np.float32)


def detect_session_crashes(
    session_dir: Path,
    meta: dict[str, Any],
    settings: ProcessingSettings | None = None,
) -> Path:
    """Write crashes.json next to detections.parquet. Always writes, possibly with no events."""
    settings = settings or load_settings()
    kin = settings.kinematics
    out_path = session_dir / "crashes.json"
    parquet = session_dir / "detections.parquet"

    events: list[dict[str, Any]] = []
    df = pd.read_parquet(parquet) if parquet.is_file() else pd.DataFrame()
    if not df.empty and {"world_x_ft", "world_y_ft", "in_floor"}.issubset(df.columns):
        on_floor = df[df["in_floor"] & df["world_x_ft"].notna() & df["world_y_ft"].notna()]
        for camera_id, cam_df in on_floor.groupby("camera_id"):
            mapper = settings.mapper_for(str(camera_id))
            if mapper is None:
                continue
            engine = CrashStateMachine(
                spatial_mapper=mapper,
                savgol_window_len=kin.savgol_window,
                savgol_polyorder=kin.savgol_polyorder,
                min_contact_frames=kin.min_contact_frames,
                min_closing_speed_ft_s=kin.min_closing_speed_ft_s,
                min_speed_change_ratio=kin.min_speed_change_ratio,
                min_direction_change_deg=kin.min_direction_change_deg,
                response_window_sec=kin.response_window_sec,
                refractory_period_sec=kin.refractory_period_sec,
            )
            events.extend(detect_camera_crashes(cam_df, engine, str(camera_id)))

    events.sort(key=lambda e: e["timestamp_sec"])
    atomic_write_json(out_path, {"session_id": meta.get("session_id"), "crashes": events})
    log.info("Detected %d crash(es) in %s", len(events), session_dir.name)
    return out_path
