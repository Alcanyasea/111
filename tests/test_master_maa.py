"""MAA lifecycle regressions, with synthetic logs/signals and process boundaries."""
import tempfile
import unittest
from pathlib import Path

from tests.ps_harness import run_ps


SETUP = r'''
$signalFile = Join-Path $scriptDir 'maa_done.signal'
$maaDir = Join-Path $scriptDir 'fake-maa'
$null = New-Item -ItemType Directory -Path (Join-Path $maaDir 'debug') -Force
$logPath = Join-Path $maaDir 'debug/asst.log'
[IO.File]::WriteAllText($logPath, '')
$maaStallTimeoutSec = 0
$script:launches = 0
$script:kills = 0
$script:MaaRestartGraceSec = 0
function Get-CimInstance { @() }
function Start-Sleep { }
function Stop-StaleMaa { }
function Stop-Process { param($Id, [switch]$Force, $ErrorAction) $script:kills++ }
function Wait-Event { param($SourceIdentifier, $Timeout) }
'''


class MaaLifecycleTest(unittest.TestCase):
    def run_case(self, body):
        with tempfile.TemporaryDirectory() as tmp:
            return run_ps(self, Path(tmp),
                          ["scripts/master.ps1", "scripts/master_maa.ps1"], SETUP + body)

    def test_completion_during_launch_is_not_deleted(self):
        result = self.run_case(r'''
function Start-Process {
    $script:launches++
    [IO.File]::WriteAllText($signalFile, '')
    [pscustomobject]@{ HasExited = $false; Id = 424242 }
}
$ok = Run-MAA 'fake.exe' $maaDir 'test'
@{ok=$ok; status=$script:LastMaaStatus; launches=$script:launches} | ConvertTo-Json
''')
        self.assertTrue(result["ok"])
        self.assertEqual(result["launches"], 1)

    def test_old_errors_do_not_contaminate_new_run(self):
        result = self.run_case(r'''
[IO.File]::WriteAllText($logPath, 'TaskChainError {"taskchain":"Fight"}')
function Start-Process {
    [IO.File]::WriteAllText($signalFile, '')
    [pscustomobject]@{ HasExited = $true; Id = 424242 }
}
$ok = Run-MAA 'fake.exe' $maaDir 'test'
@{ok=$ok; errors=@($script:LastMaaChainErrors)} | ConvertTo-Json
''')
        self.assertTrue(result["ok"])
        self.assertEqual(result["errors"], [])

    def test_empty_startup_crash_retries_only_once(self):
        result = self.run_case(r'''
$maaStallTimeoutSec = 10
function Start-Process {
    $script:launches++
    [pscustomobject]@{ HasExited = $true; Id = 424242 }
}
$ok = Run-MAA 'fake.exe' $maaDir 'test'
@{ok=$ok; status=$script:LastMaaStatus; launches=$script:launches} | ConvertTo-Json
''')
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "dead-early")
        self.assertEqual(result["launches"], 2)

    def test_locked_log_keeps_unread_errors_for_recovery(self):
        result = self.run_case(r'''
$state = New-MaaLogState $maaDir
[IO.File]::WriteAllText($logPath, 'TaskChainError {"taskchain":"Fight"}')
$handle = [IO.File]::Open($logPath, 'Open', 'Read', 'None')
try { Read-MaaLogProgress $state; $blockedPosition = $state.Position }
finally { $handle.Dispose() }
Read-MaaLogProgress $state
@{blockedPosition=$blockedPosition; errors=@($state.Errors); readOK=$state.ReadOK} | ConvertTo-Json
''')
        self.assertEqual(result["blockedPosition"], 0)
        self.assertEqual(result["errors"], ["Fight"])
        self.assertTrue(result["readOK"])

    def test_rotation_and_split_error_are_read(self):
        result = self.run_case(r'''
[IO.File]::WriteAllText($logPath, ('x' * 100))
$state = New-MaaLogState $maaDir
[IO.File]::WriteAllText($logPath, 'TaskChainError {"task')
Read-MaaLogProgress $state
[IO.File]::AppendAllText($logPath, 'chain":"Fight"}')
Read-MaaLogProgress $state
@{errors=@($state.Errors); readOK=$state.ReadOK} | ConvertTo-Json
''')
        self.assertEqual(result["errors"], ["Fight"])
        self.assertTrue(result["readOK"])

    def test_old_heartbeat_in_carry_does_not_refresh_idle_timer(self):
        result = self.run_case(r'''
$state = New-MaaLogState $maaDir
[IO.File]::WriteAllText($logPath, 'append_callback | SubTaskStart')
Read-MaaLogProgress $state
$activity = $state.LastActivity
[IO.File]::AppendAllText($logPath, ' unrelated debug output')
Read-MaaLogProgress $state
@{unchanged=($activity -eq $state.LastActivity)} | ConvertTo-Json
''')
        self.assertTrue(result["unchanged"])

    def test_error_arriving_with_completion_is_not_reported_success(self):
        result = self.run_case(r'''
$maaStallTimeoutSec = 10
function Start-Process { [pscustomobject]@{ HasExited = $false; Id = 424242 } }
function Wait-Event {
    [IO.File]::AppendAllText($logPath, 'TaskChainError {"taskchain":"Fight"}')
    [IO.File]::WriteAllText($signalFile, '')
}
$ok = Run-MAA 'fake.exe' $maaDir 'test'
@{ok=$ok; status=$script:LastMaaStatus; errors=@($script:LastMaaChainErrors)} | ConvertTo-Json
''')
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "chain-error")
        self.assertEqual(result["errors"], ["Fight"])

    def test_startup_log_is_checked_even_if_completion_is_immediate(self):
        result = self.run_case(r'''
function Start-Process {
    [IO.File]::AppendAllText($logPath, 'TaskChainError { "taskchain" : "Infrast" }')
    [IO.File]::WriteAllText($signalFile, '')
    [pscustomobject]@{ HasExited = $false; Id = 424242 }
}
$ok = Run-MAA 'fake.exe' $maaDir 'test'
@{ok=$ok; status=$script:LastMaaStatus; errors=@($script:LastMaaChainErrors)} | ConvertTo-Json
''')
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "chain-error")
        self.assertEqual(result["errors"], ["Infrast"])

    def test_missing_executable_is_a_failure_result(self):
        result = self.run_case(r'''
function Start-Process { throw 'cannot launch' }
$ok = Run-MAA 'fake.exe' $maaDir 'test'
@{ok=$ok; status=$script:LastMaaStatus} | ConvertTo-Json
''')
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "launch-error")

    def test_completion_without_readable_log_is_not_success(self):
        r = self.run_case(r'''
$state = New-MaaLogState $maaDir
Remove-Item -LiteralPath $logPath
[IO.File]::WriteAllText($signalFile, '')
$state.Timer = [pscustomobject]@{Elapsed=[pscustomobject]@{TotalSeconds=0; TotalMinutes=0}}
function Wait-Event { $state.Timer.Elapsed.TotalSeconds += 31 }
$status = Wait-MAADone 10 $maaDir ([pscustomobject]@{HasExited=$true}) $state
@{status=$status} | ConvertTo-Json
''')
        self.assertEqual(r["status"], "log-error")

    def test_crash_after_startup_progress_does_not_retry(self):
        result = self.run_case(r'''
$maaStallTimeoutSec = 10
function Start-Process {
    $script:launches++
    [IO.File]::AppendAllText($logPath, 'append_callback | SubTaskStart')
    [pscustomobject]@{ HasExited = $true; Id = 424242 }
}
$ok = Run-MAA 'fake.exe' $maaDir 'test'
@{ok=$ok; status=$script:LastMaaStatus; launches=$script:launches} | ConvertTo-Json
''')
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "interrupted")
        self.assertEqual(result["launches"], 1)

    def test_update_child_is_followed_without_launching_again(self):
        result = self.run_case(r'''
$script:MaaRestartGraceSec = 30
$maaStallTimeoutSec = 100
$script:child = [pscustomobject]@{Id=222; HasExited=$false; Path=(Join-Path $maaDir 'MAA.exe'); StartTime=(Get-Date)}
function Start-Process {
    $script:launches++
    [pscustomobject]@{Id=111; HasExited=$true; StartTime=(Get-Date).AddSeconds(-5)}
}
function Get-CimInstance {
    [pscustomobject]@{ProcessId=222; ParentProcessId=111; ExecutablePath=$script:child.Path}
}
function Get-Process { return $script:child }
function Wait-Event {
    if ($script:LastMaaActiveProcess.Id -eq 222) { [IO.File]::WriteAllText($signalFile, '') }
}
$ok = Run-MAA (Join-Path $maaDir 'MAA.exe') $maaDir 'test'
@{ok=$ok; launches=$script:launches; kills=$script:kills} | ConvertTo-Json
''')
        self.assertTrue(result['ok'])
        self.assertEqual(result['launches'], 1)
        self.assertEqual(result['kills'], 1, '接续的新进程也必须收尾')

    def test_external_updater_restart_is_followed_without_launching_again(self):
        result = self.run_case(r'''
$script:MaaRestartGraceSec = 30
$maaStallTimeoutSec = 100
$updateLog = Join-Path $maaDir 'debug/pending-update-applier.log'
$script:child = [pscustomobject]@{Id=222; HasExited=$false; Path=(Join-Path $maaDir 'MAA.exe'); StartTime=(Get-Date)}
function Start-Process {
    $script:launches++
    $entry = "[2026-11-23 16:17:31.976] Parent PID: 111, root dir: $maaDir`n" +
        "[2026-11-23 16:17:32.600] Relaunch succeeded.`n"
    [IO.File]::WriteAllText($updateLog, $entry)
    [pscustomobject]@{Id=111; HasExited=$true; StartTime=(Get-Date).AddSeconds(-5)}
}
function Get-CimInstance {
    [pscustomobject]@{ProcessId=222; ParentProcessId=999; ExecutablePath=$script:child.Path}
}
function Get-Process { return $script:child }
function Wait-Event {
    if ($script:LastMaaActiveProcess.Id -eq 222) { [IO.File]::WriteAllText($signalFile, '') }
}
$ok = Run-MAA (Join-Path $maaDir 'MAA.exe') $maaDir 'test'
@{ok=$ok; status=$script:LastMaaStatus; launches=$script:launches; kills=$script:kills} | ConvertTo-Json
''')
        self.assertTrue(result['ok'])
        self.assertEqual(result['launches'], 1)
        self.assertEqual(result['kills'], 1, '更新器重开的进程也必须纳入收尾')

    def test_unrelated_reopen_is_not_adopted_or_relaunched_over(self):
        result = self.run_case(r'''
$maaStallTimeoutSec = 100
function Start-Process {
    $script:launches++
    [pscustomobject]@{Id=111; HasExited=$true; StartTime=(Get-Date).AddSeconds(-5)}
}
function Get-CimInstance {
    [pscustomobject]@{ProcessId=222; ParentProcessId=999; ExecutablePath=(Join-Path $maaDir 'MAA.exe')}
}
$ok = Run-MAA (Join-Path $maaDir 'MAA.exe') $maaDir 'test'
@{ok=$ok; status=$script:LastMaaStatus; launches=$script:launches; kills=$script:kills} | ConvertTo-Json
''')
        self.assertFalse(result['ok'])
        self.assertEqual(result['status'], 'interrupted')
        self.assertEqual(result['launches'], 1)
        self.assertEqual(result['kills'], 0)

    def test_stale_update_log_does_not_authorize_unrelated_reopen(self):
        result = self.run_case(r'''
$maaStallTimeoutSec = 100
$updateLog = Join-Path $maaDir 'debug/pending-update-applier.log'
$entry = "[2026-11-22 04:35:55.786] Parent PID: 111, root dir: $maaDir`n" +
    "[2026-11-22 04:35:55.838] Relaunch succeeded.`n"
[IO.File]::WriteAllText($updateLog, $entry)
function Start-Process {
    $script:launches++
    [pscustomobject]@{Id=111; HasExited=$true; StartTime=(Get-Date).AddSeconds(-5)}
}
function Get-CimInstance {
    [pscustomobject]@{ProcessId=222; ParentProcessId=999; ExecutablePath=(Join-Path $maaDir 'MAA.exe')}
}
$ok = Run-MAA (Join-Path $maaDir 'MAA.exe') $maaDir 'test'
@{ok=$ok; status=$script:LastMaaStatus; launches=$script:launches; kills=$script:kills} | ConvertTo-Json
''')
        self.assertFalse(result['ok'])
        self.assertEqual(result['status'], 'interrupted')
        self.assertEqual(result['launches'], 1)
        self.assertEqual(result['kills'], 0)

    def test_interrupted_conflict_does_not_leave_maa_running(self):
        result = self.run_case(r'''
$script:maaRunning = $false
function Stop-StaleMaa { $script:maaRunning = $false }
function Start-Process {
    $script:launches++
    $script:maaRunning = $true
    [pscustomobject]@{Id=111; HasExited=$true; StartTime=(Get-Date).AddSeconds(-5)}
}
function Get-CimInstance {
    [pscustomobject]@{ProcessId=222; ParentProcessId=999; ExecutablePath=(Join-Path $maaDir 'MAA.exe')}
}
$ok = Run-MAA (Join-Path $maaDir 'MAA.exe') $maaDir 'test'
@{ok=$ok; status=$script:LastMaaStatus; maaRunning=$script:maaRunning} | ConvertTo-Json
''')
        self.assertFalse(result['ok'])
        self.assertEqual(result['status'], 'interrupted')
        self.assertFalse(result['maaRunning'], '中断后必须清理同安装目录的冲突进程')

    def test_known_chain_error_is_not_downgraded_when_log_becomes_unreadable(self):
        result = self.run_case(r'''
$state = New-MaaLogState $maaDir
$state.Errors.Add('Fight')
Remove-Item -LiteralPath $logPath
[IO.File]::WriteAllText($signalFile, '')
$state.Timer = [pscustomobject]@{Elapsed=[pscustomobject]@{TotalSeconds=0; TotalMinutes=0}}
function Wait-Event { $state.Timer.Elapsed.TotalSeconds += 31 }
$status = Wait-MAADone 10 $maaDir ([pscustomobject]@{HasExited=$true}) $state
@{status=$status} | ConvertTo-Json
''')
        self.assertEqual(result['status'], 'chain-error')

    def test_cleanup_exception_does_not_discard_confirmed_completion(self):
        result = self.run_case(r'''
function Start-Process {
    [IO.File]::WriteAllText($signalFile, '')
    [pscustomobject]@{HasExited=$false; Id=333}
}
function Stop-Process { throw 'access denied' }
$ok = Run-MAA 'fake.exe' $maaDir 'test'
@{ok=$ok; warning=$script:LastMaaCleanupWarning} | ConvertTo-Json
''')
        self.assertTrue(result['ok'])
        self.assertIn('access denied', result['warning'])

    def test_unreadable_log_timeout_is_interrupted_not_stall(self):
        result = self.run_case(r'''
Remove-Item -LiteralPath $logPath
function Start-Process { [pscustomobject]@{Id=111; HasExited=$false} }
$ok = Run-MAA 'fake.exe' $maaDir 'test'
@{ok=$ok; status=$script:LastMaaStatus} | ConvertTo-Json
''')
        self.assertFalse(result['ok'])
        self.assertEqual(result['status'], 'interrupted')

    def test_completion_from_unrelated_reopen_is_not_success(self):
        result = self.run_case(r'''
function Start-Process {
    [IO.File]::WriteAllText($signalFile, '')
    [pscustomobject]@{Id=111; HasExited=$true; StartTime=(Get-Date).AddSeconds(-5)}
}
function Get-CimInstance {
    [pscustomobject]@{ProcessId=222; ParentProcessId=999; ExecutablePath=(Join-Path $maaDir 'MAA.exe')}
}
$ok = Run-MAA 'fake.exe' $maaDir 'test'
@{ok=$ok; status=$script:LastMaaStatus} | ConvertTo-Json
''')
        self.assertFalse(result['ok'])
        self.assertEqual(result['status'], 'interrupted')

    def test_monitor_exception_after_launch_does_not_allow_repeat(self):
        result = self.run_case(r'''
function Start-Process { [pscustomobject]@{Id=111; HasExited=$false} }
function Wait-MAADone { throw 'monitor unavailable' }
$ok = Run-MAA 'fake.exe' $maaDir 'test'
@{ok=$ok; status=$script:LastMaaStatus} | ConvertTo-Json
''')
        self.assertFalse(result['ok'])
        self.assertEqual(result['status'], 'interrupted')


class MaaRepeatGuardTest(unittest.TestCase):
    """原地打转判定：MAA 每秒仍在写日志，但同一个子任务的 exec_times 已失控。"""

    def run_case(self, body):
        with tempfile.TemporaryDirectory() as tmp:
            return run_ps(self, Path(tmp),
                          ["scripts/master.ps1", "scripts/master_maa.ps1"], SETUP + body)

    @staticmethod
    def _callback(task, times, action="ClickSelf"):
        return ('Assistant::append_callback | SubTaskStart {"class":"asst::ProcessTask","details":'
                '{"action":"%s","algorithm":"MatchTemplate","exec_times":%d,"max_times":2147483647,'
                '"result":{"rect":[660,50,50,47],"score":0.999943,"template":"QuickSwitch/Infrast.png"},'
                '"task":"%s"}}\n' % (action, times, task))

    def test_click_repeat_limit_marks_failure(self):
        result = self.run_case(r'''
$state = New-MaaLogState $maaDir
[IO.File]::WriteAllText($logPath, '%s')
function Wait-Event { }
$status = Wait-MAADone 300 $maaDir ([pscustomobject]@{HasExited=$false}) $state
@{status=$status; hit=$script:LastMaaRepeatHit} | ConvertTo-Json
''' % self._callback("Entry", 200))
        self.assertEqual(result["status"], "repeat")
        self.assertIn("Entry", result["hit"])

    def test_click_repeat_below_limit_does_not_fail(self):
        result = self.run_case(r'''
$state = New-MaaLogState $maaDir
[IO.File]::WriteAllText($logPath, '%s')
function Wait-Event { }
$status = Wait-MAADone 0 $maaDir ([pscustomobject]@{HasExited=$false}) $state
@{status=$status} | ConvertTo-Json
''' % self._callback("Entry", 199))
        self.assertEqual(result["status"], "stall")

    def test_loading_wait_has_wider_limit(self):
        result = self.run_case(r'''
$state = New-MaaLogState $maaDir
[IO.File]::WriteAllText($logPath, '%s')
function Wait-Event { }
$status = Wait-MAADone 0 $maaDir ([pscustomobject]@{HasExited=$false}) $state
@{status=$status} | ConvertTo-Json
''' % self._callback("LoadingIcon", 500, action="DoNothing"))
        self.assertEqual(result["status"], "stall")

    def test_loading_wait_beyond_wider_limit_still_fails(self):
        result = self.run_case(r'''
$state = New-MaaLogState $maaDir
[IO.File]::WriteAllText($logPath, '%s')
function Wait-Event { }
$status = Wait-MAADone 300 $maaDir ([pscustomobject]@{HasExited=$false}) $state
@{status=$status} | ConvertTo-Json
''' % self._callback("LoadingIcon", 700, action="DoNothing"))
        self.assertEqual(result["status"], "repeat")

    def test_do_nothing_polling_is_judged_as_wait_not_click(self):
        """PRTS1 是每 5 秒一次的 DoNothing 轮询（正常峰值 90 次），按点击类判定会误伤。"""
        result = self.run_case(r'''
$state = New-MaaLogState $maaDir
[IO.File]::WriteAllText($logPath, '%s')
function Wait-Event { }
$status = Wait-MAADone 0 $maaDir ([pscustomobject]@{HasExited=$false}) $state
@{status=$status} | ConvertTo-Json
''' % self._callback("PRTS1", 300, action="DoNothing"))
        self.assertEqual(result["status"], "stall")

    def test_click_action_beyond_limit_still_fails(self):
        result = self.run_case(r'''
$state = New-MaaLogState $maaDir
[IO.File]::WriteAllText($logPath, '%s')
function Wait-Event { }
$status = Wait-MAADone 300 $maaDir ([pscustomobject]@{HasExited=$false}) $state
@{status=$status; hit=$script:LastMaaRepeatHit} | ConvertTo-Json
''' % self._callback("Entry", 300, action="ClickSelf"))
        self.assertEqual(result["status"], "repeat")
        self.assertIn("Entry", result["hit"])

    def test_hard_limit_follows_enlarged_stall_timeout(self):
        """用户把 maa_min 调大后，固定 45 分钟的硬上限不能反过来切断正常任务。"""
        result = self.run_case(r'''
$maaHardLimitSec = 2700
$maaStallTimeoutSec = 3600
$script:captured = $null
function Start-Process { [pscustomobject]@{ Id=111; HasExited=$false } }
function Wait-MAADone {
    param($t, $maaDir, $maaProc, $State, $HardLimitSec)
    $script:captured = @{ stall = $t; hard = $HardLimitSec }
    return 'ok'
}
$null = Run-MAA 'fake.exe' $maaDir 'test'
$script:captured | ConvertTo-Json
''')
        self.assertEqual(result["stall"], 3600)
        self.assertEqual(result["hard"], 7200)

    def test_hard_limit_stops_endless_run(self):
        result = self.run_case(r'''
[IO.File]::WriteAllText($logPath, '')
$state = New-MaaLogState $maaDir
$state.Timer = [pscustomobject]@{Elapsed=[pscustomobject]@{TotalSeconds=3000}}
function Wait-Event { }
$status = Wait-MAADone 10000 $maaDir ([pscustomobject]@{HasExited=$false}) $state 2700
@{status=$status} | ConvertTo-Json
''')
        self.assertEqual(result["status"], "hard-timeout")

    def test_hard_limit_does_not_preempt_normal_completion(self):
        result = self.run_case(r'''
[IO.File]::WriteAllText($logPath, '')
$state = New-MaaLogState $maaDir
[IO.File]::WriteAllText($signalFile, '')
$state.Timer = [pscustomobject]@{Elapsed=[pscustomobject]@{TotalSeconds=3000; TotalMinutes=50}}
function Wait-Event { }
$status = Wait-MAADone 100 $maaDir ([pscustomobject]@{HasExited=$true}) $state 2700
@{status=$status} | ConvertTo-Json
''')
        self.assertEqual(result["status"], "ok")


class MaaRoundLimitTest(unittest.TestCase):
    """整轮总时长上限：到点不再启动新账号，正在跑的号按剩余预算截断。"""

    def run_case(self, sources, body):
        with tempfile.TemporaryDirectory() as tmp:
            return run_ps(self, Path(tmp), sources, body)

    def test_account_is_skipped_after_round_budget_exhausted(self):
        result = self.run_case(["scripts/master.ps1", "scripts/master_pipeline.ps1"], r'''
$total = 4
$totalSw = [pscustomobject]@{ Elapsed = [pscustomobject]@{ TotalSeconds = 100 } }
$r = Invoke-AccountRun ([pscustomobject]@{ label='A'; slot='s1'; server='official' }) 1 $false 60
@{ ok = $r.OK; reason = $r.Reason; retry = $r.RetryAllowed } | ConvertTo-Json
''')
        self.assertFalse(result["ok"])
        self.assertIn("总时长超限", result["reason"])
        self.assertTrue(result["retry"])

    def test_round_budget_shrinks_hard_limit_and_marks_reason(self):
        result = self.run_case(["scripts/master.ps1", "scripts/master_maa.ps1"], SETUP + r'''
$script:captured = $null
function Start-Process { [pscustomobject]@{ Id=111; HasExited=$false } }
function Wait-MAADone {
    param($t, $maaDir, $maaProc, $State, $HardLimitSec)
    $script:captured = @{ hard = $HardLimitSec }
    return 'hard-timeout'
}
$ok = Run-MAA 'fake.exe' $maaDir 'test' 1200
@{ ok = $ok; status = $script:LastMaaStatus; hard = $script:captured.hard } | ConvertTo-Json
''')
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "round-timeout")
        self.assertEqual(result["hard"], 1200)

    def test_round_budget_larger_than_hard_limit_keeps_single_account_reason(self):
        result = self.run_case(["scripts/master.ps1", "scripts/master_maa.ps1"], SETUP + r'''
$script:captured = $null
function Start-Process { [pscustomobject]@{ Id=111; HasExited=$false } }
function Wait-MAADone {
    param($t, $maaDir, $maaProc, $State, $HardLimitSec)
    $script:captured = @{ hard = $HardLimitSec }
    return 'hard-timeout'
}
$ok = Run-MAA 'fake.exe' $maaDir 'test' 5000
@{ ok = $ok; status = $script:LastMaaStatus; hard = $script:captured.hard } | ConvertTo-Json
''')
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "hard-timeout")
        self.assertEqual(result["hard"], 2700)


class MaaFailureRetryTest(unittest.TestCase):
    """失败状态必须可重试：卡死或被打断的号都按失败处理，重跑一遍。"""

    def run_case(self, body):
        with tempfile.TemporaryDirectory() as tmp:
            return run_ps(self, Path(tmp),
                          ["scripts/master.ps1", "scripts/master_pipeline.ps1"], body)

    def test_repeat_hard_timeout_and_interruption_are_retryable(self):
        result = self.run_case(r'''
$timer = [pscustomobject]@{ Elapsed = [pscustomobject]@{ TotalMinutes = 20 } }
$repeat = New-AccountResult 'A' $timer $false 'MAA 运行' 'MAA 原地打转（Entry×200），判定卡死'
$hard = New-AccountResult 'A' $timer $false 'MAA 运行' 'MAA 单账号运行超时，判定卡死'
$interrupted = New-AccountResult 'A' $timer $false 'MAA 运行' 'MAA 进程中断'
@{
    repeatRetry = $repeat.RetryAllowed; repeatStatus = $repeat.Status
    hardRetry = $hard.RetryAllowed
    interruptedRetry = $interrupted.RetryAllowed; interruptedStatus = $interrupted.Status
} | ConvertTo-Json
''')
        self.assertTrue(result["repeatRetry"])
        self.assertEqual(result["repeatStatus"], "failed")
        self.assertTrue(result["hardRetry"])
        self.assertTrue(result["interruptedRetry"], "被打断的号按失败重跑，不管是否重复")
        self.assertEqual(result["interruptedStatus"], "failed")


class StaleMaaCleanupTest(unittest.TestCase):
    def test_directory_prefix_does_not_match_sibling_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = run_ps(self, Path(tmp), ["scripts/master_lib.ps1"], r'''
$script:stopped = [Collections.Generic.List[int]]::new()
function Get-Process {
    param($Name, $ErrorAction)
    $items = @(
        [pscustomobject]@{ Id=1; Path='D:\MAA\MAA-v6\MAA.exe' },
        [pscustomobject]@{ Id=2; Path='D:\MAA\MAA-v6-backup\MAA.exe' }
    )
    foreach ($item in $items) { $item | Add-Member ScriptMethod WaitForExit { return $true } }
    return $items
}
function Stop-Process {
    param($InputObject, [switch]$Force, $ErrorAction)
    $script:stopped.Add($InputObject.Id)
}
Stop-StaleMaa 'D:\MAA\MAA-v6'
@{stopped=@($script:stopped)} | ConvertTo-Json
''')
        self.assertEqual(r["stopped"], [1])


if __name__ == "__main__":
    unittest.main()
