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
            suffix = captured[0]["73"]["inputs"]["latent_suffix"] if captured else "s"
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
                         f"{p2['73']['inputs']['latent_suffix'] if '73' in p2 else 'x'}"
                         if False else "wan22_vid_test.latent [output]")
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
        self.assertEqual([t.name for t in tools], ["generate_video", "check_image"])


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
