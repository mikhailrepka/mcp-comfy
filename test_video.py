#!/usr/bin/env python3
"""Unit-тесты comfy_video_mcp_server (2026-12-09): пайплайн Part1->Part2,
mapping разрешение/формат -> размер, правил «спроси про формат/качество»,
регистрация MCP-обработчиков.

Запуск: ~/comfy-mcp/.venv/bin/python ~/comfy-mcp/test_video.py
"""
import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

_here = os.path.dirname(os.path.abspath(__file__))
# src-копия главнее root-копии (root может отставать до синхронизации)
for _p in (os.path.dirname(_here), _here):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import comfy_video_mcp_server as vsrv


def _captured_submit():
    """Перехват обоих /prompt-сабмитов: [(wf_part1, pid), (wf_part2, pid)]."""
    captured = []
    counter = {"n": 0}

    def fake_urlopen(req, timeout=None):
        url = getattr(req, "full_url", req)
        if "/prompt" in url:
            counter["n"] += 1
            captured.append(json.loads(req.data.decode())["prompt"])
            return io.BytesIO(json.dumps({"prompt_id": f"pid{counter['n']}"}).encode())
        if "/object_info" in url:
            suffix = "s"
            for wf in reversed(captured):        # свежий part1 (сегменты добавляют новые)
                if "73" in wf:
                    suffix = wf["73"]["inputs"]["latent_suffix"]
                    break
            opts = {"Load Cache": {"input": {"optional": {"latent": [
                "COMBO", {"options": ["nothing cached",
                                      f"{suffix}.latent [output]"]}]}}}}
            return io.BytesIO(json.dumps(opts).encode())
        if "/view" in url:
            return io.BytesIO(b"MP4DATA")
        if "/history" in url:
            pid = url.rsplit("/", 1)[-1]
            # оба этапа сразу "готовы"
            hist = {pid: {"status": {"status_str": "success"},
                          "outputs": {"59": {"gifs": [{
                              "filename": "comfy_video_00001.mp4",
                              "subfolder": "", "type": "output"}]}}}}
            return io.BytesIO(json.dumps(hist).encode())
        if "/upload/image" in url:
            return io.BytesIO(b'{"name": "remote.png"}')
        return io.BytesIO(b"{}")

    return captured, fake_urlopen


def _run_job(**kw):
    captured, fake = _captured_submit()
    args = dict(image_path="start.png", prompt="test", width=832, height=480,
                length=81, seed=42, job_id="vid_test", fps=16)
    args.update(kw)
    vsrv.jobs[args["job_id"]] = {"status": "queued", "phase": 1}  # как в call_tool
    with mock.patch("urllib.request.urlopen", side_effect=fake), \
            mock.patch.object(vsrv, "_upload_image", return_value="remote.png"), \
            mock.patch.object(vsrv.time, "sleep"), \
            mock.patch.object(vsrv, "OUTPUT_DIR", "/tmp"):
        vsrv._run_video_job(**args)
    return captured, vsrv.jobs["vid_test"]


class PipelineTests(unittest.TestCase):
    """Полный двухфазный прогон с замоканным ComfyUI."""

    def test_two_phases_and_done(self):
        captured, job = _run_job()
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["path"], "/tmp/comfy_video_00001.mp4")
        self.assertEqual(job["seed"], 42)
        self.assertEqual(len(captured), 2)                      # part1 + part2

    def test_part1_patch(self):
        captured, _ = _run_job()
        p1 = captured[0]
        self.assertEqual(p1["3"]["inputs"]["noise_seed"], 42)
        self.assertEqual(p1["13"]["inputs"]["text"], "test")
        self.assertEqual(p1["33"]["inputs"]["width"], 832)
        self.assertEqual(p1["10"]["inputs"]["length"], 81)
        self.assertTrue(p1["73"]["inputs"]["latent_suffix"].startswith("wan22_vid_test"))

    def test_part2_patch_and_cache_link(self):
        captured, _ = _run_job()
        p2 = captured[1]
        self.assertEqual(p2["76"]["inputs"]["latent"],
                         "wan22_vid_test_1.latent [output]")
        self.assertEqual(p2["30"]["inputs"]["unet_name"],
                         "Wan2.2-I2V-A14B-LowNoise-Q4_K_M.gguf")
        self.assertEqual(p2["2"]["inputs"]["start_at_step"], 2)
        self.assertEqual(p2["59"]["inputs"]["images"], ["4", 0])


class SizeMappingTests(unittest.TestCase):
    """Размеры кратны 16 и соответствуют «720x1280 для 9:16 720p»."""

    def test_portrait_720(self):
        self.assertEqual(vsrv.SIZES["720p"]["9:16"], (720, 1280))

    def test_landscape_480(self):
        self.assertEqual(vsrv.SIZES["480p"]["16:9"], (832, 480))

    def test_no_portrait_480(self):
        # 480x832 — не родной бакет Wan, фон собирается пятнами; вертикаль только 720p
        self.assertNotIn("9:16", vsrv.SIZES["480p"])

    def test_all_divisible_by_16(self):
        for res, m in vsrv.SIZES.items():
            for asp, (w, h) in m.items():
                self.assertEqual(w % 16, 0, (res, asp, "w"))
                self.assertEqual(h % 16, 0, (res, asp, "h"))


class ToolContractTests(unittest.TestCase):
    """Инструмент требует resolution+aspect и предписывает спрашивать."""

    def test_schema_requires_resolution_aspect(self):
        tools = asyncio.run(vsrv.list_tools())
        gen = {t.name: t for t in tools}["generate_video"]
        self.assertEqual(sorted(gen.inputSchema["required"]),
                         ["aspect", "image", "prompt", "resolution"])
        desc = gen.description
        self.assertIn("ASK", desc)
        self.assertIn("720x1280", desc)      # пример 9:16 720p прямо в описании

    def test_check_image_rules_present(self):
        tools = asyncio.run(vsrv.list_tools())
        chk = {t.name: t for t in tools}["check_image"]
        self.assertIn("never end your turn", chk.description)

    def test_generate_video_missing_image(self):
        res = asyncio.run(vsrv.call_tool(
            "generate_video", {"prompt": "x", "image": "/nonexistent.png",
                               "resolution": "480p", "aspect": "16:9"}))
        self.assertIn("not found", res[0].text)

    def test_generate_video_bad_resolution(self):
        with tempfile.NamedTemporaryFile(suffix=".png") as fh:
            res = asyncio.run(vsrv.call_tool(
                "generate_video", {"prompt": "x", "image": fh.name,
                                   "resolution": "1080p", "aspect": "16:9"}))
        self.assertIn("Unknown resolution", res[0].text)


class McpRegistrationTests(unittest.TestCase):
    """list_tools/call_tool зарегистрированы декораторами — иначе LM Studio
    отвечает '-32601: Method not found'."""

    def test_handlers_registered(self):
        names = [h.__name__ for h in vsrv.app.request_handlers]
        self.assertIn("ListToolsRequest", names)
        self.assertIn("CallToolRequest", names)
        tools = asyncio.run(vsrv.list_tools())
        self.assertEqual([t.name for t in tools],
                         ["generate_video", "concat_videos", "convert_video",
                          "extract_frame", "add_audio", "upscale_video", "mix_audio",
                          "lip_sync",
                          "generate_sfx", "tts", "generate_music", "convert_audio",
                          "list_voices", "list_attachments", "create_voice",
                          "transcribe_audio",
                          "extract_audio", "check_image"])


class ChainTests(unittest.TestCase):
    """seconds>7 -> цепочка сегментов со склейкой; <=7 -> одиночный клип."""

    def _fake_ffmpeg(self):
        """Подмена subprocess.run (last-frame + concat) и Plan-хелперов."""
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            if "-sseof" in cmd:
                # создадим "png", чтобы _upload_image (замокан) получил путь
                open(cmd[-1], "wb").write(b"png")
            return subprocess.CompletedProcess(cmd, 0)

        return calls, fake_run

    def test_plan(self):
        self.assertEqual(vsrv._plan_segments(10, 32), (2, 120))
        self.assertEqual(vsrv._plan_segments(30, 32), (4, 120))
        self.assertEqual(vsrv._plan_segments(8, 16), (2, 120))

    def test_chain_two_segments(self):
        import subprocess as sp
        calls, fake = self._fake_ffmpeg()
        captured, fake_urlopen = _captured_submit()
        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), \
                mock.patch.object(vsrv, "_upload_image", return_value="remote.png"), \
                mock.patch.object(vsrv, "_last_frame_png",
                                  side_effect=lambda mp4, png: png), \
                mock.patch.object(vsrv, "_concat_mp4",
                                  side_effect=lambda *a, **k: a[-1]), \
                mock.patch.object(vsrv, "OUTPUT_DIR", "/tmp"), \
                mock.patch.object(vsrv.subprocess, "run", side_effect=fake):
            vsrv.jobs["vid_chain"] = {"status": "queued", "phase": 1}
            vsrv._run_video_job(image_path="start.png", prompt="t", width=832,
                                height=480, length=120, seed=42, job_id="vid_chain",
                                fps=16, seconds=10)
        job = vsrv.jobs["vid_chain"]
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["segments"], 2)
        # 2 сегмента x 2 фазы = 4 сабмита
        self.assertEqual(len(captured), 4)
        # сегментные суффиксы кэша уникальны
        s1 = captured[0]["73"]["inputs"]["latent_suffix"]
        s2 = captured[2]["73"]["inputs"]["latent_suffix"]
        self.assertNotEqual(s1, s2)
        self.assertTrue(s1.endswith("_1") and s2.endswith("_2"))
        # одиночный путь не пострадал
        captured2, fake2 = _captured_submit()
        with mock.patch("urllib.request.urlopen", side_effect=fake2), \
                mock.patch.object(vsrv, "_upload_image", return_value="remote.png"), \
                mock.patch.object(vsrv, "OUTPUT_DIR", "/tmp"):
            vsrv.jobs["vid_single"] = {"status": "queued", "phase": 1}
            vsrv._run_video_job(image_path="start.png", prompt="t", width=832,
                                height=480, length=81, seed=1, job_id="vid_single",
                                fps=16, seconds=None)
        self.assertEqual(len(captured2), 2)

    def test_seconds_schema(self):
        tools = asyncio.run(vsrv.list_tools())
        gen = {t.name: t for t in tools}["generate_video"]
        self.assertIn("seconds", gen.inputSchema["properties"])
        self.assertIn("chain", gen.inputSchema["properties"]["seconds"]["description"])
        self.assertIn("seconds", gen.description)

    def test_seconds_out_of_range(self):
        with tempfile.NamedTemporaryFile(suffix=".png") as fh:
            res = asyncio.run(vsrv.call_tool(
                "generate_video", {"prompt": "x", "image": fh.name,
                                   "resolution": "480p", "aspect": "16:9",
                                   "seconds": 60}))
        self.assertIn("Unsupported seconds", res[0].text)


class ChainEndImageTests(unittest.TestCase):
    """end_image + seconds: FLF2V только в последнем сегменте цепочки."""

    def test_end_image_last_segment_only(self):
        captured, fake = _captured_submit()
        with mock.patch("urllib.request.urlopen", side_effect=fake), \
                mock.patch.object(vsrv, "_upload_image",
                                  side_effect=lambda p: "remote_" + os.path.basename(p)), \
                mock.patch.object(vsrv, "_last_frame_png",
                                  side_effect=lambda mp4, png: png), \
                mock.patch.object(vsrv, "_concat_mp4",
                                  side_effect=lambda *a, **k: a[-1]), \
                mock.patch.object(vsrv, "OUTPUT_DIR", "/tmp"), \
                mock.patch.object(vsrv.time, "sleep"):
            vsrv.jobs["vid_ce"] = {"status": "queued", "phase": 1}
            vsrv._run_video_job(image_path="start.png", prompt="t", width=832,
                                height=480, length=120, seed=1, job_id="vid_ce",
                                fps=16, seconds=10, end_image_path="end.png")
        job = vsrv.jobs["vid_ce"]
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["segments"], 2)
        # сегмент 1 — обычный I2V без end_image-нод
        p1 = captured[0]
        self.assertEqual(p1["10"]["class_type"], "WanImageToVideo")
        self.assertNotIn("16", p1)
        # сегмент 2 — FLF2V с end_image
        p2 = captured[2]
        self.assertEqual(p2["10"]["class_type"], "WanFirstLastFrameToVideo")
        self.assertEqual(p2["16"]["inputs"]["image"], "remote_end.png")


class Flf2vTests(unittest.TestCase):
    """end_image -> FLF2V-граф (WanFirstLastFrameToVideo) и патчи нод."""

    def test_worker_flf2v_graph(self):
        captured, fake = _captured_submit()
        with mock.patch("urllib.request.urlopen", side_effect=fake), \
                mock.patch.object(vsrv, "_upload_image",
                                  side_effect=lambda p: "remote_" + os.path.basename(p)), \
                mock.patch.object(vsrv, "OUTPUT_DIR", "/tmp"), \
                mock.patch.object(vsrv.time, "sleep"):
            vsrv.jobs["vid_flf"] = {"status": "queued", "phase": 1}
            vsrv._run_video_job(image_path="start.png", prompt="t", width=832,
                                height=480, length=81, seed=5, job_id="vid_flf",
                                fps=16, seconds=None, end_image_path="end.png")
        job = vsrv.jobs["vid_flf"]
        self.assertEqual(job["status"], "done")
        p1, p2 = captured[0], captured[1]
        self.assertEqual(p1["10"]["class_type"], "WanFirstLastFrameToVideo")
        self.assertEqual(p1["16"]["inputs"]["image"], "remote_end.png")
        self.assertEqual(p1["10"]["inputs"]["width"], 832)      # INT, не ["33",1]
        self.assertEqual(p1["10"]["inputs"]["end_image"], ["34", 0])
        self.assertEqual(p1["82"]["inputs"]["clip_name"], "clip_vision_h.safetensors")
        self.assertEqual(p1["83"]["inputs"]["image"], ["33", 0])   # start
        self.assertEqual(p1["84"]["inputs"]["image"], ["34", 0])   # end

    def test_worker_i2v_without_end(self):
        captured, fake = _captured_submit()
        with mock.patch("urllib.request.urlopen", side_effect=fake), \
                mock.patch.object(vsrv, "_upload_image", return_value="remote.png"), \
                mock.patch.object(vsrv, "OUTPUT_DIR", "/tmp"), \
                mock.patch.object(vsrv.time, "sleep"):
            vsrv.jobs["vid_i2v"] = {"status": "queued", "phase": 1}
            vsrv._run_video_job(image_path="start.png", prompt="t", width=832,
                                height=480, length=81, seed=5, job_id="vid_i2v",
                                fps=16, seconds=None, end_image_path=None)
        p1 = captured[0]
        self.assertEqual(p1["10"]["class_type"], "WanImageToVideo")
        self.assertNotIn("16", p1)

    def test_end_image_missing(self):
        with tempfile.NamedTemporaryFile(suffix=".png") as fh:
            res = asyncio.run(vsrv.call_tool(
                "generate_video", {"prompt": "x", "image": fh.name,
                                   "resolution": "480p", "aspect": "16:9",
                                   "end_image": "/no/end.png"}))
        self.assertIn("End image not found", res[0].text)


class FpsTests(unittest.TestCase):
    """fps=32 добавляет RIFE-ноды и переключает VHS; 16 — как раньше."""

    def test_default_16_unchanged(self):
        captured, job = _run_job()
        p2 = captured[1]
        self.assertEqual(p2["59"]["inputs"]["images"], ["4", 0])
        self.assertEqual(p2["59"]["inputs"]["frame_rate"], 16)
        self.assertNotIn("90", p2)

    def test_fps32_injects_rife(self):
        captured, job = _run_job(fps=32)
        p2 = captured[1]
        self.assertEqual(job["status"], "done")
        self.assertEqual(p2["90"]["inputs"]["model_name"], "rife_v4.26.safetensors")
        self.assertEqual(p2["91"]["inputs"]["multiplier"], 2)
        self.assertEqual(p2["91"]["inputs"]["images"], ["4", 0])
        self.assertEqual(p2["59"]["inputs"]["images"], ["91", 0])
        self.assertEqual(p2["59"]["inputs"]["frame_rate"], 32)
        # part1 интерполяции не содержит
        self.assertNotIn("90", captured[0])

    def test_fps32_tool_rejects_other(self):
        with tempfile.NamedTemporaryFile(suffix=".png") as fh:
            res = asyncio.run(vsrv.call_tool(
                "generate_video", {"prompt": "x", "image": fh.name,
                                   "resolution": "480p", "aspect": "16:9", "fps": 24}))
        self.assertIn("Unsupported fps", res[0].text)


class ConcatConvertTests(unittest.TestCase):
    """concat_videos/convert_video: контракты инструментов и ffmpeg-пути."""

    def test_handlers_registered(self):
        tools = asyncio.run(vsrv.list_tools())
        names = [t.name for t in tools]
        self.assertIn("concat_videos", names)
        self.assertIn("convert_video", names)

    def test_concat_missing_file(self):
        res = asyncio.run(vsrv.call_tool(
            "concat_videos", {"paths": ["/tmp/a.mp4", "/nonexistent/b.mp4"]}))
        self.assertIn("not found", res[0].text)

    def test_convert_missing_file(self):
        res = asyncio.run(vsrv.call_tool(
            "convert_video", {"path": "/nonexistent/a.mp4"}))
        self.assertIn("not found", res[0].text)

    def test_convert_bad_format(self):
        with tempfile.NamedTemporaryFile(suffix=".mp4") as fh:
            res = asyncio.run(vsrv.call_tool(
                "convert_video", {"path": fh.name, "format": "avi"}))
        self.assertIn("Unsupported format", res[0].text)

    def test_convert_no_changes(self):
        with tempfile.NamedTemporaryFile(suffix=".mp4") as fh:
            res = asyncio.run(vsrv.call_tool(
                "convert_video", {"path": fh.name}))
        self.assertIn("unchanged", res[0].text)

    def test_convert_resize_real_ffmpeg(self):
        # мини-mp4 через ffmpeg, потом ресайз
        src = tempfile.mktemp(suffix=".mp4")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                        "-i", "testsrc=duration=0.5:size=320x240:rate=8",
                        "-pix_fmt", "yuv420p", src], check=True)
        try:
            res = asyncio.run(vsrv.call_tool(
                "convert_video", {"path": src, "max_height": 120}))
            self.assertIn("Video ready", res[0].text)
            out = res[0].text.split("Video ready: ")[1].split(" ")[0]
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=height", "-of", "csv=p=0", out],
                capture_output=True, text=True)
            self.assertEqual(int(probe.stdout.strip()), 120)
        finally:
            for f in (src,):
                if os.path.exists(f):
                    os.remove(f)

    def test_concat_real_ffmpeg(self):
        import subprocess as sp
        a = tempfile.mktemp(suffix=".mp4")
        b = tempfile.mktemp(suffix=".mp4")
        for f in (a, b):
            sp.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                    "-i", f"testsrc=duration=0.5:size=320x240:rate=8",
                    "-pix_fmt", "yuv420p", f], check=True)
        try:
            res = asyncio.run(vsrv.call_tool("concat_videos", {"paths": [a, b]}))
            self.assertIn("2 parts joined", res[0].text)
            out = res[0].text.split("Video ready: ")[1].split(" ")[0]
            probe = sp.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                            "-show_entries", "stream=nb_frames", "-of",
                            "csv=p=0", out], capture_output=True, text=True)
            self.assertGreaterEqual(int(probe.stdout.strip()), 6)
        finally:
            for f in (a, b):
                if os.path.exists(f):
                    os.remove(f)


class AddAudioTests(unittest.TestCase):
    """add_audio: реальные мини-видео/аудио через ffmpeg."""

    def _make_media(self):
        video = tempfile.mktemp(suffix=".mp4")
        audio = tempfile.mktemp(suffix=".wav")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                        "-i", "testsrc=duration=2:size=320x240:rate=8",
                        "-pix_fmt", "yuv420p", video], check=True)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                        "-i", "sine=frequency=440:duration=1.5", audio], check=True)
        return video, audio

    def test_add_audio_basic(self):
        video, audio = self._make_media()
        try:
            res = asyncio.run(vsrv.call_tool(
                "add_audio", {"video": video, "audio": audio}))
            self.assertIn("Video ready", res[0].text)
            out = res[0].text.split("Video ready: ")[1].split(" ")[0]
            # звуковая дорожка есть и короче видео (обрезана по -shortest)
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "a:0",
                 "-show_entries", "stream=codec_name", "-of", "csv=p=0", out],
                capture_output=True, text=True)
            self.assertIn("aac", probe.stdout)
        finally:
            for f in (video, audio, out if "out" in dir() else None):
                if f and os.path.exists(f):
                    os.remove(f)

    def test_add_audio_missing(self):
        res = asyncio.run(vsrv.call_tool(
            "add_audio", {"video": "/no/a.mp4", "audio": "/no/b.wav"}))
        self.assertIn("not found", res[0].text)

    def test_tool_listed(self):
        tools = asyncio.run(vsrv.list_tools())
        self.assertIn("add_audio", [t.name for t in tools])


class UpscaleTests(unittest.TestCase):
    """upscale_video: контракт инструмента и мок-прогон воркера."""

    def test_tool_listed_and_schema(self):
        tools = asyncio.run(vsrv.list_tools())
        up = {t.name: t for t in tools}.get("upscale_video")
        self.assertIsNotNone(up)
        self.assertEqual(up.inputSchema["required"], ["path", "multiplier"])

    def test_missing_file(self):
        res = asyncio.run(vsrv.call_tool(
            "upscale_video", {"path": "/no/x.mp4", "multiplier": 2}))
        self.assertIn("not found", res[0].text)

    def test_wrong_ext(self):
        with tempfile.NamedTemporaryFile(suffix=".avi") as fh:
            res = asyncio.run(vsrv.call_tool(
                "upscale_video", {"path": fh.name, "multiplier": 2}))
        self.assertIn("mp4/webm", res[0].text)

    def test_worker_patches_graph(self):
        captured = []
        counter = {"n": 0}

        def fake_urlopen(req, timeout=None):
            url = getattr(req, "full_url", req)
            if "/prompt" in url:
                counter["n"] += 1
                captured.append(json.loads(req.data.decode())["prompt"])
                return io.BytesIO(json.dumps({"prompt_id": f"pid{counter['n']}"}).encode())
            if "/upload/image" in url:
                return io.BytesIO(b'{"name": "remote.mp4"}')
            if "/view" in url:
                return io.BytesIO(b"MP4")
            if "/history" in url:
                pid = url.rsplit("/", 1)[-1]
                hist = {pid: {"status": {"status_str": "success"},
                              "outputs": {"15": {"images": [{"filename": "SeedVR2Upscale_00001.mp4",
                                                             "subfolder": "", "type": "output"}]}}}}
                return io.BytesIO(json.dumps(hist).encode())
            return io.BytesIO(b"{}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), \
                mock.patch.object(vsrv, "_upload_video", return_value="ups_x_in.mp4"), \
                mock.patch.object(vsrv, "OUTPUT_DIR", "/tmp"), \
                mock.patch.object(vsrv.time, "sleep"):
            vsrv.jobs["up_t"] = {"status": "queued", "phase": 1}
            vsrv._run_upscale_job("in.mp4", 2, "up_t")
        job = vsrv.jobs["up_t"]
        self.assertEqual(job["status"], "done")
        wf = captured[0]
        self.assertEqual(wf["1"]["inputs"]["file"].endswith("in.mp4") or
                         "in.mp4" in wf["1"]["inputs"]["file"], True)
        self.assertEqual(wf["3"]["inputs"]["resize_type"], "scale by multiplier")
        self.assertEqual(wf["3"]["inputs"]["resize_type.multiplier"], 2)
        self.assertEqual(wf["7"]["inputs"]["unet_name"],
                         "seedvr2_3b_fp8_e4m3fn.safetensors")
        self.assertEqual(wf["10"]["inputs"]["steps"], 1)


class MixAudioTests(unittest.TestCase):
    """mix_audio: реальные 2 дорожки через ffmpeg."""

    def _make_wavs(self):
        wavs = []
        for freq in (440, 660):
            f = tempfile.mktemp(suffix=".wav")
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                            "-i", f"sine=frequency={freq}:duration=1.5", f], check=True)
            wavs.append(f)
        return wavs

    def test_mix_two_tracks(self):
        w1, w2 = self._make_wavs()
        try:
            res = asyncio.run(vsrv.call_tool("mix_audio", {"tracks": [
                {"path": w1, "volume": 0.5},
                {"path": w2, "start": 0.5, "fade_out": 0.3}]}))
            self.assertIn("Audio ready", res[0].text)
            out = res[0].text.split("Audio ready: ")[1].split(" ")[0]
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "csv=p=0", out], capture_output=True, text=True)
            self.assertGreaterEqual(float(probe.stdout.strip()), 2.0)  # w2 стартует на 0.5
        finally:
            for f in (w1, w2):
                if os.path.exists(f):
                    os.remove(f)

    def test_single_track_rejected(self):
        w = tempfile.mktemp(suffix=".wav")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                        "-i", "sine=frequency=440:duration=0.5", w], check=True)
        try:
            res = asyncio.run(vsrv.call_tool("mix_audio", {"tracks": [{"path": w}]}))
            self.assertIn("at least 2", res[0].text)
        finally:
            os.remove(w)

    def test_missing_file(self):
        res = asyncio.run(vsrv.call_tool("mix_audio", {"tracks": [
            {"path": "/no/a.wav"}, {"path": "/no/b.wav"}]}))
        self.assertIn("not found", res[0].text)

    def test_tool_listed(self):
        tools = asyncio.run(vsrv.list_tools())
        self.assertIn("mix_audio", [t.name for t in tools])


class LipSyncTests(unittest.TestCase):
    """lip_sync: контракт и мок-прогон воркера (node 1/3/4 патчи)."""

    def test_tool_listed_and_required(self):
        tools = asyncio.run(vsrv.list_tools())
        ls = {t.name: t for t in tools}.get("lip_sync")
        self.assertIsNotNone(ls)
        self.assertEqual(sorted(ls.inputSchema["required"]), ["audio", "video"])

    def test_missing_files(self):
        res = asyncio.run(vsrv.call_tool(
            "lip_sync", {"video": "/no/v.mp4", "audio": "/no/a.wav"}))
        self.assertIn("not found", res[0].text)

    def test_worker_patches_graph(self):
        counter = {"n": 0}

        def fake_urlopen(req, timeout=None):
            url = getattr(req, "full_url", req)
            if "/prompt" in url:
                counter["n"] += 1
                return io.BytesIO(json.dumps(
                    {"prompt_id": f"pid{counter['n']}"}).encode())
            if "/upload/image" in url:
                return io.BytesIO(b'{"name": "remote_file"}')
            if "/view" in url:
                return io.BytesIO(b"MP4")
            if "/history" in url:
                pid = url.rsplit("/", 1)[-1]
                hist = {pid: {"status": {"status_str": "success"},
                              "outputs": {"6": {"images": [{"filename": "LatentSyncOut_00001_.mp4",
                                                            "subfolder": "", "type": "output"}]}}}}
                return io.BytesIO(json.dumps(hist).encode())
            return io.BytesIO(b"{}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), \
                mock.patch.object(vsrv, "_upload_video", return_value="ups_x_v.mp4"), \
                mock.patch.object(vsrv, "_upload_audio", return_value="aud_x_a.wav"), \
                mock.patch.object(vsrv, "OUTPUT_DIR", "/tmp"), \
                mock.patch.object(vsrv.time, "sleep"):
            vsrv.jobs["lip_t"] = {"status": "queued", "phase": 1}
            vsrv._run_lipsync_job("in.mp4", "in.wav", 2.0, 12, "lip_t")
        job = vsrv.jobs["lip_t"]
        self.assertEqual(job["status"], "done")

        # проверить патчи графа отдельным прогоном с захватом
        captured = []
        counter["n"] = 0

        def fake2(req, timeout=None):
            url = getattr(req, "full_url", req)
            if "/prompt" in url:
                counter["n"] += 1
                captured.append(json.loads(req.data.decode())["prompt"])
                return io.BytesIO(json.dumps({"prompt_id": f"p{counter['n']}"}).encode())
            if "/upload/image" in url:
                return io.BytesIO(b'{"name": "r"}')
            if "/view" in url:
                return io.BytesIO(b"M")
            if "/history" in url:
                pid = url.rsplit("/", 1)[-1]
                hist = {pid: {"status": {"status_str": "success"},
                              "outputs": {"6": {"images": [{"filename": "o.mp4",
                                                            "subfolder": "", "type": "output"}]}}}}
                return io.BytesIO(json.dumps(hist).encode())
            return io.BytesIO(b"{}")

        with mock.patch("urllib.request.urlopen", side_effect=fake2), \
                mock.patch.object(vsrv, "_upload_video", return_value="v.mp4"), \
                mock.patch.object(vsrv, "_upload_audio", return_value="a.wav"), \
                mock.patch.object(vsrv, "OUTPUT_DIR", "/tmp"), \
                mock.patch.object(vsrv.time, "sleep"):
            vsrv.jobs["lip_t2"] = {"status": "queued", "phase": 1}
            vsrv._run_lipsync_job("v.mp4", "a.wav", 1.2, 10, "lip_t2")
        wf = captured[0]
        self.assertEqual(wf["1"]["inputs"]["file"], "v.mp4")
        self.assertEqual(wf["3"]["inputs"]["audio"], "a.wav")
        self.assertEqual(wf["4"]["inputs"]["lips_expression"], 1.2)
        self.assertEqual(wf["4"]["inputs"]["inference_steps"], 10)
        self.assertEqual(wf["4"]["class_type"], "LatentSyncNode")


class SfxTests(unittest.TestCase):
    """generate_sfx: мок-прогон (SaveAudio outputs -> flac)."""

    def test_tool_listed(self):
        tools = asyncio.run(vsrv.list_tools())
        self.assertIn("generate_sfx", [t.name for t in tools])

    def test_worker_fetches_flac(self):
        counter = {"n": 0}

        def fake_urlopen(req, timeout=None):
            url = getattr(req, "full_url", req)
            if "/prompt" in url:
                counter["n"] += 1
                return io.BytesIO(json.dumps({"prompt_id": f"p{counter['n']}"}).encode())
            if "/view" in url:
                return io.BytesIO(b"FLAC")
            if "/history" in url:
                pid = url.rsplit("/", 1)[-1]
                hist = {pid: {"status": {"status_str": "success"},
                              "outputs": {"8": {"audios": [{"filename": "SFX_sfx_t_00001.flac",
                                                            "subfolder": "", "type": "output"}]}}}}
                return io.BytesIO(json.dumps(hist).encode())
            return io.BytesIO(b"{}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), \
                mock.patch.object(vsrv, "OUTPUT_DIR", "/tmp"), \
                mock.patch.object(vsrv.time, "sleep"):
            vsrv.jobs["sfx_t"] = {"status": "queued", "phase": 1}
            vsrv._run_sfx_job("heavy rain on wood", 10, "sfx_t")
        job = vsrv.jobs["sfx_t"]
        self.assertEqual(job["status"], "done")
        self.assertTrue(job["path"].endswith(".flac"))

    @staticmethod
    def _tone(path, freq, dur=2.0, vol=0.3, silence=0.0):
        src = "anullsrc=r=22050:cl=mono:d=%f" % silence if silence else None
        if src:
            cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", src, "-f", "lavfi",
                   "-i", f"sine=frequency={freq}:duration={dur}", "-filter_complex",
                   "[0:a][1:a]concat=n=2:v=0:a=1", path]
        else:
            cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                   f"sine=frequency={freq}:duration={dur}", "-filter_complex",
                   f"volume={vol}", path]
        subprocess.run(cmd, check=True)
        return path

    def test_rumble_detection(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        rumble = self._tone(os.path.join(d, "r.flac"), 40)
        good = self._tone(os.path.join(d, "g.flac"), 1000, vol=0.2)
        quiet = self._tone(os.path.join(d, "q.flac"), 1000, vol=0.0005)
        silent = self._tone(os.path.join(d, "s.flac"), 1000, dur=0.01, silence=2.0)
        self.assertTrue(vsrv._sfx_is_rumble(vsrv._sfx_features(rumble)))
        self.assertFalse(vsrv._sfx_is_rumble(vsrv._sfx_features(good)))
        self.assertTrue(vsrv._sfx_is_rumble(vsrv._sfx_features(quiet)))
        self.assertTrue(vsrv._sfx_is_rumble(vsrv._sfx_features(silent)))
        self.assertFalse(vsrv._sfx_is_rumble(None))

    def test_normalize_brings_level_up(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        p = self._tone(os.path.join(d, "n.flac"), 880, vol=0.002)
        before = vsrv._sfx_features(p)["rms_db"]
        vsrv._sfx_normalize(p)
        after = vsrv._sfx_features(p)["rms_db"]
        self.assertGreater(after, before + 15, (before, after))
        self.assertFalse(os.path.exists(p + ".norm.flac"))

    def test_worker_rerolls_on_rumble(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        bad = self._tone(os.path.join(d, "SFX_a_00001.flac"), 35)
        good = self._tone(os.path.join(d, "SFX_a_00002.flac"), 1200, vol=0.2)
        paths = [bad, good]
        submitted = []

        def fake_submit(wf, patch):
            submitted.append(patch["6"]["seed"])
            return f"p{len(submitted)}"
        with mock.patch.object(vsrv, "_submit", fake_submit), \
             mock.patch.object(vsrv, "_wait_phase", lambda pid, j, dl: {}), \
             mock.patch.object(vsrv, "_fetch_output_audio", lambda pid: paths.pop(0)):
            vsrv.jobs["sfx_a"] = {"status": "queued", "phase": 1}
            vsrv._run_sfx_job("x", 5, "sfx_a")
        job = vsrv.jobs["sfx_a"]
        self.assertEqual(job["status"], "done", job)
        self.assertEqual(job["attempt"], 2)
        self.assertEqual(len(submitted), 2)
        self.assertNotEqual(submitted[0], submitted[1])
        self.assertTrue(job["path"].endswith("00002.flac"))
        self.assertFalse(os.path.exists(bad))      # отбракованный удалён
        self.assertTrue(os.path.exists(good))

    def test_worker_gives_up_with_warning(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        paths = [self._tone(os.path.join(d, f"SFX_b_{i:05d}.flac"), 35 + i) for i in range(5)]
        names = list(paths)
        with mock.patch.object(vsrv, "_submit", lambda wf, patch: f"p{len(paths)}"), \
             mock.patch.object(vsrv, "_wait_phase", lambda pid, j, dl: {}), \
             mock.patch.object(vsrv, "_fetch_output_audio", lambda pid: paths.pop(0)):
            vsrv.jobs["sfx_b"] = {"status": "queued", "phase": 1}
            vsrv._run_sfx_job("x", 5, "sfx_b")
        job = vsrv.jobs["sfx_b"]
        self.assertEqual(job["status"], "done", job)
        self.assertIn("WARNING", job["note"])
        self.assertEqual(job["attempt"], vsrv.SFX_ATTEMPTS)
        text = vsrv._content_for_result(job)[0].text
        self.assertIn("WARNING", text)
        # из трёх прогнанных файлов остаётся только лучший
        self.assertEqual(sum(os.path.exists(p) for p in names[:vsrv.SFX_ATTEMPTS]), 1)


class TtsMusicTests(unittest.TestCase):
    """tts / generate_music: HTTP-контракт к audio_tools-сервису."""

    class FakeResp(io.BytesIO):
        headers = {"Content-Type": "audio/wav"}

    def test_tools_listed(self):
        tools = asyncio.run(vsrv.list_tools())
        names = [t.name for t in tools]
        self.assertIn("tts", names)
        self.assertIn("generate_music", names)

    def test_tts_posts_json_and_saves(self):
        captured = []

        def fake_pc(mode, params, out_name):
            captured.append((mode, params, out_name))
            open(out_name, "wb").write(b"RIFF")
            return out_name

        with mock.patch.object(vsrv, "_pc_audio", side_effect=fake_pc), \
                mock.patch.object(vsrv, "OUTPUT_DIR", "/tmp"):
            res = asyncio.run(vsrv.call_tool(
                "tts", {"text": "привет", "speed": 1.2}))
        self.assertIn("Audio ready", res[0].text)
        mode, payload, out_name = captured[0]
        self.assertEqual(mode, "tts")
        self.assertEqual(payload["text"], "привет")
        self.assertEqual(payload["speed"], 1.2)
        self.assertNotIn("ref_audio_b64", payload)
        self.assertTrue(out_name.startswith("tts_"))

    def test_tts_ref_audio_b64(self):
        captured = []

        def fake_pc(mode, params, out_name):
            captured.append(params)
            open(out_name, "wb").write(b"RIFF")
            return out_name

        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as fh:
            fh.write(b"RIFF0000")
            path = fh.name
        try:
            with mock.patch.object(vsrv, "_pc_audio", side_effect=fake_pc), \
                    mock.patch.object(vsrv, "OUTPUT_DIR", "/tmp"):
                import base64 as b64
                res = asyncio.run(vsrv.call_tool(
                    "tts", {"text": "x", "ref_audio": path, "ref_text": "тест"}))
            self.assertIn("ref_audio_b64", captured[0])
            self.assertEqual(captured[0]["ref_audio_b64"],
                             b64.b64encode(b"RIFF0000").decode())
            self.assertEqual(captured[0]["ref_text"], "тест")
        finally:
            os.remove(path)

    def test_tts_ref_missing(self):
        res = asyncio.run(vsrv.call_tool(
            "tts", {"text": "x", "ref_audio": "/no/voice.wav"}))
        self.assertIn("not found", res[0].text)

    def test_music_posts(self):
        captured = []

        def fake_pc(mode, params, out_name):
            captured.append((mode, params))
            open(out_name, "wb").write(b"RIFF")
            return out_name

        with mock.patch.object(vsrv, "_pc_audio", side_effect=fake_pc), \
                mock.patch.object(vsrv, "OUTPUT_DIR", "/tmp"):
            res = asyncio.run(vsrv.call_tool(
                "generate_music", {"prompt": "lofi", "seconds": 15}))
        self.assertIn("Audio ready", res[0].text)
        mode, payload = captured[0]
        self.assertEqual(mode, "music")
        self.assertEqual(payload, {"prompt": "lofi", "seconds": 15})

    def test_music_service_error(self):
        class Err(io.BytesIO):
            pass
        def fake_pc(mode, params, out_name):
            raise RuntimeError("PC command failed: boom")
        with mock.patch.object(vsrv, "_pc_audio", side_effect=fake_pc), \
                mock.patch.object(vsrv, "OUTPUT_DIR", "/tmp"):
            res = asyncio.run(vsrv.call_tool(
                "generate_music", {"prompt": "x", "seconds": 10}))
        self.assertTrue("boom" in res[0].text, res[0].text)


class ForeignPhotoCheckTests(unittest.TestCase):
    """check_image comfy-video получил ФОТО-задачу: инлайн-картинка по готовности,
    прогресс без видео-фаз."""

    def _rec(self, **kw):
        base = {"status": "queued", "kind": "image", "path": "/tmp/x.png"}
        base.update(kw)
        return base

    def test_photo_done_inline(self):
        import base64 as b64
        png = tempfile.mktemp(suffix=".png")
        with open(png, "wb") as fh:
            fh.write(b"\x89PNG fake")
        try:
            with mock.patch.object(vsrv.jobstore, "poll",
                                   return_value=self._rec(status="done", path=png,
                                                          seed=5)):
                res = vsrv._foreign_check("j", wait=1)
            self.assertEqual(res[0].type, "image")
            self.assertEqual(b64.b64decode(res[0].data), b"\x89PNG fake")
            self.assertIn("Image ready", res[1].text)
        finally:
            os.remove(png)

    def test_photo_progress_no_phases(self):
        with mock.patch.object(vsrv.jobstore, "poll",
                               return_value=self._rec(
                                   progress={"value": 5, "max": 8})):
            res = vsrv._foreign_check("j", wait=1)
        self.assertIn("5/8 steps", res[0].text)
        self.assertNotIn("High-noise", res[0].text)   # фото-задача — без видео-фаз

    def test_video_job_still_has_phases(self):
        with mock.patch.object(vsrv.jobstore, "poll",
                               return_value=self._rec(
                                   kind="video", phase=2,
                                   progress={"value": 1, "max": 2})):
            res = vsrv._foreign_check("j", wait=1)
        self.assertIn("Low-noise pass", res[0].text)


class VoicesTests(unittest.TestCase):
    """Референсы голосов: список, tts(voice=...), выбор фрагмента."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p_dir = mock.patch.object(vsrv, "VOICES_DIR", self.tmp.name)
        p_dir.start(); self.addCleanup(p_dir.stop)
        d = self.tmp.name
        # короткий тон 24 кГц — чтобы у пары был реальный wav
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                        "-i", "sine=frequency=440:duration=1", "-ar", "24000",
                        "-ac", "1", os.path.join(d, "joe.wav")], check=True)
        with open(os.path.join(d, "joe.txt"), "w", encoding="utf-8") as fh:
            fh.write("Привет, как дела.\n")
        # имя с дефисом — как у реальных референсов пользователя (mike-r-1)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                        "-i", "sine=frequency=440:duration=1", "-ar", "24000",
                        "-ac", "1", os.path.join(d, "mike-r-1.wav")], check=True)
        with open(os.path.join(d, "mike-r-1.txt"), "w", encoding="utf-8") as fh:
            fh.write("Привет, как дела.\n")
        # wav без транскрипта в список не попадает
        with open(os.path.join(d, "orphan.wav"), "wb") as fh:
            fh.write(b"RIFF")

    def _call(self, name, args):
        return asyncio.run(vsrv.call_tool(name, args))

    def test_list_voices_pairs_only(self):
        text = self._call("list_voices", {})[0].text
        self.assertIn("joe", text)
        self.assertIn("Привет, как дела.", text)
        self.assertNotIn("orphan", text)

    def test_list_voices_empty(self):
        with mock.patch.object(vsrv, "VOICES_DIR", os.path.join(self.tmp.name, "nope")):
            text = self._call("list_voices", {})[0].text
        self.assertIn("No saved voices", text)

    def test_normalize_stress(self):
        n = vsrv._normalize_stress
        self.assertEqual(n("молок'о"), "молок+о")
        self.assertEqual(n("м’олоко"), "м+олоко")          # знак перед ударной гласной
        self.assertEqual(n("мол’око"), "мол+око")
        self.assertEqual(n("мя'ч"), "мя'ч")                   # перед согласной — не ударение
        self.assertEqual(n("зам´ок"), "зам+ок")
        self.assertEqual(n("съ'ешь 'этих м'ягких бул'ок"), "съ+ешь +этих м+ягких бул+ок")
        self.assertEqual(n("молок+о"), "молок+о")            # уже правильно
        self.assertEqual(n("Привет, как дела?"), "Привет, как дела?")
        self.assertEqual(n("I don't know"), "I don't know")   # английский не трогаем
        self.assertEqual(n("rock 'n' roll"), "rock 'n' roll")
        self.assertEqual(n(""), "")

    def test_tts_apostrophe_stress_is_converted(self):
        cap = {}
        with mock.patch.object(vsrv, "_pc_audio", lambda m, p, o: cap.update(p) or o), \
             mock.patch.object(vsrv, "_video_duration", lambda p: 1.0):
            self._call("tts", {"text": "Выпей молок'а"})
        self.assertEqual(cap["text"], "Выпей молок+а")

    def test_tts_voice_resolves_sample_and_transcript(self):
        cap = {}

        def fake(mode, params, out):
            cap.update(params)
            return os.path.join(self.tmp.name, out)
        with mock.patch.object(vsrv, "_pc_audio", fake), \
             mock.patch.object(vsrv, "_video_duration", lambda p: 2.0):
            res = self._call("tts", {"voice": "JOE", "text": "Раз два"})
        self.assertTrue(res[0].text.startswith("Audio ready"))
        self.assertTrue(cap["ref_audio_b64"].startswith("UklGR"))     # RIFF в base64
        self.assertEqual(cap["ref_text"], "Привет, как дела.")
        self.assertEqual(cap["speed"], 0.9)

    def test_tts_voice_name_with_dash_regression(self):
        """2026-12-12: поиск нормализовал '-' в '_' только у запроса — имя
        'mike-r-1' из list_voices «не находилось»."""
        cap = {}
        with mock.patch.object(vsrv, "_pc_audio", lambda m, p, o: cap.update(p) or o), \
             mock.patch.object(vsrv, "_video_duration", lambda p: 1.0):
            res = self._call("tts", {"voice": "mike-r-1", "text": "x"})
        self.assertTrue(res[0].text.startswith("Audio ready"), res[0].text)
        self.assertEqual(cap["ref_text"], "Привет, как дела.")

    def test_tts_ref_audio_without_ref_text_is_transcribed(self):
        cap = {}
        fake_w = mock.Mock(return_value={"text": "Само распознанный текст",
                                         "segments": [], "language": "ru"})
        with mock.patch.object(vsrv, "_pc_audio", lambda m, p, o: cap.update(p) or o), \
             mock.patch.object(vsrv, "_whisper_file", fake_w), \
             mock.patch.object(vsrv, "_video_duration", lambda p: 1.0):
            res = self._call("tts", {"ref_audio": os.path.join(self.tmp.name, "joe.wav"),
                                     "text": "Раз два"})
        self.assertTrue(res[0].text.startswith("Audio ready"), res[0].text)
        self.assertEqual(cap["ref_text"], "Само распознанный текст")
        self.assertIn('ref_text (auto)', res[0].text)
        self.assertTrue(cap["ref_audio_b64"].startswith("UklGR"))

    def test_tts_ref_audio_explicit_ref_text_skips_whisper(self):
        fake_w = mock.Mock()
        with mock.patch.object(vsrv, "_pc_audio", lambda m, p, o: o), \
             mock.patch.object(vsrv, "_whisper_file", fake_w), \
             mock.patch.object(vsrv, "_video_duration", lambda p: 1.0):
            self._call("tts", {"ref_audio": os.path.join(self.tmp.name, "joe.wav"),
                               "ref_text": "Явный текст", "text": "x"})
        fake_w.assert_not_called()

    def test_tighten_ref_shortens_pauses_only(self):
        # 1 с тона, 2 с тишины, 1 с тона -> пауза схлопывается, оба тона на месте
        src = os.path.join(self.tmp.name, "gap.wav")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                        "-i", "sine=frequency=440:duration=1", "-f", "lavfi",
                        "-i", "anullsrc=r=24000:cl=mono:d=2", "-f", "lavfi",
                        "-i", "sine=frequency=440:duration=1", "-filter_complex",
                        "[0:a][1:a][2:a]concat=n=3:v=0:a=1,aformat=sample_rates=24000:channel_layouts=mono",
                        src], check=True)
        out = vsrv._tighten_ref(src)
        self.addCleanup(lambda: os.path.exists(out) and os.remove(out))
        dur = vsrv._video_duration(out)
        self.assertLess(dur, 2.6, dur)
        self.assertGreater(dur, 1.9, dur)

    def test_trim_silence_cuts_edges(self):
        src = os.path.join(self.tmp.name, "pad.wav")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                        "-i", "anullsrc=r=24000:cl=mono:d=2", "-f", "lavfi",
                        "-i", "sine=frequency=440:duration=1", "-f", "lavfi",
                        "-i", "anullsrc=r=24000:cl=mono:d=2", "-filter_complex",
                        "[0:a][1:a][2:a]concat=n=3:v=0:a=1,aformat=sample_rates=24000:channel_layouts=mono",
                        src], check=True)
        vsrv._trim_silence(src)
        self.assertLess(vsrv._video_duration(src), 1.6)
        vsrv._trim_silence(os.path.join(self.tmp.name, "missing.wav"))   # no-op

    def test_tts_voice_name_normalized_on_lookup(self):
        with mock.patch.object(vsrv, "_pc_audio", lambda m, p, o: o), \
             mock.patch.object(vsrv, "_video_duration", lambda p: 1.0):
            res = self._call("tts", {"voice": " joe ", "text": "x"})
        self.assertTrue(res[0].text.startswith("Audio ready"))

    def test_tts_voice_unknown_lists_saved(self):
        res = self._call("tts", {"voice": "mary", "text": "x"})
        self.assertIn("not found", res[0].text)
        self.assertIn("joe", res[0].text)

    def test_tts_explicit_ref_text_wins(self):
        cap = {}
        with mock.patch.object(vsrv, "_pc_audio",
                               lambda m, p, o: cap.update(p) or o), \
             mock.patch.object(vsrv, "_video_duration", lambda p: 1.0):
            self._call("tts", {"voice": "joe", "text": "x", "ref_text": "Другой текст"})
        self.assertEqual(cap["ref_text"], "Другой текст")

    def test_voice_name_normalize(self):
        self.assertEqual(vsrv._voice_name("Ghost Auto"), "ghost_auto")
        self.assertEqual(vsrv._voice_name("mike-1"), "mike_1")
        self.assertEqual(vsrv._voice_name("Джо"), "")
        self.assertEqual(vsrv._voice_name("Joe"), "joe")

    def test_pick_voice_window_prefers_target(self):
        regs = [(0, 3), (3.5, 9), (20, 23), (23.4, 26), (26.5, 29)]
        self.assertEqual(vsrv._pick_voice_window(regs), (0, 9))
        self.assertEqual(vsrv._pick_voice_window([(0, 2)]), (0, 2))
        self.assertIsNone(vsrv._pick_voice_window([]))

    def test_pick_voice_window_avoids_long_gap(self):
        # 0-9 c паузой 2 с внутри хуже, чем цельный кусок 8 с
        self.assertEqual(vsrv._pick_voice_window([(0, 4), (6, 9), (30, 38)]), (30, 38))

    def test_speech_regions_parsing(self):
        err = ("[silencedetect] silence_start: 1.5\n"
               "[silencedetect] silence_end: 2.0 | silence_duration: 0.5\n")
        run = mock.Mock(returncode=0, stderr=err, stdout="")
        with mock.patch.object(vsrv.subprocess, "run", return_value=run), \
             mock.patch.object(vsrv, "_video_duration", lambda p: 5.0):
            self.assertEqual(vsrv._speech_regions("x.wav"), [(0, 1.5), (2.0, 5.0)])

    def test_has_words(self):
        self.assertFalse(vsrv._has_words("..."))
        self.assertFalse(vsrv._has_words(""))
        self.assertTrue(vsrv._has_words("Привет"))
        self.assertTrue(vsrv._has_words("1 2"))

    def test_whisper_json_parses_whisper_cli_format(self):
        obj = {"result": {"language": "ru"}, "transcription": [
            {"timestamps": {"from": "00:00:00,000", "to": "00:00:02,500"},
             "offsets": {"from": 0, "to": 2500}, "text": " Привет."}]}

        def fake_run(cmd, **kw):
            with open(cmd[cmd.index("-of") + 1] + ".json", "w", encoding="utf-8") as fh:
                json.dump(obj, fh, ensure_ascii=False)
            return mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(vsrv.subprocess, "run", side_effect=fake_run):
            res = vsrv._whisper_json("x.wav")
        self.assertEqual(res["text"], "Привет.")
        self.assertEqual(res["segments"], [{"start": 0.0, "end": 2.5, "text": "Привет."}])
        self.assertEqual(res["language"], "ru")
        self.assertEqual(vsrv._whisper_txt(res), "[00:00:00.000 --> 00:00:02.500] Привет.")

    def test_list_attachments(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        for i, (fn, orig) in enumerate((
                ("1 - a.m4a", "голос.m4a"), ("2 - b.mp4", None), ("3 - c.jpg", None))):
            with open(os.path.join(d, fn), "wb") as fh:
                fh.write(b"x")
            os.utime(os.path.join(d, fn), (1000 + i, 1000 + i))
            if orig:
                with open(os.path.join(d, fn + ".metadata.json"), "w", encoding="utf-8") as fh:
                    json.dump({"originalName": orig}, fh)
        with mock.patch.object(vsrv, "ATTACH_DIR", d), \
             mock.patch.object(vsrv, "_video_duration", lambda p: 3.5):
            res = self._call("list_attachments", {"limit": 5})
            self.assertEqual([a_["path"] for a_ in vsrv._list_attachments()],
                             [os.path.join(d, "2 - b.mp4"), os.path.join(d, "1 - a.m4a")])
            self.assertEqual(vsrv._list_attachments()[1]["name"], "голос.m4a")
        text = res[0].text
        self.assertIn("голос.m4a", text)
        self.assertIn("3.5 s", text)
        self.assertNotIn("jpg", text)
        with mock.patch.object(vsrv, "ATTACH_DIR", os.path.join(d, "nope")):
            self.assertIn("No audio/video attachments", self._call("list_attachments", {})[0].text)

    def test_create_voice_default_path_is_newest_attachment(self):
        cap = {}

        def fake(name, src, *a):
            cap["src"] = src
            return {"name": "x", "wav": "/v/x.wav", "txt": "/v/x.txt",
                    "duration": 7.0, "text": "текст", "language": "ru"}, None
        with mock.patch.object(vsrv, "_create_voice", fake), \
             mock.patch.object(vsrv, "_newest_attachment",
                               lambda: {"path": "/att/new.m4a"}), \
             mock.patch.object(vsrv, "_video_duration", lambda p: 7.0):
            res = self._call("create_voice", {"name": "x"})
        self.assertEqual(cap["src"], "/att/new.m4a")
        self.assertIn("saved from new.m4a", res[0].text)
        with mock.patch.object(vsrv, "_newest_attachment", lambda: None):
            self.assertIn("No audio/video attachment", self._call("create_voice", {"name": "x"})[0].text)

    def test_extract_audio_no_file_and_bad_format(self):
        self.assertIn("not found", self._call("extract_audio", {"path": "/nope.mp4"})[0].text)
        self.assertIn("Unsupported", self._call(
            "extract_audio", {"path": __file__, "format": "wma"})[0].text)

    def test_transcribe_missing_file(self):
        self.assertIn("not found", self._call("transcribe_audio", {"path": "/nope.wav"})[0].text)

    def test_create_voice_errors(self):
        for args, needle in (
                ({"name": "Джо", "path": "/nope.wav"}, "letters or digits"),
                ({"name": "joe2", "path": "/nope.wav"}, "not found"),
                ({"name": "joe", "path": __file__}, "already exists")):
            self.assertIn(needle, self._call("create_voice", args)[0].text)


class ConvertAudioTests(unittest.TestCase):
    """convert_audio: реальные конвертации wav -> mp3/m4a."""

    def _make_wav(self):
        f = tempfile.mktemp(suffix=".wav")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                        "-i", "sine=frequency=440:duration=0.5", f], check=True)
        return f

    def test_wav_to_mp3(self):
        src = self._make_wav()
        try:
            res = asyncio.run(vsrv.call_tool(
                "convert_audio", {"path": src, "format": "mp3"}))
            self.assertIn("Audio ready", res[0].text)
            out = res[0].text.split("Audio ready: ")[1].split(" ")[0]
            self.assertTrue(out.endswith("_c.mp3"))
            self.assertTrue(os.path.exists(out))
        finally:
            os.remove(src)
            if os.path.exists(src.replace(".wav", "_c.mp3")):
                os.remove(src.replace(".wav", "_c.mp3"))

    def test_wav_to_m4a(self):
        src = self._make_wav()
        try:
            res = asyncio.run(vsrv.call_tool(
                "convert_audio", {"path": src, "format": "m4a"}))
            out = res[0].text.split("Audio ready: ")[1].split(" ")[0]
            self.assertTrue(out.endswith("_c.m4a"))
        finally:
            os.remove(src)
            if os.path.exists(src.replace(".wav", "_c.m4a")):
                os.remove(src.replace(".wav", "_c.m4a"))

    def test_bad_format(self):
        src = self._make_wav()
        try:
            res = asyncio.run(vsrv.call_tool(
                "convert_audio", {"path": src, "format": "wma"}))
            self.assertIn("unsupported format", res[0].text)
        finally:
            os.remove(src)

    def test_tool_listed(self):
        tools = asyncio.run(vsrv.list_tools())
        self.assertIn("convert_audio", [t.name for t in tools])


class MusicChainTests(unittest.TestCase):
    """generate_music(seconds>30): цепочка music_continue, итог подрезан."""

    def test_chain_60s(self):
        prompts = []

        def fake_pc(mode, params, out_name):
            prompts.append({"mode": mode, **params})
            p = os.path.join("/tmp", out_name)
            open(p, "wb").write(b"RIFF")
            return p

        # длительности: p1=20с, после p2=48с >= 60-0.5? нет -> ещё шаг; упростим:
        # сервис возвращает "хвост+продолжение", эмулируем рост: mock ffprobe
        durations = {"p1": 20.0}

        def fake_duration(path):
            if "p1." in path:
                return 20.0
            if "_m2." in path:
                return 50.0
            if "_final." in path:
                return 60.0
            return 60.0

        with mock.patch.object(vsrv, "_pc_audio", side_effect=fake_pc), \
                mock.patch.object(vsrv, "_wav_duration", side_effect=fake_duration), \
                mock.patch.object(vsrv, "_tail_b64", return_value="QUJD"), \
                mock.patch.object(vsrv, "OUTPUT_DIR", "/tmp"), \
                mock.patch.object(vsrv.subprocess, "run") as mock_run:
            vsrv.jobs["mus_t"] = {"status": "queued"}
            vsrv._run_music_chain_job("lofi", 60, "mus_t")
        job = vsrv.jobs["mus_t"]
        self.assertEqual(job["status"], "done")
        self.assertTrue(len(prompts) >= 2)          # /music + минимум 1 continue
        self.assertEqual(prompts[0]["mode"], "music")
        self.assertEqual(prompts[0]["seconds"], 30)
        cont = [p for p in prompts if p["mode"] == "music_continue"]
        self.assertEqual(cont[0]["audio_b64"], "QUJD")

    def test_schema_300_and_continue(self):
        tools = asyncio.run(vsrv.list_tools())
        gen = {t.name: t for t in tools}["generate_music"]
        self.assertEqual(gen.inputSchema["properties"]["seconds"]["maximum"], 300)
        self.assertIn("continue_from", gen.inputSchema["properties"])

    def test_continue_missing(self):
        res = asyncio.run(vsrv.call_tool(
            "generate_music", {"prompt": "x", "seconds": 60,
                               "continue_from": "/no/a.wav"}))
        self.assertIn("not found", res[0].text)


class ForeignCheckTests(unittest.TestCase):
    """Чужие job_id идут через общий jobstore."""

    def test_foreign_done(self):
        with mock.patch.object(vsrv.jobstore, "poll", return_value={
                "status": "done", "path": "/tmp/v.mp4", "seed": 7}):
            res = vsrv._foreign_check("vid_x")
        self.assertIn("Video ready: /tmp/v.mp4", res[0].text)

    def test_foreign_unknown(self):
        with mock.patch.object(vsrv.jobstore, "poll", return_value=None):
            res = vsrv._foreign_check("vid_x")
        self.assertIn("Unknown job_id", res[0].text)

    def test_foreign_photo_without_kind_is_not_video(self):
        """Фото-задача с kind=None (чужой клиент) не должна отвечать
        «Video ready: …png» — маршрутизация по расширению результата."""
        with tempfile.TemporaryDirectory() as tmp:
            png = os.path.join(tmp, "out.png")
            with open(png, "wb") as fh:
                fh.write(b"png")
            with mock.patch.object(vsrv.jobstore, "poll", return_value={
                    "status": "done", "path": png, "seed": 1, "kind": None}):
                res = vsrv._foreign_check("job_x")
        self.assertIn(f"Image ready: {png}", res[-1].text)
        self.assertNotIn("Video ready", res[-1].text)

    def test_foreign_3d_without_kind_is_not_video(self):
        with mock.patch.object(vsrv.jobstore, "poll", return_value={
                "status": "done", "path": "/tmp/m.glb", "kind": None}):
            res = vsrv._foreign_check("job_x")
        self.assertIn("3D preview: /tmp/m.glb", res[0].text)

    def test_foreign_active_job_without_path_still_video_style(self):
        # активная задача без пути: kind=None должен остаться в видео-ветке (фазы)
        with mock.patch.object(vsrv.jobstore, "poll", return_value={
                "status": "running", "kind": None, "progress": {"value": 1, "max": 2},
                "phase": 1}):
            res = vsrv._foreign_check("vid_x")
        self.assertIn("Still rendering", res[0].text)
        self.assertNotIn("Image ready", res[0].text)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class ExtractFrameTests(unittest.TestCase):
    """extract_frame: кадр из готового видео (first/last/time) в OUTPUT_DIR."""

    def _clip(self):
        path = os.path.join(tempfile.mkdtemp(), "clip.mp4")
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
             "-i", "testsrc=duration=1:size=128x128:rate=8",
             "-pix_fmt", "yuv420p", path], check=True)
        return path

    def test_last_frame_real_ffmpeg(self):
        clip = self._clip()
        self.addCleanup(shutil.rmtree, os.path.dirname(clip), True)
        out_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, out_dir, True)
        with mock.patch.object(vsrv, "OUTPUT_DIR", out_dir):
            res = asyncio.run(vsrv.call_tool("extract_frame", {"path": clip}))
        out = os.path.join(out_dir, "frame_clip_last.png")
        self.assertTrue(os.path.isfile(out))
        self.assertIn(f"Image ready: {out}", res[-1].text)
        self.assertEqual(res[0].type, "image")
        self.assertGreater(os.path.getsize(out), 0)

    def test_first_and_time_frames(self):
        clip = self._clip()
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, os.path.dirname(clip), True)
        self.addCleanup(shutil.rmtree, d, True)
        with mock.patch.object(vsrv, "OUTPUT_DIR", d):
            asyncio.run(vsrv.call_tool("extract_frame", {"path": clip, "position": "first"}))
            asyncio.run(vsrv.call_tool("extract_frame", {"path": clip, "time": 0.5, "format": "jpg"}))
        self.assertTrue(os.path.isfile(os.path.join(d, "frame_clip_first.png")))
        self.assertTrue(os.path.isfile(os.path.join(d, "frame_clip_500.jpg")))

    def test_bad_args(self):
        res = asyncio.run(vsrv.call_tool("extract_frame", {"path": "/no/x.mp4"}))
        self.assertIn("File not found", res[0].text)
        res = asyncio.run(vsrv.call_tool(
            "extract_frame", {"path": self._clip(), "position": "middle"}))
        self.assertIn("Bad position", res[0].text)

    def test_tool_in_list(self):
        names = asyncio.run(vsrv.list_tools())
        self.assertIn("extract_frame", [t.name for t in names])
