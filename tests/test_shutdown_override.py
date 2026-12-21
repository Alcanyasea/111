# -*- coding: utf-8 -*-
"""运行中改「关机」开关：本轮生效的一次性覆盖。

覆盖三层：
- master.ps1 的 Get-RunShutdownDecision：只认 pid/mode/time/run_start 全匹配本轮；
- gui/core/runner 的快照与覆盖文件读写（PID 校验、原子替换、幂等清理）；
- 班次卡片/收菜卡片的询问流程：仅下次 / 本轮 / 取消 三种选择各自落盘。
所有落盘路径都在临时目录，绝不碰真实 scripts 目录。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gui"))

import tests.test_support  # noqa: E402,F401  隔离 config 导入时的真实目录探测
from tests.ps_harness import PWSH, run_ps  # noqa: E402
from core import runner  # noqa: E402

STATE = {"pid": 4321, "mode": "farm", "time": "04:00", "batch": "4点",
         "shutdown": True, "manual": False, "started": "2026-11-29 04:00:00"}


@unittest.skipUnless(PWSH, "PowerShell 7 required")
class ShutdownDecisionPsTest(unittest.TestCase):
    """master.ps1 的收尾判定：四项对不上就退回启动快照。"""

    BODY = r'''
$path = Join-Path $root 'shutdown_override.json'
$out = [ordered]@{}
function Write-Override($patch) {
    $obj = @{mode='farm'; time='04:00'; run_start='2026-11-29 04:00:00'; shutdown=$false}
    foreach ($key in $patch.Keys) { $obj[$key] = $patch[$key] }
    $obj | ConvertTo-Json -Compress | Set-Content -LiteralPath $path -Encoding UTF8
}
function Invoke-Decide {
    Get-RunShutdownDecision -Path $path -Mode 'farm' -Time '04:00' -RunStart '2026-11-29 04:00:00' -Snapshot $true
}
Write-Override @{}
$out.match = Invoke-Decide
Write-Override @{shutdown=$true}
$out.enable = Get-RunShutdownDecision -Path $path -Mode 'farm' -Time '04:00' -RunStart '2026-11-29 04:00:00' -Snapshot $false
Write-Override @{}
$out.mode = Get-RunShutdownDecision -Path $path -Mode 'collect' -Time '04:00' -RunStart '2026-11-29 04:00:00' -Snapshot $true
$out.time = Get-RunShutdownDecision -Path $path -Mode 'farm' -Time '16:00' -RunStart '2026-11-29 04:00:00' -Snapshot $true
$out.start = Get-RunShutdownDecision -Path $path -Mode 'farm' -Time '04:00' -RunStart '2026-11-29 16:00:00' -Snapshot $true
Write-Override @{pid=999999}
$out.pid = Invoke-Decide
Write-Override @{pid=0}
$out.pid0 = Invoke-Decide
Write-Override @{shutdown='false'}
$out.text = Invoke-Decide
[IO.File]::WriteAllText($path, '{broken')
$out.broken = Invoke-Decide
Remove-Item -LiteralPath $path -Force
$out.missing = Invoke-Decide
[Console]::WriteLine((ConvertTo-Json -Compress -InputObject $out))
'''

    def test_override_only_applies_to_the_matching_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = run_ps(self, Path(tmp), ("scripts/master.ps1",), self.BODY)
        self.assertFalse(r["match"], "匹配本轮时应改用覆盖值")
        self.assertTrue(r["enable"], "覆盖也可以把本轮改成关机")
        self.assertTrue(r["mode"], "模式不同（收菜 vs 挂机）不能套用")
        self.assertTrue(r["time"], "别的时间点不能套用")
        self.assertTrue(r["start"], "别的启动时间（上一轮残留）不能套用")
        self.assertTrue(r["pid"], "pid 对不上（别的进程）不能套用")
        self.assertFalse(r["pid0"], "pid 缺省时按模式+时间点+启动时间定位（测试/排查用）")
        self.assertTrue(r["text"], "字符串 \"false\" 不能当成布尔 false")
        self.assertTrue(r["broken"], "损坏的 JSON 退回启动快照")
        self.assertTrue(r["missing"], "没有覆盖文件时沿用启动快照")


class RunnerOverrideFileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state_path = self.root / "run_state.json"
        self.override_path = self.root / "shutdown_override.json"
        for p in (patch.object(runner, "RUN_STATE_FILE", self.state_path),
                  patch.object(runner, "SHUTDOWN_OVERRIDE_FILE", self.override_path)):
            p.start()
            self.addCleanup(p.stop)

    def test_run_state_needs_a_live_master_and_matching_lock(self):
        self.state_path.write_text(json.dumps(STATE), encoding="utf-8")
        with patch.object(runner, "_pid_is_master", return_value=False), \
                patch.object(runner, "lock_details", return_value=(None, None)):
            self.assertIsNone(runner.run_state(), "master 已结束 / PID 被复用：快照无效")
        with patch.object(runner, "_pid_is_master", return_value=True), \
                patch.object(runner, "lock_details", return_value=(None, None)):
            self.assertEqual(runner.run_state()["time"], "04:00")
        with patch.object(runner, "_pid_is_master", return_value=True), \
                patch.object(runner, "lock_details", return_value=(999, None)):
            self.assertIsNone(runner.run_state(), "锁属于另一轮时快照过期")

    def test_run_state_tolerates_missing_or_broken_file(self):
        with patch.object(runner, "_pid_is_master", return_value=True), \
                patch.object(runner, "lock_details", return_value=(None, None)):
            self.assertIsNone(runner.run_state())
            self.state_path.write_text("{broken", encoding="utf-8")
            self.assertIsNone(runner.run_state())

    def test_override_roundtrip_keeps_all_matching_keys(self):
        payload = runner.set_shutdown_override(STATE, False)
        data = json.loads(self.override_path.read_text(encoding="utf-8"))
        self.assertEqual(data, payload)
        self.assertEqual(data["pid"], 4321)
        self.assertEqual(data["mode"], "farm")
        self.assertEqual(data["time"], "04:00")
        self.assertEqual(data["run_start"], STATE["started"])
        self.assertFalse(data["shutdown"])
        self.assertFalse(self.override_path.with_suffix(".json.tmp").exists(),
                         "原子替换后不留临时文件")
        runner.clear_shutdown_override()
        self.assertFalse(self.override_path.exists())
        runner.clear_shutdown_override()   # 幂等：没有文件也不报错
        self.assertEqual(runner.shutdown_override(), None)


class ScheduleCardRunEffectTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        import pages.dashboard as dashboard
        self.dashboard = dashboard
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = {"schedule": {"times": [
            {"time": "04:00", "enabled": True, "shutdown": True},
            {"time": "16:00", "enabled": True, "shutdown": False}],
            "collect_times": [{"time": "12:00", "enabled": True, "shutdown": True}]}}
        self.state = dict(STATE)
        self.override = None
        self.dialogs = []
        self.answer = dashboard._RunShutdownDialog.USE_NEXT

        def fake_choice(dialog):          # 普通函数才会被绑定成实例方法
            self.dialogs.append(dialog)
            return self.answer

        for p in (
            patch.object(dashboard.runner, "run_state", side_effect=lambda: self.state),
            patch.object(dashboard.runner, "is_running", return_value=True),
            patch.object(dashboard.runner, "shutdown_override",
                         side_effect=lambda: self.override),
            patch.object(dashboard.appconfig, "save"),
            patch.object(dashboard.InfoBar, "success"),
            patch.object(dashboard.InfoBar, "warning"),
            patch.object(dashboard._RunShutdownDialog, "exec_choice", fake_choice),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _card(self, collect=False):
        cls = (self.dashboard.CollectScheduleCard if collect
               else self.dashboard.ScheduleCard)
        card = cls(self.cfg)
        self.addCleanup(card.deleteLater)
        return card

    def _entry(self, card, index=0):
        return card._entries()[index]

    def test_only_next_saves_config_without_touching_this_run(self):
        card = self._card()
        entry = self._entry(card)
        self.answer = self.dashboard._RunShutdownDialog.USE_NEXT
        with patch.object(self.dashboard.runner, "set_shutdown_override") as set_ov, \
                patch.object(self.dashboard.runner, "clear_shutdown_override") as clear_ov:
            card._on_shutdown(entry, False)
        self.assertEqual(len(self.dialogs), 1)
        self.assertFalse(entry["shutdown"])
        set_ov.assert_not_called()
        clear_ov.assert_called_once_with()

    def test_current_run_choice_writes_one_shot_override(self):
        card = self._card()
        entry = self._entry(card)
        self.answer = self.dashboard._RunShutdownDialog.USE_CURRENT
        with patch.object(self.dashboard.runner, "set_shutdown_override") as set_ov:
            card._on_shutdown(entry, False)
        set_ov.assert_called_once_with(self.state, False)
        self.assertFalse(entry["shutdown"])

    def test_cancel_keeps_switch_and_config(self):
        card = self._card()
        entry = self._entry(card)
        before = dict(entry)
        self.answer = self.dashboard._RunShutdownDialog.CANCEL
        with patch.object(self.dashboard.appconfig, "save") as save:
            card._on_shutdown(entry, False)
        self.assertEqual(entry, before)
        save.assert_not_called()

    def test_other_time_point_and_manual_run_skip_the_question(self):
        card = self._card()
        entry = self._entry(card, 1)          # 16:00，不是本轮 04:00
        self.answer = self.dashboard._RunShutdownDialog.CANCEL
        card._on_shutdown(entry, True)
        self.assertEqual(len(self.dialogs), 0)
        self.assertTrue(entry["shutdown"])

        self.state = dict(STATE, manual=True)   # 手动运行永不关机，无需询问
        card._on_shutdown(self._entry(card), False)
        self.assertEqual(len(self.dialogs), 0)

    def test_collect_card_ignores_daily_run_state(self):
        card = self._card(collect=True)
        entry = self._entry(card)
        self.answer = self.dashboard._RunShutdownDialog.CANCEL
        card._on_shutdown(entry, False)       # 本轮是挂机（farm）：不该问收菜
        self.assertEqual(len(self.dialogs), 0)

        self.state = dict(STATE, mode="collect", time="12:00")
        card._on_shutdown(self._entry(card), False)
        self.assertEqual(len(self.dialogs), 1)

    def test_shutdown_tip_shows_active_override(self):
        card = self._card()
        card._run_state = self.state
        card._run_override = {"mode": "farm", "time": "04:00",
                              "run_start": self.state["started"], "shutdown": False}
        self.assertIn("本轮：不关机", card._shutdown_tip(self._entry(card)))
        self.assertNotIn("本轮：", card._shutdown_tip(self._entry(card, 1)))


if __name__ == "__main__":
    unittest.main()
