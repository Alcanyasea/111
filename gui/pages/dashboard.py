# -*- coding: utf-8 -*-
"""账号运行状态、班次计划和 MAA 连接状态组件。"""
import re
from datetime import datetime, timedelta
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (QFrame, QGridLayout, QHBoxLayout,
                               QLabel, QVBoxLayout, QWidget)

from qfluentwidgets import (BodyLabel, CheckBox, InfoBar, InfoBarPosition,
                            LineEdit, PrimaryPushButton, PushButton,
                            ScrollArea, SwitchButton)

import config as appconfig
import theme
from core import (adb, export_runner, logparse, maa_update, poller, runner,
                  scheduler, token_check)
from pages.export_dialog import ExportDialog
from sheets import SheetDialog
from widgets import (Card, IconBadge, Pill, BusyStrip, apply_mono_font,
                     big_number, hline, inset_row, kv_row,
                     label as _styled_label,
                     set_switch_checked_gray, style_button,
                     style_primary_button, style_scroll_area)

LEGACY_LOG_NAMES = {"official1": "Official 1", "official2": "Official 2",
                    "bilibili": "Bilibili"}


def account_specs(cfg):
    """从 cfg 账号数组生成仪表盘卡片规格（顺序 = 运行顺序）。"""
    specs = []
    for i, a in enumerate(cfg.get("accounts", [])):
        server = a.get("server", "official")
        label = a.get("label") or ("账号 %d" % (i + 1))
        legacy = LEGACY_LOG_NAMES.get(a.get("id", ""))
        specs.append({
            "key": a.get("id") or label,
            "name": label,
            "slot": a.get("slot") or "",
            "log_names": {label, legacy} if legacy else {label},
            "meta": ("B服 · Bilibili 客户端" if server == "bilibili"
                     else "官服 · 槽位切号"),
            "char": str(i + 1),
        })
    return specs

TIME_RE = re.compile(r"^([01][0-9]|2[0-3]):([0-5][0-9])$")


def fmt_ts(ts):
    """时间戳 → 「今天 04:02」/「08-25 16:00」。"""
    try:
        dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ts
    if dt.date() == datetime.now().date():
        return "今天 " + dt.strftime("%H:%M")
    return dt.strftime("%m-%d %H:%M")


def _label(text, size=None, weight="400", color=None):
    """主题色文本标签（默认 FS_CAPTION / TEXT）。"""
    return _styled_label(text, size, weight, color)


def _set_big_num(big_widget, num):
    """更新 big_number 组件的数字（数字 label 是第一个子控件）。"""
    big_widget.findChild(QLabel).setText(str(num))


def kv_pair(key_text, value_text="—"):
    """带引用的键值行（widgets.kv_row 的 refs 版）：返回 (row, key_label, value_label)。

    注意不要把 QLabel 传给 widgets.kv_row 的 key_text：qfluentwidgets 会把
    非 str 参数当 parent 重载，键名会凭空消失。
    """
    return kv_row(key_text, value_text, refs=True)


class AccountCard(Card):
    """单个账号状态卡片。token 失效时整卡红描边 + 红徽章提醒，恢复后自动还原。"""

    def __init__(self, acc):
        super().__init__()
        self.acc = acc
        self._token = None      # token_check 状态 dict（无状态文件时为 None）
        self._alert = False     # token 失效红描边开关
        head = QHBoxLayout()
        head.setSpacing(10)
        head.addWidget(IconBadge(acc["char"]))
        name_box = QVBoxLayout()
        name_box.setSpacing(1)
        name_box.addWidget(_label(acc["name"], size=theme.FS_SUBTITLE, weight="600"))
        name_box.addWidget(_label(acc["meta"], size=theme.FS_CAPTION, color="TEXT_2"))
        head.addLayout(name_box)
        head.addStretch(1)
        self.pill = Pill()
        head.addWidget(self.pill, 0, Qt.AlignmentFlag.AlignTop)
        self.vbox.addLayout(head)
        self.vbox.addSpacing(12)
        self.vbox.addWidget(hline())
        self.vbox.addSpacing(10)

        # kv1：今日耗时（大数字）或当前进度（文本）；kv2：最近运行/已用时间
        row1, self.kv1_key, self.kv1_val = kv_pair("今日耗时")
        self.vbox.addWidget(row1)
        self.vbox.addSpacing(6)
        row2, self.kv2_key, self.kv2_val = kv_pair("最近运行")
        self.vbox.addWidget(row2)
        # 运行中光带：该账号正在跑时亮起（refresh 里控制启停）
        self.busy = BusyStrip()
        self.vbox.addWidget(self.busy)

    def _set_kv1_big(self, num):
        self.kv1_val.setText(
            '<b style="font-family:%s;font-size:%spx;color:%s">%s</b>'
            ' <span style="font-size:%spx;color:%s">分钟</span>'
            % (theme.FONT_MONO, theme.FS_STAT_SM, theme.TEXT, num,
               theme.FS_CAPTION, theme.TEXT_2)
        )

    def set_token_status(self, st):
        """账号运行状态页每个刷新周期把槽位 token 状态塞进来（只存，UI 在 refresh 里刷）。"""
        self._token = st

    def _set_alert(self, on):
        if on != self._alert:
            self._alert = on
            self.update()   # 触发 paintEvent 重画描边

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self._alert:
            return
        # token 失效：卡片红描边盖过发丝轮廓，一眼看出哪个号要重新捕获
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor(theme.ALERT), 2))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(self.rect().adjusted(1, 1, -2, -2),
                          theme.RADIUS_CARD, theme.RADIUS_CARD)

    def refresh(self, run, stage, enabled):
        """run/stage: logparse.snapshot() 的两个字段（stage 仅在运行时非空）。"""
        if not enabled:
            self._set_alert(False)
            self.busy.stop()
            self.pill.set_state("wait", "已禁用")
            self.kv1_key.setText("今日耗时")
            self.kv1_val.setText("—")
            self.kv2_key.setText("最近运行")
            self.kv2_val.setText("—")
            return

        if stage is not None and stage["account"] in self.acc["log_names"]:
            # 正在跑这个号
            self.pill.set_state("run", "运行中")
            self.busy.start()
            self.kv1_key.setText("当前进度")
            self.kv1_val.setText(stage["stage"])
            self.kv2_key.setText("已用时间")
            elapsed = stage.get("elapsed_min")
            self.kv2_val.setText("%s 分钟" % elapsed if elapsed is not None else "—")
            return
        self.busy.stop()

        if stage is not None:
            # 别的号在跑：等待中
            self.pill.set_state("wait", "等待中")

        # token 失效（官方接口已探明）：整卡转标红提醒态，覆盖常规运行展示。
        # 正在跑的号不覆盖（上方阶段分支已 return；login_check 会快速失败并写回状态）
        st = self._token
        if st and st.get("status") == "expired":
            self._set_alert(True)
            checked = str(st.get("checked_at") or "")
            self.pill.set_state("alert", "Token 已失效")
            self.pill.setToolTip("官方接口检查于 %s：%s" % (checked, st.get("detail") or ""))
            self.kv1_key.setText("上次自检")
            self.kv1_val.setText(fmt_ts(checked) if checked else "—")
            self.kv2_key.setText("Token 状态")
            self.kv2_val.setText('<span style="color:%s">已失效 · 请重新捕获</span>' % theme.ALERT)
            self.kv2_val.setToolTip(str(st.get("detail") or ""))
            return
        self._set_alert(False)

        # 展示最近一次已完成的运行结果
        # 优先按 id（key）匹配；日志 SUMMARY 只有账号名，id 匹配不上再按名兜底
        results = (run or {}).get("accounts", [])
        result = next((a for a in results
                       if self.acc["key"] and a["key"] == self.acc["key"]), None)
        if result is None:
            result = next((a for a in results
                           if a["name"] == self.acc["name"]), None)
        self.kv1_key.setText("今日耗时")
        self.kv2_key.setText("最近运行")
        if result is None:
            self.pill.set_state("wait", "未运行")
            self.kv1_val.setText("—")
            self.kv2_val.setText("暂无记录")
            return
        if result.get("skipped"):
            self.pill.set_state("wait", "已跳过")
            self.kv1_val.setText("—")
            self.kv2_val.setText("已禁用")
            return
        today = (run["start"] or "").startswith(datetime.now().strftime("%Y-%m-%d"))
        special = {'warning': '已完成 · 收尾异常', 'unknown': '结果待确认'}.get(result.get('status'))
        if special:
            self.pill.set_state('wait', special)
        elif result["ok"]:
            self.pill.set_state("ok", "今日已完成" if today else "上次完成")
        else:
            self.pill.set_state("fail", "失败")
        if today:
            self._set_kv1_big(str(result["dur"]))
        else:
            self.kv1_val.setText("—")
        self.kv2_val.setText(fmt_ts(run["start"]) + (" · 待关注" if special else (" ✓" if result["ok"] else " ✗")))


class _RunShutdownDialog(SheetDialog):
    """运行中改「关机」开关：选择改动是否作用于本轮。

    默认「仅下次生效」与旧行为一致（本轮按启动时的快照收尾）；「本轮也生效」
    写一次性覆盖文件，master.ps1 收尾时读取。取消 = 什么都不改（开关拨回原位置），
    遮罩点击/窗口失焦同样按取消处理，绝不静默改动本轮行为。
    """

    USE_NEXT = "next"
    USE_CURRENT = "current"
    CANCEL = "cancel"

    def __init__(self, parent, batch_label, enabling):
        super().__init__(
            parent, title="本轮正在运行",
            subtitle="%s 已开始运行：关机开关的改动默认只影响下一次运行" % batch_label,
            size=(540, 300))
        self.choice = self.CANCEL
        if enabling:
            message = ("本轮启动时这个时间点的关机是关闭的，结束后不会关机。\n\n"
                       "要让本轮结束后也关机，选「本轮关机」；只想改下一次，"
                       "选「仅下次生效」。")
            current_text = "本轮关机"
        else:
            message = ("本轮启动时这个时间点的关机是开启的，结束后会关机。\n\n"
                       "要让本轮结束后也不关机，选「本轮不关机」；只想改下一次，"
                       "选「仅下次生效」。")
            current_text = "本轮不关机"
        body = _label(message, size=theme.FS_BODY, color="TEXT_2")
        body.setWordWrap(True)
        self.body.addWidget(body)
        self.body.addStretch(1)
        bar = QHBoxLayout()
        bar.setSpacing(10)
        bar.addStretch(1)
        cancel_btn = style_button(PushButton("取消"))
        next_btn = style_button(PushButton("仅下次生效"))
        current_btn = style_primary_button(PrimaryPushButton(current_text))
        for btn in (cancel_btn, next_btn, current_btn):
            bar.addWidget(btn)
        self.body.addLayout(bar)
        cancel_btn.clicked.connect(self._cancel)
        next_btn.clicked.connect(lambda: self._choose(self.USE_NEXT))
        current_btn.clicked.connect(lambda: self._choose(self.USE_CURRENT))

    def _cancel(self):
        self.choice = self.CANCEL
        self.reject()

    def _choose(self, choice):
        self.choice = choice
        self.accept()

    def exec_choice(self):
        """模态询问，返回 USE_CURRENT / USE_NEXT / CANCEL。"""
        self.exec()
        self.deleteLater()
        return self.choice


class _ScheduleCardBase(Card):
    """排班卡片基类：时间行的增删改 + 计划任务同步，挂机班次与收菜计划共用。

    两张卡片此前是复制出来的（215 行逐字相同），改一处漏一处。子类只声明
    下面的类属性（命名、列宽、文案、worker 参数），需要时再覆写两个行构建
    钩子：_add_leading_cells / _make_trailing_cell。
    """

    TIMES_KEY = "times"          # 存在 config.schedule 的哪个列表
    CARD_TITLE = "班次计划"
    COLUMNS = (("时间", 68), ("启用", 72), ("关机", 72), ("操作", 50))
    ADD_TIP = ""
    HINT = ""
    EDIT_TIP = "时间，HH:MM"
    ENABLE_TIP = ""
    SHUTDOWN_TIP = ""
    DELETE_TIP = "删除该时间点。"
    ENABLE_TITLE = "已{verb} {label} 班次"
    ENABLE_HINT = "配置已保存，正在同步计划任务"
    SHUTDOWN_TITLE = "已{verb} {label} 班次关机"
    SHUTDOWN_HINT = "只影响该班次结束后的收尾，已保存，无需同步计划任务"
    APPLY_OK_TITLE = "已更新计划任务"
    APPLY_TRIGGER = "班次触发"
    APPLY_EMPTY = "全部班次已停用，计划任务已禁用"
    APPLY_FAIL_TITLE = "配置已保存，但计划任务未更新"
    COLLECT = False              # 同步哪个计划任务（传给 worker）
    BATCH_LABEL = True           # 提示条用「16点」还是原始 HH:MM
    RUN_MODE = "farm"            # 与 master.ps1 的 $runMode 对应（挂机 farm / 收菜 collect）

    def __init__(self, cfg):
        super().__init__(self.CARD_TITLE)
        self.cfg = cfg
        self.scheduler_info = None
        self._row_widgets = []
        self._edits = {}
        self._run_state = None      # 本轮运行快照（刷新时统一读一次，避免每行查进程）
        self._run_override = None   # 本轮关机覆盖（同上）
        self._apply_worker = None   # 计划任务同步的后台线程（改完行立即生效）
        self._apply_pending = False  # 同步期间又改过配置：结束后再同步一次

        # 列标题：与下方每行控件同宽对齐；边距与行内边距一致（左右 10）、
        # 间距与行 spacing 一致（8），两列才严格对齐
        head = QHBoxLayout()
        head.setContentsMargins(10, 0, 10, 0)
        head.setSpacing(8)
        for text, w in self.COLUMNS:
            hlab = _label(text, size=theme.FS_CAPTION, color="TEXT_3")
            hlab.setFixedWidth(w)
            head.addWidget(hlab)
        head.addStretch(1)
        self.vbox.addLayout(head)
        self.vbox.addSpacing(6)

        self.rows_host = QWidget()
        self.rows_layout = QVBoxLayout(self.rows_host)
        self.rows_layout.setContentsMargins(0, 0, 0, 0)
        self.rows_layout.setSpacing(8)
        self.vbox.addWidget(self.rows_host)
        self.vbox.addSpacing(10)

        self.next_val = _label("—")
        self.next_val.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.vbox.addWidget(kv_row("下次运行", self.next_val))
        self.vbox.addSpacing(4)
        self.task_val = _label("—")
        self.task_val.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.vbox.addWidget(kv_row("计划任务", self.task_val))
        self.vbox.addSpacing(8)

        bar = QHBoxLayout()
        bar.setSpacing(10)
        self.add_btn = style_button(PushButton("添加时间"))
        self.add_btn.setToolTip(self.ADD_TIP)
        self.add_btn.clicked.connect(self._on_add)
        bar.addWidget(self.add_btn)
        bar.addStretch(1)
        self.vbox.addLayout(bar)
        hint = _label(self.HINT, size=theme.FS_CAPTION, color="TEXT_3")
        hint.setWordWrap(True)   # 双栏下卡片变窄，提示换行不裁字
        self.vbox.addSpacing(2)
        self.vbox.addWidget(hint)

        self.refresh_from_cfg()

    # ---------- 行构建 ----------

    def _entries(self):
        """config.schedule.<TIMES_KEY> 列表（不存在则创建）。"""
        sched = self.cfg.setdefault("schedule", {})
        times = sched.get(self.TIMES_KEY)
        if not isinstance(times, list):
            times = []
            sched[self.TIMES_KEY] = times
        return times

    def _clear_rows(self):
        for w in self._row_widgets:
            self.rows_layout.removeWidget(w)
            w.deleteLater()
        self._row_widgets = []
        self._edits = {}

    def _add_leading_cells(self, row, entry):
        """行首附加单元格（默认无）。"""

    def _make_trailing_cell(self, entry):
        """「删除」之前的附加单元格；返回 None 表示不加。"""
        return None

    def _make_row(self, entry):
        row_widget = inset_row()   # iOS 设置列表式内嵌行：深半档底色 + 6px 圆角
        row = QHBoxLayout(row_widget)
        row.setContentsMargins(10, 7, 10, 7)
        row.setSpacing(8)

        self._add_leading_cells(row, entry)
        edit = LineEdit()
        edit.setFixedWidth(68)
        edit.setClearButtonEnabled(False)
        apply_mono_font(edit)   # 时间列用等宽字体，数字按位对齐
        edit.setText(entry["time"])
        edit.setToolTip(self.EDIT_TIP)
        sw = set_switch_checked_gray(SwitchButton(), "启用")
        sw.setFixedWidth(72)
        sw.setChecked(bool(entry.get("enabled", True)))
        sw.setToolTip(self.ENABLE_TIP)
        shutdown_sw = set_switch_checked_gray(SwitchButton(), "关机")
        shutdown_sw.setFixedWidth(72)
        shutdown_sw.setChecked(bool(entry.get("shutdown", False)))
        shutdown_sw.setToolTip(self._shutdown_tip(entry))
        extra = self._make_trailing_cell(entry)
        del_btn = style_button(PushButton("删除"), "danger", small=True)
        del_btn.setFixedWidth(50)
        del_btn.setToolTip(self.DELETE_TIP)

        row.addWidget(edit)
        row.addWidget(sw)
        row.addWidget(shutdown_sw)
        if extra is not None:
            row.addWidget(extra)
        row.addWidget(del_btn)
        row.addStretch(1)
        self.rows_layout.addWidget(row_widget)
        self._row_widgets.append(row_widget)
        self._edits[id(entry)] = edit

        edit.editingFinished.connect(lambda e=entry, ed=edit: self._on_time(e, ed))
        sw.checkedChanged.connect(lambda c, e=entry: self._on_enabled(e, c))
        shutdown_sw.checkedChanged.connect(lambda c, e=entry: self._on_shutdown(e, c))
        del_btn.clicked.connect(lambda _=False, e=entry: self._on_delete(e))
        return edit

    def refresh_from_cfg(self):
        """从 cfg 重建时间行（不改动文件）。"""
        # 本轮快照/覆盖统一读一次：每行 tooltip 要用，逐行查进程没必要
        self._run_state = runner.run_state()
        self._run_override = runner.shutdown_override() if self._run_state else None
        self._clear_rows()
        for entry in self._entries():
            self._make_row(entry)

    # ---------- 交互 ----------

    def _sort_entries(self):
        self._entries().sort(key=lambda e: e.get("time", ""))

    def _entry_label(self, entry):
        """提示条里的时间标识：挂机班次用「16点」，收菜保留 HH:MM。"""
        return appconfig.batch_name(entry["time"]) if self.BATCH_LABEL else entry["time"]

    def _start_apply_worker(self):
        self.add_btn.setEnabled(False)
        self._apply_worker = poller.SchedulerApplyWorker(
            self.cfg, self, collect=self.COLLECT)
        self._apply_worker.done.connect(self._on_apply_done)
        self._apply_worker.start()

    def _apply(self):
        appconfig.save(self.cfg)
        # 计划任务同步（Register/Set-ScheduledTask）会卡 1~40 秒，必须后台跑：
        # 配置已保存，界面行不变，任务更新完成后回填提示与「下次运行」
        if self._apply_worker is not None and self._apply_worker.isRunning():
            # 上一次同步用的是提交时的配置快照；这次改动记 pending，
            # 等它结束后按最新配置再同步一次，不能直接丢掉
            self._apply_pending = True
            return
        self._start_apply_worker()

    def _on_apply_done(self, ok, msg, info):
        if self._apply_pending:
            self._apply_pending = False
            # done 在 run() 末尾发出，此时旧 worker 的工作已结束（线程可能
            # 尚未完全退出），直接起新 worker，不要再走 isRunning 判断
            self._start_apply_worker()
            return
        self.add_btn.setEnabled(True)
        if info is not None:
            self.refresh_scheduler(info)
        if ok:
            times = (info or {}).get("times") or []
            tip = ("%s：%s" % (self.APPLY_TRIGGER, "、".join(times))) if times \
                else self.APPLY_EMPTY
            InfoBar.success(self.APPLY_OK_TITLE, tip, parent=self.window(),
                            position=InfoBarPosition.TOP_RIGHT, duration=2500)
        else:
            InfoBar.warning(self.APPLY_FAIL_TITLE, msg, parent=self.window(),
                            position=InfoBarPosition.TOP_RIGHT, duration=6000)

    def refresh_scheduler(self, info):
        self.scheduler_info = info
        self.next_val.setText(scheduler.next_run_text(info))
        if not info.get("exists"):
            self.task_val.setText("未创建")
        elif not info.get("enabled"):
            self.task_val.setText("已禁用")
        else:
            self.task_val.setText("1 个任务 · %d 个触发 ✓" % len(info.get("times", [])))

    def _prepare_trigger_change(self):
        """子类可在修改触发时间前清理依赖旧班次的状态。"""
        return True

    def _on_time(self, entry, edit):
        text = edit.text().strip()
        if not TIME_RE.match(text):
            InfoBar.warning("时间格式应为 HH:MM",
                            "已还原为 %s" % entry["time"],
                            parent=self.window(), position=InfoBarPosition.TOP_RIGHT,
                            duration=3000)
            edit.blockSignals(True)
            edit.setText(entry["time"])
            edit.blockSignals(False)
            return
        if text == entry["time"]:
            return
        if any(e is not entry and e.get("time") == text for e in self._entries()):
            InfoBar.warning("时间重复", "已还原为 %s" % entry["time"],
                            parent=self.window(), position=InfoBarPosition.TOP_RIGHT,
                            duration=3000)
            edit.blockSignals(True)
            edit.setText(entry["time"])
            edit.blockSignals(False)
            return
        if not self._prepare_trigger_change():
            self.refresh_from_cfg()
            return
        entry["time"] = text
        self._sort_entries()
        self._apply()
        self.refresh_from_cfg()

    def _on_enabled(self, entry, checked):
        if not self._prepare_trigger_change():
            self.refresh_from_cfg()
            return
        entry["enabled"] = bool(checked)
        # 开关只有深灰/浅灰一档色差，必须显式提示切换结果，否则用户无法确认生效
        InfoBar.success(
            self.ENABLE_TITLE.format(
                verb="启用" if checked else "停用", label=self._entry_label(entry)),
            self.ENABLE_HINT, parent=self.window(),
            position=InfoBarPosition.TOP_RIGHT, duration=2500)
        self._apply()  # 触发列表变化，需同步计划任务
        self.refresh_from_cfg()

    def _on_shutdown(self, entry, checked):
        """某时间点「关机」开关：立即保存（关机不入任务触发，无需同步计划任务）。

        本轮正在跑、且改的就是本轮对应的时间点时，先问一句「是否对本轮生效」：
        默认只影响下次运行；选本轮则写一次性覆盖，master 收尾时读取。取消 =
        这次改动作废，开关拨回原位置。
        """
        if not self._ask_run_effect(entry, checked):
            self.refresh_from_cfg()   # 放弃改动：按配置重建行，开关回到原位置
            return
        entry["shutdown"] = bool(checked)
        appconfig.save(self.cfg)
        InfoBar.success(
            self.SHUTDOWN_TITLE.format(
                verb="开启" if checked else "关闭", label=self._entry_label(entry)),
            self.SHUTDOWN_HINT,
            parent=self.window(), position=InfoBarPosition.TOP_RIGHT,
            duration=2500)
        self.refresh_from_cfg()

    def _current_run_entry(self, entry):
        """entry 是不是「本轮正在跑的那个时间点」：是则返回运行快照，否则 None。

        手动运行（立即运行 / 单号 / 切号 / 手动收菜）带 -NoShutdown，永不关机，
        不提供本轮选项；模式不同（挂机 vs 收菜）也各管各的开关。
        """
        state = runner.run_state()
        if (not state or state.get("manual")
                or str(state.get("mode") or "") != self.RUN_MODE
                or str(state.get("time") or "").strip() != str(entry.get("time") or "").strip()):
            return None
        return state

    def _shutdown_tip(self, entry):
        """关机开关提示：本轮被运行中修改过时补一行，避免设置被遗忘。"""
        tip = self.SHUTDOWN_TIP
        state, override = self._run_state, self._run_override
        if not state or not override:
            return tip
        if (str(override.get("mode") or "") != self.RUN_MODE
                or str(override.get("time") or "").strip() != str(entry.get("time") or "").strip()
                or str(override.get("run_start") or "") != str(state.get("started") or "")):
            return tip
        return tip + "\n本轮：%s（运行中修改，收尾时生效）" % (
            "关机" if override.get("shutdown") else "不关机")

    def _ask_run_effect(self, entry, checked):
        """运行中改本轮开关：问是否让改动对本轮生效。

        返回 True 表示继续按新值保存；False 表示放弃这次改动（开关拨回原位置）。
        """
        state = self._current_run_entry(entry)
        if state is None:
            return True
        dialog = _RunShutdownDialog(self.window(), self._entry_label(entry), checked)
        choice = dialog.exec_choice()
        if choice == _RunShutdownDialog.CANCEL:
            return False
        if choice == _RunShutdownDialog.USE_NEXT:
            try:
                runner.clear_shutdown_override()
            except OSError as exc:
                InfoBar.warning("未能还原本轮设置", str(exc), parent=self.window(),
                                position=InfoBarPosition.TOP_RIGHT, duration=6000)
            return True
        try:
            if runner.run_state() is None:
                raise OSError("本轮已进入收尾")
            runner.set_shutdown_override(state, checked)
        except (OSError, TypeError, ValueError) as exc:
            # 覆盖没写成功就只剩「下次生效」，必须说清楚，不能让用户以为本轮已改
            InfoBar.warning("本次修改只对下次运行生效", "本轮来不及应用：%s" % exc,
                            parent=self.window(), position=InfoBarPosition.TOP_RIGHT,
                            duration=6000)
            return True
        InfoBar.success(
            "本轮结束%s关机" % ("会" if checked else "不"),
            "收尾时按这个设置执行；60 秒倒计时开始后再改就来不及了，只能用 shutdown /a 取消",
            parent=self.window(), position=InfoBarPosition.TOP_RIGHT, duration=6000)
        return True

    def _on_delete(self, entry):
        if not self._prepare_trigger_change():
            return
        times = self._entries()
        if entry in times:
            times.remove(entry)
        self._apply()
        self.refresh_from_cfg()

    def _on_add(self):
        if not self._prepare_trigger_change():
            return
        times = self._entries()
        used = {e.get("time") for e in times}
        default = None
        for mins in range(8 * 60, 8 * 60 + 24 * 60, 30):
            hh, mm = divmod(mins % 1440, 60)
            cand = "%02d:%02d" % (hh, mm)
            if cand not in used:
                default = cand
                break
        if default is None:
            default = "08:00"
        entry = {"time": default, "enabled": True, "shutdown": False}
        times.append(entry)
        self._sort_entries()
        self._apply()
        self.refresh_from_cfg()
        new_edit = self._edits.get(id(entry))
        if new_edit is not None:
            new_edit.setFocus()
            new_edit.selectAll()


class ScheduleCard(_ScheduleCardBase):
    """班次计划：启动时间列表（可增删改），每项可启用/关机，修改即保存并更新计划任务。"""

    def __init__(self, cfg):
        super().__init__(cfg)
        self._skip_info = {}
        self._skip_syncing = False
        bar = QHBoxLayout()
        self.skip_btn = style_button(PushButton("跳过一次运行"))
        self.skip_btn.setToolTip(
            "跳过下一班全部账号及关机，之后自动恢复；关闭控制台仍有效。\n"
            "手动立即运行和独立收菜计划不受影响；再次点击可取消。")
        self.skip_btn.clicked.connect(self._on_skip_once)
        bar.addWidget(self.skip_btn)
        self.skip_val = _label("等待计划任务状态", size=theme.FS_CAPTION, color="TEXT_2")
        self.skip_val.setWordWrap(True)
        bar.addWidget(self.skip_val, 1)
        self.vbox.addSpacing(8)
        self.vbox.addLayout(bar)
        self.refresh_scheduler({})

    def _prepare_trigger_change(self):
        # 班次边界变化后不能沿用旧的跳过窗口，否则可能连下一班也跳过。
        try:
            if scheduler.pending_skip():
                scheduler.cancel_skip()
                InfoBar.success("已取消原跳过设置", "班次计划即将变更，请按新计划重新设置跳过",
                                parent=self.window(), position=InfoBarPosition.TOP_RIGHT,
                                duration=4000)
        except OSError as exc:
            InfoBar.warning("班次计划未修改", "无法取消原跳过设置：%s" % exc,
                            parent=self.window(), position=InfoBarPosition.TOP_RIGHT,
                            duration=6000)
            return False
        self.refresh_scheduler({})
        return True

    def _start_apply_worker(self):
        self._skip_syncing = True
        self.skip_btn.setEnabled(False)
        super()._start_apply_worker()

    def _on_apply_done(self, ok, msg, info):
        if not self._apply_pending:
            self._skip_syncing = False
            self._skip_info = info or {}
        super()._on_apply_done(ok, msg, info)
        if not self._skip_syncing:
            self.refresh_scheduler(self._skip_info)

    def refresh_scheduler(self, info):
        super().refresh_scheduler(info)
        self._skip_info = info
        try:
            target = scheduler.pending_skip()
        except OSError as exc:
            self.skip_val.setText("无法读取跳过状态")
            self.skip_val.setToolTip(str(exc))
            self.skip_btn.setEnabled(False)
            return
        self.skip_val.setToolTip("")
        self.skip_btn.setText("取消跳过" if target else "跳过一次运行")
        nxt = info.get("next_run")
        available = (info.get("exists") and info.get("enabled")
                     and isinstance(nxt, datetime) and nxt > datetime.now())
        self.skip_btn.setEnabled(not self._skip_syncing and bool(target or available))
        if target:
            self.skip_val.setText("跳过班次：%s" % target.strftime("%Y-%m-%d %H:%M"))
            if nxt == target:
                self.next_val.setText(scheduler.next_run_text(info) + "（将跳过）")
        else:
            self.skip_val.setText("仅跳过下一班，之后自动恢复" if available else "暂无可跳过班次")

    def _on_skip_once(self):
        try:
            if scheduler.pending_skip():
                scheduler.cancel_skip()
                title, message = "已取消跳过", "后续班次按原计划运行"
            else:
                target = scheduler.skip_next_run(self._skip_info)
                title = "已设置跳过一次"
                message = "%s 班次将跳过，下一班自动恢复" % target.strftime("%m-%d %H:%M")
        except (OSError, ValueError) as exc:
            InfoBar.warning("未能修改跳过状态", str(exc), parent=self.window(),
                            position=InfoBarPosition.TOP_RIGHT, duration=6000)
        else:
            InfoBar.success(title, message, parent=self.window(),
                            position=InfoBarPosition.TOP_RIGHT, duration=3000)
        self.refresh_scheduler(self._skip_info)

    CARD_TITLE = "班次计划"
    COLUMNS = (("班次", 40), ("时间", 68), ("启用", 72), ("关机", 72),
               ("账号", 104), ("操作", 50))
    ADD_TIP = ("新增一个启动时间点，加完后可修改为任意 HH:MM（如 08:00 / 00:00）。\n"
               "新时间立即写入计划任务。")
    HINT = "格式 HH:MM（00:00 即 24点）；「账号」选每班跑哪些号；增删改立即生效"
    EDIT_TIP = "启动时间，HH:MM；00:00 显示为 24点"
    ENABLE_TIP = ("开启：该时间点写入计划任务，到点自动开始挂机。\n"
                  "关闭：该时间点不触发（保留在列表，随时可重新打开）。\n"
                  "全部关闭时计划任务整体禁用。")
    SHUTDOWN_TIP = ("开启：该时间点运行结束后 60 秒自动关机（无需确认）。\n"
                    "失败也关机：失败通知先推送到手机，发完即关机。\n"
                    "手动点「立即运行」不受此开关影响，永不关机。\n"
                    "运行中改这个开关会问：只改下次，还是连本轮一起改。")
    DELETE_TIP = "删除该时间点，计划任务中的对应触发立即移除。"

    def _add_leading_cells(self, row, entry):
        lab = BodyLabel(appconfig.batch_name(entry["time"]))
        theme.bind(lab, lambda: "color: %s; %s"
                   % (theme.TEXT_2, theme.font_stack(theme.FS_BODY)))
        lab.setFixedWidth(max(40, lab.fontMetrics().horizontalAdvance(lab.text()) + 4))
        row.addWidget(lab)

    def _make_trailing_cell(self, entry):
        acc_btn = style_button(PushButton(self._acc_btn_text(entry)), small=True)
        acc_btn.setFixedWidth(104)
        acc_btn.setToolTip(
            "勾选该班次要运行的账号（如 4:00 全跑、16:00 只跑个别号）。\n"
            "「全部账号」= 跟随账号管理页列表，以后新增的号也会跑。")
        acc_btn.clicked.connect(lambda _=False, e=entry: self._on_accounts(e))
        return acc_btn

    def _acc_btn_text(self, entry):
        """班次行「账号」按钮文案：未筛选 = 全部账号；勾选了部分 = N 个账号。"""
        ids = {str(x) for x in (entry.get("accounts") or [])}
        accs = self.cfg.get("accounts") or []
        if not ids:
            return "全部账号"
        n = sum(1 for a in accs if str(a.get("id")) in ids)
        if n == 0 or n >= len(accs):
            return "全部账号"
        return "%d 个账号" % n

    def _on_accounts(self, entry):
        """选择该班次要跑的账号：全选（或不勾）都归一为「全部账号」（accounts=[]），
        动态跟随账号列表；只勾部分则该班次只跑这几个号。

        只改 config.json 的 schedule.times，不增删触发时间，无需同步计划任务。
        """
        accs = [a for a in (self.cfg.get("accounts") or []) if isinstance(a, dict)]
        if not accs:
            InfoBar.warning("暂无账号", "请先在「账号管理」页添加账号",
                            parent=self.window(), position=InfoBarPosition.TOP_RIGHT,
                            duration=4000)
            return
        selected = {str(x) for x in (entry.get("accounts") or [])}
        dlg = SheetDialog(self.window(), title="班次账号 · %s（%s）" % (
            appconfig.batch_name(entry["time"]), entry["time"]),
            subtitle="全选或全不选时，会跟随账号列表，自动包含以后新增的账号。",
            size=(550, min(490, 200 + len(accs) * 46)))
        v = dlg.body
        scroll = style_scroll_area(ScrollArea())
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        host = QWidget()
        rows = QVBoxLayout(host)
        rows.setContentsMargins(0, 0, 10, 0)
        rows.setSpacing(5)
        boxes = []
        for a in accs:
            line = QFrame()
            line.setObjectName("batchAccount")
            theme.bind(line, lambda: "QFrame#batchAccount {background:%s; border-radius:10px;}"
                       % theme.ROW_INSET)
            row = QHBoxLayout(line)
            row.setContentsMargins(12, 6, 12, 6)
            cb = CheckBox(a.get("label") or a.get("id") or "?")
            cb.setChecked(not selected or str(a.get("id")) in selected)
            row.addWidget(cb, 1)
            row.addWidget(_label("B 服" if a.get("server") == "bilibili" else "官服", color="TEXT_2"))
            rows.addWidget(line)
            boxes.append(cb)
        rows.addStretch()
        scroll.setWidget(host)
        v.addWidget(scroll, 1)
        btns = QHBoxLayout()
        btns.setSpacing(10)
        cancel_btn = style_button(PushButton("取消"))
        ok_btn = style_primary_button(PrimaryPushButton("确定"))
        btns.addStretch(1)
        btns.addWidget(cancel_btn)
        btns.addWidget(ok_btn)
        v.addLayout(btns)
        ok_btn.clicked.connect(dlg.accept)
        cancel_btn.clicked.connect(dlg.reject)
        accepted = dlg.exec()
        dlg.deleteLater()
        if not accepted:
            return
        checked = [str(a.get("id")) for a, cb in zip(accs, boxes) if cb.isChecked()]
        if len(checked) == len(accs):
            checked = []   # 全选 → 存空列表：保持「全部账号」语义，跟随以后的新号
        entry["accounts"] = checked
        appconfig.save(self.cfg)
        self.refresh_from_cfg()
        if checked:
            by_id = {str(a.get("id")): (a.get("label") or a.get("id") or "?")
                     for a in accs}
            tip = "该班次只跑：%s" % "、".join(by_id.get(i, i) for i in checked)
        else:
            tip = "该班次按「全部账号」运行"
        InfoBar.info("已更新班次账号", tip, parent=self.window(),
                     position=InfoBarPosition.TOP_RIGHT, duration=4000)


class CollectScheduleCard(_ScheduleCardBase):
    """收菜计划：基建收菜的每日定时（独立计划任务 MAA_基建收菜）。

    到点由任务计划程序直跑 master.ps1 -InfrastCollect：为全部已启用账号收
    产物/订单 + 宿舍自动换休，与页头「基建收菜」按钮同一管线。每项可单独
    的启用收菜时间点判定，与挂机班次的关机开关互不相干）；手动点按钮收菜
    带 -NoShutdown 永不关机。GUI 关闭后照常触发。
    """

    TIMES_KEY = "collect_times"
    CARD_TITLE = "收菜计划"
    COLLECT = True
    BATCH_LABEL = False
    RUN_MODE = "collect"
    COLUMNS = (("时间", 68), ("启用", 72), ("关机", 72), ("操作", 50))
    ADD_TIP = ("新增一个收菜时间点（HH:MM），到点自动收一轮基建。\n"
               "建议按基建产出周期隔 6~8 小时设置；新时间立即写入计划任务。")
    HINT = ("到点为全部启用账号收菜（不换班、不跑理智）；"
            "与挂机互斥，同时触发时只跑先到的一个")
    EDIT_TIP = "收菜时间，HH:MM"
    ENABLE_TIP = ("开启：该时间点写入收菜计划任务，到点自动收菜。\n"
                  "关闭：该时间点不触发（保留在列表，随时可重新打开）。\n"
                  "全部关闭时不创建收菜计划任务。")
    SHUTDOWN_TIP = ("开启：该时间点定时收菜结束后 60 秒自动关机（无需确认）。\n"
                    "失败也关机：失败通知先推送到手机，发完即关机。\n"
                    "手动点「基建收菜」按钮不受影响，永不关机。\n"
                    "运行中改这个开关会问：只改下次，还是连本轮一起改。")
    DELETE_TIP = "删除该时间点，收菜计划任务中的对应触发立即移除。"
    ENABLE_TITLE = "已{verb} {label} 收菜"
    ENABLE_HINT = "配置已保存，正在同步收菜计划任务"
    SHUTDOWN_TITLE = "已{verb} {label} 收菜关机"
    SHUTDOWN_HINT = "只影响该时间点收菜结束后的收尾，已保存，无需同步计划任务"
    APPLY_OK_TITLE = "已更新收菜计划任务"
    APPLY_TRIGGER = "收菜触发"
    APPLY_EMPTY = "全部收菜时间已停用，计划任务已禁用"
    APPLY_FAIL_TITLE = "配置已保存，但收菜计划任务未更新"

class LastRunStrip(Card):
    """上次运行汇总：并入账号卡片区（账号各卡片展示各自结果，
    这里保留全局的总耗时 / 模拟器关闭情况，以及逐号结果圆点 + 通过率）。"""

    def __init__(self):
        super().__init__("上次运行", "")
        bar = QHBoxLayout()
        bar.setSpacing(12)
        # 总耗时：小标签置顶 + 大数字，数字块可读性更好
        total_box = QVBoxLayout()
        total_box.setContentsMargins(0, 0, 0, 0)
        total_box.setSpacing(0)
        total_box.addWidget(_label("总耗时", size=theme.FS_MICRO, color="TEXT_3"))
        self.total_num = big_number("—", "分钟")
        total_box.addWidget(self.total_num)
        box_host = QWidget()
        box_host.setLayout(total_box)
        bar.addWidget(box_host)
        self.emu_pill = Pill("—")
        bar.addWidget(self.emu_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        bar.addSpacing(8)
        bar.addStretch(1)
        # 逐号结果圆点 + 通过率（右侧对齐，无记录时隐藏）
        self.dots_host = QWidget()
        self.dots_layout = QHBoxLayout(self.dots_host)
        self.dots_layout.setContentsMargins(0, 0, 0, 0)
        self.dots_layout.setSpacing(7)
        bar.addWidget(self.dots_host, 0, Qt.AlignmentFlag.AlignVCenter)
        self.passed_val = _label("", size=theme.FS_CAPTION, color="TEXT_2")
        bar.addWidget(self.passed_val, 0, Qt.AlignmentFlag.AlignVCenter)
        self.dots_host.hide()
        self.passed_val.hide()
        self.vbox.addLayout(bar)

    def _refresh_dots(self, run):
        """重建逐号结果圆点（每次刷新重建，账号数量级小，开销可忽略）。"""
        while self.dots_layout.count():
            item = self.dots_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        accounts = (run or {}).get("accounts") or []
        for a in accounts:
            ok = a.get("ok")
            skipped = a.get("skipped")
            dot = QLabel("●")
            special = {'warning': '成功但收尾异常', 'unknown': '结果待确认'}.get(a.get('status'))
            color = theme.TEXT_3 if skipped else (theme.WAIT if special else (theme.OK if ok else theme.ERR))
            dot.setStyleSheet("color: %s; font-size: 11px; background: transparent;"
                              % color)
            tip = "%s · %s" % (a.get("name"), "跳过" if skipped
                               else (special or ("成功" if ok else "失败")))
            if a.get("dur") is not None:
                tip += " · %g 分钟" % a["dur"]
            dot.setToolTip(tip)
            self.dots_layout.addWidget(dot)
        if accounts:
            passed = sum(1 for a in accounts if a.get("ok") and not a.get("skipped"))
            failed = sum(1 for a in accounts if not a.get("ok") and not a.get("skipped") and a.get('status') != 'unknown')
            skipped = sum(1 for a in accounts if a.get("skipped"))
            if failed:
                text = ('<span style="color:%s">%d/%d 成功 · %d 失败</span>'
                        % (theme.ERR, passed, len(accounts), failed))
            else:
                text = "%d/%d 成功" % (passed, len(accounts))
            if skipped:
                text += " · %d 跳过" % skipped
            for status, label in (('warning', '收尾异常'), ('unknown', '待确认')):
                count = sum(a.get('status') == status for a in accounts)
                if count:
                    text += ' · %d %s' % (count, label)
            self.passed_val.setText(text)
            self.dots_host.show()
            self.passed_val.show()
        else:
            self.dots_host.hide()
            self.passed_val.hide()

    def refresh(self, run):
        if self.hint_label is not None:
            self.hint_label.setText(fmt_ts(run["start"]) if run else "暂无记录")
        total = (run or {}).get("total_min")
        _set_big_num(self.total_num, str(total) if total is not None else "—")
        if run is None:
            self.emu_pill.set_state("wait", "—")
        elif run.get("emulator_closed"):
            self.emu_pill.set_state("ok", "模拟器已自动关闭 ✓")
        elif run.get("final") is not None:
            self.emu_pill.set_state("wait", "模拟器未关闭")
        else:
            self.emu_pill.set_state("wait", "—")
        self._refresh_dots(run)


class StatusCard(Card):
    """连接状态 + MAA 版本 合并卡片：内部左右两列（1×2）。

    更新交给 MAA 自身：打开主程序后，MAA 按自己的 Update 配置在启动时
    自动检查并安装更新（含资源热更），完成后关闭 MAA 窗口即可。
    """

    def __init__(self):
        super().__init__("连接状态与 MAA")
        self._last_rd = {}

        cols = QHBoxLayout()
        cols.setSpacing(16)
        self.vbox.addLayout(cols)

        # 左列：连接状态
        left = QVBoxLayout()
        left.setSpacing(6)
        left.addWidget(self._section_label("连接状态"))
        left.addSpacing(4)
        self.mumu_pill = Pill("未启动")
        left.addWidget(self._kv("MuMu 模拟器", self.mumu_pill))
        self.adb_pill = Pill("未连接")
        left.addWidget(self._kv("ADB", self.adb_pill))
        self.maa_pill = Pill("未运行")
        left.addWidget(self._kv("MAA 进程", self.maa_pill))
        self.rd_val = _label("—")
        self.rd_val.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.rd_val.setTextFormat(Qt.TextFormat.RichText)
        left.addWidget(self._kv("MAA 直接运行", self.rd_val))
        cols.addLayout(left, 1)

        divider = QFrame()
        divider.setFrameShape(QFrame.Shape.VLine)
        theme.bind(divider, lambda: "border: none; border-left: 1px dashed %s;"
                   % theme.BORDER)
        cols.addWidget(divider)

        # 右列：MAA 版本
        right = QVBoxLayout()
        right.setSpacing(6)
        right.addWidget(self._section_label("MAA 版本"))
        right.addSpacing(4)
        self.pills = {}
        for name in ("官服", "B服"):
            pill = Pill("未知")
            self.pills[name] = pill
            right.addWidget(self._kv("%s MAA" % name, pill))
        self.hint = _label("打开后 MAA 自动检查并安装更新（含资源热更），"
                           "完成后关闭 MAA 窗口即可；两套 MAA 不能同时开",
                           size=theme.FS_CAPTION, color="TEXT_3")
        self.hint.setWordWrap(True)
        right.addWidget(self.hint)
        right.addSpacing(4)
        btn_row = QHBoxLayout()
        self.open_official_btn = style_button(PushButton("打开官服 MAA"))
        self.open_official_btn.setToolTip(
            "打开官服 MAA 主程序：MAA 启动时自动检查并安装更新（含资源热更）。\n"
            "MAA 是单实例程序：先关掉已开的一套，再开另一套。挂机运行时不可用。")
        self.open_bili_btn = style_button(PushButton("打开B服 MAA"))
        self.open_bili_btn.setToolTip(
            "打开B服 MAA 主程序：MAA 启动时自动检查并安装更新（含资源热更）。\n"
            "MAA 是单实例程序：先关掉已开的一套，再开另一套。挂机运行时不可用。")
        btn_row.addWidget(self.open_official_btn)
        btn_row.addWidget(self.open_bili_btn)
        btn_row.addStretch(1)
        right.addLayout(btn_row)
        cols.addLayout(right, 1)

    # ---------- 构建 ----------

    def _section_label(self, text):
        return _label(text, size=theme.FS_CAPTION, weight="600", color="TEXT_2")

    def _kv(self, key_text, value_widget):
        """同 widgets.kv_row 的键值行。"""
        return kv_row(key_text, value_widget)

    # ---------- 刷新 ----------

    def refresh(self, cfg, adb_ok):
        if adb.emulator_running():
            self.mumu_pill.set_state("ok", "已启动")
        else:
            self.mumu_pill.set_state("wait", "未启动")
        if adb_ok is None:
            self.adb_pill.set_state("wait", "检查中…")
        elif adb_ok:
            self.adb_pill.set_state("ok", "可连接")
        else:
            self.adb_pill.set_state("wait", "未连接")
        if adb.maa_running():
            self.maa_pill.set_state("run", "运行中")
        else:
            self.maa_pill.set_state("wait", "未运行")

        self._last_rd = runner.check_run_directly(cfg)
        self._render_rd()

    def _render_rd(self):
        parts = []
        tips = []
        full = {"official": "官服", "bilibili": "B服"}
        for key, label in full.items():
            v = self._last_rd.get(key)
            tips.append("%s：%s" % (label, {
                True: "RunDirectly 已开启",
                False: "RunDirectly 已关闭",
            }.get(v, "未配置")))
            if v is True:
                parts.append('<span style="color:%s">%s ✓</span>' % (theme.OK, label))
            elif v is False:
                parts.append('<span style="color:%s">%s ✗</span>'
                             % (theme.ERR, label))
            else:
                # 未配置/解析失败：中性灰提示（不误报为错误，tooltip 有详情）
                parts.append('<span style="color:%s">%s 未配置</span>'
                             % (theme.TEXT_2, label))
        self.rd_val.setText(" · ".join(parts))
        self.rd_val.setToolTip("MAA 直接运行（RunDirectly）\n" + "\n".join(tips))

    def refresh_versions(self, cfg):
        """刷新版本号显示（ctypes 读版本 + 读本地缓存文件，毫秒级，不派生子进程）。

        「最新版本」来自 MAA 本地缓存（MAA 自己检查后写入），可能过期：
        tooltip 标注缓存检查时间，超过 7 天在文案上提示缓存可能过期。
        """
        for name, cur, latest, checked in maa_update.version_rows(cfg):
            pill = self.pills[name]
            if checked:
                checked_dt = datetime.fromtimestamp(checked)
                age_days = int((datetime.now() - checked_dt).total_seconds()) // 86400
                tip = "缓存检查于 %s（MAA 上次启动检查，打开 MAA 后会刷新）" % checked_dt.strftime("%Y-%m-%d %H:%M")
            else:
                age_days = None
                tip = "MAA 尚未检查过版本（无缓存，一键更新后生成）"
            pill.setToolTip(tip)
            stale = "（缓存 %d 天前）" % age_days if age_days is not None and age_days >= 7 else ""
            if maa_update.has_update(cur, latest):
                pill.set_state("fail", "有更新 %s → %s"
                               % (maa_update.fmt_version(cur),
                                  maa_update.fmt_version(latest)))
            elif cur:
                pill.set_state("ok", "已最新 %s%s" % (maa_update.fmt_version(cur), stale))
            else:
                pill.set_state("wait", "未知")


    def on_open_maa(self, cfg, key):
        """打开对应 MAA 主程序（key: "official" / "bilibili"）。

        更新完全交给 MAA：其 Update 配置为启动时自动检查并安装（含资源
        热更），打开后等它自己更新完，关闭窗口即可。
        """
        if runner.is_running():
            InfoBar.warning("挂机运行中", "挂机正在使用 MAA，请结束后再打开",
                            parent=self.window(),
                            position=InfoBarPosition.TOP_RIGHT, duration=4000)
            return
        if adb.maa_running():
            InfoBar.info("MAA 已在运行", "两套 MAA 不能同时开：请先关闭已打开的 MAA 窗口",
                         parent=self.window(),
                         position=InfoBarPosition.TOP_RIGHT, duration=4000)
            return
        ok, msg = maa_update.open_maa(cfg, key)
        if ok:
            InfoBar.success(msg, "MAA 会自行检查并安装更新（含资源热更），完成后关闭 MAA 窗口即可",
                            parent=self.window(),
                            position=InfoBarPosition.TOP_RIGHT, duration=5000)
        else:
            InfoBar.warning(msg, "请检查「设置 → 模拟器与 MAA → 程序路径」里的 MAA 目录",
                            parent=self.window(),
                            position=InfoBarPosition.TOP_RIGHT, duration=6000)


class AccountStatusPage(ScrollArea):
    """账号运行状态。export_done = 干员导出结束（含后台运行的情况）回主窗口提示。"""

    export_done = Signal(bool, str)

    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg
        self.view = QWidget()
        self.setWidget(self.view)
        self.setWidgetResizable(True)
        # 视口透明化 + 浅色细滚动条（默认深色悬浮条会压在卡片右缘上）
        style_scroll_area(self)
        root = QVBoxLayout(self.view)
        # 左右对称 12px：卡片两侧都有留白，右侧同时让位给悬浮滚动条
        root.setContentsMargins(12, 16, 12, 16)
        root.setSpacing(16)

        self.acc_grid = QGridLayout()
        self.acc_grid.setSpacing(20)
        root.addLayout(self.acc_grid)

        # 上次运行汇总：紧贴账号卡片的同一区块（全局总耗时 + 模拟器状态）
        self.last_strip = LastRunStrip()
        root.addWidget(self.last_strip)

        # 干员资料导出（core/export_runner 驱动 scripts/export_operbox.py）
        self._export_worker = None
        self._export_dialog = None
        root.addStretch(1)

        self.acc_cards = []
        self.acc_sig = None
        self._acc_cols = 2
        self.tick = 0
        # token 自检（官服账号）：启动 3 秒后补检（GUI 错过 4 点时兜底）+
        # 每天 4:00 定时全检；挂机运行中跳过——login_check 启动 MAA 前会对
        # 槽位做同源探测并写同一份状态文件，界面只负责读文件标红/恢复
        self._token_worker = None
        self._daily_check_timer = QTimer(self)
        self._daily_check_timer.setSingleShot(True)
        self._daily_check_timer.timeout.connect(self._on_daily_token_check)
        self._arm_daily_token_check()
        QTimer.singleShot(3000, self, lambda: self._start_token_check(force=False, announce="problems"))
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(5000)
        self.refresh()

    # ---------- token 自检 ----------

    def _arm_daily_token_check(self):
        """瞄准下一个 4:00 的单发定时器，触发后重新武装（每天循环）。"""
        now = datetime.now()
        target = now.replace(hour=4, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        self._daily_check_timer.start(int((target - now).total_seconds() * 1000) + 500)

    def _on_daily_token_check(self):
        self._start_token_check(force=True, announce="always")
        self._arm_daily_token_check()

    def _start_token_check(self, force, announce, only_slots=None):
        if self._token_worker is not None and self._token_worker.isRunning():
            return
        if runner.is_running() and announce != "none":
            return   # 挂机中：login_check 逐号探测并写同一份状态，无需重复跑
        cfg = self.cfg
        self._token_worker = poller.FuncWorker(
            lambda: token_check.check_all(cfg, force=force, only_slots=only_slots),
            parent=self)
        self._token_worker.done.connect(
            lambda res, a=announce: self._on_token_check_done(res, a))
        self._token_worker.start()

    def _on_token_check_done(self, res, announce):
        self._token_worker = None
        if not (isinstance(res, tuple) and res[0] == "ok"):
            return   # 自检线程异常：状态文件保持原样，下个周期再试
        summary = res[1]
        self.refresh()   # 不等下个 5 秒 tick，立即刷新卡片标红/恢复
        expired = summary.get("expired_labels") or []
        if expired:
            InfoBar.warning(
                "token 自检：%d 个账号 token 已失效" % len(expired),
                "、".join(expired) + " —— 请在「账号 → 账号管理」重新捕获登录数据",
                parent=self.window(), position=InfoBarPosition.TOP_RIGHT,
                duration=10000)
        elif announce == "always" and summary.get("checked"):
            InfoBar.success("token 自检：全部有效", "共检查 %d 个账号" % summary["checked"],
                            parent=self.window(), position=InfoBarPosition.TOP_RIGHT,
                            duration=5000)

    def token_check_running(self):
        """token 自检是否在跑（主窗口关闭前检查）。"""
        w = self._token_worker
        return w is not None and w.isRunning()

    def wait_token_check(self, timeout_ms):
        """等自检线程收尾（HTTP 探测一般 <1 秒，超时按网络故障上限给）。"""
        w = self._token_worker
        if w is not None and w.isRunning():
            w.wait(timeout_ms)

    def detach_token_worker(self):
        """主窗口关闭时自检线程仍在跑：断开父级随进程收尾，避免线程析构 abort。"""
        w = self._token_worker
        self._token_worker = None
        if w is not None and w.isRunning():
            w.setParent(None)
            return w
        return None

    # ---------- 干员资料导出 ----------

    def export_running(self):
        """干员导出是否正在后台执行（主窗口「立即运行」/关闭前检查）。"""
        w = self._export_worker
        return w is not None and w.isRunning()

    def start_export(self, acc):
        """启动单账号导出（调用方已确认互斥与槽位有效）。"""
        script = Path(self.cfg["paths"]["script_dir"]) / "export_operbox.py"
        out_dir = Path(self.cfg["paths"]["script_dir"]).parent / "exports"
        self._export_dialog = ExportDialog([acc], parent=self.window())
        self._export_worker = export_runner.ExportWorker(
            script, out_dir, only=acc.get("slot"), parent=self)
        self._export_worker.line.connect(self._export_dialog.append)
        self._export_worker.done.connect(self._on_export_done)
        self._export_worker.start()
        self._export_dialog.show()

    def _on_export_done(self, ok, summary):
        dlg = self._export_dialog
        if dlg is not None:
            dlg.finish(ok, summary)
        self.export_done.emit(ok, summary)

    def detach_export_worker(self):
        """主窗口关闭时调用：导出子进程独立于控制台存活，断开父级让线程自然收尾。

        返回被断开的工作线程（调用方持有引用防止 GC），没有导出在跑返回 None。
        """
        w = self._export_worker
        self._export_worker = None
        if w is not None and w.isRunning():
            w.setParent(None)
            return w
        return None

    def _acc_sig(self):
        return tuple((a.get("id"), a.get("label"), bool(a.get("enabled")),
                      a.get("server")) for a in self.cfg.get("accounts", []))

    def _rebuild_accounts(self):
        """账号列表变化时重建卡片网格（每行 2 个，顺序/增删/改名）。"""
        specs = account_specs(self.cfg)
        while self.acc_grid.count():
            item = self.acc_grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self.acc_cards = []
        for i, acc in enumerate(specs):
            card = AccountCard(acc)
            row, col = divmod(i, self._acc_cols)
            span = (self._acc_cols - col) if (self._acc_cols > 1
                                              and len(specs) % 2
                                              and i == len(specs) - 1) else 1
            self.acc_grid.addWidget(card, row, col, 1, span)
            for c in range(self._acc_cols):
                self.acc_grid.setColumnStretch(c, 1)
            self.acc_cards.append(card)

    def resizeEvent(self, event):
        """版式固定双列不随宽度重排：窗口最小宽度已由主窗口限制在
        双列能完整显示的尺寸（见 MainWindow.setMinimumSize），不会再缩。"""
        super().resizeEvent(event)

    def refresh(self):
        self.tick += 1
        # 账号结构变化 → 重建卡片与「最近运行」行
        sig = self._acc_sig()
        if sig != self.acc_sig:
            self.acc_sig = sig
            self._rebuild_accounts()
        log_path = self.cfg["paths"]["log_file"]
        # snapshot：一次读盘+一次行匹配同时取摘要与阶段（内部带变更缓存）
        snap = logparse.snapshot(log_path)
        run = snap["run"]
        stage = snap["stage"] if runner.is_running() else None
        enabled_map = {a.get("id") or a.get("label"): bool(a.get("enabled", True))
                       for a in self.cfg.get("accounts", [])}
        token_map = token_check.read_all(self.cfg)   # mtime 缓存，状态文件没变不重读
        for card in self.acc_cards:
            card.set_token_status(token_map.get(card.acc.get("slot")))
            card.refresh(run, stage, enabled_map.get(card.acc["key"], True))
        self.last_strip.refresh(run)
        # 残留锁清理（上次运行中断）：clear_stale_lock 内部复核 PID 与内容，
        # 避免和 master.ps1 的抢锁写入竞态
        if runner.clear_stale_lock() is not None:
            InfoBar.warning("已清理残留锁文件", "上次运行可能被中断，本次可正常启动",
                            parent=self.window(), position=InfoBarPosition.TOP_RIGHT,
                            duration=5000)
