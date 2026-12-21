# master_lib.ps1 — 基础设施层：进程锁 / 日志 / 配置读取 / 路径变量 /
# 模拟器启停 / 数据清理。由 master.ps1 dot-source 引入，函数与变量直接
# 在主脚本作用域生效（与原来写在同一文件里完全等价）。
. (Join-Path $PSScriptRoot "adb_sync.ps1")
. (Join-Path $PSScriptRoot "adb_lib.ps1")
# Start-MuMu 失败原因：master.ps1 用它决定日志/通知文案，避免把
# 「地址写不进配置」误报成「模拟器启动失败」。
$script:StartMuMuError = ""

# ---- master.lock 句柄独占锁 — 防计划任务双触发并发双跑（v4.2 重构）：----
# 排他性由「打开锁文件并持有 FileShare.Read 独占句柄到进程退出」保证，OS 兜底：
# 持有者活着 = 其他 master 再用 ReadWrite 打开必失败（IOException）；持有者死了 =
# OS 自动关闭其句柄，残留锁文件可被下一轮 OpenOrCreate 直接接管覆写，无需判活。
# 旧版 CreateNew+读内容判活方案的两个洞由此消除：
# 1) A 创建锁后、写入内容前的瞬间，B 读到空内容会把 A 的活锁误判成陈旧锁删掉
#    （双跑）——新方案完全不读内容判活，不存在该窗口；
# 2) 断电残留锁的 PID 被复用给别的 pwsh 窗口时，需要启动时间/命令行层层兜底——
#    新方案里死进程句柄必然被 OS 回收，PID 复用与判活彻底无关。
# FileShare.Read 允许 GUI/导出脚本（runner.lock_details、export_operbox、cleanup）
# 在挂机运行中读取锁内容做诊断显示，不破坏现有读方；但写打开仍互斥。
# 锁内容仍写 "PID|进程启动时间(UTC Ticks)"（ASCII，v4.1 格式不变），只作诊断，
# 不参与本脚本的判活。
$lockFile = Join-Path $PSScriptRoot "master.lock"
$script:lockFs = $null
$myStartTicks = (Get-Process -Id $PID).StartTime.ToUniversalTime().Ticks
try {
    $script:lockFs = [System.IO.File]::Open($lockFile,
        [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite,
        [System.IO.FileShare]::Read)
} catch {
    # 打不开 = 有活实例持有句柄（死进程的句柄会被 OS 回收，不会阻塞）；其余
    # 异常（权限等）同样保守放弃——宁可少跑一轮，不冒双跑风险
    $lockContent = ""
    try { $lockContent = [System.IO.File]::ReadAllText($lockFile).Trim() } catch { }
    Write-Host "Another instance is already running (or lock unavailable: $lockContent). Exiting."
    try {
        Add-Content -Path (Join-Path $PSScriptRoot "master_log.txt") -Value ("[{0}] Another instance is already running (lock: {1}), exit." -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $lockContent) -ErrorAction SilentlyContinue
    } catch { }
    exit 0
}
# 接管陈旧锁时文件可能比新内容长（旧 PID|ticks 更长）：先截断再写，防残留
# 字节拼进 ticks 字段被 GUI 读出错值。写入后不关句柄：独占持有到进程退出
$script:lockFs.SetLength(0)
$lockBytes = [System.Text.Encoding]::ASCII.GetBytes("$PID|$myStartTicks")
$script:lockFs.Write($lockBytes, 0, $lockBytes.Length)
$script:lockFs.Flush()

function Release-Lock {
    # 收尾统一出口：先关句柄再删文件（句柄未关时 Remove-Item 会因占用失败）；
    # 崩溃/被杀场景句柄由 OS 回收，残留锁文件由下一轮 OpenOrCreate 直接接管
    try { if ($script:lockFs) { $script:lockFs.Close() } } catch { }
    $script:lockFs = $null
    Remove-Item $lockFile -Force -ErrorAction SilentlyContinue
}

# ---- 默认路径（config.json 可覆盖；见下方配置读取段）----
$adb = "D:\软件\MuMu模拟器\MuMuPlayer\nx_main\adb.exe"
$device = "127.0.0.1:16384"
$cli = "D:\软件\MuMu模拟器\MuMuPlayer\nx_main\mumu-cli.exe"
# 官服 MAA 目录默认值：探测 D:\软件\MAA 下 MAA-v*-win-x64（须含 MAA.exe）取版本号
# 最新。MAA 版本更新是原地升级、目录名不变（gui maa_update 同口径），目录名里的
# 版本号只在首次安装时真实，因此不钉死具体版本；config.json 的 paths.maa_official
# 永远优先（见下方配置读取段），这段探测只补「无配置文件」时的默认值
$maaOfficialDir = "D:\软件\MAA\MAA-v6.11.1-win-x64"
$probeVer = $null
foreach ($probeDir in (Get-ChildItem "D:\软件\MAA" -Directory -ErrorAction SilentlyContinue)) {
    if ($probeDir.Name -match '^MAA-v(\d+(?:\.\d+)*)-win-x64$' -and
        (Test-Path (Join-Path $probeDir.FullName "MAA.exe"))) {
        $v = [version]$Matches[1]
        if ($null -eq $probeVer -or $v -gt $probeVer) {
            $probeVer = $v
            $maaOfficialDir = $probeDir.FullName
        }
    }
}
$maaOfficial = Join-Path $maaOfficialDir "MAA.exe"
$maaBilibili = "D:\软件\MAA（b）\MAA.exe"
$maaBilibiliDir = "D:\软件\MAA（b）"
$scriptDir = $PSScriptRoot
$root = Split-Path -Parent $scriptDir   # 项目根（gui/plugins/config.json 所在）
$signalFile = Join-Path $scriptDir "maa_done.signal"
$logFile = Join-Path $scriptDir "master_log.txt"
# MAA 无进展判超时（秒）：该账号这段时间内没有任何战斗/任务推进才放弃；
# 正常打关（一直有进战斗/结算心跳）不再受单号总时长限制。
$maaStallTimeoutSec = 180
# 原地打转判失败（2026-11-24 事故）：MuMu 画面冻结后 MAA 每秒仍在写 SubTask 回调，
# 「无新回调」的停滞判定被完全骗过，连点同一个入口 15127 次、整轮永不收尾。
# 改按 MAA 自己的 exec_times 累计次数判定：按 action 分点击类 200 次 / 等待类 600 次
# （正常峰值 93 次来自 LoadingIcon 加载、90 次来自 PRTS1 每 5 秒的战斗开始轮询）。
$maaRepeatLimit = 200
$maaRepeatWaitLimit = 600
# 单账号 MAA 硬上限（秒）：进程活着 + 日志持续刷新但永远跑不完时，到点强制判失败，
# 保证重试与收尾（关模拟器/关机）一定执行。正常一个号 16-17 分钟，45 分钟是 2.7 倍余量。
$maaHardLimitSec = 45 * 60
# 整轮总时长上限（秒）：全部账号 + 失败重试的总预算，到点后不再启动新账号并强制收尾。
# 正常一轮约 70-80 分钟（4 号 × 18 分钟），含全量重试最坏约 150 分钟；180 分钟是兜底，
# 防止「每号都慢一点」叠加成整轮拖到天亮（2026-11-24 事故的最坏推演是 6 小时）。
$maaRoundLimitSec = 180 * 60
# 失败重试等待（秒）：部分账号失败时，全部号跑完后等待该秒数再对失败号重试一遍；
# 全部号都失败视为系统性问题（模拟器/ADB/网络/游戏维护），不重试直接收尾。
$retryFailedDelaySec = 60
# 模拟器启动等待上限（秒）：config.timeouts.launch_wait_sec 可覆盖（GUI「运行设置→启动等待」）
$mumuLaunchTimeoutSec = 120
# 游戏更新检测：v1.3.2 起并入 login_check.ps1（同一套更新标记等待 + 失败快判 +
# 安装器检测），不再单独跑 game_update_wait.ps1（每号省 ~50 秒探测窗）。
# behavior.wait_game_update / timeouts.game_update_min 保留读取但不再单独使用，
# 更新等待上限由 login_check 的 hardDeadline（2 小时）兜底。
# 插件运行时：优先 GUI 虚拟环境，其次安装包内置运行时
$venvPython = Join-Path $root "gui\.venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) { $venvPython = Join-Path $root "gui\runtime\python.exe" }
$baseSchedulePy = Join-Path $root "plugins\base_schedule\base_schedule.py"
$fightStagePy = Join-Path $root "plugins\fight_stage\fight_stage.py"
$farmGuardPy = Join-Path $root "plugins\farm_guard\farm_guard.py"
$fiammettaPy = Join-Path $root "plugins\fiammetta\fiammetta.py"
$infrastCollectPy = Join-Path $root "plugins\infrast_collect\infrast_collect.py"
$accountTasksPy = Join-Path $root "plugins\account_tasks\account_tasks.py"
$combatReportPy = Join-Path $root "plugins\combat_report\combat_report.py"
$notifyPy = Join-Path $root "plugins\notify\notify.py"
$runHistoryDir = Join-Path $scriptDir "run_history"
# 本轮运行历史元数据（Save-RunHistory 使用；MAIN 里按模式改写 $runMode）。
# 两个字段必须来自同一个采样，避免跨秒时历史 JSON 与失败现场目录不一致。
$runNow = Get-Date
$runStartTs = $runNow.ToString("yyyy-MM-dd HH:mm:ss")
$runStamp = $runNow.ToString("yyyyMMdd_HHmmss")
$runMode = "farm"

# ---- 读取 GUI 配置（项目根 config.json），字段缺失时回退上面的默认值 ----
# config.json 由「MAA 挂机控制台」GUI 生成；文件不存在时流程与旧版完全一致。
. (Join-Path $PSScriptRoot "config_lib.ps1")
$config = Read-AppConfigJson (Join-Path $root "config.json")
# 插件/通知统一经 --config 传入的配置路径：必须显式定义——未定义的变量求值
# 为 $null，pwsh 7 会把参数数组里的 $null 元素直接丢弃，子进程 argparse 收到
# 「--config --account」报 expected one argument（exit 2），farm 全线误判自检失败
$configPath = Join-Path $root "config.json"
if ($config) {
    $p = $config.paths
    if ($null -ne $p -and $p.adb)          { $adb = [string]$p.adb }
    if ($null -ne $p -and $p.device)       { $device = [string]$p.device }
    if ($null -ne $p -and $p.cli)          { $cli = [string]$p.cli }
    if ($null -ne $p -and $p.maa_official) {
        $maaOfficial = [string]$p.maa_official
        $maaOfficialDir = Split-Path -Parent $maaOfficial
    }
    if ($null -ne $p -and $p.maa_bilibili) {
        $maaBilibili = [string]$p.maa_bilibili
        $maaBilibiliDir = Split-Path -Parent $maaBilibili
    }
    if ($null -ne $config.timeouts -and $null -ne $config.timeouts.maa_min) {
        # 键名沿用 maa_min（GUI「运行设置」同键），语义为"无进展判超时分钟数"
        $maaStallTimeoutSec = [int]$config.timeouts.maa_min * 60
    }
    # 以下三个键默认不在 GUI 里暴露，手改 config.json 可调；缺省/非法值保持内置默认
    if ($null -ne $config.timeouts -and $null -ne $config.timeouts.maa_repeat_max -and
        [int]$config.timeouts.maa_repeat_max -gt 0) {
        $maaRepeatLimit = [int]$config.timeouts.maa_repeat_max
    }
    if ($null -ne $config.timeouts -and $null -ne $config.timeouts.maa_repeat_wait_max -and
        [int]$config.timeouts.maa_repeat_wait_max -gt 0) {
        $maaRepeatWaitLimit = [int]$config.timeouts.maa_repeat_wait_max
    }
    if ($null -ne $config.timeouts -and $null -ne $config.timeouts.maa_hard_max_min -and
        [int]$config.timeouts.maa_hard_max_min -gt 0) {
        $maaHardLimitSec = [int]$config.timeouts.maa_hard_max_min * 60
    }
    if ($null -ne $config.timeouts -and $null -ne $config.timeouts.round_max_min -and
        [int]$config.timeouts.round_max_min -gt 0) {
        $maaRoundLimitSec = [int]$config.timeouts.round_max_min * 60
    }
    if ($null -ne $config.timeouts -and $null -ne $config.timeouts.launch_wait_sec) {
        $mumuLaunchTimeoutSec = [int]$config.timeouts.launch_wait_sec
    }
    $closeEmulator = $true
    if ($null -ne $config.behavior -and $null -ne $config.behavior.close_emulator) {
        $closeEmulator = [bool]$config.behavior.close_emulator
    }
    $morningShutdown = $true
    if ($null -ne $config.behavior -and $null -ne $config.behavior.morning_shutdown) {
        $morningShutdown = [bool]$config.behavior.morning_shutdown
    }
    $eveningShutdown = $false
    if ($null -ne $config.behavior -and $null -ne $config.behavior.evening_shutdown) {
        $eveningShutdown = [bool]$config.behavior.evening_shutdown
    }
} else {
    $closeEmulator = $true; $morningShutdown = $true; $eveningShutdown = $false
}

# ---- 账号列表：config.accounts 必须为数组（由控制台「账号管理」页维护）----
# 非数组/缺失时拒绝运行（防跑错号）；旧点击切号流程已废弃
$accountList = $null
if ($config -and $null -ne $config.accounts -and $config.accounts -is [System.Array]) {
    $accountList = @($config.accounts)
}

function Log($msg) {
    $time = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    $line = "$time - $msg"
    Write-Host $line
    try { Add-Content $logFile $line -Encoding UTF8 -ErrorAction SilentlyContinue } catch {}
}

function Start-MuMu {
    Log "=== Starting MuMu ==="
    $script:StartMuMuError = "模拟器启动失败"
    # 必须早于 ADB 地址同步、切号和配置插件；等 Run-MAA 才清理已经太晚。
    # 两套 MAA 都可能仍在控制同一个模拟器，所以先一起接管。
    try {
        foreach ($dir in @($maaOfficialDir, $maaBilibiliDir) | Select-Object -Unique) {
            Stop-StaleMaa $dir
        }
    } catch {
        $script:StartMuMuError = 'MAA 运行环境准备失败：' + $_.Exception.Message
        Log ('ERROR: ' + $script:StartMuMuError)
        return $false
    }
    $oldDevice = [string]$script:device
    & $adb kill-server 2>$null | Out-Null
    Start-Sleep 1
    $preferPort = 0
    if ($device -match ':(\d+)$') { $preferPort = [int]$Matches[1] }
    $vmConfigPath = Get-MuMuVmConfigPath -ToolPath $cli -PreferPort $preferPort
    if ($vmConfigPath) { Log ("ADB port source: {0}" -f $vmConfigPath) }
    else { Log "WARN: 未找到 MuMu 实例配置，改用 ADB 设备表发现端口" }
    # 只接受装着目标游戏的设备：避免机器上还有别的模拟器/真机时，把切号数据
    # 推到错误设备上（候选里包含通用的 emulator-5554）。
    $gamePackages = @("com.hypergryph.arknights", "com.hypergryph.arknights.bilibili")
    # 模拟器没在跑时直接 launch：既省掉一轮 connect 探测的等待，也避免
    # 「先探测几十秒再启动」把 launch_wait_sec 预算吃掉。
    # 只认 MuMu 主程序：只剩 MuMuVMMHeadless 是上次异常退出的无头僵尸实例
    # （OPTIMIZATION.md 记录过的事故态，画面抓不到），这时必须重新 launch。
    $mumuRunning = [bool](Get-Process -Name "MuMuNxMain" -ErrorAction SilentlyContinue)
    if (-not $mumuRunning -and (Get-Process -Name "MuMuVMMHeadless" -ErrorAction SilentlyContinue)) {
        Log "WARN: 只检测到无头虚拟机残留（MuMuVMMHeadless），按未启动处理并重新拉起"
    }
    $initialFound = $null
    if ($mumuRunning) {
        $initialFound = Find-AdbDevice -VmConfigPath $vmConfigPath -CurrentDevice $device -RequireAnyPackage $gamePackages
    }
    if (-not $initialFound) {
        Log "Launching instance..."
        & $cli control -v 0 launch 2>$null | Out-Null
    } else {
        $script:device = [string]$initialFound
        Log ("发现已运行的 ADB 实例：{0}" -f $script:device)
    }
    $relaunched = $false
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while ($sw.Elapsed.TotalSeconds -lt $mumuLaunchTimeoutSec) {
        $found = if ($initialFound) { $initialFound; $initialFound = $null } else { Find-AdbDevice -VmConfigPath $vmConfigPath -CurrentDevice $script:device -RequireAnyPackage $gamePackages }
        if ($found) {
            $script:device = [string]$found
            Log ("ADB connected ({0:N0}s): {1}" -f $sw.Elapsed.TotalSeconds, $script:device)
            $remaining = [math]::Max(1, [int]($mumuLaunchTimeoutSec - $sw.Elapsed.TotalSeconds))
            $bootReady = Wait-AdbBootReady -Device $script:device -Samples 2 -IntervalSec 2 -TimeoutSec ([math]::Min(60, $remaining))
            if (-not $bootReady -and -not (Test-AdbOnline -Device $script:device)) {
                Log "WARN: 设备未就绪，继续等待"
            } else {
                if ($bootReady) { Log "Boot completed and ADB state stable" }
                else { Log "WARN: boot_completed 未连续两次确认，但设备在线，按原流程继续（由登录校验兜底）" }
                $syncOk = Sync-ConfirmedAdbDevice -ConfigPath $configPath -ConfirmedDevice $script:device -MaaDirs @($maaOfficialDir, $maaBilibiliDir)
                if (-not $syncOk) {
                    # GUI 保存/杀软占用通常只持续几百毫秒，重试一次再降级
                    Start-Sleep -Milliseconds 400
                    $syncOk = Sync-ConfirmedAdbDevice -ConfigPath $configPath -ConfirmedDevice $script:device -MaaDirs @($maaOfficialDir, $maaBilibiliDir)
                }
                if ($syncOk) {
                    if ($script:LastAdbSyncWarning) { Log ("WARN: " + $script:LastAdbSyncWarning) }
                    if ($script:device -ne $oldDevice) {
                        $suffix = if ($script:LastAdbSyncWarning) { "（MAA 同步有警告，见上一行）" } else { "（已回写 config 与 MAA 全部方案）" }
                        Log ("ADB 地址已变更：{0} -> {1}{2}" -f $oldDevice, $script:device, $suffix)
                    }
                    # paths 存在但缺 device 键时不能直接赋值（PSCustomObject 会抛异常）
                    if ($config -and $config.paths) {
                        $config.paths | Add-Member -NotePropertyName device -NotePropertyValue $script:device -Force
                    }
                    return $true
                }
                # 写不进 config 不判死：子脚本会自行重发现并再试一次回写，
                # 直接 FATAL + 关机等于把可恢复故障升级成整天不跑。
                $detail = if ($script:LastAdbSyncWarning) { $script:LastAdbSyncWarning } else { "config.json 被占用或损坏" }
                $script:LastAdbSyncWarning = "ADB 已连接（$script:device），但地址写不进配置：$detail；本轮继续，子脚本会自行重连并重试回写"
                Log ("WARN: " + $script:LastAdbSyncWarning)
                return $true
            }
        }
        if (-not $relaunched -and $sw.Elapsed.TotalSeconds -ge 45) {
            # 首启命令偶发丢失（CLI 窗口期未就绪）是已知故障态，重发一次是幂等的；
            # 不要用启动前的进程快照判断——那时 MuMuNxMain 可能已存在但虚拟机没起来。
            $relaunched = $true
            Log "WARN: 45 秒仍未拿到可用设备，重新拉起模拟器实例"
            & $cli control -v 0 launch 2>$null | Out-Null
        }
        Start-Sleep 2
    }
    if ($script:LastAdbError -match '未安装目标游戏') {
        $script:StartMuMuError = "未检测到已安装的明日方舟客户端"
    }
    if ($script:LastAdbError) { Log ("ERROR: MuMu timeout（最后错误：{0}）" -f $script:LastAdbError) }
    else { Log "ERROR: MuMu timeout" }
    return $false
}

function Stop-StaleMaa([string]$maaDir) {
    # 启动前清理：只杀「本 MAA 目录」下的残留实例（上次崩溃/异常遗留）。按进程
    # 可执行文件路径匹配，不按名字全局杀——用户手动开的别的 MAA（人工
    # 排障/查看）不能误杀；同目录的手动 MAA 与脚本会写同一份配置，必须清
    if ([string]::IsNullOrWhiteSpace($maaDir)) { return }
    $maaExe = [IO.Path]::GetFullPath((Join-Path $maaDir 'MAA.exe'))
    foreach ($proc in @(Get-Process -Name "MAA" -ErrorAction SilentlyContinue)) {
        try {
            # Path 读不到（权限/刚好退出）的实例不按名称误杀，插件仍会保守检查。
            try { $p = $proc.Path } catch { continue }
            if (-not $p) { continue }
            $sameInstall = [IO.Path]::GetFullPath($p).Equals($maaExe, [StringComparison]::OrdinalIgnoreCase)
            $processDir = Split-Path -Parent $p
            if (-not $sameInstall -and (Test-Path -LiteralPath $maaDir -PathType Container) -and
                (Test-Path -LiteralPath $processDir -PathType Container)) {
                # 字符串不同也可能是同一目录的 junction/短路径。复用插件 Python
                # 比较目录身份，不比较 exe 文件身份（另一安装可能硬链接同一 exe）。
                if (-not $venvPython -or -not (Test-Path -LiteralPath $venvPython)) {
                    throw '无法确认 MAA 目录身份：Python 运行时不可用'
                }
                $identity = & $venvPython -c 'import os,sys; print(int(os.path.samefile(sys.argv[1], sys.argv[2])))' $maaDir $processDir 2>$null
                if ($LASTEXITCODE -ne 0 -or $identity -notin @('0', '1')) {
                    throw '无法确认 MAA 目录身份'
                }
                $sameInstall = ($identity -eq '1')
            }
            if (-not $sameInstall) { continue }
            Log ('关闭已运行的 MAA：{0} (PID {1})' -f $p, $proc.Id)
            try {
                Stop-Process -InputObject $proc -Force -ErrorAction Stop
            } catch {
                if (-not $proc.HasExited) { throw }
            }
            # 终止请求返回不代表进程已退出；等句柄释放后才允许修改配置/再次启动。
            if (-not $proc.WaitForExit(15000)) { throw "MAA 退出超时：$p" }
        } finally {
            if ($proc -is [Diagnostics.Process]) { $proc.Dispose() }
        }
    }
}

# ---- 数据清理（16:00 下午班完整清理；凌晨班只清截图，见 MAIN）----
# 与 GUI「运行设置 → 数据清理」一致：debug 目录 / 残留临时文件 / 测试遗留文件 /
# 旧配置备份 / master_log.txt 超限截断（>1MB 保留尾部 512KB）。
# 在运行开始阶段执行，清的是上一轮的残留，不影响本轮；master.lock 正在使用不删。
function Clear-UnnecessaryData {
    # 1) debug 目录（登录校验截图 + 捕获日志）
    $debugDir = Join-Path $scriptDir "debug"
    if (Test-Path $debugDir) {
        Get-ChildItem $debugDir -File -ErrorAction SilentlyContinue |
            Remove-Item -Force -ErrorAction SilentlyContinue
    }
    # 2) 残留临时文件（正常结束会自删，异常中断会残留）
    foreach ($name in @("switch_output.tmp", "switch_error.tmp", "master.lock.tmp", "maa_done.signal")) {
        Remove-Item (Join-Path $scriptDir $name) -Force -ErrorAction SilentlyContinue
    }
    # 3) 测试遗留文件（调试时 dump 的登录缓存，含 token）
    foreach ($name in @("_t1.xml", "_t2.xml", "_t3.bin")) {
        Remove-Item (Join-Path $scriptDir $name) -Force -ErrorAction SilentlyContinue
    }
    # 4) 旧配置备份
    Remove-Item (Join-Path $root "config.json.bak") -Force -ErrorAction SilentlyContinue
    # 5) master_log.txt 超限截断（>1MB 保留尾部 512KB 并对齐行首；此刻无活动日志句柄，安全）
    $logPath = Join-Path $scriptDir "master_log.txt"
    if (Test-Path $logPath) {
        $size = (Get-Item $logPath).Length
        if ($size -gt 1048576) {
            try {
                $all = [System.IO.File]::ReadAllBytes($logPath)
                $tail = $all[($all.Length - 524288)..($all.Length - 1)]
                # 对齐行首；注意 PS 5.1 范围索引 $arr[5..-1] 会倒序，必须显式复制
                $nl = [Array]::IndexOf($tail, [byte]10)
                if ($nl -ge 0 -and $nl -lt $tail.Length - 1) {
                    $keep = New-Object byte[] ($tail.Length - $nl - 1)
                    [Array]::Copy($tail, $nl + 1, $keep, 0, $keep.Length)
                    $tail = $keep
                }
                $note = [System.Text.Encoding]::UTF8.GetBytes(
                    ("{0} - [清理] 旧日志已截断（原 {1} KB），仅保留最近部分`n" -f
                     (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), [int]($size / 1024)))
                $out = New-Object byte[] ($note.Length + $tail.Length)
                [Array]::Copy($note, 0, $out, 0, $note.Length)
                [Array]::Copy($tail, 0, $out, $note.Length, $tail.Length)
                [System.IO.File]::WriteAllBytes($logPath, $out)
            } catch {}
        }
    }
    Log "Cleaned up old debug data"
}

function Clear-CacheData {
    # 只清 Python 字节码缓存（__pycache__）。MAA 持久引用生成的基建计划，
    # 未轮到的账号不会重建计划，删除会导致单独启动 MAA 时配置索引越界。
    # 只清项目代码目录，不碰 .venv（虚拟环境属运行环境）。
    foreach ($cacheDir in @((Join-Path $root "gui\core"), (Join-Path $root "gui\pages"), (Join-Path $root "plugins"))) {
        if (Test-Path $cacheDir) {
            Get-ChildItem $cacheDir -Directory -Recurse -Filter "__pycache__" -ErrorAction SilentlyContinue |
                Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    Remove-Item (Join-Path $root "gui\__pycache__") -Recurse -Force -ErrorAction SilentlyContinue
    Log "Cleaned Python caches (base schedule plans preserved)"
}
