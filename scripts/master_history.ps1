# master_history.ps1 — 留痕与通知层：运行历史 JSON 写入 / 通知推送。
# 由 master.ps1 dot-source 引入（依赖 master_lib.ps1 的 $runHistoryDir /
# $runStartTs / $runStamp / $runMode / $config / $venvPython / $notifyPy /
# $configPath / Log，以及 master_plugins.ps1 的 Invoke-Plugin；$results /
# $bsBatch / $totalSw 在 MAIN 阶段赋值，函数体调用时才取值，不受影响）。

# ---- 失败现场容量上限 ----
# 每个失败号最多归档 3 个文件；按每天 2 轮 × 4 号全失败约 7MB/天估算，60 天可达
# 400MB 以上，且历史 JSON 被手动删掉时证据会变成孤儿。每轮写完历史后统计
# <yyyyMMdd_HHmmss> 证据目录总量，超限就从最老的轮次删起，只删证据、不动 run_*.json。
# 上限默认 200MB；config.cleanup.evidence_limit_mb（正数）可覆盖。
function Get-EvidenceLimitBytes {
    $mb = $null
    if ($config -and $config.cleanup) { $mb = $config.cleanup.evidence_limit_mb }
    if ($null -ne $mb) {
        $n = [double]0
        if ([double]::TryParse([string]$mb, [ref]$n) -and $n -gt 0) { return [long]($n * 1MB) }
    }
    return [long](200MB)
}

# 证据目录只认 <yyyyMMdd_HHmmss> 形式，避免误删 run_history 下其它目录；
# 返回按目录名升序（即时间从老到新）。
function Get-EvidenceDirs([string]$Dir) {
    if (-not $Dir -or -not (Test-Path -LiteralPath $Dir)) { return @() }
    return @(Get-ChildItem -LiteralPath $Dir -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match '^\d{8}_\d{6}$' } | Sort-Object Name)
}

function Get-DirectorySizeBytes([string]$Path) {
    $sum = [long]0
    foreach ($f in @(Get-ChildItem -LiteralPath $Path -Recurse -File -ErrorAction SilentlyContinue)) {
        $sum += [long]$f.Length
    }
    return $sum
}

# 删除超出上限的最老证据目录；当前轮（$Keep）永不删除，保留诊断现场。
# 返回 @{ total; limit; removed }，removed 是被删掉的目录名数组。
function Remove-ExcessEvidence {
    param([string]$Dir = "", [long]$LimitBytes = 0, [string]$Keep = "")
    if (-not $Dir) { $Dir = $runHistoryDir }
    if ($LimitBytes -le 0) { $LimitBytes = Get-EvidenceLimitBytes }
    $dirs = Get-EvidenceDirs $Dir
    $sizes = @{}
    $total = [long]0
    foreach ($d in $dirs) {
        $n = Get-DirectorySizeBytes $d.FullName
        $sizes[$d.Name] = $n
        $total += $n
    }
    $removed = @()
    foreach ($d in $dirs) {
        if ($total -le $LimitBytes) { break }
        if ($Keep -and $d.Name -eq $Keep) { continue }
        Remove-Item -LiteralPath $d.FullName -Recurse -Force -ErrorAction SilentlyContinue
        if (-not (Test-Path -LiteralPath $d.FullName)) {
            $total -= $sizes[$d.Name]
            $removed += $d.Name
        }
    }
    return [ordered]@{ total = $total; limit = $LimitBytes; removed = @($removed) }
}

# ---- 运行历史留存：每轮结束写一份 JSON 到 scripts\run_history\（GUI「运行历史」页读取）----
# 记录模式/班次/每号结果与失败原因；保留 60 天，且总数超 400 时删最老的
# （切号/收菜多轮时兜底）。写入失败只告警，不影响主流程收尾。
function Save-RunHistory($fatalReason) {
    try {
        New-Item -ItemType Directory -Force $runHistoryDir | Out-Null
        $accs = @()
        foreach ($r in $results) {
            # 历史页的 reason 保持原样可读：重试仍失败的号拼回「重试后仍失败：」前缀
            $reason = [string]$r.Reason
            if (-not $r.OK -and $r.Retried -and $reason) { $reason = "重试后仍失败：" + $reason }
            $accs += [ordered]@{
                name    = [string]$r.Account
                ok      = [bool]$r.OK
                dur_min = $r.Minutes
                skipped = [bool]($null -eq $r.Minutes)
                reason  = $reason
                step    = [string]$r.Step   # 失败步骤名（切号/登录校验/任务开关自检/MAA 运行）
                retried = [bool]$r.Retried  # 该号经过失败重试（成功与否都标）
                status  = [string]$r.Status
                warning = [string]$r.Warning
                retry_allowed = [bool]$r.RetryAllowed
            }
        }
        $obj = [ordered]@{
            version   = 1
            start     = $runStartTs
            stamp     = $runStamp
            end       = (Get-Date -Format "yyyy-MM-dd HH:mm:ss")
            mode      = $runMode
            batch     = $bsBatch
            total_min = [math]::Round($totalSw.Elapsed.TotalMinutes, 1)
            passed    = 0
            failed    = 0
            warned    = @($results | Where-Object { $_.Status -eq 'warning' }).Count
            # 2026-11-26 起主控不再产生 unknown（被打断一律按失败重试），新记录恒为 0；
            # 字段保留以免改变运行历史 JSON 的字段集（旧记录里仍可能出现，GUI 兼容展示）
            unknown   = @($results | Where-Object { $_.Status -eq 'unknown' }).Count
            fatal     = [string]$fatalReason
            accounts  = $accs
        }
        if ($fatalReason) {
            $obj.failed = 1   # 没跑起来（如模拟器启动失败）也留痕，历史页可见
        } else {
            $obj.passed = @($results | Where-Object { $_.OK -and $null -ne $_.Minutes }).Count
            $obj.failed = @($results | Where-Object { -not $_.OK }).Count
        }
        $json = ConvertTo-Json -InputObject $obj -Depth 5
        # UTF-8 无 BOM（PS 5.1 的 Out-File utf8 带 BOM，GUI 读带 BOM 文件要 utf-8-sig，统一无 BOM）
        [System.IO.File]::WriteAllText(
            (Join-Path $runHistoryDir ("run_" + $runStamp + ".json")), $json,
            (New-Object System.Text.UTF8Encoding($false)))
        $files = @(Get-ChildItem $runHistoryDir -Filter "run_*.json" -File -ErrorAction SilentlyContinue)
        $cutoff = (Get-Date).AddDays(-60)
        $i = 0
        foreach ($f in ($files | Sort-Object Name -Descending)) {
            $i++
            if ($f.LastWriteTime -lt $cutoff -or $i -gt 400) {
                Remove-Item $f.FullName -Force -ErrorAction SilentlyContinue
                # 同名的失败现场目录（run_history\<stamp>\）跟着删：证据不独立计时，
                # 否则历史 JSON 清完了、几百 MB 截图还留在盘上
                $stampName = $f.BaseName -replace '^run_', ''
                $evidenceDir = Join-Path $runHistoryDir $stampName
                if (Test-Path -LiteralPath $evidenceDir) {
                    Remove-Item $evidenceDir -Recurse -Force -ErrorAction SilentlyContinue
                }
            }
        }
        # 兜底：历史 JSON 被手动删过、只剩证据目录时按目录时间单独清。
        # 只认 <yyyyMMdd_HHmmss> 形式的目录名，不碰 run_history 下将来可能新增的其它目录
        foreach ($d in @(Get-ChildItem $runHistoryDir -Directory -ErrorAction SilentlyContinue)) {
            if ($d.Name -match '^\d{8}_\d{6}$' -and $d.LastWriteTime -lt $cutoff) {
                Remove-Item $d.FullName -Recurse -Force -ErrorAction SilentlyContinue
            }
        }
        # 容量兜底：证据总量超过上限时从最老的轮次开始删（当前轮保留）
        $limit = Get-EvidenceLimitBytes
        $ev = Remove-ExcessEvidence -Dir $runHistoryDir -LimitBytes $limit -Keep $runStamp
        if ($ev.removed.Count -gt 0) {
            Log ("  [证据] 失败现场超上限，已清理 " + $ev.removed.Count + " 个最老轮次（现 " +
                [math]::Round($ev.total / 1MB, 1) + " MB / 上限 " +
                [math]::Round($limit / 1MB, 0) + " MB）")
        }
    } catch {
        Log ("  [WARN] 运行历史写入失败：" + $_.Exception.Message)
    }
}

# ---- 通知推送：经 plugins\notify 把本轮结果发到手机（渠道/密钥读 config.notify）----
# 失败推送到手机（每个失败账号一条）；成功推送由 master.ps1 MAIN 阶段按
# config.notify.on_success 开关决定是否调用（本函数只管发送，不判断成功/失败策略）。
# 手动切号/快速启动（-SwitchTo）人在电脑前，不推送。
# 推送本身失败只记日志，绝不影响收尾（弹窗/关机）。
function Send-RunNotify($title, $body) {
    if ($runMode -eq "switch" -or $runMode -eq "start") { return }
    $n = $null
    if ($config) { $n = $config.notify }
    if (-not $n -or -not $n.enabled) { return }
    if (-not (Test-Path $venvPython) -or -not (Test-Path $notifyPy)) {
        Log "  [WARN] 通知推送不可用（venv python 或插件缺失）"
        return
    }
    [void](Invoke-Plugin $notifyPy "通知" "通知推送" (
        @('send', '--config', $configPath, '--title', $title, '--body', $body)) "通知未发送")
}
