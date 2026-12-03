# Cross-Repository Audit: Merge Manifest

Date: 2026-12-03. Read-only audit. No file was modified, moved, copied or deleted in either repository.

- **Source (Processing / Training):** `D:\FOG Tech\Projects\bumper-car-moments-model-train\`
- **Destination (E2E):** `D:\FOG Tech\Projects\FOG-bumper-cars\`
- **Target:** Windows, Python 3.11+, RTX 3050 (6 GB VRAM), TensorRT FP16 / ONNX Runtime.

The audit is from reading files and imports. I did not run any pipeline code or tests.

Repo state when audited: the E2E repo is clean. The source repo has uncommitted changes that existed before the audit: `.gitignore` modified, and untracked `assets/`, `data/img/`, `scripts/calibrate_homography_aruco.py`, `scripts/generate_aruco_markers.py`.

---

## 1. Key findings (these change the merge plan)

1. **The source pipeline is not the tuned pipeline.** The path `run_pipeline.py` → `PipelineManager` → `BumperCarTracker.update()` does the following:
   - It defaults to the stock COCO `models/yolo26n.pt` and keeps only COCO classes `[2,3,5,7,8]`. The custom model has one class, `0: car_0`, so this filter would drop every detection.
   - It passes `quantize="fp16"` to `model.track()` and `model.predict()`. I did not check that the installed Ultralytics accepts this argument.
   - It calls `tracker="bytetrack.yaml"` (the stock Ultralytics file). `configs/bytetrack_bumper.yaml` is never loaded.
   - It never uses `WorldSpaceRelinker` or `SavitzkyGolayKinematics`. A repo-wide grep finds them only in `src/kinematics/__init__.py`. Only the inline `savgol_filter` in `crash_engine.py` runs.
   - It skips frames where `results[0].boxes.id` is `None`. There is no null-ID recovery.
   - `PipelineManager` asks for `ring_car_homography.npy` and `ring_car_floor_mask.json`. Only `bc1_calibration.json` and `bc2_calibration.json` exist. `SpatialMapper` silently falls back to `bc1_calibration.json`.
2. **The E2E model files are already identical to the source's `yolo26s_v1`.** SHA-256 matches for `best.onnx`, `best_fp16_640.engine` and `best.pt`. A newer `yolo26s_v2` (`best_v2.pt`, `best_nms_free.onnx`, `best_raw.onnx`, trained 2026-11-24) exists only in the source. I did not check its validation numbers.
3. **The E2E detector uses different settings from the source.** E2E `YOLODetector`: `conf=0.35`, stock `bytetrack.yaml`, no `iou`, no `imgsz`, `.pt` only. Source: `conf=0.15`, `iou=0.75`, `imgsz=640`, tuned tracker YAML.
4. **E2E has no geometry code.** There is no homography, calibration or floor-polygon code under `backend/app`. Its segmentation works on pixel-space columns of `detections.parquet`.
5. **The `.engine` file is machine-specific.** Built with TensorRT 10.16.1.11 on an RTX 3050 Laptop GPU (torch 2.7.1+cu126, imgsz 640, batch 1, ultralytics 8.4.211). It will not load on a different GPU or TensorRT version. Keep the `.onnx` as a fallback.
6. **The sample calibration looks synthetic.** `bc1_calibration.json` has `resolution 1280x720`, a round camera matrix (`950, 640, 360`), distortion `[-0.12, 0.03, 0.001, -0.001, 0.0]` and `reprojection_rmse_ft: 0.0`. Re-calibrate on the real cameras before trusting any feet or speed value.

---

## 2. Active inference pipeline (source repo)

Entry point: `run_pipeline.py --video <file> --venue ring_car|body_car [--headless] [--generate-reel]`

Import graph of the runtime path:

```
run_pipeline.py
└── src/pipeline/pipeline_manager.py
    ├── src/ingestion/stream_loader.py        (imported, not used by process_video)
    ├── src/tracking/tracker.py               (BumperCarTracker, Tracklet, TrackPoint)
    │   ├── src/detection/detector.py         (Detection dataclass only)
    │   ├── src/utils/logger.py
    │   └── src/utils/cuda_verifier.py
    ├── src/spatial/mapper.py                 (SpatialMapper)
    ├── src/kinematics/crash_engine.py        (CrashStateMachine, CrashEvent)
    │   └── imports mapper.py, tracker.py     (circular risk if ported as is)
    ├── src/scoring/event_scorer.py           (EventScorer)
    └── src/utils/*
```

Runtime constants:

| Item | Value | Where |
|---|---|---|
| Confidence | 0.15 | `pipeline_config.yaml` `detection.conf_threshold` |
| NMS IoU | 0.75 | `detection.iou_threshold` |
| Image size | 640 | `hardware.imgsz` |
| Tracker (config) | `track_thresh 0.50`, `track_buffer 60`, `match_thresh 0.80` | `detection.tracker` (used) |
| Tracker (YAML) | `track_buffer 120`, `match_thresh 0.70`, `new_track_thresh 0.55` | `configs/bytetrack_bumper.yaml` (not loaded) |
| Savitzky-Golay | window 9, polyorder 2 | `kinematics.smoothing` |
| Crash conditions | contact ≥ 2 frames; closing speed ≥ 1.5 ft/s; speed change ≥ 40% or direction change ≥ 30° within 0.50 s | `kinematics.crash_criteria` |
| Refractory | 2.0 s default in `CrashStateMachine`, 1.0 s passed by `PipelineManager` | disagreement, pick one |
| Venue radii | ring_car 2.75 ft, body_car 3.25 ft, slack 0.50 ft | `venues` |

Geometry (`SpatialMapper`): lens undistortion with `cv2.undistortPoints`, RANSAC homography, `cv2.perspectiveTransform`, and a shapely floor polygon. It loads `data/calibration/{venue}_calibration.json`, which contains the homography, the inverse, K, distortion coefficients, UV and feet polygons and reference points.

---

## 3. Merge Manifest Table

Status values: **MUST MERGE** (missing in E2E), **NEEDS UPDATE** (exists in both, differs), **SKIP** (training / experiment only), **BLOCKER** (broken, unused or incomplete).

| Source File | Target Path in E2E | Status | Reason / Notes |
|---|---|---|---|
| `src/spatial/mapper.py` | `backend/app/processing/geometry/mapper.py` | MUST MERGE | Undistortion, homography, floor polygon, pixel to feet. Hardcodes `data/calibration/{venue}_calibration.json`, a `bc1_calibration.json` fallback, and the `VENUE_SPECS` constants. Parameterize them. Needs `shapely`. |
| `data/calibration/bc1_calibration.json`, `bc2_calibration.json` | `config/calibration/bc1.json`, `bc2.json` | MUST MERGE (caveat) | See finding 6. bc1 looks like placeholder data. I did not inspect the full bc2 values beyond file size. Re-calibrate on real cameras. |
| `src/kinematics/crash_engine.py` | `backend/app/processing/crash/crash_engine.py` | MUST MERGE | The 3-condition crash state machine with inline `savgol_filter`. Imports `Tracklet` and `TrackPoint` from the tracker module, which creates a circular import. Move those types to a standalone `types.py`. Contains driver-crop and reaction code (`extract_driver_crop`, `analyze_driver_window`) the prototype does not need. |
| `src/kinematics/track_relinker.py` | `backend/app/processing/crash/track_relinker.py` | BLOCKER | `WorldSpaceRelinker`: ID-switch recovery (gap ≤ 0.5 s) and collision merge/split. No caller in the source runtime. Wire and test it before merging, or leave it out. |
| `src/kinematics/trajectory_smoother.py` | none | SKIP / BLOCKER | `SavitzkyGolayKinematics` is unused. `crash_engine.py` has its own inline filter. |
| `src/tracking/tracker.py` | `backend/app/processing/tracking/tracker.py` (trimmed) | NEEDS UPDATE | Keep `Tracklet`, `TrackPoint`, EMA smoothing and dead-reckoning. Remove the COCO class map and the `yolo26n` default. Fix or remove `quantize`. Load the tuned ByteTrack YAML. Handle null track IDs. |
| `src/detection/detector.py` | `backend/app/processing/extraction.py` (`YOLODetector`) | NEEDS UPDATE | E2E differs: conf 0.35 vs 0.15, no `iou` (0.75), no `imgsz` (640), `.pt` only. Add engine/onnx loading. Keep the `-1` ID for null track IDs, but see the E2E note below. |
| `configs/bytetrack_bumper.yaml` | `backend/config/bytetrack_bumper.yaml` | MUST MERGE (not wired anywhere yet) | `track_high_thresh 0.45`, `track_low_thresh 0.10`, `new_track_thresh 0.55`, `track_buffer 120`, `match_thresh 0.70`. First decide that it is the intended tuning, because the source pipeline never loads it. |
| `configs/pipeline_config.yaml` (`detection`, `kinematics`, `venues`) | merge into `config/venue.yaml` | NEEDS UPDATE | Copy thresholds and venue radii. Drop `hardware`, `ingestion`, `preview`. Remove `data/raw_videos/bc*.mp4` sources. `yolo26n.pt` and `.npy` paths are stale. |
| `src/scoring/event_scorer.py` | none for now | SKIP (optional) | E2E has its own `ranking.py` and `segmentation.py`. Port only to replace them. Its inputs are `CrashEvent` and `Tracklet`. |
| `src/utils/logger.py` | none | SKIP | E2E has `backend/app/core/logger.py`. Use `logging.getLogger`. |
| `src/utils/cuda_verifier.py` | none (inline `get_optimal_device`) | SKIP | A small helper is enough. |
| `src/ingestion/stream_loader.py` | none | SKIP | E2E records and reads files itself. |
| `src/rendering/*`, `PipelineManager.generate_vertical_highlight_reel` | none | SKIP | E2E has `backend/app/reel/builder.py` (ffmpeg). |
| `src/pipeline/pipeline_manager.py`, `run_pipeline.py` | none | SKIP | E2E has its own stage registry in `processing/pipeline.py`. Take only the wiring idea. |
| `src/spatial/calibration_tool.py`, `bev_visualizer.py`, `scripts/calibrate_homography.py`, `calibrate_homography_aruco.py`, `generate_aruco_markers.py`, `assets/aruco_markers/` | `tools/` (optional) | SKIP for runtime | Calibration tooling. Port only if a venue needs on-site recalibration. |
| `src/detection/grounding_dino_detector.py`, `src/dataset/*`, `scripts/count_unique_frames.py`, `extract_cvat_frames.py`, `test_custom_model.py`, `test_homography_bev.py`, `detect_bumper_cars.py` | none | SKIP | Training and annotation tooling. |
| `scripts/export_tensorrt.py` | none (optional) | SKIP | Needed only to rebuild the engine on a new GPU. |
| `scripts/setup_cuda_env.ps1` | none | SKIP | Dev machine setup. |
| `models/yolo26s_v1/best.onnx`, `best_fp16_640.engine`, `yolo26s_v1.pt` | `backend/models/best.*` | ALREADY SYNCED | SHA-256 identical to E2E. |
| `models/yolo26s_v1/best_fp16_640.engine.json` | `backend/models/best_fp16_640.engine.json` | MUST MERGE (small) | Records TensorRT version, GPU and imgsz. Useful for diagnosing engine load failures. |
| `models/yolo26s_v2/best_v2.pt`, `best_nms_free.onnx`, `best_raw.onnx` | `backend/models/` | OPTIONAL | Newer model. Validate against v1 before swapping. |
| `models/yolo11n.pt`, `yolo26n.pt`, `yolo26s.pt`, `raw_models/*`, top-level `best_v2.pt`, `yolo26s_v1.pt` | none | SKIP | Stock weights and intermediate checkpoints. |
| `data/raw_videos/*`, `datasets/*`, `data/cvat_frames`, `data/model_tests`, `data/cache/*`, `scripts/training_scripts/*.ipynb`, `tests/*`, `results.csv`, `per_image_errors.csv`, `training_manifest.json` | none | SKIP | Datasets, annotations, notebooks, evaluation output, caches and tests. |
| `.agents/`, `ai-learning-companion-v1/`, `*.zip`, `uv.lock` | none | SKIP | Not runtime. |

**E2E note for the null-ID rule:** E2E `YOLODetector` stores `track_id = -1` for boxes without an ID. `backend/app/processing/segmentation.py` does `groupby("track_id")` and `nunique()` (lines 103 and 106). All untracked boxes in a window form one group, so their speed jumps between different cars. Drop null-ID boxes, or give each a unique ID, when you port.

---

## 4. Dependency Diff

E2E `pyproject.toml` already has: `ultralytics`, `numpy`, `pandas`, `pyarrow`, `pyyaml`, `pydantic`, `opencv-python-headless`, `pillow`.

**Add to E2E:**

| Package | Why |
|---|---|
| `scipy>=1.11` | `savgol_filter` in `crash_engine.py` |
| `shapely>=2.0` | floor polygon in `mapper.py` |
| `onnxruntime-gpu>=1.18` (optional) | only if you run the `.onnx` directly. Ultralytics can also load `.onnx`. |
| `tensorrt` + CUDA `torch` (optional GPU extra) | to load `.engine`. The E2E `uv.lock` resolves a macOS torch wheel, so check that the Windows CUDA wheel resolves. |

**Exclude (training or unneeded):** `torchvision`, `onnx`, `psutil`, `tqdm`, `pytest` (already in E2E dev), the `uv` `pytorch-cu124` index pin, and everything in the training notebooks.

**Packaging:** `bumper-backend.spec` has no entries for `scipy`, `shapely`, `torch` or `ultralytics`. Rebuild with PyInstaller after adding them and test.

**Python version:** the source `pyproject.toml` says `>=3.11,<3.13`. E2E says `>=3.11`. Keep E2E on 3.11 or 3.12 until the CUDA wheels are confirmed on 3.13.

### Hardcoded values to parameterize

- `data/calibration/{venue}_calibration.json` and the `bc1_calibration.json` fallback (`mapper.py`).
- `models/yolo26n.pt` defaults (`tracker.py`, `detector.py`, `pipeline_manager.py`).
- `backend/models/best.pt` as a relative path (`extraction.py`). It depends on the working directory. See `Docs/PONYTAIL_AUDIT.md`, finding 2.
- `VENUE_SPECS` (car radius, ground offset, arena size) and the `ring_car` / `body_car` names. E2E identifies cameras as `camera_1`, `camera_2`, so add a camera-to-calibration map in `venue.yaml`.
- `imgsz=640`, the fp16 flag and the TensorRT `.engine` path.
- The refractory period (1.0 s in the manager, 2.0 s default in the class).
- No Windows absolute paths were found in `src/`, `configs/` or `run_pipeline.py`.

---

## 5. Step-by-Step Merge Order

1. **Dependencies.** Add `scipy` and `shapely` (and optionally `onnxruntime-gpu`) to `pyproject.toml`. Run `uv sync`. Confirm the existing E2E tests still pass.
2. **Shared types.** Create `types.py` containing `Tracklet` and `TrackPoint` with no `src.*` imports. This breaks the `crash_engine` ↔ `tracker` cycle.
3. **Geometry.** Port `mapper.py` with parameterized paths, plus the calibration JSONs. Port `tests/test_spatial.py` and `test_sprint3_spatial.py`. Check that the reference points project correctly.
4. **Detector.** Update `YOLODetector` in `extraction.py`: `conf 0.15`, `iou 0.75`, `imgsz 640`, engine/onnx loading, and the tuned ByteTrack YAML (check it is passed as a file path). Fix the null-ID handling in the same change.
5. **Data contract.** Add the geometry columns (`world_x_ft`, `world_y_ft`, `in_floor`) to `DETECTIONS_COLUMNS` and `make_empty_detections_df`. Check the readers (`segmentation.py`, `ranking.py`, tests) tolerate new columns.
6. **Crash logic.** Port `crash_engine.py` and wire it as a new stage or an extension of `segmenting`. Decide the refractory value first. Port `tests/test_kinematics.py` and `test_sprint4_kinematics.py`.
7. **Relinker.** Decide whether to wire and test `track_relinker.py`, or leave it out.
8. **Models.** Decide v1 or v2. Rebuild the `.engine` on the deployment GPU with `scripts/export_tensorrt.py` if the GPU or TensorRT version differs.
9. **Packaging.** Update `bumper-backend.spec`, rebuild, and run a short real video through the packaged app.

---

## 6. Verification

- Final `git status` in both repositories matched the state before the audit. The source repo showed only its pre-existing changes. The E2E repo was clean.
- Not checked: the `tests/` results in the source, whether `quantize="fp16"` is accepted by the installed Ultralytics, the v2 validation metrics, the full contents of `bc2_calibration.json`, and the `.engine` loading on another machine.
