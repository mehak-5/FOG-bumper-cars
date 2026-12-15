"""Lists DirectShow (Windows) webcam names through ffmpeg."""

from __future__ import annotations

import asyncio
import re
import sys
from typing import Any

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
