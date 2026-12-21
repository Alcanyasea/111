# ADB 动态发现与连接自愈 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** 在主控启动时发现可用 MuMu ADB 地址，确认在线与开机状态后同步到项目配置和两套 MAA，并在切号 push 失败时自动恢复一次。

**Architecture:** 新增 PowerShell `adb_lib.ps1` 作为唯一连接状态机，负责读取 `vm_config.json`、候选端口扫描、`adb devices` 精确状态校验、重连和连续开机判定。主控在 `Start-MuMu` 中调用它并把已确认地址写回 `config.json`；子脚本继续从统一配置读取地址，push 失败复用同一重连函数。MAA 配置同步复用现有 GUI `maa_setup.py` 的 Current/Default 语义，通过无副作用的连接地址更新函数完成。

**Tech Stack:** PowerShell 7, Python unittest, 临时目录假 ADB/假 MAA。

**Spec:** 用户 2026-11-05 提出的 ADB 端口发现、状态校验、双次 boot_completed、push 重连要求。

## Global Constraints

- 测试只能使用临时目录、假 ADB 和假 MAA，不读取或写入真实 `config.json`、槽位、日志和模拟器运行目录。
- 只有确认 `adb devices` 状态为 `device` 的地址才允许写回配置或 MAA。
- `kill-server` 只在 disconnect/connect 仍失败时最多执行一次。
- 保留现有账号、MAA、槽位和用户数据行为；动态发现失败时保留旧配置并返回明确失败。

## Review Focus

- vm_config 缺失/损坏或端口字段为空时，候选扫描仍按序工作。
- adb devices 同时出现 `offline`、`unauthorized` 和可用设备时，只选精确 `device`。
- boot_completed 在两次采样之间掉线时必须复位连续计数。
- push 的远端 shell 操作失败与 adb transport 掉线必须区分并分别记录。
- MAA Current/Default 同步失败时不能覆盖旧配置。

### Task 1: 连接状态机与端口发现

**Files:**
- Modify: `scripts/adb_lib.ps1`
- Test: `tests/test_adb_reconnect.py`

**Interfaces:**
- Produces `Find-AdbDevice`, `Ensure-AdbOnline`, `Wait-AdbBootReady`, `Get-AdbCandidates`。

- [ ] 添加假 ADB 测试：vm_config 优先、扫描回退、offline/unauthorized 排除、kill-server 后重连。
- [ ] 运行测试确认新增行为先失败。
- [ ] 实现候选读取、精确状态解析和有限重连。
- [ ] 添加 boot_completed 连续两次且中间在线的测试并验证通过。

### Task 2: 主控地址发现与配置同步

**Files:**
- Modify: `scripts/master_lib.ps1`, `scripts/master.ps1`
- Test: `tests/test_master_entry.py` 或新增 `tests/test_adb_reconnect.py`

**Interfaces:**
- Consumes Task 1 `Find-AdbDevice`/`Wait-AdbBootReady`。
- Produces confirmed `$device` for all child scripts and a safe config/MAA address sync.

- [ ] 添加临时配置测试，确认成功地址写回 paths.device，失败保留原值。
- [ ] 运行测试确认先失败。
- [ ] 在 `Start-MuMu` 启动后调用状态机，并只在确认成功后同步配置。
- [ ] 验证 MAA Current/Default 地址同步入口。

### Task 3: push 失败重连与全量验证

**Files:**
- Modify: `scripts/slot_switch.ps1`, `scripts/login_check.ps1`, `scripts/login_check_bilibili.ps1`
- Test: `tests/test_slot_refresh.py`, `tests/test_adb_reconnect.py`

**Interfaces:**
- Consumes Task 1 connection state machine.

- [ ] 添加 push 首次掉线、重连成功后重试成功，以及重连失败快速退出测试。
- [ ] 在 retry 前重新获取 UID/context 并重建临时目录。
- [ ] 运行 PowerShell 语法检查、GUI 全量测试和新增测试。
