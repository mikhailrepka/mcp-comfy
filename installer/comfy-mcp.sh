#!/bin/bash
# comfy-mcp: статус и перезапуск MCP-серверов на этом Mac.
#
# Использование:
#   ./comfy-mcp.sh status    # версия, процессы, регистрация, PC, очередь
#   ./comfy-mcp.sh restart   # убить все (протухшие) MCP-процессы; новые поднимет
#                            # LM Studio: Developer -> MCP -> Restart
#   ./comfy-mcp.sh doctor    # импорт-проверка каждого сервера (зависимости/ошибки)
#
# Скрипт трекается в репо: src/installer/comfy-mcp.sh (+ .ps1 для Windows).
#
# Фон: LM Studio копит протухшие MCP-процессы (старые не умирают при
# переподключении — "WebSocket closed by the client" в логах). Убийство
# безопасно: незавершённые задачи живут в общем jobstore (~/.comfy_mcp_jobs.json),
# а новые процессы поднимутся при следующем рестарте MCP-сессии.
set -u

MCP_JSON="$HOME/.lmstudio/mcp.json"
COMFY_DIR="$HOME/comfy-mcp"
PY="$COMFY_DIR/.venv/bin/python"
SERVERS="comfy_mcp_server.py edit_mcp_server.py upscale_mcp_server.py comfy_3d_mcp_server.py comfy_video_mcp_server.py"
PC_URL=$(sed -n 's/^COMFY_PC_URL=//p' "$COMFY_DIR/local.env" 2>/dev/null)
PC_URL=${PC_URL:-http://192.168.1.218:8188}

AUDIO_URL=$(sed -n 's/^COMFY_AUDIO_URL=//p' "$COMFY_DIR/local.env" 2>/dev/null)
AUDIO_URL=${AUDIO_URL:-$(echo "$PC_URL" | sed 's/:8188$/:8199/')}

audio_status() {
  echo "=== Аудио-сервис ($AUDIO_URL)"
  if curl -s --max-time 5 "$AUDIO_URL/health" >/dev/null 2>&1; then
    echo "  доступен (tts / generate_music работают)"
  else
    echo "  НЕ ЗАПУЩЕН — tts и generate_music не работают (запуск на PC: python audio_tools.py serve)"
  fi
}

ps_matches() {
  pgrep -f "(comfy_mcp_server|edit_mcp_server|upscale_mcp_server|comfy_3d_mcp_server|comfy_video_mcp_server)\.py" 2>/dev/null
}

cmd_status() {
  echo "=== Версия установки"
  echo "$(cat "$COMFY_DIR/VERSION" 2>/dev/null || echo unknown)  ($COMFY_DIR)"

  echo; echo "=== MCP-процессы"
  pids=$(ps_matches)
  if [ -z "$pids" ]; then
    echo "не запущены (LM Studio поднимет при рестарте MCP-сессии)"
  else
    for pid in $pids; do
      cmd=$(ps -p "$pid" -o command= 2>/dev/null | sed 's/.*\///')
      echo "  $pid  $cmd"
    done
    n=$(echo $pids | wc -w | tr -d ' ')
    # норма: 5 (только LM Studio) или 10 (LM Studio + ZCode — серверы зарегистрированы
    # в обоих клиентах; каждый держит свою копию). VS Code тоже запускает свои копии —
    # тогда процессов может быть легально больше, это не протухшие.
    expected=10
    [ "$n" -gt "$expected" ] && echo "  ВНИМАНИЕ: $n процессов > $expected — возможно протухшие (лечится: ./comfy-mcp.sh restart); учти, VS Code тоже держит копии"
  fi

  echo; echo "=== Регистрация в mcp.json"
  "$PY" - "$MCP_JSON" <<'PYEOF' 2>/dev/null || echo "  не удалось прочитать $MCP_JSON"
import json, os, sys
cfg = json.load(open(sys.argv[1]))
for name, s in sorted(cfg.get("mcpServers", {}).items()):
    if "comfy" not in name:
        continue
    script = s.get("args", ["?"])[0]
    ok = "ok" if os.path.isfile(script) else "ФАЙЛ НЕ НАЙДЕН!"
    print(f"  {name}: {script} [{ok}]")
PYEOF

  echo; echo "=== PC ($PC_URL)"
  if curl -s --max-time 5 "$PC_URL/system_stats" >/dev/null; then
    echo "  ComfyUI доступен"
    curl -s --max-time 5 "$PC_URL/queue" | "$PY" -c "
import json, sys
q = json.load(sys.stdin)
print(f'  очередь: {len(q[\"queue_running\"])} running, {len(q[\"queue_pending\"])} pending')" 2>/dev/null
  else
    echo "  НЕ ДОСТУПЕН (спит? ComfyUI запущен?)"
  fi

  audio_status
}

cmd_restart() {
  pids=$(ps_matches)
  if [ -z "$pids" ]; then
    echo "MCP-процессов нет — чисто."
  else
    n=$(echo $pids | wc -w | tr -d ' ')
    for pid in $pids; do
      kill "$pid" 2>/dev/null || kill -9 "$pid" 2>/dev/null
    done
    sleep 1
    left=$(ps_matches | wc -w | tr -d ' ')
    if [ "$left" = "0" ]; then
      echo "Остановлено протухших процессов: $n"
    else
      echo "ВНИМАНИЕ: $left не умерли: $(ps_matches | tr '\n' ' ')"
    fi
  fi
  echo
  echo "Теперь в LM Studio: Developer -> MCP -> Restart — серверы поднимутся на текущем коде ($(cat "$COMFY_DIR/VERSION" 2>/dev/null || echo unknown))."
}

cmd_doctor() {
  echo "=== Doctor: импорт + MCP-регистрация + инструменты (без сети)"
  cd "$COMFY_DIR" || exit 1
  fail=0
  "$PY" - <<'PYEOF' 2>/tmp/cm_doctor_err || fail=1
import asyncio, importlib, sys
sys.path.insert(0, ".")
mods = ["comfy_mcp_server", "edit_mcp_server", "upscale_mcp_server",
        "comfy_3d_mcp_server", "comfy_video_mcp_server", "jobstore"]
fail = 0
for name in mods:
    try:
        mod = importlib.import_module(name)
    except Exception as e:
        print(f"  {name}: IMPORT FAIL — {e}")
        fail = 1
        continue
    if not hasattr(mod, "app"):
        print(f"  {name}: ok (утилита, без MCP)")
        continue
    handlers = [t.__name__ for t in mod.app.request_handlers]
    missing = [h for h in ("ListToolsRequest", "CallToolRequest") if h not in handlers]
    if missing:
        print(f"  {name}: MCP FAIL — не зарегистрировано: {', '.join(missing)} "
              f"(клиент увидит -32601 'Method not found')")
        fail = 1
        continue
    tools = asyncio.run(mod.list_tools())
    print(f"  {name}: ok — MCP зарегистрирован, tools: "
          f"{', '.join(t.name for t in tools)}")
sys.exit(1 if fail else 0)
PYEOF
  err=$?
  [ $err -ne 0 ] && echo "  детали: $(tail -1 /tmp/cm_doctor_err)"
  rm -f /tmp/cm_doctor_err

  echo
  echo "=== Гигиена процессов"
  pids=$(ps_matches)
  n=$(echo $pids | wc -w | tr -d ' ')
  if [ -z "$pids" ]; then
    echo "  процессов нет (LM Studio поднимет при рестарте MCP-сессии)"
  elif [ "$n" -gt 10 ]; then
    echo "  ВНИМАНИЕ: $n процессов (норма <=10: 5 LM Studio + 5 ZCode; VS Code держит свои копии — сравни с выводом status) — возможно протухшие, лечится: ./comfy-mcp.sh restart"
    fail=1
  else
    echo "  ok ($n процессов)"
  fi

  echo
  echo "=== Аудио-сервис ($AUDIO_URL)"
  if curl -s --max-time 5 "$AUDIO_URL/health" >/dev/null 2>&1; then
    echo "  доступен (tts / generate_music работают)"
  else
    echo "  НЕ ЗАПУЩЕН — tts и generate_music не работают (запуск на PC: python audio_tools.py serve)"
    fail=1
  fi

  echo
  echo "=== PC ($PC_URL)"
  if curl -s --max-time 5 "$PC_URL/system_stats" >/dev/null; then
    echo "  доступен"
  else
    echo "  НЕ ДОСТУПЕН (спит? ComfyUI запущен?)"
    fail=1
  fi
  exit $fail
}

case "${1:-status}" in
  status) cmd_status ;;
  restart) cmd_restart ;;
  doctor) cmd_doctor ;;
  *) echo "Использование: $0 status|restart|doctor"; exit 1 ;;
esac
