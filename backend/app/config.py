"""Loads and validates config/venue.yaml (Pydantic). Port of src/backend/services/config.ts."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PositiveFloat,
    PositiveInt,
    field_validator,
    model_validator,
)

from backend.app.core.atomic import atomic_write_text


class WebcamSource(BaseModel):
    type: Literal["webcam"] = "webcam"
    index: int | None = None
    name: str | None = None


class StreamSource(BaseModel):
    type: Literal["stream"] = "stream"
    url: str


class FileSource(BaseModel):
    type: Literal["file"] = "file"
    path: str


Source = WebcamSource | StreamSource | FileSource

_FILE_EXT = re.compile(r"\.(mp4|mkv|avi|mov|ts)$", re.I)
_URL = re.compile(r"^[a-z]+://", re.I)
_CAMERA_ID = re.compile(r"^[\w-]+$")


def resolve_app_root() -> Path:
    """Folder that holds config/, backend/models/ and storage/ (the exe folder when frozen)."""
    if "BUMPER_APP_ROOT" in os.environ:
        return Path(os.environ["BUMPER_APP_ROOT"]).resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent.parent


def normalize_source(raw: object, app_root: Path) -> Source:
    """Classify a venue.yaml `source` value: webcam index/name, stream URL, or dev video file."""
    text = str(raw).strip()
    if text.isdigit():
        return WebcamSource(index=int(text))
    if _URL.match(text):
        return StreamSource(url=text)
    if _FILE_EXT.search(text):
        p = Path(text)
        return FileSource(path=str(p if p.is_absolute() else app_root / p))
    return WebcamSource(name=text)


class RecordingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ffmpeg_path: str = "ffmpeg"
    width: PositiveInt = 1280
    height: PositiveInt = 720
    fps: PositiveInt = 25
    format: str = "mp4"
    video_codec: str = "libx264"
    encoder_args: list[str] = Field(default_factory=lambda: ["-preset", "veryfast", "-crf", "23"])
    ride_duration_seconds: PositiveFloat | None = None
    max_duration_seconds: PositiveFloat | None = 600
    open_timeout_seconds: PositiveFloat = 10
    disconnect_timeout_seconds: PositiveFloat = 5


class TriggerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    debounce_seconds: Annotated[float, Field(ge=0)] = 0.5


class StorageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sessions_dir: str = "storage/sessions"
    disk_warn_gb: Annotated[float, Field(ge=0)] = 5


class ServerConfig(BaseModel):
    """Operator app (private) and public share app (tunnel target) ports. Always on 127.0.0.1."""

    model_config = ConfigDict(extra="forbid")

    port: Annotated[int, Field(ge=1024, le=65535)] = 8000
    public_port: Annotated[int, Field(ge=1024, le=65535)] = 8001

    @model_validator(mode="after")
    def _ports_differ(self) -> ServerConfig:
        if self.public_port == self.port:
            raise ValueError("server.public_port must differ from server.port")
        return self


class VenueProfile(BaseModel):
    """Physical constants of one arena type."""

    model_config = ConfigDict(extra="forbid")

    car_radius_ft: PositiveFloat
    ground_offset_ft: Annotated[float, Field(ge=0)] = 0.0
    contact_slack_ft: Annotated[float, Field(ge=0)] = 0.50


def _default_profiles() -> dict[str, VenueProfile]:
    return {
        "ring_car": VenueProfile(car_radius_ft=2.75, ground_offset_ft=0.15, contact_slack_ft=0.50),
        "body_car": VenueProfile(car_radius_ft=3.25, ground_offset_ft=0.45, contact_slack_ft=0.50),
    }


class GeometryConfig(BaseModel):
    """Floor geometry: venue profiles and which calibration file belongs to which camera."""

    model_config = ConfigDict(extra="forbid")

    default_profile: str = "ring_car"
    profiles: dict[str, VenueProfile] = Field(default_factory=_default_profiles)
    calibration: dict[str, str] = Field(default_factory=dict)  # camera id -> calibration json

    @model_validator(mode="after")
    def _default_exists(self) -> GeometryConfig:
        if self.default_profile not in self.profiles:
            raise ValueError(
                f"geometry.default_profile '{self.default_profile}' is not in profiles"
            )
        return self


class DetectionConfig(BaseModel):
    """YOLO inference and ByteTrack settings. Paths are relative to the app root."""

    model_config = ConfigDict(extra="forbid")

    model_path: str = "backend/models/best.pt"  # .pt, .onnx or .engine
    tracker_config: str = "backend/config/bytetrack_bumper.yaml"
    conf: Annotated[float, Field(gt=0, le=1)] = 0.15
    iou: Annotated[float, Field(gt=0, le=1)] = 0.75
    imgsz: PositiveInt = 640


class KinematicsConfig(BaseModel):
    """Savitzky-Golay smoothing and the 3-condition crash criteria."""

    model_config = ConfigDict(extra="forbid")

    savgol_window: PositiveInt = 9
    savgol_polyorder: PositiveInt = 2
    min_contact_frames: PositiveInt = 2
    min_closing_speed_ft_s: PositiveFloat = 1.5
    min_speed_change_ratio: PositiveFloat = 0.40
    min_direction_change_deg: PositiveFloat = 30.0
    response_window_sec: PositiveFloat = 0.50
    refractory_period_sec: PositiveFloat = 2.0


class VenueInfo(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str | None = None


class RawCamera(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    source: int | str
    enabled: bool = True
    input_args: list[str] | None = None

    @field_validator("id")
    @classmethod
    def _id_chars(cls, v: str) -> str:
        if not _CAMERA_ID.match(v):
            raise ValueError("camera id may only contain letters, digits, _ and -")
        return v

    @field_validator("source")
    @classmethod
    def _source_not_empty(cls, v: int | str) -> int | str:
        if isinstance(v, str) and not v.strip():
            raise ValueError("camera source must not be empty")
        return v


class ReelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    both_cameras: bool = False
    crossfade_seconds: float = Field(default=0.3, ge=0.0, le=3.0)
    target_reel_seconds: float = Field(default=30.0, ge=5.0, le=300.0)
    width: int = Field(default=1080, ge=320)
    height: int = Field(default=1920, ge=240)
    fps: int = Field(default=30, ge=1, le=120)
    intro_file: str | None = None
    outro_file: str | None = None
    logo_file: str | None = "backend/assets/fog_logo.png"
    brand_text: str = "Presented by FOG Technologies"
    music_file: str | None = "backend/assets/reel_music.mp3"
    trendy_mode: bool = True
    only_bumper_cars: bool = True
    target_classes: list[str] | None = None


class VenueFile(BaseModel):
    """Schema of venue.yaml itself (what is validated and what the UI writes back)."""

    model_config = ConfigDict(extra="forbid")

    venue: VenueInfo = Field(default_factory=VenueInfo)
    recording: RecordingConfig = Field(default_factory=RecordingConfig)
    trigger: TriggerConfig = Field(default_factory=TriggerConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    reel: ReelConfig = Field(default_factory=ReelConfig)
    cameras: list[RawCamera] = Field(default_factory=list)
    geometry: GeometryConfig = Field(default_factory=GeometryConfig)
    detection: DetectionConfig = Field(default_factory=DetectionConfig)
    kinematics: KinematicsConfig = Field(default_factory=KinematicsConfig)


class CameraConfig(BaseModel):
    id: str
    name: str
    source: Source
    input_args: list[str] | None = None


class AppConfig(BaseModel):
    venue: VenueInfo
    recording: RecordingConfig
    trigger: TriggerConfig
    server: ServerConfig
    sessions_dir: Path
    cameras: list[CameraConfig]
    disk_warn_gb: float
    reel: ReelConfig = Field(default_factory=ReelConfig)
    geometry: GeometryConfig = Field(default_factory=GeometryConfig)
    detection: DetectionConfig = Field(default_factory=DetectionConfig)
    kinematics: KinematicsConfig = Field(default_factory=KinematicsConfig)


class ConfigError(ValueError):
    """Raised for any unreadable or invalid venue config."""


def _source_key(src: Source) -> str | None:
    if isinstance(src, StreamSource):
        return src.url
    if isinstance(src, WebcamSource):
        return f"webcam:{src.index if src.index is not None else src.name}"
    return None  # file sources may legitimately repeat (dev loops)


def _resolve_optional_path(value: str | None, app_root: Path) -> str | None:
    if not value or not value.strip():
        return None
    p = Path(value.strip())
    return str(p if p.is_absolute() else (app_root / p).resolve())


def load_config(path: str | Path, app_root: str | Path, data_root: str | Path) -> AppConfig:
    path, app_root, data_root = Path(path), Path(app_root), Path(data_root)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as err:
        raise ConfigError(f"Cannot read config {path}: {err}") from err
    try:
        doc = VenueFile.model_validate(raw)
    except ValueError as err:
        raise ConfigError(f"Invalid config {path}: {err}") from err

    ids: set[str] = set()
    for cam in doc.cameras:
        if cam.id in ids:
            raise ConfigError(f"Camera id '{cam.id}' is not unique")
        ids.add(cam.id)

    recording = doc.recording
    if env_ffmpeg := os.environ.get("FFMPEG_PATH"):
        recording = recording.model_copy(update={"ffmpeg_path": env_ffmpeg})

    cameras = [
        CameraConfig(
            id=c.id,
            name=c.name,
            source=normalize_source(c.source, app_root),
            input_args=c.input_args,
        )
        for c in doc.cameras
        if c.enabled
    ]
    if not cameras:
        raise ConfigError("No enabled cameras in configuration")

    # Two recorders on one device/stream would compete for the connection.
    seen: set[str] = set()
    for cam in cameras:
        key = _source_key(cam.source)
        if key is None:
            continue
        if key in seen:
            raise ConfigError(f"Camera '{cam.id}' uses the same source as another enabled camera")
        seen.add(key)

    sessions = Path(doc.storage.sessions_dir)
    reel = doc.reel.model_copy(
        update={
            "intro_file": _resolve_optional_path(doc.reel.intro_file, app_root),
            "outro_file": _resolve_optional_path(doc.reel.outro_file, app_root),
            "logo_file": _resolve_optional_path(doc.reel.logo_file, app_root),
            "music_file": _resolve_optional_path(doc.reel.music_file, app_root),
        }
    )
    return AppConfig(
        venue=doc.venue,
        recording=recording,
        trigger=doc.trigger,
        server=doc.server,
        sessions_dir=sessions if sessions.is_absolute() else data_root / sessions,
        cameras=cameras,
        disk_warn_gb=doc.storage.disk_warn_gb,
        reel=reel,
        geometry=doc.geometry,
        detection=doc.detection,
        kinematics=doc.kinematics,
    )


def save_config_text(path: str | Path, text: str) -> None:
    """Validate then atomically replace venue.yaml (tmp -> fsync -> os.replace).

    Nothing is written if the new text fails schema validation.
    """
    path = Path(path)
    try:
        VenueFile.model_validate(yaml.safe_load(text) or {})
    except (ValueError, yaml.YAMLError) as err:
        raise ConfigError(f"Refusing to save invalid config: {err}") from err
    atomic_write_text(path, text)
