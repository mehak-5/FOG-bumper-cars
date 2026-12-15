from pathlib import Path

import pytest

from backend.app.config import (
    ConfigError,
    FileSource,
    StreamSource,
    WebcamSource,
    load_config,
    save_config_text,
)

ROOT = Path(__file__).resolve().parent.parent


def write(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "venue.yaml"
    p.write_text(text, encoding="utf-8")
    return p


def load(p: Path):
    return load_config(p, ROOT, ROOT)


def test_live_config_loads():
    cfg = load(ROOT / "config" / "venue.yaml")
    assert [c.id for c in cfg.cameras] == ["camera_1", "camera_2"]
    assert cfg.recording.fps == 25
    assert cfg.trigger.debounce_seconds == 0.5
    assert cfg.disk_warn_gb == 5


def test_test_config_loads_with_defaults_and_file_sources():
    cfg = load(ROOT / "config" / "venue.test.yaml")
    assert cfg.recording.width == 640
    assert cfg.recording.video_codec == "libx264"  # default preserved
    assert all(isinstance(c.source, FileSource) for c in cfg.cameras)


def test_source_normalization(tmp_path):
    p = write(
        tmp_path,
        """
cameras:
  - {id: a, name: A, source: 0}
  - {id: b, name: B, source: "Logitech C920"}
  - {id: c, name: C, source: "rtsp://h/s"}
""",
    )
    a, b, c = load(p).cameras
    assert a.source == WebcamSource(index=0)
    assert b.source == WebcamSource(name="Logitech C920")
    assert c.source == StreamSource(url="rtsp://h/s")


@pytest.mark.parametrize(
    "body",
    [
        "cameras: []",
        "cameras:\n  - {id: a, name: A, source: 0, enabled: false}",
        "cameras:\n  - {id: a, name: A, source: 0}\n  - {id: a, name: B, source: 1}",
        "cameras:\n  - {id: 'bad id', name: A, source: 0}",
        "cameras:\n  - {id: a, name: A, source: 0}\n  - {id: b, name: B, source: 0}",
        "recording: {fps: 0}\ncameras:\n  - {id: a, name: A, source: 0}",
        "server: {port: 8000, public_port: 8000}\ncameras:\n  - {id: a, name: A, source: 0}",
        "server: {port: 80}\ncameras:\n  - {id: a, name: A, source: 0}",
        "recording: {fsp: 25}\ncameras:\n  - {id: a, name: A, source: 0}",
        'cameras:\n  - {id: a, name: A, source: ""}',
    ],
)
def test_invalid_configs_rejected(tmp_path, body):
    with pytest.raises(ConfigError):
        load(write(tmp_path, body))


def test_missing_file_rejected(tmp_path):
    with pytest.raises(ConfigError):
        load(tmp_path / "nope.yaml")


def test_ffmpeg_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("FFMPEG_PATH", "C:/ff/ffmpeg.exe")
    p = write(tmp_path, "cameras:\n  - {id: a, name: A, source: 0}")
    assert load(p).recording.ffmpeg_path == "C:/ff/ffmpeg.exe"


def test_save_is_atomic_and_validated(tmp_path):
    p = write(tmp_path, "cameras:\n  - {id: a, name: A, source: 0}")
    good = "cameras:\n  - {id: z, name: Z, source: 1}\n"
    save_config_text(p, good)
    assert p.read_text() == good
    assert not (tmp_path / "venue.yaml.tmp").exists()

    with pytest.raises(ConfigError):
        save_config_text(p, "recording: {fps: -1}")
    assert p.read_text() == good  # unchanged on rejection
    assert not (tmp_path / "venue.yaml.tmp").exists()


def test_default_ports_are_distinct(tmp_path):
    p = write(tmp_path, "cameras:\n  - {id: a, name: A, source: 0}")
    cfg = load(p)
    assert (cfg.server.port, cfg.server.public_port) == (8000, 8001)


def test_live_config_has_geometry_detection_and_kinematics():
    cfg = load(ROOT / "config" / "venue.yaml")
    assert cfg.detection.conf == 0.15
    assert cfg.detection.iou == 0.75
    assert cfg.detection.imgsz == 640
    assert cfg.kinematics.refractory_period_sec == 2.0
    assert cfg.kinematics.savgol_window == 9
    assert cfg.geometry.profiles["ring_car"].car_radius_ft == 2.75
    assert cfg.geometry.profiles["body_car"].car_radius_ft == 3.25
    assert cfg.geometry.profiles["body_car"].contact_slack_ft == 0.50
    assert set(cfg.geometry.calibration) == {"camera_1", "camera_2"}
    for rel in [*cfg.geometry.calibration.values(), cfg.detection.tracker_config]:
        assert (ROOT / rel).is_file(), rel


def test_sections_are_optional_and_default_to_tuned_values(tmp_path):
    cfg = load(ROOT / "config" / "venue.test.yaml")
    assert cfg.detection.conf == 0.15
    assert cfg.kinematics.refractory_period_sec == 2.0
    assert cfg.geometry.calibration == {}


def test_unknown_default_profile_is_rejected(tmp_path):
    p = write(
        tmp_path,
        "geometry: {default_profile: nope}\ncameras:\n  - {id: a, name: A, source: 0}\n",
    )
    with pytest.raises(ConfigError):
        load(p)


def test_saving_the_live_config_keeps_the_new_sections(tmp_path):
    import yaml

    text = (ROOT / "config" / "venue.yaml").read_text(encoding="utf-8")
    p = tmp_path / "venue.yaml"
    save_config_text(p, yaml.safe_dump(yaml.safe_load(text), sort_keys=False))
    cfg = load(p)
    assert cfg.geometry.calibration["camera_2"] == "config/calibration/bc2.json"
    assert (cfg.reel.width, cfg.reel.height, cfg.reel.fps) == (1080, 1920, 30)
    assert cfg.reel.brand_text == "Presented by FOG Technologies"
    assert cfg.reel.trendy_mode is True
    assert cfg.reel.logo_file and Path(cfg.reel.logo_file).is_file()
