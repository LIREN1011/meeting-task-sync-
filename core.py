"""Core deterministic engine for meeting-task-sync (zero external dependencies)."""

from __future__ import annotations

import copy
import csv
import difflib
import hashlib
import io
import json
import re
from datetime import date, datetime, timezone
from typing import Any


VALID_STATUSES = ("open", "in_progress", "done", "cancelled")

STATUS_MAP = {
    "open": "open",
    "todo": "open",
    "pending": "open",
    "待办": "open",
    "未开始": "open",
    "待处理": "open",
    "新建": "open",
    "in_progress": "in_progress",
    "in-progress": "in_progress",
    "doing": "in_progress",
    "wip": "in_progress",
    "进行中": "in_progress",
    "处理中": "in_progress",
    "跟进中": "in_progress",
    "done": "done",
    "completed": "done",
    "complete": "done",
    "closed": "done",
    "finished": "done",
    "已完成": "done",
    "完成": "done",
    "已关闭": "done",
    "已解决": "done",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "dropped": "cancelled",
    "已取消": "cancelled",
    "取消": "cancelled",
    "放弃": "cancelled",
}

PRIORITY_MAP = {
    "p0": "P0",
    "urgent": "P0",
    "critical": "P0",
    "blocker": "P0",
    "紧急": "P0",
    "最高": "P0",
    "p1": "P1",
    "high": "P1",
    "高": "P1",
    "重要": "P1",
    "p2": "P2",
    "medium": "P2",
    "normal": "P2",
    "中": "P2",
    "普通": "P2",
    "p3": "P3",
    "low": "P3",
    "低": "P3",
}

MISSING_OWNER_VALUES = {"", "待定", "未分配", "未定", "tbd", "none", "null", "n/a", "-", "无", "待确认"}

ID_PATTERN = re.compile(r"\[([A-Za-z][A-Za-z0-9_-]{1,24})\]")
ISO_DATE_PATTERN = re.compile(r"(?<!\d)(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?!\d)")
CN_SHORT_DATE_PATTERN = re.compile(r"(?<!\d)(\d{1,2})月(\d{1,2})日?")
OWNER_KV_PATTERN = re.compile(
    r"(?:负责人|指派给|责任人|owner|assignee)\s*[:：=]\s*([^\s,，;；|（）()]+)",
    re.IGNORECASE,
)
AT_OWNER_PATTERN = re.compile(r"@([A-Za-z0-9_\u4e00-\u9fff-]{1,20})")
DUE_KV_PATTERN = re.compile(
    r"(?:截止日期|截止时间|截止|到期|ddl|due(?:\s*date)?|deadline)\s*[:：=]\s*([^\s,，;；|（）()]+)",
    re.IGNORECASE,
)
STATUS_KV_PATTERN = re.compile(
    r"(?:状态|进度|status)\s*[:：=]\s*([^\s,，;；|（）()]+)",
    re.IGNORECASE,
)
PRIORITY_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])(P[0-3]|紧急|高优|高|中|低)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
BULLET_PATTERN = re.compile(r"^\s*(?:[-*+]|\d+[.)、])\s+(?:\[([ xX])\]\s+)?(.+?)\s*$")
LEADING_SECTION_SKIP = (
    "会议",
    "主题",
    "时间",
    "日期",
    "地点",
    "参会",
    "主持人",
    "记录人",
    "议程",
    "待办",
    "行动项",
    "备注",
    "总结",
    "结论",
)


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def empty_state() -> dict[str, Any]:
    """Return an empty backlog state document."""
    return {
        "schema_version": 1,
        "revision": 0,
        "next_seq": 1,
        "tasks": [],
        "pending_plans": {},
        "applied_plan_ids": {},
        "audit_log": [],
    }


def normalize_owner(raw: str | None) -> str:
    """Normalize owner strings, collapsing TBD placeholders to empty string."""
    if not raw:
        return ""
    value = raw.strip().lstrip("@").strip()
    if value.lower() in MISSING_OWNER_VALUES:
        return ""
    return value


def normalize_status(raw: str | None, checkbox_mark: str | None = None) -> str:
    """Map Chinese/English status strings into canonical status enum."""
    if checkbox_mark and checkbox_mark.lower() == "x":
        return "done"
    if not raw:
        return "open"
    cleaned = raw.strip().lower()
    return STATUS_MAP.get(cleaned, STATUS_MAP.get(raw.strip(), "open"))


def normalize_priority(raw: str | None) -> str:
    """Normalize priority label (P0-P3) or empty string."""
    if not raw:
        return ""
    cleaned = raw.strip().lower()
    if cleaned == "高优":
        return "P1"
    return PRIORITY_MAP.get(cleaned, PRIORITY_MAP.get(raw.strip(), ""))


def parse_due_date(raw: str | None, default_year: int | None = None) -> tuple[str, str | None]:
    """Parse and validate a due date string into YYYY-MM-DD.

    Returns (normalized_date_or_empty, optional_warning).
    """
    if not raw:
        return "", None
    text = raw.strip()
    if text.lower() in MISSING_OWNER_VALUES:
        return "", None

    m = ISO_DATE_PATTERN.search(text)
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return date(year, month, day).isoformat(), None
        except ValueError:
            return "", f"无效截止日期 '{text}'（日历中不存在该日期）"

    m2 = CN_SHORT_DATE_PATTERN.search(text)
    if m2:
        year = default_year or datetime.now(timezone.utc).year
        month, day = int(m2.group(1)), int(m2.group(2))
        try:
            return date(year, month, day).isoformat(), None
        except ValueError:
            return "", f"无效截止日期 '{text}'（日历中不存在该日期）"

    return "", f"无法解析截止日期 '{text}'（建议使用 YYYY-MM-DD 格式）"


def normalize_title(title: str) -> str:
    """Normalize task title for fuzzy deduplication."""
    cleaned = re.sub(r"\s+", "", title.strip().lower())
    cleaned = re.sub(r"[\"'`“”‘’、，。！？；：,.!?;:()（）\[\]{}<>《》\-_/\\]", "", cleaned)
    return cleaned


def _split_markdown_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_separator_row(cells: list[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-+:?", c.strip()) for c in cells if c.strip() != "")


def _parse_markdown_tables(lines: list[str]) -> tuple[list[dict[str, Any]], set[int], list[str]]:
    items: list[dict[str, Any]] = []
    consumed: set[int] = set()
    warnings: list[str] = []

    i = 0
    while i < len(lines) - 1:
        line = lines[i].strip()
        if "|" in line and "|" in lines[i + 1]:
            header = _split_markdown_row(lines[i])
            sep = _split_markdown_row(lines[i + 1])
            if len(header) >= 2 and _is_separator_row(sep):
                consumed.add(i)
                consumed.add(i + 1)
                col_map: dict[int, str] = {}
                for idx, name in enumerate(header):
                    lower = name.lower().strip()
                    if any(k in lower for k in ("id", "编号", "key", "task_id")):
                        col_map[idx] = "external_id"
                    elif any(k in lower for k in ("任务", "标题", "事项", "待办", "task", "title", "action")):
                        col_map[idx] = "title"
                    elif any(k in lower for k in ("负责", "owner", "assignee", "人员")):
                        col_map[idx] = "owner"
                    elif any(k in lower for k in ("截止", "到期", "日期", "due", "deadline", "ddl")):
                        col_map[idx] = "due_date"
                    elif any(k in lower for k in ("状态", "进度", "status")):
                        col_map[idx] = "status"
                    elif any(k in lower for k in ("优先", "priority", "级别")):
                        col_map[idx] = "priority"
                    elif any(k in lower for k in ("备注", "说明", "note", "notes")):
                        col_map[idx] = "notes"

                j = i + 2
                while j < len(lines) and "|" in lines[j]:
                    row_cells = _split_markdown_row(lines[j])
                    consumed.add(j)
                    record: dict[str, Any] = {}
                    for c_idx, val in enumerate(row_cells):
                        field = col_map.get(c_idx)
                        if field:
                            record[field] = val
                    if record.get("title"):
                        items.append(record)
                    else:
                        warnings.append(f"表格第 {j + 1} 行缺少任务标题，已跳过")
                    j += 1
                i = j
                continue
        i += 1

    return items, consumed, warnings


def _extract_inline_metadata(text: str, checkbox_mark: str | None = None) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    remaining = text.strip()

    external_id = ""
    id_match = ID_PATTERN.search(remaining)
    if id_match:
        external_id = id_match.group(1).upper()
        remaining = remaining.replace(id_match.group(0), " ")

    owner = ""
    owner_match = OWNER_KV_PATTERN.search(remaining)
    if owner_match:
        owner = owner_match.group(1)
        remaining = remaining.replace(owner_match.group(0), " ")
    else:
        at_match = AT_OWNER_PATTERN.search(remaining)
        if at_match:
            owner = at_match.group(1)
            remaining = remaining.replace(at_match.group(0), " ")

    due_raw = ""
    due_match = DUE_KV_PATTERN.search(remaining)
    if due_match:
        due_raw = due_match.group(1)
        remaining = remaining.replace(due_match.group(0), " ")
    else:
        date_match = ISO_DATE_PATTERN.search(remaining)
        if date_match:
            due_raw = date_match.group(0)
            remaining = remaining.replace(due_match.group(0), " ")
        else:
            short_date_match = CN_SHORT_DATE_PATTERN.search(remaining)
            if short_date_match:
                due_raw = short_date_match.group(0)
                remaining = remaining.replace(short_date_match.group(0), " ")

    status_raw = ""
    status_match = STATUS_KV_PATTERN.search(remaining)
    if status_match:
        status_raw = status_match.group(1)
        remaining = remaining.replace(status_match.group(0), " ")
    else:
        for kw in ("已完成", "进行中", "已取消", "待办", "处理中", "跟进中"):
            if kw in remaining:
                status_raw = kw
                remaining = remaining.replace(kw, " ")
                break

    priority_raw = ""
    pri_match = PRIORITY_PATTERN.search(remaining)
    if pri_match:
        priority_raw = pri_match.group(1)
        remaining = remaining.replace(pri_match.group(0), " ")

    # Clean leftover separators and empty parentheses
    remaining = re.sub(r"[（(]\s*[,，;；|/、\s]*[）)]", " ", remaining)
    remaining = re.sub(r"\s*[,，;；|]\s*(?=[,，;；|]|$)", " ", remaining)
    remaining = re.sub(r"\s{2,}", " ", remaining).strip(" -—:：,，;；|")

    due_date, due_warning = parse_due_date(due_raw)
    if due_warning:
        warnings.append(f"任务「{remaining or text}」：{due_warning}")

    item = {
        "external_id": external_id,
        "title": remaining,
        "owner": normalize_owner(owner),
        "due_date": due_date,
        "status": normalize_status(status_raw, checkbox_mark=checkbox_mark),
        "priority": normalize_priority(priority_raw),
        "notes": "",
    }
    return item, warnings


def parse_meeting_notes(notes_text: str) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse meeting notes in Markdown tables or bullet/checklist format."""
    if not notes_text or not notes_text.strip():
        return [], ["会议纪要内容为空"]

    lines = notes_text.splitlines()
    raw_items, consumed, warnings = _parse_markdown_tables(lines)

    for idx, line in enumerate(lines):
        if idx in consumed:
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("---"):
            continue
        m = BULLET_PATTERN.match(line)
        if not m:
            continue
        checkbox_mark, body = m.group(1), m.group(2)
        if any(body.startswith(prefix + "：") or body.startswith(prefix + ":") for prefix in LEADING_SECTION_SKIP):
            # Skip metadata headers like "- 时间：2027-01-05"
            if not ID_PATTERN.search(body) and not OWNER_KV_PATTERN.search(body):
                continue
        item, item_warnings = _extract_inline_metadata(body, checkbox_mark=checkbox_mark)
        warnings.extend(item_warnings)
        if item["title"]:
            raw_items.append(item)

    return raw_items, warnings


def normalize_incoming_items(
    items: list[dict[str, Any]] | None = None,
    notes_text: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Normalize structured items (preferred) or parse raw meeting notes."""
    warnings: list[str] = []
    source_items: list[dict[str, Any]] = []

    if items:
        source_items = list(items)
    elif notes_text:
        source_items, parse_warnings = parse_meeting_notes(notes_text)
        warnings.extend(parse_warnings)
    else:
        return [], ["请提供 notes_text 或 items 至少一项"]

    normalized: list[dict[str, Any]] = []
    seen_ids: dict[str, dict[str, Any]] = {}
    seen_titles: dict[str, dict[str, Any]] = {}

    for idx, raw in enumerate(source_items, start=1):
        if not isinstance(raw, dict):
            warnings.append(f"第 {idx} 项格式无效（应为对象），已跳过")
            continue
        title = str(raw.get("title") or "").strip()
        if not title:
            warnings.append(f"第 {idx} 项缺少 title，已跳过")
            continue

        ext_id = str(raw.get("external_id") or raw.get("id") or "").strip().upper()
        owner = normalize_owner(str(raw.get("owner") or ""))
        due_raw = str(raw.get("due_date") or raw.get("due") or "")
        due_date, due_warn = parse_due_date(due_raw)
        if due_warn:
            warnings.append(f"任务「{title}」：{due_warn}")

        status = normalize_status(str(raw.get("status") or ""))
        priority = normalize_priority(str(raw.get("priority") or ""))
        notes = str(raw.get("notes") or "").strip()

        if not owner:
            warnings.append(f"任务「{title}」缺少明确负责人（owner 为空/待定）")
        if not due_date and not due_warn:
            warnings.append(f"任务「{title}」缺少截止日期（due_date 为空）")

        clean = {
            "external_id": ext_id,
            "title": title,
            "owner": owner,
            "due_date": due_date,
            "status": status,
            "priority": priority,
            "notes": notes,
        }

        norm_title = normalize_title(title)
        if ext_id and ext_id in seen_ids:
            warnings.append(f"本次输入存在重复编号 {ext_id}（任务「{title}」），后者将覆盖前者")
            prev = seen_ids[ext_id]
            prev.update({k: v for k, v in clean.items() if v != "" or k == "title"})
            continue
        if not ext_id and norm_title in seen_titles:
            warnings.append(f"本次输入存在重复任务「{title}」，已合并")
            prev = seen_titles[norm_title]
            prev.update({k: v for k, v in clean.items() if v != "" or k == "title"})
            continue

        if ext_id:
            seen_ids[ext_id] = clean
        seen_titles[norm_title] = clean
        normalized.append(clean)

    return normalized, warnings


def _find_best_match(
    existing_tasks: list[dict[str, Any]],
    incoming: dict[str, Any],
    already_matched_ids: set[str],
) -> tuple[dict[str, Any] | None, str]:
    """Match an incoming task against existing backlog deterministically."""
    ext_id = incoming.get("external_id", "")
    if ext_id:
        for task in existing_tasks:
            if task["id"] in already_matched_ids:
                continue
            if task.get("external_id") == ext_id or task.get("id") == ext_id:
                return task, "exact_id"

    inc_norm = normalize_title(incoming["title"])
    for task in existing_tasks:
        if task["id"] in already_matched_ids:
            continue
        if normalize_title(task["title"]) == inc_norm:
            return task, "exact_title"

    best_task: dict[str, Any] | None = None
    best_score = 0.0
    for task in existing_tasks:
        if task["id"] in already_matched_ids:
            continue
        ratio = difflib.SequenceMatcher(None, normalize_title(task["title"]), inc_norm).ratio()
        if incoming.get("owner") and task.get("owner") and incoming["owner"] == task["owner"]:
            ratio += 0.08
        if ratio > best_score:
            best_score = ratio
            best_task = task

    if best_task is not None and best_score >= 0.72:
        return best_task, f"fuzzy_title({min(best_score, 1.0):.2f})"

    return None, "new"


def _compute_diff(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Compute field-level diff without erasing existing values on blank incoming fields."""
    diff: dict[str, dict[str, str]] = {}
    tracked_fields = ("title", "owner", "due_date", "status", "priority", "notes")
    for field in tracked_fields:
        new_val = incoming.get(field, "")
        old_val = existing.get(field, "")
        if field in ("owner", "due_date", "priority", "notes") and new_val == "":
            # Do not wipe existing metadata when omitted in a revision note
            continue
        if field == "status" and new_val == "open" and old_val in ("in_progress", "done", "cancelled"):
            # Only change status back to open if explicitly different? Wait: keep revision authoritative
            pass
        if new_val != old_val:
            diff[field] = {"before": old_val, "after": new_val}
    return diff


def build_sync_plan(
    state: dict[str, Any],
    incoming_items: list[dict[str, Any]],
    warnings: list[str],
    source_label: str = "meeting-notes",
) -> dict[str, Any]:
    """Build a non-mutating two-phase sync plan against current backlog state."""
    existing_tasks = state.get("tasks", [])
    matched_ids: set[str] = set()
    plan_warnings = list(warnings)

    added: list[dict[str, Any]] = []
    updated: list[dict[str, Any]] = []
    unchanged: list[dict[str, Any]] = []

    for item in incoming_items:
        match, match_reason = _find_best_match(existing_tasks, item, matched_ids)
        if match is None:
            added.append(
                {
                    "external_id": item.get("external_id", ""),
                    "title": item["title"],
                    "owner": item["owner"],
                    "due_date": item["due_date"],
                    "status": item["status"],
                    "priority": item["priority"],
                    "notes": item["notes"],
                }
            )
            continue

        matched_ids.add(match["id"])
        diff = _compute_diff(match, item)
        if "owner" in diff and diff["owner"]["before"] and diff["owner"]["after"]:
            plan_warnings.append(
                f"负责人变更冲突提醒：任务 {match['id']}「{match['title']}」负责人 "
                f"{diff['owner']['before']} -> {diff['owner']['after']}"
            )
        if diff:
            updated.append(
                {
                    "task_id": match["id"],
                    "external_id": match.get("external_id") or item.get("external_id", ""),
                    "title": item["title"],
                    "match_reason": match_reason,
                    "changes": diff,
                }
            )
        else:
            unchanged.append(
                {
                    "task_id": match["id"],
                    "title": match["title"],
                    "match_reason": match_reason,
                }
            )

    payload_for_hash = {
        "base_revision": state.get("revision", 0),
        "source_label": source_label,
        "added": added,
        "updated": updated,
        "unchanged": unchanged,
    }
    digest = hashlib.sha256(
        json.dumps(payload_for_hash, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    plan_id = f"plan_{digest[:12]}"

    return {
        "plan_id": plan_id,
        "fingerprint": digest,
        "base_revision": state.get("revision", 0),
        "source_label": source_label,
        "created_at": utc_now_iso(),
        "summary": {
            "added": len(added),
            "updated": len(updated),
            "unchanged": len(unchanged),
            "warnings": len(plan_warnings),
            "projected_total": len(existing_tasks) + len(added),
        },
        "added": added,
        "updated": updated,
        "unchanged": unchanged,
        "warnings": plan_warnings,
    }


def stage_plan(state: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
    """Store a staged sync plan in state (keeping backlog tasks untouched)."""
    new_state = copy.deepcopy(state)
    new_state.setdefault("pending_plans", {})[plan["plan_id"]] = plan
    return new_state


def apply_sync_plan(
    state: dict[str, Any],
    plan_id: str,
    now_iso: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Apply a staged sync plan atomically and idempotently."""
    timestamp = now_iso or utc_now_iso()
    applied = state.get("applied_plan_ids", {})
    if plan_id in applied:
        return state, {
            "status": "already_applied",
            "plan_id": plan_id,
            "sync_id": applied[plan_id],
            "message": f"计划 {plan_id} 已于此前应用（对应 sync_id={applied[plan_id]}），未重复写入。",
            "total_tasks": len(state.get("tasks", [])),
        }

    pending = state.get("pending_plans", {})
    if plan_id not in pending:
        return state, {
            "status": "not_found",
            "plan_id": plan_id,
            "message": f"未找到待确认计划 {plan_id}。请先调用 meeting_task_preview_sync 生成预览计划。",
        }

    plan = pending[plan_id]
    new_state = copy.deepcopy(state)
    before_tasks = copy.deepcopy(new_state.get("tasks", []))
    tasks = new_state.setdefault("tasks", [])
    by_id = {t["id"]: t for t in tasks}

    created_ids: list[str] = []
    updated_ids: list[str] = []

    for item in plan.get("added", []):
        seq = new_state.get("next_seq", 1)
        task_id = item.get("external_id") or f"T-{seq:03d}"
        if task_id in by_id:
            task_id = f"T-{seq:03d}"
        new_state["next_seq"] = seq + 1
        task_obj = {
            "id": task_id,
            "external_id": item.get("external_id", ""),
            "title": item["title"],
            "owner": item.get("owner", ""),
            "due_date": item.get("due_date", ""),
            "status": item.get("status", "open"),
            "priority": item.get("priority", ""),
            "notes": item.get("notes", ""),
            "source_label": plan.get("source_label", ""),
            "created_at": timestamp,
            "updated_at": timestamp,
        }
        tasks.append(task_obj)
        by_id[task_id] = task_obj
        created_ids.append(task_id)

    for upd in plan.get("updated", []):
        task = by_id.get(upd["task_id"])
        if not task:
            continue
        for field, change in upd.get("changes", {}).items():
            task[field] = change["after"]
        if upd.get("external_id") and not task.get("external_id"):
            task["external_id"] = upd["external_id"]
        task["updated_at"] = timestamp
        task["source_label"] = plan.get("source_label", "")
        updated_ids.append(task["id"])

    new_rev = new_state.get("revision", 0) + 1
    sync_id = f"sync_{new_rev:04d}_{plan_id[-6:]}"
    new_state["revision"] = new_rev

    new_state.setdefault("applied_plan_ids", {})[plan_id] = sync_id
    new_state.setdefault("pending_plans", {}).pop(plan_id, None)

    audit_entry = {
        "sync_id": sync_id,
        "action": "apply_sync",
        "plan_id": plan_id,
        "revision": new_rev,
        "source_label": plan.get("source_label", ""),
        "timestamp": timestamp,
        "summary": {
            "added": len(created_ids),
            "updated": len(updated_ids),
            "unchanged": plan.get("summary", {}).get("unchanged", 0),
            "total_after": len(tasks),
        },
        "created_ids": created_ids,
        "updated_ids": updated_ids,
        "updated_details": plan.get("updated", []),
        "before_tasks": before_tasks,
    }
    new_state.setdefault("audit_log", []).append(audit_entry)

    return new_state, {
        "status": "applied",
        "plan_id": plan_id,
        "sync_id": sync_id,
        "revision": new_rev,
        "summary": audit_entry["summary"],
        "created_ids": created_ids,
        "updated_ids": updated_ids,
        "total_tasks": len(tasks),
    }


def update_single_task(
    state: dict[str, Any],
    task_id: str,
    status: str | None = None,
    owner: str | None = None,
    due_date: str | None = None,
    title: str | None = None,
    priority: str | None = None,
    notes: str | None = None,
    now_iso: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Update a single task and log the change in the audit trail."""
    timestamp = now_iso or utc_now_iso()
    new_state = copy.deepcopy(state)
    tasks = new_state.get("tasks", [])
    target = next(
        (t for t in tasks if t["id"] == task_id or (t.get("external_id") and t["external_id"] == task_id.upper())),
        None,
    )
    if target is None:
        return state, {"status": "not_found", "message": f"未找到任务 {task_id}"}

    before_tasks = copy.deepcopy(tasks)
    changes: dict[str, dict[str, str]] = {}
    warnings: list[str] = []

    if status is not None:
        norm_st = normalize_status(status)
        if norm_st != target["status"]:
            changes["status"] = {"before": target["status"], "after": norm_st}
            target["status"] = norm_st
    if owner is not None:
        norm_ow = normalize_owner(owner)
        if norm_ow != target["owner"]:
            changes["owner"] = {"before": target["owner"], "after": norm_ow}
            target["owner"] = norm_ow
    if due_date is not None:
        norm_due, due_warn = parse_due_date(due_date)
        if due_warn:
            warnings.append(due_warn)
        elif norm_due != target["due_date"]:
            changes["due_date"] = {"before": target["due_date"], "after": norm_due}
            target["due_date"] = norm_due
    if title is not None and title.strip() and title.strip() != target["title"]:
        changes["title"] = {"before": target["title"], "after": title.strip()}
        target["title"] = title.strip()
    if priority is not None:
        norm_pri = normalize_priority(priority)
        if norm_pri != target["priority"]:
            changes["priority"] = {"before": target["priority"], "after": norm_pri}
            target["priority"] = norm_pri
    if notes is not None and notes.strip() != target["notes"]:
        changes["notes"] = {"before": target["notes"], "after": notes.strip()}
        target["notes"] = notes.strip()

    if not changes:
        return state, {
            "status": "unchanged",
            "task": target,
            "warnings": warnings,
            "message": f"任务 {target['id']} 无实际字段变更。",
        }

    target["updated_at"] = timestamp
    new_rev = new_state.get("revision", 0) + 1
    new_state["revision"] = new_rev
    sync_id = f"sync_{new_rev:04d}_manual"
    new_state.setdefault("audit_log", []).append(
        {
            "sync_id": sync_id,
            "action": "manual_update",
            "plan_id": "",
            "revision": new_rev,
            "source_label": f"manual:{target['id']}",
            "timestamp": timestamp,
            "summary": {"added": 0, "updated": 1, "unchanged": 0, "total_after": len(tasks)},
            "created_ids": [],
            "updated_ids": [target["id"]],
            "updated_details": [{"task_id": target["id"], "title": target["title"], "changes": changes}],
            "before_tasks": before_tasks,
        }
    )

    return new_state, {
        "status": "updated",
        "sync_id": sync_id,
        "revision": new_rev,
        "task": target,
        "changes": changes,
        "warnings": warnings,
    }


def rollback_before_sync(
    state: dict[str, Any],
    sync_id: str,
    dry_run: bool = False,
    now_iso: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Restore backlog tasks to the snapshot captured immediately before sync_id."""
    audit_log = state.get("audit_log", [])
    entry = next((e for e in audit_log if e.get("sync_id") == sync_id), None)
    if entry is None:
        return state, {"status": "not_found", "message": f"未找到审计记录 {sync_id}"}

    target_tasks = copy.deepcopy(entry.get("before_tasks", []))
    current_tasks = state.get("tasks", [])
    preview = {
        "status": "dry_run" if dry_run else "rolled_back",
        "rolled_back_sync_id": sync_id,
        "current_count": len(current_tasks),
        "restored_count": len(target_tasks),
        "target_source_label": entry.get("source_label", ""),
    }
    if dry_run:
        return state, preview

    timestamp = now_iso or utc_now_iso()
    new_state = copy.deepcopy(state)
    before_tasks = copy.deepcopy(new_state.get("tasks", []))
    new_state["tasks"] = target_tasks
    new_rev = new_state.get("revision", 0) + 1
    new_state["revision"] = new_rev
    rollback_sync_id = f"sync_{new_rev:04d}_rb"
    new_state.setdefault("audit_log", []).append(
        {
            "sync_id": rollback_sync_id,
            "action": "rollback",
            "plan_id": "",
            "revision": new_rev,
            "source_label": f"rollback:{sync_id}",
            "timestamp": timestamp,
            "summary": {
                "added": 0,
                "updated": 0,
                "unchanged": 0,
                "total_after": len(target_tasks),
            },
            "created_ids": [],
            "updated_ids": [],
            "updated_details": [],
            "before_tasks": before_tasks,
            "rolled_back_to_before": sync_id,
        }
    )
    preview["sync_id"] = rollback_sync_id
    preview["revision"] = new_rev
    return new_state, preview


def filter_tasks(
    tasks: list[dict[str, Any]],
    status: str | None = None,
    owner: str | None = None,
    overdue_before: str | None = None,
    search: str | None = None,
) -> dict[str, Any]:
    """Filter tasks and return summary metrics."""
    status_filter = normalize_status(status) if status else None
    owner_filter = normalize_owner(owner).lower() if owner else None
    search_filter = search.strip().lower() if search else None
    cutoff, cutoff_warn = parse_due_date(overdue_before) if overdue_before else ("", None)

    matched: list[dict[str, Any]] = []
    for task in tasks:
        if status_filter and task.get("status") != status_filter:
            continue
        if owner_filter and owner_filter not in task.get("owner", "").lower():
            continue
        if cutoff and (not task.get("due_date") or task["due_date"] > cutoff):
            continue
        if search_filter:
            haystack = f"{task.get('id','')} {task.get('title','')} {task.get('owner','')} {task.get('notes','')}".lower()
            if search_filter not in haystack:
                continue
        matched.append(task)

    summary = {
        "total": len(tasks),
        "filtered": len(matched),
        "open": sum(1 for t in tasks if t.get("status") == "open"),
        "in_progress": sum(1 for t in tasks if t.get("status") == "in_progress"),
        "done": sum(1 for t in tasks if t.get("status") == "done"),
        "cancelled": sum(1 for t in tasks if t.get("status") == "cancelled"),
        "missing_owner": sum(1 for t in tasks if not t.get("owner")),
        "missing_due_date": sum(1 for t in tasks if not t.get("due_date")),
    }
    res: dict[str, Any] = {"summary": summary, "tasks": matched}
    if cutoff_warn:
        res["warning"] = cutoff_warn
    return res


def export_tasks(
    tasks: list[dict[str, Any]],
    fmt: str = "markdown",
    include_done: bool = True,
) -> str:
    """Export backlog tasks to markdown, csv, or json."""
    rows = [t for t in tasks if include_done or t.get("status") != "done"]
    fmt_lower = fmt.strip().lower()

    if fmt_lower == "json":
        return json.dumps(
            {"exported_at": utc_now_iso(), "count": len(rows), "tasks": rows},
            ensure_ascii=False,
            indent=2,
        )

    if fmt_lower == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["ID", "外部编号", "任务", "负责人", "截止日期", "状态", "优先级", "来源", "备注", "更新时间"])
        for t in rows:
            writer.writerow(
                [
                    t.get("id", ""),
                    t.get("external_id", ""),
                    t.get("title", ""),
                    t.get("owner", ""),
                    t.get("due_date", ""),
                    t.get("status", ""),
                    t.get("priority", ""),
                    t.get("source_label", ""),
                    t.get("notes", ""),
                    t.get("updated_at", ""),
                ]
            )
        return buf.getvalue()

    # Default: Markdown
    lines = ["# 会议待办任务清单", ""]
    if not rows:
        lines.append("_暂无任务_")
        return "\n".join(lines)

    lines.append("## 勾选清单")
    for t in rows:
        mark = "x" if t.get("status") == "done" else " "
        meta = []
        if t.get("priority"):
            meta.append(t["priority"])
        if t.get("owner"):
            meta.append(f"@{t['owner']}")
        else:
            meta.append("负责人待定")
        if t.get("due_date"):
            meta.append(f"截止 {t['due_date']}")
        meta_str = " · ".join(meta)
        lines.append(f"- [{mark}] [{t['id']}] {t['title']} ({meta_str})")

    lines.extend(["", "## 汇总表", "", "| ID | 任务 | 负责人 | 截止日期 | 状态 | 优先级 |", "| --- | --- | --- | --- | --- | --- |"])
    for t in rows:
        lines.append(
            f"| {t['id']} | {t['title']} | {t.get('owner') or '待定'} | "
            f"{t.get('due_date') or '待定'} | {t.get('status', 'open')} | {t.get('priority') or '-'} |"
        )
    return "\n".join(lines)


def format_plan_markdown(plan: dict[str, Any]) -> str:
    """Format a sync plan into a concise, scannable Markdown preview."""
    s = plan["summary"]
    lines = [
        f"### 同步预览 `{plan['plan_id']}`（来源：{plan['source_label']}）",
        f"- 新增：**{s['added']}** | 更新：**{s['updated']}** | 无变化：**{s['unchanged']}** | 预警：**{s['warnings']}**",
        f"- 确认后预计总任务数：**{s['projected_total']}**（当前版本：`rev {plan['base_revision']}`）",
    ]
    if plan["added"]:
        lines.append("\n**将新增：**")
        for item in plan["added"]:
            tag = f"[{item['external_id']}] " if item.get("external_id") else ""
            lines.append(
                f"- + {tag}{item['title']} | 负责人：{item['owner'] or '待定'} | "
                f"截止：{item['due_date'] or '待定'} | 状态：{item['status']}"
            )
    if plan["updated"]:
        lines.append("\n**将更新：**")
        for upd in plan["updated"]:
            diff_parts = [f"{k}: `{v['before'] or '空'}` → `{v['after'] or '空'}`" for k, v in upd["changes"].items()]
            lines.append(f"- ~ [{upd['task_id']}] {upd['title']}（{'; '.join(diff_parts)}）")
    if plan["warnings"]:
        lines.append("\n**校验预警：**")
        for w in plan["warnings"]:
            lines.append(f"- ⚠️ {w}")

    lines.append(
        f"\n> 当前**尚未修改**任务库。如需生效，请确认并调用 `meeting_task_apply_sync(plan_id=\"{plan['plan_id']}\")`。"
    )
    return "\n".join(lines)
