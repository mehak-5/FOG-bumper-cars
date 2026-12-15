# Branch Guide: `mj-bc-v1`

**Repository:** FOG Bumper Car Moments  
**Branch:** `mj-bc-v1` (merged `LS-python-v1`, `3dd9a57`, and `company/feat/mj-bc-v1` @ `6da2491` + CI & 30s ranking fixes)  
**Runtime Stack:** Python 3.11+ (FastAPI, Pydantic v2, Ultralytics YOLO + ByteTrack, SciPy, Shapely, OpenCV, FFmpeg) + Jinja2/HTMX/Pico.css + thin Electron shell

---

## 1. High-Level Architecture

The branch implements a complete, offline-first bumper-car recording, AI highlight-reel generation, and guest QR sharing system split into two isolated local HTTP servers managed by a single Python backend process and launched by a thin Electron shell:

- **Operator App (`127.0.0.1:8000`, private):** Camera configuration, live on-demand MJPEG camera streams, ride start/stop controls, keyboard/PCB triggers, background processing queue, ride history, Highlight Reel Modal, and tunnel/QR controls. Guarded by `TrustedHostMiddleware` and CSRF origin checks (`backend/app/security.py`).
- **Public Share App (`127.0.0.1:8001`, tunnel target):** Strictly isolated FastAPI app (`backend/app/public/app.py`) exposed via Cloudflare/ngrok tunnel. Serves only tokenized guest pages (`/r/{token}`), HTTP 206 byte-range MP4 streaming, posters, and downloads—never exposing operator routes or raw camera feeds.
- **Thin Electron Shell (`electron/src/`):** Auto-detects `.venv` Python (`resolveBackendCommand()`), launches `python -m backend.app.main` (or bundled `bumper-backend.exe` in packaged builds), polls `/api/health`, handles graceful `/api/app/quit` shutdown with process-tree kill fallback, and opens the operator window.

---

## 2. Repository Layout on `mj-bc-v1`

| Area | Key Files | Purpose |
|---|---|---|
| **App Entry & Core** | `backend/app/main.py`, `context.py`, `config.py`, `security.py`, `core/{atomic,events,logger,models,ts_generator}.py` | FastAPI factory/lifespan, Pydantic config (`venue.yaml`), crash-safe atomic JSON writes, `EventBus`, WebSocket wire models + TS codegen |
| **Recorder & Preview** | `backend/app/recorder/{camera,devices,preview,recorder_manager}.py` | Crash-safe fragmented MP4 recording (`frag_keyframe+empty_moov`, `-g 1`), DirectShow device listing + shared `build_ffmpeg_input_args`, on-demand JPEG preview pipes, multi-camera ride state machine |
| **Triggers** | `backend/app/triggers/{keyboard_trigger,pcb_trigger}.py` | Global `pynput` debounced keyboard trigger + hardware PCB stub |
| **Processing & Geometry** | `backend/app/processing/{worker,service,pipeline,settings,types,extraction,segmentation,ranking}.py` | Isolated OS worker process, FIFO job queue, YOLO + ByteTrack extraction, `SpatialMapper` projection, segmentation, 30s highlight ranking |
| **Spatial & Crash Engine** | `backend/app/processing/geometry/{mapper,calibration}.py`, `backend/app/processing/crash/{crash_engine,detect}.py` | Planar homography (`pixel_to_floor`, `floor_to_pixel`), Shapely floor masking, `floor_homography` unit/RANSAC importer, Savitzky-Golay 3-condition `CrashStateMachine` |
| **Reel Builder** | `backend/app/reel/{builder,ffmpeg_ops,branding}.py`, `backend/assets/fog_logo.png` | 1080×1920 @ 30fps vertical reel engine (`branding.py` bottom pill `"Presented by FOG Technologies"`, blurred 9:16 fill, color pop, slow-mo crash, dynamic `xfade`, `+faststart`) |
| **Operator UI & WebSocket** | `backend/app/ui/{router.py,templates/*,ts/*,static/*}`, `backend/app/ws/{router,handlers,connection_manager}.py` | Jinja2 + HTMX + Pico.css pages (`console`, `cameras`, `settings`, `history` with `#reel-modal`, `logs`), strict TS WebSocket client |
| **Public Share & Services** | `backend/app/public/app.py`, `backend/app/services/{desktop,publisher,qr,session_store,share,startup,tunnel}.py` | Isolated share server, token index (`share_index.json`), QR PNG generation, Cloudflare/ngrok tunnel manager, boot recovery |
| **Config & Models** | `config/venue.yaml`, `config/calibration/{bc1,bc2}.json`, `backend/config/bytetrack_bumper.yaml`, `backend/models/best.pt` | Venue config, sample calibrations, ByteTrack config, custom bumper-car YOLO weights (`car_0`) |
| **Electron & Tooling** | `electron/src/{main,preload,backend-process}.ts`, `tools/{ci,dev,build_ts,build_backend,gen_ts_types,import_floor_homography,list_cameras,make_test_videos}.py` | Electron launcher, CI runner, TS codegen/build, PyInstaller spec (`bumper-backend.spec`), calibration CLI importer |

---

## 3. Configuration (`config/venue.yaml` & `backend/app/config.py`)

`AppConfig` / `VenueFile` validates and exposes:
- `venue`: `name`, `moments_server_url`
- `recording`: `ffmpeg_path`, `width`, `height`, `fps`, `format`, `video_codec`, `encoder_args`, `ride_duration_seconds`, `max_duration_seconds`, `open_timeout_seconds`, `disconnect_timeout_seconds`
- `trigger`: `debounce_seconds`
- `storage`: `sessions_dir`, `disk_warn_gb`
- `server`: `port` (`8000`), `public_port` (`8001`, validated distinct)
- `reel`: `both_cameras`, `crossfade_seconds` (`0.3`), `target_reel_seconds` (`30.0`), `width` (`1080`), `height` (`1920`), `fps` (`30`), `logo_file` (`backend/assets/fog_logo.png`), `brand_text` (`Presented by FOG Technologies`), `music_file`, `trendy_mode` (`True`), `intro_file`, `outro_file`, `only_bumper_cars` (`True`), `target_classes`
- `cameras`: `id`, `name`, `source` (webcam index/name, stream URL, or video file), `enabled`, `input_args`
- `geometry`: `default_profile` (`ring_car` / `body_car`), `profiles` (`car_radius_ft`, `ground_offset_ft`, `contact_slack_ft`), `calibration` (`camera_id -> json path`)
- `detection`: `model_path` (`backend/models/best.pt`), `tracker_config` (`backend/config/bytetrack_bumper.yaml`), `conf` (`0.15`), `iou` (`0.75`), `imgsz` (`640`)
- `kinematics`: `savgol_window` (`9`), `savgol_polyorder` (`2`), `min_contact_frames` (`2`), `min_closing_speed_ft_s` (`1.5`), `min_speed_change_ratio` (`0.4`), `min_direction_change_deg` (`30.0`), `response_window_sec` (`0.5`), `refractory_period_sec` (`2.0`)

---

## 4. Recording, Preview & Streaming Flow

1. **On-Demand Preview & HTTP Camera Streaming:**
   - `PreviewManager` (`backend/app/recorder/preview.py`) manages per-camera lightweight MJPEG FFmpeg pipes (`scale=320:180,fps=2`).
   - WebSocket messages `preview.open` / `preview.close` toggle live camera feeds on demand; frames are streamed to the browser over HTTP MJPEG at `GET /api/cameras/{camera_id}/stream` (replacing WebSocket base64 frames).
   - `set_recording(camera_id, True/False)` cleanly releases the DirectShow device before recording starts and reopens active feeds after recording ends.
2. **Crash-Safe Recording:**
   - `CameraRecorder` (`backend/app/recorder/camera.py`) records fragmented MP4 (`-movflags frag_keyframe+empty_moov`, `-g 1`) so sudden power loss leaves playable footage, monitors frame progress via watchdog timeouts, and deletes 0-byte files on failure.
   - `RecorderManager` (`backend/app/recorder/recorder_manager.py`) coordinates multi-camera start/stop, records `offset_sec` (first-frame alignment relative to ride start), enforces a `release_cooldown` (default `1.0s`, configurable for tests) for DirectShow handle release, writes `session.json`, and emits `Events.RIDE_FINISHED`.

---

## 5. 4-Stage AI Processing & Reel Pipeline

`ProcessingService` (`backend/app/processing/service.py`) queues finished rides FIFO and runs `worker.run_job()` in an isolated OS process through `pipeline.execute_stage()` (`STAGES = ("extracting", "segmenting", "ranking", "building")`):

1. **`extracting` (`extraction.py`):**
   - Builds `YOLODetector` from `ProcessingSettings` (`.pt`, `.onnx`, or `.engine` + `bytetrack_bumper.yaml`, `conf=0.15`, `iou=0.75`, `imgsz=640`) with bumper-car class filtering (`DEFAULT_BUMPER_CAR_CLASSES`, `is_bumper_car_class()`).
   - Drops untracked boxes (`res.boxes.id is None`).
   - Scales pixel ground-contact points (`y2 - 0.05 * height`) to the camera's calibration resolution (`SpatialMapper`), computes `(world_x_ft, world_y_ft)` and `in_floor`, and writes `detections.parquet`.
2. **`segmenting` (`segmentation.py` + `crash/detect.py`):**
   - Filters bumper-car detections when `only_bumper_cars` is enabled; if none exist, marks `bumper_car_detected: false` (no fallback reel is built).
   - Bins detections into 1s windows (`object_count`, `speed`, `accel`, `iou_max`, `proximity`, `camera_agreement`, `avg_confidence`), smooths a 1D activity curve, detects peaks, pads/merges intervals `[2.0, 8.0]s`, tightens spans per camera, and writes `moments.json`.
   - Runs `detect_session_crashes()` per calibrated camera via `CrashStateMachine` (Savitzky-Golay smoothing + contact distance + closing speed + speed/heading response) and writes `crashes.json`.
3. **`ranking` (`ranking.py`):**
   - Loads physics-confirmed collisions from `crashes.json` (`_load_crashes()`), boosts overlapping segmentation candidates, and synthesizes `confirmed_crash` windows for uncovered crashes (`_merge_crash_candidates()`).
   - Scores candidates with `S = 0.35*E + 0.15*D + 0.25*M + 0.15*A + 0.10*C`.
   - Runs diversity-first selection (`DEFAULT_MAX_PER_EVENT_TYPE = 3` in Pass 1) and, when no explicit hard cap is provided, fills remaining target duration (`30.0s`) in Pass 2/3, plus `_supplement_from_detections()` to top up short candidate sets from active bumper-car windows in `detections.parquet`.
4. **`building` (`reel/builder.py`):**
   - Normalizes selected clips (single camera or side-by-side `hstack` when `both_cameras=True`, plus optional intro/outro) to `1280x720`, `25fps`, `yuv420p`, `libx264`.
   - Joins clips with FFmpeg `xfade` (0.3s fade), applies `-movflags +faststart`, extracts `poster.jpg`, validates duration via `ffprobe`, and writes `reel` metadata to `session.json`.

---

## 6. Floor Calibration Importer (`floor_homography`)

- `backend/app/processing/geometry/calibration.py`: Converts `floor_homography` outputs (`H.json`, `points.csv`, `pairs.csv`, `floor.json`, or a full session directory) from `mm`/`cm`/`m`/`ft`/`in` into feet-based calibration JSON for `SpatialMapper`.
- `SpatialMapper.calibrate_from_points()` (`backend/app/processing/geometry/mapper.py`): Normalizes world points, runs pixel-space RANSAC (`world_n -> pixel`), refits inliers, and supports optional `camera_matrix` / `dist_coeffs` undistortion.
- CLI: `python tools/import_floor_homography.py --session-dir <dir> --out config/calibration/bc1.json` (or `--h-json`, `--points`, `--pairs`).

---

## 7. Operator UI, Reel Modal, REST API, WebSocket & Public Share

### Operator Pages (`backend/app/ui/router.py`)
- `GET /` — Console (live camera MJPEG streams, on-demand stream open/close, ride start/stop, latest reel drawer + QR)
- `GET /cameras`, `POST /cameras`, `POST /cameras/add-row`, `POST /cameras/remove-row`
- `GET /settings`, `POST /settings`
- `GET /history`, `GET /history/rows`, `POST /history/{session_id}/open|reprocess|share|unshare`, `DELETE /history/{session_id}` — History table with `<dialog id="reel-modal">` (**Watch & QR** video player, MP4 download, QR code creation/copy)
- `GET /logs`

### Operator REST API (`/api` prefix via `backend/app/api/routes.py`)
- `GET /api/health`, `POST /api/app/quit`
- `GET /api/devices/cameras`, `GET /api/cameras/{camera_id}/stream`
- `GET /api/config/cameras`, `PUT /api/config/cameras`, `GET /api/config/settings`, `PUT /api/config/settings`
- `GET /api/sessions`, `GET /api/sessions/{session_id}`, `DELETE /api/sessions/{session_id}`
- `POST /api/sessions/{session_id}/open-folder`, `POST /api/sessions/{session_id}/reprocess`
- `GET /api/sessions/{session_id}/reel`, `GET /api/sessions/{session_id}/poster`
- `GET|POST|DELETE /api/sessions/{session_id}/share`, `GET /api/sessions/{session_id}/qr`
- `GET /api/tunnel/status`, `POST /api/tunnel/restart`

### WebSocket (`/ws`, `backend/app/ws/handlers.py`)
- **Client → Server:** `state.get`, `ride.start`, `ride.end`, `session.notes`, `logs.subscribe`, `logs.unsubscribe`, `preview.open`, `preview.close`, `ping`
- **Server → Client:** `state`, `notice`, `preview.frame`, `camera.readiness`, `disk.status`, `log`, `processing.progress`, `reel.ready`, `share.created`, `tunnel.status`, `app.quit`, `error`, `pong`

### Public Share App (`127.0.0.1:8001`, `backend/app/public/app.py`)
- `GET /healthz`
- `GET /r/{token}`, `GET /r/{token}/video` (HTTP 206 range streaming), `GET /r/{token}/poster`, `GET /r/{token}/download`

---

## 8. Verified CI & Test Status (`tools/ci.py`)

All **6 / 6 CI checks** pass cleanly on `mj-bc-v1`:

| Check | Command | Result |
|---|---|---|
| Ruff Lint | `.venv\Scripts\python.exe -m ruff check .` | **PASSED** (0 errors; `bumper-car-moments-model-train` excluded in `pyproject.toml`) |
| Ruff Format | `.venv\Scripts\python.exe -m ruff format --check backend tests tools` | **PASSED** (91 files formatted) |
| Pytest Suite | `.venv\Scripts\python.exe -m pytest` | **PASSED** (**291 passed**, 0 failed) |
| TypeScript Codegen | `.venv\Scripts\python.exe tools/build_ts.py --check` | **PASSED** (`messages.generated.ts` up to date) |
| TypeScript Typecheck | `npm run typecheck` | **PASSED** (`tsc -p electron --noEmit`) |
| Electron Tests | `npm test` | **PASSED** (**9 passed**, 0 failed) |

---

## 9. Known Notes & Next Integration Points

1. **Camera Calibration Alignment:** `config/venue.yaml` currently maps `camera_1` to the `1280x720` `config/calibration/bc1.json` preset. For accurate metric floor feet and crash kinematics on real venue cameras (especially portrait `1080x1920`), calibrate on a frame from the live camera and import via `tools/import_floor_homography.py`.
2. **Physics-Confirmed Crash Weighting:** `ranking.py` now reads `crashes.json` (boosting matching candidates and synthesizing `confirmed_crash` clips), which depends on accurate camera calibration for best results.
3. **Production Hardware & Packaging:** Live USB/DirectShow multi-camera recording, CUDA/TensorRT inference, and PyInstaller/Electron `.exe` packaging (`tools/build_backend.py` / `npm run dist`) should be smoke-tested on the target venue PC.
