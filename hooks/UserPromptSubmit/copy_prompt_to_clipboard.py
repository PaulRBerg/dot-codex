#!/usr/bin/env -S uv run python
"""Copy interactive Codex prompt prose to Raycast clipboard history.

UserPromptSubmit sends stdout to the model. Keep it empty, warn on stderr,
and exit successfully even if the clipboard is unavailable.
"""

import ctypes
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

PBCOPY = "/usr/bin/pbcopy"

LONG_LINE_CHARS = 400
MAX_CHARS = 8000
MAX_LINES = 150
MIN_PROMPT_CHARS = 50
SHORT_ID_CHARS = 8
MAX_LABEL_CHARS = 32
MAX_SESSION_HEADER_BYTES = 1024 * 1024
MAX_PARENT_HOPS = 6
CODEX_VALUE_OPTIONS = {
    "-c",
    "--config",
    "--enable",
    "--disable",
    "--remote",
    "--remote-auth-token-env",
    "--env",
    "-i",
    "--image",
    "-m",
    "--model",
    "--local-provider",
    "-p",
    "--profile",
    "-s",
    "--sandbox",
    "-C",
    "--cd",
    "--add-dir",
    "-a",
    "--ask-for-approval",
}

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
    r"(?:<(?:subagent_notification|task-notification|send_user_message_question_reply"
    r"|heartbeat|codex_delegation|agent_message_board_notification|realtime_delegation"
    r"|codex_automation_message|codex_multi_user_message)(?=[\s>])"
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
INTERACTIVE_SOURCES = ("cli", "vscode")
SOURCE_KEYS = (
    "event_source",
    "eventSource",
    "origin",
    "prompt_kind",
    "promptKind",
    "prompt_source",
    "promptSource",
    "session_kind",
    "sessionKind",
    "source",
)
SOURCE_RULES = (
    (("thread_source", "threadSource", "role", "actor", "author", "sender"), ("user",)),
    (("originator", "client"), ("codex-tui", "codex_cli_rs", "codex_vscode", "Codex Desktop")),
    (SOURCE_KEYS, (*INTERACTIVE_SOURCES, "codex", "user", "human", "interactive")),
)


def sanitize_prompt(prompt: str) -> str:
    """Keep only prose, cutting the bounded head at whole-line boundaries."""
    text = TERMINAL_ESCAPE_RE.sub("", prompt)
    text = CONTROL_CHARACTER_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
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


def _records(data: dict[str, Any], keys: tuple[str, ...]) -> Iterator[dict[str, Any]]:
    """Inspect top-level fields first, then the named children in order."""
    yield data
    for key in keys:
        child = data.get(key)
        if isinstance(child, dict):
            yield child


def _has_non_human_source(data: dict[str, Any]) -> bool:
    """Reject conflicting provenance even when the thread belongs to a user."""
    for record in _records(data, (*NESTED_METADATA_KEYS, "message", "metadata")):
        if record.get("agent_id") is not None or record.get("agentId") is not None:
            return True
        for keys, allowed in SOURCE_RULES:
            if any(key in record and record[key] not in allowed for key in keys):
                return True
    return False


def _is_user_session(data: dict[str, Any]) -> bool:
    """Codex exec also reports thread_source=user, so a supplied transcript must be interactive."""
    if _has_non_human_source(data):
        return False

    transcript = data.get("transcript_path")
    if transcript is None:
        return data.get("thread_source") == "user" or data.get("source") in INTERACTIVE_SOURCES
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
    payload = record.get("payload")
    return (
        isinstance(payload, dict)
        and payload.get("source") in INTERACTIVE_SOURCES
        and not _has_non_human_source(payload)
    )


def _codex_args(pid: int) -> Iterator[str]:
    """Read only the nearest Codex argv. ps flattens spaces in paths and prompts."""
    mib = (ctypes.c_int * 3)(1, 49, pid)  # Darwin CTL_KERN, KERN_PROCARGS2
    raw = bytearray(os.sysconf("SC_ARG_MAX"))
    size = ctypes.c_size_t(len(raw))
    buffer = (ctypes.c_char * len(raw)).from_buffer(raw)
    if ctypes.CDLL(None).sysctl(mib, len(mib), buffer, ctypes.byref(size), None, ctypes.c_size_t()):
        raise OSError

    # argc, executable path, padding, argv. Never parse the following environment.
    argc = int.from_bytes(raw[:4], sys.byteorder, signed=True)
    if argc < 1:
        raise ValueError
    start = raw.index(0, 4, size.value)
    while start < size.value and raw[start] == 0:
        start += 1
    for index in range(argc):
        end = raw.index(0, start, size.value)
        if index:
            yield os.fsdecode(bytes(raw[start:end]))
        start = end + 1


def _interactive_invocation() -> bool:
    """A local exec resume retains the original interactive transcript header."""
    if sys.platform != "darwin":
        return False
    pid = os.getppid()
    try:
        for _ in range(MAX_PARENT_HOPS):
            if pid <= 1:
                break
            parent, executable = subprocess.check_output(
                ["/bin/ps", "-ww", "-p", str(pid), "-o", "ppid=", "-o", "comm="],
                stderr=subprocess.DEVNULL,
                timeout=0.25,
                text=True,
            ).split(maxsplit=1)
            if Path(executable.strip()).name in (
                "codex",
                "codex-aarch64-apple-darwin",
                "codex-x86_64-apple-darwin",
            ):
                args = _codex_args(pid)
                for arg in args:
                    if arg in CODEX_VALUE_OPTIONS:
                        next(args)
                    elif arg == "--" or not arg.startswith("-"):
                        return arg not in ("exec", "e")
                return True
            pid = int(parent)
    except (OSError, ValueError, StopIteration, subprocess.SubprocessError):
        pass
    return False


def _first_string(data: dict[str, Any], keys: tuple[str, ...]) -> str:
    for record in _records(data, NESTED_METADATA_KEYS):
        for key in keys:
            value = record.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _safe_metadata_value(value: str, max_chars: int) -> str:
    """Normalize a metadata value for a compact bracketed prefix."""
    text = re.sub(r"\s+", "-", value.strip())
    text = METADATA_VALUE_RE.sub("", text)
    return text[:max_chars].strip("-")


def _short_identifier(value: str) -> str:
    """Shorten a UUID, thread URL or plain identifier for clipboard history."""
    match = UUID_RE.search(value)
    if match:
        return match.group(1).lower()

    text = value.removeprefix("codex://threads/")
    return _safe_metadata_value(text, SHORT_ID_CHARS)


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


def _path_reference(path: Path) -> str:
    """Return a short stable reference for non-git directories."""
    try:
        value = str(path.resolve())
    except OSError:
        value = str(path)
    return hashlib.sha1(value.encode("utf-8")).hexdigest()[:SHORT_ID_CHARS]


def build_metadata_prefix(data: dict[str, Any]) -> str:
    """Prefer the remote name and thread ID, falling back to local Git or path data."""
    cwd = Path(_first_string(data, CWD_KEYS)).expanduser().absolute()
    remote = _git_output(cwd, "config", "--get", "remote.origin.url")
    match = GIT_REMOTE_PATH_RE.search(remote)
    project = _safe_metadata_value(match.group(1), MAX_LABEL_CHARS) if match else ""

    thread_id = _short_identifier(_first_string(data, THREAD_ID_KEYS))
    if thread_id:
        reference = f"thread:{thread_id}"
    else:
        head = _git_output(cwd, "rev-parse", "--short=8", "HEAD")
        reference = f"ref:{head}" if head else ""

    if not project or not reference:
        root = Path(_git_output(cwd, "rev-parse", "--show-toplevel") or cwd)
        project = project or _safe_metadata_value(root.name or str(root), MAX_LABEL_CHARS)
        reference = reference or f"ref:{_path_reference(root)}"

    return f"[repo:{project} {reference}]" if project else f"[{reference}]"


def format_clipboard_prompt(prompt: str, data: dict[str, Any]) -> str:
    """Sanitize a prompt and prepend compact source metadata."""
    if not _is_user_session(data):
        return ""

    text = sanitize_prompt(prompt)
    if len(" ".join(text.split())) < MIN_PROMPT_CHARS or not _interactive_invocation():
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
