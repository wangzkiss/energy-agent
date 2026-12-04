# 一键重启：先停掉本项目正在跑的 BFF(8088) 与前端(8090/8091)，再调用 start.ps1 重新拉起。
#
# 用法：
#   powershell.exe -NoProfile -ExecutionPolicy Bypass -File "E:\Desktop\zuolin\energy-agent\restart.ps1"
#   ... restart.ps1 -WebPort 8091   # 前端换端口
#   ... restart.ps1 -BffOnly        # 只重启 BFF，不碰前端
#   ... restart.ps1 -Force          # 端口归属无法确认时也强制结束
#
# 只结束“确认属于本项目”的进程：命令行带项目路径、8088 的 /health 是本项目签名、
# 或前端页面是本项目的 index.html。无法确认时默认不动手，避免误杀别的服务。
[CmdletBinding()]
param(
    [int]$WebPort = 0,
    [int]$WaitSeconds = 30,
    [switch]$BffOnly,
    [switch]$Force
)

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$logDir = Join-Path $root "logs"
$startScript = Join-Path $root "start.ps1"
$bffPort = 8088

if (-not (Test-Path -LiteralPath $startScript)) {
    throw "start.ps1 not found next to restart.ps1: $startScript"
}
if ($BffOnly) {
    $WebPort = 0
} elseif (-not $WebPort) {
    if ($env:CHAT_WEB_PORT) {
        $WebPort = [int]$env:CHAT_WEB_PORT
    } else {
        $WebPort = 8090
    }
}

function Get-PortPids([int]$Port) {
    try {
        return @(
            Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop |
                Select-Object -ExpandProperty OwningProcess -Unique
        )
    } catch {
        return @()
    }
}

function Get-ProcessInfo([int]$TargetPid) {
    $process = Get-Process -Id $TargetPid -ErrorAction SilentlyContinue
    if (-not $process) {
        return $null
    }
    $commandLine = ""
    try {
        $commandLine = [string](
            Get-CimInstance Win32_Process -Filter "ProcessId = $TargetPid" -ErrorAction Stop
        ).CommandLine
    } catch {
        $commandLine = ""
    }
    return [pscustomobject]@{
        Id          = $process.Id
        Name        = $process.ProcessName
        CommandLine = $commandLine
    }
}

# 8088 的 /health 带项目专属字段（metric_semantic_layer / sql_investigation），用它确认身份。
function Test-ProjectBffHealth([int]$Port) {
    try {
        $health = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 3
        $names = @($health.PSObject.Properties.Name)
        return ($names -contains "metric_semantic_layer" -and $names -contains "sql_investigation")
    } catch {
        return $false
    }
}

# 前端 dev server 的 HTML 来自 web/src/index.html（#root + /main.js 脚本）。
function Test-ProjectWebPage([int]$Port) {
    try {
        $response = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/" -TimeoutSec 3 -UseBasicParsing
        $html = [string]$response.Content
        return ($html -match 'id="root"' -and $html -match 'main\.js')
    } catch {
        return $false
    }
}

function Test-IsProjectProcess($Info, [int]$Port, [bool]$IsBff) {
    if (-not $Info) {
        return $false
    }
    $commandLine = [string]$Info.CommandLine
    if ($commandLine.IndexOf($root, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
        return $true
    }
    if ($IsBff) {
        if (Test-ProjectBffHealth -Port $Port) {
            return $true
        }
        # uvicorn 的启动命令里通常没有绝对路径，只能按“python + uvicorn app:app”识别。
        return ($Info.Name -match '^python' -and $commandLine -match 'uvicorn' -and $commandLine -match 'app:app')
    }
    if (Test-ProjectWebPage -Port $Port) {
        return $true
    }
    # rspack dev server：node ...rspack... serve，脚本路径一般落在本项目的 node_modules 下。
    return ($Info.Name -match '^node' -and $commandLine -match 'rspack' -and $commandLine -match 'serve')
}

# ---------------------------------------------------------------------------
# 1. 找出端口占用者并确认归属
# ---------------------------------------------------------------------------
$requiredPorts = @($bffPort)
if (-not $BffOnly) {
    $requiredPorts += $WebPort
}
$requiredPorts = @($requiredPorts | Select-Object -Unique)

$stalePorts = @()
if (-not $BffOnly) {
    $stalePorts = @(@(8090, 8091) | Where-Object { $requiredPorts -notcontains $_ } | Select-Object -Unique)
}

$toStop = @()
$blocked = @()
$leftAlone = @()

foreach ($port in ($requiredPorts + $stalePorts)) {
    $isRequired = $requiredPorts -contains $port
    $isBff = ($port -eq $bffPort)
    foreach ($processId in (Get-PortPids $port)) {
        $info = Get-ProcessInfo $processId
        if (-not $info) {
            continue
        }
        $isOurs = Test-IsProjectProcess -Info $info -Port $port -IsBff $isBff
        $entry = [pscustomobject]@{
            Port = $port
            Id   = $info.Id
            Name = $info.Name
        }
        if ($isOurs -or $Force) {
            $toStop += $entry
        } elseif ($isRequired) {
            $blocked += $entry
        } else {
            $leftAlone += $entry
        }
    }
}

if ($blocked.Count -gt 0) {
    Write-Host "[stop] 以下端口被无法确认归属的进程占用，已终止操作（未结束任何进程）：" -ForegroundColor Red
    foreach ($item in $blocked) {
        Write-Host ("       {0} <- PID {1} ({2})" -f $item.Port, $item.Id, $item.Name) -ForegroundColor Red
    }
    Write-Host "       确认可以结束它，请加 -Force 重新执行。" -ForegroundColor Yellow
    exit 1
}
foreach ($item in $leftAlone) {
    Write-Host ("[skip] 端口 {0} 是别的服务（PID {1} {2}），保留不动。" -f $item.Port, $item.Id, $item.Name) -ForegroundColor DarkYellow
}

# 同一个进程只结束一次。
$seenPids = @{}
$stopList = @()
foreach ($item in $toStop) {
    if (-not $seenPids.ContainsKey($item.Id)) {
        $seenPids[$item.Id] = $true
        $stopList += $item
    }
}

# ---------------------------------------------------------------------------
# 2. 结束旧进程，等端口释放
# ---------------------------------------------------------------------------
if ($stopList.Count -eq 0) {
    Write-Host "[stop] 没有运行中的实例，直接启动。" -ForegroundColor DarkGray
} else {
    foreach ($item in $stopList) {
        # taskkill 失败时会写 stderr，临时放宽 ErrorActionPreference，避免被当成异常。
        $saved = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            & taskkill.exe /PID $item.Id /T /F 2>&1 | Out-Null
        } catch {
            # 进程可能刚好自己退出了；真正的判据是下面端口有没有释放。
        }
        $ErrorActionPreference = $saved

        # 进程退出需要一点时间，别用“立刻查不到”当成功条件。
        $exitDeadline = (Get-Date).AddSeconds(5)
        while ((Get-Process -Id $item.Id -ErrorAction SilentlyContinue) -and (Get-Date) -lt $exitDeadline) {
            Start-Sleep -Milliseconds 200
        }
        $note = ""
        if (-not ($item.Port -eq $bffPort -or $item.Port -eq $WebPort)) {
            $note = "（历史端口）"
        }
        if (Get-Process -Id $item.Id -ErrorAction SilentlyContinue) {
            Write-Host ("[stop] 端口 {0} 上的 {1} (PID {2}) 仍在退出{3}，继续等端口释放..." -f $item.Port, $item.Name, $item.Id, $note) -ForegroundColor DarkYellow
        } else {
            Write-Host ("[stop] 端口 {0} 上的 {1} (PID {2}) 已结束{3}" -f $item.Port, $item.Name, $item.Id, $note) -ForegroundColor Yellow
        }
    }

    $watchPorts = @($stopList | Select-Object -ExpandProperty Port -Unique)
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    while ((Get-Date) -lt $deadline) {
        $busy = @($watchPorts | Where-Object { (Get-PortPids $_).Count -gt 0 })
        if ($busy.Count -eq 0) {
            break
        }
        Start-Sleep -Milliseconds 300
    }
    $busy = @($watchPorts | Where-Object { (Get-PortPids $_).Count -gt 0 })
    if ($busy.Count -gt 0) {
        throw "端口 $($busy -join ', ') 在 $WaitSeconds 秒内没有释放，请手动检查。"
    }
}

# ---------------------------------------------------------------------------
# 3. 归档上一次日志，再调用 start.ps1
# ---------------------------------------------------------------------------
$archiveDir = Join-Path $logDir "archive"
# 只归档“会被重启”的服务的日志：运行中的进程还占着文件句柄，移动会失败。
$logNames = @("bff.err.log", "bff.out.log")
if (-not $BffOnly) {
    $logNames += @("web.err.log", "web.out.log")
}
foreach ($logName in $logNames) {
    try {
        $logPath = Join-Path $logDir $logName
        if (-not (Test-Path -LiteralPath $logPath)) {
            continue
        }
        if ((Get-Item -LiteralPath $logPath).Length -eq 0) {
            Remove-Item -LiteralPath $logPath -Force
            continue
        }
        New-Item -ItemType Directory -Force -Path $archiveDir | Out-Null
        $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
        $base = $logName -replace '\.log$', ''
        Move-Item -LiteralPath $logPath -Destination (Join-Path $archiveDir "$base-$stamp.log") -Force
    } catch {
        # 归档失败不能挡住重启。
        Write-Host "[log] 归档 $logName 失败（忽略）：$($_.Exception.Message)" -ForegroundColor DarkYellow
    }
}
if (Test-Path -LiteralPath $archiveDir) {
    Get-ChildItem -LiteralPath $archiveDir -Filter "*.log" |
        Sort-Object LastWriteTime -Descending |
        Select-Object -Skip 40 |
        Remove-Item -Force -ErrorAction SilentlyContinue
}

$psExe = (Get-Process -Id $PID).Path
if (-not $psExe) {
    $psExe = "powershell.exe"
}
$startArgs = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $startScript)
if ($BffOnly) {
    $startArgs += "-BffOnly"
} else {
    $env:CHAT_WEB_PORT = [string]$WebPort
}

Write-Host "[start] 正在重启（前端端口 $(if ($BffOnly) { '不启动' } else { $WebPort })）..." -ForegroundColor Cyan
$global:LASTEXITCODE = 0
& $psExe @startArgs
$exitCode = $LASTEXITCODE
if ($exitCode -ne 0) {
    Write-Host "[start] start.ps1 退出码 $exitCode，最近错误见 logs\bff.err.log / logs\web.err.log" -ForegroundColor Red
    exit $exitCode
}

Write-Host ""
Write-Host "重启完成（旧日志已归档到 logs\archive\）。" -ForegroundColor Green
Write-Host "BFF:      http://127.0.0.1:$bffPort"
if (-not $BffOnly) {
    Write-Host "Frontend: http://127.0.0.1:$WebPort"
}
