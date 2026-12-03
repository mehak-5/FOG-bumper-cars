"""Lightweight track types shared by tracking-side code and crash detection.

Kept free of any other backend imports so geometry, extraction and crash modules can all use
them without circular imports.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

import numpy as np


@dataclass
class TrackPoint:
    """One timestamped observation of a car."""

    frame_idx: int
    timestamp_sec: float
    box_xyxy: np.ndarray  # [x1, y1, x2, y2] pixels
    ground_point: tuple[float, float]  # (u, v) floor-contact pixel
    confidence: float
    world_point_ft: tuple[float, float] | None = None  # (X_ft, Y_ft) on the arena floor


@dataclass
class Tracklet:
    """Motion history of one tracked car."""

    track_id: int
    class_id: int = 0
    class_name: str = "car_0"
    history: deque[TrackPoint] = field(default_factory=lambda: deque(maxlen=300))

    def add_point(self, point: TrackPoint) -> None:
        self.history.append(point)

    @property
    def latest_point(self) -> TrackPoint | None:
        return self.history[-1] if self.history else None
