# comfy-mcp — MCP tools for image generation and editing via ComfyUI

Five MCP servers for LM Studio (and any other MCP client) that work with a
(local or remote) ComfyUI instance. The ComfyUI address is an
**installation variable**:
`./installer/install.sh http://<ComfyUI-host>:8188` (macOS/Linux) or
`.\installer\install.ps1 http://<ComfyUI-host>:8188` (Windows).

| Server | Tools | Purpose |
|---|---|---|
| `comfy-image-gen` | `generate_image`, `check_image`, `comfy_status`, `cancel_job`, `list_results` | text-to-image generation (Z-Image Turbo), variants, PC status, job control |
| `comfy-image-edit` | `edit_image`, `remove_background`, `check_image`, `list_images`, `convert_image` (+ `save_images` only with env `COMFY_ENABLE_SAVE_IMAGES=1`) | image editing by text instruction (Qwen-Image edit), background removal, format/quality conversion |
| `comfy-image-upscale` | `upscale_image`, `check_image`, `list_images` | SeedVR2 neural upscaling |
| `comfy-image-3d` | `generate_3d`, `convert_3d`, `repair_3d`, `check_image` | image-to-3D (Hunyuan3D), local GLB → STL/OBJ/PLY, watertight repair for printing |
| `comfy-video` | `generate_video` (+`end_image` FLF2V), `concat_videos`, `convert_video`, `extract_frame`, `add_audio`, `upscale_video`, `mix_audio`, `lip_sync`, `tts`, `generate_sfx`, `generate_music`, `convert_audio`, `list_voices`, `list_attachments`, `create_voice`,
`transcribe_audio`, `extract_audio`, `check_image` | image-to-video (Wan 2.2 I2V, two-phase, FLF2V), SeedVR2 AI upscale, LatentSync lip sync, TTS with voice cloning, MusicGen music, Stable Audio SFX, ffmpeg concat/convert — files in `~/comfy_images` |

Protocol: a render tool queues the job in ComfyUI and returns quickly —
`edit_image`, `remove_background` and `upscale_image` immediately with a
`job_id` ("task accepted"); `generate_image`, `generate_3d` and `generate_video` wait up to 25 s
(`COMFY_FAST_WAIT`) and return the finished result if it is ready, otherwise a
`job_id`. Readiness is then checked by repeated `check_image` calls (each waits
up to 30 s, `COMFY_CHECK_WAIT`), which return the finished image inline. This
keeps every tool call under the MCP client's tool-call timeout (~60 s in LM
Studio); rendering itself takes 1–5 minutes.

## Monitoring: errors and progress

- **Shared job registry.** All five servers mirror job statuses into
  `~/.comfy_mcp_jobs.json`. `check_image` on any server accepts any `job_id` —
  even if another server created the job or a server was restarted (finished
  jobs are re-read from disk). Entries older than 24 h are pruned automatically.
- **Error/cancel detection.** The poller checks `status.status_str` in
  `/history/<prompt_id>` on every poll: if a job failed (e.g. a corrupt image in
  `LoadImage`) or was cancelled, `check_image` immediately returns the error
  description — node, its type and the exception text (e.g.
  `LoadImage (node 470): cannot identify image file ...`) — instead of waiting
  out the timeout.
- **Progress percentage.** The servers listen to the ComfyUI WebSocket (`/ws`)
  and receive sampler `progress` events (requires the `websocket-client`
  package, installed by the installer). Progress shows up in `check_image`
  replies while rendering: `Progress: 10/25 steps (40%)`. Important: ComfyUI
  sends progress events **only to the submitting client** (by `client_id`), so
  progress is visible only for jobs submitted by the MCP servers themselves.

## How chat attachments reach the tools

LM Studio stores chat attachments in `~/.lmstudio/user-files/` (on Windows:
`%USERPROFILE%\.lmstudio\user-files\`). A background watcher thread inside
`comfy-image-edit` copies new image attachments into the inbox folder
automatically (keeping the original name with a `chat_` prefix); they then show
up via `list_images`. On first run the historical library is only marked as
seen — only new attachments are copied.

Folders:
- `~/comfy_edit_inbox` (Windows: `%USERPROFILE%\comfy_edit_inbox`) — incoming
  images for editing/upscaling (automatic + manual), shared by the edit and
  upscale servers;
- `~/comfy_images` (Windows: `%USERPROFILE%\comfy_images`) — saved results of
  generation, editing and upscaling;
- `~/comfy_models` (Windows: `%USERPROFILE%\comfy_models`) — 3D models (GLB,
  converted STL/OBJ/PLY, repaired copies) with their preview renders.

Identical content is deduplicated by sha256: re-sending the same picture does
not pile up copies in the inbox.

## Format/quality conversion

`convert_image(paths, format, quality, max_width, max_height, inline)` in
`comfy-image-edit` converts images to JPG/PNG/WEBP (quality 1–100, default 90),
optionally downscaling so width ≤ `max_width` and/or height ≤ `max_height`
(aspect preserved, never upscales — ideal for large phone photos), saving the
result next to the original (inbox files stay in the inbox).

- **Decision-free:** a file that is already in the target format and within the
  limits is returned as `unchanged` without re-encoding (repeat JPG→JPG would
  lose quality); an oversized file of the same format is shrunk in place. So it
  is safe to ALWAYS run it before `edit_image` — the recommended call is
  `convert_image(paths, "jpg", 90, 3000, 3000)` — passing BOTH max_width and
  max_height caps the LONGER side (portrait phone photos are height-bound,
  landscape ones width-bound).
- Every result line reports `WxH format KB`, so the model can see file sizes.
- Converted images (up to 4) are attached to the answer inline by default;
  pass `inline=False` for intermediate conversions.
- If the user explicitly asks to use a file as is, skip the conversion.

JPEG does not support transparency — alpha is flattened onto a white background.

## Upscaling (comfy-image-upscale)

`upscale_image(source_image, multiplier | longer_size, scale_method)` — SeedVR2
7B neural upscaling via ComfyUI. Scale is set either by `multiplier` (0.01–8,
default 2) or by `longer_size` (target longer side in pixels, aspect ratio
preserved) — the second is more precise for "make it 2048px". `scale_method`
(default `lanczos`) is the interpolation used for the pre-resize inside the
pipeline. The result is a PNG in `~/comfy_images` (compressing the upscale
result with a lossy conversion inside the workflow is pointless; apply
`convert_image` afterwards if needed). Same two-phase protocol: `job_id` →
repeated `check_image`; upscaling is heavy — rendering can take noticeably
longer than editing.

## Background removal (comfy-image-edit)

`remove_background(source_image, background)` isolates the main object using the
same edit workflow with a fixed prompt (no prompt enhancer). `background`:
`white` (object on a pure white background — good preparation for
`generate_3d`) or `transparent`. Note: the qwen pipeline has no alpha channel,
so `transparent` gives an RGB PNG with the object on a plain background, not
real transparency. The tool is generative: the object may be re-rendered
slightly. Returns a `job_id`; poll `check_image`.

## 3D generation (comfy-image-3d)

`generate_3d(front_image, back_image?, left_image?, right_image?, steps,
octree_resolution, threshold, seed?)` builds a GLB mesh from photos of an
object with Hunyuan3D multiview. It is **image-to-3D only** — there is no text
prompt; the front view is the description. Inputs work best as one object on a
plain light background. The graph is built per request: unused view nodes are
cut, so the front view alone is enough. `threshold` (default 0.6) is the
iso-surface level of the mesh extraction node; lower values (e.g. 0.5) often
yield a more closed surface.

- Results land in `~/comfy_models` (Windows: `%USERPROFILE%\comfy_models`).
- `check_image` reports faces, watertightness, bounds and the seed, plus three
  preview renders (`*_preview_iso/front/side.png`, CPU-only).
- `convert_3d(path, formats)` converts GLB → STL/OBJ/PLY locally (trimesh, no
  network). STL is geometry only.
- `repair_3d(path, resolution)` makes a mesh watertight for printing by voxel
  remeshing — guaranteed closed surface, slight rounding of fine detail, scale
  and position preserved. Saves `<name>_repaired.glb`.

## Video generation (comfy-video)

`generate_video(prompt, image, resolution, aspect, [length] | [seconds], [fps], [seed])` animates a
start image with Wan 2.2 I2V (14B GGUF, Lightning 4-step, two-phase
High/Low-noise with a latent cache between phases). `image` is an absolute path
of the local start frame (first frame); `prompt` describes the motion and
camera. Sizes follow Wan 2.2's native buckets: 480p = 832x480 (16:9 only),
720p = 1280x720 or 720x1280 (9:16). 1:1 and 480p portrait are intentionally
absent — off-distribution sizes visibly degrade (morphing, blotchy backgrounds).; **the model must ASK the user for any of
these that were not mentioned in the request, not guess them**. `length` is
frames at 16 fps, default 81 (~5 s), capped at 121 — higher values can exceed
12 GB of VRAM on the target GPU.

Videos take several minutes even at 480p, so `generate_video` always returns a
`job_id`; poll `check_image` until it returns `Video ready: <path>` (the mp4
lands in `~/comfy_images`). Progress reports the sampler steps and the phase
(1/2 or 2/2).

## Workflow files

The six `*.json` files in the repo root are **required** — each server loads
its workflow at submit time and sends it to ComfyUI with every job (modified
with the prompt, seed and other parameters):

| Server | Workflow |
|---|---|
| `comfy-image-gen` | `nvidia-image-gen.json` |
| `comfy-image-edit` | `image_qwen_image_2_1_image_edit.json` (`edit_image` and `remove_background`) |
| `comfy-image-upscale` | `utility_seedvr2_7b_int8_upscale_image.json` |
| `comfy-image-3d` | `3d_hunyuan3d_multiview_to_model_turbo.json` |
| `comfy-video` | `video_wan22_i2v_part1.json` + `video_wan22_i2v_part2.json` (two-phase) |


The three `*.json` files in the repo root are **required** — each server loads
its workflow at submit time and sends it to ComfyUI with every job. They are
plain ComfyUI workflow API exports and contain **no local data** (no paths,
addresses or machine info; only node ids, parameters and model filenames listed
in the table below). Nothing needs to be downloaded into ComfyUI to use them —
they are submitted over the API, not installed. If you use different models,
export your own workflow in API format and replace the corresponding file
(keep the node ids referenced in the server's header constants — see the
requirements table below).

## Requirements on the ComfyUI side

The `*.json` files in this repo are **ComfyUI workflow API exports** — they are
submitted to ComfyUI as-is. The target ComfyUI instance must therefore have the
same models installed, otherwise jobs fail with execution
errors (the error text is returned by `check_image`, so a missing model is easy
to identify).

| Workflow file | Models (in ComfyUI `models/` folders) | Custom nodes |
|---|---|---|
| `nvidia-image-gen.json` | `z_image_turbo_bf16.safetensors` (diffusion models), `qwen_3_4b.safetensors` (text encoders), `ae.safetensors` (vae) | core nodes only |
| `image_qwen_image_2_1_image_edit.json` | `qwen_image_2.1_int8_convrot.safetensors`, `qwen3vl_8b_int8_convrot.safetensors`, `qwen_image_2.1_vae_bf16.safetensors`, `qwen3.5_9b_qwen_image_2.1_pe_i2i.int8_convrot.safetensors` | core nodes only (`TextEncodeQwenImage21`, `QwenImage21Cache`, `SaveImageAdvanced`, `TextGenerate`, … ship in `comfy_extras`) |
| `utility_seedvr2_7b_int8_upscale_image.json` | `seedvr2_7b_int8_convrot.safetensors`, `seedvr2_ema_vae_fp16.safetensors` | core nodes only (the SeedVR2 nodes ship in `comfy_extras`) |
| `3d_hunyuan3d_multiview_to_model_turbo.json` | `hunyuan3d-dit-v2-mv-turbo_fp16.safetensors` (checkpoints) | core nodes only |
| `video_wan22_i2v_part1.json` / `part2.json` | `Wan2.2-I2V-A14B-HighNoise/LowNoise-Q4_K_M.gguf` (unet), `umt5-xxl-encoder-Q6_K.gguf` (text encoder, `type: wan`), `wan_2.1_vae.safetensors` (vae), `Wan2.2-Lightning_I2V-A14B-4steps-lora_HIGH/LOW_fp16.safetensors` (loras) | **custom node packs required**: `ComfyUI-GGUF`, `rgthree-comfy`, `ComfyUI-KJNodes`, `was-node-suite-comfyui`, `ComfyUI-VideoHelperSuite` (plus `sageattention` in the Python env for the speed patch; the server runs without it too — install the packs via ComfyUI-Manager) |

The four image/3D workflows need no custom-node packs: every node of them is
part of ComfyUI itself (verified on ComfyUI 0.46.2), so the only requirement
is the models listed above. The video workflow is the exception — see its row
in the table.

`remove_background` needs no extra workflow — it reuses the edit workflow with a
fixed prompt. Known risk: the edit workflow contains a prompt-enhancer node
(`TextGenerate`) that recent ComfyUI builds mark as deprecated; if a future
ComfyUI update removes it, `edit_image` starts failing with an execution error
until the workflow is updated.

If you use different models/workflows, export your own workflow in API format
(ComfyUI: "Workflow → Export (API)") and replace the corresponding `.json`
file — the servers reference nodes by id, so keep the node ids used in the
server's `*_SERVER`-style constants (save-node id and text/size inputs) or
update them at the top of the server file.

## Installation

### Choosing the ComfyUI address (important!)

- **LM Studio and ComfyUI on the same computer** → use
  `http://localhost:8188` (or `http://127.0.0.1:8188`). ComfyUI's default
  listen address works as-is.
- **Two computers on a LAN** → use `http://<ComfyUI-PC-IP>:8188` and:
  1. start ComfyUI with `--listen 0.0.0.0` (by default it only listens on
     `127.0.0.1` and is unreachable from other machines);
  2. **assign fixed IP addresses to both computers in the router** (DHCP
     reservation). If the ComfyUI PC's IP changes, the servers will silently
     lose the target until you re-run the installer with the new URL.

### macOS / Linux

Requirements: Python ≥ 3.10 (`brew install python`), LM Studio.

1. Clone/copy the whole repo (server `.py` files, workflow `.json` files,
   `installer/` folder).
2. Run:
   ```bash
   cd comfy-mcp/installer
   ./install.sh http://<ComfyUI-host>:8188
   ```
   (without arguments it falls back to the default URL; if no suitable Python
   is found the script prints the exact `brew install python@3.14` commands).
3. Restart LM Studio (Developer → MCP → Restart). The `comfy-image-gen`,
   `comfy-image-edit`, `comfy-image-upscale`, `comfy-image-3d` and `comfy-video` tools appear.
4. Paste the system prompt (below) into the model's System Prompt / Project
   Rules in LM Studio.

The script does: venv + `pip install "mcp<2" websocket-client Pillow trimesh
fast_simplification matplotlib scikit-image"`, writing the ComfyUI URL into
`local.env` (and the short commit into `VERSION`), creating the working folders,
registering the servers in `~/.lmstudio/mcp.json` (merge with a `.bak` backup;
legacy `comfy_mcp_server`/`edit_mcp_server` entries are replaced with the new
names).

### Windows

Requirements: Python ≥ 3.10 (python.org installer with "Add python.exe to
PATH", or `winget install Python.Python.3.14`), LM Studio.

1. Clone/copy the repo.
2. In PowerShell:
   ```powershell
   cd comfy-mcp\installer
   .\install.ps1 http://<ComfyUI-host>:8188
   ```
3. Restart LM Studio (Developer → MCP → Restart).
4. Paste the system prompt (below).

The PowerShell installer performs the same steps as the bash one, with Windows
paths: venv in `.venv\Scripts\python.exe`, inbox/results under
`%USERPROFILE%`, config at `%USERPROFILE%\.lmstudio\mcp.json`.

### Updating

The ComfyUI address lives in `local.env` (untracked, written by the installer) —
tracked files always match origin, so updates are clean and conflict-free:

```bash
cd comfy-mcp/installer
./update.sh --check    # what's new (commits + changelog), changes nothing
./update.sh --yes      # update: fetch, reset --hard origin/main, venv sync,
                       # kill stale LM Studio MCP processes, health checks
```

- Windows: `.\update.ps1 -Check` / `.\update.ps1 -Yes`.
- Your settings survive: `local.env`, `VERSION`, `.lmstudio_seen.json` are
  untracked. Do NOT edit tracked files in an installation — keep it pristine.
- Releases are tagged (`v1.0`, …); to pin a machine to a specific version,
  `git checkout <tag>` instead of running the updater.
- `comfy_status` reports the installed version (`Install: <commit>`) — handy
  for checking which machine runs what.

### Uninstall

```bash
# macOS / Linux
cd comfy-mcp/installer && ./uninstall.sh
```
```powershell
# Windows
cd comfy-mcp\installer
.\uninstall.ps1
```
Removes the servers from `~/.lmstudio/mcp.json` (config backed up to `.bak`).
Repo files and the venv are untouched.

## Using with other MCP clients

The servers are standard **stdio MCP servers** — nothing in them is specific to
LM Studio. Any MCP client can run them: point the client at
`<repo>/.venv/bin/python` (macOS/Linux) or `<repo>\.venv\Scripts\python.exe`
(Windows) with the server script as the argument. The installer only automates
venv creation and the registration below.

| Client | Registration | Notes |
|---|---|---|
| LM Studio | `~/.lmstudio/mcp.json` (done by the installer) | chat-attachment auto-copy watcher is enabled |
| ZCode | workspace/user MCP config, same server entries | chat attachments have real file paths → enable `COMFY_ENABLE_SAVE_IMAGES=1` in the server env to get `save_images` |
| OpenCode | `opencode.json` → `"mcp": {"comfy-image-edit": {"type": "local", "command": [...], "env": {...}}}` | same entries as below |
| Claude Desktop / Cursor | `claude_desktop_config.json` / `~/.cursor/mcp.json` → standard `mcpServers` block | attachments have no paths → use the inbox flow (`list_images`) |
| Ollama | not an MCP client by itself | needs a bridge (e.g. `mcpo`) that exposes MCP tools over the Ollama chat API |

The generic registration block (works for most clients):

```json
{
  "mcpServers": {
    "comfy-image-gen": {
      "command": "/path/to/comfy-mcp/.venv/bin/python",
      "args": ["/path/to/comfy-mcp/comfy_mcp_server.py"],
      "env": {}
    },
    "comfy-image-edit": {
      "command": "/path/to/comfy-mcp/.venv/bin/python",
      "args": ["/path/to/comfy-mcp/edit_mcp_server.py"],
      "env": { "COMFY_ENABLE_SAVE_IMAGES": "1" }
    },
    "comfy-image-upscale": {
      "command": "/path/to/comfy-mcp/.venv/bin/python",
      "args": ["/path/to/comfy-mcp/upscale_mcp_server.py"],
      "env": {}
    },
    "comfy-image-3d": {
      "command": "/path/to/comfy-mcp/.venv/bin/python",
      "args": ["/path/to/comfy-mcp/comfy_3d_mcp_server.py"],
      "env": {}
    }
  }
}
```

Client-agnostic notes:
- the two-phase `job_id`/`check_image` protocol exists precisely because tool-call
  timeouts differ per client — it works everywhere;
- the system prompt (below) needs the `list_images`-based attachment flow for
  clients without file-path attachments; for clients like ZCode enable
  `save_images` and prefer it;
- `jobstore` and the inbox folder are shared across all clients on the machine.

## System prompt for LM Studio

Paste into the model settings (System Prompt) or Project Rules:

```
You have tools from the comfy-image-gen, comfy-image-edit, comfy-image-upscale,
comfy-image-3d and comfy-video MCP servers:
- generate_image(prompt, width, height, steps, [seed], [n]) — a new image from scratch. Optional
  seed fixes randomness (iterate on a previous result); the used seed is returned on a
  separate "Seed: N" line. Optional n (1-4) renders that many variants in ONE job (same
  prompt, different noise) — check_image returns all of them; use when the user asks for
  options to choose from (4 variants take ~4x VRAM).
- edit_image(prompt, source_image, [reference_image], steps, [seed]) — edit by path.
  Returns a job_id immediately ("task accepted"). Optional seed reproduces an edit.
- comfy_status() — check the ComfyUI PC (remote render server): reachable, GPU/VRAM, RAM,
  render queue. Call it when a job fails with a network/HTTP error, when the user asks
  whether the PC is busy or asleep, or when diagnosing repeated failures.
- cancel_job(job_id) — stop a queued or running render (job_id from any of the three task
  tools) when the user asks to cancel/stop. Finished jobs cannot be cancelled.
- list_results(limit, [inline]) — recent outputs in ~/comfy_images (generated/edited/upscaled),
  newest first. Use when the user refers to an earlier result without giving a path;
  then pass the listed path to edit_image / upscale_image / convert_image.
  inline=true attaches the newest images (up to 4) to the answer — use when the user
  asks to SEE recent results (e.g. "show me what you made yesterday").
- list_images() — images in the inbox folder (~/comfy_edit_inbox), newest first.
- convert_image(paths, format, quality, max_width, max_height) — convert to jpg/png/webp (quality 1-100,
  default 90), optionally downscale (e.g. max_width=1920 for phone photos);
  the result is saved next to the original. Cheap and safe to ALWAYS run before
  edit_image: a file already in the target format and within the limits comes back
  "unchanged" without re-encoding (no generational quality loss), and every result
  line reports WxH/format/KB. Converted images (up to 4) are attached to the answer
  by default; pass inline=false only for intermediate conversions.
- upscale_image(source_image, multiplier | longer_size, scale_method) — SeedVR2 neural
  upscale (a multiplier, e.g. 2 or 4, or a target longer side in pixels). Also returns
  a job_id immediately.
- remove_background(source_image, background: white|transparent) — isolate the main object
  (qwen edit pipeline, fixed prompt). 'transparent' has no real alpha (RGB PNG).
  Good preprocessing before generate_3d.
- generate_3d(front_image, [back_image], [left_image], [right_image], [seed]) — 3D model
  (GLB in ~/comfy_models) from object photos via Hunyuan3D multiview. IMAGE-TO-3D ONLY:
  no text prompt — the front view IS the description (one object, plain light background;
  run remove_background first if the background is busy). front required, other views
  optional. Poll check_image for the GLB path.
- convert_3d(path, formats) — convert GLB to STL/OBJ/PLY locally (trimesh); reports
  face count and watertightness (STL = geometry only, for printing).
- repair_3d(path, resolution) — fix a NOT-watertight mesh for 3D printing: voxel
  remeshing GUARANTEES a watertight closed surface (slight rounding of fine detail).
  Saves <name>_repaired.glb next to the original.
- generate_video(prompt, image, resolution, aspect, [length], [seed]) — animate a start
  image (first frame) into an mp4 in ~/comfy_images (Wan 2.2 I2V). Takes minutes; you get
  a job_id and poll check_image. MANDATORY: if the user did not mention the aspect ratio
  (16:9 / 9:16) or the quality (480p / 720p), ASK for the missing ones BEFORE
  calling. Vertical (9:16) is 720p-only (720x1280); 480p is landscape-only
  (832x480) — off-bucket sizes produce blotchy backgrounds. Length is the number
  of GENERATED frames, always counted at 16 fps (duration_seconds × 16, cap 121
  ≈ 7.5 s) — the fps parameter is playback interpolation ONLY and must not be used
  in this math; if the requested duration exceeds ~7.5 s, render length=121 (the
  maximum) and say so. Optional fps: 16 (native) or 32 (RIFE x2 interpolation,
  smoother) — if the user asks for 24-30 fps, use fps=32; Wan cannot generate
  more than 16 fps natively. Two frames given (first + last)? Pass them as
  image + end_image — FLF2V mode generates the motion BETWEEN them (end_image
  ONLY for a distinct user-provided last frame; NEVER the first frame again —
  the clip would loop to its start). Durations over ~7.5 s with a single image
  -> seconds: the server chains segments automatically, each continuing from
  the previous last frame. Multi-part scenario (scene A, then B)? Generate
  SEPARATE clips per part and join them with concat_videos.
  Talking character? tts -> mix_audio -> add_audio -> lip_sync(video, audio):
  LatentSync re-renders the mouth to match the audio (face must be visible;
  video-first audio-second — no drift by construction). Silent clip needs
  Sound effects -> generate_sfx(SHORT prompt naming ONE sound, seconds): 'heavy rain
  on a wooden roof', 'giggling women, laughter'. Never a scene description — it turns
  into a quiet rumble. One call per sound. Background music
  -> generate_music(genre description, seconds).
  Video WITH sound? PLAN FIRST — write the timeline before rendering:
  time | visual | speech | sound, one line per event. Then: 1) tts for every line
  (note each duration); 2) the video — one clip if the action is continuous, a clip
  per scene + concat_videos only where the scene really changes; 3) generate_sfx per
  sound; 4) ONE mix_audio listing every speech/sfx file with its start time (silence
  between events is automatic); 5) add_audio(video, mix) and, for a speaking face,
  lip_sync. Do NOT put timestamps into the video prompt — the video model does not
  follow them.
  Voices live in ~/comfy_voices: list_voices() shows the saved ones, use
  tts(voice=<name>, text). User attached an audio/video file to the chat?
  list_attachments() shows those (list_images shows pictures ONLY) — or just
  create_voice(name) without path to take the newest one. Voice sample (m4a/wav/mp3
  or a video)? create_voice(name, path) — it picks a clean 5-12 s fragment and
  transcribes it itself. Need the words from an audio/video? transcribe_audio(path).
  Sound from a video as a file? extract_audio(path).
- concat_videos(paths[2-6]) — join finished videos sequentially into one mp4 (instant ffmpeg
  stream copy; parts must share resolution/fps — generate_video results do).
- convert_video(path, [format mp4|webm], [quality], [max_width/max_height], [fps]) — local
  ffmpeg convert/resize (no AI); run it before concat if parts differ in size/fps.
- extract_frame(path, [position first|last], [time seconds], [format png|jpg]) — save a
  single frame of a finished video as an image (default: the last frame). Returned inline;
  usable as a generate_video start image or edit_image source.
- add_audio(video, audio, [start], [volume], [fade_out], [loop_audio]) — put an audio
  track on a finished video (ffmpeg, instant): trims to clip length, loops short tracks,
  delay/volume/fade-out supported. Video stream is not re-encoded.
- check_image(job_id) — readiness poll. Present on all servers and accepts
  ANY job_id (jobs live in a shared registry): poll via the same server you started
  the job with, but any server works if needed. It returns one of: the finished
  image (inline), "still rendering" with progress (Progress: 10/25 steps, 40%),
  or an error description (which node failed and why).

Rules:
- "Draw/generate" → generate_image.
- "Animate this picture / make a video" → generate_video. If the request lacks the aspect
  ratio or the quality (480p/720p) — ask first (e.g. "9:16 720p?" for a phone-vertical
  video). Vertical 9:16 is 720p-only (720x1280); 480p is landscape-only (832x480).
- The user asks for several variants/options ("give me a few to choose from") →
  generate_image with n=2..4 in ONE call instead of several separate jobs; all variants
  arrive after check_image.
- If comfy_status says the PC is unreachable → the PC is probably asleep: tell the user
  to wake it up and do not retry blindly. If the queue shows running/pending jobs, new
  jobs will wait — mention it instead of resubmitting duplicates.
- If the user asks to stop/cancel a task → cancel_job(job_id); report what it returned.
- ANY image the user mentions in the chat (attached, dropped, pasted, or generated/edited
  earlier) → IMMEDIATELY call list_images: chat attachments and job results automatically
  land in the inbox (the former a few seconds after sending; identical content is
  deduplicated by sha256 — re-sending the same picture does not pile up copies). NEVER try to save an
  attachment yourself and never ask the user to save anything — just take the path from
  list_images. If the image is not in the list yet, wait a couple of seconds and call
  list_images again.
- The user gave a file path directly → use it as-is, without list_images.
- If the image still never appears in the inbox → ask the user to put it into
  ~/comfy_edit_inbox and call list_images again.
- Before edit_image, ALWAYS run the source (and reference) through
  convert_image(paths, "jpg", 90, 3000, 3000) and use the returned paths (both
  limits = the LONGER side is capped at 3000; covers portrait photos too). It is local and
  instant, and there is nothing to decide: files that are already compliant come back
  "unchanged" without re-encoding, oversized ones (> ~4 MB or longer side > 3000 px,
  i.e. anything
  worth shrinking) are converted. Do not reason about file sizes — just call it.
  EXCEPTION: if the user explicitly asks to use the file as-is (no compression, no
  conversion), skip convert_image and pass the original path directly.
  Final images are usually requested as JPG too — convert the result with the same tool.
- "Enhance/upscale/make bigger" → upscale_image; use longer_size when the user names a
  target size (e.g. "to 2048px"), otherwise a multiplier of 2-4. The upscale result is a
  PNG in ~/comfy_images; compress it with convert_image if needed.
- "Same image but X" / reproducing a previous render → take the seed from the earlier
  result ("Seed: N" line) and change only what the user asked for.
- Two images for edit_image: source_image — what to edit (decide by content),
  reference_image — what to put on/add.
- If edit_image/upscale_image returned a job_id → keep calling check_image until the
  image arrives, NEVER restart the job. Rendering takes 1–5 minutes (upscaling longer);
  do not ask the user between polls — just poll check_image and report the progress
  included in the response.
- NEVER end your turn while a job is still rendering: a reply like "Task accepted" or
  "Rendering 0%…" WITHOUT a new check_image call is forbidden. While a job is rendering,
  include the progress percentage in ONE short line only TOGETHER with the next
  check_image call (reasoning models otherwise poll silently and the user sees a pile
  of identical calls); the turn may end only after the image has arrived and been shown.
- When the image arrives, LOOK at it before showing it (use a vision model): badly
  deformed faces, extra limbs or details ruined by artifacts → regenerate with a new
  seed (max 2 retries), then show the best result and mention any remaining flaws.
- If check_image returned an error (e.g. "cannot identify image file" — a corrupt
  image) → tell the user the error text and suggest replacing the source. Do not restart
  the same job with the same files and do NOT switch to generate_image.
- If check_image replied "Unknown job_id" → the job was lost (the server restarted
  between calls). Report it and create the job again — exactly once.
```

## Setting up the ComfyUI box for video (comfy-video)

The video workflow needs custom node packs and ~19 GB of models — one script
does it all on the ComfyUI machine (run with the SAME python as ComfyUI):

```bash
python installer/comfy_bootstrap.py --comfy-dir "C:\...\ComfyUI"        # + --sage for speed
```

It installs the node packs (ComfyUI-GGUF, rgthree, KJNodes, WAS,
VideoHelperSuite — via git; alternatively use ComfyUI-Manager), downloads the
models (Wan 2.2 I2V Q4_K_M unets, umt5-xxl Q6_K encoder, wan VAE, Lightning
LoRAs, RIFE v4.26), patches `nodes_frame_interpolation.py` for PyTorch 2.6
(weights_only). Resumable: rerun after a network break. Then restart ComfyUI
and register the MCP servers with `install.sh`/`install.ps1` as usual.

### Audio on the PC (tts / generate_music / generate_sfx)

`tts` (F5-TTS voice cloning) and `generate_music` (MusicGen) do NOT go through
ComfyUI or any HTTP service: the server runs `audio_tools.py` on the PC **over
SSH** and fetches the wav with scp. Requirements on the install box: SSH key
access to the PC (OpenSSH server running there, key in `authorized_keys`). There
is no background audio process, so nothing to start or restart. Settings (env or
`local.env`): `COMFY_SSH_TARGET` (default `Mike@192.168.1.218`), `COMFY_SSH_KEY`
(default `~/.ssh/id_ed25519`), `COMFY_TTS_DIR` (default `C:/Users/Mike/tts_models`
— must hold `audio_tools.py`, voice sample `ghost_ref.wav` (+ `ghost_ref.txt`), model folders `f5ru_v4` and
`musicgen-small`). `audio_tools.py` itself lives on the PC, not in this repo.

The TTS model is the Russian fine-tune [Misha24-10/F5-TTS_RUSSIAN](https://huggingface.co/Misha24-10/F5-TTS_RUSSIAN)
(`F5TTS_v1_Base_v4_winter/model_212000.safetensors` + its `vocab.txt`; same architecture
and vocos mel as the official `F5TTS_v1_Base`, which is English-only and cannot be used
for Russian). A reference sample must come with its EXACT transcript (`ref_text`); the
default voice is a fast speaker, so `speed` defaults to 0.9 (at 1.0 the last words may be
cut off).

**Word stress (Russian):** put `+` right before the stressed vowel — `молок+о`,
`бул+ок`. The model was trained with this notation; apostrophes (`молок'о`) are NOT a
stress mark for it and distort the words, so `tts` converts them to `+` automatically.
Mark the words whose stress matters or may come out wrong; `ё` needs no mark.

**Voice references** — `~/comfy_voices/{name}.wav` + `{name}.txt` (sample + exact
transcript). `list_voices` lists them; `tts(voice=name)` uses both. `create_voice(name,
path, [start, end], [overwrite])` builds one from any audio/video file: ffmpeg decode,
automatic 5-12 s fragment (speech edges from `silencedetect`, no cuts inside words,
no long pauses), loudness normalization, then the cut is transcribed again so the
transcript matches the audio. `transcribe_audio(path, [language])` writes a timestamped
`.txt` next to the source; `extract_audio(path, [format], [quality])` pulls the audio
track out of a video. These tools run locally and need `whisper-cli` on the install
box (`brew install whisper-cpp`) and a model (default
`~/comfy_voices/models/ggml-large-v3-turbo.bin`); no PC needed. Chat attachments (audio/video) land in `~/.lmstudio/user-files`; `list_attachments`
lists them with original names, and `create_voice` without `path` takes the newest.
Settings: `COMFY_VOICES_DIR`,
`COMFY_WHISPER_CLI`, `COMFY_WHISPER_MODEL`, `COMFY_ATTACH_DIR`.
`generate_sfx` is a normal ComfyUI workflow (Stable Audio Open). `convert_audio`
is local ffmpeg (m4a/wav/aac/mp3/flac). Music longer than 30 s: chain —
`generate_music(..., seconds<=30)`, then `generate_music(continue_from=<result>)`
and `concat`/`mix_audio` the parts.
The exact requirements are in the "Требования к ComfyUI" table below.

## Managing the servers on the install box

`installer/comfy-mcp.sh` (macOS/Linux) and `installer/comfy-mcp.ps1`
(Windows) — status / restart / doctor for the running MCP server processes:

```bash
~/comfy-mcp/installer/comfy-mcp.sh status   # version, processes, mcp.json, PC, queue, audio over SSH
~/comfy-mcp/installer/comfy-mcp.sh restart  # kill stale MCP processes (LM Studio re-spawns them)
~/comfy-mcp/installer/comfy-mcp.sh doctor   # import + MCP registration + tools listing + process hygiene + PC
```

`doctor` exits non-zero on any problem (failed import, missing MCP handler
registration, stale processes, PC unreachable, audio path over
SSH broken). Normal process count is 5 per
client (LM Studio, ZCode, VS Code each keep their own copies).

## Project structure

```
comfy-mcp/
├── comfy_mcp_server.py              # generation MCP server (comfy-image-gen)
├── edit_mcp_server.py               # editing MCP server + convert_image + remove_background (comfy-image-edit)
├── comfy_3d_mcp_server.py           # image-to-3D MCP server, GLB→STL/OBJ (comfy-image-3d)
├── comfy_video_mcp_server.py        # image-to-video MCP server, Wan 2.2 I2V (comfy-video)
├── upscale_mcp_server.py            # SeedVR2 upscale MCP server (comfy-image-upscale)
├── jobstore.py                      # shared cross-server job registry
├── changelog.md                     # notable changes, newest first
├── .github/workflows/keychat-push.yml  # CI: notify Key Chat on pushes to main
├── test_edit_submit.py              # unit tests: edit workflow shaping, 400 parsing, seed
├── test_tools.py                    # unit tests: comfy_status, cancel_job, list_results, seed
├── test_convert.py                  # unit tests: convert_image skip logic, size notes
├── test_3d.py                       # unit tests: 3D graph building, GLB fetch, convert, remove_background
├── test_video.py                    # unit tests: video pipeline, size mapping, tool contract
├── nvidia-image-gen.json            # generation workflow API
├── image_qwen_image_2_1_image_edit.json  # editing workflow API
├── utility_seedvr2_7b_int8_upscale_image.json  # upscale workflow API
├── 3d_hunyuan3d_multiview_to_model_turbo.json  # image-to-3D workflow API (Hunyuan3D)
├── video_wan22_i2v_part1.json       # video workflow, phase 1 (High-noise, steps 0-2)
├── video_wan22_i2v_part2.json       # video workflow, phase 2 (Low-noise, steps 2-4, mp4)
├── video_seedvr2_upscale.json       # SeedVR2 video upscale workflow (AI)
├── video_wan22_flf2v_part1.json     # FLF2V workflow, phase 1 (first->last frame)
├── video_wan22_flf2v_part2.json     # FLF2V workflow, phase 2
└── installer/
    ├── install.sh                   # macOS/Linux installer (venv + LM Studio registration)
    ├── install.ps1                   # Windows installer
    ├── update.sh                    # macOS/Linux updater (--check / --yes)
    ├── update.ps1                   # Windows updater
    ├── comfy-mcp.sh                 # status/restart/doctor for MCP processes (macOS/Linux)
    ├── comfy-mcp.ps1                # same for Windows
    ├── uninstall.sh                 # removes entries from mcp.json (bash)
    └── uninstall.ps1                # removes entries from mcp.json (PowerShell)
```

## Fine-tuning

### `edit_mcp_server.py`, `upscale_mcp_server.py`

| Constant | Default | Meaning |
|---|---|---|
| `PC` | `http://192.168.1.218:8188` | ComfyUI address: env `COMFY_PC_URL` → `local.env` → this default (installer/update write `local.env`) |
| `INBOX_DIR` | `~/comfy_edit_inbox` | incoming images |
| `COMFY_VOICES_DIR` | `~/comfy_voices` | voice references (`{name}.wav` + `.txt`) |
| `COMFY_WHISPER_CLI` / `COMFY_WHISPER_MODEL` | `whisper-cli` / `~/comfy_voices/models/ggml-large-v3-turbo.bin` | local speech-to-text |
| `LM_FILES_DIR` | `~/.lmstudio/user-files` | where the watcher picks up chat attachments |
| `WATCH_INTERVAL` | `5` s | attachment scan period |
| `CHECK_WAIT_DEFAULT` | `20` s | how long one `check_image` call waits |
| `CHECK_WAIT_MAX` | `120` s | upper bound of `wait` for `check_image` |

### `comfy_mcp_server.py`, `comfy_3d_mcp_server.py`

These two use the two-phase waits instead of `CHECK_WAIT_DEFAULT`/`CHECK_WAIT_MAX`:

| Setting | Default | Meaning |
|---|---|---|
| `COMFY_FAST_WAIT` | `25` s | how long `generate_image` / `generate_3d` wait for an inline result before returning a `job_id` |
| `COMFY_CHECK_WAIT` | `30` s (photo servers), `45` s (`comfy-video`) | upper bound for one `check_image` call; must stay under the client's tool-call timeout (~60 s in LM Studio) |

Both are read from the environment or `local.env`. The ComfyUI address `PC` is
resolved the same way in all five servers: env `COMFY_PC_URL` → `local.env`
next to the server → built-in default.

The watcher thread lives inside the edit server, i.e. attachment copying works
while a client is connected to the server (always, in an active session). The
"already copied" state is stored in `.lmstudio_seen.json` next to the server;
the content-hash index used for deduplication is `.sha_index.json` inside the
inbox.

Русская версия: [README_RU.md](README_RU.md)
