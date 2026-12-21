# MAA 新功能接入 Implementation Plan

> For agentic workers: use subagent-driven-development and dispatching-parallel-agents for independent modules, then integrate and review. User has authorized all six capabilities plus collection isolation. Do not ask again for routine reversible implementation.

**Goal:** Deliver all six approved features and collection isolation in the existing console.
**Architecture:** Extend existing account/batch configuration and MAA adapters; separate pure validation/translation from filesystem writes and GUI. Keep PowerShell as the serial orchestration owner.
**Tech Stack:** Python unittest, PySide6/qfluentwidgets, PowerShell, MAA v6.22.0 public schema.
**Spec:** ../specs/2026-11-13-maa-new-features-design.md

## Global Constraints

- No real config.json, MAA configuration, logs, emulator, account slots, or MAA directories in tests. Use temporary fixtures and patched persistence. Do not import gui/config.py without tests.test_support.
- Baseline archive: .scratch/maa-new-features/source-before.zip. Shared workspace D:/1-worktrees/maa-new-features; runtime D:/1/gui/.venv/Scripts/python.exe.
- Preserve unrelated files; no commits, pushes or release publishing in this task. Source integration into D:/1 follows verified backup and conflict checks.
- Run full unittest and syntax/import checks before completion. Default new resource-consuming features off.

## Review Focus

1. Account A enabled then B disabled must not inherit A's plans or inventory.
2. Existing configurations and imported plans survive GUI save, preset, export and remote import.
3. Unknown future task types cannot run during collection.
4. Retry, crash, incomplete or crossed-game-day report records cannot duplicate or fabricate drops.
5. Unsupported version, invalid input, active MAA and backup failures cannot partially write configuration.

## Task 1: Base scheduling and collection isolation

Files: plugins/base_schedule/base_schedule.py, plugins/infrast_collect/infrast_collect.py, gui/config.py, gui/pages/base_schedule_dialog.py, remote_control/telegram_base_schedule.py and relevant tests.

- [x] Add failing tests for new room roundtrip, old defaults preservation, training role mapping, Fiammetta names, and collect unknown-task disable.
- [x] Implement recycle two slots, training operatorsA/operatorsB and explicit continue-training control, safe default, plan import/export/presets and summaries.
- [x] Replace task denylist behavior with allowlist while retaining task configuration.
- [x] Verify targeted tests; provide exact changed files and test counts; review module.

## Task 2: Per-account task editor and MAA adapter

Create plugins/account_tasks/account_tasks.py, gui/pages/account_tasks_dialog.py, tests/test_account_tasks.py, tests/test_account_tasks_dialog.py; modify gui/pages/accounts.py only for entry point. Root owns master_pipeline.ps1 wiring.

Interface: `python account_tasks.py apply --config PATH --account ID --server official|bilibili`; nonzero means no safe runnable configuration. Store `accounts[].maa_tasks` with independently enabled `depot` and `progress` sections; missing section defaults disabled for managed tasks. Preserve unowned MAA settings. CLI must not read anything on import.

- [x] Use gh official v6.22.0 schemas for BaseTask, DepotMaintainTask, OperProgressTask and converters before defining translation.
- [x] Write failing tests covering validated plan conversion, default spend off, A-to-B isolation, unsupported schemas, backup failure and active-process rejection.
- [x] Implement pure normalization plus backup/atomic writer and GUI with ordered editable rows, add/remove, save/cancel, material and operator metadata selectors where available, current-activity preset import without live mutation.
- [x] Ensure current-account inventory refresh before using it, no stale cache success; plan precedence relative to existing FightTasks avoids starving stock tasks. (达成率排序按用户选择暂禁用，因 v6.22 原生时序无法安全实现。)
- [x] Run tests and report integration contract. Root wires plugin last after existing farm plugins and verifies lifecycle.

## Task 3: Per-account combat report

Create plugins/combat_report/combat_report.py plus tests; extend gui/pages/history.py and add report UI/filtering. Root owns scripts/master_pipeline.ps1 and history fields integration.

Interface: pure snapshot reader and session-diff collector plus CLI boundary/collect using explicit config/account/server/run identity. Return JSON status plus records; unreadable source is unavailable, never zero-success. Read-only MAA source. Paths explicitly passed for tests.

- [x] Write failing tests for A/B assignment, modified/open sessions, duplicates, retries, UTC timestamps, 04:00 boundary, old/malformed files and interrupted writes.
- [x] Persist console-owned per-account report records with stable identifiers; do not attach old unrelated sessions or treat absent data as zero.
- [x] Add GUI summary and per-account/day filters with fake fixtures and mocked I/O.
- [x] Verify targeted tests; root wires capture around Run-MAA and integrates preservation/cleanup.

## Task 4: Integration, compatibility, documentation and full verification

- [x] Root wires Task 2 and Task 3 only into normal farm branch, keeps collection and manual switch behavior intact; fake subprocess pipeline tests cover command failures and retries.
- [x] Review for remote interface preservation, version support, atomic backup behavior and misleading success states.
- [x] Update README in Chinese with entry points, defaults, prerequisites and limits.
- [ ] Run `D:/1/gui/.venv/Scripts/python.exe -B -m unittest discover -s tests` plus affected module import/syntax and PowerShell parser checks.
- [x] Independent final review, address findings, rerun affected tests/full suite as warranted.
- [ ] Back up original tracked source, compare source HEAD/content to baseline, copy only this change into D:/1, verify source diff and tests, keep original untracked work.
