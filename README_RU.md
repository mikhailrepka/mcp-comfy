# comfy-mcp — MCP-инструменты генерации и редактирования изображений через ComfyUI

Пять MCP-серверов для LM Studio (и любого другого MCP-клиента), работающие с
локальным или удалённым ComfyUI. Адрес ComfyUI — **переменная установки**:
`./installer/install.sh http://<хост-ComfyUI>:8188` (macOS/Linux) или
`.\installer\install.ps1 http://<хост-ComfyUI>:8188` (Windows).

| Сервер | Инструменты | Назначение |
|---|---|---|
| `comfy-image-gen` | `generate_image`, `check_image`, `comfy_status`, `cancel_job`, `list_results` | генерация с нуля (Z-Image Turbo), варианты, статус PC, управление задачами |
| `comfy-image-edit` | `edit_image`, `remove_background`, `check_image`, `list_images`, `convert_image` (+ `save_images` только при env `COMFY_ENABLE_SAVE_IMAGES=1`) | редактирование по текстовой инструкции (Qwen-Image edit), удаление фона, конвертация формата/качества |
| `comfy-image-upscale` | `upscale_image`, `check_image`, `list_images` | нейро-апскейл SeedVR2 |
| `comfy-image-3d` | `generate_3d`, `convert_3d`, `repair_3d`, `check_image` | image-to-3D (Hunyuan3D), локально GLB → STL/OBJ/PLY, ремонт до watertight для печати |
| `comfy-video` | `generate_video` (+`end_image` FLF2V), `concat_videos`, `convert_video`, `extract_frame`, `add_audio`, `upscale_video`, `mix_audio`, `lip_sync`, `tts`, `generate_sfx`, `generate_music`, `convert_audio`, `list_voices`, `list_attachments`, `create_voice`,
`transcribe_audio`, `extract_audio`, `check_image` | генерация видео из картинки (Wan 2.2 I2V, двухфазный, FLF2V), SeedVR2 AI-апскейл, LatentSync липсинк, TTS с клонированием голоса, MusicGen музыка, Stable Audio SFX, ffmpeg-склейка/конвертация — файлы в `~/comfy_images` |

Протокол: рендерящий инструмент ставит задачу в очередь ComfyUI и быстро
отвечает — `edit_image`, `remove_background` и `upscale_image` сразу возвращают
`job_id` («задача взята в работу»); `generate_image` и `generate_3d` ждут до
25 с (`COMFY_FAST_WAIT`) и возвращают готовый результат, если он успел, иначе
`job_id`. Дальше готовность проверяется вызовами `check_image` (каждый ждёт до
30 с, `COMFY_CHECK_WAIT`; в comfy-video — 45 с, но не выше таймаута
tool-вызова клиента), который возвращает готовый результат инлайн. Так любой
вызов укладывается в таймаут tool-вызова MCP-клиента (~60 с в LM Studio); сам
рендеринг занимает 1–5 минут.

English version: [README.md](README.md)

## Мониторинг: ошибки и прогресс

- **Общий реестр задач.** Все пять серверов дублируют статусы задач в `~/.comfy_mcp_jobs.json`. `check_image` любого сервера принимает любой `job_id` — даже если задачу создал другой сервер или сервер был перезапущен (для завершённых задач картинка дочитывается с диска). Записи старше суток вычищаются автоматически.
- **Ошибка/отмена задачи.** Poller на каждом опросе проверяет `status.status_str` в `/history/<prompt_id>`: если задача упала (например, битая картинка в `LoadImage`) или была отменена, `check_image` сразу вернёт описание ошибки — узел, его тип и текст исключения (например, `LoadImage (node 470): cannot identify image file ...`), без ожидания таймаута.
- **Процент готовности.** Сервер слушает WebSocket ComfyUI (`/ws`) и получает события `progress` (шаги сэмплера). Требуется пакет `websocket-client` (ставится инсталлером). Прогресс виден в ответах `check_image`, пока задача рендерится: `Progress: 10/25 steps (40%)`. Важно: ComfyUI шлёт события прогресса **только клиенту, отправившему задачу** (по `client_id`), поэтому прогресс виден только для задач, запущенных самим MCP-сервером. Пока задача стоит в очереди за чужими задачами, прогресс появится только когда дойдёт до её выполнения.

## Как устроен приём картинок из чата

LM Studio складывает вложения чата в `~/.lmstudio/user-files/` (Windows: `%USERPROFILE%\.lmstudio\user-files\`). Внутри `comfy-image-edit` работает фоновый watch-поток: новые картинки-вложения автоматически копируются в папку inbox (под исходным именем, с префиксом `chat_`), после чего видны через `list_images`. При первом запуске исторические файлы библиотеки не копируются — только новые вложения.

Папки:
- `~/comfy_edit_inbox` (Windows: `%USERPROFILE%\comfy_edit_inbox`) — входящие картинки для редактирования/апскейла (авто + ручные), общая для edit- и upscale-серверов;
- `~/comfy_images` (Windows: `%USERPROFILE%\comfy_images`) — сохранённые результаты генерации, редактирования и апскейла;
- `~/comfy_models` (Windows: `%USERPROFILE%\comfy_models`) — 3D-модели (GLB,
  сконвертированные STL/OBJ/PLY, починенные копии) и их превью-рендеры.

Одинаковый контент дедуплицируется по sha256: повторная отправка той же
картинки не плодит копии в inbox.

## Конвертация формата и качества

`convert_image(paths, format, quality, max_width, max_height, inline)` в `comfy-image-edit` конвертирует картинки в JPG/PNG/WEBP (качество 1–100, default 90), опционально уменьшая так, чтобы ширина ≤ `max_width` и/или высота ≤ `max_height` (пропорции сохраняются, апскейла нет — идеально для фотографий с телефона), сохраняя результат рядом с исходником (для файлов из inbox — прямо в inbox).

- **Без решений:** файл, уже соответствующий формату и лимитам, возвращается как `unchanged` без перекодирования (повторный JPG→JPG теряет качество); крупный файл того же формата уменьшается на месте. Поэтому вызывать его перед `edit_image` можно ВСЕГДА — рекомендуемый вызов `convert_image(paths, "jpg", 90, 3000, 3000)` — передаются ОБА
  лимита, поэтому ограничивается БОЛЬШАЯ сторона (вертикальные фото с телефона — по высоте, горизонтальные — по ширине).
- Каждая строка результата содержит `WxH формат KB` — модель видит размеры файлов.
- Сконвертированные картинки (до 4) прикладываются к ответу инлайн по умолчанию; `inline=False` — для промежуточных конвертаций.
- Если пользователь явно просит использовать файл как есть — конвертацию пропускаем.

JPEG не поддерживает прозрачность — альфа кладётся на белый фон.

## Апскейл (comfy-image-upscale)

`upscale_image(source_image, multiplier | longer_size, scale_method)` — нейро-апскейл SeedVR2 7B через ComfyUI. Масштаб задаётся либо `multiplier` (0.01–8, default 2), либо `longer_size` (целевая длинная сторона в пикселях, соотношение сохраняется) — второй вариант точнее для «довести до 2048px». `scale_method` (default `lanczos`) — интерполяция пред-ресайза внутри пайплайна. Результат — PNG в `~/comfy_images` (сжимать апскейл lossy-конверсией внутри workflow бессмысленно; при необходимости потом примените `convert_image`). Тот же двухфазный протокол: `job_id` → опросы `check_image`; апскейл тяжёлый — рендер может занять заметно дольше редактирования.

## Удаление фона (comfy-image-edit)

`remove_background(source_image, background)` изолирует основной объект на том же edit-воркфлоу с фиксированным промтом (без энхансера промта). `background`: `white` (объект на чисто-белом фоне — хорошая подготовка к `generate_3d`) или `transparent`. Важно: у qwen-пайплайна нет альфа-канала, поэтому `transparent` даёт RGB-PNG с объектом на однородном фоне, а не настоящую прозрачность. Инструмент генеративный: объект может быть слегка перерисован. Возвращает `job_id`; опрашивайте `check_image`.

## 3D-генерация (comfy-image-3d)

`generate_3d(front_image, back_image?, left_image?, right_image?, steps, octree_resolution, threshold, seed?)` строит GLB-меш из фотографий объекта (Hunyuan3D multiview). Это **только image-to-3D** — текстового промта нет, front-вид и есть описание. Вход работает лучше всего как один объект на однородном светлом фоне. Граф собирается под запрос: неиспользуемые узлы видов вырезаются, одного front-вида достаточно. `threshold` (default 0.6) — уровень изо-поверхности узла извлечения меша; меньшие значения (напр. 0.5) чаще дают более замкнутую поверхность.

- Результаты попадают в `~/comfy_models` (Windows: `%USERPROFILE%\comfy_models`).
- `check_image` сообщает число граней, watertight, габариты и seed, плюс три превью-рендера (`*_preview_iso/front/side.png`, только CPU).
- `convert_3d(path, formats)` конвертирует GLB → STL/OBJ/PLY локально (trimesh, без сети). STL — только геометрия.
- `repair_3d(path, resolution)` делает меш watertight для печати воксельным ремешингом — гарантированно замкнутая поверхность, лёгкое скругление мелких деталей, масштаб и позиция сохраняются. Сохраняет `<имя>_repaired.glb`.

## Генерация видео (comfy-video)

`generate_video(prompt, image, resolution, aspect, [length] | [seconds], [fps], [seed])` анимирует стартовую картинку с Wan 2.2 I2V (14B GGUF, Lightning 4 шага, две фазы High/Low-noise с кэшем латента между ними). `image` — абсолютный путь к локальному стартовому кадру (первый кадр); `prompt` описывает движение и камеру. `resolution` (480p/720p) и `aspect` (16:9/9:16) дают явные размеры (например, 9:16 720p = 720x1280); 1:1 намеренно отсутствует — квадрат вне тренировочного распределения Wan 2.2, детали заметно плывут; **модель обязана СПРОСИТЬ пользователя про неперечисленные в запросе формат или качество, а не угадывать**. `length` — кадры при 16 fps, по умолчанию 81 (~5 с), потолок 121 — больше может не влезть в 12 ГБ VRAM.

Видео занимает несколько минут даже в 480p, поэтому `generate_video` всегда возвращает `job_id`; опрашивайте `check_image`, пока не придёт `Video ready: <path>` (mp4 кладётся в `~/comfy_images`). Прогресс сообщает шаги сэмплера и фазу (1/2 или 2/2).

## Файлы workflow

Шесть `*.json`-файлов в корне репозитория **обязательны** — каждый сервер загружает свой workflow при отправке задачи и посылает его в ComfyUI с каждым запросом (с подставленными промтом, seed и остальными параметрами):

| Сервер | Workflow |
|---|---|
| `comfy-image-gen` | `nvidia-image-gen.json` |
| `comfy-image-edit` | `image_qwen_image_2_1_image_edit.json` (`edit_image` и `remove_background`) |
| `comfy-image-upscale` | `utility_seedvr2_7b_int8_upscale_image.json` |
| `comfy-image-3d` | `3d_hunyuan3d_multiview_to_model_turbo.json` |
| `comfy-video` | `video_wan22_i2v_part1.json` + `video_wan22_i2v_part2.json` (две фазы) |

Это обычные API-экспорты workflow ComfyUI, в них **нет локальных данных** (ни путей,
ни адресов, ни информации о машине — только id узлов, параметры и имена моделей из
таблицы ниже). Скачивать что-либо в ComfyUI для их использования не нужно — они
отправляются через API, а не устанавливаются. Если используете другие модели —
экспортируйте свой workflow в API-формате и замените соответствующий файл
(сохраните id узлов, зашитые в константах в шапке сервера — см. таблицу требований ниже).

## Требования к ComfyUI

Файлы `*.json` в этом репозитории — **API-экспорты workflow ComfyUI**: они
отправляются в ComfyUI как есть. Поэтому на целевом ComfyUI должны быть
установлены те же модели, иначе задачи будут падать с ошибками
выполнения (текст ошибки возвращается через `check_image`, так что отсутствие
модели легко диагностировать).

| Файл workflow | Модели (в папках `models/` ComfyUI) | Кастомные ноды |
|---|---|---|
| `nvidia-image-gen.json` | `z_image_turbo_bf16.safetensors` (diffusion models), `qwen_3_4b.safetensors` (text encoders), `ae.safetensors` (vae) | только core-ноды |
| `image_qwen_image_2_1_image_edit.json` | `qwen_image_2.1_int8_convrot.safetensors`, `qwen3vl_8b_int8_convrot.safetensors`, `qwen_image_2.1_vae_bf16.safetensors`, `qwen3.5_9b_qwen_image_2.1_pe_i2i.int8_convrot.safetensors` | только core-ноды (`TextEncodeQwenImage21`, `QwenImage21Cache`, `SaveImageAdvanced`, `TextGenerate`, … входят в `comfy_extras`) |
| `utility_seedvr2_7b_int8_upscale_image.json` | `seedvr2_7b_int8_convrot.safetensors`, `seedvr2_ema_vae_fp16.safetensors` | только core-ноды (узлы SeedVR2 входят в `comfy_extras`) |
| `3d_hunyuan3d_multiview_to_model_turbo.json` | `hunyuan3d-dit-v2-mv-turbo_fp16.safetensors` (checkpoints) | только core-ноды |
| `video_wan22_i2v_part1.json` / `part2.json` | `Wan2.2-I2V-A14B-HighNoise/LowNoise-Q4_K_M.gguf` (unet), `umt5-xxl-encoder-Q6_K.gguf` (text encoder, `type: wan`), `wan_2.1_vae.safetensors` (vae), `Wan2.2-Lightning_I2V-A14B-4steps-lora_HIGH/LOW_fp16.safetensors` (loras) | **нужны кастомные паки нод**: `ComfyUI-GGUF`, `rgthree-comfy`, `ComfyUI-KJNodes`, `was-node-suite-comfyui`, `ComfyUI-VideoHelperSuite` (плюс `sageattention` в Python-окружении для ускоряющего патча; без него сервер тоже работает) — ставятся через ComfyUI-Manager |

Четыре image/3D-воркфлоу не требуют кастомных паков: все их узлы — часть самого ComfyUI (проверено на ComfyUI 0.46.2), единственное требование — модели из таблицы выше. Видео-воркфлоу — исключение, см. его строку в таблице.

Для `remove_background` отдельный workflow не нужен — он использует edit-воркфлоу с фиксированным промтом. Известный риск: в edit-воркфлоу есть узел-энхансер промта (`TextGenerate`), помеченный как deprecated в свежих сборках ComfyUI; если какое-то обновление ComfyUI его уберёт, `edit_image` начнёт падать с ошибкой выполнения, пока workflow не обновят.

Если используете другие модели/workflows — экспортируйте свой workflow в API-формате
(ComfyUI: «Workflow → Export (API)») и замените соответствующий `.json`-файл.
Серверы ссылаются на ноды по id, поэтому сохраните id узлов, зашитые в константах
в шапке сервера (id save-ноды и текстовых/размерных входов), либо обновите их.

## Установка

### Выбор адреса ComfyUI (важно!)

- **LM Studio и ComfyUI на одном компьютере** → используйте `http://localhost:8188`
  (или `http://127.0.0.1:8188`). Дефолтного режима прослушивания ComfyUI достаточно.
- **Два компьютера в локальной сети** → используйте `http://<IP-компьютера-ComfyUI>:8188` и:
  1. запускайте ComfyUI с флагом `--listen 0.0.0.0` (по умолчанию он слушает только
     `127.0.0.1` и недоступен с других машин);
  2. **закрепите за обоими компьютерами фиксированные IP в роутере** (DHCP reservation).
     Если IP компьютера с ComfyUI изменится, сервера молча потеряют цель, пока вы не
     перезапустите инсталлер с новым URL.

### macOS / Linux

Требования: Python ≥ 3.10 (`brew install python`), LM Studio.

1. Склонировать/скопировать весь репозиторий (серверы `.py`, workflow-файлы `.json`, папку `installer`).
2. Запустить:
   ```bash
   cd comfy-mcp/installer
   ./install.sh http://<хост-ComfyUI>:8188
   ```
   (без аргументов возьмёт дефолтный URL; если подходящий Python не найден, скрипт
   напечатает точные команды `brew install python@3.14`).
3. Перезапустить LM Studio (или Developer → MCP → Restart). Появятся инструменты
   `comfy-image-gen`, `comfy-image-edit`, `comfy-image-upscale` и `comfy-image-3d`.
4. Вставить системный промт (ниже) в системный промт модели / project rules в LM Studio.

Скрипт делает: venv + `pip install "mcp<2" websocket-client Pillow trimesh
fast_simplification matplotlib scikit-image"`, запись URL ComfyUI в `local.env`
(и короткого коммита в `VERSION`), создание рабочих папок, регистрацию серверов в
`~/.lmstudio/mcp.json` (merge с бэкапом `.bak`, старые записи
`comfy_mcp_server`/`edit_mcp_server` заменяет на новые имена).

### Windows

Требования: Python ≥ 3.10 (установщик с python.org, галочка «Add python.exe to PATH»,
или `winget install Python.Python.3.14`), LM Studio.

1. Склонировать/скопировать репозиторий.
2. В PowerShell:
   ```powershell
   cd comfy-mcp\installer
   .\install.ps1 http://<хост-ComfyUI>:8188
   ```
3. Перезапустить LM Studio (Developer → MCP → Restart).
4. Вставить системный промт (ниже).

PowerShell-инсталлер выполняет те же шаги, что и bash-версия, но с путями Windows:
venv в `.venv\Scripts\python.exe`, папки inbox/результатов под `%USERPROFILE%`,
конфиг в `%USERPROFILE%\.lmstudio\mcp.json`.

### Обновление

Адрес ComfyUI живёт в `local.env` (untracked, пишет инсталлер) — трекаемые файлы
всегда совпадают с origin, поэтому обновления проходят чисто и без конфликтов:

```bash
cd comfy-mcp/installer
./update.sh --check    # что нового (коммиты + changelog), ничего не меняет
./update.sh --yes      # обновить: fetch, reset --hard origin/main, синк venv,
                       # остановка протухших MCP-процессов, проверки здоровья
```

- Windows: `.\update.ps1 -Check` / `.\update.ps1 -Yes`.
- Настройки переживают обновление: `local.env`, `VERSION`, `.lmstudio_seen.json`
  — untracked. НЕ редактируйте трекаемые файлы в установке — держите её чистой.
- Релизы помечены тегами (`v1.0`, …); чтобы закрепить машину на конкретной
  версии — `git checkout <тег>` вместо запуска апдейтера.
- `comfy_status` показывает версию установки (`Install: <коммит>`) — удобно
  проверять, что на какой машине крутится.

### Удаление

```bash
# macOS / Linux
cd comfy-mcp/installer && ./uninstall.sh
```
```powershell
# Windows
cd comfy-mcp\installer
.\uninstall.ps1
```
Убирает серверы из `~/.lmstudio/mcp.json` (конфиг бэкапится в `.bak`). Файлы проекта и venv не трогает.

## Использование с другими MCP-клиентами

Сервера — стандартные **stdio MCP-серверы**, в них нет ничего специфичного для
LM Studio. Любой MCP-клиент может их запустить: укажите клиенту
`<repo>/.venv/bin/python` (macOS/Linux) или `<repo>\.venv\Scripts\python.exe`
(Windows) со скриптом сервера в аргументах. Инсталлер лишь автоматизирует
создание venv и регистрацию ниже.

| Клиент | Регистрация | Примечания |
|---|---|---|
| LM Studio | `~/.lmstudio/mcp.json` (делает инсталлер) | включён watch-поток автоприёма вложений чата |
| ZCode | MCP-конфиг workspace/user, те же записи серверов | вложения чата — реальные файлы → включите `COMFY_ENABLE_SAVE_IMAGES=1` в env сервера, чтобы получить `save_images` |
| OpenCode | `opencode.json` → `"mcp": {"comfy-image-edit": {"type": "local", "command": [...], "env": {...}}}` | те же записи, что ниже |
| Claude Desktop / Cursor | `claude_desktop_config.json` / `~/.cursor/mcp.json` → стандартный блок `mcpServers` | у вложений нет путей → используйте flow с inbox (`list_images`) |
| Ollama | сам по себе не MCP-клиент | нужен мост (например `mcpo`), который выставляет MCP-инструменты через chat API Ollama |

Универсальный блок регистрации (подходит большинству клиентов):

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

Независимые от клиента заметки:
- двухфазный протокол `job_id`/`check_image` существует именно потому, что
  таймауты tool-вызовов у всех клиентов разные — он работает везде;
- системный промт (ниже) рассчитан на flow вложений через `list_images` — он
  нужен клиентам, где вложения без путей к файлам; для клиентов вроде ZCode
  включайте `save_images` и используйте его;
- `jobstore` и папка inbox общие для всех клиентов на машине.

## Системный промт для LM Studio

Скопировать в настройках модели (System Prompt) или в Project Rules:

```
У тебя есть инструменты от MCP-серверов comfy-image-gen, comfy-image-edit, comfy-image-upscale, comfy-image-3d и comfy-video:
- generate_image(prompt, width, height, steps, [seed], [n]) — новая картинка с нуля. Необязательный
  seed фиксирует случайность (итерации по прошлому результату); использованный seed возвращается
  отдельной строкой "Seed: N". Необязательный n (1-4) делает столько вариантов за ОДИН job
  (тот же промт, разный шум) — check_image вернёт все; используй, когда пользователь просит
  варианты на выбор (4 варианта занимают ~4x VRAM).
- edit_image(prompt, source_image, [reference_image], steps, [seed]) — редактирование по пути.
  Возвращает job_id сразу ("задача взята в работу"). Необязательный seed воспроизводит правку.
- comfy_status() — состояние PC с ComfyUI (удалённый сервер рендера): доступность, GPU/VRAM,
  RAM, очередь рендера. Вызывай, когда задача упала с сетевой/HTTP ошибкой, когда пользователь
  спрашивает, занят или спит ли PC, или при диагностике повторных сбоев.
- cancel_job(job_id) — остановить ожидающий или идущий рендер (job_id от любого из трёх
  задачных инструментов), когда пользователь просит отменить/остановить. Завершённые задачи
  отменить нельзя.
- list_results(limit, [inline]) — недавние результаты в ~/comfy_images (генерации/правки/апскейлы),
  новые первыми. Используй, когда пользователь вспоминает прошлый результат без пути;
  дальше передавай путь из списка в edit_image / upscale_image / convert_image.
  Новейшие картинки (до 4) прикладываются к ответу по умолчанию.
- list_images() — картинки в папке inbox (~/comfy_edit_inbox), новые первыми.
- convert_image(paths, format, quality, max_width, max_height) — конвертация в jpg/png/webp (quality 1-100,
  default 90), опционально уменьшение (например max_width=1920 для фото с телефона);
  результат сохраняется рядом с исходником. Дёшево и безопасно вызывать ВСЕГДА перед
  edit_image: файл, уже соответствующий запросу, вернётся как "unchanged" без
  перекодирования (без генерационной потери качества), каждая строка результата
  содержит WxH/формат/KB. Сконвертированные картинки (до 4) прикладываются к ответу
  по умолчанию; inline=false только для промежуточных конвертаций.
- upscale_image(source_image, multiplier | longer_size, scale_method) — нейро-апскейл SeedVR2
  (множитель, например 2 или 4, либо целевая длинная сторона в пикселях). Тоже возвращает
  job_id сразу.
- remove_background(source_image, background: white|transparent) — изолировать объект от
  фона (qwen edit с фиксированным промтом). 'transparent' без настоящей альфы (RGB PNG).
  Хорошая подготовка перед generate_3d.
- generate_3d(front_image, [back_image], [left_image], [right_image], [seed]) — 3D-модель
  (GLB в ~/comfy_models) из фото объекта через Hunyuan3D multiview. ТОЛЬКО image-to-3D:
  текстового промта нет — front-вид и есть описание (один объект, однородный светлый фон;
  при пёстром фоне сначала remove_background). front обязателен, остальные виды
  опциональны. Опрашивай check_image до пути к GLB.
- convert_3d(path, formats) — конвертация GLB в STL/OBJ/PLY локально (trimesh); сообщает
  число граней и watertight (STL = только геометрия, для печати).
- repair_3d(path, resolution) — починка незамкнутого меша для 3D-печати: воксельный
  ремешинг ГАРАНТИРУЕТ watertight (слегка скругляет мелкие детали). Сохраняет
  <имя>_repaired.glb рядом с исходником.
- generate_video(prompt, image, resolution, aspect, [length], [seed]) — анимация стартовой
  картинки (первый кадр) в mp4 в ~/comfy_images (Wan 2.2 I2V). Занимает минуты; получаешь
  job_id и опрашиваешь check_image. ОБЯЗАТЕЛЬНО: если пользователь не назвал формат
  (16:9 / 9:16) или качество (480p / 720p) — СПРОСИ недостающее ДО вызова, не угадывай.
  length — это число СГЕНЕРИРОВАННЫХ кадров и считается ВСЕГДА по 16 fps
  (секунды × 16, потолок 121 ≈ 7,5 с); fps — это только воспроизведение
  (интерполяция) и в этом расчёте НЕ участвует. Если просят дольше ~7,5 с —
  рендери length=121 (максимум) и скажи об этом. Опциональный fps: 16 (нативно)
  или 32 (RIFE-интерполяция ×2, плавнее) — если просят 24-30 fps, ставь fps=32;
  больше 16 fps Wan сгенерировать не может. Даны два кадра (первый + последний)?
  Передавай image + end_image — режим FLF2V генерирует движение МЕЖДУ ними
  (end_image — ТОЛЬКО явно заданный пользователем последний кадр, НИКОГДА не
  первый же кадр — клип зациклится к старту). Длительность > ~7,5 с при одной
  картинке -> seconds: сервер сам строит цепочку сегментов, каждый продолжается
  с последнего кадра предыдущего. Если пользователь описал сценарий из нескольких
  частей (сцена А, потом сцена Б) — генерируй ОТДЕЛЬНЫЕ клипы на каждую часть и
  склеивай через concat_videos.
  Говорящий персонаж? tts -> mix_audio -> add_audio -> lip_sync(video, audio):
  LatentSync перерисовывает рот под аудио (лицо должно быть видно; конвейер
  «сначала видео, потом звук» — рассинхрон исключён конструктивно). Звуки окружения ->
  generate_sfx(КОРОТКИЙ промпт с ОДНИМ звуком, seconds): 'heavy rain on a wooden roof',
  'giggling women, laughter'. Не описание сцены — оно превращается в тихий гул.
  Один вызов на один звук.
  Видео СО ЗВУКОМ? СНАЧАЛА ПЛАН — до генерации выпиши таймлайн:
  время | картинка | речь | звук, по строке на событие. Дальше: 1) tts для каждой реплики
  (запомни длительности); 2) видео — один клип, если действие непрерывно, отдельный
  клип на сцену + concat_videos только там, где сцена реально меняется; 3) generate_sfx
  на каждый звук; 4) ОДИН mix_audio со всеми файлами речи/звуков и их моментами старта
  (тишина между событиями получается сама); 5) add_audio(video, mix) и, если лицо
  говорит, lip_sync. НЕ вписывай таймкоды в промпт видео — видеомодель их не понимает. Фоновая музыка -> generate_music(описание
  жанра, seconds).
  Голоса лежат в ~/comfy_voices: list_voices() показывает сохранённые, используй
  tts(voice=<имя>, text). Пользователь приложил к чату аудио/видео? list_attachments()
  покажет их (list_images показывает ТОЛЬКО картинки) — либо просто create_voice(name)
  без path возьмет самое свежее. Образец голоса (m4a/wav/mp3
  или видео)? create_voice(name, path) — сам выберет чистый фрагмент 5-12 с и
  транскрибирует его. Нужны слова из аудио/видео? transcribe_audio(path).
  Звук из видео отдельным файлом? extract_audio(path).
- concat_videos(paths[2-6]) — склейка готовых видео подряд в один mp4 (мгновенный ffmpeg
  stream copy; части должны совпадать по разрешению/fps — результаты generate_video совпадают).
- convert_video(path, [format mp4|webm], [quality], [max_width/max_height], [fps]) — локальная
  ffmpeg-конвертация/ресайз (без ИИ); вызывай ПЕРЕД concat, если части различаются.
- extract_frame(path, [position first|last], [time секунды], [format png|jpg]) — сохранить
  один кадр готового видео картинкой (по умолчанию последний кадр). Возвращается инлайн;
  годится как стартовый кадр generate_video или исходник edit_image.
- add_audio(video, audio, [start], [volume], [fade_out], [loop_audio]) — наложить звуковую
  дорожку на готовое видео (ffmpeg, мгновенно): обрезка по длине клипа, зацикливание коротких
  треков, задержка старта/громкость/затухание. Видеопоток не перекодируется.
- check_image(job_id) — опрос готовности. Есть на всех серверах и принимает
  ЛЮБОЙ job_id (задачи в общем реестре): возвращай картинку по тому же вызову,
  каким делал задачу, но при необходимости можно опрашивать через любой сервер.
  Возвращает одно из: готовую картинку (инлайн), "still rendering" с прогрессом
  (Progress: 10/25 steps, 40%) или описание ошибки (какой узел упал и почему).

Правила:
- «Нарисуй/сгенерируй» → generate_image.
- «Оживи эту картинку / сделай видео» → generate_video. Если в запросе нет формата или
  качества (480p/720p) — сначала спроси (например, «9:16 720p?» для вертикального видео
  на телефон). Вертикальное 9:16 — только 720p (720x1280); 480p — только горизонтальное (832x480).
- Пользователь просит несколько вариантов / «на выбор» → generate_image с n=2..4 ОДНИМ
  вызовом вместо нескольких отдельных задач; все варианты придут после check_image.
- Если comfy_status ответил "PC unreachable" → PC скорее всего спит: попроси пользователя
  его включить и не ретрай вслепую. Если в очереди есть задачи (running/pending), новые
  будут ждать — предупреди вместо повторной отправки дублей.
- Пользователь просит остановить/отменить задачу → cancel_job(job_id); сообщи, что он вернул.
- ЛЮБАЯ картинка, которую пользователь упомянул в чате (приложил, прикрепил, перетащил,
  вставил или ранее сгенерировали/редактировали) → СРАЗУ вызывай list_images: вложения чата
  и результаты задач автоматически попадают в inbox (одинаковый контент дедуплицируется по sha256 — повторная отправка той же картинки не плодит копии) (первые — через несколько секунд после
  отправки). НИКОГДА не пытайся сохранить вложение самому и не проси пользователя что-то
  сохранять — просто возьми путь из list_images. Если картинки ещё нет в списке, подожди
  пару секунд и вызови list_images ещё раз.
- Пользователь сам дал путь к файлу → используй напрямую, без list_images.
- Если картинка так и не появилась в inbox → попроси пользователя положить её в папку
  ~/comfy_edit_inbox и вызови list_images снова.
- Перед edit_image ВСЕГДА прогоняй source (и reference) через
  convert_image(paths, "jpg", 90, 3000, 3000) и используй вернувшиеся пути (оба лимита =
  большая сторона ≤ 3000; покрывает и вертикальные фото). Это локально и
  мгновенно, решать ничего не нужно: уже подходящие файлы вернутся "unchanged" без
  перекодирования, а крупные (> ~4 МБ или большая сторона > 3000 px — всё, что стоит
  сжать) будут
  сконвертированы. Не рассуждай о размерах файлов — просто вызывай.
  ИСКЛЮЧЕНИЕ: если пользователь явно просит использовать файл как есть (без сжатия
  и конвертации) — пропусти convert_image и передай исходный путь напрямую.
  Итоговые картинки обычно просят тоже в JPG — конвертируй результат тем же инструментом.
- «Улучшайзинг/увеличь качество/сделай больше» → upscale_image; используй longer_size,
  если пользователь назвал целевой размер (например "до 2048px"), иначе multiplier 2-4.
  Апскейл делает результат PNG в ~/comfy_images; при желании сжать — convert_image.
- «Та же картинка, но …» / воспроизведение прошлого рендера → возьми seed из результата
  ("Seed: N") и меняй только то, что попросил пользователь.
- Две картинки для edit_image: source_image — кого редактируем (определяй по содержимому),
  reference_image — что надеваем/добавляем.
- Если edit_image/upscale_image вернул job_id → вызывай check_image повторно до появления
  картинки, НИКОГДА не перезапускай задачу. Рендеринг занимает 1–5 минут (апскейл дольше),
  между опросами пользователя не спрашивай — просто опрашивай check_image и сообщай
  прогресс, если он есть в ответе.
- НИКОГДА не заканчивай ход, пока задача рендерится: ответ вида «задача принята» или
  «Rendering 0%…» БЕЗ нового вызова check_image запрещён. Пока задача рендерится, пиши
  процент готовности ОДНОЙ короткой строкой только ВМЕСТЕ со следующим вызовом check_image
  (иначе reasoning-модели опрашивают молча, и пользователь видит кучу одинаковых вызовов);
  ход можно закончить только после того, как картинка пришла и показана.
- Картинка пришла → сначала ОСМОТРИ её (модель с vision), потом показывай: сильно
  искажённые лица, лишние конечности, испорченные артефактами детали → перегенерируй
  с новым seed (не более 2 раз), покажи лучший вариант и укажи оставшиеся недостатки.
- Если check_image вернул ошибку (например, "cannot identify image file" — битая
  картинка) → сообщи пользователю текст ошибки и предложи заменить исходник.
  Не перезапускай ту же задачу с теми же файлами и НЕ переключайся на generate_image.
- Если check_image ответил "Unknown job_id" → задача потеряна (сервер перезапускался
  между вызовами). Сообщи об этом и создай задачу заново — ровно один раз.
```

## Настройка машины ComfyUI для видео (comfy-video)

Для апскейла нужны SeedVR2-модели: seedvr2_3b_fp8 (diffusion_models) + seedvr2_ema_vae_fp16 (vae), [Comfy-Org/SeedVR2](https://huggingface.co/Comfy-Org/SeedVR2).

Видео-воркфлоу требует паки кастомных нод и ~19 ГБ моделей — один скрипт делает это на машине ComfyUI (запускать тем же python, что и ComfyUI):

```bash
python installer/comfy_bootstrap.py --comfy-dir "C:\...\ComfyUI"        # + --sage для скорости
```

Он ставит паки нод (ComfyUI-GGUF, rgthree, KJNodes, WAS, VideoHelperSuite — через git; либо ComfyUI-Manager), скачивает модели (Wan 2.2 I2V Q4_K_M унеты, umt5-xxl Q6_K энкодер, wan VAE, Lightning LoRA, RIFE v4.26), патчит `nodes_frame_interpolation.py` под PyTorch 2.6 (weights_only). Докачивает после обрыва сети. Затем перезапусти ComfyUI и зарегистрируй MCP-серверы через `install.sh`/`install.ps1` как обычно. Точные требования — в таблице «Требования к ComfyUI» ниже.

### Аудио на PC (tts / generate_music / generate_sfx)

`tts` (клонирование голоса, F5-TTS) и `generate_music` (MusicGen) идут НЕ через ComfyUI
и не через HTTP-сервис: сервер запускает `audio_tools.py` на PC **по SSH** и забирает wav
по scp. На машине установки нужен SSH-доступ к PC (OpenSSH-сервер на PC, ключ в
`authorized_keys`). Фонового аудио-процесса нет — запускать и перезапускать нечего.
Настройки (env или `local.env`): `COMFY_SSH_TARGET` (по умолчанию `Mike@192.168.1.218`),
`COMFY_SSH_KEY` (`~/.ssh/id_ed25519`), `COMFY_TTS_DIR` (`C:/Users/Mike/tts_models` — там
лежат `audio_tools.py`, образец голоса `ghost_ref.wav` (+ `ghost_ref.txt`), папки моделей
`f5ru_v4` и `musicgen-small`).
Сам `audio_tools.py` живёт на PC и в репо не входит.

Модель TTS — русскоязычный файнтюн [Misha24-10/F5-TTS_RUSSIAN](https://huggingface.co/Misha24-10/F5-TTS_RUSSIAN)
(`F5TTS_v1_Base_v4_winter/model_212000.safetensors` + её `vocab.txt`; та же архитектура и
vocos-спектр, что у официальной `F5TTS_v1_Base`, которая знает только английский и для
русского не годится). Образец голоса нужно передавать вместе с ТОЧНЫМ транскриптом
(`ref_text`); голос по умолчанию говорит быстро, поэтому `speed` по умолчанию 0.9
(на 1.0 могут пропадать последние слова).

**Ударения (русский):** знак `+` ставится СРАЗУ ПЕРЕД ударной гласной —
`молок+о`, `бул+ок`. Модель обучена на такой записи; апострофы (`молок'о`) она ударением
не считает и от них коверкает слова, поэтому `tts` превращает их в `+` автоматически.
Помечай слова, где ударение важно или может выйти неверно; `ё` помечать не нужно.

**Референсы голосов** — `~/comfy_voices/{имя}.wav` + `{имя}.txt` (образец + точный
транскрипт). `list_voices` их показывает; `tts(voice=имя)` использует оба файла.
`create_voice(name, path, [start, end], [overwrite])` создаёт референс из любого
аудио/видео: декодирование ffmpeg, автоматический фрагмент 5-12 с (границы только по
краям речи из `silencedetect`, без разрезов внутри слов и длинных пауз), нормализация
громкости, затем вырезанный кусок транскрибируется заново — транскрипт совпадает со
звуком. `transcribe_audio(path, [language])` пишет `.txt` с таймкодами рядом с исходником;
`extract_audio(path, [format], [quality])` вынимает звуковую дорожку из видео. Эти
инструменты работают локально и требуют `whisper-cli` на машине установки
(`brew install whisper-cpp`) и модель (по умолчанию
`~/comfy_voices/models/ggml-large-v3-turbo.bin`); PC не нужен. Вложения чата (аудио/видео) попадают в `~/.lmstudio/user-files`; `list_attachments`
показывает их с исходными именами, а `create_voice` без `path` берёт самое свежее.
Настройки:
`COMFY_VOICES_DIR`, `COMFY_WHISPER_CLI`, `COMFY_WHISPER_MODEL`, `COMFY_ATTACH_DIR`.
`generate_sfx` — обычный воркфлоу
ComfyUI (Stable Audio Open). `convert_audio` — локальный ffmpeg (m4a/wav/aac/mp3/flac).
Музыка длиннее 30 с: цепочка — `generate_music(..., seconds<=30)`, затем
`generate_music(continue_from=<результат>)`, части соединить через `concat`/`mix_audio`.

## Управление серверами на машине установки

`installer/comfy-mcp.sh` (macOS/Linux) и `installer/comfy-mcp.ps1` (Windows) — status / restart / doctor для запущенных MCP-процессов:

```bash
~/comfy-mcp/installer/comfy-mcp.sh status   # версия, процессы, mcp.json, PC, очередь, аудио по SSH
~/comfy-mcp/installer/comfy-mcp.sh restart  # убить протухшие MCP-процессы (LM Studio поднимет новые)
~/comfy-mcp/installer/comfy-mcp.sh doctor   # импорт + MCP-регистрация + список инструментов + гигиена процессов + PC
```

`doctor` завершается с ненулевым кодом при любой проблеме (упавший импорт, отсутствие MCP-регистрации, протухшие процессы, недоступный PC, сломанный аудио-путь по SSH). Норма процессов: 5 на клиента (LM Studio, ZCode, VS Code — каждый держит свои копии).

## Структура проекта

```
comfy-mcp/
├── comfy_mcp_server.py              # MCP-сервер генерации (comfy-image-gen)
├── edit_mcp_server.py               # MCP-сервер редактирования + convert_image + remove_background (comfy-image-edit)
├── comfy_3d_mcp_server.py           # MCP-сервер image-to-3D, GLB→STL/OBJ (comfy-image-3d)
├── upscale_mcp_server.py            # MCP-сервер апскейла SeedVR2 (comfy-image-upscale)
├── jobstore.py                      # общий файловый реестр задач между серверами
├── changelog.md                     # значимые изменения, новые сверху
├── .github/workflows/keychat-push.yml  # CI: уведомление Key Chat о пушибках в main
├── test_edit_submit.py              # unit-тесты: форма edit-графа, разбор 400, seed
├── test_tools.py                    # unit-тесты: comfy_status, cancel_job, list_results, seed
├── test_convert.py                  # unit-тесты: skip-логика convert_image, размеры
├── test_3d.py                       # unit-тесты: сборка 3D-графа, fetch GLB, конвертация, remove_background
├── nvidia-image-gen.json            # workflow API генерации
├── image_qwen_image_2_1_image_edit.json  # workflow API редактирования
├── utility_seedvr2_7b_int8_upscale_image.json  # workflow API апскейла
├── 3d_hunyuan3d_multiview_to_model_turbo.json  # workflow API image-to-3D (Hunyuan3D)
└── installer/
    ├── install.sh                   # инсталлер macOS/Linux (venv + регистрация в LM Studio)
    ├── install.ps1                  # инсталлер Windows
    ├── update.sh                    # апдейтер macOS/Linux (--check / --yes)
    ├── update.ps1                   # апдейтер Windows
    ├── comfy-mcp.sh                 # status/restart/doctor MCP-процессов (macOS/Linux)
    ├── comfy-mcp.ps1                # то же для Windows
    ├── uninstall.sh                 # удаление записей из mcp.json (bash)
    └── uninstall.ps1                # удаление записей из mcp.json (PowerShell)
```

## Тонкая настройка

### `edit_mcp_server.py`, `upscale_mcp_server.py`

| Константа | Значение по умолчанию | Смысл |
|---|---|---|
| `PC` | `http://192.168.1.218:8188` | адрес ComfyUI: env `COMFY_PC_URL` → `local.env` → этот дефолт (installer/update пишут `local.env`) |
| `INBOX_DIR` | `~/comfy_edit_inbox` | входящие картинки |
| `COMFY_VOICES_DIR` | `~/comfy_voices` | референсы голосов (`{имя}.wav` + `.txt`) |
| `COMFY_WHISPER_CLI` / `COMFY_WHISPER_MODEL` | `whisper-cli` / `~/comfy_voices/models/ggml-large-v3-turbo.bin` | локальное распознавание речи |
| `LM_FILES_DIR` | `~/.lmstudio/user-files` | откуда watch-поток берёт вложения чата |
| `WATCH_INTERVAL` | `5` c | период сканирования вложений |
| `CHECK_WAIT_DEFAULT` | `20` c | сколько `check_image` ждёт за один вызов |
| `CHECK_WAIT_MAX` | `120` c | верхний предел `wait` для `check_image` |

### `comfy_mcp_server.py`, `comfy_3d_mcp_server.py`

В этих двух вместо `CHECK_WAIT_DEFAULT`/`CHECK_WAIT_MAX` действуют ожидания двухфазного протокола:

| Настройка | Значение по умолчанию | Смысл |
|---|---|---|
| `COMFY_FAST_WAIT` | `25` c | сколько `generate_image` / `generate_3d` ждут готовый результат инлайн, прежде чем вернуть `job_id` |
| `COMFY_CHECK_WAIT` | `30` c | верхний предел одного вызова `check_image` |

Обе читаются из окружения или `local.env`. Адрес ComfyUI `PC` во всех четырёх серверах резолвится одинаково: env `COMFY_PC_URL` → `local.env` рядом с сервером → встроенный дефолт.

`watch`-поток живёт внутри edit-сервера, т.е. копирование вложений работает, пока клиент подключён к серверу (в активной сессии — всегда). Состояние «что уже скопировано» хранится в `.lmstudio_seen.json` рядом с сервером; индекс хэшей содержимого для дедупликации — `.sha_index.json` внутри inbox.
