# 优化清单

> 用途：记录待优化项、已验证结论和踩过的坑，供后续迭代参考。
> 约定：每条尽量写清「现象 → 原因 → 建议 → 怎么验收」，避免凭猜测改动。
> 最近更新：2026-11-04（v2.1.4 之后：密码 DPAPI 加密与明文配置自动迁移）

---

## 一、当前状态（事实基线）

| 项目 | 状态 | 证据 |
|---|---|---|
| 单元测试 | 273 项全绿 | `gui\.venv\Scripts\python.exe -m unittest discover -s tests -t .` |
| Python 运行时 | 3.12.10（与 CI 一致） | `gui\.venv\pyvenv.cfg`；旧 3.14rc3 环境备份已于 2026-11-05 删除 |
| GUI 自检 | 通过 | `python gui/main.py --smoke` → `SMOKE OK` |
| 切号链路 | 真机通过 | 2026-11-03 01:53，`-SwitchTo official_1 -NoLoginCheck`，停游戏→推 3 文件→启动→uid 校验，7.5 秒 |
| 失败现场归档 | 真机命中 2 次 | `run_history\20261103_015956\official_1\`、`run_history\20261103_023212\official_1\`，日志含 `[证据] 登录校验 失败现场已归档（2 个文件）` |
| 屏幕识别 | 正常 | `vision.py --image ... --ops ...`，0.67 秒识别出截图全部文字 |
| **收菜全链路** | **已验证** | 2026-11-04 用户确认真机跑通（AI 侧沙箱限制只影响自动验证，见第四节） |

---

## 二、P0：收菜链路真机验证（2026-11-04 已完成）

**结论（2026-11-04）**：已在正常桌面环境按下方标准跑通（用户确认）。此前 AI 沙箱拦截
`sc.exe` 导致无头模拟器的问题只影响自动验证，见第四节；该类验证仍需人工执行。

**验收标准**：

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File D:\1\scripts\master.ps1 -InfrastCollect -NoShutdown
```

- 4 个账号全部 `[OK]`
- 结束出现 `ALL ACCOUNTS COMPLETED SUCCESSFULLY`
- `scripts\run_history\run_<时间戳>.json` 中 `mode=collect`、`failed=0`
- 日志中每个号都有 `[基建收菜] OK` 与「Current 已切回 Default」

---

## 三、P1：可靠性与运维

### 3.1 日志出现双时间戳

**现象**：

```
2026-11-02 22:16:12 -   2026-11-02 22:16:12 -   [Refresh] slot 'bilibili_1' updated
```

**原因**：子脚本（`refresh_slot.ps1` / `slot_switch.ps1`）自己的输出已带时间戳，`Run-Switch` 逐行读取后用 `Log` 又包了一层。

**建议**：`master_process.ps1` 的读取循环里判断行首是否已匹配 `^\d{2}:\d{2}:\d{2}\s`，已带时间戳就不再前缀；或统一让子脚本只输出纯文本。

**验收**：任意一次运行的日志中，`[Switch]` / `[Refresh]` 行只有一个时间戳。

**结论（2026-11-03）**：已采用。主控移除子脚本输出行首的完整日期或 `HH:mm:ss` 时间戳，再统一使用原有 `Log` 落盘；每行仍保留 GUI 要求的完整日期与主控记录时刻，普通正文和 stderr 标记保持不变。回拉脚本增加 `-NoLogFile`，由主控调用时启用，避免脚本自身再写一份日志。

### 3.2 失败现场归档的容量没有上限

**现状**：每个失败号最多归档 3 个文件，跟着运行历史保留 60 天 / 最多 400 轮。

**估算**：单张截图约 300 KB，最坏情况（每轮 4 个号全失败）约 3.6 MB/轮，60 天按每天 2 轮算约 430 MB。目前已有 2 个证据目录（`20261103_015956`、`20261103_023212`），量级还很小。

**建议**：给 `run_history` 下的证据目录加总容量上限（例如 200 MB，超了先删最老的），或在 GUI 运行历史页显示「证据占用」并支持一键清理。

**验收**：构造 60 天历史后，证据目录总量不超过上限。

**结论（2026-11-04）**：已采用。主控每轮写完 `run_*.json` 后统计 `run_history` 下
`<yyyyMMdd_HHmmss>` 目录总量，超过上限（默认 200MB，`config.cleanup.evidence_limit_mb`
可覆盖）就从最老的轮次删起；只删证据目录，历史 JSON 与统计不受影响，当前轮不删。
GUI「运行历史」工具栏显示实时占用并可单独「清空失败现场」；「清空历史」现在会连带
删除证据目录（此前只删 JSON，证据会变成孤儿熬到 60 天兜底）。
验收方式：`tests/test_history_evidence.py` 用假目录构造超限场景，断言最老被删、
总量 ≤ 上限、`run_*.json` 数量不变、保留当前轮。

### 3.3 运行历史没有趋势视图

**现状**：238 个 JSON 里已有逐号耗时、成败、失败步骤，但只能一轮一轮看。

**建议**：在「运行历史」页顶部加一个近 30 天的成功率 / 平均耗时折线（纯前端，数据现成）。哪个号在悄悄变慢，一眼能看出来。

### 3.4 密码明文

**现状**：`config.json` 里账号密码明文；登录时通过 `adb input text` 传递，进程命令行可见。

**建议**：用 Windows DPAPI（`ProtectedData.Protect`，CurrentUser 范围）加密存储，运行时解密。改动集中在 `gui/config.py` 的读写和 `login_device_lib.ps1` 的取用。

**注意**：会导致旧配置需要一次性迁移，迁移失败要能回退到明文读取。

**结论（2026-11-04）**：已采用。`gui/core/secret.py` 封装 CryptProtectData /
CryptUnprotectData（ctypes，无新依赖），密码存为 `dpapi:<base64>`；`config.save()`
写盘前把明文转密文（深拷贝，不改调用方内存），无前缀的旧明文按原样读取、下次保存
自动迁移；GUI 账号对话框显示时解密，解不开则留空并提示重填，且保存时保留原密文，
不会被空串覆盖。PowerShell 侧 `scripts/secret_lib.ps1` 用同一套 API 解密
（`login_check.ps1` 调用），解不开时按「没配密码」走人工登录并写日志，不拿空密码
重试。已知边界：捕获登录仍用进程环境变量传密码（读完即清），DPAPI 只解决落盘明文；
密文绑定 Windows 用户，换机/重装/换用户需重填。验收：`tests/test_secret.py`
（Python↔PowerShell 双向互认）、`tests/test_config.py::SealPasswordTest`、
`tests/test_accounts_password.py`。

---

### 3.5 MAA 原地打转骗过超时判定，整轮无法收尾

**现象（2026-11-24 04:00 班）**：号1「源」、号2「秋雨」各 16 分钟正常完成；号3「A」在
04:36 开始基建换班，04:42:59 起 MuMu 的截图/输入通道卡死（画面不再更新、点击不生效），
MAA 连续执行 5 次 `action: Stop` 后重新进基建，卡在"点右上角基建入口"上，`exec_times`
一路涨到 **15127 次**（09:24）。整轮从 04:34 卡到 09:26 共约 4 小时 50 分：模拟器没关、
电脑没关机、运行历史没写、`master.lock` 一直被占，10:00 收菜与 16:00 班次都会被挡掉。
04:50:18 MuMu 虚拟电源触发 Android 软重启（`powerbtnd_started`），游戏被 `passiveCloseApp`
关掉、前台变成 Lawnchair 桌面，但截图通道没恢复，MAA 继续对着同一帧空转。

**原因**：`Wait-MAADone` 判"有进展"的依据是日志里出现新的 `SubTask/TaskChain` 回调；
死循环每秒都在写 `SubTaskStart/SubTaskCompleted`，`LastActivity` 每秒刷新，而 MAA 进程
又一直活着（`deadCount=0`），"180 秒无进展"两个条件同时不成立，永远等不到超时。
更深一层：MAA 的截图接口在画面冻结后仍以 4ms 返回**同一张旧帧**，MAA 无从分辨，
它的 `Entry` 任务 `max_times` 是 2147483647，无限重试属于"正常行为"。
关模拟器与关机又都排在整轮跑完之后，卡住就一个都到不了。

**建议**：不依赖"日志有没有输出"，改看 MAA 自己的 `exec_times` 累计次数；再补单账号
硬上限与整轮总时长上限，保证收尾一定执行。

**验收**：`tests/test_master_maa.py::MaaRepeatGuardTest` 6 项——点击类 200 次判失败、
199 次不误判、加载等待类 500 次不误判、700 次判失败、硬上限触发、硬上限不抢占正常完成。

**结论（2026-11-24）**：已采用。`Read-MaaLogProgress` 解析 `exec_times`，按 `action` 分类
（`DoNothing`/`JustReturn` 算等待、其余算点击）——点击类 200 次、等待类 600 次即返回
`repeat`。分类必须看 `action` 而不是任务名：`PRTS1`（战斗开始检测）是每 5 秒一次的
`DoNothing` 轮询，正常峰值 90 次，按点击类的 200 次会误伤。`Wait-MAADone` 增加单账号
硬上限（默认 45 分钟，且不小于「无进展超时」的 2 倍，避免用户调大 `maa_min` 后被硬上限
提前切断）返回 `hard-timeout`。两种状态都按失败处理（`RetryAllowed` 为真），进入失败号
重试，重试后仍失败则推送通知并按班次关机。另加**整轮总时长上限**（`$maaRoundLimitSec`，
默认 180 分钟）：到点后首跑不再启动新账号、重试直接跳过剩余号（保留首跑失败原因），
然后按班次收尾——把"4 号 × 2 轮 × 45 分钟 = 最坏 6 小时"压到 3 小时以内。阈值可用
`config.timeouts.maa_repeat_max` / `maa_repeat_wait_max` / `maa_hard_max_min` /
`round_max_min` 覆盖。
**无法保证的部分**：MuMu 内部为什么会卡死（Android 侧未留 logcat/tombstone）无法确诊，
脚本只能保证"卡住后能收口"，不能预防卡死本身。

### 3.6 MAA 进程中断被判「结果待确认」，不自动重跑

**现象（2026-11-26 10:00 收菜）**：号1「源」的 MAA 跑了 2.5 分钟后返回 `interrupted`，
被记为 `unknown`（结果待确认）：不进入失败重试，只推送一条「为避免重复操作，本账号
不自动重跑」，汇总里 `Failed: 0`；其余 3 个号正常，用户只能手动补跑（12:28 补跑成功）。
此前 11-22 的「A」「B 服」、11-23 的「秋雨」同样只标了待确认、没有自动重跑。

**原因**：旧策略担心中断前已执行过部分任务、重跑等于重复操作，所以把 `log-error` /
`interrupted` 单列为 `unknown` 并令 `RetryAllowed` 为假；通知、汇总、弹窗、历史、关机
原因里各有一套「待确认」分支。

**决定（2026-11-26，用户）**：取消「结果待确认」——只要被打断就重试，不用管是否重复
（接受中断前已跑过部分任务时重跑带来的重复操作）。

**结论（2026-11-26）**：已采用。`New-AccountResult` 去掉 `-Unknown`，结果只剩
`success` / `warning` / `failed`，不成功即可重试；`interrupted`、`log-error` 与其它失败
一样走整轮结束后的失败号重试（翻身推「重试成功」并带首跑死因，仍失败推「重试后仍
失败」）。主控汇总、通知、弹窗、关机原因里的待确认分支全部移除，失败原因改为
「MAA 进程中断」「MAA 完成后日志不可读」。运行历史 JSON 的 `unknown` 字段保留（新记录
恒为 0），旧记录在控制台里的展示不变；`master_maa.ps1` 的 `interrupted` 判定本身未改。
**验收**：`tests/test_master_entry.py`（中断后重跑、按失败/重试成功推送、弹窗标失败、
全程无「待确认」）、`tests/test_master_pipeline.py::test_every_maa_failure_is_eligible_for_retry`
（任何 MAA 失败状态都可重试，防止再出现不重试的特例）、
`tests/test_run_outcomes.py::test_serialized_history_counts_interruption_as_retryable_failure`。
GUI 运行时全量 554 项通过（改动前基线 551 项全绿）。

## 四、环境事故记录（2026-11-03，避免重复踩）

### 4.1 现象

- 跑 `master.ps1` 后模拟器窗口不出现，任务管理器里只有 `MuMuVMMHeadless.exe`，没有 `MuMuNxDevice.exe`
- `adb shell dumpsys display | grep -c DisplayDeviceInfo` 返回 **3**（正常应为 1），多出两个 `mumuscreen007/008` 的 HDMI 虚拟屏
- 启动游戏后，`screencap` 抓到的永远是桌面，但游戏进程存活、`mCurrentFocus` 指向游戏窗口
- 登录校验因此每轮空转 240 秒后超时

### 4.2 原因

AI 工具的执行沙箱有程序黑名单，会拦截 `sc.exe`：

```
PROGRAM BLOCKED BY SECURITY POLICY - sc.exe (C:\WINDOWS\SYSTEM32\sc.exe)
```

`mumu-cli control launch` 启动虚拟机时依赖它，被拦后模拟器退化为无头实例。无头实例的渲染路径会创建虚拟 HDMI 屏，游戏画面不在 display 0 上。

### 4.3 判断方法

```powershell
Get-Process | Where-Object { $_.ProcessName -like "*MuMu*" }
```

- 有 `MuMuNxDevice.exe` → 正常（带设备窗口）
- 只有 `MuMuVMMHeadless.exe` → 无头实例，画面抓不到

### 4.4 恢复方法

1. 结束所有 MuMu 进程（保留 `MuMuRemoteService` / `MuMuRemoteBackend` / `MumuRemoteHealthd` 三个系统服务）
2. 双击或启动 `MuMuNxMain.exe`，**等窗口稳定驻留 40 秒以上**
3. 再让模拟器启动设备（界面点「启动」，或 `mumu-cli control -v 0 launch`）
4. 确认 `dumpsys display` 只返回 1 个 DisplayDeviceInfo

### 4.5 教训

**不要用 AI 工具直接执行会启动模拟器的脚本**（`master.ps1`）。需要真机验证时，由人在控制台手动启动，AI 只读日志和运行历史。

### 4.6 本次会话动过的系统设置

- `renderer_mode`：曾从 `vk` 改为 `dx` 用于排查，**已改回 `vk`**
- 其余模拟器设置未改动

---

## 五、P2：架构与配置

### 5.1 config 有三套读取、九处默认值

| 位置 | 职责 |
|---|---|
| `gui/config.py` | 默认值 + 迁移 + 保存 |
| `plugins/common.py` | 插件读取 |
| `scripts/config_lib.ps1` | PS 侧读取 |

另外 `127.0.0.1:16384` 在 7 个 PS 脚本里各硬编码一遍（`slot_switch` / `login_check` / `login_check_bilibili` / `capture_account` / `refresh_slot` / `master_lib` / `switch_server`；两个 `switch_to_*` 已合并为兼容入口，不再各自复制）。

**风险**：改默认值或加字段时漏一处，就是「只在某个班次炸」的 bug。

**建议**：以 `config.example.json` 作为唯一 schema 真相，GUI 保存时按它校验，PS 侧只读不设默认值。

### 5.2 PowerShell 测试的覆盖边界

`tests/ps_harness.py` 用 AST 只抽取函数定义来测试，跨文件的**作用域依赖**测不出来。

本次已踩过一次：`Save-FailureEvidence` 最初放在 `master_history.ps1`，而 `test_master_entry.py` 只加载 pipeline，5 个用例直接红。

**建议**：新增 PS 函数时，默认放在调用方所在文件；跨文件依赖要在文件头注释里写明「依赖哪个文件先 dot-source」。

### 5.3 归档函数的隐式状态

`Save-FailureEvidence` 通过 `$script:EvidenceSlot` / `$script:EvidenceServer` 获取当前账号，由 `Invoke-AccountRun` 开头写入。

**取舍**：这样避免了改 6 处失败分支的调用签名，但隐式状态对后续维护不友好。

**建议**：如果以后 pipeline 结构再变，改为显式传参（`New-AccountResult ... -Slot $slot -Server $server`）。

### 5.4 运行历史目录名与记录时间的耦合

`gui/pages/history.py` 的 `_evidence_dir()` 用记录里的 `start` 推出目录名（`%Y%m%d_%H%M%S`），依赖它和 `master_lib.ps1` 的 `$runStamp` 同源。

**风险**：任何一方改了时间格式，按钮就会静默消失。

**建议**：在 `run_*.json` 里显式写入 `stamp` 字段，前端直接读，不再反推。

**结论（2026-11-03）**：已采用。新记录写入 `stamp`，历史页优先读取；旧记录继续从 `start` 回退推导。

---

## 六、P3：体验与大工程

- **README 拆分**：40 KB 单文件，建议拆成 `docs/架构.md`、`docs/排班.md`、`docs/故障排查.md`，README 只留索引。
- **并行跑号**：4 个号串行，收菜约 16 分钟、日常更久。MAA 支持多开，理论上双模拟器实例可减半，但切号机制建立在「单设备、单 ADB、单 MAA 配置」上，等于重做一半调度层。**除非每天真的在等这十几分钟，否则不建议动。**
- **控制台自身版本检查**：MAA 有更新检查，控制台没有。

---

## 七、待办速查

- [ ] P0 收菜全链路真机验证（正常桌面环境）
- [x] P1.1 修日志双时间戳
- [x] P1.2 证据目录容量上限（默认 200MB，GUI 显示占用并可单独清理）
- [ ] P1.3 运行历史趋势图
- [x] P1.4 密码 DPAPI 加密（明文配置保存时自动迁移，PS 侧同源解密）
- [ ] P2.1 config 单一 schema
- [x] P2.4 `run_*.json` 增加 `stamp` 字段
- [ ] P3 README 拆分
