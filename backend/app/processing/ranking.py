"""Stage 3: Ranking and greedy moment selection.

Score formula:
S = 0.35 * E + 0.15 * D + 0.25 * M + 0.15 * A + 0.10 * C

Greedy heapq selection:
- Target length: 45s (accounting for 0.3s cross-fade loss between clips)
- min_gap_seconds: 3.0s between selected clips
- max_per_event_type: 3
- Fallback: evenly spaced clips if total selected duration < 15.0s floor
- Selected moments sorted chronologically
- Smooth camera assignment avoiding rapid flip-flopping
"""

from __future__ import annotations

import heapq
import json
import logging
from pathlib import Path
from typing import Any

import pandas as pd

from backend.app.core.atomic import atomic_write_json
from backend.app.processing.extraction import is_bumper_car_class

log = logging.getLogger("processing.ranking")

DEFAULT_TARGET_REEL_SECONDS = 30.0
DEFAULT_MIN_FLOOR_SECONDS = 15.0
DEFAULT_MIN_GAP_SECONDS = 3.0
DEFAULT_MAX_PER_EVENT_TYPE = 3
DEFAULT_CROSSFADE_SECONDS = 0.3

# Weights for S = 0.35E + 0.15D + 0.25M + 0.15A + 0.10C
WEIGHT_EVENT = 0.35
WEIGHT_DENSITY = 0.15
WEIGHT_MOTION = 0.25
WEIGHT_AGREEMENT = 0.15
WEIGHT_CONFIDENCE = 0.10


def calculate_score(m: dict[str, Any]) -> float:
    """Calculate composite score S = 0.35E + 0.15D + 0.25M + 0.15A + 0.10C."""
    e = float(m.get("event_score", 0.5))
    d = float(m.get("density_score", 0.5))
    m_score = float(m.get("motion_score", 0.5))
    a = float(m.get("camera_agreement", 0.5))
    c = float(m.get("confidence_score", 0.5))

    s = (
        WEIGHT_EVENT * e
        + WEIGHT_DENSITY * d
        + WEIGHT_MOTION * m_score
        + WEIGHT_AGREEMENT * a
        + WEIGHT_CONFIDENCE * c
    )
    return round(float(s), 4)


def effective_duration(moments: list[dict[str, Any]], crossfade_sec: float) -> float:
    """Duration of joined clips subtracting crossfade overlap loss."""
    if not moments:
        return 0.0
    raw_sum = sum(float(m["duration_sec"]) for m in moments)
    overlap_loss = (len(moments) - 1) * crossfade_sec
    return max(0.0, raw_sum - overlap_loss)


def has_gap_conflict(
    candidate: dict[str, Any], selected: list[dict[str, Any]], min_gap: float
) -> bool:
    """Check if candidate start/end is within min_gap of any selected moment."""
    c_start = float(candidate["start_sec"])
    c_end = float(candidate["end_sec"])
    for s in selected:
        s_start = float(s["start_sec"])
        s_end = float(s["end_sec"])
        if not (c_end + min_gap <= s_start or c_start >= s_end + min_gap):
            return True
    return False


def generate_evenly_spaced_clips(
    total_duration: float,
    target_duration: float = DEFAULT_TARGET_REEL_SECONDS,
    clip_len: float = 4.0,
    cameras: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Fallback generator when action moments yield less than the 15s floor."""
    if total_duration <= clip_len:
        return [
            {
                "id": "fallback_001",
                "start_sec": 0.0,
                "end_sec": total_duration,
                "duration_sec": total_duration,
                "peak_sec": total_duration / 2.0,
                "event_type": "fallback",
                "score": 0.5,
                "best_camera_id": cameras[0] if cameras else "camera_1",
            }
        ]

    max_clips = int(target_duration / clip_len)
    num_clips = int(min(max_clips, total_duration // clip_len))
    num_clips = max(1, num_clips)
    step = (total_duration - clip_len) / max(1, num_clips - 1) if num_clips > 1 else 0.0

    clips: list[dict[str, Any]] = []
    cam_idx = 0
    cam_list = cameras or ["camera_1"]

    for i in range(num_clips):
        t_start = round(i * step, 2)
        t_end = round(min(total_duration, t_start + clip_len), 2)
        dur = round(t_end - t_start, 2)
        clips.append(
            {
                "id": f"fallback_{i + 1:03d}",
                "start_sec": t_start,
                "end_sec": t_end,
                "duration_sec": dur,
                "peak_sec": round(t_start + dur / 2.0, 2),
                "event_type": "fallback",
                "score": 0.5,
                "best_camera_id": cam_list[cam_idx % len(cam_list)],
            }
        )
        cam_idx += 1

    return clips


def _try_add_candidate(
    cand: dict[str, Any],
    selected: list[dict[str, Any]],
    min_gap: float,
    target_seconds: float,
    crossfade_seconds: float,
) -> bool:
    """Append candidate if non-conflicting and within target duration (+2s slack)."""
    if has_gap_conflict(cand, selected, min_gap):
        return False
    test_selected = [*selected, cand]
    eff_dur = effective_duration(test_selected, crossfade_seconds)
    if eff_dur > target_seconds + 2.0 and selected:
        return False
    selected.append(cand)
    return True


def select_moments(
    candidates: list[dict[str, Any]],
    total_duration: float,
    target_seconds: float = DEFAULT_TARGET_REEL_SECONDS,
    min_floor_seconds: float = DEFAULT_MIN_FLOOR_SECONDS,
    min_gap_seconds: float = DEFAULT_MIN_GAP_SECONDS,
    max_per_event_type: int | None = None,
    crossfade_seconds: float = DEFAULT_CROSSFADE_SECONDS,
    available_cameras: list[str] | None = None,
    *,
    allow_fallback: bool = True,
) -> list[dict[str, Any]]:
    """Greedy selection of moments using max-heap with diversity & duration constraints."""
    if not candidates:
        if not allow_fallback:
            return []
        return generate_evenly_spaced_clips(
            total_duration, target_seconds, cameras=available_cameras
        )

    for c in candidates:
        c["score"] = calculate_score(c)

    heap: list[tuple[float, int, dict[str, Any]]] = []
    for idx, c in enumerate(candidates):
        heapq.heappush(heap, (-c["score"], idx, c))

    ranked = [heapq.heappop(heap)[2] for _ in range(len(heap))]
    selected: list[dict[str, Any]] = []
    type_counts: dict[str, int] = {}
    soft_cap = max_per_event_type if max_per_event_type is not None else DEFAULT_MAX_PER_EVENT_TYPE

    # Pass 1: diversity-first selection respecting per-type cap and min_gap
    for cand in ranked:
        ev_type = cand.get("event_type", "action")
        if type_counts.get(ev_type, 0) >= soft_cap:
            continue
        if _try_add_candidate(cand, selected, min_gap_seconds, target_seconds, crossfade_seconds):
            type_counts[ev_type] = type_counts.get(ev_type, 0) + 1
            if effective_duration(selected, crossfade_seconds) >= target_seconds:
                break

    # Pass 2: if no explicit hard cap was requested and still short, relax per-type cap
    if (
        max_per_event_type is None
        and effective_duration(selected, crossfade_seconds) < target_seconds
    ):
        selected_ids = {id(m) for m in selected}
        for cand in ranked:
            if id(cand) in selected_ids:
                continue
            if _try_add_candidate(
                cand, selected, min_gap_seconds, target_seconds, crossfade_seconds
            ):
                selected_ids.add(id(cand))
                if effective_duration(selected, crossfade_seconds) >= target_seconds:
                    break

    # Pass 3: if still short and no explicit hard cap, allow closer non-overlapping clips
    if (
        max_per_event_type is None
        and effective_duration(selected, crossfade_seconds) < target_seconds
    ):
        selected_ids = {id(m) for m in selected}
        for cand in ranked:
            if id(cand) in selected_ids:
                continue
            if _try_add_candidate(cand, selected, 0.0, target_seconds, crossfade_seconds):
                selected_ids.add(id(cand))
                if effective_duration(selected, crossfade_seconds) >= target_seconds:
                    break

    total_eff = effective_duration(selected, crossfade_seconds)
    if total_eff < min_floor_seconds and allow_fallback:
        log.info(
            "Selected duration %.1fs is below %.1fs floor. Falling back to evenly spaced clips.",
            total_eff,
            min_floor_seconds,
        )
        return generate_evenly_spaced_clips(
            total_duration, target_seconds, cameras=available_cameras
        )

    selected.sort(key=lambda m: float(m["start_sec"]))

    cam_list = available_cameras or ["camera_1"]
    last_cam = None
    for m in selected:
        cam = m.get("best_camera_id") or cam_list[0]
        if last_cam is not None and len(cam_list) > 1:
            pass
        last_cam = cam
        m["best_camera_id"] = cam

    return selected


def _supplement_from_detections(
    session_dir: Path,
    selected: list[dict[str, Any]],
    total_duration: float,
    target_seconds: float,
    crossfade_seconds: float,
    *,
    only_bumper_cars: bool,
    target_classes: list[str] | None,
) -> list[dict[str, Any]]:
    """Fill remaining duration up to target_seconds using uncovered active detection windows."""
    parquet_path = session_dir / "detections.parquet"
    if not selected or not parquet_path.is_file():
        return selected
    if effective_duration(selected, crossfade_seconds) >= target_seconds - 0.5:
        return selected

    try:
        df = pd.read_parquet(parquet_path)
    except Exception:
        return selected
    if df.empty or "ride_time_sec" not in df.columns:
        return selected
    if only_bumper_cars and "class_name" in df.columns:
        df = df[df["class_name"].apply(lambda c: is_bumper_car_class(c, target_classes))].copy()
    if df.empty:
        return selected

    from backend.app.processing.segmentation import _pick_tight_span

    win_len = 4.0
    step = 2.0
    # Candidate windows across the ride sorted by detection density
    windows: list[tuple[int, float, float]] = []
    t = 0.0
    while t + 2.0 <= total_duration:
        w_end = min(total_duration, t + win_len)
        sub = df[(df["ride_time_sec"] >= t) & (df["ride_time_sec"] <= w_end)]
        if len(sub) >= 2:
            windows.append((len(sub), t, w_end))
        t += step
    windows.sort(key=lambda item: -item[0])

    idx_counter = len(selected) + 1
    for gap in (DEFAULT_MIN_GAP_SECONDS, 0.0):
        for _, w_start, w_end in windows:
            needed = target_seconds - effective_duration(selected, crossfade_seconds)
            if needed <= 0.5:
                break
            sub = df[(df["ride_time_sec"] >= w_start) & (df["ride_time_sec"] <= w_end)]
            if sub.empty or "camera_id" not in sub.columns:
                continue
            counts = sub["camera_id"].value_counts()
            best_cam: str | None = None
            tight: tuple[float, float] | None = None
            for cam_name in counts.index.astype(str):
                span = _pick_tight_span(sub[sub["camera_id"] == cam_name], (w_start + w_end) / 2.0)
                if span is not None and span[1] - span[0] >= 2.0:
                    best_cam = cam_name
                    tight = span
                    break
            if best_cam is None or tight is None:
                continue

            c_start, c_end = tight
            # Trim clip if needed so total duration hits ~target_seconds cleanly
            max_clip = max(2.0, needed + crossfade_seconds)
            if c_end - c_start > max_clip:
                c_end = round(c_start + max_clip, 2)
            cand = {
                "id": f"supplement_{idx_counter:03d}",
                "start_sec": c_start,
                "end_sec": c_end,
                "duration_sec": round(c_end - c_start, 2),
                "peak_sec": round((c_start + c_end) / 2.0, 2),
                "event_type": "action",
                "score": 0.4,
                "best_camera_id": best_cam,
                "active_cameras": [best_cam],
            }
            if not has_gap_conflict(cand, selected, gap):
                selected.append(cand)
                idx_counter += 1

    selected.sort(key=lambda m: float(m["start_sec"]))
    return selected


def _load_crashes(session_dir: Path) -> list[dict[str, Any]]:
    """Load confirmed crash events from crashes.json if present."""
    crashes_path = session_dir / "crashes.json"
    if not crashes_path.is_file():
        return []
    try:
        doc = json.loads(crashes_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    raw = doc.get("crashes")
    return [c for c in raw if isinstance(c, dict)] if isinstance(raw, list) else []


def _merge_crash_candidates(
    candidates: list[dict[str, Any]],
    crashes: list[dict[str, Any]],
    total_duration: float,
    allowed_cameras: list[str] | None,
) -> list[dict[str, Any]]:
    """Boost candidates matching confirmed crashes and synthesize clips for uncovered crashes."""
    merged = [dict(c) for c in candidates]
    if not crashes:
        return merged

    allow_set = set(allowed_cameras) if allowed_cameras is not None else None
    crash_idx = 1
    for crash in crashes:
        t = float(crash.get("timestamp_sec") or 0.0)
        cam_id = crash.get("camera_id")
        if allow_set is not None and (not allow_set or (cam_id and cam_id not in allow_set)):
            continue

        closing = float(crash.get("closing_speed_ft_s") or 0.0)
        pileup = int(crash.get("pileup_count") or 2)
        ev_score = round(min(1.0, 0.75 + 0.015 * closing + 0.05 * max(0, pileup - 2)), 3)
        mot_score = round(min(1.0, closing / 12.0), 3)
        den_score = round(min(1.0, pileup / 4.0), 3)

        matched = next(
            (c for c in merged if float(c["start_sec"]) <= t <= float(c["end_sec"])),
            None,
        )
        if matched is not None:
            matched["confirmed_crash"] = True
            matched["event_score"] = max(float(matched.get("event_score", 0.5)), ev_score)
            matched["motion_score"] = max(float(matched.get("motion_score", 0.5)), mot_score)
            matched["confidence_score"] = max(float(matched.get("confidence_score", 0.75)), 0.9)
            if cam_id:
                active = list(matched.get("active_cameras") or [])
                if cam_id not in active:
                    active.append(str(cam_id))
                    matched["active_cameras"] = active
                    if len(active) > 1:
                        matched["camera_agreement"] = 1.0
                if not matched.get("best_camera_id"):
                    matched["best_camera_id"] = str(cam_id)
            continue

        start_s = round(max(0.0, t - 1.5), 2)
        end_s = round(min(total_duration, start_s + 3.5), 2)
        if end_s - start_s < 2.0 and total_duration >= 2.0:
            start_s = round(max(0.0, end_s - 3.5), 2)
        if end_s <= start_s:
            continue

        merged.append(
            {
                "id": f"crash_{crash_idx:03d}",
                "start_sec": start_s,
                "end_sec": end_s,
                "duration_sec": round(end_s - start_s, 2),
                "peak_sec": round(t, 2),
                "event_type": "confirmed_crash",
                "event_score": ev_score,
                "motion_score": mot_score,
                "density_score": den_score,
                "camera_agreement": 0.5,
                "confidence_score": 0.9,
                "confirmed_crash": True,
                "best_camera_id": str(cam_id) if cam_id else None,
                "active_cameras": [str(cam_id)] if cam_id else None,
            }
        )
        crash_idx += 1

    return merged


def rank_and_select_moments(session_dir: Path, meta: dict[str, Any]) -> Path:
    """Read candidate moments, score and greedily select them, and update moments.json."""
    moments_path = session_dir / "moments.json"
    if not moments_path.is_file():
        from backend.app.processing.segmentation import segment_session

        segment_session(session_dir, meta)

    try:
        data = json.loads(moments_path.read_text(encoding="utf-8"))
    except Exception:
        data = {}

    candidates = data.get("candidates", [])
    total_duration = float(meta.get("duration_seconds") or data.get("total_duration_sec") or 30.0)

    reel_opts = meta.get("reel") or {}
    only_bumper_cars = bool(reel_opts.get("only_bumper_cars", True))
    target_seconds = float(reel_opts.get("target_reel_seconds") or DEFAULT_TARGET_REEL_SECONDS)
    crossfade_raw = reel_opts.get("crossfade_seconds")
    crossfade_seconds = (
        float(crossfade_raw) if crossfade_raw is not None else DEFAULT_CROSSFADE_SECONDS
    )

    cameras = [c["id"] for c in meta.get("cameras", []) if c.get("id")]
    detected_cams = data.get("cameras_with_bumper_cars")
    allowed_crash_cams: list[str] | None = None
    if only_bumper_cars and isinstance(detected_cams, list):
        allowed_crash_cams = list(detected_cams)
        if cameras:
            cameras = [c for c in cameras if c in detected_cams] or detected_cams
        else:
            cameras = list(detected_cams)

    crashes = _load_crashes(session_dir)
    candidates = _merge_crash_candidates(candidates, crashes, total_duration, allowed_crash_cams)

    selected = select_moments(
        candidates=candidates,
        total_duration=total_duration,
        target_seconds=target_seconds,
        min_floor_seconds=0.0 if only_bumper_cars else DEFAULT_MIN_FLOOR_SECONDS,
        crossfade_seconds=crossfade_seconds,
        available_cameras=cameras,
        allow_fallback=not only_bumper_cars,
    )
    selected = _supplement_from_detections(
        session_dir,
        selected,
        total_duration,
        target_seconds,
        crossfade_seconds,
        only_bumper_cars=only_bumper_cars,
        target_classes=reel_opts.get("target_classes"),
    )

    data["crash_count"] = len(crashes)
    data["selected_moments"] = selected
    data["selected_count"] = len(selected)
    data["reel_target_seconds"] = target_seconds

    atomic_write_json(moments_path, data)
    log.info("Selected %d highlight moments for session %s", len(selected), session_dir.name)
    return moments_path
