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
import base64
import asyncio
import json
import os
import random
import re
import threading
import time
import subprocess
import tempfile
import urllib.parse
import urllib.request
import uuid

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import ImageContent, TextContent, Tool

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
# audio_tools HTTP-сервис на PC (F5-TTS + MusicGen, отдельный процесс, порт 8199)
def _audio_url():
    v = os.environ.get("COMFY_AUDIO_URL")
    if not (v or "").strip():
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "local.env")) as fh:
                for line in fh:
                    line = line.strip()
                    if line.startswith("COMFY_AUDIO_URL="):
                        v = line.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            pass
    return (v or "").strip() or (PC.rsplit(":", 1)[0] + ":8199")


AUDIO_URL = _audio_url()
_SRC_DIR = os.path.dirname(os.path.abspath(__file__))
WF_PART1 = os.path.join(_SRC_DIR, "video_wan22_i2v_part1.json")
WF_PART2 = os.path.join(_SRC_DIR, "video_wan22_i2v_part2.json")
WF_UPSCALE = os.path.join(_SRC_DIR, "video_seedvr2_upscale.json")
WF_FLF2V_P1 = os.path.join(_SRC_DIR, "video_wan22_flf2v_part1.json")
WF_FLF2V_P2 = os.path.join(_SRC_DIR, "video_wan22_flf2v_part2.json")
WF_LIPSYNC = os.path.join(_SRC_DIR, "video_lipsync_latentsync.json")
WF_SFX = os.path.join(_SRC_DIR, "audio_sfx_stable_audio.json")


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
# ВИДЕО: проверки длиннее фото-серверов (рендер минут), но ЖЁСТКИЙ потолок —
# таймаут tool-вызова клиента: LM Studio убивает вызов на ~60 с, поэтому
# дефолт 45 с, не больше. env COMFY_CHECK_WAIT переопределяет.
CHECK_WAIT_INLINE = _cfg_int("COMFY_CHECK_WAIT", 45)  # один вызов check_image (сек)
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


def _upload_audio(path):
    """Заливает аудио в ComfyUI input (для LoadAudio)."""
    boundary = uuid.uuid4().hex
    name = f"aud_{uuid.uuid4().hex[:8]}_{os.path.basename(path)}"
    with open(path, "rb") as fh:
        data = fh.read()
    body = (
        ("--%s\r\nContent-Disposition: form-data; name=\"image\"; "
         "filename=\"%s\"\r\nContent-Type: audio/wav\r\n\r\n"
         % (boundary, name)).encode()
        + data
        + ("\r\n--%s\r\nContent-Disposition: form-data; name=\"overwrite\"\r\n\r\n"
           "true\r\n--%s--\r\n" % (boundary, boundary)).encode()
    )
    req = urllib.request.Request(
        f"{PC}/upload/image", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    json.loads(urllib.request.urlopen(req, timeout=300).read())
    return name


def _upload_video(path):
    """Заливает видео в ComfyUI input (для LoadVideo)."""
    boundary = uuid.uuid4().hex
    name = f"ups_{uuid.uuid4().hex[:8]}_{os.path.basename(path)}"
    with open(path, "rb") as fh:
        data = fh.read()
    body = (
        ("--%s\r\nContent-Disposition: form-data; name=\"image\"; "
         "filename=\"%s\"\r\nContent-Type: video/mp4\r\n\r\n"
         % (boundary, name)).encode()
        + data
        + ("\r\n--%s\r\nContent-Disposition: form-data; name=\"overwrite\"\r\n\r\n"
           "true\r\n--%s--\r\n" % (boundary, boundary)).encode()
    )
    req = urllib.request.Request(
        f"{PC}/upload/image", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    json.loads(urllib.request.urlopen(req, timeout=300).read())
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


def _fetch_output_video(pid, out_node=None):
    """Generic: ищет файл в outputs задачи (SaveVideo/SaveImage/VHS — что угодно)."""
    hist = _history(pid)
    if pid not in hist:
        return None
    for nid, o in hist[pid].get("outputs", {}).items():
        if not isinstance(o, dict):
            continue
        for key in ("gifs", "images", "videos"):
            for g in o.get(key, []) or []:
                # LoadVideo тоже пишет "images" (с type=input) — берём только выходы
                if g.get("type") != "output":
                    continue
                if not str(g.get("filename", "")).lower().endswith((".mp4", ".webm")):
                    continue
                params = urllib.parse.urlencode({
                    "filename": g["filename"], "subfolder": g["subfolder"],
                    "type": g["type"]})
                data = urllib.request.urlopen(f"{PC}/view?{params}", timeout=600).read()
                os.makedirs(OUTPUT_DIR, exist_ok=True)
                out = os.path.join(OUTPUT_DIR, g["filename"])
                with open(out, "wb") as fh:
                    fh.write(data)
                return out
    return None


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


def _last_frame_png(mp4_path, png_path):
    """Последний кадр сегмента -> png (стартовое изображение следующего)."""
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-sseof", "-0.1",
         "-i", mp4_path, "-frames:v", "1", png_path],
        check=True)
    return png_path


def _concat_mp4(parts, out_path, fade=0.0):
    """Склейка сегментов. fade>0 — кроссфейд на стыках (xfade, перекодирует);
    скрывает перезапуск движения между независимо сгенерёнными сегментами.
    fade=0 — мгновенный stream copy (части должны совпадать по параметрам)."""
    if fade <= 0 or len(parts) < 2:
        lst = out_path + ".list"
        with open(lst, "w") as fh:
            for p in parts:
                fh.write(f"file '{p}'\n")
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
             "-i", lst, "-c", "copy", out_path],
            check=True)
        os.remove(lst)
        return out_path
    # xfade: смещения считаются от длительностей частей (минус фейды на стыках)
    durs = []
    for p in parts:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", p], capture_output=True, text=True, check=True)
        durs.append(float(out.stdout.strip()))
    inputs = []
    for p in parts:
        inputs += ["-i", p]
    filters, offset, acc = [], 0.0, 0.0
    for i in range(len(parts) - 1):
        acc += durs[i]
        if i > 0:
            acc -= fade * i
        offset = acc - fade
        out_lbl = f"v{i}" if i < len(parts) - 2 else "vout"
        a_out = f"a{i}" if i < len(parts) - 2 else "aout"
        filters.append(
            f"[{i if i == 0 else f'v{i - 1}'}:v][{i + 1}:v]"
            f"xfade=transition=fade:duration={fade}:offset={offset:.3f}[{out_lbl}]")
    fc = ";".join(filters)
    cmd = ["ffmpeg", "-y", "-loglevel", "error"] + inputs + [
        "-filter_complex", fc, "-map", "[vout]", "-c:v", "libx264",
        "-crf", "18", "-pix_fmt", "yuv420p", "-preset", "fast"]
    if len(parts) > 2:
        cmd[cmd.index("-map") + 1] = "[vout]"
    # аудио у сегментов генерации обычно нет; если есть у всех — можно добавить,
    # для простоты v1 склеивает только видео при кроссфейде
    cmd.append(out_path)
    subprocess.run(cmd, check=True)
    return out_path


def _plan_segments(seconds, fps):
    """(сегменты, кадров на сегмент): 120 кадров = 7.5 c генерации на сегмент."""
    total = int(seconds) * 16
    seg_len = 120
    segs = max(1, -(-total // seg_len))
    return segs, seg_len


def _run_video_job(image_path, prompt, width, height, length, seed, job_id,
                   fps=16, seconds=None, end_image_path=None):
    """Фоновый воркер: Part 1 -> кэш латента -> Part 2 -> mp4."""
    # seconds -> цепочка сегментов по 120 кадров (7.5 c) со склейкой;
    # одиночный клип (seconds<=7) идёт старым путём без ffmpeg
    if seconds is not None and seconds > 7:
        seg_total, seg_len = _plan_segments(seconds, fps)
    else:
        seg_total, seg_len = 1, length
    cache_suffix = f"wan22_{job_id}"
    try:
        seed = int(seed) if seed is not None else random.randint(0, 2 ** 32)
        deadline = time.time() + JOB_DEADLINE + seg_total * 900
        parts = []
        cur_image = image_path
        for seg in range(1, seg_total + 1):
            jobs[job_id]["segment"] = seg
            if seg > 1:
                # старт следующего сегмента = последний кадр предыдущего
                cur_image = _last_frame_png(
                    parts[-1],
                    os.path.join(OUTPUT_DIR, f"{job_id}_seg{seg - 1}_last.png"))
            remote_name = _upload_image(cur_image)
            common = {
                "13": {"text": prompt},
                "14": {"image": remote_name},
                "33": {"width": width, "height": height},
                "10": {"length": seg_len},
                "81": {},  # clip_name уже в workflow-файле; узел оставлен для явности
            }
            wf1, wf2 = WF_PART1, WF_PART2
            if end_image_path:
                # FLF2V только в ПОСЛЕДНЕМ сегменте цепочки (или в одиночном клипе):
                # промежуточные сегменты продолжаются с последних кадров соседей,
                # иначе действие зацикливается к старту каждого куска
                if seg == seg_total:
                    end_remote = _upload_image(end_image_path)
                    wf1, wf2 = WF_FLF2V_P1, WF_FLF2V_P2
                    common["16"] = {"image": end_remote}
                    common["10"] = {"length": seg_len, "width": width, "height": height}

            # --- Part 1: High-noise, шаги 0-2, кэш латента ---
            jobs[job_id]["phase"] = 1
            suf = f"{cache_suffix}_{seg}"
            pid1 = _submit(wf1, dict(common, **{
                "3": {"noise_seed": seed},
                "73": {"latent_suffix": suf},
            }))
            jobs[job_id]["prompt_id"] = pid1
            jobstore.put(job_id, {"status": "queued", "phase": 1, "prompt_id": pid1,
                                  "seed": seed, "prompt": prompt,
                                  "segment": seg, "segments": seg_total})
            _wait_phase(pid1, job_id, deadline)

            # --- Part 2: Low-noise, шаги 2-4, декод, mp4 ---
            jobs[job_id]["phase"] = 2
            cache_opt = _resolve_cache_option(suf)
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
            pid2 = _submit(wf2, dict(common, **{
                "76": {"latent": cache_opt},
                "59": p2_out,
            }), extra_nodes=p2_extra)
            jobs[job_id]["prompt_id"] = pid2
            jobstore.put(job_id, {"status": "queued", "phase": 2, "prompt_id": pid2,
                                  "seed": seed, "prompt": prompt,
                                  "segment": seg, "segments": seg_total})
            _wait_phase(pid2, job_id, deadline)

            path = _fetch_video(pid2)
            if not path:
                raise RuntimeError("no mp4 in ComfyUI outputs")
            parts.append(path)

        if len(parts) == 1:
            final = parts[0]
        else:
            final = os.path.join(OUTPUT_DIR, f"comfy_video_chain_{job_id}.mp4")
            # жёсткая склейка без кроссфейда: кадры на стыке идентичны, а фаза
            # движения разная — dissolve проявляет разрыв сильнее резкой склейки
            # (проверено пользователем); xfade остался в _concat_mp4 как опция
            _concat_mp4(parts, final)
        jobs[job_id] = {"status": "done", "path": final, "seed": seed,
                        "segments": seg_total}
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


def _run_upscale_job(video_path, multiplier, job_id):
    try:
        remote = _upload_video(video_path)
        seed = random.randint(0, 2 ** 32)
        pid = _submit(WF_UPSCALE, {
            "1": {"file": remote},
            # DYNAMICCOMBO_V3: суб-параметры передаются ПЛОСКО ключами через точку
            # ("resize_type.multiplier") — иначе execute() не получает аргументы
            "3": {"resize_type.multiplier": float(multiplier)},
            "10": {"seed": seed},
        })
        jobs[job_id]["prompt_id"] = pid
        jobstore.put(job_id, {"status": "queued", "prompt_id": pid, "seed": seed,
                              "prompt": f"upscale x{multiplier}: {video_path}",
                              "kind": "video_upscale"})
        _wait_phase(pid, job_id, time.time() + JOB_DEADLINE * 4)
        path = _fetch_output_video(pid)
        if not path:
            raise RuntimeError("no upscaled mp4 in ComfyUI outputs")
        jobs[job_id] = {"status": "done", "path": path, "seed": seed}
        jobstore.put(job_id, jobs[job_id])
    except Exception as e:
        jobs[job_id] = {"status": "error", "error": str(e)}
        jobstore.put(job_id, jobs[job_id])


SSH_TARGET = os.environ.get("COMFY_SSH_TARGET", "Mike@192.168.1.218")
SSH_KEY = os.path.expanduser(os.environ.get(
    "COMFY_SSH_KEY", "~/.ssh/id_ed25519"))
PC_TTS_DIR = os.environ.get("COMFY_TTS_DIR", "C:/Users/Mike/tts_models")


def _ssh_run(cmd, timeout=300):
    r = subprocess.run(
        ["ssh", "-i", SSH_KEY, "-o", "ConnectTimeout=15",
         "-o", "StrictHostKeyChecking=accept-new", SSH_TARGET, cmd],
        capture_output=True, text=True, timeout=timeout, errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"PC command failed: {r.stderr[-300:]}")
    return r.stdout


def _scp_put(local, pc_path):
    """Локальный файл -> PC (хост добавляется к PC-пути автоматически)."""
    if SSH_TARGET not in pc_path:
        pc_path = f"{SSH_TARGET}:{pc_path}"
    subprocess.run(
        ["scp", "-i", SSH_KEY, "-o", "ConnectTimeout=15",
         "-o", "StrictHostKeyChecking=accept-new", local, pc_path],
        check=True, timeout=300)


def _scp_get(pc_path, local):
    """PC-файл -> локальный (хост добавляется к PC-пути)."""
    if SSH_TARGET not in pc_path:
        pc_path = f"{SSH_TARGET}:{pc_path}"
    subprocess.run(
        ["scp", "-i", SSH_KEY, "-o", "ConnectTimeout=15",
         "-o", "StrictHostKeyChecking=accept-new", pc_path, local],
        check=True, timeout=300)


def _pc_audio(mode, params, out_name):
    """Генерация аудио на PC по SSH: req JSON -> audio_tools.py json -> wav.
    Синхронно; работает без ComfyUI и без HTTP-сервиса."""
    rid = uuid.uuid4().hex[:10]
    pc_req = f"{PC_TTS_DIR}/req_{rid}.json"
    pc_out = f"{PC_TTS_DIR}/out_{rid}.wav"
    req_path = os.path.join(tempfile.gettempdir(), f"audio_req_{rid}.json")
    with open(req_path, "w", encoding="utf-8") as fh:
        json.dump({"mode": mode, "out": pc_out, **params}, fh,
                  ensure_ascii=False)
    _scp_put(req_path, pc_req)
    py = PC_TTS_DIR.replace("/Mike/", "/Mike/AppData/Local/Comfy-Desktop/"
                            "ComfyUI-Installs/ComfyUI/ComfyUI/.venv/Scripts/") \
        if False else ("C:/Users/Mike/AppData/Local/Comfy-Desktop/"
                       "ComfyUI-Installs/ComfyUI/ComfyUI/.venv/Scripts/python.exe")
    _ssh_run(f'"{py}" "{PC_TTS_DIR}/audio_tools.py" json --req "{pc_req}"',
             timeout=600)
    local = os.path.join(OUTPUT_DIR, out_name)
    _scp_get(pc_out, local)
    try:
        os.remove(req_path)
    except OSError:
        pass
    return local


def _post_audio(endpoint, payload, out_path):
    """POST JSON на audio_tools-сервис PC, ответ (wav-байты) -> файл."""
    req = urllib.request.Request(
        f"{AUDIO_URL}/{endpoint}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    try:
        resp = urllib.request.urlopen(req, timeout=300)
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode()).get("error", "")
        except Exception:
            msg = f"HTTP {e.code}"
        raise RuntimeError(f"audio service: {msg}") from None
    ctype = resp.headers.get("Content-Type", "")
    data = resp.read()
    if "audio" not in ctype and data[:2] != b"RI":
        # сервис вернул JSON с ошибкой вместо аудио
        raise RuntimeError("audio service returned no audio: " +
                           data.decode(errors="replace")[:200])
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "wb") as fh:
        fh.write(data)
    return out_path


def _fetch_output_audio(pid):
    """Аудио-результат задачи (SaveAudio пишет 'audios' с flac)."""
    hist = _history(pid)
    if pid not in hist:
        return None
    for nid, o in hist[pid].get("outputs", {}).items():
        if not isinstance(o, dict):
            continue
        for g in (o.get("audios") or []) + (o.get("audio") or []):
            if not isinstance(g, dict):
                continue
            params = urllib.parse.urlencode({
                "filename": g["filename"], "subfolder": g["subfolder"],
                "type": g["type"]})
            data = urllib.request.urlopen(f"{PC}/view?{params}", timeout=300).read()
            os.makedirs(OUTPUT_DIR, exist_ok=True)
            out = os.path.join(OUTPUT_DIR, g["filename"])
            with open(out, "wb") as fh:
                fh.write(data)
            return out
    return None


SFX_ATTEMPTS = 3            # попыток, если результат — гул/тишина
_SFX_RUMBLE_HZ = 150        # центр спектра ниже — инфранизкий гул, не звук
_SFX_QUIET_DB = -45.0       # медианный уровень ниже — почти тишина


def _sfx_features(path):
    """{rms_db, centroid_hz} по громкой части файла; None, если не разобралось."""
    try:
        import numpy as np
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-ac", "1",
                            "-ar", "22050", "-f", "f32le", "-"],
                           capture_output=True, timeout=120)
        x = np.frombuffer(r.stdout, dtype=np.float32)
        n = 2048
        if len(x) < n:
            return None
        frames = np.lib.stride_tricks.sliding_window_view(x, n)[::512] * np.hanning(n)
        rms_db = 20 * np.log10(np.sqrt((frames ** 2).mean(axis=1)) + 1e-9)
        p = (np.abs(np.fft.rfft(frames, axis=1)) + 1e-9) ** 2
        cen = (p * np.arange(p.shape[1])).sum(axis=1) / p.sum(axis=1) * 22050 / n
        loud = rms_db > rms_db.max() - 10
        audible = rms_db[rms_db > -90]
        if not len(audible):          # тишина ниже -90 дБ
            return {"rms_db": -99.0, "centroid_hz": 0}
        return {"rms_db": round(float(np.median(audible)), 1),
                "centroid_hz": round(float(np.median(cen[loud])))}
    except Exception:
        return None


def _sfx_is_rumble(f):
    """True = результат не звук, а гул/тишина (см. _SFX_*). None-признаки не мешают."""
    if not f:
        return False
    return f["centroid_hz"] < _SFX_RUMBLE_HZ or f["rms_db"] < _SFX_QUIET_DB


_RU_VOWELS = "аеёиоуыэюяАЕЁИОУЫЭЮЯ"
_STRESS_APOS = re.compile(r"(['’`´])")
_STRESS_AFTER = re.compile(rf"([{_RU_VOWELS}])(['’`´])(?=[{_RU_VOWELS}])")
_STRESS_BEFORE = re.compile(r"(['’`´])(?=[аеёиоуыэюя])")


def _normalize_stress(text):
    """Ударение для русской F5: `+` СРАЗУ ПЕРЕД ударной гласной (молок+о). LLM часто
    пишет апострофами (молок'о / мол'око) — модель их ударением не считает и начинает
    коверкать слова. Чат-модель пишет апострофами — приводим их к `+`:
      после гласной  зам'ок  -> зам+ок
      перед гласной  'молоко -> +молоко (только в русском тексте)
    Апострофы, не похожие на ударение (don't, rock 'n' roll), не трогаются."""
    if not text or not _STRESS_APOS.search(text):
        return text
    if re.search(r"[А-Яа-яЁё]", text):
        text = _STRESS_BEFORE.sub("+", text)
    text = _STRESS_AFTER.sub(r"+\1", text)
    return text


def _sfx_unlink(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _sfx_normalize(path):
    """Привести громкость к нормальному уровню (loudnorm, in place)."""
    tmp = path + ".norm.flac"
    r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", path, "-af",
                        "loudnorm=I=-18:TP=-2:LRA=11", "-c:a", "flac", tmp],
                       capture_output=True, timeout=120)
    if r.returncode == 0 and os.path.getsize(tmp) > 200:
        os.replace(tmp, path)
    else:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _run_sfx_job(prompt, seconds, job_id):
    """Stable Audio Open даёт очень разный результат от сида: длинный описательный
    промпт часто превращается в тихий инфранизкий гул. Поэтому: несколько попыток,
    гул отбраковывается, хороший результат нормализуется по громкости."""
    seed = random.randint(0, 2 ** 32)
    best = None   # (score, path, seed, features)
    note = None
    try:
        for attempt in range(1, SFX_ATTEMPTS + 1):
            prefix = f"SFX_{job_id}"
            pid = _submit(WF_SFX, {
                "2": {"text": prompt},
                "4": {"seconds_total": int(seconds)},
                "5": {"seconds": int(seconds)},
                "6": {"seed": seed},
                "8": {"filename_prefix": prefix},
            })
            jobs[job_id]["prompt_id"] = pid
            jobstore.put(job_id, {"status": "queued", "prompt_id": pid, "seed": seed,
                                  "prompt": prompt, "kind": "sfx"})
            _wait_phase(pid, job_id, time.time() + JOB_DEADLINE)
            path = _fetch_output_audio(pid)
            if not path:
                raise RuntimeError("no audio file in ComfyUI outputs")
            feats = _sfx_features(path)
            rumble = _sfx_is_rumble(feats)
            score = (min(feats["centroid_hz"], 2000) + max(feats["rms_db"], -60) * 20) \
                if feats else 1e9
            if not rumble:
                if best:
                    _sfx_unlink(best[1])
                _sfx_normalize(path)
                jobs[job_id] = {"status": "done", "path": path, "seed": seed, "attempt": attempt}
                jobstore.put(job_id, jobs[job_id])
                return
            if best is None or score > best[0]:
                if best:
                    _sfx_unlink(best[1])
                best = (score, path, seed, feats)
            else:
                _sfx_unlink(path)
            seed = random.randint(0, 2 ** 32)
        note = (f"WARNING: after {SFX_ATTEMPTS} attempts the result still looks like a "
                f"low rumble/silence. Use a SHORT prompt naming ONE concrete sound "
                f"(e.g. 'giggling women, laughter', 'door creak'), one call per sound.")
        jobs[job_id] = {"status": "done", "path": best[1], "seed": best[2],
                        "attempt": SFX_ATTEMPTS, "note": note}
        jobstore.put(job_id, jobs[job_id])
    except Exception as e:
        if best:
            _sfx_unlink(best[1])
        jobs[job_id] = {"status": "error", "error": str(e)}
        jobstore.put(job_id, jobs[job_id])


def _run_lipsync_job(video_path, audio_path, lips_expression, steps, job_id):
    try:
        remote_video = _upload_video(video_path)
        remote_audio = _upload_audio(audio_path)
        seed = random.randint(0, 2 ** 32)
        pid = _submit(WF_LIPSYNC, {
            "1": {"file": remote_video},
            "3": {"audio": remote_audio},
            "4": {"seed": seed, "lips_expression": float(lips_expression),
                  "inference_steps": int(steps)},
        })
        jobs[job_id]["prompt_id"] = pid
        jobstore.put(job_id, {"status": "queued", "prompt_id": pid, "seed": seed,
                              "prompt": f"lip_sync: {video_path} + {audio_path}",
                              "kind": "lip_sync"})
        _wait_phase(pid, job_id, time.time() + JOB_DEADLINE * 4)
        path = _fetch_output_video(pid)
        if not path:
            raise RuntimeError("no lip-synced mp4 in ComfyUI outputs")
        jobs[job_id] = {"status": "done", "path": path, "seed": seed}
        jobstore.put(job_id, jobs[job_id])
    except Exception as e:
        jobs[job_id] = {"status": "error", "error": str(e)}
        jobstore.put(job_id, jobs[job_id])


_PHASE_DESC = {
    1: "High-noise pass (draft motion)",
    2: "Low-noise pass (detail + mp4 encode) — final phase",
}


def _tail_b64(wav_path, tail_seconds=12):
    """Последние tail_seconds секунд трека -> base64 (промпт для music_continue)."""
    tail = wav_path + f".tail{tail_seconds}.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-sseof", f"-{tail_seconds}",
         "-i", wav_path, "-vn", tail], check=True)
    with open(tail, "rb") as fh:
        data = fh.read()
    os.remove(tail)
    import base64
    return base64.b64encode(data).decode()


def _wav_duration(path):
    return _video_duration(path) or 0.0


def _run_music_chain_job(prompt, total_seconds, job_id, continue_from=None):
    """Цельная мелодия длиннее 30 с: /music -> /music_continue по хвосту,
    каждый ответ уже сшит с предыдущим куском. Итог подрезается до total."""
    try:
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        # реестр — СРАЗУ, до первого рендера: если процесс умрёт в первые 1-2 мин
        # (LM Studio убивает «простаивающие» серверы), check_image хоть ответит
        # «задача потеряна», а не «Unknown job_id»
        jobstore.put(job_id, {"status": "queued", "kind": "music_chain",
                              "prompt": prompt, "part": 0})
        cur = os.path.join(OUTPUT_DIR, f"music_{job_id}_p1.wav")
        if continue_from:
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i",
                            continue_from, "-vn", cur], check=True)
        else:
            _pc_audio("music", {"prompt": prompt,
                                "seconds": min(30, total_seconds)},
                      os.path.basename(cur))
        jobs[job_id]["done_part"] = _wav_duration(cur)
        jobstore.put(job_id, {"status": "queued", "kind": "music_chain",
                              "prompt": prompt, "part": 1})
        part = 1
        while _wav_duration(cur) < total_seconds - 0.5:
            part += 1
            nxt = os.path.join(OUTPUT_DIR, f"music_{job_id}_p{part}.wav")
            _pc_audio("music_continue",
                      {"audio_b64": _tail_b64(cur, 12),
                       "seconds": min(30, int(total_seconds - _wav_duration(cur)) + 2)},
                      os.path.basename(nxt))
            # ответ сервиса = хвост-промпт + продолжение; склеиваем целиком
            merged = os.path.join(OUTPUT_DIR, f"music_{job_id}_m{part}.wav")
            lst = merged + ".list"
            with open(lst, "w") as fh:
                fh.write(f"file '{cur}'\nfile '{nxt}'\n")
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
                 "-i", lst, "-c", "copy", merged], check=True)
            os.remove(lst)
            os.remove(nxt)
            old = cur
            cur = merged
            if old.endswith(f"music_{job_id}_p1.wav") is False and os.path.exists(old):
                os.remove(old)
            jobs[job_id]["done_part"] = _wav_duration(cur)
            jobstore.put(job_id, {"status": "queued", "kind": "music_chain",
                                  "prompt": prompt, "part": part})
        # подрезка до точной длительности
        if abs(_wav_duration(cur) - total_seconds) > 1.0:
            trimmed = os.path.join(OUTPUT_DIR, f"music_{job_id}_final.wav")
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", cur,
                            "-t", str(total_seconds), "-c", "copy", trimmed],
                           check=True)
            cur = trimmed
        jobs[job_id] = {"status": "done", "path": cur,
                        "prompt": f"music chain {total_seconds}s"}
        jobstore.put(job_id, jobs[job_id])
    except Exception as e:
        jobs[job_id] = {"status": "error", "error": str(e)}
        jobstore.put(job_id, jobs[job_id])


def _progress_note(job):
    seg = f", segment {job['segment']}/{job['segments']}" \
        if job.get("segments") and job["segments"] > 1 else ""
    phase = job.get("phase", 1)
    desc = _PHASE_DESC.get(phase, "")
    pid = job.get("prompt_id")
    pr = job.get("progress") or (ws_progress.get(pid) if pid else None)
    parts = []
    if pr and pr.get("max"):
        parts.append(f"steps {pr['value']}/{pr['max']}")
    if desc:
        parts.append(desc)
    if seg:
        parts.append(seg.lstrip(", "))
    if not parts:
        return ""
    return " Progress: " + ", ".join(parts) + "."


def _content_for_result(job):
    if job["status"] == "done":
        seg = f"\nSegments: {job['segments']}" \
            if job.get("segments", 1) > 1 else ""
        item = "Audio ready" if job["path"].endswith((".flac", ".wav", ".m4a")) \
            else "Video ready"
        attempt = f"\nAttempt: {job['attempt']} of {SFX_ATTEMPTS}" if job.get("attempt") else ""
        note = f"\n{job['note']}" if job.get("note") else ""
        return [TextContent(type="text",
                text=f"{item}: {job['path']}\nSeed: {job.get('seed')}{seg}{attempt}{note}")]
    return [TextContent(type="text", text=f"Video generation failed: {job['error']}")]


_VIDEO_KINDS = ("video", "sfx", "lip_sync", "video_upscale", None)


def _foreign_check(job_id, wait=20):
    """check_image чужой задачи через общий jobstore. Маршрутизатор LM Studio
    может прислать сюда и ФОТО-задачу — тогда отвечаем как фото-сервер:
    инлайн-картинка по готовности и прогресс без видео-фаз."""
    rec = jobstore.poll(job_id, wait=max(int(wait), 1))
    if rec is None:
        return [TextContent(type="text",
                text=f"Unknown job_id: {job_id}. It may belong to a restarted session — "
                     f"start a new task.")]
    kind = rec.get("kind")
    status = rec.get("status")
    path = rec.get("path", "")

    # --- не видео/аудио (фото/правки/3D): отвечаем в стиле фото-серверов.
    # Маршрутизируем по РАСШИРЕНИЮ результата, а не только по kind: у задач чужих
    # клиентов kind может быть None (он входит в _VIDEO_KINDS ради активных задач
    # без пути), и раньше такая фото-задача отвечала «Video ready: …png».
    if not path.endswith((".mp4", ".flac", ".wav", ".m4a")) and (
            kind not in _VIDEO_KINDS
            or (kind is None and path.lower().endswith(
                (".png", ".jpg", ".jpeg", ".webp", ".glb", ".stl", ".obj", ".ply")))):
        if status == "done":
            if os.path.isfile(path) and path.lower().endswith(
                    (".png", ".jpg", ".jpeg", ".webp")):
                mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg",
                        "webp": "image/webp"}.get(path.rsplit(".", 1)[-1].lower(),
                                                  "image/png")
                with open(path, "rb") as fh:
                    data = fh.read()
                seed_note = f"\nSeed: {rec.get('seed')}" if rec.get("seed") is not None else ""
                return [ImageContent(type="image",
                                     data=base64.b64encode(data).decode(),
                                     mimeType=mime),
                        TextContent(type="text",
                                    text=f"Image ready: {path}{seed_note}")]
            return [TextContent(type="text", text=f"3D preview: {path}"
                                if path.lower().endswith((".glb", ".stl", ".obj", ".ply"))
                                else f"Image ready: {path}")]
        if status == "error":
            return [TextContent(type="text", text=f"Task failed: {rec.get('error')}")]
        pr = rec.get("progress")
        prog = ""
        if pr and pr.get("max"):
            prog = f" Progress: {pr['value']}/{pr['max']} steps."
        return [TextContent(type="text",
                text=f"Still rendering (job_id={job_id}).{prog} Call check_image again.")]

    # --- видео/аудио задачи ---
    if status == "done":
        seg = f"\nSegments: {rec['segments']}" \
            if rec.get("segments", 1) > 1 else ""
        item = "Audio ready" if path.endswith((".flac", ".wav", ".m4a")) \
            else "Video ready"
        return [TextContent(type="text",
                text=f"{item}: {path}\nSeed: {rec.get('seed')}{seg}")]
    if status == "error":
        return [TextContent(type="text", text=f"Task failed: {rec.get('error')}")]
    pr = rec.get("progress")
    phase = rec.get("phase")
    prog = ""
    if pr and pr.get("max"):
        prog = f" Progress: steps {pr['value']}/{pr['max']}"
        if phase in _PHASE_DESC:
            prog += f" — {_PHASE_DESC[phase]} (phase {phase}/2)"
        prog += "."
    # music_chain живёт в памяти процесса: если задача неизвестна локально (мы
    # после рестарта), а в реестре она давно не обновлялась — процесс умер вместе
    # с цепочкой, честно сообщаем о потере вместо вечного «Still rendering»
    if kind == "music_chain" and "prompt_id" not in rec and status == "queued" \
            and time.time() - rec.get("updated", 0) > 600:
        return [TextContent(type="text",
                text=f"Task lost: the server was restarted during the music chain "
                     f"(job_id={job_id}). Start the task again.")]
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

length: number of GENERATED frames for a single clip, ALWAYS counted at 16 fps (81 ≈ 5 s, \
cap 121 ≈ 7.5 s): length = duration_seconds × 16. The fps parameter is PLAYBACK-ONLY \
(interpolation) and must NOT be used in this calculation. For durations over ~7.5 s use \
`seconds` instead: the server chains ~7.5 s segments (each continues from the previous \
segment's last frame) and concatenates them into one mp4 — up to 30 s. Warn the user that \
chained renders take proportionally longer and may have slight motion seams between segments."""


def _convert_video(path, fmt, quality, max_width, max_height, fps):
    """ffmpeg-конвертация/ресайз; возвращает (новый_путь, заметка)."""
    if fmt is None and max_width is None and max_height is None and fps is None:
        return path, "unchanged (no target format/size/fps given)"
    base, ext = os.path.splitext(path)
    out = (base + f"_c.{fmt}") if fmt else (base + "_c.mp4")
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", path]
    vf = []
    # запятые внутри min() экранируются: это разделители аргументов фильтра
    if max_width and max_height:
        vf.append(f"scale=min({max_width}\,iw):min({max_height}\,ih):"
                  f"force_original_aspect_ratio=decrease")
    elif max_width:
        vf.append(f"scale=min({max_width}\,iw):-2")
    elif max_height:
        vf.append(f"scale=-2:min({max_height}\,ih)")
    if vf:
        cmd += ["-vf", ",".join(vf)]
    if fps:
        cmd += ["-r", str(int(fps))]
    if fmt == "webm":
        crf = max(10, min(40, int(45 - quality / 3)))
        cmd += ["-c:v", "libvpx-vp9", "-crf", str(crf), "-b:v", "0"]
    else:
        fmt = fmt or "mp4"
        crf = max(18, min(32, int(48 - quality / 3)))
        cmd += ["-c:v", "libx264", "-crf", str(crf), "-pix_fmt", "yuv420p"]
    cmd += ["-preset", "fast"]
    cmd.append(out)
    subprocess.run(cmd, check=True)
    return out, f"{os.path.getsize(out) // 1024}KB"


def _extract_frame(path, position="last", time=None, fmt="png"):
    """ffmpeg: вытащить кадр из видео. position 'first'|'last' или time (сек).
    last: -sseof -0.5 (последняя секунда) + select последнего кадра. -> путь PNG/JPG."""
    base = os.path.splitext(os.path.basename(path))[0]
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    stamp = f"{int(float(time) * 1000)}" if time is not None else position
    out = os.path.join(OUTPUT_DIR, f"frame_{base}_{stamp}.{fmt}")
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", path]
    if time is not None:
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-ss", str(float(time)), "-i", path]
        cmd += ["-frames:v", "1"]
    elif position == "first":
        cmd += ["-vf", "select=eq(n\\,0)", "-frames:v", "1"]
    else:   # last: декодируем последнюю секунду, -update 1 перезаписывает файл
        # каждым кадром — в файле остаётся САМЫЙ ПОСЛЕДНИЙ кадр видео
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-sseof", "-1", "-i", path,
               "-update", "1"]
    cmd += ["-q:v", "2"] if fmt == "jpg" else []
    cmd.append(out)
    subprocess.run(cmd, check=True)
    return out


def _add_audio(video, audio, start=0.0, volume=1.0, fade_out=0.0,
               loop_audio=False):
    """ffmpeg: положить аудио на видео (замена звуковой дорожки).
    start — задержка старта аудио внутри видео (сек); loop_audio зацикливает
    короткий трек на всю длину видео; fade_out — затухание в конце (сек)."""
    out = os.path.splitext(video)[0] + "_audio.mp4"
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    if loop_audio:
        cmd += ["-stream_loop", "-1"]
    cmd += ["-i", audio, "-i", video]
    af = []
    if start:
        af.append(f"adelay={int(float(start) * 1000)}:all=1")
    if volume is not None and float(volume) != 1.0:
        af.append(f"volume={float(volume)}")
    if fade_out:
        # фейд от конца КЛИПА: конец = start + длительность аудио (до -shortest)
        dur = _video_duration(audio)
        end = (start + (dur or 0)) or 0
        st = max(0.0, end - float(fade_out))
        af.append(f"afade=t=out:st={st:.2f}:d={float(fade_out)}")
    if af:
        cmd += ["-af", ",".join(af)]
    cmd += ["-map", "1:v:0", "-map", "0:a:0", "-shortest",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", out]
    subprocess.run(cmd, check=True)
    return out


def _video_duration(path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", path], capture_output=True, text=True, timeout=30)
        return float(out.stdout.strip())
    except Exception:
        return None


def _mix_audio(tracks, out_path):
    """ffmpeg: собрать несколько дорожек в одну (amix). tracks:
    [{path, start, volume, fade_out}] — старт в секундах от нуля микса."""
    inputs, filters = [], []
    for i, t in enumerate(tracks):
        inputs += ["-i", t["path"]]
        chain = []
        st = float(t.get("start", 0) or 0)
        if st:
            chain.append(f"adelay={int(st * 1000)}:all=1")
        vol = float(t.get("volume", 1.0))
        if vol != 1.0:
            chain.append(f"volume={vol}")
        fade = float(t.get("fade_out", 0) or 0)
        if fade:
            dur = _video_duration(t["path"]) or 0
            end = st + dur
            chain.append(f"afade=t=out:st={max(0.0, end - fade):.2f}:d={fade}")
        filters.append(f"[{i}:a]" + ",".join(chain) + "[a%d]" % i)
    n = len(tracks)
    cmd = ["ffmpeg", "-y", "-loglevel", "error"] + inputs + [
        "-filter_complex", ";".join(filters) + f";" + "".join(f"[a{i}]" for i in range(n))
        + f"amix=inputs={n}:normalize=0[aout]",
        "-map", "[aout]", "-c:a", "aac", "-b:a", "192k", out_path]
    subprocess.run(cmd, check=True)
    return out_path


_AUDIO_FORMATS = {
    # формат: (ffmpeg-кодек args, расширение)
    "mp3": (["-c:a", "libmp3lame", "-q:a"], ".mp3"),
    "m4a": (["-c:a", "aac", "-b:a"], ".m4a"),
    "aac": (["-c:a", "aac", "-b:a"], ".aac"),
    "wav": (["-c:a", "pcm_s16le"], ".wav"),
    "flac": (["-c:a", "flac"], ".flac"),
    "ogg": (["-c:a", "libvorbis", "-q:a"], ".ogg"),
}


def _convert_audio(path, fmt, quality):
    """ffmpeg-конвертация аудио; возвращает (новый_путь, заметка_качества)."""
    if fmt is None:
        return path, "unchanged (no target format given)"
    fmt = fmt.lower()
    if fmt not in _AUDIO_FORMATS:
        return path, f"unsupported format: {fmt}"
    codec_args, ext = _AUDIO_FORMATS[fmt]
    out = os.path.splitext(path)[0] + f"_c{ext}"
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", path]
    if fmt in ("mp3", "ogg"):
        # quality 1-10 → VBR -q:a (меньше = лучше)
        cmd += codec_args + [str(max(1, min(10, 11 - int(quality / 10))))]
    elif fmt in ("m4a", "aac"):
        # quality 30-100 → битрейт 96-320k
        cmd += codec_args + [f"{max(96, min(320, int(quality * 3.2)))}k"]
    cmd.append(out)
    subprocess.run(cmd, check=True)
    return out, f"{os.path.getsize(out) // 1024}KB"


def _fmt_note(p):
    """"(WxH fps KB)" через ffprobe; tolerant при отсутствии ffprobe."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height,nb_frames,avg_frame_rate",
             "-of", "csv=p=0", p], capture_output=True, text=True, timeout=30)
        w_h = out.stdout.strip().split(",")
        fps = w_h[3] if len(w_h) > 3 else "?"
        try:
            fps = round(float(fps)) if fps not in ("?", "0/0", "") else "?"
        except ValueError:
            pass
        kb = os.path.getsize(p) // 1024
        return f"({w_h[0]}x{w_h[1]} {fps}fps {kb}KB)"
    except Exception:
        return f"({os.path.getsize(p) // 1024}KB)"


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
                        "description": "GENERATED frames for a SINGLE clip, always "
                                       "counted at 16 fps: duration_seconds × 16 "
                                       "(81 ≈ 5 s, max 121 ≈ 7.5 s). fps does NOT change "
                                       "this math — it is playback interpolation only. "
                                       "For durations over ~7.5 s use `seconds` instead "
                                       "(chain rendering). Default 81.",
                        "default": 81,
                    },
                    "end_image": {
                        "type": "string",
                        "description": "Absolute path of the LOCAL last-frame image. "
                                       "The motion is guaranteed to END in this frame "
                                       "(FLF2V). ONLY when the user explicitly provides "
                                       "a DISTINCT last frame — NEVER reuse the first "
                                       "frame as end_image (the clip would loop back to "
                                       "its start). With seconds>7.5 the end_image is "
                                       "applied to the FINAL segment only; intermediate "
                                       "segments continue from each other's last frames. "
                                       "Works best when both frames share the same "
                                       "scene/subject.",
                    },
                    "seconds": {
                        "type": "integer",
                        "minimum": 2,
                        "maximum": 30,
                        "description": "Target duration in seconds (2-30). Use INSTEAD "
                                       "of length when the user asks for more than ~7.5 s: "
                                       "the server renders a chain of ~7.5 s segments "
                                       "(each starting from the previous segment's last "
                                       "frame) and concatenates them into ONE mp4. "
                                       "Renders sequentially — expect roughly "
                                       "segments × single-clip time. When seconds is "
                                       "given, ignore length.",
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
            name="concat_videos",
            description="Concatenate 2-6 finished video files sequentially into ONE mp4 "
                        "(ffmpeg stream copy, instant, no re-encoding). All parts must "
                        "have the same resolution and fps — results of generate_video do. "
                        "Use to join clips the user made separately.",
            inputSchema={
                "type": "object",
                "properties": {
                    "paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 2,
                        "maxItems": 6,
                        "description": "Absolute paths of the video files, in playback order.",
                    },
                },
                "required": ["paths"],
            },
        ),
        Tool(
            name="convert_video",
            description="Convert/resize a finished video locally with ffmpeg (no AI): "
                        "change container/codec (mp4/webm), cap resolution "
                        "(max_width/max_height, keeps aspect), or change fps. Cheap and "
                        "safe: call it BEFORE concat_videos if the parts differ in "
                        "size/fps. Returns the new file path; the original stays "
                        "untouched.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Absolute path of the source video file.",
                    },
                    "format": {
                        "type": "string",
                        "enum": ["mp4", "webm"],
                        "description": "Target container/codec. Default: keep mp4.",
                    },
                    "quality": {
                        "type": "integer",
                        "minimum": 30,
                        "maximum": 100,
                        "description": "Encoding quality 30-100 (higher = better/bigger). "
                                       "Default 90.",
                        "default": 90,
                    },
                    "max_width": {
                        "type": "integer",
                        "description": "Cap the video width in pixels (keeps aspect).",
                    },
                    "max_height": {
                        "type": "integer",
                        "description": "Cap the video height in pixels (keeps aspect).",
                    },
                    "fps": {
                        "type": "integer",
                        "description": "Target playback fps (e.g. 24 to slow down an "
                                       "interpolated 32fps clip for extra duration).",
                    },
                },
                "required": ["path"],
            },
        ),
        Tool(
            name="extract_frame",
            description="Extract a single FRAME from a finished video and save it as an "
                        "image (ffmpeg, instant, no AI). position: 'last' (default) or "
                        "'first', or an exact time in seconds. Result: a PNG/JPG in "
                        "~/comfy_images, returned inline — use it as the start image for "
                        "generate_video/edit_image, or to show a moment of the video.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Absolute path of the source video file.",
                    },
                    "position": {
                        "type": "string",
                        "enum": ["first", "last"],
                        "description": "Which frame to take when time is not given. "
                                       "Default 'last'.",
                        "default": "last",
                    },
                    "time": {
                        "type": "number",
                        "description": "Exact moment in seconds (overrides position). "
                                       "E.g. 2.5.",
                    },
                    "format": {
                        "type": "string",
                        "enum": ["png", "jpg"],
                        "description": "Output image format. Default png.",
                        "default": "png",
                    },
                },
                "required": ["path"],
            },
        ),
        Tool(
            name="add_audio",
            description="Put an audio track onto a finished video (ffmpeg, instant, "
                        "no re-encode of the video stream): replaces/creates the sound "
                        "track. Handles trimming a music piece to the clip length "
                        "(-shortest), looping a short audio over a long video, start "
                        "delay, volume and fade-out. The result is a new mp4 next to "
                        "the source.",
            inputSchema={
                "type": "object",
                "properties": {
                    "video": {
                        "type": "string",
                        "description": "Absolute path of the video file.",
                    },
                    "audio": {
                        "type": "string",
                        "description": "Absolute path of the audio file (mp3/wav/m4a...).",
                    },
                    "start": {
                        "type": "number",
                        "description": "Delay before the audio starts, seconds into the "
                                       "video. Default 0.",
                        "default": 0,
                    },
                    "volume": {
                        "type": "number",
                        "description": "Audio volume multiplier (1.0 = unchanged, "
                                       "0.5 = quieter). Default 1.0.",
                        "default": 1.0,
                    },
                    "fade_out": {
                        "type": "number",
                        "description": "Fade-out duration at the end, seconds. "
                                       "Default 0 (off).",
                        "default": 0,
                    },
                    "loop_audio": {
                        "type": "boolean",
                        "description": "Loop the audio until the video ends (for short "
                                       "tracks). Default false.",
                        "default": False,
                    },
                },
                "required": ["video", "audio"],
            },
        ),
        Tool(
            name="upscale_video",
            description="AI-upscales a finished video with SeedVR2 on the remote PC "
                        "(neural detail restoration, slow: minutes per second of video). "
                        "Returns a job_id — poll check_image until 'Video ready:'. Audio "
                        "and fps of the source are preserved. multiplier: 2 or 4 "
                        "(2 = recommended on this GPU). Use when the user asks to "
                        "upscale/enhance a video; for a plain size change without AI "
                        "use convert_video instead.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Absolute path of the local video file (mp4).",
                    },
                    "multiplier": {
                        "type": "integer",
                        "enum": [2, 4],
                        "description": "Upscale factor. Default 2.",
                        "default": 2,
                    },
                },
                "required": ["path", "multiplier"],
            },
        ),
        Tool(
            name="mix_audio",
            description="Mix SEVERAL audio files into ONE track with per-track start "
                        "offset, volume and fade-out (ffmpeg amix). Use to build a full "
                        "soundtrack before putting it on a video with add_audio — one "
                        "mix guarantees no drift between speech, ambience and music. "
                        "Result: new audio file next to the sources.",
            inputSchema={
                "type": "object",
                "properties": {
                    "tracks": {
                        "type": "array",
                        "minItems": 2,
                        "maxItems": 8,
                        "description": "Audio layers, in any order.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "path": {
                                    "type": "string",
                                    "description": "Absolute path of the audio file.",
                                },
                                "start": {
                                    "type": "number",
                                    "description": "Start offset in the mix, seconds "
                                                   "(default 0).",
                                    "default": 0,
                                },
                                "volume": {
                                    "type": "number",
                                    "description": "Volume multiplier (default 1.0).",
                                    "default": 1.0,
                                },
                                "fade_out": {
                                    "type": "number",
                                    "description": "Fade-out at the end of this layer, "
                                                   "seconds (default 0).",
                                    "default": 0,
                                },
                            },
                            "required": ["path"],
                        },
                    },
                },
                "required": ["tracks"],
            },
        ),
        Tool(
            name="lip_sync",
            description="Post-hoc lip sync (LatentSync 1.6 on the remote PC): re-renders "
                        "the mouth of an EXISTING video to match the given speech audio, "
                        "keeping the rest of the frame untouched. Face must be clearly "
                        "visible in the clip. Video and audio should have similar "
                        "duration (~1 s of video ≈ 1 s of processing at 20 steps). "
                        "Returns a job_id — poll check_image until 'Video ready:'. "
                        "lips_expression 1.0-3.0 boosts mouth expressiveness (default "
                        "1.5). The source video stream content is regenerated only "
                        "around the mouth.",
            inputSchema={
                "type": "object",
                "properties": {
                    "video": {
                        "type": "string",
                        "description": "Absolute path of the local video file (mp4), "
                                       "face visible.",
                    },
                    "audio": {
                        "type": "string",
                        "description": "Absolute path of the speech audio file (wav/mp3).",
                    },
                    "lips_expression": {
                        "type": "number",
                        "minimum": 1.0,
                        "maximum": 3.0,
                        "description": "Mouth expressiveness boost. Default 1.5.",
                        "default": 1.5,
                    },
                    "steps": {
                        "type": "integer",
                        "minimum": 6,
                        "maximum": 25,
                        "description": "Inference steps (quality vs speed). Default 20.",
                        "default": 20,
                    },
                },
                "required": ["video", "audio"],
            },
        ),
        Tool(
            name="generate_sfx",
            description="Generate a sound effect from a text description (Stable "
                        "Audio on the remote PC): rain, wind, footsteps, door creaks, "
                        "laughter... Returns a job_id — poll check_image until the "
                        "'Audio ready:' line. PROMPT RULE: SHORT and CONCRETE, ONE sound "
                        "per call, in English — name the source and its character: "
                        "'heavy rain on a wooden roof', 'giggling women, laughter'. Do "
                        "NOT write a scene ('cute girls kissing and laughing in a cozy "
                        "room') — a long descriptive prompt turns into a quiet "
                        "background rumble. Several sounds in one clip = one call per "
                        "sound, then mix_audio with a start time for each. Vocal sounds "
                        "like kisses are unreliable; laughter works. Loudness is "
                        "normalized; a rumble-like result is re-generated with a new "
                        "seed automatically.",
            inputSchema={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "Sound description in English (what source, "
                                       "what character).",
                    },
                    "seconds": {
                        "type": "integer",
                        "minimum": 2,
                        "maximum": 30,
                        "description": "Duration of the generated audio. Default 10.",
                        "default": 10,
                    },
                },
                "required": ["prompt"],
            },
        ),
        Tool(
            name="tts",
            description="Speak text with a cloned voice (F5-TTS on the remote PC, "
                        "Russian works). Returns a wav file synchronously (~5-20 s). Use "
                        "for a talking character: tts -> mix_audio -> add_audio -> "
                        "lip_sync. IMPORTANT: the speech must FIT the clip duration — "
                        "keep ~3-4 words per second of video, or make the video longer "
                        "(seconds). ref_audio: a 6-15 s clean voice sample to CLONE; "
                        "without it a default voice is used. Prefer voice=<name "
                        "from list_voices>: it supplies both the sample and its "
                        "transcript. ref_text = what is said in the ref sample.",
            inputSchema={
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "Text to speak (Russian or English). Word stress "
                                       "in Russian: put + RIGHT BEFORE the stressed vowel, "
                                       "no space (молок+о, бул+ок). Mark words whose stress "
                                       "matters or may be wrong. Never use apostrophes "
                                       "(молок'о) — they are converted to + automatically. "
                                       "ё needs no mark. Write numbers as words.",
                    },
                    "voice": {
                        "type": "string",
                        "description": "Optional name of a saved voice reference "
                                       "(see list_voices). Overrides ref_audio.",
                    },
                    "ref_audio": {
                        "type": "string",
                        "description": "Optional absolute path of a clean 6-15 s voice "
                                       "sample to clone.",
                    },
                    "ref_text": {
                        "type": "string",
                        "description": "Optional transcript of the ref sample.",
                    },
                    "speed": {
                        "type": "number",
                        "minimum": 0.7,
                        "maximum": 1.5,
                        "description": "Speech speed multiplier. Default 0.9 — the "
                                       "default voice speaks fast and at 1.0 the last "
                                       "words can be cut off; lower = slower and longer.",
                        "default": 0.9,
                    },
                },
                "required": ["text"],
            },
        ),
        Tool(
            name="generate_music",
            description="Generate background music from a text prompt (MusicGen on "
                        "the remote PC): lofi, ambient, rhythmic, simple guitar/drums "
                        "etc. Returns a wav file synchronously (~1.5x the audio "
                        "duration). Genres/descriptions in English. Use mix_audio to "
                        "combine with speech/SFX, then add_audio onto the video.",
            inputSchema={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "Music description in English (genre, mood, "
                                       "instruments, tempo).",
                    },
                    "seconds": {
                        "type": "integer",
                        "minimum": 5,
                        "maximum": 300,
                        "description": "Target duration, up to 5 min. One MusicGen "
                                       "part is ≤30 s; longer requests render "
                                       "automatically as a chain of CONTINUATIONS "
                                       "(each part keeps the tempo/harmony of the "
                                       "previous — one coherent melody, not a medley) "
                                       "and take ~1.5x realtime. Default 15.",
                        "default": 15,
                    },
                    "continue_from": {
                        "type": "string",
                        "description": "Optional path of a wav to CONTINUE: the new "
                                       "music keeps the tempo/harmony/instrumentation "
                                       "of this track (seconds counts its full length).",
                    },
                },
                "required": ["prompt"],
            },
        ),
        Tool(
            name="convert_audio",
            description="Convert an audio file between formats with ffmpeg: mp3, m4a, "
                        "aac, wav, flac, ogg. Result is saved next to the source with a "
                        "_c suffix; the original stays untouched. Use when a tool or a "
                        "player needs a different container/codec.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Absolute path of the source audio file.",
                    },
                    "format": {
                        "type": "string",
                        "enum": ["mp3", "m4a", "aac", "wav", "flac", "ogg"],
                        "description": "Target format.",
                    },
                    "quality": {
                        "type": "integer",
                        "minimum": 30,
                        "maximum": 100,
                        "description": "Encoding quality 30-100 (higher = better). "
                                       "Default 90.",
                        "default": 90,
                    },
                },
                "required": ["path", "format"],
            },
        ),
        Tool(
            name="list_voices",
            description="List saved voice references (a wav sample + its exact "
                        "transcript). Use the returned name as tts(voice=...). "
                        "Call it before tts when the user asks for 'my voice' or "
                        "a named voice.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="list_attachments",
            description="List the newest AUDIO and VIDEO files the user attached "
                        "to the chat (list_images shows pictures only — call this "
                        "for a voice sample, sound or video). Newest first, with "
                        "the original file name, path and duration. Pass the path "
                        "to create_voice / transcribe_audio / extract_audio.",
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 30,
                        "description": "How many attachments to show. Default 10.",
                        "default": 10,
                    },
                },
            },
        ),
        Tool(
            name="create_voice",
            description="Create a reusable voice reference from an audio or video "
                        "file (m4a, wav, mp3, mp4...): converts it, picks a clean "
                        "5-12 s speech fragment (or the given start-end), saves "
                        "~/comfy_voices/{name}.wav and transcribes it into "
                        "{name}.txt with whisper. The source file is not modified. "
                        "Use for a voice sample the user dropped into the chat: "
                        "omit path to take the NEWEST audio/video attachment, or "
                        "find it via list_attachments.",
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Reference name (latin letters, digits, '-', '_').",
                    },
                    "path": {
                        "type": "string",
                        "description": "Absolute path of the audio/video file. "
                                       "Default: newest chat attachment.",
                    },
                    "start": {
                        "type": "number",
                        "description": "Optional fragment start, seconds. "
                                       "Default: chosen automatically.",
                    },
                    "end": {
                        "type": "number",
                        "description": "Optional fragment end, seconds.",
                    },
                    "overwrite": {
                        "type": "boolean",
                        "description": "Replace an existing reference with the same name. Default false.",
                        "default": False,
                    },
                },
                "required": ["name"],
            },
        ),
        Tool(
            name="transcribe_audio",
            description="Speech-to-text of an audio or video file with whisper. "
                        "Writes <source name>.txt with timestamps next to the "
                        "source and returns the text.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Absolute path of the audio/video file.",
                    },
                    "language": {
                        "type": "string",
                        "description": "ISO language code (ru, en...). Default: auto-detect.",
                    },
                },
                "required": ["path"],
            },
        ),
        Tool(
            name="extract_audio",
            description="Extract the audio track from a video file. Default output "
                        "is wav next to the source (name_audio.wav); other formats "
                        "are encoded with ffmpeg.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Absolute path of the video file.",
                    },
                    "format": {
                        "type": "string",
                        "enum": ["wav", "mp3", "m4a", "aac", "flac", "ogg"],
                        "description": "Target audio format. Default wav.",
                        "default": "wav",
                    },
                    "quality": {
                        "type": "integer",
                        "minimum": 30,
                        "maximum": 100,
                        "description": "Encoding quality 30-100 for lossy formats. Default 90.",
                        "default": 90,
                    },
                },
                "required": ["path"],
            },
        ),
        Tool(
            name="check_image",
            description="Check a pending video generation job and return the result when "
                        "ready. Call with the job_id returned by generate_video. Waits up "
                        "to ~45 s per call; videos take minutes, so call check_image again "
                        "and again until the 'Video ready:' line arrives. The render has "
                        "TWO phases: 1/2 High-noise (draft motion), 2/2 Low-noise (detail "
                        "+ mp4 encode, final). The step percentage RESTARTS at the "
                        "beginning of each phase — that is normal, not an error. Report "
                        "the phase name, not guesses. IMPORTANT: never "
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
                        "description": "Max seconds to wait in this call. KEEP IT UNDER "
                                       "your tool-call timeout (LM Studio kills calls at "
                                       "~60 s): use 30-45. Default 45.",
                        "default": 45,
                    },
                },
                "required": ["job_id"],
            },
        ),
    ]


# --- Голосовые референсы (~/comfy_voices): список, создание, транскрибация ---------
# Папка с парами {имя}.wav + {имя}.txt (образец голоса + его точный транскрипт).
# Транскрипт делает локальный whisper.cpp; конвертация/вырезание — ffmpeg.
VOICES_DIR = os.path.expanduser(os.environ.get(
    "COMFY_VOICES_DIR", "~/comfy_voices"))
WHISPER_CLI = os.environ.get("COMFY_WHISPER_CLI", "whisper-cli")
WHISPER_MODEL = os.path.expanduser(os.environ.get(
    "COMFY_WHISPER_MODEL", "~/comfy_voices/models/ggml-large-v3-turbo.bin"))
# Вложения чата LM Studio: ~/.lmstudio/user-files/<id> - <n>.<ext> + .metadata.json
# с originalName. Модель пути к ним не знает — поэтому list_attachments.
ATTACH_DIR = os.path.expanduser(os.environ.get(
    "COMFY_ATTACH_DIR", "~/.lmstudio/user-files"))
_MEDIA_EXTS = (".wav", ".m4a", ".mp3", ".aac", ".flac", ".ogg", ".opus", ".weba",
               ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v")
VOICE_MIN_SEC = 4.0        # короче — ненадёжный клон
_VOICE_TARGET_SEC = 9.0    # идеальная длина образца
_VOICE_LO_SEC, _VOICE_HI_SEC = 5.0, 12.0


def _voice_name(name):
    """Нормализует имя референса: латиница/цифры/_/-, нижний регистр."""
    import re
    n = re.sub(r"[^a-z0-9_]+", "_", str(name).strip().lower()).strip("_")
    return n


def _list_voices():
    """[{name, wav, txt, text}] — только пары wav+txt, по алфавиту."""
    out = []
    try:
        names = sorted(os.listdir(VOICES_DIR))
    except OSError:
        return out
    for f in names:
        if not f.lower().endswith(".wav"):
            continue
        stem = f[:-4]
        wav = os.path.join(VOICES_DIR, f)
        txt = os.path.join(VOICES_DIR, stem + ".txt")
        if not os.path.isfile(txt):
            continue
        try:
            with open(txt, encoding="utf-8") as fh:
                text = fh.read().strip()
        except (OSError, UnicodeDecodeError):
            text = ""
        out.append({"name": stem, "wav": wav, "txt": txt, "text": text})
    return out


def _whisper_json(path, language=None):
    """whisper-cli -> dict с text/segments/language. Кидает RuntimeError."""
    if not os.path.isfile(WHISPER_MODEL):
        raise RuntimeError(f"whisper model not found: {WHISPER_MODEL}")
    cmd = [WHISPER_CLI, "-m", WHISPER_MODEL, "-np", "-oj"]
    cmd += ["-l", language] if language else ["-l", "auto"]
    # whisper-cli пишет JSON в файл <выход>.json, не в stdout
    out_json = os.path.join(tempfile.gettempdir(), f"whisper_{uuid.uuid4().hex[:8]}")
    cmd += ["-of", out_json, "-f", path]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800,
                           errors="replace")
    except FileNotFoundError:
        raise RuntimeError(f"{WHISPER_CLI} not found (brew install whisper-cpp)")
    try:
        if r.returncode != 0:
            raise RuntimeError(f"whisper failed: {r.stderr.strip()[-300:]}")
        with open(out_json + ".json", encoding="utf-8") as fh:
            obj = json.load(fh)
        # формат whisper-cli: "transcription" = [{timestamps:{from,to},
        # offsets:{from,to} в миллисекундах}, text}], "result" = {language}
    except (OSError, ValueError) as ex:
        raise RuntimeError(f"whisper returned no parsable result: {ex}")
    finally:
        try:
            os.remove(out_json + ".json")
        except OSError:
            pass
    segs, parts = [], []
    for seg in obj.get("transcription") or []:
        off = seg.get("offsets") or {}
        text = (seg.get("text") or "").strip()
        if "from" not in off or "to" not in off:
            continue
        segs.append({"start": float(off["from"]) / 1000.0,
                     "end": float(off["to"]) / 1000.0, "text": text})
        if text:
            parts.append(text)
    return {"text": " ".join(parts), "segments": segs,
            "language": (obj.get("result") or {}).get("language")}


def _tighten_ref(src):
    """Образец голоса перед F5: убрать тишину по краям, паузы внутри укоротить
    до ~0.35 с. F5 копирует ритм образца — образец «две трети пауз» даёт такую же
    разреженную и затянутую речь. Слова не трогаются, транскрипт остаётся верным.
    Возвращает путь к временному wav."""
    tmp = os.path.join(tempfile.gettempdir(), f"voice_ref_{uuid.uuid4().hex[:8]}.wav")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-vn",
                    "-af", "silenceremove=start_periods=1:start_silence=0.08:"
                           "start_threshold=-35dB,areverse,"
                           "silenceremove=start_periods=1:start_silence=0.12:"
                           "start_threshold=-35dB,areverse,"
                           "silenceremove=stop_periods=-1:stop_duration=0.35:"
                           "stop_silence=0.15:stop_threshold=-35dB",
                    "-ac", "1", "-ar", "24000", "-c:a", "pcm_s16le", tmp],
                   check=True, capture_output=True)
    return tmp


def _trim_silence(path):
    """Обрезать тишину в начале/конце готовой озвучки (in place, ffmpeg)."""
    if not os.path.isfile(path):
        return
    tmp = path + ".trim.wav"
    r = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", path, "-af",
         "silenceremove=start_periods=1:start_silence=0.05:start_threshold=-45dB,"
         "areverse,silenceremove=start_periods=1:start_silence=0.15:"
         "start_threshold=-45dB,areverse", tmp],
        capture_output=True)
    if r.returncode == 0 and os.path.isfile(tmp) and os.path.getsize(tmp) > 1000:
        os.replace(tmp, path)
    else:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _list_attachments(limit=10):
    """Последние аудио/видео вложения чата LM Studio, новые сверху:
    [{path, name, ext, mtime, duration}]. name — исходное имя файла."""
    try:
        files = [os.path.join(ATTACH_DIR, f) for f in os.listdir(ATTACH_DIR)]
    except OSError:
        return []
    files = [f for f in files if f.lower().endswith(_MEDIA_EXTS)
             and os.path.isfile(f)]
    files.sort(key=os.path.getmtime, reverse=True)
    out = []
    for path in files[:limit]:
        name = os.path.basename(path)
        try:
            with open(path + ".metadata.json", encoding="utf-8") as fh:
                name = json.load(fh).get("originalName") or name
        except (OSError, ValueError):
            pass
        out.append({"path": path, "name": name,
                    "ext": os.path.splitext(path)[1].lower().lstrip("."),
                    "mtime": os.path.getmtime(path),
                    "duration": _video_duration(path)})
    return out


def _newest_attachment():
    hit = _list_attachments(limit=1)
    return hit[0] if hit else None


def _has_words(text):
    """Есть ли в транскрипте буквы или цифры (не только «.»/«…»)."""
    return bool(re.search(r"[^\W_]", text or "", re.UNICODE))


def _whisper_file(src, language=None):
    """Транскрипция любого аудио/видео: whisper-cli читает не всё (mp4 — нет),
    поэтому вход сначала декодируется ffmpeg во временный wav."""
    tmp = os.path.join(tempfile.gettempdir(), f"whisper_in_{uuid.uuid4().hex[:8]}.wav")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-vn",
                    "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", tmp],
                   check=True, capture_output=True)
    try:
        return _whisper_json(tmp, language)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _whisper_txt(res):
    """Транскрипт с таймкодами — содержимое .txt для transcribe_audio."""
    def ts(sec):
        ms = int(round(sec * 1000))
        return "%02d:%02d:%02d.%03d" % (ms // 3600000, ms // 60000 % 60,
                                        ms // 1000 % 60, ms % 1000)
    lines = []
    for seg in res["segments"]:
        stamp = f"[{ts(seg['start'])} --> {ts(seg['end'])}] "
        lines.append(stamp + seg["text"])
    return "\n".join(lines) if lines else res["text"]


def _speech_regions(path):
    """Участки речи [(start, end)] по silencedetect (паузы >= 0.3 с ниже -35 dB)."""
    dur = _video_duration(path)
    if not dur:
        return []
    try:
        r = subprocess.run(
            ["ffmpeg", "-nostats", "-i", path, "-af",
             "silencedetect=noise=-35dB:d=0.3", "-f", "null", "-"],
            capture_output=True, text=True, timeout=600, errors="replace")
    except Exception:
        return []
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", r.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
    regions, pos = [], 0.0
    for i, st in enumerate(starts):
        if st > pos:
            regions.append((pos, st))
        pos = ends[i] if i < len(ends) else dur
    if pos < dur:
        regions.append((pos, dur))
    return regions


def _pick_voice_window(regions):
    """Лучший фрагмент речи под образец: 5-12 с, ближе к 9 с, граница — только
    по краям речи (не посреди слова), без длинных пауз внутри."""
    best = None
    for i in range(len(regions)):
        s0 = regions[i][0]
        for j in range(i, len(regions)):
            span = regions[j][1] - s0
            if span > _VOICE_HI_SEC:
                break
            if span < _VOICE_LO_SEC:
                continue
            gaps = sum(1 for k in range(i, j)
                       if regions[k + 1][0] - regions[k][1] > 0.8)
            # длинная пауза внутри образца — заметный минус (2 балла против 1 с)
            score = abs(span - _VOICE_TARGET_SEC) + 2.0 * gaps
            if best is None or score < best[0]:
                best = (score, s0, regions[j][1])
    if best:
        return best[1], best[2]
    if regions:   # короткая запись: берём всю речь целиком
        return regions[0][0], regions[-1][1]
    return None


def _create_voice(name, src, start=None, end=None, overwrite=False):
    """Аудио/видео -> ~/comfy_voices/{name}.wav (24 kHz mono) + {name}.txt.
    Возвращает (info_dict, None) или (None, текст_ошибки)."""
    name = _voice_name(name)
    if not name:
        return None, "Voice name must contain letters or digits."
    if not os.path.isfile(src):
        return None, f"Source not found: {src}"
    wav = os.path.join(VOICES_DIR, name + ".wav")
    txt = os.path.join(VOICES_DIR, name + ".txt")
    if (os.path.exists(wav) or os.path.exists(txt)) and not overwrite:
        return None, (f"Voice '{name}' already exists. Pass overwrite=true to "
                      f"replace it, or choose another name.")
    os.makedirs(VOICES_DIR, exist_ok=True)
    tmp = os.path.join(tempfile.gettempdir(), f"voice_src_{uuid.uuid4().hex[:8]}.wav")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-vn",
                    "-ac", "1", "-ar", "24000", "-c:a", "pcm_s16le", tmp],
                   check=True, capture_output=True)
    try:
        dur = _video_duration(tmp) or 0.0
        if start is not None or end is not None:
            s = max(0.0, float(start or 0.0))
            e = min(dur, float(end)) if end is not None else dur
        else:
            win = _pick_voice_window(_speech_regions(tmp))
            if not win:
                return None, "No speech found in the file (silence only?)."
            s, e = win
        s = max(0.0, s - 0.15)
        e = min(dur, e + 0.25)
        if e - s < VOICE_MIN_SEC:
            return None, (f"Speech is too short for a voice reference: "
                          f"{e - s:.1f} s (need >= {VOICE_MIN_SEC:.0f} s).")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", tmp,
                        "-ss", f"{s:.3f}", "-to", f"{e:.3f}", "-af",
                        "loudnorm=I=-20:TP=-3", "-c:a", "pcm_s16le", wav],
                       check=True, capture_output=True)
        res = _whisper_json(wav)
        if not _has_words(res["text"]):
            raise RuntimeError("whisper recognized no words "
                               "(music/noise only or unintelligible speech)")
        with open(txt, "w", encoding="utf-8") as fh:
            fh.write(res["text"] + "\n")
    except (subprocess.CalledProcessError, RuntimeError, ValueError) as ex:
        for f in (wav, txt):
            try:
                os.remove(f)
            except OSError:
                pass
        detail = (ex.stderr.decode(errors="replace")[-300:]
                  if isinstance(ex, subprocess.CalledProcessError) else str(ex))
        return None, f"Voice creation failed: {detail}"
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    return {"name": name, "wav": wav, "txt": txt,
            "duration": _video_duration(wav), "text": res["text"],
            "language": res["language"]}, None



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
        end_image = arguments.get("end_image")
        if end_image is not None and not os.path.isfile(end_image):
            return [TextContent(type="text",
                    text=f"End image not found: {end_image}")]
        seed = arguments.get("seed")
        fps = int(arguments.get("fps", 16))
        seconds = arguments.get("seconds")
        seconds = int(seconds) if seconds is not None else None
        if seconds is not None and not (2 <= seconds <= 30):
            return [TextContent(type="text",
                    text=f"Unsupported seconds: {seconds}. Chain rendering supports "
                         f"2-30 s; longer is not practical on this GPU.")]
        if seconds is not None and seconds <= 7:
            seconds = None  # одиночный клип, length как раньше
        length = int(arguments.get("length", DEFAULT_LENGTH))
        if seconds is None:
            length = max(17, min(length, MAX_LENGTH))
            length -= length % 4
        else:
            length = 120  # сегментный путь: 7.5 c на сегмент
        if fps not in (16, 32):
            return [TextContent(type="text",
                    text=f"Unsupported fps: {fps}. Use 16 (native) or 32 (RIFE x2 interpolation).")]
        job_id = f"vid_{random.randint(0, 10**8)}"
        jobs[job_id] = {"status": "queued", "phase": 1}
        loop = asyncio.get_event_loop()
        threading.Thread(target=_run_video_job,
                         args=(image_path, prompt, width, height, length, seed, job_id,
                               fps, seconds, end_image),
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

    if name == "concat_videos":
        paths = arguments.get("paths", [])
        missing = [p for p in paths if not os.path.isfile(p)]
        if missing:
            return [TextContent(type="text",
                    text=f"Files not found: {', '.join(missing)}")]
        out = os.path.join(OUTPUT_DIR,
                           f"concat_{time.strftime('%Y%m%d_%H%M%S')}.mp4")
        try:
            _concat_mp4(paths, out)
        except subprocess.CalledProcessError as e:
            return [TextContent(type="text",
                    text=f"Concat failed (parts may differ in resolution/fps — "
                         f"run convert_video on them first): {e}")]
        notes = " ".join(_fmt_note(p) for p in paths)
        return [TextContent(type="text",
                text=f"Video ready: {out} ({len(paths)} parts joined) "
                     f"{_fmt_note(out)}\nParts: {notes}")]

    if name == "convert_video":
        path = arguments["path"]
        if not os.path.isfile(path):
            return [TextContent(type="text", text=f"File not found: {path}")]
        fmt = arguments.get("format")
        if fmt and fmt not in ("mp4", "webm"):
            return [TextContent(type="text",
                    text=f"Unsupported format: {fmt}. Use mp4 or webm.")]
        quality = int(arguments.get("quality", 90))
        try:
            out, note = await asyncio.to_thread(
                _convert_video, path, fmt, quality,
                arguments.get("max_width"), arguments.get("max_height"),
                arguments.get("fps"))
        except subprocess.CalledProcessError as e:
            return [TextContent(type="text", text=f"ffmpeg failed: {e}")]
        if out == path:
            return [TextContent(type="text", text=f"{path}: {note}")]
        return [TextContent(type="text",
                text=f"Video ready: {out} {_fmt_note(out)} (source: {path})")]

    if name == "extract_frame":
        path = arguments["path"]
        if not os.path.isfile(path):
            return [TextContent(type="text", text=f"File not found: {path}")]
        position = arguments.get("position") or "last"
        time_s = arguments.get("time")
        fmt = arguments.get("format") or "png"
        if time_s is not None:
            try:
                time_s = float(time_s)
            except (TypeError, ValueError):
                return [TextContent(type="text", text=f"Bad time: {time_s}")]
        elif position not in ("first", "last"):
            return [TextContent(type="text",
                    text=f"Bad position: {position}. Use first|last or pass time.")]
        if fmt not in ("png", "jpg"):
            return [TextContent(type="text", text=f"Unsupported format: {fmt}")]
        try:
            out = await asyncio.to_thread(_extract_frame, path, position, time_s, fmt)
        except subprocess.CalledProcessError as e:
            return [TextContent(type="text", text=f"ffmpeg failed: {e}")]
        with open(out, "rb") as fh:
            data = fh.read()
        # import base64 как _b64: в этом handler'е ниже есть локальный import base64
        import base64 as _b64
        return [ImageContent(type="image", data=_b64.b64encode(data).decode(),
                             mimeType="image/jpeg" if fmt == "jpg" else "image/png"),
                TextContent(type="text",
                            text=f"Image ready: {out} (frame from: {path})")]

    if name == "lip_sync":
        video, audio = arguments["video"], arguments["audio"]
        missing = [p for p in (video, audio) if not os.path.isfile(p)]
        if missing:
            return [TextContent(type="text",
                    text=f"Files not found: {', '.join(missing)}")]
        expr = float(arguments.get("lips_expression", 1.5))
        steps = int(arguments.get("steps", 20))
        job_id = f"lip_{random.randint(0, 10**8)}"
        jobs[job_id] = {"status": "queued", "phase": 1}
        threading.Thread(target=_run_lipsync_job,
                         args=(video, audio, expr, steps, job_id),
                         daemon=True).start()
        deadline = time.time() + FAST_WAIT
        while time.time() < deadline:
            await asyncio.sleep(POLL_INTERVAL)
            if jobs[job_id]["status"] != "queued":
                return _content_for_result(jobs[job_id])
        return [TextContent(type="text",
                text=f"Lip sync is running on the remote PC (job_id={job_id}). "
                     f"Call check_image with this job_id until 'Video ready:'.")]

    if name == "upscale_video":
        path = arguments["path"]
        if not os.path.isfile(path):
            return [TextContent(type="text", text=f"File not found: {path}")]
        if not path.lower().endswith((".mp4", ".webm")):
            return [TextContent(type="text",
                    text="Upscale takes an mp4/webm file — run convert_video first "
                         "if needed.")]
        mult = int(arguments.get("multiplier", 2))
        job_id = f"up_{random.randint(0, 10**8)}"
        jobs[job_id] = {"status": "queued", "phase": 1}
        threading.Thread(target=_run_upscale_job,
                         args=(path, mult, job_id), daemon=True).start()
        deadline = time.time() + FAST_WAIT
        while time.time() < deadline:
            await asyncio.sleep(POLL_INTERVAL)
            if jobs[job_id]["status"] != "queued":
                return _content_for_result(jobs[job_id])
        return [TextContent(type="text",
                text=f"Upscale is running on the remote PC (job_id={job_id}). "
                     f"Call check_image with this job_id until 'Video ready:'.")]

    if name == "mix_audio":
        tracks = arguments.get("tracks", [])
        missing = [t["path"] for t in tracks if not os.path.isfile(t.get("path", ""))]
        if missing:
            return [TextContent(type="text",
                    text=f"Files not found: {', '.join(missing)}")]
        if len(tracks) < 2:
            return [TextContent(type="text",
                    text="mix_audio needs at least 2 tracks (for a single track use "
                         "add_audio).")]
        norm = [{"path": t["path"], "start": t.get("start", 0),
                 "volume": t.get("volume", 1.0), "fade_out": t.get("fade_out", 0)}
                for t in tracks]
        out = os.path.join(OUTPUT_DIR,
                           f"mix_{time.strftime('%Y%m%d_%H%M%S')}.m4a")
        try:
            out = await asyncio.to_thread(_mix_audio, norm, out)
        except subprocess.CalledProcessError as e:
            return [TextContent(type="text", text=f"ffmpeg failed: {e}")]
        return [TextContent(type="text",
                text=f"Audio ready: {out} ({len(tracks)} tracks mixed)")]

    if name == "generate_sfx":
        prompt = arguments["prompt"]
        seconds = int(arguments.get("seconds", 10))
        seconds = max(2, min(seconds, 30))
        job_id = f"sfx_{random.randint(0, 10**8)}"
        jobs[job_id] = {"status": "queued", "phase": 1}
        threading.Thread(target=_run_sfx_job,
                         args=(prompt, seconds, job_id), daemon=True).start()
        deadline = time.time() + FAST_WAIT
        while time.time() < deadline:
            await asyncio.sleep(POLL_INTERVAL)
            if jobs[job_id]["status"] != "queued":
                return _content_for_result(jobs[job_id])
        return [TextContent(type="text",
                text=f"SFX is generating on the remote PC (job_id={job_id}). "
                     f"Call check_image with this job_id until 'Audio ready:'.")]

    if name == "list_voices":
        voices = _list_voices()
        if not voices:
            return [TextContent(type="text",
                    text="No saved voices. Create one with create_voice(name, path) "
                         "from a voice sample.")]
        lines = [f"Saved voices ({len(voices)}), use tts(voice=<name>):"]
        for v in voices:
            dur = _video_duration(v["wav"])
            d = f", {dur:.1f} s" if dur else ""
            text = v["text"] or "(no transcript)"
            lines.append(f"- {v['name']}{d}: {v['wav']} — \"{text[:100]}\"")
        return [TextContent(type="text", text="\n".join(lines))]

    if name == "list_attachments":
        limit = max(1, min(30, int(arguments.get("limit", 10))))
        atts = await asyncio.to_thread(_list_attachments, limit)
        if not atts:
            return [TextContent(type="text",
                    text="No audio/video attachments found. Ask the user to attach "
                         "the file again or give a path.")]
        import time as _t
        lines = [f"Newest audio/video attachments ({len(atts)}), newest first:"]
        for a_ in atts:
            d = f", {a_['duration']:.1f} s" if a_["duration"] else ""
            when = _t.strftime("%Y-%m-%d %H:%M", _t.localtime(a_["mtime"]))
            lines.append(f"- {a_['name']}{d} ({when}): {a_['path']}")
        return [TextContent(type="text", text="\n".join(lines))]

    if name == "create_voice":
        src = arguments.get("path")
        if not src:
            newest = await asyncio.to_thread(_newest_attachment)
            if not newest:
                return [TextContent(type="text",
                        text="No audio/video attachment found in the chat. "
                             "Ask the user to attach the file or pass path.")]
            src = newest["path"]
        try:
            info, err = await asyncio.to_thread(
                _create_voice, arguments["name"], src,
                arguments.get("start"), arguments.get("end"),
                bool(arguments.get("overwrite", False)))
        except subprocess.CalledProcessError as e:
            err, info = f"ffmpeg failed: {e.stderr.decode(errors='replace')[-300:]}", None
        if err:
            return [TextContent(type="text", text=err)]
        return [TextContent(type="text",
                text=f"Voice '{info['name']}' saved from "
                     f"{os.path.basename(src)}: {info['wav']} "
                     f"({info['duration']:.1f} s) + {info['txt']}\n"
                     f"Transcript: \"{info['text']}\"\n"
                     f"Use it as tts(voice=\"{info['name']}\", text=...).")]

    if name == "transcribe_audio":
        path = arguments["path"]
        if not os.path.isfile(path):
            return [TextContent(type="text", text=f"File not found: {path}")]
        try:
            res = await asyncio.to_thread(_whisper_file, path,
                                          arguments.get("language"))
        except (RuntimeError, subprocess.CalledProcessError) as e:
            return [TextContent(type="text", text=f"Transcription failed: {e}")]
        if not _has_words(res["text"]):
            return [TextContent(type="text", text="No speech recognized in the file.")]
        txt = os.path.splitext(path)[0] + ".txt"
        with open(txt, "w", encoding="utf-8") as fh:
            fh.write(_whisper_txt(res) + "\n")
        return [TextContent(type="text",
                text=f"Transcript ({res['language']}) saved: {txt}\n{res['text']}")]

    if name == "extract_audio":
        path = arguments["path"]
        if not os.path.isfile(path):
            return [TextContent(type="text", text=f"File not found: {path}")]
        fmt = (arguments.get("format") or "wav").lower()
        if fmt not in _AUDIO_FORMATS:
            return [TextContent(type="text", text=f"Unsupported format: {fmt}")]
        out = os.path.splitext(path)[0] + "_audio" + _AUDIO_FORMATS[fmt][1]
        codec = _AUDIO_FORMATS[fmt][0]
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", path, "-vn"]
        if fmt in ("mp3", "ogg"):
            q = max(1, min(10, 11 - int(arguments.get("quality", 90)) // 10))
            cmd += codec + [str(q)]
        elif fmt in ("m4a", "aac"):
            k = int(max(30, min(100, arguments.get("quality", 90))) * 3.2)
            cmd += codec + [f"{k}k"]
        else:
            cmd += codec
        try:
            await asyncio.to_thread(subprocess.run, cmd + [out],
                                    check=True, capture_output=True)
        except subprocess.CalledProcessError as e:
            return [TextContent(type="text",
                    text=f"ffmpeg failed: {e.stderr.decode(errors='replace')[-300:]} "
                         f"(no audio track in this file?)")]
        dur = _video_duration(out)
        return [TextContent(type="text",
                text=f"Audio ready: {out}" + (f" Duration: {dur:.1f} s." if dur else ""))]

    if name == "tts":
        text = _normalize_stress(arguments["text"])
        ref_audio = arguments.get("ref_audio")
        voice_text = None
        voice = arguments.get("voice")
        if voice:
            hit = [v for v in _list_voices() if _voice_name(v["name"]) == _voice_name(voice)]
            if not hit:
                have = ", ".join(v["name"] for v in _list_voices()) or "(none)"
                return [TextContent(type="text",
                        text=f"Voice '{voice}' not found. Saved voices: {have}. "
                             f"Call list_voices or create_voice.")]
            ref_audio, voice_text = hit[0]["wav"], hit[0]["text"]
        if ref_audio and not os.path.isfile(ref_audio):
            return [TextContent(type="text",
                    text=f"Ref audio not found: {ref_audio}")]
        notes = []
        if ref_audio and not (arguments.get("ref_text") or voice_text):
            # образец без транскрипта — транскрибируем локально (без точного
            # ref_text F5 выдаёт бессвязную речь)
            try:
                voice_text = (await asyncio.to_thread(_whisper_file, ref_audio))["text"]
                if not _has_words(voice_text):
                    return [TextContent(type="text",
                            text="No speech recognized in the voice sample.")]
                notes.append(f'ref_text (auto): "{voice_text}"')
            except (RuntimeError, subprocess.CalledProcessError) as e:
                return [TextContent(type="text",
                        text=f"Voice sample transcription failed: {e}. "
                             f"Pass ref_text explicitly.")]
        payload = {"text": text, "speed": float(arguments.get("speed", 0.9))}
        if ref_audio:
            import base64
            try:
                tight = await asyncio.to_thread(_tighten_ref, ref_audio)
            except subprocess.CalledProcessError:
                tight = ref_audio
            try:
                with open(tight, "rb") as fh:
                    payload["ref_audio_b64"] = base64.b64encode(fh.read()).decode()
            finally:
                if tight != ref_audio:
                    try:
                        os.remove(tight)
                    except OSError:
                        pass
        if arguments.get("ref_text") or voice_text:
            payload["ref_text"] = arguments.get("ref_text") or voice_text
        out = os.path.join(OUTPUT_DIR, f"tts_{time.strftime('%Y%m%d_%H%M%S')}.wav")
        try:
            out = await asyncio.to_thread(_pc_audio, "tts", payload,
                                          os.path.basename(out))
        except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
            return [TextContent(type="text", text=f"TTS failed: {e}")]
        await asyncio.to_thread(_trim_silence, out)
        dur = _video_duration(out)
        dur_note = f" Duration: {dur:.1f} s." if dur else ""
        return [TextContent(type="text",
                text=f"Audio ready: {out}{dur_note}"
                     + (" " + " ".join(notes) if notes else "") +
                     " Fit it into the clip duration "
                     f"(make the video longer via seconds or shorten the text).")]

    if name == "generate_music":
        prompt = arguments["prompt"]
        seconds = max(5, min(int(arguments.get("seconds", 15)), 300))
        continue_from = arguments.get("continue_from")
        if continue_from and not os.path.isfile(continue_from):
            return [TextContent(type="text",
                    text=f"Continue source not found: {continue_from}")]
        out = os.path.join(OUTPUT_DIR, f"music_{time.strftime('%Y%m%d_%H%M%S')}.wav")

        if seconds <= 30 and not continue_from:
            # одиночная генерация — синхронно, быстро
            try:
                out = await asyncio.to_thread(_pc_audio, "music",
                                              {"prompt": prompt, "seconds": seconds},
                                              os.path.basename(out))
            except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
                return [TextContent(type="text", text=f"Music generation failed: {e}")]
            dur = _video_duration(out)
            return [TextContent(type="text",
                    text=f"Audio ready: {out}"
                         + (f" Duration: {dur:.1f} s." if dur else ""))]
        # длинная мелодия: цепочка продолжений, двухфазный протокол
        job_id = f"mus_{random.randint(0, 10**8)}"
        jobs[job_id] = {"status": "queued"}
        threading.Thread(target=_run_music_chain_job,
                         args=(prompt, seconds, job_id, continue_from),
                         daemon=True).start()
        deadline = time.time() + FAST_WAIT
        while time.time() < deadline:
            await asyncio.sleep(POLL_INTERVAL)
            if jobs[job_id]["status"] != "queued":
                return _content_for_result(jobs[job_id])
        part = jobs[job_id].get("done_part")
        return [TextContent(type="text",
                text=f"Long music track is rendering (job_id={job_id}). "
                     f"Call check_image with this job_id until 'Audio ready:'.")]

    if name == "convert_audio":
        path = arguments["path"]
        if not os.path.isfile(path):
            return [TextContent(type="text", text=f"File not found: {path}")]
        try:
            out, note = await asyncio.to_thread(
                _convert_audio, path, arguments.get("format"),
                int(arguments.get("quality", 90)))
        except subprocess.CalledProcessError as e:
            return [TextContent(type="text", text=f"ffmpeg failed: {e}")]
        if out == path:
            return [TextContent(type="text", text=f"{path}: {note}")]
        return [TextContent(type="text",
                text=f"Audio ready: {out} {_fmt_note(out)} (source: {path})")]

    if name == "add_audio":
        video, audio = arguments["video"], arguments["audio"]
        missing = [p for p in (video, audio) if not os.path.isfile(p)]
        if missing:
            return [TextContent(type="text",
                    text=f"Files not found: {', '.join(missing)}")]
        try:
            out = await asyncio.to_thread(
                _add_audio, video, audio,
                float(arguments.get("start", 0)),
                float(arguments.get("volume", 1.0)),
                float(arguments.get("fade_out", 0)),
                bool(arguments.get("loop_audio", False)))
        except subprocess.CalledProcessError as e:
            return [TextContent(type="text", text=f"ffmpeg failed: {e}")]
        return [TextContent(type="text",
                text=f"Video ready: {out} {_fmt_note(out)} (source: {video}, "
                     f"audio: {audio})")]

    raise ValueError(f"Unknown tool: {name}")


async def main():
    threading.Thread(target=_ws_listen_loop, daemon=True).start()
    async with stdio_server() as (read, write):
        await app.run(read, write, app.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
