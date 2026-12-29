"""Unit tests for meeting-task-sync core engine."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import core


class TestMeetingTaskSyncCore(unittest.TestCase):
    def setUp(self) -> None:
        self.v1 = (ROOT / "examples" / "meeting_v1.md").read_text(encoding="utf-8")
        self.v2 = (ROOT / "examples" / "meeting_v2_updated.md").read_text(encoding="utf-8")
        self.v3 = (ROOT / "examples" / "meeting_v3_warnings.md").read_text(encoding="utf-8")

    def test_case1_incremental_sync_no_duplicates(self) -> None:
        state = core.empty_state()

        # First import (v1): 3 added
        items1, warn1 = core.normalize_incoming_items(notes_text=self.v1)
        self.assertEqual(len(items1), 3)
        self.assertEqual(warn1, [])
        plan1 = core.build_sync_plan(state, items1, warn1, source_label="meeting_v1.md")
        self.assertEqual(plan1["summary"]["added"], 3)
        self.assertEqual(plan1["summary"]["updated"], 0)
        self.assertEqual(plan1["summary"]["projected_total"], 3)

        # Before apply, state must remain empty (two-phase safety)
        state = core.stage_plan(state, plan1)
        self.assertEqual(len(state["tasks"]), 0)

        # Apply v1
        state, res1 = core.apply_sync_plan(state, plan1["plan_id"], now_iso="2027-01-05T10:00:00+00:00")
        self.assertEqual(res1["status"], "applied")
        self.assertEqual(res1["total_tasks"], 3)

        # Second import (v2): T-02 due_date updated, T-03 status -> done, T-01 unchanged
        items2, warn2 = core.normalize_incoming_items(notes_text=self.v2)
        plan2 = core.build_sync_plan(state, items2, warn2, source_label="meeting_v2_updated.md")
        self.assertEqual(plan2["summary"]["added"], 0)
        self.assertEqual(plan2["summary"]["updated"], 2)
        self.assertEqual(plan2["summary"]["unchanged"], 1)
        self.assertEqual(plan2["summary"]["projected_total"], 3)

        state = core.stage_plan(state, plan2)
        state, res2 = core.apply_sync_plan(state, plan2["plan_id"], now_iso="2027-01-06T10:00:00+00:00")
        self.assertEqual(res2["status"], "applied")
        self.assertEqual(res2["total_tasks"], 3)

        by_id = {t["id"]: t for t in state["tasks"]}
        self.assertEqual(by_id["T-02"]["due_date"], "2027-01-10")
        self.assertEqual(by_id["T-03"]["status"], "done")
        self.assertEqual(by_id["T-01"]["status"], "open")

    def test_case2_warnings_and_idempotent_replay(self) -> None:
        state = core.empty_state()
        items1, warn1 = core.normalize_incoming_items(notes_text=self.v1)
        plan1 = core.build_sync_plan(state, items1, warn1, source_label="v1")
        state = core.stage_plan(state, plan1)
        state, res1 = core.apply_sync_plan(state, plan1["plan_id"])
        self.assertEqual(res1["status"], "applied")

        # Re-applying the same plan_id must be idempotent
        state_after_replay, replay = core.apply_sync_plan(state, plan1["plan_id"])
        self.assertEqual(replay["status"], "already_applied")
        self.assertEqual(len(state_after_replay["tasks"]), 3)
        self.assertEqual(len(state_after_replay["audit_log"]), 1)

        # Markdown table with owner conflict, missing owner, and invalid date 2027-02-30
        items3, warn3 = core.normalize_incoming_items(notes_text=self.v3)
        self.assertEqual(len(items3), 2)
        self.assertTrue(any("2027-02-30" in w for w in warn3))
        self.assertTrue(any("缺少明确负责人" in w for w in warn3))

        plan3 = core.build_sync_plan(state, items3, warn3, source_label="v3")
        self.assertTrue(any("负责人变更冲突" in w for w in plan3["warnings"]))

    def test_case3_rollback_and_export(self) -> None:
        state = core.empty_state()
        items1, _ = core.normalize_incoming_items(notes_text=self.v1)
        plan1 = core.build_sync_plan(state, items1, [], source_label="v1")
        state = core.stage_plan(state, plan1)
        state, _ = core.apply_sync_plan(state, plan1["plan_id"])

        items3, warn3 = core.normalize_incoming_items(notes_text=self.v3)
        plan3 = core.build_sync_plan(state, items3, warn3, source_label="v3")
        state = core.stage_plan(state, plan3)
        state, res3 = core.apply_sync_plan(state, plan3["plan_id"])
        self.assertEqual(res3["total_tasks"], 4)

        # Dry run rollback
        state_dry, dry_res = core.rollback_before_sync(state, res3["sync_id"], dry_run=True)
        self.assertEqual(dry_res["status"], "dry_run")
        self.assertEqual(dry_res["restored_count"], 3)
        self.assertEqual(len(state_dry["tasks"]), 4)

        # Execute rollback
        state, rb_res = core.rollback_before_sync(state, res3["sync_id"], dry_run=False)
        self.assertEqual(rb_res["status"], "rolled_back")
        self.assertEqual(len(state["tasks"]), 3)
        by_id = {t["id"]: t for t in state["tasks"]}
        self.assertEqual(by_id["T-01"]["owner"], "张三")

        # Export formats
        md = core.export_tasks(state["tasks"], fmt="markdown")
        self.assertIn("- [ ] [T-01]", md)
        self.assertIn("| T-02 |", md)

        csv_out = core.export_tasks(state["tasks"], fmt="csv")
        self.assertIn("T-01", csv_out)
        self.assertIn("张三", csv_out)

        json_out = json.loads(core.export_tasks(state["tasks"], fmt="json"))
        self.assertEqual(json_out["count"], 3)

    def test_manual_update_and_filter(self) -> None:
        state = core.empty_state()
        items = [{"title": "编写上线公告", "owner": "周七", "due_date": "2027-01-09", "priority": "P1"}]
        norm, _ = core.normalize_incoming_items(items=items)
        plan = core.build_sync_plan(state, norm, [], source_label="inline")
        state = core.stage_plan(state, plan)
        state, _ = core.apply_sync_plan(state, plan["plan_id"])

        state, upd = core.update_single_task(state, "T-001", status="done")
        self.assertEqual(upd["status"], "updated")
        filtered = core.filter_tasks(state["tasks"], status="done", owner="周七")
        self.assertEqual(filtered["summary"]["filtered"], 1)


if __name__ == "__main__":
    unittest.main()
