"""Stage 4: Reel Builder - orchestrate clip extraction, xfade join, poster, and metadata.

Low-level FFmpeg/FFprobe primitives live in `backend.app.reel.ffmpeg_ops` and are
re-exported here for backwards compatibility.
"""

from __future__ import annotations

import json
import logging
import math
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from backend.app.core.atomic import atomic_write_json
from backend.app.processing.extraction import load_detections_df
from backend.app.reel.branding import (
    DEFAULT_BRAND_TEXT,
    DEFAULT_MUSIC_PATH,
    render_brand_overlay_png,
    render_flashback_badge_png,
    resolve_asset_path,
    resolve_logo_path,
)
from backend.app.reel.ffmpeg_ops import (
    DEFAULT_CROSSFADE,
    DEFAULT_FPS,
    DEFAULT_HEIGHT,
    DEFAULT_WIDTH,
    TRENDY_XFADES,
    build_xfade_filter,
    generate_poster,
    get_duration,
    get_ffmpeg_cmd,
    get_ffprobe_cmd,
    join_clips,
    normalize_clip,
    probe_media,
    probe_video_dimensions,
    safe_duration,
)

__all__ = [
    "DEFAULT_CROSSFADE",
    "DEFAULT_FPS",
    "DEFAULT_HEIGHT",
    "DEFAULT_WIDTH",
    "build_reel",
    "build_xfade_filter",
    "generate_poster",
    "get_duration",
    "get_ffmpeg_cmd",
    "get_ffprobe_cmd",
    "join_clips",
    "normalize_clip",
    "probe_media",
]

log = logging.getLogger("reel.builder")


def _build_empty_fallback_reel(
    session_dir: Path,
    meta: dict[str, Any],
    reel_opts: dict[str, Any],
    *,
    width: int,
    height: int,
    fps: int,
    ffmpeg_bin: str | None = None,
) -> Path:
    """Create a minimal placeholder reel.mp4 and poster.jpg when no raw videos exist."""
    out_reel = session_dir / "reel.mp4"
    poster_path = session_dir / "poster.jpg"
    ffmpeg_path = ffmpeg_bin or get_ffmpeg_cmd()
    if shutil.which(ffmpeg_path):
        cmd = [
            ffmpeg_path,
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c=black:s={width}x{height}:r={fps}:d=1",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-an",
            "-movflags",
            "+faststart",
            str(out_reel),
        ]
        subprocess.run(cmd, capture_output=True, text=True)
        if out_reel.is_file() and out_reel.stat().st_size > 0:
            generate_poster(out_reel, poster_path, at_sec=0.0, ffmpeg_bin=ffmpeg_bin)
    if not out_reel.is_file() or out_reel.stat().st_size == 0:
        out_reel.write_bytes(b"")
        poster_path.write_bytes(b"")

    reel_info = {
        "path": out_reel.name,
        "poster_path": poster_path.name,
        "duration_seconds": 1.0 if out_reel.stat().st_size > 0 else 0.0,
        "width": width,
        "height": height,
        "fps": fps,
        "clip_count": 0,
        "built_at": datetime.now(UTC).isoformat(),
    }
    meta["reel"] = {**reel_opts, **reel_info}
    atomic_write_json(session_dir / "session.json", meta)
    return out_reel


def _append_extra_clip(
    file_path_str: Any,
    out_clip: Path,
    clip_paths: list[Path],
    clip_durations: list[float],
    *,
    width: int,
    height: int,
    fps: int,
    ffmpeg_bin: str | None = None,
    ffprobe_bin: str | None = None,
) -> None:
    """Normalize and append an optional intro/outro bumper clip if the file exists."""
    if not file_path_str:
        return
    src_file = Path(str(file_path_str))
    if not src_file.is_file():
        return
    raw_dur = safe_duration(src_file, ffprobe_bin)
    if raw_dur <= 0.0:
        return
    normalize_clip(
        source_path=src_file,
        out_path=out_clip,
        start_sec=0.0,
        duration_sec=raw_dur,
        width=width,
        height=height,
        fps=fps,
        ffmpeg_bin=ffmpeg_bin,
        ffprobe_bin=ffprobe_bin,
        src_duration=raw_dur,
    )
    actual_dur = safe_duration(out_clip, ffprobe_bin) or raw_dur
    clip_paths.append(out_clip)
    clip_durations.append(actual_dur)


def _record_no_reel(
    session_dir: Path,
    meta: dict[str, Any],
    reel_opts: dict[str, Any],
    *,
    width: int,
    height: int,
    fps: int,
    reason: str,
) -> Path:
    """Persist clean metadata when no bumper-car frames qualify for a reel."""
    out_reel = session_dir / "reel.mp4"
    poster_path = session_dir / "poster.jpg"
    out_reel.unlink(missing_ok=True)
    poster_path.unlink(missing_ok=True)
    shutil.rmtree(session_dir / "clips", ignore_errors=True)

    reel_info = {
        "status": "no_bumper_cars",
        "path": None,
        "poster_path": None,
        "duration_seconds": 0.0,
        "width": width,
        "height": height,
        "fps": fps,
        "clip_count": 0,
        "skipped_reason": reason,
        "built_at": datetime.now(UTC).isoformat(),
    }
    meta["reel"] = {**reel_opts, **reel_info}
    atomic_write_json(session_dir / "session.json", meta)
    log.info("Skipped reel build for %s: %s", session_dir.name, reason)
    return out_reel


def _resolve_session_cameras(
    session_dir: Path, meta: dict[str, Any]
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Map available camera IDs in session_dir to their video file path and offset."""
    cam_info: dict[str, dict[str, Any]] = {}
    for c in meta.get("cameras", []):
        cid = c.get("id") or c.get("cam", {}).get("id")
        cfile = c.get("file")
        if cid:
            file_path = session_dir / cfile if cfile else session_dir / f"{cid}.mp4"
            cam_info[cid] = {"path": file_path, "offset_sec": float(c.get("offset_sec") or 0.0)}

    available_cams = [cid for cid, info in cam_info.items() if info["path"].is_file()]
    if available_cams:
        return cam_info, available_cams

    for p in session_dir.glob("*.mp4"):
        if p.name == "reel.mp4":
            continue
        cid = p.stem
        cam_info[cid] = {"path": p, "offset_sec": 0.0}
        available_cams.append(cid)
    return cam_info, available_cams


def _pick_slowmo_index(moments: list[dict[str, Any]]) -> int | None:
    """Pick the single highest-impact crash/collision moment index for slow-motion emphasis."""
    if len(moments) < 2:
        return None
    best_idx: int | None = None
    best_key = (-1, -1.0)
    for idx, m in enumerate(moments):
        is_crash = (
            1 if (m.get("confirmed_crash") or m.get("event_type") == "confirmed_crash") else 0
        )
        key = (is_crash, float(m.get("score") or 0.0))
        if key > best_key:
            best_key = key
            best_idx = idx
    return best_idx


def _compute_moving_car_focus(
    df: pd.DataFrame,
    camera_id: str,
    start_sec: float,
    end_sec: float,
    src_dims: tuple[int, int] | None,
) -> tuple[float, float] | None:
    """Return normalized (fx, fy) focal center biased toward actively moving cars."""
    if df.empty or src_dims is None or src_dims[0] <= 0 or src_dims[1] <= 0:
        return None
    sub = df[
        (df["camera_id"] == camera_id)
        & (df["ride_time_sec"] >= start_sec)
        & (df["ride_time_sec"] <= end_sec)
    ]
    if sub.empty:
        return None

    w, h = float(src_dims[0]), float(src_dims[1])
    total_wx = 0.0
    total_wy = 0.0
    total_weight = 0.0

    for _, grp in sub.groupby("track_id"):
        if len(grp) >= 2:
            g = grp.sort_values("ride_time_sec")
            dx = g["center_x"].diff().fillna(0.0)
            dy = g["center_y"].diff().fillna(0.0)
            motion = float((dx**2 + dy**2).apply(math.sqrt).sum())
        else:
            motion = 0.0
        if motion < 8.0:
            continue
        cx = float(grp["center_x"].mean()) / w
        cy = float(grp["center_y"].mean()) / h
        total_wx += cx * motion
        total_wy += cy * motion
        total_weight += motion

    if total_weight <= 0.0:
        cx = float(sub["center_x"].mean()) / w
        cy = float(sub["center_y"].mean()) / h
        return (max(0.15, min(0.85, cx)), max(0.15, min(0.85, cy)))

    fx = max(0.15, min(0.85, total_wx / total_weight))
    fy = max(0.15, min(0.85, total_wy / total_weight))
    return (fx, fy)


def _build_moment_clips(
    selected_moments: list[dict[str, Any]],
    cam_info: dict[str, dict[str, Any]],
    available_cams: list[str],
    cam_durations: dict[str, float],
    cam_dimensions: dict[str, tuple[int, int] | None],
    detections_df: pd.DataFrame,
    session_detected_cams: Any,
    clips_dir: Path,
    *,
    only_bumper_cars: bool,
    both_cameras: bool,
    trendy_mode: bool,
    width: int,
    height: int,
    fps: int,
    ffmpeg_bin: str | None,
    ffprobe_bin: str | None,
) -> tuple[list[Path], list[float], list[str]]:
    """Normalize selected clips and insert an instant slow-mo flashback on the top hit."""
    clip_paths: list[Path] = []
    clip_durations: list[float] = []
    clip_roles: list[str] = []
    flashback_idx = (
        _pick_slowmo_index(selected_moments) if (trendy_mode and not both_cameras) else None
    )
    flashback_badge: Path | None = None
    if flashback_idx is not None:
        flashback_badge = render_flashback_badge_png(
            clips_dir / "flashback_badge.png",
            width,
            height,
        )

    for idx, moment in enumerate(selected_moments):
        if moment.get("active_cameras") is not None:
            allowed_cams = [cid for cid in moment["active_cameras"] if cid in available_cams]
        elif only_bumper_cars and isinstance(session_detected_cams, list):
            allowed_cams = [cid for cid in session_detected_cams if cid in available_cams]
        else:
            allowed_cams = available_cams

        if not allowed_cams:
            continue

        m_start = float(moment["start_sec"])
        m_dur = float(moment["duration_sec"])
        best_cam_id = moment.get("best_camera_id")
        if best_cam_id not in allowed_cams:
            best_cam_id = allowed_cams[0]

        primary_info = cam_info[best_cam_id]
        primary_start = max(0.0, m_start - primary_info["offset_sec"])
        out_clip = clips_dir / f"clip_{idx + 1:03d}.mp4"

        second_cam_path: Path | None = None
        second_start = 0.0
        second_dur: float | None = None
        use_both = False
        if both_cameras:
            other_cams = [cid for cid in allowed_cams if cid != best_cam_id]
            if other_cams:
                second_cam_id = other_cams[0]
                sec_info = cam_info[second_cam_id]
                second_cam_path = sec_info["path"]
                second_start = max(0.0, m_start - sec_info["offset_sec"])
                second_dur = cam_durations.get(second_cam_id)
                use_both = True

        src_dims = cam_dimensions.get(best_cam_id)
        focus_xy: tuple[float, float] | None = None
        zoom_factor = 1.0
        if trendy_mode and not use_both:
            focus_xy = _compute_moving_car_focus(
                detections_df,
                best_cam_id,
                m_start,
                m_start + m_dur,
                src_dims,
            )
            if focus_xy is not None:
                zoom_factor = 1.24

        normalize_clip(
            source_path=primary_info["path"],
            out_path=out_clip,
            start_sec=primary_start,
            duration_sec=m_dur,
            width=width,
            height=height,
            fps=fps,
            both_cameras=use_both,
            second_source_path=second_cam_path,
            second_start_sec=second_start,
            ffmpeg_bin=ffmpeg_bin,
            ffprobe_bin=ffprobe_bin,
            src_duration=cam_durations.get(best_cam_id),
            second_src_duration=second_dur,
            trendy=trendy_mode,
            src_dimensions=src_dims,
            zoom_factor=zoom_factor,
            focus_xy=focus_xy,
        )
        actual_clip_dur = safe_duration(out_clip, ffprobe_bin) or m_dur
        clip_paths.append(out_clip)
        clip_durations.append(actual_clip_dur)
        clip_roles.append("main")

        # Immediately follow the top crash moment with a tight slow-mo Flashback Replay
        if flashback_idx == idx and not use_both:
            fb_clip = clips_dir / f"clip_{idx + 1:03d}_flashback.mp4"
            fb_read_dur = min(m_dur, 1.8)
            peak = float(moment.get("peak_sec") or (m_start + m_dur / 2.0))
            fb_start = max(
                primary_start,
                max(0.0, peak - primary_info["offset_sec"]) - fb_read_dur / 2.0,
            )
            fb_slow = 1.75
            normalize_clip(
                source_path=primary_info["path"],
                out_path=fb_clip,
                start_sec=fb_start,
                duration_sec=fb_read_dur,
                width=width,
                height=height,
                fps=fps,
                ffmpeg_bin=ffmpeg_bin,
                ffprobe_bin=ffprobe_bin,
                src_duration=cam_durations.get(best_cam_id),
                trendy=True,
                slow_mo_factor=fb_slow,
                src_dimensions=src_dims,
                zoom_factor=1.40 if focus_xy is not None else 1.25,
                focus_xy=focus_xy,
                flashback=True,
                badge_png=flashback_badge,
            )
            fb_actual = safe_duration(fb_clip, ffprobe_bin) or (fb_read_dur * fb_slow)
            clip_paths.append(fb_clip)
            clip_durations.append(fb_actual)
            clip_roles.append("flashback")

    return clip_paths, clip_durations, clip_roles


def build_reel(
    session_dir: Path,
    meta: dict[str, Any],
    *,
    ffmpeg_bin: str | None = None,
    ffprobe_bin: str | None = None,
) -> Path:
    """Stage 4 entrypoint: generate reel.mp4 and poster.jpg from session moments."""
    moments_path = session_dir / "moments.json"
    if not moments_path.is_file():
        from backend.app.processing.ranking import rank_and_select_moments

        rank_and_select_moments(session_dir, meta)

    moments_doc = json.loads(moments_path.read_text(encoding="utf-8"))
    selected_moments: list[dict[str, Any]] = moments_doc.get("selected_moments", [])
    if not selected_moments and "bumper_car_detected" not in moments_doc:
        from backend.app.processing.ranking import rank_and_select_moments

        rank_and_select_moments(session_dir, meta)
        moments_doc = json.loads(moments_path.read_text(encoding="utf-8"))
        selected_moments = moments_doc.get("selected_moments", [])

    reel_opts = dict(meta.get("reel") or {})
    only_bumper_cars = bool(reel_opts.get("only_bumper_cars", True))
    trendy_mode = bool(reel_opts.get("trendy_mode", False))
    target_width = int(reel_opts.get("width") or DEFAULT_WIDTH)
    target_height = int(reel_opts.get("height") or DEFAULT_HEIGHT)
    target_fps = int(reel_opts.get("fps") or DEFAULT_FPS)
    crossfade_raw = reel_opts.get("crossfade_seconds")
    crossfade_sec = float(crossfade_raw) if crossfade_raw is not None else DEFAULT_CROSSFADE

    cam_meta = meta.get("cameras", [])
    cam_info, available_cams = _resolve_session_cameras(session_dir, meta)
    if not available_cams:
        if only_bumper_cars and cam_meta:
            return _record_no_reel(
                session_dir,
                meta,
                reel_opts,
                width=target_width,
                height=target_height,
                fps=target_fps,
                reason="No camera video available to detect bumper cars",
            )
        return _build_empty_fallback_reel(
            session_dir,
            meta,
            reel_opts,
            width=target_width,
            height=target_height,
            fps=target_fps,
            ffmpeg_bin=ffmpeg_bin,
        )

    if not selected_moments:
        return _record_no_reel(
            session_dir,
            meta,
            reel_opts,
            width=target_width,
            height=target_height,
            fps=target_fps,
            reason="No bumper cars detected by any camera",
        )

    cam_durations = {
        cid: safe_duration(cam_info[cid]["path"], ffprobe_bin) for cid in available_cams
    }
    cam_dimensions = {
        cid: probe_video_dimensions(cam_info[cid]["path"], ffprobe_bin) if trendy_mode else None
        for cid in available_cams
    }
    detections_df = (
        load_detections_df(
            session_dir / "detections.parquet",
            only_bumper_cars=only_bumper_cars,
            target_classes=reel_opts.get("target_classes"),
        )
        if trendy_mode
        else pd.DataFrame()
    )
    both_cameras = bool(reel_opts.get("both_cameras", False) and len(available_cams) >= 2)
    clips_dir = session_dir / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)

    clip_paths: list[Path] = []
    clip_durations: list[float] = []

    _append_extra_clip(
        reel_opts.get("intro_file"),
        clips_dir / "clip_intro.mp4",
        clip_paths,
        clip_durations,
        width=target_width,
        height=target_height,
        fps=target_fps,
        ffmpeg_bin=ffmpeg_bin,
        ffprobe_bin=ffprobe_bin,
    )

    has_intro = len(clip_paths)
    moment_paths, moment_durs, moment_roles = _build_moment_clips(
        selected_moments,
        cam_info,
        available_cams,
        cam_durations,
        cam_dimensions,
        detections_df,
        moments_doc.get("cameras_with_bumper_cars"),
        clips_dir,
        only_bumper_cars=only_bumper_cars,
        both_cameras=both_cameras,
        trendy_mode=trendy_mode,
        width=target_width,
        height=target_height,
        fps=target_fps,
        ffmpeg_bin=ffmpeg_bin,
        ffprobe_bin=ffprobe_bin,
    )
    if not moment_paths:
        return _record_no_reel(
            session_dir,
            meta,
            reel_opts,
            width=target_width,
            height=target_height,
            fps=target_fps,
            reason="No active camera clips with bumper car detections",
        )
    clip_paths.extend(moment_paths)
    clip_durations.extend(moment_durs)

    _append_extra_clip(
        reel_opts.get("outro_file"),
        clips_dir / "clip_outro.mp4",
        clip_paths,
        clip_durations,
        width=target_width,
        height=target_height,
        fps=target_fps,
        ffmpeg_bin=ffmpeg_bin,
        ffprobe_bin=ffprobe_bin,
    )

    transitions: list[str] | None = None
    if trendy_mode and len(clip_paths) > 1:
        roles = (
            ["intro"] * has_intro
            + moment_roles
            + ["outro"] * (len(clip_paths) - has_intro - len(moment_roles))
        )
        transitions = [
            "fadewhite" if roles[i] == "flashback" else TRENDY_XFADES[(i - 1) % len(TRENDY_XFADES)]
            for i in range(1, len(clip_paths))
        ]

    overlay_png: Path | None = None
    brand_text_raw = reel_opts.get("brand_text")
    logo_file_raw = reel_opts.get("logo_file")
    if trendy_mode or brand_text_raw or logo_file_raw:
        brand_text = str(brand_text_raw) if brand_text_raw is not None else DEFAULT_BRAND_TEXT
        logo_path = resolve_logo_path(logo_file_raw)
        overlay_png = render_brand_overlay_png(
            clips_dir / "brand_overlay.png",
            target_width,
            target_height,
            logo_path=logo_path,
            brand_text=brand_text,
        )

    music_path = resolve_asset_path(
        reel_opts.get("music_file"),
        DEFAULT_MUSIC_PATH if trendy_mode else None,
    )

    out_reel = session_dir / "reel.mp4"
    join_clips(
        clip_paths=clip_paths,
        clip_durations=clip_durations,
        out_path=out_reel,
        crossfade_sec=crossfade_sec,
        ffmpeg_bin=ffmpeg_bin,
        transitions=transitions,
        overlay_png=overlay_png,
        music_path=music_path,
    )

    actual_duration = safe_duration(out_reel, ffprobe_bin)
    overlap = max(0, len(clip_durations) - 1) * crossfade_sec
    expected_duration = max(0.0, sum(clip_durations) - overlap)
    diff = abs(actual_duration - expected_duration)
    if diff > 1.5:
        log.warning(
            "Reel duration %.2fs deviates from expected %.2fs (diff: %.2fs)",
            actual_duration,
            expected_duration,
            diff,
        )

    poster_path = session_dir / "poster.jpg"
    poster_snap_sec = min(1.0, max(0.0, actual_duration / 2.0))
    generate_poster(out_reel, poster_path, at_sec=poster_snap_sec, ffmpeg_bin=ffmpeg_bin)
    shutil.rmtree(clips_dir, ignore_errors=True)

    reel_info = {
        "status": "ready",
        "path": out_reel.name,
        "poster_path": poster_path.name,
        "duration_seconds": round(actual_duration, 2),
        "width": target_width,
        "height": target_height,
        "fps": target_fps,
        "clip_count": len(moment_paths),
        "built_at": datetime.now(UTC).isoformat(),
    }
    meta["reel"] = {**reel_opts, **reel_info}
    atomic_write_json(session_dir / "session.json", meta)
    log.info("Built highlight reel %s (%.2fs)", out_reel.name, actual_duration)
    return out_reel
