"""Require a CUA reset before retrying a JS call abandoned at the MRTR limit."""

import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from urllib.parse import quote

MRTR_ERROR = "input_required did not complete within 10 MRTR rounds"
RESET_REASON = (
    "The previous CUA call reached the MRTR limit. Call cua_repl.js_reset first, "
    "then reinitialize the app or tab and check its current state before retrying."
)

# Bound the index range even on the first CUA call in a long thread.
RECENT_CALLS = """
    SELECT json_extract(item_json, '$.tool'), json_extract(item_json, '$.status'),
           json_extract(item_json, '$.error.message')
    FROM thread_items INDEXED BY idx_thread_items_page
    WHERE thread_id = :session
      AND rollout_ordinal > (
          SELECT max(rollout_ordinal) FROM thread_items INDEXED BY idx_thread_items_page
          WHERE thread_id = :session
      ) - 512
      AND item_type = 'mcpToolCall'
      AND completed_at_ms BETWEEN :now - 300000 AND :now
      AND json_extract(item_json, '$.server') = 'cua_repl'
    ORDER BY rollout_ordinal DESC
"""


def needs_reset(session: str) -> bool:
    home = os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex")
    history = os.path.join(home, "thread_history_1.sqlite")
    # Path.as_uri() loads urllib.request and its HTTP stack on every call in Python 3.15.
    uri = f"file:{quote(history)}?mode=ro"
    params = {"session": session, "now": time.time_ns() // 1_000_000}
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
        for tool, status, message in db.execute(RECENT_CALLS, params):
            if tool in ("js", "js_reset") and status == "completed":
                return False
            if tool == "js" and status == "failed" and isinstance(message, str):
                if message.rstrip().rpartition("\n")[2].strip() == MRTR_ERROR:
                    return True
    return False


def main() -> None:
    try:
        payload = json.load(sys.stdin)
        if payload["tool_name"] != "mcp__cua_repl__js":
            return
        session = payload["session_id"]
        if not isinstance(session, str) or not session or not needs_reset(session):
            return
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error):
        return
    decision = {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": RESET_REASON,
    }
    print(json.dumps({"hookSpecificOutput": decision}))


if __name__ == "__main__":
    main()
