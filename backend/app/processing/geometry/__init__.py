"""Arena geometry: pixel <-> floor (feet) projection and floor-polygon filtering."""

from backend.app.processing.geometry.calibration import (
    build_calibration_payload,
    import_floor_homography_bundle,
    scale_homography_to_feet,
    unit_to_feet_scale,
)
from backend.app.processing.geometry.mapper import (
    ArenaGeometryConfig,
    ProjectionComparisonResult,
    SpatialMapper,
)

__all__ = [
    "ArenaGeometryConfig",
    "ProjectionComparisonResult",
    "SpatialMapper",
    "build_calibration_payload",
    "import_floor_homography_bundle",
    "scale_homography_to_feet",
    "unit_to_feet_scale",
]
