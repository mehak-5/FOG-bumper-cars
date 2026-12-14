"""Shared geometry fixtures for the spatial, kinematics and extraction tests."""

from __future__ import annotations

from pathlib import Path

from backend.app.processing.geometry import ArenaGeometryConfig

ROOT = Path(__file__).resolve().parent.parent
BC1 = ROOT / "config" / "calibration" / "bc1.json"
BC2 = ROOT / "config" / "calibration" / "bc2.json"

RING_CAR = ArenaGeometryConfig(venue_id="ring_car", car_radius_ft=2.75, ground_offset_ft=0.15)
BODY_CAR = ArenaGeometryConfig(venue_id="body_car", car_radius_ft=3.25, ground_offset_ft=0.45)
