"""Processing-side view of config/venue.yaml.

The worker runs in its own spawned process, so it re-reads the config itself. The operator app
tells it which file to use (`configure`); otherwise BUMPER_CONFIG or <app root>/config/venue.yaml.
A missing file means defaults, so tests and first runs do not need a config.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

import yaml

from backend.app.config import (
    DetectionConfig,
    GeometryConfig,
    KinematicsConfig,
    VenueFile,
    resolve_app_root,
)
from backend.app.processing.geometry import ArenaGeometryConfig, SpatialMapper

log = logging.getLogger("processing.settings")

_config_path: Path | None = None


def configure(config_path: str | Path | None) -> None:
    """Pin the venue.yaml this process reads (called by the worker entry point)."""
    global _config_path
    _config_path = Path(config_path) if config_path else None


@dataclass
class ProcessingSettings:
    app_root: Path
    detection: DetectionConfig
    geometry: GeometryConfig
    kinematics: KinematicsConfig

    def resolve(self, path: str | Path) -> Path:
        """Relative paths in venue.yaml are relative to the app root, never the working dir."""
        p = Path(path)
        return p if p.is_absolute() else self.app_root / p

    def mapper_for(self, camera_id: str) -> SpatialMapper | None:
        """Floor mapper for a camera, or None when venue.yaml maps no calibration to it."""
        calib = self.geometry.calibration.get(camera_id)
        if not calib:
            return None
        calib_path = self.resolve(calib)
        if not calib_path.is_file():
            raise FileNotFoundError(f"Calibration for {camera_id} not found: {calib_path}")
        # The calibration file says which arena type it was made for; else the default profile.
        venue_id = json.loads(calib_path.read_text(encoding="utf-8")).get("venue_id")
        name = venue_id if venue_id in self.geometry.profiles else self.geometry.default_profile
        prof = self.geometry.profiles[name]
        arena = ArenaGeometryConfig(
            venue_id=name,
            car_radius_ft=prof.car_radius_ft,
            ground_offset_ft=prof.ground_offset_ft,
            contact_slack_ft=prof.contact_slack_ft,
        )
        return SpatialMapper(arena, calibration_path=calib_path)


def load_settings(app_root: Path | None = None) -> ProcessingSettings:
    root = app_root or resolve_app_root()
    path = _config_path or Path(os.environ.get("BUMPER_CONFIG") or root / "config" / "venue.yaml")
    doc = VenueFile()
    if path.is_file():
        try:
            doc = VenueFile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
        except (OSError, yaml.YAMLError, ValueError) as err:
            raise RuntimeError(f"Cannot load processing settings from {path}: {err}") from err
    else:
        log.warning("Config %s not found: using default processing settings", path)
    return ProcessingSettings(root, doc.detection, doc.geometry, doc.kinematics)
