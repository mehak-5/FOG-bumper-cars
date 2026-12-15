"""Lists DirectShow (Windows) webcam names through ffmpeg."""

from __future__ import annotations

import asyncio
import re
import sys
from collections.abc import Awaitable, Callable
from typing import Any

from backend.app.config import (
    CameraConfig,
    FileSource,
    RecordingConfig,
    StreamSource,
    WebcamSource,
)

_DSHOW_VIDEO = re.compile(r'"([^"]+)" \((?:video|none)\)')


# this function is a text parser jo ffnpeg m se cameras ke naam dhund kr list bnata h
def parse_dshow(text: str) -> list[str]:
    return list(dict.fromkeys(_DSHOW_VIDEO.findall(text)))


# ye function btata h ki camera 0 konsa h or 1 konsa h
# (app start hone k baad bcknd ko pta hona chiye ki konsa camera 0 h or konsa 1)
async def list_webcams(ffmpeg_path: str) -> list[str]:
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    proc = await asyncio.create_subprocess_exec(
        ffmpeg_path,
        "-nostdin",
        "-hide_banner",
        "-list_devices",
        "true",
        "-f",
        "dshow",
        "-i",
        "dummy",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        **kwargs,
    )
    _, err = await proc.communicate()  # ffmpeg prints the device list on stderr
    return parse_dshow(err.decode("utf-8", errors="replace"))


async def build_ffmpeg_input_args(
    cam: CameraConfig,
    rec: RecordingConfig,
    platform: str,
    *,
    live_timestamps: bool = False,
    rtbufsize: str | None = None,
    missing_webcam_msg: str | None = None,
    list_webcams_fn: Callable[[str], Awaitable[list[str]]] = list_webcams,
) -> list[str]:
    """Build FFmpeg input flags for webcam, network stream, or looping dev file."""
    extra = list(cam.input_args or [])
    src = cam.source
    live = ["-use_wallclock_as_timestamps", "1"] if live_timestamps else []

    if isinstance(src, WebcamSource):
        if platform == "win32":
            name = src.name
            if name is None:
                names = await list_webcams_fn(rec.ffmpeg_path)
                idx = src.index or 0
                name = names[idx] if idx < len(names) else None
            if not name:
                raise RuntimeError(missing_webcam_msg or f"Webcam #{src.index} not found")
            buf = ["-rtbufsize", rtbufsize] if rtbufsize else []
            return [*extra, *buf, *live, "-f", "dshow", "-i", f"video={name}"]
        return [*extra, *live, "-f", "v4l2", "-i", src.name or f"/dev/video{src.index}"]

    if isinstance(src, StreamSource):
        rtsp = src.url.lower().startswith("rtsp")
        opts = (
            ["-rtsp_transport", "tcp", "-timeout", str(int(rec.open_timeout_seconds * 1e6))]
            if rtsp
            else []
        )
        return [*extra, *opts, *live, "-i", src.url]

    assert isinstance(src, FileSource)
    return [*extra, "-re", "-stream_loop", "-1", "-i", src.path]
