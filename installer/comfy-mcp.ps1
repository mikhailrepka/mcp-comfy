# comfy-mcp: статус и перезапуск MCP-серверов (Windows / PowerShell).
# Шпаргалка: .\comfy-mcp.ps1 status | restart | doctor
#
# Фон: LM Studio копит протухшие MCP-процессы (старые не умирают при
# переподключении). Убийство безопасно: незавершённые задачи живут в общем
# jobstore (~/.comfy_mcp_jobs.json), новые процессы поднимутся при следующем
# рестарте MCP-сессии (Developer -> MCP -> Restart).
# Норма процессов: 5 (только LM Studio) или 10 (LM Studio + ZCode).
param(
    [Parameter(Position = 0)]
    [ValidateSet("status", "restart", "doctor")]
    [string]$Command = "status"
)

$ErrorActionPreference = "SilentlyContinue"

$ComfyDir = Join-Path $env:USERPROFILE "comfy-mcp"
$VenvPython = Join-Path $ComfyDir ".venv\Scripts\python.exe"
$McpJson = Join-Path $env:USERPROFILE ".lmstudio\mcp.json"
$ScriptRe = '(comfy_mcp_server|edit_mcp_server|upscale_mcp_server|comfy_3d_mcp_server|comfy_video_mcp_server)\.py'

# PC_URL: env COMFY_PC_URL -> local.env -> дефолт
$PcUrl = $env:COMFY_PC_URL
if (-not $PcUrl) {
    $LocalEnv = Join-Path $ComfyDir "local.env"
    if (Test-Path $LocalEnv) {
        $PcUrl = (Get-Content $LocalEnv | Where-Object { $_ -match '^COMFY_PC_URL=' }) -replace '^COMFY_PC_URL=', ''
    }
}
if (-not $PcUrl) { $PcUrl = "http://192.168.1.218:8188" }

function Get-McpPids {
    Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
        Where-Object { $_.CommandLine -match $ScriptRe } |
        Select-Object -ExpandProperty ProcessId
}

function Get-Version {
    $V = Join-Path $ComfyDir "VERSION"
    if (Test-Path $V) { Get-Content $V -Raw } else { "unknown" }
}

function Show-Status {
    Write-Host "=== Версия установки"
    Write-Host "  $(Get-Version)  ($ComfyDir)"

    Write-Host ""
    Write-Host "=== MCP-процессы"
    $Pids = @(Get-McpPids)
    if ($Pids.Count -eq 0) {
        Write-Host "  не запущены (LM Studio поднимет при рестарте MCP-сессии)"
    } else {
        foreach ($Pid_ in $Pids) {
            $Cmd = (Get-CimInstance Win32_Process -Filter "ProcessId=$Pid_").CommandLine
            Write-Host "  $Pid_  $Cmd"
        }
        # норма: 5 (только LM Studio) или 10 (LM Studio + ZCode); VS Code держит свои копии
        if ($Pids.Count -gt 10) {
            Write-Host "  ВНИМАНИЕ: $($Pids.Count) процессов > 10 — возможно протухшие (лечится: .\comfy-mcp.ps1 restart); учти, VS Code тоже держит копии"
        }
    }

    Write-Host ""
    Write-Host "=== Регистрация в mcp.json"
    if (Test-Path $McpJson) {
        $Cfg = Get-Content $McpJson -Raw | ConvertFrom-Json
        foreach ($Prop in $Cfg.mcpServers.PSObject.Properties) {
            if ($Prop.Name -notmatch "comfy") { continue }
            $Script = $Prop.Value.args[0]
            $Ok = if (Test-Path $Script) { "ok" } else { "ФАЙЛ НЕ НАЙДЕН!" }
            Write-Host "  $($Prop.Name): $Script [$Ok]"
        }
    } else {
        Write-Host "  не найден: $McpJson"
    }

    Write-Host ""
    Write-Host "=== PC ($PcUrl)"
    try {
        Invoke-RestMethod "$PcUrl/system_stats" -TimeoutSec 5 | Out-Null
        Write-Host "  ComfyUI доступен"
        try {
            $Q = Invoke-RestMethod "$PcUrl/queue" -TimeoutSec 5
            Write-Host "  очередь: $($Q.queue_running.Count) running, $($Q.queue_pending.Count) pending"
        } catch {}
    } catch {
        Write-Host "  НЕ ДОСТУПЕН (спит? ComfyUI запущен?)"
    }
}

function Invoke-Restart {
    $Pids = @(Get-McpPids)
    if ($Pids.Count -eq 0) {
        Write-Host "MCP-процессов нет — чисто."
    } else {
        foreach ($Pid_ in $Pids) {
            try { Stop-Process -Id $Pid_ -Force -ErrorAction Stop } catch {}
        }
        Start-Sleep -Seconds 1
        $Left = @(Get-McpPids)
        if ($Left.Count -eq 0) {
            Write-Host "Остановлено протухших процессов: $($Pids.Count)"
        } else {
            Write-Host "ВНИМАНИЕ: $($Left.Count) не умерли: $($Left -join ' ')"
        }
    }
    Write-Host ""
    Write-Host "Теперь в LM Studio: Developer -> MCP -> Restart — серверы поднимутся на текущем коде ($(Get-Version))."
}

function Invoke-Doctor {
    Write-Host "=== Doctor: импорт + MCP-регистрация + инструменты (без сети)"
    $Fail = $false
    $Mods = @("comfy_mcp_server", "edit_mcp_server", "upscale_mcp_server",
              "comfy_3d_mcp_server", "comfy_video_mcp_server", "jobstore")
    $Probe = @"
import asyncio, importlib, sys
sys.path.insert(0, ".")
fail = 0
for name in ["comfy_mcp_server", "edit_mcp_server", "upscale_mcp_server",
             "comfy_3d_mcp_server", "comfy_video_mcp_server", "jobstore"]:
    try:
        mod = importlib.import_module(name)
    except Exception as e:
        print(f"  {name}: IMPORT FAIL - {e}"); fail = 1; continue
    if not hasattr(mod, "app"):
        print(f"  {name}: ok (утилита, без MCP)"); continue
    handlers = [t.__name__ for t in mod.app.request_handlers]
    missing = [h for h in ("ListToolsRequest", "CallToolRequest") if h not in handlers]
    if missing:
        print(f"  {name}: MCP FAIL - не зарегистрировано: {', '.join(missing)}"); fail = 1; continue
    tools = asyncio.run(mod.list_tools())
    print(f"  {name}: ok - MCP зарегистрирован, tools: " + ", ".join(t.name for t in tools))
sys.exit(1 if fail else 0)
"@
    $Out = & $VenvPython -c $Probe 2>&1
    $Out | ForEach-Object { Write-Host "  $_" }
    if ($LASTEXITCODE -ne 0) { $Fail = $true }

    Write-Host ""
    Write-Host "=== Гигиена процессов"
    $Pids = @(Get-McpPids)
    if ($Pids.Count -eq 0) {
        Write-Host "  процессов нет (LM Studio поднимет при рестарте MCP-сессии)"
    } elseif ($Pids.Count -gt 10) {
        Write-Host "  ВНИМАНИЕ: $($Pids.Count) процессов (норма <=10: 5 LM Studio + 5 ZCode; VS Code держит свои копии) — возможно протухшие, лечится: .\comfy-mcp.ps1 restart"
        $Fail = $true
    } else {
        Write-Host "  ok ($($Pids.Count) процессов)"
    }

    Write-Host ""
    Write-Host "=== PC ($PcUrl)"
    try {
        Invoke-RestMethod "$PcUrl/system_stats" -TimeoutSec 5 | Out-Null
        Write-Host "  доступен"
    } catch {
        Write-Host "  НЕ ДОСТУПЕН (спит? ComfyUI запущен?)"
        $Fail = $true
    }
    if ($Fail) { exit 1 }
}

switch ($Command) {
    "status"  { Show-Status }
    "restart" { Invoke-Restart }
    "doctor"  { Invoke-Doctor }
}
