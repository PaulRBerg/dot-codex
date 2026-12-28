# See https://just.systems/man/en/settings.html
set allow-duplicate-recipes
set allow-duplicate-variables
set shell := ["bash", "-euo", "pipefail", "-c"]
set unstable

export RUST_LOG := "warn"

# ---------------------------------------------------------------------------- #
#                                 DEPENDENCIES                                 #
# ---------------------------------------------------------------------------- #

bun := require("bun")
uv := require("uv")
gitleaks := require("gitleaks")
taplo := require("taplo")
prettier := "bunx --no-install prettier"
prettier_cache := ".cache/prettier/.prettier-cache"
prettier_globs := "\"**/*.{md,json,jsonc,yaml,yml}\""
ruff := "uvx --from 'ruff>=0.15.18,<0.16' ruff"

# ---------------------------------------------------------------------------- #
#                                   COMMANDS                                   #
# ---------------------------------------------------------------------------- #

@default:
    just --list

# Check documentation and configuration formatting.
[group("checks")]
@prettier-check +globs=prettier_globs:
    {{ prettier }} \
        --check \
        --cache \
        --cache-location {{ prettier_cache }} \
        --log-level warn \
        --no-error-on-unmatched-pattern \
        {{ globs }}
alias pc := prettier-check

# Format documentation and configuration.
[group("checks")]
@prettier-write +globs=prettier_globs:
    {{ prettier }} \
        --write \
        --cache \
        --cache-location {{ prettier_cache }} \
        --log-level warn \
        --no-error-on-unmatched-pattern \
        {{ globs }}
alias pw := prettier-write

# Check git history for leaked secrets; pass a git revision/range like `origin/main..HEAD`
[group("checks")]
[positional-arguments]
@gitleaks-check range="HEAD":
    git rev-list --max-count=1 "$1" >/dev/null
    {{ gitleaks }} git --config .gitleaks.toml --redact --no-banner --log-opts "$1" .
alias glc := gitleaks-check

# Check staged changes for leaked secrets
[group("checks")]
@gitleaks-staged:
    {{ gitleaks }} git --config .gitleaks.toml --redact --no-banner --staged .
alias gls := gitleaks-staged

# Check TOML formatting.
[group("checks")]
[positional-arguments]
@toml-format-check *files:
    {{ taplo }} format --check {{ files }}
alias tc := toml-format-check

# Format TOML files in place.
[group("checks")]
[positional-arguments]
@toml-format-write *files:
    {{ taplo }} format {{ files }}
alias tw := toml-format-write

# Check Python files.
[group("checks")]
@ruff-check:
    {{ ruff }} check .
alias rc := ruff-check

# Format Python files.
[group("checks")]
@ruff-write:
    {{ ruff }} check --fix .
    {{ ruff }} format .
alias rw := ruff-write

# Install Husky Git hooks for this checkout.
@hooks-install:
    bun run prepare

# Run staged-file checks.
[group("checks")]
@pre-commit:
    bash .husky/pre-commit
alias precommit := pre-commit

# Run hook unit tests.
@test-hooks:
    {{ uv }} run python -m unittest \
        hooks/UserPromptSubmit/copy_prompt_to_clipboard_test.py \
        hooks/PreToolUse/git_guard_test.py \
        hooks/PreToolUse/cua_recovery_test.py \
        hooks/PreCommit/pre_commit_test.py

# Run all tests.
@test: test-hooks
