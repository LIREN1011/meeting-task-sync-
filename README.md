# Meeting Task Sync（会议纪要待办增量同步插件）

> 面向 **QwenPaw 2.0+** 的轻量化工作流自动化插件：**零外部账号依赖、纯 Python 标准库实现**。把多版本会议纪要（Markdown 列表 / 勾选清单 / 表格）解析为可审计、可去重、可回滚的待办任务库。

## 核心特性

1. **两阶段预览确认（Preview-First）**：`meeting_task_preview_sync` 只生成字段级 diff 预览计划（`plan_id`），绝不静默覆盖任务；确认后调用 `meeting_task_apply_sync` 才写入。
2. **幂等去重与精准更新**：优先按 `[T-01]` 外部编号、其次按标准化标题/相似度匹配；重复导入同一份或修订版纪要只会更新变动字段，不制造重复任务，且重复提交同一 `plan_id` 自动防重放。
3. **异常与冲突预警**：自动检测缺失负责人、缺失截止日期、非法日历日期（如 `2027-02-30`），以及跨版本**负责人变更冲突**。
4. **不可变审计日志与一键回滚**：每次写入均保存快照，支持 `dry_run` 预览回滚和一键恢复。
5. **多格式导出**：一键导出为 `markdown`（勾选清单 + 汇总表）、`csv`（UTF-8 BOM，Excel 直开）或 `json`。

## 兼容环境与依赖

- **QwenPaw 版本**：`>= 2.0.0`（已基于 `qwenpaw 2.3.1.post1` / SDK `1.2.0` 验证）
- **Python 依赖**：无（纯标准库）
- **权限/能力声明**：`tools`、`storage`（无网络请求、无 API Key 硬编码）

## 注册工具清单

| 工具名 | 功能说明 |
| --- | --- |
| `meeting_task_preview_sync` | 解析会议纪要文本（或结构化 `items`），生成非破坏性 diff 预览与 `plan_id` |
| `meeting_task_apply_sync` | 确认并幂等应用指定 `plan_id`，写入任务库并记录审计快照 |
| `meeting_task_list_tasks` | 按状态、负责人、截止日期、关键词筛选任务并输出统计汇总 |
| `meeting_task_update_status` | 更新单个任务的状态/负责人/截止日期/优先级/备注 |
| `meeting_task_export` | 导出为 `markdown` / `csv` / `json`，可选保存至插件存储 |
| `meeting_task_audit_and_rollback` | 查看历史同步审计日志（`list`）或回滚到指定 `sync_id` 之前（`rollback`） |

## 快速安装与自检

将 `meeting-task-sync` 目录放入 QwenPaw 插件目录（或在插件市场上传本插件 ZIP 包），也可使用官方工具进行本地合规性检查：

```bash
python -m qwenpaw.plugins.check ./meeting-task-sync --runtime
```

运行内置单元测试与端到端测试：

```bash
python -m unittest discover -s ./meeting-task-sync/tests -v
```

## 3 个可复现测试案例（供评审快速核验）

完整样例文件位于 `examples/` 目录：

### 案例 1：首次导入 + 修订版增量更新（防重复 & 精准改期）
- **输入与任务**：依次导入 `examples/meeting_v1.md` 与 `examples/meeting_v2_updated.md`。
- **步骤与预期结果**：
  1. 调用 `meeting_task_preview_sync(notes_text=<v1>, source_label="v1")` → 预计新增 3 项（`T-01`、`T-02`、`T-03`），此时任务库仍为 0。
  2. 调用 `meeting_task_apply_sync(plan_id=<p1>)` → 新增 3 项，总计 3 项。
  3. 调用 `meeting_task_preview_sync(notes_text=<v2>, source_label="v2")` → 预计新增 **0**、更新 **2**（`T-02` 截止日 `2027-01-08 -> 2027-01-10`、`T-03` 状态 `open -> done`）、无变化 **1**。
  4. 调用 `meeting_task_apply_sync(plan_id=<p2>)` → 总计仍为 **3**（零重复）。
- **实际输出**：与预期完全一致，且 `meeting_task_list_tasks` 可核验最新字段。

### 案例 2：幂等重放保护 + 异常与负责人冲突预警
- **输入与任务**：重复调用 `plan_id=<p1>`；再导入含异常表格的 `examples/meeting_v3_warnings.md`。
- **步骤与预期结果**：
  1. 重复调用 `meeting_task_apply_sync(plan_id=<p1>)` → 返回 `status: "already_applied"`，任务数与审计日志条数不变。
  2. 调用 `meeting_task_preview_sync(notes_text=<v3>, source_label="v3")` → 返回 3 类明确预警：
     - `T-04` 缺少明确负责人（`待定`）
     - `T-04` 无效截止日期 `2027-02-30`
     - `T-01` 负责人变更冲突提醒（`张三 -> 赵六`）
- **实际输出**：预警清单与幂等拦截均按预期触发，未污染任务库。

### 案例 3：一键回滚（含 dry_run）与多格式导出
- **输入与任务**：在应用 `v3`（总数变为 4）后，先预览回滚、再执行回滚，最后导出 Markdown / CSV。
- **步骤与预期结果**：
  1. `meeting_task_audit_and_rollback(action="rollback", sync_id=<v3_sync_id>, dry_run=true)` → 返回 `restored_count: 3`，当前任务数仍为 4。
  2. 同参数 `dry_run=false` → 任务数恢复为 **3**，`T-01` 负责人恢复为 **张三**。
  3. 调用 `meeting_task_export(format="markdown")` 和 `meeting_task_export(format="csv", save_file=true)` → 生成规范勾选清单、汇总表和带 UTF-8 BOM 的 CSV 文件。
- **实际输出**：快照恢复与双格式导出全部成功。

## 目录结构

```text
meeting-task-sync/
├── plugin.json               # QwenPaw 插件清单（SDK 1.2.0）
├── main.py                   # 公共 SDK 插件入口与 6 个工具注册
├── core.py                   # 纯标准库解析、diff、幂等同步、回滚与导出引擎
├── README.md                 # 使用说明与 3 个可复现案例
├── examples/                 # v1 / v2 / v3 示例会议纪要
└── tests/                    # 单元 + 端到端异步测试
```
