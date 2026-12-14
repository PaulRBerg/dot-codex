#!/usr/bin/env -S uv run python
"""Copy submitted Codex prompts to the macOS clipboard for Raycast history.

Keep interactive prompt prose in Raycast history. Omit marked pastes, images,
fenced code, long lines and oversized tails.

Codex can add UserPromptSubmit stdout to developer context, so this hook writes
nothing to stdout. Warnings go to stderr and every error path exits 0 to avoid
breaking prompt submission.

Set ``CODEX_CLIP_DEBUG=1`` to append raw stdin to ``.debug.jsonl`` next to this
script for checking how Codex represents prompts and pasted content.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

PBCOPY = "/usr/bin/pbcopy"

LONG_LINE_CHARS = 400
MAX_CHARS = 8000
MAX_LINES = 150
MIN_PROMPT_CHARS = 50
SHORT_ID_CHARS = 8
MAX_SESSION_HEADER_BYTES = 1024 * 1024

MARKER_RE = re.compile(
    r"\[(?:Pasted|code|(?:Pasted text|Image|\.\.\.Truncated text) #\d+(?: \+\d+ lines)?\.*"
    r"|Pasted Content [\d,]+ chars|codex-clipboard-[^\]\n]*\.png \d+x\d+)\]"
)
PASTE_BLOCK_RE = re.compile(
    r'<pasted_content(?:\s+id="([^"\n]*)")?\s*>.*?(?:</pasted_content(?:\s+id="\1")?\s*>|\Z)',
    re.DOTALL,
)
FENCE_RE = re.compile(
    r"^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?^[ \t]*\1[ \t]*$",
    re.MULTILINE | re.DOTALL,
)
UNTERMINATED_FENCE_RE = re.compile(
    r"^[ \t]*(?:`{3,}|~{3,}).*\Z",
    re.MULTILINE | re.DOTALL,
)
BLANK_LINES_RE = re.compile(r"\n{3,}")
TERMINAL_ESCAPE_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-_])")
CONTROL_CHARACTER_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
METADATA_VALUE_RE = re.compile(r"[^A-Za-z0-9._/@:-]+")
UUID_RE = re.compile(r"\b([0-9a-fA-F]{8})-[0-9a-fA-F-]{8,}\b")
GIT_REMOTE_PATH_RE = re.compile(r"[:/]([^/:]+?)(?:\.git)?/?$")
CLIPBOARD_PREFIX_RE = re.compile(
    r"\A\s*\[repo:[^\]\n]+ (?:session|thread|ref):[^\]\n]+\]\s*", re.IGNORECASE
)
GENERATED_PROMPT_RE = re.compile(
    r"\A\s*"
    r"(?:<(?:subagent_notification|task-notification|send_user_message_question_reply)(?=[\s>])"
    r"|You are the unattended repair agent for Circadian\b)",
    re.IGNORECASE,
)

CWD_KEYS = (
    "cwd",
    "working_dir",
    "workingDirectory",
    "workspace",
    "workspace_root",
    "workspaceRoot",
    "project_path",
    "projectPath",
)
THREAD_ID_KEYS = (
    "thread_id",
    "threadId",
    "session_id",
    "sessionId",
    "conversation_id",
    "conversationId",
)
NESTED_METADATA_KEYS = ("thread", "session", "conversation", "turn", "workspace")
PROMPT_SOURCE_KEYS = (
    "actor",
    "author",
    "client",
    "event_source",
    "eventSource",
    "origin",
    "originator",
    "prompt_kind",
    "promptKind",
    "prompt_source",
    "promptSource",
    "role",
    "sender",
    "session_kind",
    "sessionKind",
    "source",
    "thread_source",
    "threadSource",
)
NESTED_SOURCE_KEYS = (*NESTED_METADATA_KEYS, "message", "metadata")
INTERACTIVE_SOURCES = ("cli", "vscode")
INTERACTIVE_CLIENTS = ("codex-tui", "codex_cli_rs", "codex_vscode", "Codex Desktop")


def _strip_terminal_controls(text: str) -> str:
    """Remove terminal responses and control bytes from captured prompt text."""
    text = TERMINAL_ESCAPE_RE.sub("", text)
    return CONTROL_CHARACTER_RE.sub("", text)


def sanitize_prompt(prompt: str) -> str:
    """Keep only prose, cutting the bounded head at whole-line boundaries."""
    text = _strip_terminal_controls(prompt).replace("\r\n", "\n").replace("\r", "\n")
    text = PASTE_BLOCK_RE.sub("", text)
    text = MARKER_RE.sub("", text)
    text = FENCE_RE.sub("", text)
    text = UNTERMINATED_FENCE_RE.sub("", text)
    text = CLIPBOARD_PREFIX_RE.sub("", text)
    # Check before a long line can hide the opening tag, and again after trimming.
    if GENERATED_PROMPT_RE.match(text):
        return ""
    text = "\n".join(line.rstrip() for line in text.split("\n") if len(line) <= LONG_LINE_CHARS)
    text = BLANK_LINES_RE.sub("\n\n", text).strip()
    if GENERATED_PROMPT_RE.match(text):
        return ""

    lines = text.split("\n", MAX_LINES)[:MAX_LINES]
    head = "\n".join(lines)
    if len(head) > MAX_CHARS:
        head = head[: MAX_CHARS + 1].rsplit("\n", 1)[0]
    return head.rstrip()


def _has_non_human_source(data: dict[str, Any]) -> bool:
    """Reject conflicting provenance even when the thread belongs to a user."""
    for record in (data, *(data.get(key) for key in NESTED_SOURCE_KEYS)):
        if not isinstance(record, dict):
            continue
        if record.get("agent_id") is not None or record.get("agentId") is not None:
            return True
        for key in PROMPT_SOURCE_KEYS:
            if key not in record:
                continue
            value = record[key]
            if key in ("originator", "client"):
                if value not in INTERACTIVE_CLIENTS:
                    return True
            elif key in ("thread_source", "threadSource", "role", "actor", "author", "sender"):
                if value != "user":
                    return True
            elif value not in (*INTERACTIVE_SOURCES, "codex", "user", "human", "interactive"):
                return True
    return False


def _is_user_session(data: dict[str, Any]) -> bool:
    """Verify session provenance before writing to the clipboard.

    Codex exec also records thread_source=user. Require an interactive source
    in the bounded transcript header whenever a transcript is supplied.
    Unknown provenance skips the clipboard write without blocking the prompt.
    """
    if _has_non_human_source(data):
        return False

    transcript = data.get("transcript_path")
    if transcript is not None:
        if not isinstance(transcript, str):
            return False
        try:
            path = Path(transcript)
            if not path.is_file():
                return False
            with path.open("rb") as stream:
                header = stream.readline(MAX_SESSION_HEADER_BYTES + 1)
            if len(header) > MAX_SESSION_HEADER_BYTES:
                return False
            record = json.loads(header)
        except (OSError, ValueError, RecursionError):
            return False
        if not isinstance(record, dict) or record.get("type") != "session_meta":
            return False
        data = record.get("payload")
        if not isinstance(data, dict) or _has_non_human_source(data):
            return False

        return data.get("source") in INTERACTIVE_SOURCES

    return data.get("thread_source") == "user" or data.get("source") in INTERACTIVE_SOURCES


def _first_string(data: dict[str, Any], keys: tuple[str, ...]) -> str:
    """Return the first non-empty string found at top level or one level deep."""
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()

    for parent_key in NESTED_METADATA_KEYS:
        parent = data.get(parent_key)
        if not isinstance(parent, dict):
            continue
        for key in keys:
            value = parent.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()

    return ""


def _safe_metadata_value(value: str, max_chars: int) -> str:
    """Normalize a metadata value for a compact bracketed prefix."""
    text = re.sub(r"\s+", "-", value.strip())
    text = METADATA_VALUE_RE.sub("", text)
    return text[:max_chars].strip("-")


def _short_identifier(value: str) -> str:
    """Return a short readable identifier from a thread/session-ish value."""
    match = UUID_RE.search(value)
    if match:
        return match.group(1).lower()

    text = value.removeprefix("codex://threads/")
    return _safe_metadata_value(text, SHORT_ID_CHARS)


def _session_cwd(data: dict[str, Any]) -> Path:
    """Return the session cwd from hook data when present, otherwise process cwd."""
    value = _first_string(data, CWD_KEYS)
    if not value:
        return Path.cwd()

    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path


def _git_output(cwd: Path, *args: str) -> str:
    """Run a short git query and return stripped stdout, or empty on failure."""
    try:
        return subprocess.check_output(
            ["git", "-C", str(cwd), *args],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _repo_root(cwd: Path) -> Path:
    """Return the git root for cwd, falling back to cwd."""
    root = _git_output(cwd, "rev-parse", "--show-toplevel")
    if root:
        return Path(root)
    return cwd


def _repo_label(cwd: Path, repo_root: Path) -> str:
    """Return a compact repo label, preferring remote origin over folder name."""
    remote = _git_output(cwd, "config", "--get", "remote.origin.url")
    match = GIT_REMOTE_PATH_RE.search(remote)
    if match:
        label = _safe_metadata_value(match.group(1), 32)
        if label:
            return label

    return _safe_metadata_value(repo_root.name or str(repo_root), 32)


def _path_reference(path: Path) -> str:
    """Return a short stable reference for non-git directories."""
    try:
        value = str(path.resolve())
    except OSError:
        value = str(path)
    return hashlib.sha1(value.encode("utf-8")).hexdigest()[:SHORT_ID_CHARS]


def build_metadata_prefix(data: dict[str, Any]) -> str:
    """Build a short provenance prefix for clipboard history."""
    cwd = _session_cwd(data)
    repo_root = _repo_root(cwd)
    project = _repo_label(cwd, repo_root)

    parts = []
    if project:
        parts.append(f"repo:{project}")

    thread_id = _short_identifier(_first_string(data, THREAD_ID_KEYS))
    if thread_id:
        parts.append(f"thread:{thread_id}")
    else:
        ref = _git_output(cwd, "rev-parse", "--short=8", "HEAD")
        parts.append(f"ref:{ref or _path_reference(repo_root)}")

    return f"[{' '.join(parts)}]" if parts else ""


def format_clipboard_prompt(prompt: str, data: dict[str, Any]) -> str:
    """Sanitize a prompt and prepend compact source metadata."""
    if not _is_user_session(data):
        return ""

    text = sanitize_prompt(prompt)
    if len(" ".join(text.split())) < MIN_PROMPT_CHARS:
        return ""

    try:
        prefix = build_metadata_prefix(data)
    except Exception as exc:  # noqa: BLE001 - hook must fail open.
        print(f"Warning: metadata prefix failed: {exc}", file=sys.stderr)
        return text
    return f"{prefix}\n{text}" if prefix else text


def _maybe_debug(raw: str) -> None:
    """Append raw stdin to a debug log when CODEX_CLIP_DEBUG=1."""
    if os.environ.get("CODEX_CLIP_DEBUG") != "1":
        return

    try:
        debug_path = Path(__file__).parent / ".debug.jsonl"
        with debug_path.open("a", encoding="utf-8") as fh:
            fh.write(raw)
            if not raw.endswith("\n"):
                fh.write("\n")
    except OSError:
        pass


def main() -> None:
    """Run the hook."""
    raw = sys.stdin.read()
    _maybe_debug(raw)

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        sys.exit(0)

    if not isinstance(data, dict):
        sys.exit(0)

    prompt = data.get("prompt", "")
    if not isinstance(prompt, str):
        sys.exit(0)
    text = format_clipboard_prompt(prompt, data)
    if not text:
        sys.exit(0)

    try:
        result = subprocess.run(
            [PBCOPY],
            input=text,
            encoding="utf-8",
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Warning: pbcopy failed: {exc}", file=sys.stderr)
        sys.exit(0)

    if result.returncode != 0:
        print(
            f"Warning: pbcopy exited {result.returncode}: {result.stderr.strip()}",
            file=sys.stderr,
        )

    sys.exit(0)


if __name__ == "__main__":
    main()
