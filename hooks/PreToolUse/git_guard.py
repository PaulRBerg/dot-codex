#!/usr/bin/env -S uv run python
"""Deny git commands that sweep other agents' work in a shared worktree.

This PreToolUse hook complements ``rules/git.rules``. Execpolicy prefix rules can neither
anchor at the end of a command nor match options that follow other arguments, so this hook
parses every git invocation in a shell command and checks its options in any order:

- bare ``git stash`` and stash push/save/clear, while ``git stash list/show/pop`` stay usable;
- ``git add -A/--all/-u`` without paths, ``git add .``, and ``git commit -a/--all`` anywhere;
- ``git checkout .``, ``git restore .``, ``git reset --hard``, ``git clean``;
- ``--autostash`` (flag or config) on pull, rebase, and merge;
- force pushes outside the ``git push [origin] <force-flag>`` forms that the rules prompt on.

Hooks cannot ask for approval, so the force-push denial names the prefix form Codex prompts
for instead. Parse failures allow the call: the execpolicy rules still apply.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from collections.abc import Iterator
from pathlib import PurePath

SEPARATOR_CHARS = ";&|()`\n"
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
REDIRECTION = re.compile(r"^\d*(?:>>?|<<?|>&|<&)(.*)$")
# Wrapper commands mapped to their options that take the next argument as a value.
WRAPPERS = {
    "builtin": set(),
    "command": set(),
    "env": {"-C", "-S", "-u", "--chdir", "--split-string", "--unset"},
    "exec": {"-a"},
    "nice": {"-n"},
    "nohup": set(),
    "noglob": set(),
    "sudo": {"-C", "-g", "-h", "-p", "-u"},
    "time": set(),
    "timeout": {"-k", "-s"},
}
SHELLS = {"bash", "dash", "sh", "zsh"}
GIT_OPTIONS_WITH_VALUE = {"-C", "-c", "--config-env", "--git-dir", "--namespace", "--work-tree"}
TREE_PATHSPECS = {".", "./", ":/", ":/."}
FORCE_PUSH_FLAGS = {"--force", "-f", "--force-with-lease", "--force-if-includes"}
AUTOSTASH_CONFIG_KEYS = {"merge.autostash", "rebase.autostash"}
FALSE_VALUES = {"0", "false", "no", "off"}

# Short options whose value is attached or the next argument; they end an option cluster.
SHORT_VALUE_OPTIONS = {
    "checkout": "bB",
    "commit": "mFCct",
    "push": "o",
    "restore": "s",
}
# Short options whose optional value can only be attached, such as `git commit -S<keyid>`.
SHORT_ATTACHED_OPTIONS = {"commit": "Su"}
LONG_VALUE_OPTIONS = {
    "commit": {
        "--author",
        "--cleanup",
        "--date",
        "--file",
        "--fixup",
        "--message",
        "--reedit-message",
        "--reuse-message",
        "--squash",
        "--template",
        "--trailer",
    },
    "push": {"--push-option", "--receive-pack", "--repo"},
    "restore": {"--source"},
}

# Codex appends ". Command: <command>" to the reason, so reasons end without a period.
SHARED_WORK = "including other agents' uncommitted work"
REASONS = {
    "add": f"stages every change in the shared worktree, {SHARED_WORK}; stage the paths you "
    "edited instead",
    "commit": f"commits every tracked modification in the shared worktree, {SHARED_WORK}; "
    "stage the paths you edited and commit with `ai-commit`",
    "stash": f"moves uncommitted changes into the shared stash, {SHARED_WORK}. Read-only "
    "`git stash list` and `git stash show` stay available",
    "checkout": f"discards every uncommitted change in the shared worktree, {SHARED_WORK}; "
    "restore only paths you edited",
    "restore": f"resets every path in the shared worktree or index, {SHARED_WORK}; restore "
    "only paths you edited",
    "reset": f"discards every uncommitted change in the shared worktree, {SHARED_WORK}; "
    "revert only paths you edited",
    "clean": f"deletes untracked files in the shared worktree, {SHARED_WORK}; remove only "
    "paths you created",
    "autostash": f"stashes the shared worktree, {SHARED_WORK}; pull or rebase with "
    "`--no-autostash` on a clean tree",
    "push": "force-pushes, which rewrites remote history. Codex asks for approval only when "
    "the force flag directly follows `git push` or `git push origin`; rerun as "
    "`git push --force-with-lease origin <branch>` from the repository directory",
}


def split_commands(script: str) -> list[list[str]]:
    """Split a shell script into simple commands; raise ValueError when it cannot be lexed."""
    lexer = shlex.shlex(script, posix=True, punctuation_chars=SEPARATOR_CHARS)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    commands: list[list[str]] = [[]]
    for token in lexer:
        if token and all(char in SEPARATOR_CHARS for char in token):
            commands.append([])
        else:
            commands[-1].append(token)
    return [strip_redirections(words) for words in commands if words]


def strip_redirections(words: list[str]) -> list[str]:
    kept: list[str] = []
    remaining = iter(words)
    for word in remaining:
        match = REDIRECTION.match(word)
        if not match:
            kept.append(word)
        elif not match.group(1):
            next(remaining, None)  # Separate redirection target.
    return kept


def unwrap(words: list[str]) -> list[str]:
    """Drop leading assignments and wrapper commands such as ``env`` or ``sudo``."""
    index = 0
    while index < len(words):
        word = words[index]
        if ASSIGNMENT.match(word):
            index += 1
        elif (wrapper := PurePath(word).name) in WRAPPERS:
            index += 1
            while index < len(words) and words[index].startswith("-"):
                index += 2 if words[index] in WRAPPERS[wrapper] else 1
            if wrapper == "timeout":
                index += 1  # duration
        else:
            break
    return words[index:]


def shell_script(words: list[str]) -> str | None:
    """Return the ``-c`` script of a shell invocation such as ``bash -lc '...'``."""
    remaining = iter(words[1:])
    for word in remaining:
        if not word.startswith("-"):
            return None
        if not word.startswith("--") and word.endswith("c"):
            return next(remaining, None)
    return None


def parse_options(subcommand: str, args: Iterator[str]) -> tuple[set[str], list[str]]:
    """Return the options (``--long`` names or ``-x`` letters) and operands of a subcommand."""
    short_values = SHORT_VALUE_OPTIONS.get(subcommand, "")
    short_attached = SHORT_ATTACHED_OPTIONS.get(subcommand, "")
    long_values = LONG_VALUE_OPTIONS.get(subcommand, set())
    options: set[str] = set()
    operands: list[str] = []
    for arg in args:
        if arg == "--":
            operands.extend(args)
            break
        if arg.startswith("--"):
            name, attached, _ = arg.partition("=")
            options.add(name)
            if not attached and name in long_values:
                next(args, None)
        elif arg.startswith("-") and len(arg) > 1:
            for position, letter in enumerate(arg[1:], start=2):
                options.add(f"-{letter}")
                if letter in short_values:
                    if position == len(arg):
                        next(args, None)
                    break
                if letter in short_attached:
                    break
        else:
            operands.append(arg)
    return options, operands


def execpolicy_prompts_force_push(git_args: list[str]) -> bool:
    """Whether rules/git.rules prompts for this push: `git push [origin] <force-flag> ...`."""
    if git_args[:1] != ["push"]:
        return False
    flag_index = 2 if git_args[1:2] == ["origin"] else 1
    return len(git_args) > flag_index and git_args[flag_index] in FORCE_PUSH_FLAGS


def git_rule(git_args: list[str]) -> str | None:
    """Return the matching key in REASONS, or None to allow this invocation."""
    args = iter(git_args)
    autostash_config = False
    for arg in args:
        if not arg.startswith("-"):
            subcommand = arg
            break
        if arg in GIT_OPTIONS_WITH_VALUE:
            key, _, setting = next(args, "").partition("=")
            if arg == "-c" and key.lower() in AUTOSTASH_CONFIG_KEYS:
                autostash_config = setting.lower() not in FALSE_VALUES
    else:
        return None

    if subcommand == "stash":
        action = next(args, "push")  # Bare stash implies push.
        return "stash" if action in {"clear", "push", "save"} or action.startswith("-") else None
    if subcommand == "clean":
        return "clean"

    options, operands = parse_options(subcommand, args)
    tree_operand = not TREE_PATHSPECS.isdisjoint(operands)
    if subcommand == "add":
        pathless_update = not operands and bool({"-u", "--update"} & options)
        matched = tree_operand or pathless_update or bool({"-A", "--all"} & options)
    elif subcommand == "commit":
        matched = tree_operand or bool({"-a", "--all"} & options)
    elif subcommand in {"checkout", "restore"}:
        matched = tree_operand
    elif subcommand == "reset":
        matched = "--hard" in options
    elif subcommand in {"merge", "pull", "rebase"}:
        if "--no-autostash" in options:
            return None
        return "autostash" if "--autostash" in options or autostash_config else None
    elif subcommand == "push":
        if execpolicy_prompts_force_push(git_args):
            return None
        matched = bool(FORCE_PUSH_FLAGS & options) or any(arg.startswith("+") for arg in operands)
    else:
        return None
    return subcommand if matched else None


def command_denial(script: str, depth: int = 0) -> str | None:
    """Return the first denial reason for any git invocation in a shell script."""
    for words in split_commands(script):
        words = unwrap(words)
        if not words:
            continue
        program = PurePath(words[0]).name
        if program == "git":
            rule = git_rule(words[1:])
            if rule:
                return f"`{shlex.join(words)}` {REASONS[rule]}"
        elif program in SHELLS and depth < 3:
            nested = shell_script(words)
            if nested:
                reason = command_denial(nested, depth + 1)
                if reason:
                    return reason
    return None


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        command = payload["tool_input"]["command"]
        script = shlex.join(command) if isinstance(command, list) else command
        reason = command_denial(script)
    except (KeyError, TypeError, ValueError):
        return 0
    if reason:
        decision = {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
        print(json.dumps({"hookSpecificOutput": decision}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
