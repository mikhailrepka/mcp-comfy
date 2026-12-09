"""MCP-сервер: генерация видео (Wan 2.2 I2V) из картинки + промпта через ComfyUI на PC.

Запуск: python3 comfy_video_mcp_server.py
Зависимости: pip install "mcp<2" websocket-client

Двухфазный протокол, как в остальных comfy-mcp серверах (таймаут tool-вызова
LM Studio ~60 с):
- generate_video: заливает стартовое изображение (/upload/image), запускает
  двухфазный WAN-пайплайн (Part 1 High-noise шаги 0-2 -> кэш латента ->
  Part 2 Low-noise шаги 2-4 -> декод -> mp4) и ждёт до FAST_WAIT секунд;
  обычно видео долгое, поэтому сразу возвращает job_id.
- check_image: дожидается (или проверяет) результат по job_id; mp4 скачивается
  в OUTPUT_DIR и отдаётся текстом с путём (видео не инлайнятся — файл шлёт бот).

Разрешение/формат задаются явно: модель ОБЯЗАНА спросить пользователя, если в
промте не было формата (16:9 / 9:16) или качества (480p / 720p).
"""
import asyncio
import json
import os
import random
import threading
import time
import urllib.parse
import urllib.request
import uuid

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

import jobstore

# PC и тайминги — те же правила, что в comfy_mcp_server.py
# (env COMFY_PC_URL / COMFY_FAST_WAIT / COMFY_CHECK_WAIT -> local.env -> дефолт).
def _resolve_pc(env_value=None, env_file=None):
    if env_value is None:
        env_value = os.environ.get("COMFY_PC_URL")
    if env_value and env_value.strip():
        return env_value.strip().rstrip("/")
    env_file = env_file or os.path.join(os.path.dirname(os.path.abspath(__file__)), "local.env")
    try:
        with open(env_file) as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("COMFY_PC_URL="):
                    v = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if v:
                        return v.rstrip("/")
    except OSError:
        pass
    return "http://192.168.1.218:8188"


PC = _resolve_pc()
_SRC_DIR = os.path.dirname(os.path.abspath(__file__))
WF_PART1 = os.path.join(_SRC_DIR, "video_wan22_i2v_part1.json")
WF_PART2 = os.path.join(_SRC_DIR, "video_wan22_i2v_part2.json")


def _read_local_env(env_file=None):
    env_file = env_file or os.path.join(_SRC_DIR, "local.env")
    out = {}
    try:
        with open(env_file) as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, _, v = line.partition("=")
                    out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def _cfg_int(name, default):
    v = os.environ.get(name)
    if not v or not v.strip():
        v = _read_local_env().get(name)
    try:
        return int(v) if v else default
    except ValueError:
        return default


FAST_WAIT = _cfg_int("COMFY_FAST_WAIT", 25)          # inline-ожидание generate_video
CHECK_WAIT_INLINE = _cfg_int("COMFY_CHECK_WAIT", 30)  # один вызов check_image (сек)
POLL_INTERVAL = 2      # видео долгие — опрашивать каждую секунду незачем
JOB_DEADLINE = 3600    # фоновый дедлайн задачи (сек), обе фазы суммарно

OUTPUT_DIR = os.path.expanduser("~/comfy_images")

# (width, height) по качеству и формату; всё кратно 16 (divisible_by ImageResizeKJ)
# Родные бакеты Wan 2.2 I2V: 832x480 (landscape 480p) и 1280x720/720x1280.
# 1:1 убран: квадрат вне тренировочного распределения (плывёт).
# 480p-портрет (480x832) убран: НЕ родной бакет — латент фона собирается
# грязными пятнами (живой тест 2026-12-09, сравнение с 720x1280 на одном кадре).
SIZES = {
    "480p": {"16:9": (832, 480)},
    "720p": {"16:9": (1280, 720), "9:16": (720, 1280)},
}
DEFAULT_LENGTH = 81    # ~5 c при 16 fps; 101+ кадр на 3060 12GB может упереться в VRAM
MAX_LENGTH = 121

app = Server("comfy-video")

# job_id -> {"status": "queued"|"done"|"error", "phase": 1|2, ...}
jobs = {}

CLIENT_ID = f"mcp_video_{random.randint(0, 10**10)}"
ws_progress = {}  # prompt_id -> {"value": int, "max": int} из websocket ComfyUI


def _history(prompt_id):
    return json.loads(urllib.request.urlopen(f"{PC}/history/{prompt_id}", timeout=30).read())


def _prompt_error_text(e):
    """Читаемое описание отказа /prompt из тела 400."""
    try:
        body = json.loads(e.read().decode())
    except Exception:
        return f"ComfyUI rejected the prompt: HTTP {e.code}"
    parts = []
    err = body.get("error") or {}
    if err.get("message"):
        parts.append(str(err["message"]))
    for nid, ne in (body.get("node_errors") or {}).items():
        if not isinstance(ne, dict):
            continue
        for d in ne.get("errors", []):
            msg = d.get("message", "?")
            det = d.get("details", "")
            parts.append(f"node {nid}: {msg}" + (f" — {det}" if det else ""))
    if not parts:
        return f"ComfyUI rejected the prompt: HTTP {e.code}"
    return "ComfyUI rejected the prompt: " + "; ".join(parts)


def _error_from_history(hist, prompt_id):
    entry = hist.get(prompt_id, {})
    st = entry.get("status", {})
    if st.get("status_str") != "error":
        return None
    for m in st.get("messages", []):
        if m[0] == "execution_error":
            d = m[1]
            return (f"{d.get('node_type', '?')} (node {d.get('node_id', '?')}): "
                    f"{d.get('exception_message', 'unknown error')}")
    return "execution error (no details)"


def _upload_image(path):
    """Заливает локальную картинку в ComfyUI input; возвращает имя для LoadImage."""
    mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp"}.get(
        path.rsplit(".", 1)[-1].lower(), "image/png")
    boundary = uuid.uuid4().hex
    name = f"video_{uuid.uuid4().hex[:8]}_{os.path.basename(path)}"
    with open(path, "rb") as fh:
        data = fh.read()
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; "
            f"filename=\"{name}\"\r\nContent-Type: {mime}\r\n\r\n").encode() + data + \
        f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"overwrite\"\r\n\r\n" \
        f"true\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        f"{PC}/upload/image", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    json.loads(urllib.request.urlopen(req, timeout=120).read())
    return name


def _submit(wf_path, patch, extra_nodes=None):
    with open(wf_path) as f:
        wf = json.load(f)
    if extra_nodes:
        wf.update(extra_nodes)
    for node_id, inputs in patch.items():
        wf[node_id]["inputs"].update(inputs)
    req = urllib.request.Request(
        f"{PC}/prompt",
        data=json.dumps({"prompt": wf, "client_id": CLIENT_ID}).encode(),
        headers={"Content-Type": "application/json"})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=30).read())["prompt_id"]
    except urllib.error.HTTPError as e:
        raise RuntimeError(_prompt_error_text(e)) from None


def _wait_phase(pid, job_id, deadline):
    """Общий poll /history до готовности/ошибки; пишет прогресс в jobstore."""
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)
        hist = _history(pid)
        err = _error_from_history(hist, pid)
        if err:
            raise RuntimeError(f"ComfyUI execution failed — {err}")
        if pid in hist and hist[pid]:
            return hist[pid]
        pr = ws_progress.get(pid)
        if pr and pr.get("max") and pr != jobs[job_id].get("progress"):
            phase = jobs[job_id].get("phase", 1)
            jobs[job_id]["progress"] = pr
            jobstore.put(job_id, {"status": "queued", "phase": phase, "prompt_id": pid,
                                  "progress": pr})
    raise RuntimeError("timeout waiting for ComfyUI")


def _resolve_cache_option(suffix):
    """Точная строка option ноды Load Cache для нашего суффикса кэша.
    Формат 'name [root]'; ищем в свежем /object_info — не конструируем вслепую."""
    d = json.loads(urllib.request.urlopen(
        f"{PC}/object_info/" + urllib.parse.quote("Load Cache"), timeout=30).read())
    options = d["Load Cache"]["input"]["optional"]["latent"][1]["options"]
    for opt in options:
        if opt.startswith(suffix + "."):
            return opt
    raise RuntimeError(f"cache file for '{suffix}' not found in Load Cache options")


def _fetch_video(pid):
    """Скачивает mp4 из outputs задачи; возвращает путь, иначе None."""
    hist = _history(pid)
    if pid not in hist:
        return None
    gifs = hist[pid]["outputs"].get("59", {}).get("gifs", [])
    if not gifs:
        return None
    g = gifs[0]
    params = urllib.parse.urlencode({
        "filename": g["filename"], "subfolder": g["subfolder"], "type": g["type"]})
    data = urllib.request.urlopen(f"{PC}/view?{params}", timeout=300).read()
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    out = os.path.join(OUTPUT_DIR, g["filename"])
    with open(out, "wb") as fh:
        fh.write(data)
    return out


def _run_video_job(image_path, prompt, width, height, length, seed, job_id, fps=16):
    """Фоновый воркер: Part 1 -> кэш латента -> Part 2 -> mp4."""
    cache_suffix = f"wan22_{job_id}"
    try:
        remote_name = _upload_image(image_path)
        seed = int(seed) if seed is not None else random.randint(0, 2 ** 32)
        common = {
            "13": {"text": prompt},
            "14": {"image": remote_name},
            "33": {"width": width, "height": height},
            "10": {"length": length},
            "81": {},  # clip_name уже в workflow-файле; узел оставлен для явности
        }
        deadline = time.time() + JOB_DEADLINE

        # --- Part 1: High-noise, шаги 0-2, кэш латента ---
        jobs[job_id]["phase"] = 1
        pid1 = _submit(WF_PART1, dict(common, **{
            "3": {"noise_seed": seed},
            "73": {"latent_suffix": cache_suffix},
        }))
        jobs[job_id]["prompt_id"] = pid1
        jobstore.put(job_id, {"status": "queued", "phase": 1, "prompt_id": pid1,
                              "seed": seed, "prompt": prompt})
        _wait_phase(pid1, job_id, deadline)

        # --- Part 2: Low-noise, шаги 2-4, декод, mp4 ---
        jobs[job_id]["phase"] = 2
        cache_opt = _resolve_cache_option(cache_suffix)
        p2_extra = None
        p2_out = {"images": ["4", 0], "frame_rate": 16}
        if fps == 32:
            # RIFE-интерполяция x2 между декодом и VHS: 16 генерированных fps -> 32
            p2_extra = {
                "90": {"inputs": {"model_name": "rife_v4.26.safetensors"},
                       "class_type": "FrameInterpolationModelLoader"},
                "91": {"inputs": {"interp_model": ["90", 0], "multiplier": 2,
                                  "images": ["4", 0]},
                       "class_type": "FrameInterpolate"},
            }
            p2_out["images"] = ["91", 0]
            p2_out["frame_rate"] = 32
        pid2 = _submit(WF_PART2, dict(common, **{
            "76": {"latent": cache_opt},
            "59": p2_out,
        }), extra_nodes=p2_extra)
        jobs[job_id]["prompt_id"] = pid2
        jobstore.put(job_id, {"status": "queued", "phase": 2, "prompt_id": pid2,
                              "seed": seed, "prompt": prompt})
        _wait_phase(pid2, job_id, deadline)

        path = _fetch_video(pid2)
        if not path:
            raise RuntimeError("no mp4 in ComfyUI outputs")
        jobs[job_id] = {"status": "done", "path": path, "seed": seed}
        jobstore.put(job_id, jobs[job_id])
    except Exception as e:
        jobs[job_id] = {"status": "error", "error": str(e)}
        jobstore.put(job_id, jobs[job_id])


def _ws_listen_loop():
    """Фон: websocket ComfyUI -> ws_progress (только для задач этого сервера)."""
    try:
        import websocket
    except ImportError:
        print("[ws] websocket-client не установлен — прогресс недоступен "
              "(.venv/bin/python -m pip install websocket-client)", flush=True)
        return
    url = PC.replace("http://", "ws://") + f"/ws?clientId={CLIENT_ID}"
    while True:
        try:
            conn = websocket.create_connection(url, timeout=10)
            while True:
                try:
                    msg = conn.recv()
                except Exception:
                    break
                if isinstance(msg, bytes):
                    continue
                try:
                    ev = json.loads(msg)
                    d = ev.get("data", {})
                except Exception:
                    continue
                if ev.get("type") == "progress" and "value" in d and "max" in d:
                    pid = d.get("prompt_id")
                    if pid:
                        ws_progress[pid] = {"value": d["value"], "max": d["max"]}
        except Exception:
            time.sleep(3)


def _progress_note(job):
    pid = job.get("prompt_id")
    pr = job.get("progress") or (ws_progress.get(pid) if pid else None)
    if pr and pr.get("max"):
        return (f" Progress: {pr['value']}/{pr['max']} steps "
                f"({int(pr['value'] * 100 / pr['max'])}%), "
                f"phase {job.get('phase', 1)}/2.")
    return ""


def _content_for_result(job):
    if job["status"] == "done":
        return [TextContent(type="text",
                text=f"Video ready: {job['path']}\nSeed: {job.get('seed')}")]
    return [TextContent(type="text", text=f"Video generation failed: {job['error']}")]


def _foreign_check(job_id, wait=20):
    """check_image чужой задачи через общий jobstore — эквивалент родной проверки."""
    rec = jobstore.poll(job_id, wait=max(int(wait), 1))
    if rec is None:
        return [TextContent(type="text",
                text=f"Unknown job_id: {job_id}. It may belong to a restarted session — "
                     f"start a new task.")]
    if rec.get("status") == "done":
        return [TextContent(type="text",
                text=f"Video ready: {rec['path']}\nSeed: {rec.get('seed')}")]
    if rec.get("status") == "error":
        return [TextContent(type="text", text=f"Task failed: {rec.get('error')}")]
    pr = rec.get("progress")
    prog = ""
    if pr and pr.get("max"):
        prog = f" Progress: {pr['value']}/{pr['max']} ({int(pr['value'] * 100 / pr['max'])}%), phase {rec.get('phase', 1)}/2."
    return [TextContent(type="text",
            text=f"Still rendering (job_id={job_id}).{prog} Call check_image again.")]


_GENERATE_DESC = """Generate a video from a start image + text prompt (Wan 2.2 I2V, two-phase \
High/Low-noise) on the remote PC. Videos take several minutes, so this returns a job_id — \
then poll check_image with it until the mp4 arrives.

RESOLUTION RULES (mandatory): if the user's request does not mention the aspect ratio \
(16:9 / 9:16) OR the quality (480p / 720p), ASK the user for the missing ones.
Vertical video (9:16) is 720p only (720x1280); 480p is landscape-only (832x480). \
BEFORE calling this tool — do not guess. 9:16 720p = 720x1280 portrait, 16:9 720p = \
1280x720 landscape. 720p is much slower; 480p is the safe default on this GPU.

length: number of GENERATED frames, ALWAYS counted at 16 fps (81 ≈ 5 s, cap 121 ≈ 7.5 s): \
length = duration_seconds × 16. The fps parameter is PLAYBACK-ONLY (interpolation) and \
must NOT be used in this calculation. If the requested duration exceeds ~7.5 s, use \
length=121 (the maximum), render, and tell the user the clip came out at maximum length."""


@app.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="generate_video",
            description=_GENERATE_DESC,
            inputSchema={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "Motion/scene description, in English, detailed "
                                       "(what happens and how the camera moves).",
                    },
                    "image": {
                        "type": "string",
                        "description": "Absolute path of the LOCAL start-image file "
                                       "(first frame).",
                    },
                    "resolution": {
                        "type": "string",
                        "enum": ["480p", "720p"],
                        "description": "Video quality. If the user never said it — ASK, "
                                       "don't guess.",
                    },
                    "aspect": {
                        "type": "string",
                        "enum": ["16:9", "9:16"],
                        "description": "Aspect ratio. If the user never said it — ASK, "
                                       "don't guess.",
                    },
                    "length": {
                        "type": "integer",
                        "minimum": 17,
                        "maximum": 121,
                        "description": "GENERATED frames, always counted at 16 fps: "
                                       "duration_seconds × 16 (81 ≈ 5 s, max 121 ≈ 7.5 s). "
                                       "fps does NOT change this math — it is playback "
                                       "interpolation only. Default 81.",
                        "default": 81,
                    },
                    "seed": {
                        "type": "integer",
                        "description": "Optional: fix the seed to reproduce or iterate "
                                       "on a previous result. Default: random.",
                    },
                    "fps": {
                        "type": "integer",
                        "enum": [16, 32],
                        "description": "Playback fps. Wan generates 16 fps natively; "
                                       "32 = RIFE x2 frame interpolation (smoother, "
                                       "no new generative detail). Does NOT affect "
                                       "length. Default 16. If the user asks for "
                                       "24-30 fps, use 32.",
                        "default": 16,
                    },
                },
                "required": ["prompt", "image", "resolution", "aspect"],
            },
        ),
        Tool(
            name="check_image",
            description="Check a pending video generation job and return the result when "
                        "ready. Call with the job_id returned by generate_video. Waits up "
                        "to ~30 s per call; videos take minutes, so call check_image again "
                        "and again until the 'Video ready:' line arrives. IMPORTANT: never "
                        "end your turn while the job is still rendering — a reply like "
                        "'Task accepted' or 'Rendering 0%…' WITHOUT a new check_image call "
                        "is forbidden. If still rendering, you MAY include a one-line "
                        "progress note (e.g. 'Rendering 40%…') but ONLY together with the "
                        "next check_image call.",
            inputSchema={
                "type": "object",
                "properties": {
                    "job_id": {
                        "type": "string",
                        "description": "Job id returned by generate_video.",
                    },
                    "wait": {
                        "type": "integer",
                        "description": "Max seconds to wait in this call. Default 30.",
                        "default": 30,
                    },
                },
                "required": ["job_id"],
            },
        ),
    ]


@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list:
    if name == "generate_video":
        prompt = arguments["prompt"]
        image_path = arguments["image"]
        if not os.path.isfile(image_path):
            return [TextContent(type="text",
                    text=f"Start image not found: {image_path}. Pass an absolute path of "
                         f"a local file (see list_images / list_results).")]
        res = arguments["resolution"]
        asp = arguments["aspect"]
        if res not in SIZES or asp not in SIZES[res]:
            return [TextContent(type="text",
                    text=f"Unknown resolution/aspect: {res} {asp}. "
                         f"Supported: 480p 16:9, 720p 16:9, 720p 9:16. NOTE: vertical (9:16) exists only in 720p — 480p portrait is not a native Wan bucket and produces blotchy backgrounds; if the user asks for vertical 480p, use 720p 9:16 and say why.")]
        width, height = SIZES[res][asp]
        length = int(arguments.get("length", DEFAULT_LENGTH))
        length = max(17, min(length, MAX_LENGTH))
        # длина кратна 4 (4-step lightning: шаги 0-2 / 2-4 по кадрам латента)
        length -= length % 4
        seed = arguments.get("seed")
        fps = int(arguments.get("fps", 16))
        if fps not in (16, 32):
            return [TextContent(type="text",
                    text=f"Unsupported fps: {fps}. Use 16 (native) or 32 (RIFE x2 interpolation).")]
        job_id = f"vid_{random.randint(0, 10**8)}"
        jobs[job_id] = {"status": "queued", "phase": 1}
        loop = asyncio.get_event_loop()
        threading.Thread(target=_run_video_job,
                         args=(image_path, prompt, width, height, length, seed, job_id, fps),
                         daemon=True).start()

        deadline = time.time() + FAST_WAIT
        while time.time() < deadline:
            await asyncio.sleep(POLL_INTERVAL)
            if jobs[job_id]["status"] != "queued":
                return _content_for_result(jobs[job_id])
        return [TextContent(type="text",
                text=f"Video is rendering on the remote PC (job_id={job_id}). "
                     f"Call check_image with this job_id until it returns 'Video ready:'.")]

    if name == "check_image":
        job_id = arguments["job_id"]
        if job_id not in jobs:
            return _foreign_check(job_id, wait=arguments.get("wait", CHECK_WAIT_INLINE))
        deadline = time.time() + min(int(arguments.get("wait", CHECK_WAIT_INLINE)),
                                     CHECK_WAIT_INLINE)
        while time.time() < deadline:
            await asyncio.sleep(POLL_INTERVAL)
            if jobs[job_id]["status"] != "queued":
                return _content_for_result(jobs[job_id])
        return [TextContent(type="text",
                text=f"Still rendering (job_id={job_id}).{_progress_note(jobs[job_id])} "
                     f"Call check_image again.")]

    raise ValueError(f"Unknown tool: {name}")


async def main():
    threading.Thread(target=_ws_listen_loop, daemon=True).start()
    async with stdio_server() as (read, write):
        await app.run(read, write, app.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
