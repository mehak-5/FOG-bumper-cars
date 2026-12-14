"""Convert floor_homography calibration outputs into config/calibration/<camera>.json."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.app.processing.geometry import import_floor_homography_bundle  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Convert a floor_homography session or H.json bundle "
            "into bumper-car calibration JSON (feet)."
        )
    )
    parser.add_argument(
        "--session-dir", type=Path, help="Path to a floor_homography web session directory."
    )
    parser.add_argument("--h-json", type=Path, help="Path to H.json produced by floor_homography.")
    parser.add_argument(
        "--points", type=Path, help="Path to points.csv produced by floor_homography."
    )
    parser.add_argument("--pairs", type=Path, help="Path to correspondences/pairs CSV.")
    parser.add_argument(
        "--floor-config", type=Path, help="Path to floor.json (provides polygon_order/unit)."
    )
    parser.add_argument(
        "--image", type=Path, help="Reference camera frame (reads width/height automatically)."
    )
    parser.add_argument("--width", type=int, help="Reference image width in pixels.")
    parser.add_argument("--height", type=int, help="Reference image height in pixels.")
    parser.add_argument(
        "--venue-id", default="ring_car", help="Arena profile id in venue.yaml (default: ring_car)."
    )
    parser.add_argument(
        "--camera-id", default="camera_1", help="Camera id label for video_id / venue.yaml hint."
    )
    parser.add_argument(
        "--out", type=Path, required=True, help="Output path (e.g. config/calibration/cam1.json)."
    )

    args = parser.parse_args(argv)
    resolution = (args.width, args.height) if args.width and args.height else None

    payload = import_floor_homography_bundle(
        session_dir=args.session_dir,
        h_json_path=args.h_json,
        points_csv_path=args.points,
        pairs_csv_path=args.pairs,
        floor_json_path=args.floor_config,
        image_path=args.image,
        resolution=resolution,
        venue_id=args.venue_id,
        video_id=args.camera_id,
        output_path=args.out,
    )

    dims = payload["arena_dimensions_ft"]
    res = payload["resolution"]
    print(f"Wrote calibration JSON -> {args.out}")
    print(f"  resolution: {res['width']}x{res['height']}")
    print(f"  arena_dimensions_ft: {dims['width']} x {dims['length']} ft")
    print(f"  polygon vertices: {len(payload['floor_polygon_ft'])}")
    print(f"  reprojection_rmse_ft: {payload['reprojection_rmse_ft']}")
    print("\nPoint config/venue.yaml at this file:")
    print(f"geometry:\n  calibration:\n    {args.camera_id}: {args.out.as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
