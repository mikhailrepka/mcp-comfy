#!/usr/bin/env python3
"""Bootstrap видео-воркфлоу comfy-mcp на машине с ComfyUI.

Ставит всё, что нужно comfy-video MCP серверу (Wan 2.2 I2V), сверх самого
ComfyUI: кастомные паки нод, модели, LoRA, RIFE-интерполятор; опционально
sage attention и патч загрузки .pth под PyTorch 2.6.

Запуск НА МАШИНЕ COMFYUI (python той же среды, что и ComfyUI):
  python comfy_bootstrap.py --comfy-dir "C:\\...\\ComfyUI"
  python comfy_bootstrap.py --comfy-dir ... --skip-nodes      # только модели
  python comfy_bootstrap.py --comfy-dir ... --sage            # + sage attention
Для Comfy-Desktop путь обычно ...\\ComfyUI-Installs\\ComfyUI\\ComfyUI
(а models — в ..\\ComfyUI-Shared\\models; скрипт найдёт оба варианта).

Один и тот же шаг можно перезапускать: докачки продолжаются с места обрыва,
скачанное не трогается. Крупные файлы: ~19 ГБ суммарно на Q4_K_M.
"""
import argparse
import os
import subprocess
import sys
import time
import urllib.request

# URL с запасными вариантами (скрипт берёт первый, отвечающий 200/302)
FILES = [
    # (относительный путь под models/, [url...], минимальный размер, байт)
    ("unet/Wan2.2-I2V-A14B-HighNoise-Q4_K_M.gguf", [
        "https://huggingface.co/QuantStack/Wan2.2-I2V-A14B-HighNoise-GGUF/resolve/main/Wan2.2-I2V-A14B-HighNoise-Q4_K_M.gguf",
        "https://huggingface.co/bullerwins/Wan2.2-I2V-A14B-GGUF/resolve/main/wan2.2_i2v_high_noise_14B_Q4_K_M.gguf",
    ], 5_000_000_000),
    ("unet/Wan2.2-I2V-A14B-LowNoise-Q4_K_M.gguf", [
        "https://huggingface.co/QuantStack/Wan2.2-I2V-A14B-LowNoise-GGUF/resolve/main/Wan2.2-I2V-A14B-LowNoise-Q4_K_M.gguf",
        "https://huggingface.co/bullerwins/Wan2.2-I2V-A14B-GGUF/resolve/main/wan2.2_i2v_low_noise_14B_Q4_K_M.gguf",
    ], 5_000_000_000),
    ("text_encoders/umt5-xxl-encoder-Q6_K.gguf", [
        "https://huggingface.co/QuantStack/umt5-xxl-encoder-GGUF/resolve/main/umt5-xxl-encoder-Q6_K.gguf",
        "https://huggingface.co/city96/umt5-xxl-encoder-gguf/resolve/main/umt5-xxl-encoder-Q6_K.gguf",
    ], 4_000_000_000),
    ("vae/wan_2.1_vae.safetensors", [
        "https://huggingface.co/Comfy-Org/Wan_2.2_ComfyUI_Repackaged/resolve/main/split_files/vae/wan_2.1_vae.safetensors",
    ], 200_000_000),
    ("loras/Wan2.2-Lightning_I2V-A14B-4steps-lora-HIGH_fp16.safetensors", [
        "https://huggingface.co/lightx2v/Wan2.2-Lightning/resolve/main/Wan2.2-I2V-A14B-4steps-lora-HIGH_fp16.safetensors",
        "https://huggingface.co/Kijai/Wan2.2-Lightning/resolve/main/Wan2.2-I2V-A14B-4steps-lora-HIGH_fp16.safetensors",
    ], 100_000_000),
    ("loras/Wan2.2-Lightning_I2V-A14B-4steps-lora-LOW_fp16.safetensors", [
        "https://huggingface.co/lightx2v/Wan2.2-Lightning/resolve/main/Wan2.2-I2V-A14B-4steps-lora-LOW_fp16.safetensors",
        "https://huggingface.co/Kijai/Wan2.2-Lightning/resolve/main/Wan2.2-I2V-A14B-4steps-lora-LOW_fp16.safetensors",
    ], 100_000_000),
    ("frame_interpolation/rife_v4.26.safetensors", [
        "https://huggingface.co/Comfy-Org/Frame-Interpolation/resolve/main/rife/rife_v4.26.safetensors",
    ], 10_000_000),
]

NODES = {
    # паки нод: (git-репо, имя папки в custom_nodes)
    "https://github.com/city96/ComfyUI-GGUF": "ComfyUI-GGUF",
    "https://github.com/rgthree/rgthree-comfy": "rgthree-comfy",
    "https://github.com/kijai/ComfyUI-KJNodes": "ComfyUI-KJNodes",
    "https://github.com/WASasquatch/was-node-suite-comfyui": "was-node-suite-comfyui",
    "https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite": "ComfyUI-VideoHelperSuite",
}

# Минимальные размеры ориентировочные: проверка «файл не заглушка».
# Скачивание идёт с докачкой, так что обрыв сети не теряет прогресс.


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def download(url, dest, min_size):
    """Скачивание с докачкой. Возвращает True при успехе."""
    tmp = dest + ".part"
    offset = os.path.getsize(tmp) if os.path.exists(tmp) else 0
    req = urllib.request.Request(url, headers={"Range": f"bytes={offset}-"})
    try:
        resp = urllib.request.urlopen(req, timeout=60)
    except Exception as e:
        print(f"    недоступно ({e})")
        return False
    total = resp.headers.get("Content-Range", resp.headers.get("Content-Length", "?"))
    print(f"    качаю {human(min_size)}... (уже было {human(offset)}, всего {total})")
    mode = "ab" if offset else "wb"
    with open(tmp, mode) as fh, resp:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            fh.write(chunk)
    if os.path.getsize(tmp) < min_size:
        print(f"    файл подозрительно мал ({human(os.path.getsize(tmp))}) — не переименовываю")
        return False
    os.replace(tmp, dest)
    return True


def head_ok(url):
    try:
        req = urllib.request.Request(url, method="HEAD")
        return urllib.request.urlopen(req, timeout=30).status in (200, 302)
    except Exception:
        return False


def find_models_dir(comfy_dir):
    """models/: внутри ComfyUI или рядом (Comfy-Desktop: ComfyUI-Shared)."""
    for cand in (os.path.join(comfy_dir, "models"),
                 os.path.join(os.path.dirname(comfy_dir), "ComfyUI-Shared", "models"),
                 os.path.join(os.path.dirname(comfy_dir), "models")):
        if os.path.isdir(cand):
            return cand
    return None


def install_nodes(comfy_dir, python):
    import shutil
    cn = os.path.join(comfy_dir, "custom_nodes")
    if not os.path.isdir(cn):
        print(f"  ! нет папки {cn} — передаю: паки ставь через ComfyUI-Manager")
        return False
    ok = True
    for url, folder in NODES.items():
        dst = os.path.join(cn, folder)
        if os.path.isdir(dst):
            print(f"  {folder}: уже установлен")
            continue
        if not shutil.which("git"):
            print(f"  ! нет git в PATH — ставь паки через ComfyUI-Manager")
            return False
        print(f"  clone {folder}...")
        r = subprocess.run(["git", "clone", "-q", "--depth", "1", url, dst])
        if r.returncode != 0:
            print(f"  ! clone не удался: {folder}")
            ok = False
            continue
        req = os.path.join(dst, "requirements.txt")
        if os.path.isfile(req):
            subprocess.run([python, "-m", "pip", "install", "-q", "-r", req])
    return ok


def patch_frame_interpolation(comfy_dir):
    """PyTorch 2.6: torch.load по умолчанию weights_only=True, RIFE .pth не грузится.
    Бест-эфорт патч; если шаблон не найден — печатаем ручные шаги."""
    fi = os.path.join(comfy_dir, "comfy_extras", "nodes_frame_interpolation.py")
    if not os.path.isfile(fi):
        print(f"  ! не найден {fi} — нативная интерполяция недоступна в этой версии")
        return
    with open(fi, encoding="utf-8") as fh:
        src = fh.read()
    if "weights_only=False" in src:
        print("  nodes_frame_interpolation.py: уже пропатчен")
        return
    fixed = src.replace("comfy.utils.load_torch_file(", "load_any(")
    helper = '''

import torch
def load_any(path):
    if str(path).endswith((".safetensors", ".sft")):
        return comfy.utils.load_torch_file(path)
    return torch.load(path, map_location="cpu", weights_only=False)
'''
    if fixed == src:
        # другой код — пробуем хотя бы torch.load(
        fixed2 = src.replace("torch.load(", "torch.load(", 1)
        print("  ! узнаваемый шаблон load_torch_file не найден — правь руками:")
        print("    в nodes_frame_interpolation.py: .pth грузить через")
        print("    torch.load(..., weights_only=False); .safetensors — штатно")
        return
    with open(fi, "w", encoding="utf-8") as fh:
        fh.write(fixed + helper)
    print("  nodes_frame_interpolation.py: пропатчен (weights_only=False для .pth)")
    print("  ! ПЕРЕЗАПУСТИ ComfyUI полностью — python не перечитывает модули")


def install_sage(python):
    print("  sage attention: pip install triton-windows (Windows) + sageattention")
    if sys.platform == "win32":
        subprocess.run([python, "-m", "pip", "install", "-q", "triton-windows"])
    subprocess.run([python, "-m", "pip", "install", "-q", "sageattention==1.0.6"])
    print("  ! после установки перезапусти ComfyUI; если нода падает — версионная"
          " несовместимость с Torch/CUDA, работай без sage (сервер это умеет)")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--comfy-dir", required=True,
                    help="папка ComfyUI (где custom_nodes/ и comfy_extras/)")
    ap.add_argument("--skip-nodes", action="store_true")
    ap.add_argument("--skip-models", action="store_true")
    ap.add_argument("--skip-fi-patch", action="store_true",
                    help="не патчить nodes_frame_interpolation.py")
    ap.add_argument("--sage", action="store_true",
                    help="поставить sage attention (ускорение, опционально)")
    args = ap.parse_args()

    comfy_dir = os.path.abspath(args.comfy_dir)
    if not os.path.isdir(os.path.join(comfy_dir, "comfy_extras")):
        ap.error(f"--comfy-dir: в {comfy_dir} нет comfy_extras/ — укажи корень ComfyUI")
    models = find_models_dir(comfy_dir)
    if not models and not args.skip_models:
        ap.error("папка models/ не найдена ни в ComfyUI, ни рядом (ComfyUI-Shared)")
    python = sys.executable

    fail = 0
    print(f"ComfyUI: {comfy_dir}")
    print(f"models:  {models}")

    if not args.skip_nodes:
        print("\n=== Кастомные паки нод")
        if not install_nodes(comfy_dir, python):
            fail = 1

    if not args.skip_models:
        print("\n=== Модели (докачка с продолжением)")
        for rel, urls, min_size in FILES:
            dest = os.path.join(models, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            if os.path.isfile(dest) and os.path.getsize(dest) >= min_size:
                print(f"  {rel}: уже есть ({human(os.path.getsize(dest))})")
                continue
            print(f"  {rel}:")
            done = False
            for url in urls:
                if head_ok(url) and download(url, dest, min_size):
                    done = True
                    print(f"    готово: {human(os.path.getsize(dest))}")
                    break
            if not done:
                print(f"  ! НЕ скачалось: {rel} — проверь ссылки вручную")
                fail = 1

    if not args.skip_fi_patch:
        print("\n=== Патч frame interpolation (PyTorch 2.6 weights_only)")
        patch_frame_interpolation(comfy_dir)

    if args.sage:
        print("\n=== Sage attention")
        install_sage(python)

    print("\n=== Готово" + (", но были проблемы — см. выше" if fail else ""))
    print("Перезапусти ComfyUI и проверь: все ноды воркфлоу видны, "
          "FrameInterpolationModelLoader показывает rife_v4.26.safetensors.")
    sys.exit(fail)


if __name__ == "__main__":
    main()
