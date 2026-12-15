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
TRENDY_XFADES: tuple[str, ...] = ("smoothleft", "wipeleft", "zoomin", "dissolve", "slideright")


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


def probe_video_dimensions(
    file_path: Path, ffprobe_bin: str | None = None
) -> tuple[int, int] | None:
    """Return display (width, height) of the primary video stream, or None on error."""
    try:
        info = probe_media(file_path, ffprobe_bin=ffprobe_bin)
        for st in info.get("streams", []):
            if st.get("codec_type") == "video":
                w = int(st.get("width") or 0)
                h = int(st.get("height") or 0)
                if w > 0 and h > 0:
                    return w, h
    except Exception as err:
        log.debug("Could not probe dimensions for %s: %s", file_path, err)
    return None


def clamp_window(start_sec: float, duration_sec: float, src_dur: float) -> tuple[float, float]:
    """Clamp clip start and duration cleanly within an available source duration."""
    safe_start = max(0.0, start_sec)
    safe_dur = max(0.2, duration_sec)
    if src_dur <= 0.0:
        return safe_start, safe_dur
    clamped_start = min(safe_start, max(0.0, src_dur - 0.5))
    remaining = max(0.2, src_dur - clamped_start)
    return clamped_start, min(safe_dur, remaining)


def _focus_crop_expr(
    width: int,
    height: int,
    *,
    zoom_factor: float,
    focus_xy: tuple[float, float] | None,
) -> str:
    """Build scale-then-focal-crop filter targeting moving cars around focus_xy."""
    zoom = max(1.0, min(2.0, zoom_factor))
    fx, fy = focus_xy if focus_xy is not None else (0.5, 0.5)
    fx = max(0.0, min(1.0, fx))
    fy = max(0.0, min(1.0, fy))
    sw = max(width, int(round(width * zoom)))
    sh = max(height, int(round(height * zoom)))
    # Make even dimensions for yuv420p compatibility
    sw += sw % 2
    sh += sh % 2
    return (
        f"scale={sw}:{sh}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height}:'max(0,min(iw-{width},iw*{fx:.4f}-{width}/2))':"
        f"'max(0,min(ih-{height},ih*{fy:.4f}-{height}/2))'"
    )


def _build_single_vf(
    width: int,
    height: int,
    *,
    trendy: bool,
    slow_mo_factor: float,
    src_dims: tuple[int, int] | None,
    zoom_factor: float = 1.0,
    focus_xy: tuple[float, float] | None = None,
    flashback: bool = False,
) -> tuple[str, bool]:
    """Build video filter for single-cam clip; returns (filter_str, uses_filter_complex)."""
    pts_prefix = f"setpts={slow_mo_factor:.3f}*PTS," if slow_mo_factor > 1.01 else ""
    if not trendy:
        vf = (
            f"{pts_prefix}scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p"
        )
        return vf, False

    grade = (
        "eq=contrast=1.12:saturation=0.52:brightness=0.02"
        if flashback
        else "eq=contrast=1.06:saturation=1.14"
    )
    is_vertical_target = height > width
    is_landscape_src = src_dims is not None and src_dims[0] > src_dims[1]

    if is_vertical_target and is_landscape_src:
        fg_zoom = max(1.0, min(1.6, zoom_factor))
        if fg_zoom > 1.01 and focus_xy is not None:
            fx, fy = max(0.0, min(1.0, focus_xy[0])), max(0.0, min(1.0, focus_xy[1]))
            fg_crop = (
                f"crop=iw/{fg_zoom:.3f}:ih/{fg_zoom:.3f}:"
                f"'max(0,min(iw-ow,iw*{fx:.4f}-ow/2))':"
                f"'max(0,min(ih-oh,ih*{fy:.4f}-oh/2))',"
            )
        else:
            fg_crop = ""
        fc = (
            f"[0:v]{pts_prefix}split=2[bg_raw][fg_raw];"
            f"[bg_raw]scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},boxblur=20:2,eq=brightness=-0.12:saturation=0.9[bg];"
            f"[fg_raw]{fg_crop}scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"{grade}[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,format=yuv420p[outv]"
        )
        return fc, True

    crop_step = _focus_crop_expr(
        width,
        height,
        zoom_factor=zoom_factor,
        focus_xy=focus_xy,
    )
    vf = f"{pts_prefix}{crop_step},{grade},setsar=1,format=yuv420p"
    return vf, False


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
    trendy: bool = False,
    slow_mo_factor: float = 1.0,
    src_dimensions: tuple[int, int] | None = None,
    zoom_factor: float = 1.0,
    focus_xy: tuple[float, float] | None = None,
    flashback: bool = False,
    badge_png: Path | None = None,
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
        dims = src_dimensions
        if dims is None and trendy and height > width:
            dims = probe_video_dimensions(source_path, ffprobe_bin)
        filt, is_complex = _build_single_vf(
            width,
            height,
            trendy=trendy,
            slow_mo_factor=slow_mo_factor,
            src_dims=dims,
            zoom_factor=zoom_factor,
            focus_xy=focus_xy,
            flashback=flashback,
        )
        has_badge = bool(badge_png and badge_png.is_file())
        if has_badge and badge_png is not None:
            if is_complex:
                filt = (
                    f"{filt.replace('[outv]', '[preb]')};"
                    "[preb][1:v]overlay=0:0:format=auto,format=yuv420p[outv]"
                )
            else:
                filt = f"[0:v]{filt}[preb];[preb][1:v]overlay=0:0:format=auto,format=yuv420p[outv]"
            cmd = [
                bin_path,
                "-y",
                "-ss",
                f"{start_sec:.3f}",
                "-t",
                f"{effective_dur:.3f}",
                "-i",
                str(source_path),
                "-i",
                str(badge_png),
                "-filter_complex",
                filt,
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
            filter_args = (
                ["-filter_complex", filt, "-map", "[outv]"] if is_complex else ["-vf", filt]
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
                *filter_args,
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


def build_xfade_filter(
    clip_durations: list[float],
    crossfade_sec: float,
    transitions: tuple[str, ...] | list[str] | None = None,
) -> tuple[str, str, float]:
    """Construct filter_complex string and output tag for chaining clips with xfade."""
    n = len(clip_durations)
    if n <= 1:
        return "", "0:v", clip_durations[0] if clip_durations else 0.0

    xfade_list = list(transitions) if transitions else ["fade"]
    filter_parts: list[str] = []
    curr_stream = "0:v"
    cum_dur = clip_durations[0]

    for i in range(1, n):
        offset = max(0.0, cum_dur - crossfade_sec)
        next_stream = f"v{i}"
        tr_name = xfade_list[(i - 1) % len(xfade_list)]
        filter_parts.append(
            f"[{curr_stream}][{i}:v]xfade=transition={tr_name}:duration={crossfade_sec:.3f}:offset={offset:.3f}[{next_stream}]"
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
    *,
    transitions: tuple[str, ...] | list[str] | None = None,
    overlay_png: Path | None = None,
    music_path: Path | None = None,
) -> Path:
    """Join normalized clips with xfade, optional brand overlay PNG, and optional audio."""
    bin_path = ffmpeg_bin or get_ffmpeg_cmd()
    if not clip_paths:
        raise ValueError("Cannot join an empty list of clips")

    has_overlay = bool(overlay_png and overlay_png.is_file())
    has_music = bool(music_path and music_path.is_file())

    if len(clip_paths) == 1 and not has_overlay and not has_music:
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

    if (
        (crossfade_sec <= 0.0 or min(clip_durations, default=0.0) < 0.15)
        and not has_overlay
        and not has_music
    ):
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

    use_xfade = (
        len(clip_paths) > 1 and crossfade_sec > 0.0 and min(clip_durations, default=0.0) >= 0.15
    )
    cmd = [bin_path, "-y"]
    for p in clip_paths:
        cmd.extend(["-i", str(p)])

    filter_parts: list[str] = []
    if use_xfade:
        safe_xfade = min(crossfade_sec, min(clip_durations) * 0.45)
        xfade_filter, base_stream, est_dur = build_xfade_filter(
            clip_durations, safe_xfade, transitions=transitions
        )
        filter_parts.append(xfade_filter)
        base_tag = f"[{base_stream}]"
    elif len(clip_paths) > 1:
        concat_in = "".join(f"[{i}:v]" for i in range(len(clip_paths)))
        filter_parts.append(f"{concat_in}concat=n={len(clip_paths)}:v=1:a=0[vcat]")
        base_tag = "[vcat]"
        est_dur = sum(clip_durations)
    else:
        base_tag = "[0:v]"
        est_dur = clip_durations[0]

    next_idx = len(clip_paths)
    if has_overlay and overlay_png is not None:
        cmd.extend(["-i", str(overlay_png)])
        filter_parts.append(f"{base_tag}[{next_idx}:v]overlay=0:0:format=auto,format=yuv420p[vout]")
        out_map = "[vout]"
        next_idx += 1
    else:
        out_map = base_tag

    audio_args: list[str] = ["-an"]
    if has_music and music_path is not None:
        cmd.extend(["-stream_loop", "-1", "-i", str(music_path)])
        fade_out_start = max(0.0, est_dur - 1.0)
        filter_parts.append(
            f"[{next_idx}:a]afade=t=in:st=0:d=0.4,"
            f"afade=t=out:st={fade_out_start:.2f}:d=1.0,volume=0.85[aout]"
        )
        audio_args = ["-map", "[aout]", "-c:a", "aac", "-b:a", "128k", "-shortest"]

    if filter_parts:
        cmd.extend(["-filter_complex", ";".join(filter_parts)])
    cmd.extend(
        [
            "-map",
            out_map,
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            *audio_args,
            "-movflags",
            "+faststart",
            str(out_path),
        ]
    )
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Reel join failed: {res.stderr[-1000:]}")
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
