"""Integration tests for meeting-task-sync plugin handlers using a fake PluginStorage."""

from __future__ import annotations

import asyncio
import copy
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main as plugin_main  # noqa: E402


class _MemoryStorage:
    def __init__(self) -> None:
        self.json_store: dict[str, Any] = {}
        self.bytes_store: dict[str, bytes] = {}

    async def aread_json(self, name: str, default: Any = None) -> Any:
        if name not in self.json_store:
            return default
        return copy.deepcopy(self.json_store[name])

    async def awrite_json(self, name: str, value: Any) -> None:
        self.json_store[name] = copy.deepcopy(value)

    async def awrite_bytes(self, name: str, data: bytes) -> None:
        self.bytes_store[name] = bytes(data)


def _extract_json(result_text: str) -> dict[str, Any]:
    marker = "```json\n"
    start = result_text.index(marker) + len(marker)
    end = result_text.index("\n```", start)
    return json.loads(result_text[start:end])


class TestPluginHandlers(unittest.TestCase):
    def test_end_to_end_workflow(self) -> None:
        storage = _MemoryStorage()
        call = SimpleNamespace(storage=storage)

        v1 = (ROOT / "examples" / "meeting_v1.md").read_text(encoding="utf-8")
        v2 = (ROOT / "examples" / "meeting_v2_updated.md").read_text(encoding="utf-8")
        v3 = (ROOT / "examples" / "meeting_v3_warnings.md").read_text(encoding="utf-8")

        async def scenario() -> None:
            # 1) Preview & apply v1
            prev1 = await plugin_main.handle_preview_sync(call, {"notes_text": v1, "source_label": "v1"})
            self.assertFalse(prev1.is_error)
            p1 = _extract_json(prev1.content[0].text)
            self.assertEqual(p1["summary"]["added"], 3)

            app1 = await plugin_main.handle_apply_sync(call, {"plan_id": p1["plan_id"]})
            self.assertFalse(app1.is_error)
            r1 = _extract_json(app1.content[0].text)
            self.assertEqual(r1["total_tasks"], 3)

            # 2) Idempotent replay
            replay = await plugin_main.handle_apply_sync(call, {"plan_id": p1["plan_id"]})
            rp = _extract_json(replay.content[0].text)
            self.assertEqual(rp["status"], "already_applied")

            # 3) Preview & apply v2 (no duplicates, 2 updated)
            prev2 = await plugin_main.handle_preview_sync(call, {"notes_text": v2, "source_label": "v2"})
            p2 = _extract_json(prev2.content[0].text)
            self.assertEqual(p2["summary"]["added"], 0)
            self.assertEqual(p2["summary"]["updated"], 2)
            app2 = await plugin_main.handle_apply_sync(call, {"plan_id": p2["plan_id"]})
            r2 = _extract_json(app2.content[0].text)
            self.assertEqual(r2["total_tasks"], 3)

            # 4) Preview & apply v3 (conflict + invalid date warnings)
            prev3 = await plugin_main.handle_preview_sync(call, {"notes_text": v3, "source_label": "v3"})
            p3 = _extract_json(prev3.content[0].text)
            self.assertGreaterEqual(p3["summary"]["warnings"], 3)
            app3 = await plugin_main.handle_apply_sync(call, {"plan_id": p3["plan_id"]})
            r3 = _extract_json(app3.content[0].text)
            self.assertEqual(r3["total_tasks"], 4)

            # 5) Rollback v3 and verify 3 tasks restored
            rb = await plugin_main.handle_audit_and_rollback(
                call, {"action": "rollback", "sync_id": r3["sync_id"]}
            )
            rb_data = _extract_json(rb.content[0].text)
            self.assertEqual(rb_data["status"], "rolled_back")
            self.assertEqual(rb_data["restored_count"], 3)

            # 6) Export CSV & save file
            exp = await plugin_main.handle_export(call, {"format": "csv", "save_file": True})
            self.assertFalse(exp.is_error)
            self.assertTrue(any(name.endswith(".csv") for name in storage.bytes_store))

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
