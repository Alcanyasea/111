# -*- coding: utf-8 -*-
"""按服务器一键配置 MAA（修正 gui.new.json 关键项）。

每个服务器独立按钮：修正当前配置下的客户端类型 / ADB 路径与地址 /
RunDirectly（直接运行）/ 结束脚本 signal_done.bat -noWindow / 常用任务启用。
某服 MAA 目录缺失时，自动从另一服复制一份再修正（类似手动复制 MAA 文件夹）。
"""
import json
import shutil
from pathlib import Path

from core import proc
from core.util import read_json as _read_json, write_json as _write_json

SERVER_NAMES = {"official": "官服", "bilibili": "B服"}
CLIENT_TYPES = {"official": "Official", "bilibili": "Bilibili"}
KEY_TASKS = ("StartUpTask", "RecruitTask", "InfrastTask", "FightTask",
             "MallTask", "AwardTask")
# 任务中文名（配置结果消息里不露内部类型名）；与 plugins/farm_guard 的 TASK_NAMES 同名同序
TASK_NAMES = {
    "StartUpTask": "开始唤醒",
    "RecruitTask": "公招",
    "InfrastTask": "基建",
    "FightTask": "理智作战",
    "MallTask": "信用",
    "AwardTask": "领奖",
}


def _maa_dir(cfg, server):
    key = "maa_official_dir" if server == "official" else "maa_bilibili_dir"
    d = (cfg.get("paths") or {}).get(key)
    return Path(d) if d else None


def _other_server(server):
    return "bilibili" if server == "official" else "official"


def _backup(path):
    try:
        shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
    except OSError:
        pass


def ensure_maa_dir(cfg, server):
    """目标 MAA 目录缺失时从另一服复制；返回 (dir, copied, note)。"""
    target = _maa_dir(cfg, server)
    if target is None:
        return None, False, "未配置「%s」MAA 目录（请先在运行设置里填写路径）" % SERVER_NAMES[server]
    if target.is_dir():
        return target, False, ""
    other = _maa_dir(cfg, _other_server(server))
    if other is None or not other.is_dir():
        return None, False, "「%s」与另一服 MAA 目录都不存在，无法复制" % SERVER_NAMES[server]
    if proc.process_running("MAA.exe"):
        return None, False, "MAA 正在运行，请先关闭 MAA 再操作"
    try:
        shutil.copytree(other, target)
    except OSError as exc:
        return None, False, "复制 MAA 失败：%s" % exc
    return target, True, "已从「%s」复制一份 MAA 到 %s" % (
        SERVER_NAMES[_other_server(server)], target)


def _signal_without_window(current, signal_bat):
    """把本项目旧的结束脚本写法升级为 MAA 的 -noWindow 形式。

    只认「裸路径」或「双引号包住同一路径」两种旧写法；自定义脚本、其他目录
    的同名脚本一律不动，避免覆盖用户配置。已有附加参数会保留。
    """
    raw = str(current or "").strip()
    expected = str(signal_bat)
    if raw == expected:
        rest = ""
    elif raw.startswith('"%s"' % expected):
        rest = raw[len(expected) + 2:].strip()
    else:
        return None
    parts = rest.split()
    if "-noWindow" in parts:
        return raw
    command = '"%s"' % expected
    if rest:
        command += " " + rest
    return command + " -noWindow"


def _fix_scheme(conf, adb, device, signal, server, name, label, changes):
    """按服务器修正单个方案（Default 或当前方案）的连接与任务设置。"""
    gui = conf.setdefault("Gui", {})
    conn = gui.setdefault("ConnectSettings", {})
    if str(conn.get("AdbPath", "")) != adb:
        conn["AdbPath"] = adb
        changes.append("ADB 路径" + label)
    if str(conn.get("Address", "")) != device:
        conn["Address"] = device
        changes.append("ADB 地址" + label)

    rt = gui.setdefault("RuntimeSettings", {})
    if rt.get("ClientType") != CLIENT_TYPES[server]:
        rt["ClientType"] = CLIENT_TYPES[server]
        changes.append("客户端类型(%s)%s" % (name, label))
    if str(rt.get("PostRunScript", "")) != signal:
        rt["PostRunScript"] = signal
        changes.append("结束脚本（无窗口）" + label)

    su = gui.setdefault("StartUpSettings", {})
    if su.get("RunDirectly") is not True:
        su["RunDirectly"] = True
        changes.append("RunDirectly 直接运行" + label)

    queue = conf.get("TaskQueue")
    if isinstance(queue, list):
        present = {t.get("$type") for t in queue if isinstance(t, dict)}
        for tname in KEY_TASKS:
            if tname in present:
                for t in queue:
                    if isinstance(t, dict) and t.get("$type") == tname \
                            and not t.get("IsEnable", True):
                        t["IsEnable"] = True
                        changes.append("启用 %s%s" % (TASK_NAMES[tname], label))
        missing = [t for t in KEY_TASKS if t not in present]
        if missing:
            changes.append("任务队列缺少 %s（未自动创建）%s" % (
                "、".join(TASK_NAMES[t] for t in missing), label))


def apply_server_config(cfg, server):
    """一键配置某服 MAA。返回 (ok: bool, message: str)。"""
    name = SERVER_NAMES.get(server, server)
    target, copied, note = ensure_maa_dir(cfg, server)
    if target is None:
        return False, note

    gui_new = target / "config" / "gui.new.json"
    gui_json = target / "config" / "gui.json"
    if not gui_new.is_file() or not gui_json.is_file():
        return False, "「%s」MAA 缺少 config\\gui.new.json 或 config\\gui.json，无法配置" % name

    _backup(gui_new)
    _backup(gui_json)

    paths = cfg.get("paths") or {}
    adb = str(paths.get("adb", ""))
    device = str(paths.get("device", "127.0.0.1:16384"))
    default_scripts = Path(__file__).resolve().parents[2] / "scripts"
    signal_bat = Path(paths.get("script_dir") or default_scripts) / "signal_done.bat"
    # MAA 只把双引号开头的字符串拆成「文件 + 参数」；-noWindow 会设置
    # CreateNoWindow=true 并移除该参数，避免结束回调的 bat/pwsh 黑框闪现。
    signal = '"%s" -noWindow' % signal_bat

    try:
        data = _read_json(gui_new)
    except (OSError, json.JSONDecodeError) as exc:
        return False, "读取 %s 失败：%s" % (gui_new, exc)

    cur = data.get("Current") or "Default"
    cfgs = data.get("Configurations")
    conf = cfgs.get(cur) if isinstance(cfgs, dict) else None
    if not isinstance(conf, dict):
        return False, "「%s」gui.new.json 中找不到当前配置「%s」" % (name, cur)

    changes = []
    _fix_scheme(conf, adb, device, signal, server, name, "", changes)

    # 任务自检（plugins/farm_guard）每次运行都会把 Current 归位 Default，
    # 所以 Default 方案必须和当前方案一样被修正。只改当前方案时，Default 会
    # 一直停留在另一服的客户端类型：B 服 MAA 曾因此 am start 官服包，
    # 把正在跑的 B 服顶掉（表现为"跑着跑着跳回官服"）。
    default_conf = cfgs.get("Default") if isinstance(cfgs, dict) else None
    if isinstance(default_conf, dict) and default_conf is not conf:
        _fix_scheme(default_conf, adb, device, signal, server, name,
                    "（Default 方案）", changes)

    # 官服/B服各账号与收菜都是独立方案；只改 Current + Default 会留下旧回调，
    # 切到那些方案时结束任务仍会闪黑框。这里只升级本项目 signal_done.bat 的
    # 写法，不碰各方案自己的客户端类型、任务开关等配置。
    for scheme_name, scheme in cfgs.items():
        if not isinstance(scheme, dict):
            continue
        scheme_gui = scheme.get("Gui")
        rt = scheme_gui.get("RuntimeSettings") if isinstance(scheme_gui, dict) else None
        if not isinstance(rt, dict):
            continue
        upgraded = _signal_without_window(rt.get("PostRunScript", ""), signal_bat)
        if upgraded is not None and upgraded != rt.get("PostRunScript"):
            rt["PostRunScript"] = upgraded
            changes.append("结束脚本（无窗口）（%s 方案）" % scheme_name)

    try:
        _write_json(gui_new, data)
    except OSError as exc:
        return False, "写入 %s 失败：%s" % (gui_new, exc)

    parts = []
    if note:
        parts.append(note)
    if changes:
        parts.append("已修正：" + "、".join(changes))
    else:
        parts.append("无需修改，配置已正确")
    return True, "；".join(parts)
