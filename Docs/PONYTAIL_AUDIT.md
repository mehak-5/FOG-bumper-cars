# Ponytail Audit: FOG-bumper-cars

Date: 2026-12-03. Report only. No code was changed.

**What this repo does:** A Windows desktop app for a bumper car arena. It records each ride from webcams or RTSP streams, runs a background job (YOLO detection, then moment finding, ranking, and an ffmpeg highlight reel), and shares the reel through a public link over a Cloudflare or ngrok tunnel. The operator uses a local web page on port 8000. Customers use a locked-down page on port 8001.

**Load assumed:** One operator PC, one ride at a time, a few dozen reels per day, and customers opening links from their phones. The public port is the only part exposed to strangers.

---

## Must fix

### 1. A deleted ride is still public
(`backend/app/api/routes.py:delete_session`, `backend/app/services/share.py`)
- **What this is:** Sharing copies or hard-links the reel into `storage/public/<id>/`. A token in `share_index.json` points at it. Deleting a ride removes only `storage/sessions/ride_<id>/`.
- **Problem:** The operator deletes a ride, for example because a customer asked. The delete route never revokes the share. The public copy and the token stay valid until the token expires (72 hours). Nothing ever removes expired entries or files, so they stay on disk forever.
- **Fix:** In `delete_session`, call `ctx.share.revoke_share(session_id)` before `delete_session(...)`. Revoke has to run first because it needs `session.json`. Also delete expired entries and their `storage/public/<id>` folders at startup, next to `clean_tmp_files`.
- **If we skip it:** Customers' videos stay viewable after the operator deleted them. Disk fills up slowly.

### 2. Missing weights make rides "succeed" with an empty reel
(`backend/app/processing/extraction.py:extract_session_detections`)
- **What this is:** The extraction step looks for the model at the relative path `backend/models/best.pt`.
- **Problem:** A relative path depends on the folder the app was started from. The packaged app or the Electron shell may start from another folder. If the file is not found, the code logs a warning and switches to `DummyDetector`, which returns no boxes. The job then finishes "done" with no moments and a fallback reel of evenly spaced clips. Nobody is told.
- **Fix:** Build the path from the app root (`resolve_app_root` already exists), and read it from `venue.yaml`. If the file is missing, raise an error so the job is marked failed. Keep `DummyDetector` for tests only, through `set_detector_factory`.
- **If we skip it:** A bad install produces plausible-looking but meaningless reels, and nobody notices.

### 3. Untracked boxes are merged into one fake car
(`extraction.py:YOLODetector.track_frame`, `segmentation.py:L103-106`)
- **What this is:** When ByteTrack gives no ID for a box, extraction stores `track_id = -1`.
- **Problem:** Segmentation does `groupby("track_id")` and `nunique()`. Every untracked box in a 1-second window lands in the single group `-1`. That group's "speed" is the jump between different cars, so it looks like a huge speed spike or collision. The object count also counts all of them as one car.
- **Fix:** In `track_frame`, either drop boxes with no ID, or give each one a unique negative ID per frame. Dropping is the smallest change. Add one test with two boxes at `-1` in the same frame.
- **If we skip it:** False collision peaks and wrong crowd counts, most often in the crashes you care about, when cars overlap and tracking drops.

---

## Should fix

### 4. A crashed worker is never reported
(`backend/app/processing/service.py:_process_session`)
- **What this is:** The worker runs in a separate process. The service reads its messages from a queue.
- **Problem:** If the worker dies without sending a message (CUDA out of memory, a native crash, or someone killing it), the loop sees "process dead and queue empty" and just ends. No `PROCESSING_FAILED` event is sent. `session.json` stays at "extracting". On the next start, `reset_stuck_jobs` sets it back to "pending", `scan_pending` queues it again, and it crashes again. This repeats on every launch. The broad `except Exception: break` in the same loop also hides queue errors.
- **Fix:** Track whether a `done` or `failed` message arrived. If not, after `proc.join`, publish a failure with `proc.exitcode` and write `status: failed` to `session.json`. Delete the broad `except`.
- **If we skip it:** The UI shows a ride stuck "processing" with no reason, and it retries a bad ride forever.

### 5. The QR code can point at an address the customer cannot reach
(`backend/app/api/routes.py:get_session_qr`)
- **What this is:** The QR is built from the tunnel URL plus the share path.
- **Problem:** If the tunnel is down, the code falls back to `http://127.0.0.1:8001/...`. That works only on the operator PC. A customer scanning it gets a dead page.
- **Fix:** If there is no tunnel URL, return `503 "Tunnel is not up"`. Let the operator UI show it.
- **If we skip it:** Customers scan a useless QR code and the operator doesn't know why.

### 6. The public rate limiter can be bypassed and grows without limit
(`backend/app/public/app.py:RateLimitMiddleware`)
- **What this is:** A limit of 60 requests per minute per client IP.
- **Problem:** The IP comes from `CF-Connecting-IP` or `X-Forwarded-For`, headers a caller can set freely (ngrok does not strip them). Sending a new fake value on each request avoids the limit. Each fake value adds a dict key that is never removed, so memory grows. Guessing a token is still not realistic (192 random bits), so this is a resource problem, not a data leak.
- **Fix:** Use only `request.client.host`. Behind a tunnel everyone shares one address, so the limit becomes a global cap. That is acceptable for this load. Or trust the Cloudflare header only when the provider is Cloudflare. Also delete keys whose list is empty after pruning.
- **If we skip it:** Anyone who finds the public URL can use up memory or hammer the video endpoint.

### 7. Several public requests re-read the whole index and block the event loop
(`share.py:resolve_token`, `app.py` handlers)
- **What this is:** Every `/r/<token>`, `/video`, `/poster` and `/download` call reads and parses all of `share_index.json` with plain file reads inside `async def` handlers. `create_share` can also copy a whole reel with `shutil.copy2` when hard-linking fails, on the same loop.
- **Problem:** The index only grows (see 1). A page view makes 3 to 4 reads. While a reel is being copied, the loop that serves the operator WebSocket stalls. I did not confirm whether both apps share one loop.
- **Fix:** Cache the parsed index by file `mtime`. Wrap `create_share` in `asyncio.to_thread` where it is called from async code.
- **If we skip it:** Fine for today's load. It gets slower as the index grows.

### 8. A corrupt share index silently kills every link
(`share.py:_read_index`)
- **What this is:** `except Exception: return {}`.
- **Problem:** If `share_index.json` is unreadable, every live link returns 404. The next `create_share` then writes an index that contains only the new token, which loses all other entries, including revoke flags.
- **Fix:** Catch only `OSError` and `ValueError`, log it at error level, and rename the bad file to `.corrupt` before starting a new one.
- **If we skip it:** One bad write means all customers' links break, with no message in the logs.

### 9. Saving settings in the UI deletes the comments in `venue.yaml`
(`api/routes.py:save_config_doc`)
- **What this is:** The config is loaded with `yaml.safe_load` and written back with `yaml.safe_dump`.
- **Problem:** The shipped file has helpful comments (for example the Windows `ffmpeg_path` quoting rule and the commented-out RTSP camera). The first save from the UI removes all of them.
- **Fix:** Fine to leave if the file is meant to be machine-managed. If not, use `ruamel.yaml`. This adds a dependency, so only do it if you want the comments kept.
- **If we skip it:** Operators lose the in-file instructions after their first edit.

### 10. No test for the cleanup and failure paths
- **What this is:** There are good tests for the share app, the queue and the worker, but nothing covers findings 1, 3 and 4.
- **Fix:** Add three small tests. (a) Create a share, delete the session, and expect `resolve_token` to return `None`. (b) Run two boxes with `track_id=-1` through segmentation and check they are not merged. (c) Use `spawn_fn` with a process that exits without a message, and expect `PROCESSING_FAILED`.
- **If we skip it:** These bugs can come back without any test failing.

---

## Nice to have (lean)

### 11. Duplicate session reader
`services/startup.py:_read_session` repeats `session_store.read_session`, with the same logic and a different argument (`session.json` path instead of folder). Reuse the shared function. **About -8 lines.**

### 12. The worker repeats its "write failed status and send message" block three times
`processing/worker.py` has three near-identical failure blocks, plus the status-update block repeated in the success path. One helper, `_fail(sdir, session_id, stage, err, stderr, queue)`, replaces them. **About -35 lines.**

### 13. Four copies of the "share service unavailable" check
`api/routes.py` repeats `if ctx.share is None: raise HTTPException(500, ...)` in four routes. Build the share routes only when `ctx.share` exists, or use one small dependency function. **About -10 lines.**

### 14. Redundant confidence check
`YOLODetector.track_frame` filters `if conf < self.conf` right after passing `conf=self.conf` to the model. The model already did this. **-2 lines.**

---

## Verdict

Healthy base: atomic writes, session ID validation, an origin guard, hashed tokens and an isolated public app are all done well. Fix **1** (deleted rides stay public) first, then **2** and **3** before you merge the model pipeline, because they decide whether the reels are meaningful at all.

**Lean:** about -55 lines, 0 dependencies.

## Not checked

- Not read: `main.py`, `config.py`, `recorder/*` (camera, preview, manager), `reel/builder.py`, `ranking.py`, most of `segmentation.py` (only the grouping lines), `services/tunnel.py`, `triggers/*`, `ui/*`, `electron/*`, `tools/*`, and the CI workflow.
- Not run: the app, the tests, ffmpeg and the model. Findings come from reading the code only.
- Not verified: whether `storage/sessions/*.mp4` is tracked in git, and whether the two web apps share one event loop.
- The earlier cross-repo merge report (source repo `bumper-car-moments-model-train` into this one) is not in this file.
