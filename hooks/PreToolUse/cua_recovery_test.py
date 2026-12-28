"""Exercise the CUA PreToolUse hook against an isolated Codex history."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HOOK = Path(__file__).with_name("cua_recovery.py")
JS = "mcp__cua_repl__js"
ERROR = "input_required did not complete within 10 MRTR rounds"


class CuaRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="cua #? ")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.history = self.home / "thread_history_1.sqlite"
        self.db = sqlite3.connect(self.history, autocommit=True)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE thread_items (
                thread_id TEXT, rollout_ordinal INTEGER, item_type TEXT,
                completed_at_ms INTEGER, item_json TEXT
            );
            CREATE UNIQUE INDEX idx_thread_items_page ON thread_items(thread_id, rollout_ordinal);
        """)

    def record(
        self, ordinal, *, session="current", age=1, server="cua_repl", tool="js", error=None
    ):
        item = {
            "server": server,
            "tool": tool,
            "status": "failed" if error else "completed",
            "error": {"message": error} if error else None,
            "result": {"content": ERROR},
        }
        completed = time.time_ns() // 1_000_000 - age * 1000
        self.db.execute(
            "INSERT INTO thread_items VALUES (?, ?, 'mcpToolCall', ?, ?)",
            (session, ordinal, completed, json.dumps(item)),
        )

    def run_hook(self, tool=JS, session="current"):
        result = subprocess.run(
            [sys.executable, "-I", "-S", HOOK],
            env=os.environ | {"CODEX_HOME": str(self.home)},
            input=json.dumps({"tool_name": tool, "session_id": session}),
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        )
        self.assertEqual(result.stderr, "")
        return result.stdout

    def test_denies_only_js_until_successful_reset(self):
        self.record(1, error=f"tool call failed\n\nCaused by:\n    {ERROR}")
        self.record(2, tool="js_reset", error="failed reset")
        self.record(3, error="denied by PreToolUse")
        self.record(4, server="another_repl")
        self.record(5, session="another")
        self.assertEqual(self.run_hook("mcp__cua_repl__js_reset"), "")
        self.assertEqual(self.run_hook(session="another"), "")
        decision = json.loads(self.run_hook())["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertEqual(decision["hookEventName"], "PreToolUse")
        self.assertIn("cua_repl.js_reset", decision["permissionDecisionReason"])
        self.assertNotIn("updatedInput", decision)
        self.record(6, tool="js_reset")
        self.assertEqual(self.run_hook(), "")

    def test_successful_js_clears_the_guard(self):
        self.record(1, error=ERROR)
        self.record(2)
        self.assertEqual(self.run_hook(), "")

    def test_only_recent_matching_errors_count(self):
        self.record(1, error=ERROR, age=301)
        self.record(2, tool="js_reset", error=ERROR)
        self.record(3, server="another_repl", error=ERROR)
        self.record(4, error=ERROR + " (unrelated)")
        self.record(5, error=ERROR, session="another")
        self.assertEqual(self.run_hook(), "")

    def test_lookback_is_bounded_even_without_a_recent_call(self):
        self.record(1, error=ERROR)
        self.record(513, server="other")
        self.assertEqual(self.run_hook(), "")

    def test_malformed_locked_or_missing_history_does_not_block(self):
        self.record(1, error=ERROR)
        self.db.execute("BEGIN EXCLUSIVE")
        self.assertEqual(self.run_hook(), "")
        self.db.execute("ROLLBACK")
        self.db.execute(
            "INSERT INTO thread_items VALUES ('current', 2, 'mcpToolCall', ?, '{')",
            (time.time_ns() // 1_000_000,),
        )
        self.assertEqual(self.run_hook(), "")
        self.db.close()
        self.history.unlink()
        self.assertEqual(self.run_hook(), "")
        self.assertFalse(self.history.exists())

    def test_registration(self):
        config = json.loads((HOOK.parents[2] / "hooks.json").read_text())
        groups = [g for g in config["hooks"]["PreToolUse"] if g["matcher"] == f"^{JS}$"]
        self.assertEqual(len(groups), 1)
        self.assertEqual(
            groups[0]["hooks"],
            [
                {
                    "command": "/Users/prb/.local/bin/python3 -I -S /Users/prb/.codex/hooks/PreToolUse/cua_recovery.py",
                    "timeout": 2,
                    "type": "command",
                }
            ],
        )
