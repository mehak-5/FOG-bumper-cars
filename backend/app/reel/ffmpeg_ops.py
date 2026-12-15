"""Low-level FFmpeg / FFprobe media operations for highlight reel assembly."""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

log = logging.getLogger("reel.ffmpeg")

DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 720
DEFAULT_FPS = 25
DEFAULT_CROSSFADE = 0.3


def get_ffmpeg_cmd() -> str:
    return os.environ.get("FFMPEG_PATH", "ffmpeg")


def get_ffprobe_cmd() -> str:
    return os.environ.get("FFPROBE_PATH", "ffprobe")


def probe_media(file_path: Path, ffprobe_bin: str | None = None) -> dict[str, Any]:
    """Inspect media file with ffprobe and return parsed JSON metadata."""
    cmd = [
        ffprobe_bin or get_ffprobe_cmd(),
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        str(file_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return json.loads(proc.stdout)
    except (subprocess.CalledProcessError, OSError, json.JSONDecodeError) as err:
        raise RuntimeError(f"Failed to probe {file_path}: {err}") from err


def get_duration(file_path: Path, ffprobe_bin: str | None = None) -> float:
    """Return duration of media file in seconds."""
    info = probe_media(file_path, ffprobe_bin=ffprobe_bin)
    fmt = info.get("format", {})
    dur_str = fmt.get("duration")
    if dur_str:
        return float(dur_str)
    for st in info.get("streams", []):
        if st.get("codec_type") == "video" and "duration" in st:
            return float(st["duration"])
    return 0.0


def safe_duration(file_path: Path, ffprobe_bin: str | None = None) -> float:
    """Return media duration in seconds, or 0.0 if probing fails."""
    try:
        return get_duration(file_path, ffprobe_bin=ffprobe_bin)
    except Exception as err:
        log.debug("Could not probe duration for %s: %s", file_path, err)
        return 0.0


def clamp_window(start_sec: float, duration_sec: float, src_dur: float) -> tuple[float, float]:
    """Clamp clip start and duration cleanly within an available source duration."""
    safe_start = max(0.0, start_sec)
    safe_dur = max(0.2, duration_sec)
    if src_dur <= 0.0:
        return safe_start, safe_dur
    clamped_start = min(safe_start, max(0.0, src_dur - 0.5))
    remaining = max(0.2, src_dur - clamped_start)
    return clamped_start, min(safe_dur, remaining)


def normalize_clip(
    source_path: Path,
    out_path: Path,
    start_sec: float,
    duration_sec: float,
    *,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
    both_cameras: bool = False,
    second_source_path: Path | None = None,
    second_start_sec: float = 0.0,
    ffmpeg_bin: str | None = None,
    ffprobe_bin: str | None = None,
    src_duration: float | None = None,
    second_src_duration: float | None = None,
) -> Path:
    """Trim and normalize clip to target resolution, framerate, and pixel format."""
    bin_path = ffmpeg_bin or get_ffmpeg_cmd()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    src_dur = src_duration if src_duration is not None else safe_duration(source_path, ffprobe_bin)
    start_sec, effective_dur = clamp_window(start_sec, duration_sec, src_dur)

    use_hstack = bool(both_cameras and second_source_path and second_source_path.is_file())
    if use_hstack and second_source_path is not None:
        sec_dur = (
            second_src_duration
            if second_src_duration is not None
            else safe_duration(second_source_path, ffprobe_bin)
        )
        second_start_sec, sec_eff_dur = clamp_window(second_start_sec, effective_dur, sec_dur)
        if sec_dur > 0.0:
            effective_dur = min(effective_dur, sec_eff_dur)

    if use_hstack:
        half_w = width // 2
        vf_chain = (
            f"[0:v]scale={half_w}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={half_w}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1[v0];"
            f"[1:v]scale={half_w}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={half_w}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1[v1];"
            "[v0][v1]hstack=inputs=2:shortest=1,format=yuv420p[outv]"
        )
        cmd = [
            bin_path,
            "-y",
            "-ss",
            f"{start_sec:.3f}",
            "-t",
            f"{effective_dur:.3f}",
            "-i",
            str(source_path),
            "-ss",
            f"{second_start_sec:.3f}",
            "-t",
            f"{effective_dur:.3f}",
            "-i",
            str(second_source_path),
            "-filter_complex",
            vf_chain,
            "-map",
            "[outv]",
            "-r",
            str(fps),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-an",
            str(out_path),
        ]
    else:
        vf_chain = (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p"
        )
        cmd = [
            bin_path,
            "-y",
            "-ss",
            f"{start_sec:.3f}",
            "-t",
            f"{effective_dur:.3f}",
            "-i",
            str(source_path),
            "-vf",
            vf_chain,
            "-r",
            str(fps),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-an",
            str(out_path),
        ]

    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg normalization failed for {out_path.name}: {res.stderr[-1000:]}")
    return out_path


def build_xfade_filter(clip_durations: list[float], crossfade_sec: float) -> tuple[str, str, float]:
    """Construct filter_complex string and output tag for chaining clips with xfade."""
    n = len(clip_durations)
    if n <= 1:
        return "", "0:v", clip_durations[0] if clip_durations else 0.0

    filter_parts: list[str] = []
    curr_stream = "0:v"
    cum_dur = clip_durations[0]

    for i in range(1, n):
        offset = max(0.0, cum_dur - crossfade_sec)
        next_stream = f"v{i}"
        filter_parts.append(
            f"[{curr_stream}][{i}:v]xfade=transition=fade:duration={crossfade_sec:.3f}:offset={offset:.3f}[{next_stream}]"
        )
        cum_dur = offset + clip_durations[i]
        curr_stream = next_stream

    return ";".join(filter_parts), curr_stream, cum_dur


def join_clips(
    clip_paths: list[Path],
    clip_durations: list[float],
    out_path: Path,
    crossfade_sec: float = DEFAULT_CROSSFADE,
    ffmpeg_bin: str | None = None,
) -> Path:
    """Join normalized clips with crossfade (or direct concat) and apply faststart."""
    bin_path = ffmpeg_bin or get_ffmpeg_cmd()
    if not clip_paths:
        raise ValueError("Cannot join an empty list of clips")

    if len(clip_paths) == 1:
        cmd = [
            bin_path,
            "-y",
            "-i",
            str(clip_paths[0]),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"Single clip join failed: {res.stderr[-1000:]}")
        return out_path

    if crossfade_sec <= 0.0 or min(clip_durations, default=0.0) < 0.15:
        concat_txt = out_path.parent / "concat_list.txt"
        lines = [f"file '{p.resolve().as_posix()}'" for p in clip_paths]
        concat_txt.write_text("\n".join(lines), encoding="utf-8")
        cmd = [
            bin_path,
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_txt),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        concat_txt.unlink(missing_ok=True)
        if res.returncode != 0:
            raise RuntimeError(f"Concat join failed: {res.stderr[-1000:]}")
        return out_path

    safe_xfade = min(crossfade_sec, min(clip_durations) * 0.45)
    filter_complex, out_stream, _ = build_xfade_filter(clip_durations, safe_xfade)
    cmd = [bin_path, "-y"]
    for p in clip_paths:
        cmd.extend(["-i", str(p)])
    cmd.extend(
        [
            "-filter_complex",
            filter_complex,
            "-map",
            f"[{out_stream}]",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-an",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
    )
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Xfade join failed: {res.stderr[-1000:]}")
    return out_path


def generate_poster(
    video_path: Path,
    poster_path: Path,
    at_sec: float = 1.0,
    ffmpeg_bin: str | None = None,
) -> Path:
    """Generate a high-quality poster JPEG snapshot from the video."""
    bin_path = ffmpeg_bin or get_ffmpeg_cmd()
    cmd = [
        bin_path,
        "-y",
        "-ss",
        f"{max(0.0, at_sec):.3f}",
        "-i",
        str(video_path),
        "-vframes",
        "1",
        "-q:v",
        "2",
        str(poster_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not poster_path.is_file():
        raise RuntimeError(f"Poster generation failed: {res.stderr[-1000:]}")
    return poster_path
