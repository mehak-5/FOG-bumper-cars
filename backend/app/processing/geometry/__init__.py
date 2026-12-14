"""Arena geometry: pixel <-> floor (feet) projection and floor-polygon filtering."""

from backend.app.processing.geometry.mapper import (
    ArenaGeometryConfig,
    ProjectionComparisonResult,
    SpatialMapper,
)

__all__ = ["ArenaGeometryConfig", "ProjectionComparisonResult", "SpatialMapper"]
