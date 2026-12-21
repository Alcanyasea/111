# -*- coding: utf-8 -*-
r"""统一配置：项目根目录下的 config.json

GUI 与 PowerShell 脚本（master.ps1 / slot_switch.ps1 等）共享这份配置。
脚本顶部尝试读取，读不到（文件缺失或字段缺失）时回退到各自的默认值。
路径一律从模块位置向项目根推导（本文件位于 <根>\gui\），项目挪目录/
装到别的盘后仍然指向自己的 config.json，不再写死盘符。
"""
import json
import os
import re
import sys
import time
from copy import deepcopy
from datetime import datetime
from pathlib import Path

# 纯路径规则与班次命名放在插件公共目录，插件独立运行时也无需依赖 GUI；
# batch_name 两边必须同源，否则班次键对不上（界面上有、插件里查不到）。
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
from common import batch_name
from project_paths import relocate_project_paths
from core import secret

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = PROJECT_ROOT / "config.json"

# 最近一次 load() 的警告（配置损坏已备份等），由主窗口启动时弹出提示
LAST_LOAD_WARNING = ""
_LAST_LOADED_CFG = None


class ConfigLoadError(OSError):
    """无法安全加载配置；调用方必须停止启动，不能保存默认值覆盖原文件。"""


def schedule_batches(cfg):
    """当前配置里的班次名（按时间升序）；缺配置时回退 4点/16点。"""
    sched = (cfg.get("schedule") or {}) if isinstance(cfg, dict) else {}
    times = sched.get("times") if isinstance(sched.get("times"), list) else []
    order = []
    seen = set()
    for it in times:
        if not isinstance(it, dict):
            continue
        t = str(it.get("time", "")).strip()
        if t in seen or not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", t):
            continue
        seen.add(t)
        order.append((t, batch_name(t)))
    order.sort()
    return [name for _t, name in order] or ["4点", "16点"]


def default_base_schedule(layout="333", batches=None):
    """账号级「精确基建派驻」配置默认结构（与 plugins\base_schedule 一致）。

    layout 名称按「贸易站/制造站/发电站」顺序读：
    333 = 贸易3台/制造3台/发电3台；243 = 贸易2台/制造4台/发电3台（旧名423）。
    batches 每个班次各含 6 类设施：
        control    控制中枢 5 人（列表）
        meeting    会客室   2 人（列表）
        manufacture 制造站  3 人/台（每台 {product, operators}，台数随 layout；
                    product: Pure Gold 赤金 / Originium Shard 原石碎片 /
                    Battle Record 作战记录）
        trading    贸易站  3 人/台（每台 {product, operators}；
                    product: LMD 赤金订单 / Orundum 原石碎片订单）
        power      发电站  1 人/台（二维列表，固定 3 台）
        dormitory  干员休整宿舍 5 人/间（二维列表，固定 4 间，留空自动安排）
        office     办公室  1 人（列表）
        processing 加工站  1 人（列表，可选；留空时 MAA 在自定义模式下跳过加工站）
    每个批次还可带 fiammetta：{enable, target} —— 该批次是否在换班前先用菲亚梅塔
    恢复目标干员心情、恢复谁；一般由「导入排班文件」功能从计划 JSON 的
    Fiammetta 字段写入，也可以在配置窗口里按批次单独开关。
    drones      无人机（全局，每个批次都投放）：
        {room: manufacture/trading, index: 站号 1 起,
         enable: 是否启用, order: pre 换班前/post 换班后}
    """
    m = 4 if layout in ("423", "243") else 3
    t = 2 if layout in ("423", "243") else 3

    def batch():
        return {
            "control": [""] * 5,
            "meeting": [""] * 2,
            "manufacture": [
                {"product": "Pure Gold", "operators": [""] * 3} for _ in range(m)],
            "trading": [
                {"product": "LMD", "operators": [""] * 3} for _ in range(t)],
            "power": [[""] for _ in range(3)],
            "dormitory": [[""] * 5 for _ in range(4)],
            "office": [""],
            "processing": [""],
            "recycle": [""] * 2,
            "training": {"operatorsA": [], "operatorsB": []},
            "continue_training": False,
            # 菲亚梅塔心情恢复：按批次独立（换班前先恢复目标干员心情）
            "fiammetta": {"enable": False, "target": ""},
        }

    if not batches:
        batches = ["4点", "16点"]
    return {
        "enabled": False,
        "layout": layout,
        "drones": {
            "room": "manufacture",
            "index": 1,
            "enable": False,
            "order": "pre",
        },
        "batches": {b: batch() for b in batches},
    }


_MAA_DIR_RE = re.compile(r"MAA-v(\d+(?:\.\d+)*)-win-x64")


def detect_maa_official_dir(base=r"D:\软件\MAA"):
    """探测 base 下版本号最新的 MAA-v*-win-x64 目录（须含 MAA.exe）。

    MAA 版本更新是原地升级、目录名不变（见 core/maa_update.py 模块说明），
    目录名里的版本号只在首次安装时真实，因此默认值不能钉死具体版本——全新
    装机时装的是当时的最新版，写死旧版本号会指向不存在的目录。找不到返回
    None（调用方回退历史目录名占位，仅保持旧行为不变）。
    """
    try:
        entries = sorted(Path(base).iterdir())
    except OSError:
        return None
    best, best_ver = None, None
    for d in entries:
        m = _MAA_DIR_RE.fullmatch(d.name)
        if not m or not d.is_dir() or not (d / "MAA.exe").is_file():
            continue
        try:
            ver = tuple(int(x) for x in m.group(1).split("."))
        except ValueError:
            continue
        # 元组按位比较：(6,11) < (6,11,1)、(6,9) < (6,11)，位数不同也正确
        if best_ver is None or ver > best_ver:
            best, best_ver = d, ver
    return str(best) if best else None


# 官服 MAA 目录默认值：探测 D:\软件\MAA 下的 MAA-v*-win-x64 取版本号最新；
# 探测不到（MAA 未装/装在别处）回退历史目录名占位。config.json 里的
# paths.maa_official 永远优先，这里只决定「无配置文件」时的默认值
_maa_dir_default = detect_maa_official_dir() or r"D:\软件\MAA\MAA-v6.11.1-win-x64"

DEFAULTS = {
    "remote_revision": 0,
    "paths": {
        "maa_official": str(Path(_maa_dir_default) / "MAA.exe"),
        "maa_official_dir": _maa_dir_default,
        "maa_bilibili": r"D:\软件\MAA（b）\MAA.exe",
        "maa_bilibili_dir": r"D:\软件\MAA（b）",
        "adb": r"D:\软件\MuMu模拟器\MuMuPlayer\nx_main\adb.exe",
        "cli": r"D:\软件\MuMu模拟器\MuMuPlayer\nx_main\mumu-cli.exe",
        "device": "127.0.0.1:16384",
        "script_dir": str(PROJECT_ROOT / "scripts"),
        "log_file": str(PROJECT_ROOT / "scripts" / "master_log.txt"),
    },
    "timeouts": {
        "maa_min": 3,             # MAA 无战斗/任务进展判超时（分钟）；正常挂机不限制总时长
        "launch_wait_sec": 120,   # 模拟器启动等待上限（秒）
        "game_update_min": 90,    # 游戏更新检测最长等待（分钟）
        # 以下三项界面不展示，手改 config.json 或在这里调：
        # 模拟器画面冻结时 MAA 每秒仍在写日志，"无进展超时"永远等不到，
        # 改按 MAA 的 exec_times 判定同一子任务重复次数（点击类 200、加载等待类 600）。
        "maa_repeat_max": 200,
        "maa_repeat_wait_max": 600,
        # 单账号 MAA 硬上限（分钟）：进程活着+日志一直刷但跑不完时的最后兜底
        "maa_hard_max_min": 45,
        # 整轮总时长上限（分钟）：全部账号 + 失败重试的总预算，到点不再启动新账号
        "round_max_min": 180,
    },
    "accounts": [
        # 账号数组（顺序即运行顺序）。slot = scripts\accounts\<slot> 登录数据目录。
        # 默认为空：新机器首次打开控制台没有任何账号，用户在「账号管理」
        # 用几个加几个；master.ps1 对空账号数组会拒绝运行（防跑错号）。
        # 旧版 {official1: bool, ...} 对象形式由 _migrate_accounts() 自动迁移，
        # 迁移结果仍保留官服1/官服2/B服三个历史账号。
        # base_schedule_presets = 该账号专属的基建排班预设（账号之间不互通）
    ],
    "behavior": {
        "close_emulator": True,   # 完成后关模拟器
        # 旧开关：更新等待自 v1.3.2 起内置于 login_check（始终开启），仅保留
        # 键位兼容旧配置文件，界面已不再展示与写入
        "wait_game_update": True,
        # 旧版早晚班关机开关（新格式迁移进 schedule.times 后不再使用，仅兼容回退）
        "morning_shutdown": True,
        "evening_shutdown": False,
    },
    "schedule": {
        "times": [
            # accounts = 该班次要跑的账号 id 列表；空/缺失 = 全部（含以后新增的号）
            {"time": "04:00", "enabled": True, "shutdown": True, "accounts": []},
            {"time": "16:00", "enabled": True, "shutdown": False, "accounts": []},
        ],
        # 基建收菜的每日定时（独立计划任务 MAA_基建收菜，跑 master.ps1
        # -InfrastCollect）：每项 {"time", "enabled", "shutdown"}；空 = 未启用
        # 定时收菜（与 times 不同，不需要兜底默认时间）
        "collect_times": [],
    },
    "maa_update": {
        "use_vpn": True,   # 更新前启动 Clash、全部结束后关闭（更新前已开着则复用）
        "vpn_exe": r"D:\软件\Flclash\clash-verge.exe",  # Clash Verge Rev 主程序
        "proxy_port": 7897,  # Clash 混合端口（verge.yaml verge_mixed_port）
        "timeout_min": 15,   # 单套 MAA 更新（下载+安装）等待上限
    },
    "cleanup": {
        "auto": True,          # 自动清理开关（控制台运行期间定期清理）
        "interval_days": 7,    # 自动清理间隔（天）
        "last_run": "",        # 上次清理时间 "YYYY-MM-DD HH:MM"，空 = 从未清理
    },
    "notify": {
        "enabled": False,      # 挂机结束后推送到手机（只推失败：每个失败账号一条）
        "on_success": False,   # 成功也推送（全部号成功发一条极简汇总；默认关闭）
        "provider": "serverchan",  # serverchan / pushplus / wecom
        "key": "",             # SendKey / PushPlus token / 企业微信 webhook key
    },
    "appearance": {
        "theme": "light",      # 界面主题：light 明亮 / dark 暗夜
        # 配色方案（与明暗组合）：github / catppuccin / everforest / nord /
        # tokyonight；合法值见 gui/theme.py 的 PALETTES，非法值由 load() 回退默认
        "palette": "github",
    },
}


def _deep_merge(base, override):
    """override 深合并进 base（base 为默认结构，override 是用户文件内容）。"""
    out = deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _migrate_accounts(cfg):
    """旧版 accounts 布尔对象 → 新版账号数组（保留启用状态与顺序）。

    数组形式则补齐缺失字段。GUI 保存后 config.json 即为数组格式；
    master.ps1 只认数组格式（槽位切号），非数组时拒绝运行。
    """
    accs = cfg.get("accounts")
    if isinstance(accs, dict):
        cfg["accounts"] = [
            {"id": "official1", "label": "官服 1", "server": "official",
             "enabled": bool(accs.get("official1", True)), "slot": "official_1",
             "username": "", "password": ""},
            {"id": "official2", "label": "官服 2", "server": "official",
             "enabled": bool(accs.get("official2", True)), "slot": "official_2",
             "username": "", "password": ""},
            {"id": "bilibili", "label": "B 服", "server": "bilibili",
             "enabled": bool(accs.get("bilibili", True)), "slot": "bilibili_1",
             "username": "", "password": ""},
        ]
    if isinstance(cfg.get("accounts"), list):
        for i, a in enumerate(cfg["accounts"]):
            if not isinstance(a, dict):
                cfg["accounts"][i] = {"label": str(a), "enabled": True}
                a = cfg["accounts"][i]
            a.setdefault("id", a.get("label") or ("acc%d" % (i + 1)))
            a.setdefault("label", a["id"])
            a.setdefault("server", "official")
            a.setdefault("enabled", True)
            a.setdefault("slot", "")
            a.setdefault("username", "")
            a.setdefault("password", "")
            # 第二理智作战候选关卡（对应 MAA StagePlan 列表；空 = 跟随 MAA 原设置。
            # 1-7 固定保底：保存/写入 MAA 时自动去重并排在最后）
            if not isinstance(a.get("second_fight_plan"), list):
                legacy = a.pop("second_fight_stage", None)
                if isinstance(legacy, list):
                    plan = [str(x).strip() for x in legacy if str(x).strip()]
                elif isinstance(legacy, str) and legacy.strip():
                    plan = [legacy.strip()]
                else:
                    plan = []
                a["second_fight_plan"] = plan
            a.setdefault("second_fight_use_optional", True)
            # 该账号专属的基建排班预设（账号之间不互通）；缺失 → []
            a.setdefault("base_schedule_presets", [])
            # 干员资料导出已改为账号详情里的「导出干员资料」按钮（逐号即时导出），
            # 旧版账号级 export_enabled 开关字段就此移除
            a.pop("export_enabled", None)
            # 精确基建（base_schedule）。菲亚梅塔心情恢复是其中「按批次」的一项：
            # base_schedule.batches[<批次>].fiammetta = {"enable", "target"}
            # 旧版曾写在账号级 a["fiammetta"] 或精确基建全局 bs["fiammetta"]，
            # 这里迁移到各批次并删掉旧字段。
            if not isinstance(a.get("base_schedule"), dict):
                a["base_schedule"] = default_base_schedule()
            bs = a["base_schedule"]
            legacy_fia = a.pop("fiammetta", None)
            global_fia = bs.pop("fiammetta", None)
            if not isinstance(legacy_fia, dict):
                legacy_fia = global_fia
            if isinstance(legacy_fia, dict):
                legacy_target = str(legacy_fia.get("target") or "").strip()
                if legacy_target:
                    for batch in (bs.get("batches") or {}).values():
                        if (isinstance(batch, dict)
                                and not isinstance(batch.get("fiammetta"), dict)):
                            batch["fiammetta"] = {
                                "enable": bool(legacy_fia.get("enabled")),
                                "target": legacy_target,
                            }


def _norm_collect_times(sched):
    """规范化 schedule.collect_times（基建收菜定时）。

    每项 {"time": "HH:MM", "enabled": bool, "shutdown": bool}（shutdown =
    该时间点收菜结束后自动关机，与挂机班次的关机开关同义）；无效条目剔除，
    缺失/非列表 → []（收菜定时默认关闭，不像 times 那样回退默认时间——
    没有就是没启用）。
    """
    items = sched.get("collect_times")
    collects = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        t = str(it.get("time", "")).strip()
        if re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", t):
            collects.append({"time": t, "enabled": bool(it.get("enabled", True)),
                             "shutdown": bool(it.get("shutdown", False))})
    sched["collect_times"] = collects


def _migrate_schedule(cfg):
    """旧版 schedule.morning/evening → schedule.times 列表，并规范化每项字段。

    times 每项：{"time": "HH:MM", "enabled": bool, "shutdown": bool}。
    shutdown 从旧 behavior.morning_shutdown / evening_shutdown 迁移。
    collect_times（基建收菜定时）一并规范化，缺失 → []。
    """
    sched = cfg.get("schedule")
    if not isinstance(sched, dict):
        cfg["schedule"] = deepcopy(DEFAULTS["schedule"])
        return

    # 旧格式优先：morning/evening 存在时按它重建
    old = []
    for key, tkey, def_shutdown in (
        ("morning", "morning_shutdown", True),
        ("evening", "evening_shutdown", False),
    ):
        item = sched.get(key)
        if isinstance(item, dict):
            t = str(item.get("time", "")).strip()
            if re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", t):
                old.append({
                    "time": t,
                    "enabled": bool(item.get("enabled", True)),
                    "shutdown": bool((cfg.get("behavior") or {}).get(tkey, def_shutdown)),
                })
    if old:
        sched["times"] = old
        sched.pop("morning", None)
        sched.pop("evening", None)
        _norm_collect_times(sched)
        return

    # 新格式：规范化 times 列表（accounts = 班次账号 id 列表，空/缺失 = 全部）
    times = []
    for it in sched.get("times") if isinstance(sched.get("times"), list) else []:
        if not isinstance(it, dict):
            continue
        t = str(it.get("time", "")).strip()
        if re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", t):
            entry = {
                "time": t,
                "enabled": bool(it.get("enabled", True)),
                "shutdown": bool(it.get("shutdown", False)),
            }
            accs = it.get("accounts")
            if isinstance(accs, list):
                entry["accounts"] = [str(x) for x in accs if str(x).strip()]
            times.append(entry)
    if not times and sched.get("times") != []:
        times = deepcopy(DEFAULTS["schedule"]["times"])
    sched["times"] = times
    sched.pop("morning", None)
    sched.pop("evening", None)
    _norm_collect_times(sched)

def _migrate_global_presets(cfg):
    """初版把基建排班预设存在配置顶层、所有账号共享；现为每个账号独立（不互通）。

    旧顶层列表复制为每个账号的独立副本（之后各改各的互不影响），顶层键删除。
    只在账号还没有自己的预设时复制，避免覆盖已有数据。
    """
    legacy = cfg.pop("base_schedule_presets", None)
    if not (isinstance(legacy, list) and legacy):
        return
    for a in cfg.get("accounts") or []:
        if isinstance(a, dict) and not a.get("base_schedule_presets"):
            a["base_schedule_presets"] = deepcopy(legacy)


def _norm_base_schedule_presets(acc):
    """规范化单个账号的 base_schedule_presets（该账号专属的基建排班预设）。

    每项 {"name": 预设名, "schedule": {...}}；无效条目（空名/非对象）剔除、
    重名保留首个（下拉里同名会歧义）、schedule 非对象置空 dict（应用时按
    当前账号批次补齐）。缺失/非列表 → []。
    """
    items = acc.get("base_schedule_presets")
    out, seen = [], set()
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        sched = it.get("schedule")
        out.append({
            "name": name,
            "schedule": deepcopy(sched) if isinstance(sched, dict) else {},
        })
    acc["base_schedule_presets"] = out


def _norm_appearance(cfg):
    """规范化 appearance：配色方案非法（手改/降级）时回退默认配色。"""
    import theme
    appearance = cfg.get("appearance")
    if not isinstance(appearance, dict):
        cfg["appearance"] = deepcopy(DEFAULTS["appearance"])
        return
    if appearance.get("palette") not in theme.PALETTES:
        appearance["palette"] = theme.DEFAULT_PALETTE


def load() -> dict:
    """读取配置；文件缺失/损坏/字段缺失时用默认值补齐。

    配置损坏（JSON 解析失败）时先把原文件改名备份为
    config.json.corrupt-<时间戳> 再回退默认值：后续任何一次 save() 都会
    整份覆盖 config.json，没有备份的话账号数据（含槽位、账密）就没了。
    """
    global LAST_LOAD_WARNING, _LAST_LOADED_CFG
    LAST_LOAD_WARNING = ""
    cfg = relocate_project_paths(deepcopy(DEFAULTS), CONFIG_PATH)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError("配置根节点必须是对象")
        cfg = _deep_merge(cfg, relocate_project_paths(raw, CONFIG_PATH))
    except FileNotFoundError:
        pass  # 首次使用尚无配置，可以使用默认值。
    except (ValueError, UnicodeError) as exc:
        backup = CONFIG_PATH.with_name(
            "config.json.corrupt-%s" % datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
        try:
            CONFIG_PATH.replace(backup)
        except OSError as backup_error:
            raise ConfigLoadError(
                "配置损坏且无法备份，已停止启动以保护原文件。\n"
                "请解除文件占用或检查访问权限后重启控制台。\n%s" % CONFIG_PATH
            ) from backup_error
        LAST_LOAD_WARNING = (
            "config.json 解析失败（%s），已备份为 %s 并使用默认配置启动。\n"
            "原文件里的账号列表可在备份文件中找回。" % (exc, backup.name))
    except OSError as exc:
        raise ConfigLoadError(
            "无法读取配置，已停止启动以避免覆盖账号和设置。\n"
            "请解除文件占用或检查访问权限后重启控制台。\n%s" % CONFIG_PATH
        ) from exc
    _migrate_accounts(cfg)
    _migrate_schedule(cfg)
    _migrate_global_presets(cfg)
    for a in cfg.get("accounts") or []:
        if isinstance(a, dict):
            _norm_base_schedule_presets(a)
    _norm_appearance(cfg)
    _LAST_LOADED_CFG = deepcopy(cfg)
    return cfg


def _seal_passwords(cfg):
    """写盘副本里的密码统一转 DPAPI 密文（实现见 core/secret.py）。

    返回深拷贝，不改调用方内存里的值。
    """
    return secret.seal_account_passwords(deepcopy(cfg))


_MISSING = object()


def _merge_concurrent(base, local, disk, key=None):
    """Three-way merge of GUI edits with a newer on-disk config.

    Deletions win when both sides started with a value: a remote delete must not
    be resurrected by an open GUI, and a local delete must not be undone by a
    remote edit. Values added independently on either side are preserved.
    """
    if local is _MISSING and disk is _MISSING:
        return _MISSING
    if local is _MISSING:
        return deepcopy(disk) if base is _MISSING else _MISSING
    if disk is _MISSING:
        return deepcopy(local) if base is _MISSING else _MISSING
    if local == base:
        return deepcopy(disk)
    if disk == base:
        return deepcopy(local)
    if key == "accounts" and all(isinstance(v, list) for v in (base, local, disk) if v is not _MISSING):
        return _merge_account_lists(base, local, disk)
    if isinstance(local, dict) and isinstance(disk, dict) and (base is _MISSING or isinstance(base, dict)):
        base_dict = {} if base is _MISSING else base
        out = {}
        for name in set(base_dict) | set(local) | set(disk):
            merged = _merge_concurrent(
                base_dict.get(name, _MISSING),
                local.get(name, _MISSING),
                disk.get(name, _MISSING),
                name)
            if merged is not _MISSING:
                out[name] = merged
        return out
    # Conflicting scalar/list edits: the user's currently open form wins.
    return deepcopy(local)


def _merge_account_lists(base, local, disk):
    """Merge accounts by id, keeping deletion semantics and object identity stable."""
    if not (isinstance(local, list) and isinstance(disk, list)):
        return deepcopy(local)
    base_items = base if isinstance(base, list) else []

    def by_id(items):
        return {str(item.get("id")): item for item in items
                if isinstance(item, dict) and item.get("id") is not None}

    base_map, local_map, disk_map = by_id(base_items), by_id(local), by_id(disk)
    order = list(local_map)
    order += [account_id for account_id in disk_map if account_id not in local_map]
    out = []
    for account_id in order:
        in_base = account_id in base_map
        left = local_map.get(account_id, _MISSING)
        right = disk_map.get(account_id, _MISSING)
        if left is _MISSING and in_base:
            continue  # deleted in the open GUI
        if right is _MISSING and in_base:
            continue  # remote deletion wins over a local edit
        if left is _MISSING:
            out.append(deepcopy(right))  # new on disk
            continue
        if right is _MISSING:
            out.append(deepcopy(left))  # added locally
            continue
        merged = _merge_concurrent(base_map.get(account_id, _MISSING), left, right, "account")
        if merged is not _MISSING:
            out.append(merged)
    return out


def _apply_merged_in_place(target, merged, key=None):
    """Apply merge result without replacing live account objects held by pages."""
    if isinstance(target, dict) and isinstance(merged, dict):
        for name in list(target):
            if name not in merged:
                del target[name]
        for name, value in merged.items():
            if name in target and isinstance(target[name], dict) and isinstance(value, dict):
                _apply_merged_in_place(target[name], value, name)
            elif name == "accounts" and isinstance(value, list) and isinstance(target.get(name), list):
                old = {str(item.get("id")): item for item in target[name]
                       if isinstance(item, dict) and item.get("id") is not None}
                accounts = []
                for item in value:
                    account_id = str(item.get("id")) if isinstance(item, dict) and item.get("id") is not None else None
                    current = old.get(account_id)
                    if isinstance(current, dict) and isinstance(item, dict):
                        _apply_merged_in_place(current, item, "account")
                        accounts.append(current)
                    else:
                        accounts.append(deepcopy(item))
                target[name][:] = accounts
            else:
                target[name] = deepcopy(value)
        return
    if isinstance(target, list) and isinstance(merged, list):
        target[:] = deepcopy(merged)


def save(cfg: dict):
    """原子写入（临时文件 + 替换），UTF-8 无 BOM，中文不转义。

    写盘前把账号密码转成 DPAPI 密文（仅当前 Windows 用户可解密）。旧版明文
    配置在下一次保存时自动迁移；解密失败的值由 GUI 保留原密文，不会被覆盖。

    若磁盘版本已被 Telegram/Agent 更新，先做三方合并再重试，避免整份旧快照
    覆盖远程修改。临时文件名带进程 ID；最终失败仍抛出（静默丢配置更危险）。
    """
    data = _seal_passwords(cfg)
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    global _LAST_LOADED_CFG
    try:
        from core.remote_revision import ConfigRevisionConflict, save_cfg
    except ImportError:
        _save_atomic(data)
        _LAST_LOADED_CFG = deepcopy(cfg)
        return
    base = _LAST_LOADED_CFG
    for attempt in range(3):
        try:
            save_cfg(CONFIG_PATH, cfg)
            _LAST_LOADED_CFG = deepcopy(cfg)
            return
        except ConfigRevisionConflict:
            if base is None:
                raise
            with CONFIG_PATH.open("r", encoding="utf-8") as f:
                disk = json.load(f)
            merged = _merge_concurrent(base, cfg, disk)
            if merged is _MISSING:
                raise
            _apply_merged_in_place(cfg, merged)
            base = disk
            if attempt == 2:
                raise


def _save_atomic(cfg):
    tmp = CONFIG_PATH.with_suffix(".json.tmp-%d" % os.getpid())
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    for attempt in range(3):
        try:
            os.replace(tmp, CONFIG_PATH)
            return
        except OSError:
            if attempt == 2:
                try: os.unlink(tmp)
                except OSError: pass
                raise
            time.sleep(0.15)
