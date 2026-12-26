#!/usr/bin/env -S uv run python
"""Unit tests for the Codex prompt clipboard hook."""

import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

import copy_prompt_to_clipboard as hook


def _long_prompt() -> str:
    return "x" * hook.MIN_PROMPT_CHARS


def _mixed_prompt() -> str:
    return (
        f"{_long_prompt()}\n[Pasted]\n[code]\n[Image #1]\n"
        f'<pasted_content id="2">hidden</pasted_content id="2">\n'
        f"```\nhidden\n```\n{'z' * 401}"
    )


def _task_notification_prompt() -> str:
    return (
        "[repo:prb-finance session:3f017750]\n"
        "<task-notification>\n"
        "<task-id>bs2qp4eit</task-id>\n"
        '<summary>Monitor event: "Codex handoff wave 1"</summary>\n'
        f"<event>{'x' * hook.MIN_PROMPT_CHARS}</event>\n"
        "If this event is something the user would act on now, send a "
        "PushNotification. Routine or benign output doesn't need one.\n"
        "</task-notification>"
    )


OSC_COLOR_RESPONSE = "\x1b]11;rgb:2f4f/3403/3f33\x1b\\"


class TestSanitizePrompt(unittest.TestCase):
    def test_preserves_normal_prompt(self) -> None:
        self.assertEqual(hook.sanitize_prompt("hello **world**"), "hello **world**")

    def test_preserves_non_ascii(self) -> None:
        self.assertEqual(hook.sanitize_prompt("café — 日本語 → ✓"), "café — 日本語 → ✓")

    def test_removes_markers(self) -> None:
        for marker in (
            "[Pasted]",
            "[code]",
            "[Pasted text #1 +50 lines]",
            "[Image #2]",
            "[...Truncated text #3 +9 lines...]",
            "[Pasted Content 123 chars]",
            "[Pasted Content 1,234 chars]",
            "[codex-clipboard-abc123.png 640x480]",
        ):
            with self.subTest(marker=marker):
                self.assertEqual(hook.sanitize_prompt(f"before{marker}after"), "beforeafter")

    def test_strips_pasted_blocks(self) -> None:
        for closing in ('</pasted_content id="1">', "</pasted_content>"):
            with self.subTest(closing=closing):
                prompt = f'before\n<pasted_content id="1">\n{_long_prompt()}\n{closing}\nafter'
                self.assertEqual(hook.sanitize_prompt(prompt), "before\n\nafter")
        self.assertEqual(hook.sanitize_prompt('before<pasted_content id="2">hidden'), "before")

    def test_paste_only_ends_at_its_own_closing_id(self) -> None:
        prompt = (
            'before<pasted_content id="1">example </pasted_content id="2">'
            'still pasted</pasted_content id="1">after'
        )
        self.assertEqual(hook.sanitize_prompt(prompt), "beforeafter")

    def test_strips_triple_backtick_fence(self) -> None:
        result = hook.sanitize_prompt("before\n```ts\nconst x = 1;\n```\nafter")

        self.assertEqual(result, "before\n\nafter")

    def test_strips_quad_backtick_fence(self) -> None:
        result = hook.sanitize_prompt("````md\n```\nnested\n```\n````")

        self.assertEqual(result, "")

    def test_strips_unterminated_fence(self) -> None:
        result = hook.sanitize_prompt("see this:\n```python\nimport os\nprint(os)")

        self.assertEqual(result, "see this:")

    def test_omits_long_line(self) -> None:
        long_line = "x" * (hook.LONG_LINE_CHARS + 1)

        self.assertEqual(hook.sanitize_prompt(long_line), "")

    def test_omits_over_cap_tail(self) -> None:
        prompt = "\n".join(f"line{i}" for i in range(hook.MAX_LINES + 1))
        result = hook.sanitize_prompt(prompt)

        self.assertEqual(result, prompt.rsplit("\n", 1)[0])

    def test_omits_over_cap_characters_on_line_boundary(self) -> None:
        line = "x" * hook.LONG_LINE_CHARS
        count = (hook.MAX_CHARS + 1) // (len(line) + 1)
        prompt = "\n".join([line] * (count + 1))
        self.assertEqual(hook.sanitize_prompt(prompt), "\n".join([line] * count))

    def test_squeezes_blank_lines(self) -> None:
        self.assertEqual(hook.sanitize_prompt("a\n\n\n\n\nb"), "a\n\nb")

    def test_strips_terminal_control_traffic(self) -> None:
        prompt = f"p{OSC_COLOR_RESPONSE}resent\x00 text"

        self.assertEqual(hook.sanitize_prompt(prompt), "present text")

    def test_empty_after_sanitize_returns_empty(self) -> None:
        self.assertEqual(hook.sanitize_prompt("   \n\n   "), "")

    def test_many_blank_lines_return_empty(self) -> None:
        self.assertEqual(hook.sanitize_prompt("\n" * (hook.MAX_LINES + 10)), "")


def _local_git(cwd: Path, *args: str) -> str:
    """A local checkout with a commit and no origin."""
    return {"--show-toplevel": "/tmp/work/my repo", "HEAD": "dd66016a"}.get(args[-1], "")


class TestMetadataPrefix(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(hook, "_interactive_invocation", return_value=True))

    def test_builds_metadata_with_thread_id(self) -> None:
        data = {
            "cwd": "/tmp/work/my repo/subdir",
            "thread_id": "0199a213-81c0-7800-8aa1-bbab2a035a53",
        }
        with patch.object(hook, "_git_output", side_effect=_local_git):
            self.assertEqual(hook.build_metadata_prefix(data), "[repo:my-repo thread:0199a213]")

    def test_prefers_remote_repo_name(self) -> None:
        data = {"cwd": "/tmp/work/.codex", "thread_id": "0199a213-81c0-7800-8aa1-bbab2a035a53"}
        remote = "git@github.com:PaulRBerg/dot-codex.git"
        with patch.object(hook, "_git_output", return_value=remote) as git:
            self.assertEqual(hook.build_metadata_prefix(data), "[repo:dot-codex thread:0199a213]")
        git.assert_called_once_with(Path(data["cwd"]), "config", "--get", "remote.origin.url")

    def test_thread_id_precedence(self) -> None:
        for data, expected in (
            ({"thread": {"threadId": "thr_1234567890"}}, "thr_1234"),
            ({"thread_id": "codex://threads/abc", "session_id": "other"}, "abc"),
            ({"thread": {"threadId": "nested"}, "session_id": "top"}, "top"),
        ):
            with self.subTest(data=data), patch.object(hook, "_git_output", return_value=""):
                prefix = hook.build_metadata_prefix({"cwd": "/tmp/work/demo", **data})
                self.assertEqual(prefix, f"[repo:demo thread:{expected}]")

    def test_builds_metadata_with_git_ref_when_thread_missing(self) -> None:
        data = {"cwd": "/tmp/work/my repo/subdir"}
        with patch.object(hook, "_git_output", side_effect=_local_git):
            self.assertEqual(hook.build_metadata_prefix(data), "[repo:my-repo ref:dd66016a]")

    def test_builds_metadata_with_path_ref_when_git_unavailable(self) -> None:
        data = {"cwd": "/tmp/work/demo"}
        with (
            patch.object(hook, "_git_output", return_value=""),
            patch.object(hook, "_path_reference", return_value="deadbeef") as path_ref,
        ):
            self.assertEqual(hook.build_metadata_prefix(data), "[repo:demo ref:deadbeef]")
        path_ref.assert_called_once_with(Path(data["cwd"]))

    def test_formats_clipboard_prompt_with_metadata(self) -> None:
        prompt = _long_prompt()

        with patch.object(
            hook,
            "build_metadata_prefix",
            return_value="[repo:demo thread:0199a213]",
        ):
            self.assertEqual(
                hook.format_clipboard_prompt(prompt, {"thread_source": "user"}),
                f"[repo:demo thread:0199a213]\n{prompt}",
            )

    def test_format_skips_short_prompt_before_metadata(self) -> None:
        with patch.object(hook, "build_metadata_prefix") as mock_prefix:
            self.assertEqual(
                hook.format_clipboard_prompt(
                    "x" * (hook.MIN_PROMPT_CHARS - 1), {"thread_source": "user"}
                ),
                "",
            )
            mock_prefix.assert_not_called()

    def test_format_skips_prompt_short_after_stripping_code_and_paste(self) -> None:
        prompt = (
            "review this\n"
            "[Pasted Content 123,456 chars]\n"
            "```python\n"
            f"{'x' * hook.MIN_PROMPT_CHARS}\n"
            "```"
        )

        with patch.object(hook, "build_metadata_prefix") as mock_prefix:
            self.assertEqual(hook.format_clipboard_prompt(prompt, {"thread_source": "user"}), "")
            mock_prefix.assert_not_called()

    def test_format_skips_metadata_when_prompt_is_empty(self) -> None:
        with patch.object(hook, "build_metadata_prefix") as mock_prefix:
            self.assertEqual(hook.format_clipboard_prompt("   \n", {"thread_source": "user"}), "")
            mock_prefix.assert_not_called()

    def test_format_skips_non_human_source_metadata(self) -> None:
        for metadata in ({"role": "assistant"}, {"message": {"source": "subagent"}}):
            with (
                self.subTest(metadata=metadata),
                patch.object(hook, "build_metadata_prefix") as prefix,
            ):
                data = {"thread_source": "user", **metadata}
                self.assertEqual(hook.format_clipboard_prompt(_long_prompt(), data), "")
                prefix.assert_not_called()

    def test_format_keeps_codex_product_source_metadata(self) -> None:
        prompt = _long_prompt()

        with patch.object(hook, "build_metadata_prefix", return_value=""):
            self.assertEqual(
                hook.format_clipboard_prompt(prompt, {"source": "codex", "thread_source": "user"}),
                prompt,
            )

    def test_format_skips_subagent_notification(self) -> None:
        prompt = (
            "<subagent_notification>\n"
            '{"status":{"completed":"' + ("x" * hook.MIN_PROMPT_CHARS) + '"}}\n'
            "</subagent_notification>"
        )

        with patch.object(hook, "build_metadata_prefix") as mock_prefix:
            self.assertEqual(hook.format_clipboard_prompt(prompt, {"thread_source": "user"}), "")
            mock_prefix.assert_not_called()

    def test_format_skips_task_notification_after_provenance(self) -> None:
        with patch.object(hook, "build_metadata_prefix") as mock_prefix:
            self.assertEqual(
                hook.format_clipboard_prompt(
                    _task_notification_prompt(), {"thread_source": "user"}
                ),
                "",
            )
            mock_prefix.assert_not_called()

    def test_format_skips_task_notification_split_by_terminal_response(self) -> None:
        prompt = _task_notification_prompt().replace(
            "<task-notification>",
            f"<task-notifi{OSC_COLOR_RESPONSE}cation>",
            1,
        )

        with patch.object(hook, "build_metadata_prefix") as mock_prefix:
            self.assertEqual(hook.format_clipboard_prompt(prompt, {"thread_source": "user"}), "")
            mock_prefix.assert_not_called()

    def test_format_keeps_user_prompt_that_mentions_task_notification(self) -> None:
        prompt = (
            "Fix the clipboard hook so an internal <task-notification> envelope "
            "is not copied. Keep ordinary user prompts containing that literal "
            "tag, including this request, and add focused regression coverage."
        )

        with patch.object(hook, "build_metadata_prefix", return_value=""):
            self.assertEqual(
                hook.format_clipboard_prompt(prompt, {"thread_source": "user"}), prompt
            )

    def test_format_keeps_user_control_prompt(self) -> None:
        prompt = (
            "Please stop the broad hunt and return your best current "
            "UTXO-style findings now. If no BTC/LTC/DASH/DOGE/BCH/ZEC "
            "addresses meet the high-activity + strong ShapeShift-control "
            "bar, say that clearly with the best sources checked. No edits."
        )

        with patch.object(hook, "build_metadata_prefix", return_value=""):
            self.assertEqual(
                hook.format_clipboard_prompt(prompt, {"thread_source": "user"}), prompt
            )


class TestSessionProvenance(unittest.TestCase):
    def test_transcript_provenance(self) -> None:
        cases = [
            ({"source": "vscode", "thread_source": "user"}, True),
            ({"source": "cli"}, True),
            ({"source": "cli", "originator": "codex_cli_rs"}, True),
            ({"source": "vscode", "originator": "codex-tui", "thread_source": "user"}, True),
            ({"source": "exec", "originator": "codex_exec", "thread_source": "user"}, False),
            ({"source": "exec", "thread_source": "user"}, False),
            ({"source": "cli", "originator": "codex_exec", "thread_source": "user"}, False),
            ({"source": "cli", "thread_source": "automation"}, False),
            ({"source": "vscode", "originator": "unknown"}, False),
            ({"source": "unknown", "thread_source": "user"}, False),
            ({"thread_source": "user"}, False),
            ({"thread_source": "subagent"}, False),
            ({"source": {"subagent": {"thread_spawn": {"parent_thread_id": "parent"}}}}, False),
            ({"source": {"subagent": "review"}}, False),
            ({"source": "unknown"}, False),
        ]
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "rollout.jsonl"
            for metadata, expected in cases:
                with self.subTest(metadata=metadata):
                    transcript.write_text(
                        json.dumps({"type": "session_meta", "payload": metadata})
                        + '\n{"type":"response_item"}\n'
                    )
                    # The parent session id and apparent user role cannot identify a child.
                    data = {
                        "transcript_path": str(transcript),
                        "session_id": "parent",
                        "role": "user",
                    }
                    self.assertEqual(hook._is_user_session(data), expected)

    def test_unverified_provenance_skips_copy(self) -> None:
        for data in ({}, {"source": "codex"}, {"transcript_path": 42}):
            with self.subTest(data=data):
                self.assertFalse(hook._is_user_session(data))
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "rollout.jsonl"
            data = {"transcript_path": str(transcript), "thread_source": "user"}
            self.assertFalse(hook._is_user_session(data))
            for raw in (
                "",
                "{",
                "null",
                "[]",
                '{"type":"event_msg"}',
                '{"type":"session_meta","payload":null}',
            ):
                with self.subTest(raw_length=len(raw)):
                    transcript.write_text(raw)
                    self.assertFalse(hook._is_user_session(data))
            transcript.write_bytes(b"\xff\n")
            self.assertFalse(hook._is_user_session(data))

    def test_transcript_header_size_limit(self) -> None:
        header = b'{"type":"session_meta","payload":{"source":"cli"}}'
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "rollout.jsonl"
            data = {"transcript_path": str(transcript), "thread_source": "user"}
            for size, accepted in ((1024 * 1024, True), (1024 * 1024 + 1, False)):
                with self.subTest(size=size):
                    transcript.write_bytes(header.ljust(size - 1) + b"\n")
                    self.assertEqual(hook._is_user_session(data), accepted)

    def test_explicit_subagent_metadata_overrides_user_source(self) -> None:
        for metadata in ({"agent_id": "child"}, {"source": {"subagent": "review"}}):
            with self.subTest(metadata=metadata):
                self.assertFalse(hook._is_user_session({"thread_source": "user", **metadata}))

    def test_negative_hook_metadata_overrides_interactive_header(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "rollout.jsonl"
            transcript.write_text(
                json.dumps({"type": "session_meta", "payload": {"source": "cli"}})
            )
            for metadata in (
                {"source": "exec"},
                {"originator": "codex_exec"},
                {"client": "codex-exec"},
                {"thread_source": "automation"},
                {"actor": "human"},
                {"threadSource": None},
                {"thread": {"agentId": "child"}},
                {"session": {"originator": ["codex_cli_rs"]}},
                {"conversation": {"promptSource": "exec"}},
                {"message": {"role": "assistant"}},
                {"metadata": {"source": "scheduled"}},
            ):
                with self.subTest(metadata=metadata):
                    data = {"thread_source": "user", **metadata}
                    self.assertFalse(hook._is_user_session(data))
                    self.assertFalse(
                        hook._is_user_session({**data, "transcript_path": str(transcript)})
                    )

    def test_subagent_transcript_never_reaches_pbcopy_or_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "rollout.jsonl"
            transcript.write_text(
                json.dumps(
                    {
                        "type": "session_meta",
                        "payload": {
                            "source": {
                                "subagent": {"thread_spawn": {"parent_thread_id": "parent"}}
                            },
                            "thread_source": "subagent",
                        },
                    }
                )
            )
            data = {
                "prompt": _long_prompt(),
                "transcript_path": str(transcript),
                "session_id": "parent",
            }
            with (
                patch.object(hook.sys, "stdin", StringIO(json.dumps(data))),
                patch.object(
                    hook, "build_metadata_prefix", side_effect=RuntimeError("boom")
                ) as prefix,
                patch.object(hook.subprocess, "run") as pbcopy,
                self.assertRaises(SystemExit) as result,
            ):
                hook.main()
            self.assertEqual(result.exception.code, 0)
            prefix.assert_not_called()
            pbcopy.assert_not_called()


USER = {"thread_source": "user", "session_id": "0199a213-81c0-7800-8aa1-bbab2a035a53"}


class TestMain(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(hook.sys, "platform", "darwin"))
        self.enterContext(patch.object(hook.os, "getppid", return_value=101))
        self.ps = self.enterContext(
            patch.object(hook.subprocess, "check_output", return_value="1 /bin/codex\n")
        )
        self.sysctl = self.enterContext(patch.object(hook.ctypes, "CDLL")).return_value.sysctl
        self._set_args()
        self.pbcopy = self.enterContext(patch.object(hook.subprocess, "run"))
        self.pbcopy.return_value.returncode = 0
        self.git = self.enterContext(
            patch.object(hook, "_git_output", return_value="git@example.org:work/demo.git")
        )

    def _set_args(self, *args: str, pid: int = 101) -> None:
        argv = ("codex", *args)
        raw = len(argv).to_bytes(4, sys.byteorder) + b"/bin/codex\0\0"
        raw += b"\0".join(arg.encode() for arg in argv) + b"\0exec\0"

        def sysctl(mib, count, buffer, size, new, length):
            self.assertEqual(list(mib), [1, 49, pid])
            buffer[: len(raw)] = raw
            return 0

        self.sysctl.side_effect = sysctl

    def _run_main(self, event: dict[str, Any] | str) -> str:
        raw = event if isinstance(event, str) else json.dumps(event)
        stdout, stderr = StringIO(), StringIO()
        with (
            patch.object(hook.sys, "stdin", StringIO(raw)),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as result,
        ):
            hook.main()
        self.assertEqual(result.exception.code, 0)
        self.assertEqual(stdout.getvalue(), "")
        return stderr.getvalue()

    def test_copies_sanitized_prompt(self) -> None:
        self.assertEqual(self._run_main({**USER, "prompt": _mixed_prompt()}), "")
        self.pbcopy.assert_called_once()
        self.assertEqual(self.pbcopy.call_args.args[0], [hook.PBCOPY])
        self.assertEqual(
            self.pbcopy.call_args.kwargs["input"], f"[repo:demo thread:0199a213]\n{_long_prompt()}"
        )

    def _interactive_event(self) -> dict[str, Any]:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        transcript = Path(directory) / "rollout.jsonl"
        payload = {"source": "vscode", "originator": "codex-tui", "thread_source": "user"}
        transcript.write_text(json.dumps({"type": "session_meta", "payload": payload}))
        return {
            **USER,
            "hook_event_name": "UserPromptSubmit",
            "cwd": "/tmp/demo",
            "turn_id": "turn",
            "transcript_path": str(transcript),
            "prompt": _long_prompt(),
        }

    def test_resume_uses_current_invocation_with_an_interactive_header(self) -> None:
        event = self._interactive_event()
        for args, copy in (
            (("exec", "resume", "--last"), False),
            (("-C", "/a b", "--strict-config", "e", "--json", "resume", "--last"), False),
            (("--model=sol", "exec", "-c", "key=value", "resume", "id"), False),
            (("resume", "--last"), True),
            (("--profile", "exec", "resume", "id"), True),
            (("app-server", "--listen", "stdio://"), True),
            (("exec resume is mentioned in this prompt",), True),
            (("--", "exec"), True),
        ):
            with self.subTest(args=args):
                self._set_args(*args)
                self.assertEqual(self._run_main(event), "")
                if copy:
                    self.pbcopy.assert_called_once()
                    self.pbcopy.reset_mock()
                else:
                    self.pbcopy.assert_not_called()
                    self.git.assert_not_called()

    def test_reads_only_nearest_codex_argv_through_wrappers(self) -> None:
        self.ps.side_effect = ["100 /bin/uv", "99 /bin/sh", "98 /Some Path/codex"]
        self._set_args("resume", "--last", pid=99)
        self.assertEqual(self._run_main(self._interactive_event()), "")
        self.assertEqual(self.ps.call_count, 3)
        self.sysctl.assert_called_once()
        self.pbcopy.assert_called_once()

    def test_unavailable_or_empty_codex_argv_skips_copy(self) -> None:
        self.sysctl.side_effect = None
        for result in (-1, 0):
            with self.subTest(result=result):
                self.sysctl.return_value = result
                self.assertEqual(self._run_main(self._interactive_event()), "")
                self.pbcopy.assert_not_called()
                self.git.assert_not_called()

    def test_missing_invocation_evidence_skips_copy(self) -> None:
        event = self._interactive_event()
        for failure in (
            [OSError("private")],
            [subprocess.TimeoutExpired("private", 0.25)],
            ["unknown"],
            ["1 /bin/sh"],
            ["101 /bin/uv"] * hook.MAX_PARENT_HOPS,
        ):
            with self.subTest(failure=failure):
                self.ps.side_effect = failure
                self.assertEqual(self._run_main(event), "")
                self.sysctl.assert_not_called()
                self.pbcopy.assert_not_called()
                self.git.assert_not_called()

    def test_only_interactive_header_reaches_pbcopy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "rollout.jsonl"
            event = {**USER, "prompt": _mixed_prompt(), "transcript_path": str(transcript)}
            for source, originator in (("exec", "codex_exec"), ("vscode", "codex-tui")):
                payload = {"source": source, "originator": originator, "thread_source": "user"}
                transcript.write_text(json.dumps({"type": "session_meta", "payload": payload}))
                self.assertEqual(self._run_main(event), "")
                if source == "exec":
                    self.pbcopy.assert_not_called()
                    self.git.assert_not_called()
            self.pbcopy.assert_called_once()
            self.assertEqual(
                self.pbcopy.call_args.kwargs["input"],
                f"[repo:demo thread:0199a213]\n{_long_prompt()}",
            )

    def test_invalid_or_unverified_input_skips_copy(self) -> None:
        for event in (
            "not valid json{",
            "123",
            USER,
            {**USER, "prompt": 123},
            {"prompt": _long_prompt()},
            {**USER, "prompt": _long_prompt(), "actor": "agent"},
        ):
            with self.subTest(event=event):
                self.assertEqual(self._run_main(event), "")
                self.pbcopy.assert_not_called()
                self.git.assert_not_called()

    def test_rejected_prompts_never_reach_git_or_pbcopy(self) -> None:
        notification = _task_notification_prompt()
        for prompt in (
            "   ",
            "x" * (hook.MIN_PROMPT_CHARS - 1),
            f"review this\n[Pasted Content 123,456 chars]\n```python\n{_long_prompt()}\n```",
            notification,
            notification.replace("notifi", f"notifi{OSC_COLOR_RESPONSE}", 1),
            "[repo:example-with-a-long-project-name thread:01234567]\n[Pasted]",
            "Go" + " [Pasted]" * 60 + "yes",
            "[Pasted]\n<send_user_message_question_reply>\n[Pasted]\n</send_user_message_question_reply>",
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(self._run_main({**USER, "prompt": prompt}), "")
                self.pbcopy.assert_not_called()
                self.git.assert_not_called()

    def test_skips_internal_envelopes_and_circadian(self) -> None:
        for opening in (
            "<send_user_message_question_reply>",
            f"<send_user_message_{OSC_COLOR_RESPONSE}question_reply>",
            "<heartbeat>",
            "<codex_delegation>",
            "<agent_message_board_notification>",
            "<realtime_delegation>",
            "<codex_automation_message>",
            "<codex_multi_user_message>",
            '<codex_multi_user_message sender="example">',
            "You are the unattended repair agent for Circadian.",
        ):
            for prefix in ("", "[repo:demo thread:abcd1234]\n"):
                with self.subTest(opening=opening, prefix=prefix):
                    prompt = f" {prefix}{opening}\n{_long_prompt()}"
                    self.assertEqual(
                        self._run_main({**USER, "prompt": prompt, "source": "cli"}), ""
                    )
                    self.pbcopy.assert_not_called()
                    self.git.assert_not_called()

    def test_copies_user_control_prompt(self) -> None:
        prompt = (
            "Please stop the broad hunt and return your best current "
            "UTXO-style findings now. If no BTC/LTC/DASH/DOGE/BCH/ZEC "
            "addresses meet the high-activity + strong ShapeShift-control "
            "bar, say that clearly with the best sources checked. No edits."
        )
        self.assertEqual(self._run_main({**USER, "prompt": prompt}), "")
        self.pbcopy.assert_called_once()
        self.assertIn(prompt, self.pbcopy.call_args.kwargs["input"])

    def test_copies_quoted_mentions(self) -> None:
        prompt = (
            'Explain "You are the unattended repair agent for Circadian" '
            "and the <send_user_message_question_reply>, <heartbeat> and "
            "<codex_multi_user_message> envelopes."
        )
        self.assertEqual(self._run_main({**USER, "prompt": prompt}), "")
        self.assertEqual(
            self.pbcopy.call_args.kwargs["input"], f"[repo:demo thread:0199a213]\n{prompt}"
        )

    def test_copies_similar_tag(self) -> None:
        prompt = (
            "<heartbeat_status>Please review this example of the status API.</heartbeat_status>"
        )
        self.assertEqual(self._run_main({**USER, "prompt": prompt}), "")
        self.assertEqual(
            self.pbcopy.call_args.kwargs["input"], f"[repo:demo thread:0199a213]\n{prompt}"
        )

    def test_metadata_failure_copies_sanitized_prompt(self) -> None:
        with patch.object(hook, "build_metadata_prefix", side_effect=RuntimeError("boom")):
            stderr = self._run_main({**USER, "prompt": _mixed_prompt()})
        self.assertEqual(self.pbcopy.call_args.kwargs["input"], _long_prompt())
        self.assertIn("Warning: metadata prefix failed", stderr)

    def test_handles_pbcopy_launch_failure(self) -> None:
        self.pbcopy.side_effect = OSError("pbcopy not found")
        stderr = self._run_main({**USER, "prompt": _long_prompt()})
        self.assertIn("Warning: pbcopy failed", stderr)

    def test_handles_pbcopy_nonzero_exit(self) -> None:
        self.pbcopy.return_value.returncode = 1
        self.pbcopy.return_value.stderr = "nope"
        stderr = self._run_main({**USER, "prompt": _long_prompt()})
        self.assertIn("Warning: pbcopy exited 1: nope", stderr)

    def test_debug_appends_raw_stdin(self) -> None:
        raw = json.dumps({"prompt": "debug me"})

        with tempfile.TemporaryDirectory() as temp_dir:
            script_path = Path(temp_dir) / "copy_prompt_to_clipboard.py"

            with (
                patch.dict(hook.os.environ, {"CODEX_CLIP_DEBUG": "1"}),
                patch.object(hook, "__file__", str(script_path)),
            ):
                hook._maybe_debug(raw)

            debug_path = Path(temp_dir) / ".debug.jsonl"
            self.assertEqual(debug_path.read_text(encoding="utf-8"), raw + "\n")


if __name__ == "__main__":
    unittest.main()
