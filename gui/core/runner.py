# -*- coding: utf-8 -*-
"""运行控制：启动 / 停止 master.ps1，检测运行状态。

GUI 手动启动时传 -NoShutdown：手动运行不触发自动关机（无论成败，用户偏好，
见记忆 user-shutdown-preference）。
计划任务照常直接调 master.ps1，不带该参数：成败都按班次关机
（失败时通知先推送到手机，发完即关机）。
"""
import json
import os
import subprocess
import ctypes
from contextlib import contextmanager
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

from core import proc
from core.util import CREATE_NO_WINDOW, pwsh_exe

# 路径从模块位置推导（core\ 上两级 = 项目根），项目挪目录/装别的盘后仍指向自己的脚本
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
LOCK_FILE = _PROJECT_ROOT / "scripts" / "master.lock"
SCRIPT_DIR = _PROJECT_ROOT / "scripts"
# 本轮运行快照（master.ps1 启动时写、收尾时删）与「运行中改关机开关」的一次性覆盖
RUN_STATE_FILE = SCRIPT_DIR / "run_state.json"
SHUTDOWN_OVERRIDE_FILE = SCRIPT_DIR / "shutdown_override.json"

# 锁文件里的 PID 必须是 powershell 才算挂机在跑：master.ps1 异常退出后 PID
# 被无关进程复用时，不能把别的进程误判成挂机（更不能 taskkill 它的进程树）
MASTER_PROC_NAMES = ("powershell.exe", "pwsh.exe")

# 启动 master.ps1 的 GUI 侧句柄：保住 Popen 与输出文件引用，避免 GC 告警
_proc_ref = None


@contextmanager
def maintenance_lock(path):
    """复用 master 的文件共享锁，覆盖检查到清理完成之间的整个窗口。

    ReadWrite + FileShare.Read 与 master_lib.ps1 的 OpenOrCreate 一致。
    不改写诊断内容、不删除锁文件；退出时 OS 释放句柄，master 可直接接管。
    """
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                               wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                               wintypes.HANDLE]
    api.CreateFileW.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL
    handle = api.CreateFileW(str(path), 0xC0000000, 1, None, 4, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        api.CloseHandle(handle)


def _run(args, timeout=15):
    try:
        r = subprocess.run(
            args, capture_output=True, timeout=timeout, creationflags=CREATE_NO_WINDOW
        )
        return r.returncode, r.stdout, r.stderr
    except (subprocess.TimeoutExpired, OSError):
        return -1, b"", b""


def lock_details():
    """master.lock 的 (PID, 启动时间Ticks)；文件缺失/损坏返回 (None, None)。

    兼容两种格式：旧版纯 PID，新版 "PID|进程启动时间Ticks"（master.ps1 v4.1
    起写入）。带启动时间时校验比对，PID 被系统复用给别的 pwsh 进程也不会
    再把锁误判成「挂机在跑」。
    """
    try:
        parts = LOCK_FILE.read_text(encoding="ascii").strip().split("|")
        pid = int(parts[0])
        ticks = int(parts[1]) if len(parts) > 1 else None
        return pid, ticks
    except (OSError, ValueError, IndexError):
        return None, None


def _pid_name(pid):
    """PID 对应的进程名（小写），进程不存在返回 None。"""
    name = proc.process_name(pid)
    return name.lower() if name else None


def _pid_is_master(pid, ticks=None):
    """PID 是否是活着的 master：powershell 系进程，且启动时间与锁记录一致。

    锁带启动时间（新版格式）时必须比对；启动时间读不到（权限差异）时退回
    仅进程名判断（与旧版口径一致，宁可保守）。"""
    if _pid_name(pid) not in MASTER_PROC_NAMES:
        return False
    if ticks is None:
        return True
    st = proc.process_start_ticks(pid)
    return True if st is None else (st == ticks)


def is_running():
    """master.ps1 是否在运行：锁文件存在且 PID 是活着的 powershell。"""
    pid, ticks = lock_details()
    if pid is None:
        return False
    return _pid_is_master(pid, ticks)


def stale_lock():
    """锁文件存在但不是活着的 powershell（中断残留/PID 复用），返回该 PID。"""
    pid, ticks = lock_details()
    if pid is None:
        return None
    return None if _pid_is_master(pid, ticks) else pid


def clear_stale_lock():
    """清理陈旧锁；返回被清理的 PID，没有陈旧锁返回 None。

    判定与删除之间 master.ps1 可能刚把陈旧锁换成自己的新锁（抢锁序列：
    读旧锁 → 删 → 写新锁），所以删除前重读一次内容，仍是不活的旧 PID 才删。
    """
    pid, ticks = lock_details()
    if pid is None or _pid_is_master(pid, ticks):
        return None
    try:
        content = LOCK_FILE.read_text(encoding="ascii").strip().split("|")[0]
        if content != str(pid):
            return None
        LOCK_FILE.unlink()
    except OSError:
        return None
    return pid


def run_state():
    """本轮运行快照（master.ps1 启动时写）：不是活着的本轮返回 None。

    判断只依赖快照里的 PID 与进程名：master 在推送通知前就释放了 master.lock，
    若强行要求锁在，会漏掉收尾前那段时间的「本轮生效」选择。上一轮遗留的快照
    因 PID 不存活而失效；锁属于别的 PID 时也判为过期（双保险）。
    """
    try:
        # utf-8-sig：master 用 Set-Content -Encoding UTF8 写，PS 5.1 会带 BOM
        state = json.loads(RUN_STATE_FILE.read_text(encoding="utf-8-sig"))
        pid = int(state.get("pid") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    if not isinstance(state, dict) or pid <= 0 or not _pid_is_master(pid):
        return None
    lock_pid, _ = lock_details()
    if lock_pid is not None and lock_pid != pid:
        return None
    return state


def shutdown_override():
    """本轮的一次性关机覆盖（GUI 写、master 收尾读完即删）；没有返回 None。"""
    try:
        data = json.loads(SHUTDOWN_OVERRIDE_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def set_shutdown_override(state, shutdown):
    """写「本轮是否关机」的覆盖，只影响 state 对应的这一轮。

    master 收尾时要求 pid / mode / time / run_start 四项全对才采信，所以四个
    字段必须一起写：残留文件、别的班次、手动运行都不会被误用。原子替换写入，
    master 不会读到半截 JSON。
    """
    payload = {
        "pid": int(state.get("pid") or 0),
        "mode": str(state.get("mode") or ""),
        "time": str(state.get("time") or ""),
        "run_start": str(state.get("started") or ""),
        "shutdown": bool(shutdown),
        "created": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    tmp = SHUTDOWN_OVERRIDE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, SHUTDOWN_OVERRIDE_FILE)
    return payload


def clear_shutdown_override():
    """清掉本轮覆盖（用户在询问里选「仅下次生效」时，把本轮还原成启动时设置）。"""
    try:
        SHUTDOWN_OVERRIDE_FILE.unlink()
    except FileNotFoundError:
        pass


def _launch_master(cfg, extra_args, script_name="master.ps1"):
    """启动 master.ps1 的 GUI 侧公共路径：extra_args 为运行模式参数。"""
    global _proc_ref
    master = Path(cfg["paths"]["script_dir"]) / script_name
    args = [
        pwsh_exe(), "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", str(master),
    ] + list(extra_args)
    debug_dir = SCRIPT_DIR / "debug"
    try:
        debug_dir.mkdir(parents=True, exist_ok=True)
        out_f = open(debug_dir / "master_gui_launch.log", "ab")
    except OSError:
        out_f = None
    p = subprocess.Popen(
        args,
        stdout=out_f if out_f is not None else subprocess.DEVNULL,
        stderr=subprocess.STDOUT if out_f is not None else subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW, cwd=str(SCRIPT_DIR),
    )
    _proc_ref = (p, out_f)
    return p


def start(cfg):
    """启动 master.ps1（GUI 触发，带 -NoShutdown），返回 Popen 对象。

    早期语法错误等 stderr 重定向到 debug\\master_gui_launch.log，
    否则无处可去、排障只能靠日志文件。
    """
    return _launch_master(cfg, ["-NoShutdown"])


def start_collect(cfg):
    """启动基建收菜：master.ps1 -InfrastCollect（手动按钮，同样不关机）。

    与常规挂机共用 master.lock，天然互斥；逐个已启用账号只收制造站/
    贸易站，master.ps1 负责备份并在结束恢复 MAA 配置。
    """
    return _launch_master(cfg, ["-InfrastCollect", "-NoShutdown"])


def start_account(cfg, account_id, *, collect=False):
    """手动执行一张账号卡片的任务，缺少单号入口时禁止回退到整轮。"""
    if not account_id or not account_id.strip():
        raise ValueError("缺少账号 ID")
    script_name = "run_account.ps1"
    if not (Path(cfg["paths"]["script_dir"]) / script_name).is_file():
        raise FileNotFoundError("脚本目录缺少 run_account.ps1，请同步更新控制台和脚本")
    args = ["-AccountId", account_id]
    if collect:
        args.append("-InfrastCollect")
    return _launch_master(cfg, args, script_name)


def start_switch(cfg, slot):
    """切换到指定账号后停下（不跑日常）：master.ps1 -SwitchTo <slot>。

    切号 + 登录校验完成即停，模拟器保持运行供手动游戏；同样带
    -NoShutdown（手动操作永不关机）。与常规挂机共用 master.lock 互斥。
    """
    return _launch_master(cfg, ["-SwitchTo", slot, "-NoShutdown"])


def start_switch_fast(cfg, slot):
    """快速启动指定账号：master.ps1 -SwitchTo <slot> -NoLoginCheck。

    只把槽位登录数据（token）推入游戏并启动，跳过更新等待与登录校验即停
    （账号卡片「快速启动」按钮）；模拟器保持运行供手动游戏，同样不关机。
    """
    return _launch_master(cfg, ["-SwitchTo", slot, "-NoLoginCheck", "-NoShutdown"])


def stop():
    """停止正在运行的挂机流程。

    1) taskkill /T /F 杀 master.ps1 进程树（MAA 由 master 拉起，同树一并
       终结；杀前复核锁里的 PID+启动时间，防止 PID 复用后误杀无关进程）
    2) 确认挂机确实在跑时才额外按镜像名兜底杀 MAA.exe（MAA 更新自动重启
       等场景可能脱离 master 进程树）——挂机没在跑时绝不碰 MAA，用户自己
       打开的 MAA 窗口不受影响
    3) shutdown /a 仅在停止前挂机锁确实被活着的 master 持有时调用：
       挂机没在跑就不碰关机计划（避免取消用户自己排定的关机）
    4) 清理残留锁文件（master.ps1 正常结束会自删，强杀后必残留）
    """
    pid, ticks = lock_details()
    was_running = pid is not None and _pid_is_master(pid, ticks)
    if was_running:
        _run(["taskkill", "/PID", str(pid), "/T", "/F"])
        # 兜底杀脱离 master 进程树的 MAA（更新自动重启等场景）。仅在挂机确实
        # 在跑时才按镜像名兜底：挂机没跑时绝不碰 MAA——用户自己打开的 MAA
        # 窗口、以及用户自己排定的关机（下面的 shutdown /a 同理）都不受影响
        if proc.process_running("MAA.exe"):
            _run(["taskkill", "/IM", "MAA.exe", "/F"])
        _run(["shutdown", "/a"])
    try:
        LOCK_FILE.unlink()
    except OSError:
        pass
    try:
        (LOCK_FILE.with_suffix(".lock.tmp")).unlink()
    except OSError:
        pass


# check_run_directly 的读取缓存：文件 (size, mtime) 未变时直接用上次结果。
# gui.new.json 由 MAA 运行/退出时回写，可能读到写了一半的 JSON——
# 解析失败时保留上次成功值，避免状态在「✓/✗/配置缺失」间抖动。
_rd_cache = {}


def _run_directly_state(path):
    """单个 gui.new.json 的 RunDirectly：True/False/None（缺失或解析失败）。"""
    path = Path(path)
    try:
        st = path.stat()
    except OSError:
        return None
    key = str(path)
    sig = (st.st_size, st.st_mtime)
    cached = _rd_cache.get(key)
    if cached is not None and cached[0] == sig:
        return cached[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        # 写了一半的文件：沿用上次成功值（无历史则 None）
        return cached[1] if cached is not None else None
    stack = [data]
    values = []
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "RunDirectly":
                    values.append(bool(v))
                elif isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(node, list):
            stack.extend(node)
    value = bool(values) and all(values)
    _rd_cache[key] = (sig, value)
    return value


def check_run_directly(cfg):
    """检查两套 MAA 配置的 RunDirectly 是否都为 true。

    记忆 maa-farm-setup：RunDirectly 必须 true，否则 MAA 启动后不自动跑任务、
    master.ps1 会一直等 maa_done.signal；仅在该账号长时间（默认 3 分钟）
    没有战斗/任务推进时判超时放弃。
    返回 {"official": bool|None, "bilibili": bool|None}，None = 配置缺失/读不了。
    结果按文件 (size, mtime) 缓存，5 秒轮询不再是全量 JSON 解析。
    """
    return {
        "official": _run_directly_state(
            Path(cfg["paths"]["maa_official_dir"]) / "config" / "gui.new.json"),
        "bilibili": _run_directly_state(
            Path(cfg["paths"]["maa_bilibili_dir"]) / "config" / "gui.new.json"),
    }
