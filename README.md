# Codex Config

Personal `~/.codex` configuration and workflows for the Codex CLI.

## Layout

- `AGENTS.md`: shared agent instructions synced from `~/.agents/AGENTS.md`
- `config.toml`: tracked runtime configuration
- `hooks.json`: tracked global Codex hooks
- `hooks/`: hook scripts and tests
- `justfile`: checks and hook tests
- `ruff.toml`: Ruff lint and format configuration for the hook Python
- `helpers/codex-temp-clean`: guarded cleanup for agent-owned temporary directories
- `rules/`: grouped Codex command approval rules
- `sessions/`: saved sessions
- `history.jsonl`: local run history

## Usage

```bash
just
just test
```

Lists available recipes and runs hook unit tests with stdlib `unittest`.

Edit global instructions in `~/.agents/AGENTS.md`. That repository's commit hook copies them unchanged into this
repository, commits the update, and pushes it; do not hand-edit `AGENTS.md` here.

## Computer use

Start terminal sessions with `codex` or the chezmoi-managed `c` alias. Both use `config.toml` without a profile,
allowing the CLI to use the shared background server. With `features.computer_use` enabled, the bundled
`unified-computer-use` plugin supplies the `cua_repl` MCP server. Chrome DevTools remains enabled.

`helpers/cua-repl` remains available for an explicitly configured `cua_repl` MCP server. It launches the supplied
runtime command in a separate session while preserving its standard streams and forwarding termination signals. This
prevents macOS terminal job control from suspending the runtime with `SIGTTOU` when Codex runs in a terminal.

The launcher reads `CFBundleShortVersionString` from `/Applications/ChatGPT.app/Contents/Info.plist` on every launch and
sets `BROWSER_USE_CODEX_APP_VERSION`, overriding any inherited value. Start a fresh session after changing its launcher
or MCP configuration. Native interaction requires the service's normal macOS and application permissions.

## Temporary cleanup

The tracked `helpers/codex-temp-clean` executable is available as soon as this repository is cloned into `~/.codex`; it
requires no separate installation. Use it for recursive cleanup of uniquely named temporary fixtures:

```bash
fixture="$(mktemp -d "${TMPDIR:-/tmp}/codex-smoke.XXXXXX")"
~/.codex/helpers/codex-temp-clean "$fixture"
```

The helper validates all targets before deleting any of them. Each target must be an absolute, non-symlinked,
current-user-owned mode-`0700` directory named `codex-*` directly beneath `/tmp` or the macOS per-user temporary root.

## Hooks

`hooks.json` registers global Codex CLI hooks. Codex loads it from `~/.codex/hooks.json`.

The Git guard, CUA recovery guard and clipboard hook run `/Users/prb/.local/bin/python3` directly with `-I -S` and use
only the standard library. This keeps `uv run` from discovering the current project, creating a virtual environment, or
syncing dependencies before a hook runs.

Herdr's `SessionStart` hook uses the ignored `herdr-agent-state.sh` script. Herdr manages and overwrites this script
when its integration is reinstalled or updated. After a fresh checkout, run `herdr integration install codex` to
recreate it.

Active hooks:

- `hooks/UserPromptSubmit/copy_prompt_to_clipboard.py`: copies verified user-session prompts to the macOS clipboard via
  `/usr/bin/pbcopy` so Raycast clipboard history keeps a searchable prompt log.
- `ai-coord hook codex`: tracks Codex lifecycle, presence, work ownership, messages, and repository findings in the
  shared [`ai-coord`](https://github.com/PaulRBerg/agent-skills/tree/main/toolkit/coord) ledger used by Claude Code.
  Because forks share the root session ID but have separate transcript paths, the `SessionStart` matcher
  (`startup|resume|clear`) intentionally excludes them so a fork's `SessionEnd` cannot release root work
  ([Codex app server docs](https://learn.chatgpt.com/docs/app-server)). When no root transcript termination anchor is
  available, cleanup relies on explicit `ai-coord done` or confirmed process death.
- `hooks/PreToolUse/git_guard.py`: denies git commands that sweep other agents' shared-worktree work (bare `git stash`,
  `git add -A`/`.`, `git commit -a`, `git checkout .`, `git restore .`, `git reset --hard`, `git clean`, autostash) with
  options in any order, and force pushes outside the `git push [origin] <force-flag>` forms that `rules/git.rules`
  prompts on. Execpolicy prefix rules cannot match options after other arguments or anchor at the end of a command, so
  the rules keep only the prefix forms and leave `git stash list`/`show` usable.
- `hooks/PreToolUse/cua_recovery.py` prevents a new `cua_repl.js` call from queuing behind an abandoned call after the
  10-round MRTR limit. Run `cua_repl.js_reset`, reinitialize the app or tab and check its state before retrying. A
  successful reset or JS call clears the guard. It expires after five minutes. The guard opens Codex's local
  `thread_history_1.sqlite` read-only, checks the last 512 rollout positions in the same thread and lets calls proceed
  if history is unavailable.
- `ai-notify event codex` tracks turns silently. The Desktop-owned `notify` wrapper forwards completions to
  `ai-notify codex`, which checks the client that submitted the turn. Only recognized interactive clients can send
  desktop alerts.

The clipboard hook checks submission metadata and the transcript's first `session_meta` record (1 MiB limit). Codex CLI
0.180.0 reports `thread_source=user` even for unattended `codex exec` runs, so a transcript must identify a `cli` or
`vscode` session. Without a transcript path, the hook accepts those sources or an explicit user thread. Conflicting
metadata, unreadable headers, internal notifications, question replies, generated envelopes (heartbeats, delegations,
message board notifications and automation messages), shared multi-user message envelopes with unverified local
provenance, and Circadian's unattended repair prompt all skip copying.

`codex exec resume` can retain an interactive session header. On macOS, the hook checks up to six parent processes and
reads arguments only for the nearest Codex executable. It skips copying for local `exec` and `e` invocations and when
that check fails. Interactive `codex resume` and app-server sessions remain eligible. A shared or remote app server
hides the submitting client from the process tree, so the hook still relies on the event and session metadata there.

The hook removes marked pastes and images, fenced code and lines over 400 characters. It squeezes blank lines and keeps
complete lines up to 150 lines or 8,000 characters. At least 50 characters must remain before the hook adds a prefix
such as `[repo:dot-codex thread:0199a213]`. Unmarked pasted prose can look identical to typed text.

The hook writes nothing to stdout. Warnings go to stderr and all failures exit 0 so prompt submission continues.

Set `CODEX_CLIP_DEBUG=1` to append raw hook stdin to `hooks/UserPromptSubmit/.debug.jsonl`.

Check the installation or report Codex and Claude Code sessions:

```bash
ai-coord check
ai-coord status
ai-coord status --all
ai-coord status --json
```

Acquire literal repository paths before editing, wait for queued work, then release the scope when complete:

```bash
ai-coord start "task label" "src/owned-path"
ai-coord wait
ai-coord done
```

`ai-coord trailer` prints commit attribution. The `msg`, `inbox`, and `finding` commands provide bounded peer
communication and durable repository findings. Private state lives under `$XDG_STATE_HOME/ai-coord`, defaulting to
`~/.local/state/ai-coord`.

After adding or changing a non-managed hook, open `/hooks` in Codex CLI to review and trust the hook definition.

## Related

- https://github.com/PaulRBerg/dot-claude
- https://github.com/PaulRBerg/dot-gemini
- https://github.com/PaulRBerg/agent-skills/tree/main/toolkit/coord
