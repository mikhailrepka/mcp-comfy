# Changelog — comfy-mcp

All notable changes to the comfy-mcp MCP servers (generation / edit / upscale)
are documented here. The file is written in reverse chronological order.

## 2026-12-14 (extract_frame)

### Added

- **comfy-video: `extract_frame(path, [position first|last], [time seconds], [format png|jpg])`.**
  Saves a single frame of a finished video as an image in `~/comfy_images` (ffmpeg, instant,
  no AI). Default is the LAST frame (decoded via `-sseof -1` with `-update 1`, so the file
  ends up holding the true final frame); `time` takes an exact moment. The result is
  returned inline (`ImageContent` + «Image ready:») and can be fed to `generate_video` /
  `edit_image`. The chat-bot got the same tool (24 tools there now); its image-path pairing
  now ignores a trailing `(…)` note after the path. 184 server tests, 139 bot tests.
## 2026-12-14 (foreign check photo routing)

### Fixed

- **comfy-video `check_image` no longer answers «Video ready: …png» for photo jobs.** A
  photo/3D job of ANOTHER client (kind unknown, `kind=None` in the shared jobstore) that
  LM Studio routed to the video server fell through to the video branch — `None` is part
  of `_VIDEO_KINDS` (for active jobs that have no path yet). The foreign check now routes
  by the RESULT EXTENSION: a done `.png/.jpg/.webp` returns an inline image +
  «Image ready:», a done 3D model returns «3D preview:», a job with no path yet still
  reports video-style phased progress. 95 video-server tests (3 new).
## 2026-12-13 (tts stress)

### Fixed

- **`tts`: apostrophe stress marks are converted to `+`.** The Russian F5 model expects the
  stress mark as `+` right before the stressed vowel (`молок+о`); chat models tend to write
  apostrophes (`молок'о`, `мол'око`). Measured on a stress-sensitive word: `з+амок` and
  `зам+ок` come out clearly different (the mark really moves the stress), while `зам'ок`
  behaves like "no mark", and on a longer line apostrophes produced "Мелана" and "булк"
  instead of "Милана" and "булок" in a whisper transcript. `tts` now normalizes
  vowel+apostrophe+vowel and apostrophe+vowel (Russian text only) to the `+` form before
  synthesis; apostrophes that are not stress marks (don't, rock 'n' roll) are left alone.
  Tool description and README carry the rule. 92 tests.

## 2026-12-13 (audio)

### Changed

- **`generate_sfx`: rejects rumble, re-rolls and normalizes loudness.** Investigation of a
  user report ("kisses and giggles came out as wind"): the pipeline was fine, but Stable
  Audio Open turns long scene-like prompts into a near-silent sub-bass rumble (energy
  around 11 Hz, -60 dB) on 5 of 5 seeds, while a short concrete prompt
  (`giggling women, laughter`) gave a loud, audible result on 4 of 4 seeds. Now the tool
  measures the result (spectral centroid, level), re-generates with a new seed up to 3
  times if it is a rumble/near-silence, and normalizes loudness (loudnorm -18 LUFS) of
  the accepted take; if every attempt rumbles it returns the best take with a warning
  that asks for a shorter prompt. Tool description and the system prompt in the README
  carry the rule: short prompt, one sound per call, then `mix_audio` with start times.
- **System prompt (README EN/RU): "plan first" rule for video with sound** — write a
  timeline (time | visual | speech | sound) before rendering, speech first to learn
  durations, per-scene clips only where the scene changes, then one `mix_audio` with all
  start times and `add_audio`. Timestamps inside the video prompt are explicitly
  discouraged (the video model does not follow them). 90 tests.

## 2026-12-13 (video)

### Changed

- **Video workflows: sampler `dpmpp_sde` -> `euler`, high-noise LoRA strength 1.45 -> 1.0**
  (both phases of the I2V and FLF2V workflows; the low-noise LoRA stays at 1.2). Fixes
  strong brightness flicker in chain segments 2+ (videos longer than ~7.5 s). Measured
  as mean deviation of frame luma from its sliding median, same seed and start frame,
  720x1280 full 7.5 s segment: continuation 9.90 -> 1.27, first segment from a still
  image 0.26 -> 0.32 (unchanged), motion not reduced. `dpmpp_sde` injects fresh noise
  every step, which on a 2-step high-noise phase made the exposure oscillate; more
  steps (8) made it worse. Takes effect on the next render — the workflow files are
  read at every submission, no MCP restart needed.

## 2026-12-13

### Added

- **`list_attachments`** (`comfy-video`, 17 tools): the model could not find audio
  the user attached to the chat — `list_images` shows pictures only, and a live run
  ended in "I only see images". LM Studio stores attachments in
  `~/.lmstudio/user-files/<id> - <n>.<ext>` with the original name in a sidecar
  `.metadata.json`; the tool lists the newest audio/video ones with original name,
  path and duration.
- **`create_voice` `path` is now optional** — without it the newest audio/video
  attachment is used.
- Live: voice `mike_r` built from the user's new 23.8 s sample (auto fragment 7.7 s of
  continuous speech); two test lines rendered in 5.2 s / 6.0 s and transcribed back
  verbatim. 86 tests.

## 2026-12-12 (voices follow-up)

### Fixed

- **`tts(voice=...)` never matched names containing `-`** (e.g. `mike-r-1`): the lookup
  normalized only the query (`-` to `_`), not the saved names — "not found" while listing
  the same name as saved. Both sides are normalized now.
- **Sparse voice samples produced sparse, stretched speech.** F5-TTS copies the rhythm
  of the reference: a sample that is two-thirds pauses (2.8 s of speech in 8.7 s) gave
  17.8 s for a 12-word line with 10 s of silence up front. `tts` now tightens every
  local reference before sending it (edge silence removed, internal pauses capped at
  ~0.35 s; words untouched) and trims leading/trailing silence from the result. Same
  sample, same line: 6.5 s, transcribed back verbatim.
- **`tts(ref_audio=...)` without `ref_text`** used the PC's default transcript (written
  for a different voice). The sample is now transcribed locally with whisper and the
  auto text is reported back in the reply.

## 2026-12-12 (later)

### Added

- **Voice references in `~/comfy_voices`** (`comfy-video`, now 16 tools):
  - `list_voices` — saved voices (`{name}.wav` + `{name}.txt`, sample + transcript).
  - `create_voice(name, path, [start, end], [overwrite])` — builds a reference from
    any audio/video file: ffmpeg decode, automatic 5-12 s speech fragment (boundaries
    at speech edges via `silencedetect`, long internal pauses penalized), loudness
    normalization, the cut is then transcribed by whisper so the transcript matches
    the audio. Names are normalized to `[a-z0-9_]`.
  - `transcribe_audio(path, [language])` — whisper speech-to-text of audio/video,
    writes a timestamped `.txt` next to the source.
  - `extract_audio(path, [format], [quality])` — audio track out of a video.
  - `tts` gained `voice` (name from `list_voices`; supplies sample + transcript).
  - Local, no PC needed: requires `whisper-cli` + a model on the install box
    (`COMFY_VOICES_DIR`, `COMFY_WHISPER_CLI`, `COMFY_WHISPER_MODEL`).
  - Live-verified on real files: references created from an OGG-in-.wav, a wav and
    an mp4 (auto and manual range); `tts(voice=...)` output transcribed back
    verbatim; 79 tests.

## 2026-12-12

### Fixed

- **`comfy-video`: `tts` now actually speaks.** Root cause of the "wind noise":
  the Russian checkpoint on the PC (`tts_models/f5-ru`) was unusable — it produced
  babble for both Russian and English with either vocoder. Everything else was
  verified healthy by transcribing outputs with whisper (the official
  `F5TTS_v1_Base` reproduced English text word-for-word with the same reference
  samples). Replaced with the Russian fine-tune
  `Misha24-10/F5-TTS_RUSSIAN` (`F5TTS_v1_Base_v4_winter/model_212000`), verified
  through the production SSH path: Russian text transcribed back verbatim, with
  both the user's own sample and the new default voice.
- PC-side `audio_tools.py` (lives on the PC, not in the repo): the JSON mode read
  `ref_audio` while the server sends `ref_audio_b64` (the sample was silently
  dropped); the default reference pointed to a non-existent file. Both fixed;
  default reference is now the configured voice sample with its exact transcript.

### Changed

- **`tts`: `speed` default 1.0 -> 0.9.** The default voice speaks fast; at 1.0 the
  estimated duration is too short and the last words get cut off.

## 2026-12-11

### Changed

- **`comfy-video`: `tts` and `generate_music` rerouted from the HTTP audio
  service (PC:8199) to SSH + CLI.** The server now runs `audio_tools.py json
  --req` on the PC over SSH and fetches the wav with scp; no background audio
  process on the PC any more (the old service was unreliable — hung and died).
  Requires SSH key access to the PC. Settings: `COMFY_SSH_TARGET`,
  `COMFY_SSH_KEY`, `COMFY_TTS_DIR` (env or `local.env`). The "wind noise"
  instead of speech had two causes, both on the PC side: the default reference
  was a synthetic tone and the default reference text was mojibake — fixed
  there (real reference voice + UTF-8 text). Live-verified: TTS 12 s of speech
  in 18 s, music 15 s in 29 s.
- **`installer/comfy-mcp.sh`: audio check goes over SSH** instead of polling
  the removed `:8199/health`. `status`/`doctor` now verify the real path
  (SSH reachable, `audio_tools.py`, `ref_voice.wav`, model folders). No
  `restart-tts` command: there is no process to restart.

### Added

- **`comfy-video`: `convert_audio`** — local ffmpeg audio conversion
  (m4a/wav/aac/mp3/flac). `generate_music` accepts `continue_from` for coherent
  music longer than 30 s.

## 2026-12-09 (later)

### Added

- **`comfy-video`: optional `fps` parameter (16/32).** Wan generates 16 fps
  natively; `fps=32` injects a native `FrameInterpolate` (RIFE x2, model
  `rife_v4.26.safetensors` in `models/frame_interpolation` on the ComfyUI box)
  between VAEDecode and VHS — smooth 32 fps without new generative detail.
  Tool description and system prompts tell the model to use fps=32 when the
  user asks for 24-30 fps. Live-verified: 720x1280, 33 frames -> 65 frames
  @ 32 fps (~8 min). PC prerequisites: model file in
  `models/frame_interpolation` + a one-line patch of the core
  `nodes_frame_interpolation.py` (torch.load weights_only=False for .pth;
  safetensors go through the standard loader).

## 2026-12-09

### Added

- **Fifth server `comfy-video` — image-to-video via Wan 2.2 I2V.**
  `generate_video(prompt, image, resolution, aspect, [length], [seed])` animates a
  start frame into an mp4 in `~/comfy_images` (14B GGUF Q4_K_M, Lightning 4-step,
  two-phase High/Low-noise with a latent cache between phases, NAG, sage attention).
  `resolution` (480p/720p) x `aspect` (16:9/9:16/1:1) map to explicit sizes
  (9:16 720p = 720x1280); the tool description and system prompts instruct the model
  to ASK the user for any of them not mentioned in the request. `length` = frames at
  16 fps, default 81, cap 121 (VRAM guard). `check_image` reports sampler progress
  and the phase (1/2, 2/2); foreign job_ids work through the shared jobstore as on
  the other servers. Requires custom node packs on ComfyUI (ComfyUI-GGUF, rgthree,
  KJNodes, WAS, VideoHelperSuite) — the first non-core workflow in the repo; README
  tables updated. Installers/updaters register the new server. Live-validated
  end-to-end (17 frames 480p ≈ 98 s) plus 13 unit tests (`test_video.py`).

## 2026-12-01

### Fixed

- **`fast_simplification` added to the installers/updater.** The 3D preview
  decimation depends on it; on a fresh install it was silently missing and the
  previews fell back to a random face subsample (speckled renders).

### Changed

- **Result QC + visible progress (prompt-level).** The `check_image` descriptions on
  all four servers and the system-prompt blocks in README / README_RU now instruct a
  vision model to (a) write the progress percentage in one short line before each
  repeated poll, and (b) inspect the finished image — deformed faces, extra limbs,
  artifact-ruined details → regenerate with a new seed (max 2 retries), show the best
  result and mention remaining flaws. The 3D `check_image` description now also
  documents its 'still rendering' status. No server logic changed.

- **Re-sent attachment lifts to the top of `list_images`.** After the sha256
  dedup (`fad7715`) a re-sent image kept its old file, name and mtime, so the
  model looking for the 'newest' file in `list_images` picked a different one.
  The watcher now touches the existing file on a duplicate, making it the newest
  again. The price: such a file shows the time of its last arrival.

### Changed

- **README / README_RU synced with the code.** Four servers and their full tool
  lists (3D server and `remove_background` were absent), the real timing of the
  two-phase protocol (25 s inline wait, 30 s per `check_image`), sections on 3D
  generation and background removal, all four workflow files with a
  server-to-workflow table, the ComfyUI requirements row for the 3D workflow
  (requirements table corrected: ALL four workflows use ComfyUI core nodes only,
  verified against the PC's ComfyUI 0.46.2 — the edit and SeedVR2 rows used to
  list core nodes as custom), the
  current dependency list and `local.env` behaviour of the installer, and the
  per-server wait settings.

## 2026-11-29

### Added

- **Watcher sha256-deduplication** (edit server): attachments re-arriving under new
  names are no longer copied when identical content is already in the inbox
  (previously the watcher deduplicated by NAME only — one image accumulated 518
  copies in `~/comfy_edit_inbox`, 3.57 GB of 3.68 GB was duplicates). The content
  hash index lives in the inbox itself (`~/.comfy_edit_inbox/.sha_index.json`) so
  every server instance (root/src, LM Studio/ZCode) shares one dedup domain;
  it is built lazily on first run and refreshed incrementally for files that
  arrive via other paths (daemon downloads, save_images, conversions).
## 2026-11-26

### Changed

- **Job registry records carry a description**: servers write `prompt` (the prompt
  text; for upscale/3D — the source file name) and 3D jobs `kind: "3d"` at submit
  time. `jobstore.put` preserves these two fields across later status-only writes,
  so finished jobs keep their description. `jobstore.all_jobs()` exposes the
  registry for clients that list jobs (e.g. showing jobs started by another
  client). Records written before this change have no `prompt` — harmless.

## 2026-11-24

### Added

- **`list_results` and `convert_image` gain `inline` — DEFAULT TRUE** (2026-11-26
  flipped from false): newest/converted images (capped at 4) are attached to the
  answer as ImageContent — LM Studio shows them under the tool call, the chat-bot
  delivers them to chat via its existing pipeline ("Image ready:" lines that its
  pairing regex understands). Pass inline=false only for intermediate conversions.
  Reason: the model kept forgetting to pass inline=true, so results rendered as
  "External image" links in LM Studio.
- **`convert_image` gains `inline`** (same semantics): converted files (up to 4)
  attached as ImageContent; "Image ready:" lines are kept CLEAN (no size suffix on
  the same line) so the chat-bot pairing extracts the exact path.
- **`repair_3d`** tool (comfy-image-3d): fix NOT-watertight meshes for 3D printing via
  voxel remeshing (mesh -> filled voxel grid -> marching cubes, scikit-image) —
  GUARANTEED watertight output, original scale/position preserved; `resolution`
  (default 256 voxels on the longest axis) trades detail vs face count. Reports
  faces/watertight/volume before and after. `scikit-image` added to the venv deps.
- **`threshold`** parameter for `generate_3d` (iso-surface threshold, default 0.6):
  lower values (e.g. 0.5) often close the surface shell at the source, reducing the
  need for repair.

### Fixed

- **check_image on a foreign server is now equivalent to the native one**: all four
  servers' foreign checks poll the shared jobstore for up to `wait` seconds
  (new jobstore.poll — replaces a single 5 s sleep), keep progress notes, and use
  neutral wording (no more "started by another comfy-mcp server", which misled the
  model). Reason: the MCP client routes check_image to the LAST registered server,
  so the foreign path is the hot path, not the exception.
- **gen + upscale servers: readable /prompt 400 errors** (`_prompt_error_text`,
  same as edit/3D) — clients now see e.g. "node 475: Invalid image file: ..."
  instead of a bare "HTTP Error 400".
- **3D server: same LM-Studio-safe inline waits** (FAST_WAIT 25 s, check_image 30 s
  per call) — generate_3d previously held the call up to 120 s and timed out at the
  LM Studio client (-32001) without returning the job_id.
- **gen server: inline waits are now LM-Studio-safe** (`COMFY_FAST_WAIT` default 25 s,
  `COMFY_CHECK_WAIT` default 30 s per check_image call; env or local.env). Previously
  generate_image held the tool call up to 90 s and check_image up to 600 s — longer
  than the LM Studio MCP client timeout (~60 s), so the client killed the call with
  -32001 BEFORE the job_id reached the model; the model then saw an empty queue and
  resubmitted duplicates. Batch renders (n=3, 1024px) pushed past the window; single
  turbo renders used to fit. The background job deadline (600 s) is unchanged.

### Added

- **3D generation** (`comfy-image-3d` server, new): `generate_3d` — Hunyuan3D v2
  multiview turbo, image-to-3D (NO text prompt; front view = description, one object
  on plain light background). Views: front required, back/left/right optional (the
  graph is built dynamically per provided views, unused nodes are cut). GLB lands in
  `~/comfy_models`; `convert_3d` converts GLB→STL/OBJ/PLY locally via trimesh (no
  network), reporting face count and watertightness. Registered as `comfy-image-3d`
  in the installers; `trimesh` added to the venv dependency set; updater kill pattern
  covers the new process. Live-verified end-to-end (GLB 2.1 MB, 144k faces, STL+OBJ).
- **`remove_background`** tool (edit server): isolate the main object via the qwen
  edit pipeline with FIXED prompts (no LLM enhancer). Modes: `white` (object on pure
  white) and `transparent` (isolated object; NOTE: qwen VAE is RGB — no real alpha).
  Generative: the object may be re-rendered slightly; for pixel-exact preservation a
  dedicated alpha tool would be needed.

## 2026-11-23

### Added

- **`convert_image` becomes decision-free** (edit server): skip logic — a file already
  in the target format and within max_width/max_height limits is returned as
  `unchanged` WITHOUT re-encoding (repeat JPG→JPG re-encoding loses quality);
  oversized/same-format-too-big files are converted in place. Every result line
  reports `WxH format KB`. `list_images` and `list_results` lines now also carry
  `(WxH ext KB)`. The system-prompt rule is now UNCONDITIONAL ("always run
  convert_image before edit_image") — the model no longer has to reason about file
  sizes it cannot see (observed wasting a whole reasoning block on this).
- **Updater** (`installer/update.sh` / `update.ps1`): safe update of a git clone
  to `origin/main` — `--check` mode (commits + changelog, changes nothing),
  `--yes` for unattended runs, one-time migration of a baked PC_URL into
  `local.env`, venv dependency sync, killing stale LM Studio MCP processes
  (they respawn on the next MCP session), ComfyUI health check. Releases are
  tagged (`v1.0`, …).
- **`comfy_status` reports the install version** (`Install: <commit>`, read
  from the untracked `VERSION` file written by installer/updater) — useful to
  see which machine runs what.
- **`n` variants in one generation** for `generate_image` (batch_size on the latent
  node, 1–4): one `job_id`, `check_image` returns ALL images of the batch, and the
  result text lists every path (`Image generated: ...` per line). The chat-bot daemon
  now pairs image #i with path #i from the result text — the previous code took the
  FIRST path for every image, which would have sent identical copies for batches.
- **`comfy_status`** tool (comfy_mcp_server): check the ComfyUI PC before
  submitting work — reachability, GPU/VRAM, RAM and the render queue. Returns a
  human-readable diagnosis instead of a cryptic "No route to host" when the PC
  is asleep or busy.
- **`cancel_job`** tool (comfy_mcp_server): cancel a queued render
  (`DELETE /queue`) or the running one (`POST /interrupt`) by `job_id`, with
  queue-state lookup so a foreign running job is never interrupted by mistake.
  Finished jobs are reported, not cancelled.
- **`list_results`** tool (comfy_mcp_server): list recent images in
  `~/comfy_images` (newest first, `limit` 1–50) — results of generations,
  edits and upscales, so a model can find "yesterday's picture" without a path.
- **`seed`** parameter for `generate_image` and `edit_image`: fix the seed to
  reproduce or iterate on a previous result. The used seed is returned in the
  result text on a separate line (`Seed: N`) so downstream path-extraction
  regexes keep working.
- Persistent unit tests: `test_edit_submit.py` (edit workflow graph shaping,
  400-body parsing, seed), `test_tools.py` (comfy_status, cancel_job,
  list_results, seed). Run with `.venv/bin/python <test>.py`; network is mocked.

### Fixed

- **`edit_image` HTTP 400 without `reference_image`**: the workflow's reference
  `LoadImage` node kept its template default filename; ComfyUI validates ALL
  nodes including inactive branches, so a missing file in the PC input dir
  failed the whole prompt. The reference node is now cut from the graph
  together with every `images.*` reference when no reference is passed
  (single-image mode; also removes a hidden phantom second reference that
  silently conditioned previous edits).
- `/prompt` HTTP 400 body is parsed (`error` + `node_errors`) into a readable
  error message (`node 475: Custom validation failed ... — Invalid image file:
  ...`) instead of a bare "HTTP Error 400".

### Changed

- **ComfyUI address moved out of the server files**: `PC` is resolved at startup
  (env `COMFY_PC_URL` → `local.env` next to the server → built-in default
  `http://192.168.1.218:8188`). The installer no longer rewrites tracked files —
  it writes `local.env` and `VERSION`; a `git pull` in an installation is now
  always conflict-free. Existing installs keep working unchanged without
  `local.env` (they used the same default address).

## 2026-11-22

- `convert_image`: WEBP support and optional downscaling (`max_width` /
  `max_height`, aspect preserved, never upscales) — shrink big phone photos
  before `edit_image`.
- Inbox watcher: atomic seen-claim via file lock — multiple MCP instances no
  longer duplicate chat attachments from `~/.lmstudio/user-files`.

## 2026-11-21

- Initial release: two-phase `generate_image` / `edit_image` / `upscale_image`
  + `check_image` protocol (inline result or `job_id` to poll), shared jobstore
  (`~/.comfy_mcp_jobs.json`) so `check_image` works across server instances and
  restarts, `list_images` / `convert_image` / `save_images` helpers,
  `~/comfy_edit_inbox` watcher for chat attachments, installer
  (macOS/Linux/Windows, parameterized PC URL).
