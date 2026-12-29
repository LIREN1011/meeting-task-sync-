"""QwenPaw plugin entry point for meeting-task-sync.

Uses only the public `qwenpaw.plugins` SDK (v1.2.0) and Python standard library.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

from qwenpaw.plugins import PluginContext
from qwenpaw.plugins.tools import ToolContext, ToolResult, ToolSpec

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

import core  # noqa: E402


STATE_FILE = "backlog_state.json"


async def _load_state(call: ToolContext) -> dict[str, Any]:
    data = await call.storage.aread_json(STATE_FILE, default=None)
    if not isinstance(data, dict) or "tasks" not in data:
        return core.empty_state()
    return data


async def _save_state(call: ToolContext, state: dict[str, Any]) -> None:
    await call.storage.awrite_json(STATE_FILE, state)


def _json_result(payload: dict[str, Any], markdown: str | None = None, *, is_error: bool = False) -> ToolResult:
    parts: list[str] = []
    if markdown:
        parts.append(markdown.strip())
    parts.append("```json\n" + json.dumps(payload, ensure_ascii=False, indent=2) + "\n```")
    return ToolResult.text("\n\n".join(parts), is_error=is_error)


async def handle_preview_sync(call: ToolContext, arguments: dict[str, Any]) -> ToolResult:
    notes_text = arguments.get("notes_text")
    items = arguments.get("items")
    source_label = str(arguments.get("source_label") or "meeting-notes").strip() or "meeting-notes"

    incoming, warnings = core.normalize_incoming_items(items=items, notes_text=notes_text)
    if not incoming and warnings:
        return _json_result(
            {"status": "no_tasks_found", "warnings": warnings},
            markdown="未能从输入中解析出有效待办事项，请检查输入格式或直接传入结构化 `items`。",
            is_error=True,
        )

    state = await _load_state(call)
    plan = core.build_sync_plan(state, incoming, warnings, source_label=source_label)
    new_state = core.stage_plan(state, plan)
    await _save_state(call, new_state)

    return _json_result(plan, markdown=core.format_plan_markdown(plan))


async def handle_apply_sync(call: ToolContext, arguments: dict[str, Any]) -> ToolResult:
    plan_id = str(arguments.get("plan_id") or "").strip()
    if not plan_id:
        return _json_result(
            {"status": "invalid_argument", "message": "请提供有效的 plan_id"},
            is_error=True,
        )

    state = await _load_state(call)
    new_state, result = core.apply_sync_plan(state, plan_id)
    if result.get("status") == "applied":
        await _save_state(call, new_state)
        s = result["summary"]
        md = (
            f"### 已确认并同步 `{result['sync_id']}`（rev {result['revision']}）\n"
            f"- 新增：**{s['added']}** | 更新：**{s['updated']}** | 无变化：**{s['unchanged']}** | "
            f"当前总任务数：**{result['total_tasks']}**"
        )
        return _json_result(result, markdown=md)

    is_err = result.get("status") == "not_found"
    return _json_result(result, markdown=result.get("message", ""), is_error=is_err)


async def handle_list_tasks(call: ToolContext, arguments: dict[str, Any]) -> ToolResult:
    state = await _load_state(call)
    filtered = core.filter_tasks(
        state.get("tasks", []),
        status=arguments.get("status"),
        owner=arguments.get("owner"),
        overdue_before=arguments.get("overdue_before"),
        search=arguments.get("search"),
    )
    filtered["revision"] = state.get("revision", 0)
    s = filtered["summary"]
    lines = [
        f"### 当前任务库（`rev {filtered['revision']}`）",
        (
            f"- 总计：**{s['total']}**（筛选出 **{s['filtered']}**）| "
            f"待办：{s['open']} | 进行中：{s['in_progress']} | 已完成：{s['done']} | 已取消：{s['cancelled']}"
        ),
        f"- 缺负责人：{s['missing_owner']} | 缺截止日期：{s['missing_due_date']}",
    ]
    if filtered["tasks"]:
        lines.append("\n| ID | 任务 | 负责人 | 截止日期 | 状态 | 优先级 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for t in filtered["tasks"]:
            lines.append(
                f"| {t['id']} | {t['title']} | {t.get('owner') or '待定'} | "
                f"{t.get('due_date') or '待定'} | {t.get('status', 'open')} | {t.get('priority') or '-'} |"
            )
    else:
        lines.append("\n_当前无匹配任务_")
    return _json_result(filtered, markdown="\n".join(lines))


async def handle_update_status(call: ToolContext, arguments: dict[str, Any]) -> ToolResult:
    task_id = str(arguments.get("task_id") or "").strip()
    if not task_id:
        return _json_result(
            {"status": "invalid_argument", "message": "请提供 task_id"},
            is_error=True,
        )

    state = await _load_state(call)
    new_state, result = core.update_single_task(
        state,
        task_id=task_id,
        status=arguments.get("status"),
        owner=arguments.get("owner"),
        due_date=arguments.get("due_date"),
        title=arguments.get("title"),
        priority=arguments.get("priority"),
        notes=arguments.get("notes"),
    )
    if result.get("status") == "updated":
        await _save_state(call, new_state)
        return _json_result(
            result,
            markdown=f"已更新任务 `{result['task']['id']}`（记录为 `{result['sync_id']}`）。",
        )
    return _json_result(
        result,
        markdown=result.get("message", ""),
        is_error=result.get("status") == "not_found",
    )


async def handle_export(call: ToolContext, arguments: dict[str, Any]) -> ToolResult:
    fmt = str(arguments.get("format") or "markdown").strip().lower()
    if fmt not in ("markdown", "csv", "json"):
        return _json_result(
            {"status": "invalid_argument", "message": "format 仅支持 markdown、csv 或 json"},
            is_error=True,
        )
    include_done = bool(arguments.get("include_done", True))
    save_file = bool(arguments.get("save_file", False))

    state = await _load_state(call)
    content = core.export_tasks(state.get("tasks", []), fmt=fmt, include_done=include_done)
    saved_name = ""
    if save_file:
        ext = "md" if fmt == "markdown" else fmt
        saved_name = f"export_rev{state.get('revision', 0)}.{ext}"
        data = ("\ufeff" + content).encode("utf-8") if fmt == "csv" else content.encode("utf-8")
        await call.storage.awrite_bytes(saved_name, data)

    header = f"### 导出完成（格式：`{fmt}`，任务数：{len(state.get('tasks', []))}）"
    if saved_name:
        header += f"\n- 已保存到插件存储：`{saved_name}`"
    fence = "md" if fmt == "markdown" else fmt
    return ToolResult.text(f"{header}\n\n```{fence}\n{content}\n```")


async def handle_audit_and_rollback(call: ToolContext, arguments: dict[str, Any]) -> ToolResult:
    action = str(arguments.get("action") or "list").strip().lower()
    state = await _load_state(call)

    if action == "list":
        limit = int(arguments.get("limit") or 10)
        entries = list(reversed(state.get("audit_log", [])))[: max(1, min(limit, 50))]
        compact = [
            {
                "sync_id": e.get("sync_id"),
                "action": e.get("action"),
                "revision": e.get("revision"),
                "source_label": e.get("source_label"),
                "timestamp": e.get("timestamp"),
                "summary": e.get("summary"),
                "created_ids": e.get("created_ids"),
                "updated_ids": e.get("updated_ids"),
            }
            for e in entries
        ]
        lines = [f"### 同步审计日志（当前 `rev {state.get('revision', 0)}`，展示最近 {len(compact)} 条）"]
        if compact:
            for e in compact:
                s = e.get("summary") or {}
                lines.append(
                    f"- `{e['sync_id']}` [{e['action']}] rev {e['revision']} · "
                    f"来源：{e['source_label']} · +{s.get('added', 0)}/~{s.get('updated', 0)} · 总数 {s.get('total_after', 0)}"
                )
        else:
            lines.append("_暂无同步记录_")
        return _json_result({"revision": state.get("revision", 0), "entries": compact}, markdown="\n".join(lines))

    if action == "rollback":
        sync_id = str(arguments.get("sync_id") or "").strip()
        if not sync_id:
            return _json_result(
                {"status": "invalid_argument", "message": "回滚时必须提供 sync_id"},
                is_error=True,
            )
        dry_run = bool(arguments.get("dry_run", False))
        new_state, result = core.rollback_before_sync(state, sync_id=sync_id, dry_run=dry_run)
        if result.get("status") == "rolled_back":
            await _save_state(call, new_state)
            md = (
                f"### 已回滚到 `{sync_id}` 之前的状态\n"
                f"- 任务数：`{result['current_count']}` → **`{result['restored_count']}`**（新版本 `rev {result['revision']}`）"
            )
            return _json_result(result, markdown=md)
        if result.get("status") == "dry_run":
            md = (
                f"### 回滚预览（`dry_run=true`，尚未修改任务库）\n"
                f"- 目标：回到 `{sync_id}` 之前\n"
                f"- 预计任务数：`{result['current_count']}` → **`{result['restored_count']}`**"
            )
            return _json_result(result, markdown=md)
        return _json_result(result, markdown=result.get("message", ""), is_error=True)

    return _json_result(
        {"status": "invalid_argument", "message": "action 仅支持 list 或 rollback"},
        is_error=True,
    )


class Plugin:
    """QwenPaw Plugin: Meeting Task Sync."""

    def register(self, context: PluginContext) -> None:
        context.register_tool(
            ToolSpec(
                name="meeting_task_preview_sync",
                description=(
                    "解析会议纪要（Markdown 表格或列表）或结构化待办 items，"
                    "与当前任务库进行增量比对并生成待确认的同步预览计划（plan_id），不会修改现有任务。"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "notes_text": {
                            "type": "string",
                            "description": "原始会议纪要文本（支持 Markdown 勾选列表、无序/有序列表、表格）。",
                        },
                        "items": {
                            "type": "array",
                            "description": "可选：已由智能体提取的结构化待办列表（优先级高于 notes_text）。",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "external_id": {"type": "string"},
                                    "title": {"type": "string"},
                                    "owner": {"type": "string"},
                                    "due_date": {"type": "string"},
                                    "status": {"type": "string"},
                                    "priority": {"type": "string"},
                                    "notes": {"type": "string"},
                                },
                                "required": ["title"],
                            },
                        },
                        "source_label": {
                            "type": "string",
                            "description": "会议来源标签（例如 meeting_v1.md 或 2027-01-05 周会）。",
                        },
                    },
                },
                handler=handle_preview_sync,
                enabled=True,
                tool_type="internal",
                icon="📋",
            )
        )

        context.register_tool(
            ToolSpec(
                name="meeting_task_apply_sync",
                description=(
                    "确认并应用由 meeting_task_preview_sync 生成的同步计划（plan_id）。"
                    "支持幂等防重放，并记录完整审计快照以便随时回滚。"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "plan_id": {
                            "type": "string",
                            "description": "来自 meeting_task_preview_sync 返回的 plan_id。",
                        },
                    },
                    "required": ["plan_id"],
                },
                handler=handle_apply_sync,
                enabled=True,
                tool_type="internal",
                icon="✅",
            )
        )

        context.register_tool(
            ToolSpec(
                name="meeting_task_list_tasks",
                description="查询与筛选当前待办任务库（支持按状态、负责人、截止日期、关键词筛选）并返回汇总统计。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "status": {
                            "type": "string",
                            "description": "状态筛选：open / in_progress / done / cancelled。",
                        },
                        "owner": {"type": "string", "description": "按负责人筛选。"},
                        "overdue_before": {
                            "type": "string",
                            "description": "筛选截止日期不晚于该日期的任务（YYYY-MM-DD）。",
                        },
                        "search": {"type": "string", "description": "关键词检索（标题/ID/负责人/备注）。"},
                    },
                },
                handler=handle_list_tasks,
                enabled=True,
                tool_type="internal",
                icon="🔎",
            )
        )

        context.register_tool(
            ToolSpec(
                name="meeting_task_update_status",
                description="更新单个任务的状态、负责人、截止日期、标题、优先级或备注，并记入审计日志。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "任务 ID（如 T-01 或 T-001）。"},
                        "status": {"type": "string"},
                        "owner": {"type": "string"},
                        "due_date": {"type": "string"},
                        "title": {"type": "string"},
                        "priority": {"type": "string"},
                        "notes": {"type": "string"},
                    },
                    "required": ["task_id"],
                },
                handler=handle_update_status,
                enabled=True,
                tool_type="internal",
                icon="✏️",
            )
        )

        context.register_tool(
            ToolSpec(
                name="meeting_task_export",
                description="将当前待办任务库导出为 Markdown（勾选清单+汇总表）、CSV 或 JSON，可选保存到插件存储。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "format": {
                            "type": "string",
                            "enum": ["markdown", "csv", "json"],
                            "description": "导出格式，默认 markdown。",
                        },
                        "include_done": {
                            "type": "boolean",
                            "description": "是否包含已完成任务，默认 true。",
                        },
                        "save_file": {
                            "type": "boolean",
                            "description": "是否同时保存副本到插件存储目录，默认 false。",
                        },
                    },
                },
                handler=handle_export,
                enabled=True,
                tool_type="internal",
                icon="📤",
            )
        )

        context.register_tool(
            ToolSpec(
                name="meeting_task_audit_and_rollback",
                description="查看历史同步审计日志（action=list），或一键回滚至指定 sync_id 之前的快照（action=rollback，支持 dry_run）。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["list", "rollback"],
                            "description": "list 查看日志，rollback 执行回滚。",
                        },
                        "sync_id": {
                            "type": "string",
                            "description": "当 action=rollback 时必填，目标 sync_id。",
                        },
                        "dry_run": {
                            "type": "boolean",
                            "description": "回滚前仅预览影响，不实际修改任务库。",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "查看日志的最大条数，默认 10。",
                        },
                    },
                },
                handler=handle_audit_and_rollback,
                enabled=True,
                tool_type="internal",
                icon="⏪",
            )
        )


plugin = Plugin()
