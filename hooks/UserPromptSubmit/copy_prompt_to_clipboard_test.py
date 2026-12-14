#!/usr/bin/env -S uv run python
"""Unit tests for the Codex prompt clipboard hook."""

import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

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
        self.assertNotIn("const x", result)

    def test_strips_quad_backtick_fence(self) -> None:
        result = hook.sanitize_prompt("````md\n```\nnested\n```\n````")

        self.assertEqual(result, "")
        self.assertNotIn("nested", result)

    def test_strips_unterminated_fence(self) -> None:
        result = hook.sanitize_prompt("see this:\n```python\nimport os\nprint(os)")

        self.assertEqual(result, "see this:")
        self.assertNotIn("import os", result)

    def test_omits_long_line(self) -> None:
        long_line = "x" * (hook.LONG_LINE_CHARS + 1)

        self.assertEqual(hook.sanitize_prompt(long_line), "")

    def test_omits_over_cap_tail(self) -> None:
        prompt = "\n".join(f"line{i}" for i in range(hook.MAX_LINES + 1))
        result = hook.sanitize_prompt(prompt)

        self.assertEqual(result, prompt.rsplit("\n", 1)[0])
        self.assertIn("line0", result)
        self.assertIn(f"line{hook.MAX_LINES - 1}", result)
        self.assertNotIn(f"line{hook.MAX_LINES}", result)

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


class TestMetadataPrefix(unittest.TestCase):
    def test_builds_metadata_with_thread_id(self) -> None:
        data = {
            "cwd": "/tmp/work/my repo/subdir",
            "thread_id": "0199a213-81c0-7800-8aa1-bbab2a035a53",
        }

        with patch.object(hook, "_git_output", side_effect=["/tmp/work/my repo", ""]):
            self.assertEqual(
                hook.build_metadata_prefix(data),
                "[repo:my-repo thread:0199a213]",
            )

    def test_prefers_remote_repo_name(self) -> None:
        data = {
            "cwd": "/tmp/work/.codex",
            "thread_id": "0199a213-81c0-7800-8aa1-bbab2a035a53",
        }

        with patch.object(
            hook,
            "_git_output",
            side_effect=[
                "/tmp/work/.codex",
                "git@github.com:PaulRBerg/dot-codex.git",
            ],
        ):
            self.assertEqual(
                hook.build_metadata_prefix(data),
                "[repo:dot-codex thread:0199a213]",
            )

    def test_builds_metadata_with_nested_thread_id(self) -> None:
        data = {
            "cwd": "/tmp/work/demo",
            "thread": {"threadId": "thr_1234567890"},
        }

        with patch.object(hook, "_git_output", side_effect=["/tmp/work/demo", ""]):
            self.assertEqual(
                hook.build_metadata_prefix(data),
                "[repo:demo thread:thr_1234]",
            )

    def test_builds_metadata_with_git_ref_when_thread_missing(self) -> None:
        data = {"cwd": "/tmp/work/demo"}

        with patch.object(
            hook,
            "_git_output",
            side_effect=["/tmp/work/demo", "", "dd66016a"],
        ):
            self.assertEqual(
                hook.build_metadata_prefix(data),
                "[repo:demo ref:dd66016a]",
            )

    def test_builds_metadata_with_path_ref_when_git_unavailable(self) -> None:
        data = {"cwd": "/tmp/work/demo"}

        with (
            patch.object(hook, "_git_output", return_value=""),
            patch.object(hook, "_path_reference", return_value="deadbeef"),
        ):
            self.assertEqual(
                hook.build_metadata_prefix(data),
                "[repo:demo ref:deadbeef]",
            )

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
        prompt = _long_prompt()

        with patch.object(hook, "build_metadata_prefix") as mock_prefix:
            self.assertEqual(
                hook.format_clipboard_prompt(prompt, {"role": "assistant"}),
                "",
            )
            self.assertEqual(
                hook.format_clipboard_prompt(prompt, {"message": {"source": "subagent"}}),
                "",
            )
            mock_prefix.assert_not_called()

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
                hook.format_clipboard_prompt(_task_notification_prompt(), {}),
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
            data = {"transcript_path": str(transcript)}
            self.assertFalse(hook._is_user_session(data))
            for raw in (
                "",
                "{",
                "null",
                "[]",
                '{"type":"event_msg"}',
                '{"type":"session_meta","payload":null}',
                " " * (hook.MAX_SESSION_HEADER_BYTES + 1),
            ):
                with self.subTest(raw_length=len(raw)):
                    transcript.write_text(raw)
                    self.assertFalse(hook._is_user_session(data))
            transcript.write_bytes(b"\xff\n")
            self.assertFalse(hook._is_user_session(data))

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


class TestMain(unittest.TestCase):
    def _run_main(self, raw: str) -> Any:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                data.setdefault("thread_source", "user")
                raw = json.dumps(data)
        except json.JSONDecodeError:
            pass
        with (
            patch.object(
                hook,
                "build_metadata_prefix",
                return_value="[repo:demo thread:0199a213]",
            ),
            patch.object(hook.sys, "stdin", StringIO(raw)),
            self.assertRaises(SystemExit) as exc_info,
        ):
            hook.main()

        return exc_info.exception.code

    @patch.object(hook.subprocess, "run")
    def test_copies_sanitized_prompt(self, mock_run: MagicMock) -> None:
        prompt = _mixed_prompt()
        mock_run.return_value = MagicMock(returncode=0, stderr="")

        self.assertEqual(self._run_main(json.dumps({"prompt": prompt})), 0)
        mock_run.assert_called_once()
        self.assertEqual(mock_run.call_args.args[0], [hook.PBCOPY])
        self.assertEqual(
            mock_run.call_args.kwargs["input"],
            f"[repo:demo thread:0199a213]\n{_long_prompt()}",
        )

    @patch.object(hook.subprocess, "run")
    def test_only_interactive_header_reaches_pbcopy(self, mock_run: MagicMock) -> None:
        mock_run.return_value.returncode = 0
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "rollout.jsonl"
            raw = json.dumps({"prompt": _mixed_prompt(), "transcript_path": str(transcript)})
            for source, originator in (("exec", "codex_exec"), ("vscode", "codex-tui")):
                payload = {"source": source, "originator": originator, "thread_source": "user"}
                transcript.write_text(json.dumps({"type": "session_meta", "payload": payload}))
                self.assertEqual(self._run_main(raw), 0)
                if source == "exec":
                    mock_run.assert_not_called()
            mock_run.assert_called_once()
            self.assertEqual(
                mock_run.call_args.kwargs["input"], f"[repo:demo thread:0199a213]\n{_long_prompt()}"
            )

    @patch.object(hook.subprocess, "run")
    def test_writes_nothing_to_stdout(self, mock_run: MagicMock) -> None:
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        stdout = StringIO()

        with redirect_stdout(stdout):
            self.assertEqual(self._run_main(json.dumps({"prompt": _long_prompt()})), 0)

        self.assertEqual(stdout.getvalue(), "")

    @patch.object(hook.subprocess, "run")
    def test_skips_pbcopy_when_prompt_is_short(self, mock_run: MagicMock) -> None:
        prompt = "x" * (hook.MIN_PROMPT_CHARS - 1)

        self.assertEqual(self._run_main(json.dumps({"prompt": prompt})), 0)
        mock_run.assert_not_called()

    @patch.object(hook.subprocess, "run")
    def test_skips_pbcopy_when_prompt_is_short_after_sanitize(self, mock_run: MagicMock) -> None:
        prompt = (
            "review this\n"
            "[Pasted Content 123,456 chars]\n"
            "```python\n"
            f"{'x' * hook.MIN_PROMPT_CHARS}\n"
            "```"
        )

        self.assertEqual(self._run_main(json.dumps({"prompt": prompt})), 0)
        mock_run.assert_not_called()

    @patch.object(hook.subprocess, "run")
    def test_skips_pbcopy_when_empty(self, mock_run: MagicMock) -> None:
        self.assertEqual(self._run_main(json.dumps({"prompt": "   "})), 0)
        mock_run.assert_not_called()

    @patch.object(hook.subprocess, "run")
    def test_skips_pbcopy_when_prompt_missing(self, mock_run: MagicMock) -> None:
        self.assertEqual(self._run_main(json.dumps({"session_id": "abc"})), 0)
        mock_run.assert_not_called()

    @patch.object(hook.subprocess, "run")
    def test_skips_pbcopy_when_prompt_is_not_string(self, mock_run: MagicMock) -> None:
        self.assertEqual(self._run_main(json.dumps({"prompt": 123})), 0)
        mock_run.assert_not_called()

    @patch.object(hook.subprocess, "run")
    def test_skips_pbcopy_for_non_human_source(self, mock_run: MagicMock) -> None:
        self.assertEqual(
            self._run_main(json.dumps({"prompt": _long_prompt(), "actor": "agent"})),
            0,
        )
        mock_run.assert_not_called()

    @patch.object(hook.subprocess, "run")
    def test_copies_user_control_prompt(self, mock_run: MagicMock) -> None:
        prompt = (
            "Please stop the broad hunt and return your best current "
            "UTXO-style findings now. If no BTC/LTC/DASH/DOGE/BCH/ZEC "
            "addresses meet the high-activity + strong ShapeShift-control "
            "bar, say that clearly with the best sources checked. No edits."
        )

        mock_run.return_value = MagicMock(returncode=0, stderr="")
        self.assertEqual(self._run_main(json.dumps({"prompt": prompt})), 0)
        mock_run.assert_called_once()
        self.assertIn(prompt, mock_run.call_args.kwargs["input"])

    @patch.object(hook.subprocess, "run")
    def test_skips_pbcopy_for_task_notification(self, mock_run: MagicMock) -> None:
        self.assertEqual(
            self._run_main(json.dumps({"prompt": _task_notification_prompt()})),
            0,
        )
        mock_run.assert_not_called()

    @patch.object(hook.subprocess, "run")
    def test_skips_pbcopy_for_control_corrupted_task_notification(
        self,
        mock_run: MagicMock,
    ) -> None:
        prompt = _task_notification_prompt().replace(
            "<task-notification>",
            f"<task-notifi{OSC_COLOR_RESPONSE}cation>",
            1,
        )

        self.assertEqual(self._run_main(json.dumps({"prompt": prompt})), 0)
        mock_run.assert_not_called()

    @patch.object(hook.subprocess, "run")
    def test_skips_internal_envelopes_and_circadian(self, mock_run: MagicMock) -> None:
        for opening in (
            "<send_user_message_question_reply>",
            f"<send_user_message_{OSC_COLOR_RESPONSE}question_reply>",
            "You are the unattended repair agent for Circadian.",
        ):
            for prefix in ("", "[repo:demo thread:abcd1234]\n"):
                with self.subTest(opening=opening, prefix=prefix):
                    prompt = f" {prefix}{opening}\n{_long_prompt()}"
                    self.assertEqual(
                        self._run_main(json.dumps({"prompt": prompt, "source": "cli"})), 0
                    )
                    mock_run.assert_not_called()

    @patch.object(hook.subprocess, "run")
    def test_paste_artifacts_never_qualify_as_prose(self, mock_run: MagicMock) -> None:
        for prompt in (
            "[repo:example-with-a-long-project-name thread:01234567]\n[Pasted]",
            "Go" + " [Pasted]" * 60 + "yes",
            "[Pasted]\n<send_user_message_question_reply>\n[Pasted]\n</send_user_message_question_reply>",
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(self._run_main(json.dumps({"prompt": prompt})), 0)
                mock_run.assert_not_called()

    @patch.object(hook.subprocess, "run")
    def test_copies_quoted_mentions(self, mock_run: MagicMock) -> None:
        prompt = (
            'Explain "You are the unattended repair agent for Circadian" '
            "and the <send_user_message_question_reply> envelope."
        )
        mock_run.return_value.returncode = 0
        self.assertEqual(self._run_main(json.dumps({"prompt": prompt})), 0)
        self.assertEqual(
            mock_run.call_args.kwargs["input"], f"[repo:demo thread:0199a213]\n{prompt}"
        )

    @patch.object(hook.subprocess, "run")
    def test_metadata_failure_copies_sanitized_prompt(self, mock_run: MagicMock) -> None:
        prompt = _mixed_prompt()
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        stderr = StringIO()

        with (
            patch.object(
                hook,
                "build_metadata_prefix",
                side_effect=RuntimeError("boom"),
            ),
            patch.object(
                hook.sys,
                "stdin",
                StringIO(json.dumps({"prompt": prompt, "thread_source": "user"})),
            ),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as exc_info,
        ):
            hook.main()

        self.assertEqual(exc_info.exception.code, 0)
        self.assertEqual(mock_run.call_args.kwargs["input"], _long_prompt())
        self.assertIn("Warning: metadata prefix failed", stderr.getvalue())

    @patch.object(hook.subprocess, "run")
    def test_exits_on_invalid_json(self, mock_run: MagicMock) -> None:
        self.assertEqual(self._run_main("not valid json{"), 0)
        mock_run.assert_not_called()

    @patch.object(hook.subprocess, "run")
    def test_exits_on_non_object_json(self, mock_run: MagicMock) -> None:
        self.assertEqual(self._run_main("123"), 0)
        mock_run.assert_not_called()

    @patch.object(hook.subprocess, "run")
    def test_handles_pbcopy_launch_failure(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = OSError("pbcopy not found")
        stderr = StringIO()

        with redirect_stderr(stderr):
            self.assertEqual(self._run_main(json.dumps({"prompt": _long_prompt()})), 0)

        self.assertIn("Warning: pbcopy failed", stderr.getvalue())

    @patch.object(hook.subprocess, "run")
    def test_handles_pbcopy_nonzero_exit(self, mock_run: MagicMock) -> None:
        mock_run.return_value = MagicMock(returncode=1, stderr="nope")
        stderr = StringIO()

        with redirect_stderr(stderr):
            self.assertEqual(self._run_main(json.dumps({"prompt": _long_prompt()})), 0)

        self.assertIn("Warning: pbcopy exited 1: nope", stderr.getvalue())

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
