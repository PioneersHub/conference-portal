# CLAUDE.md

Guidance for Claude Code (claude.ai/code) when working in this repository.

Django 6 app for PyCon DE / PyData Berlin talks and schedules. Stack: Python 3.14, Tailwind v4,
HTMX, SQLite (dev) / PostgreSQL 19 (prod), `uv` for packages.

## Code style

- Python 3.14: use modern syntax. PEP 695 generics, `match`, structural pattern matching, and PEP
  758 `except` without parentheses (`except ValueError, TypeError:`) are all fine.
- 100-column width for code, comments, and docstrings. Fill the line: do not wrap at 80 or 88 out of
  habit. The `docformatter` hook enforces most docstrings, but not all of them, and nothing enforces
  comments. See the note below.
- Write comments and docstrings in plain, simple language. Explain the _why_, not the _what_.
- Never start a docstring with a bare lowercase function name: docformatter capitalizes the first
  word, so `event() returns ...` silently becomes `Event() returns ...`, which names something else.
  Qualify it (`PretalxClient.event() returns ...`) or wrap it in double backticks.
- A function whose body is only a docstring needs a trailing comment, or docformatter and
  ruff-format will fight over the blank line after it.
- Never use em-dash (`—`) or en-dash (`–`). Rephrase instead: a colon, a semicolon, parentheses, or
  two sentences. A spaced hyphen is not a substitute, it means something else. Hyphens are for
  compound words (`event-scoped`) and ranges (`09:00 - 17:30`).

### What docformatter does not catch

It skips any description containing a line it reads as a field list, and the pattern it uses for
that allows spaces in the field name (`^\s[a-zA-Z0-9_\- ]+ ?: [\S ]+`). So a description with an
ordinary colon in it, like `...has to hold: this is only for reporting.`, is left at whatever width
it was typed at. Not configurable: the patterns run for every `--style`, and `--force-wrap` bypasses
all structure detection and flattens real `Attributes:` sections.

So the width is on you for any docstring description containing a colon or a hyphenated aside, and
for every comment anywhere. Check those by eye; nothing else will.

## Tests and code quality

- Add or update tests whenever you change behavior. Target: 90%+ coverage.
- `uv run pytest` (full suite) or `uv run pytest -k test_name` (single test).
- Keep functions small and focused. If a function grows complex (deep nesting, many branches, hard
  to test), refactor before adding more to it. Extract helpers, split responsibilities.
- SonarQube has many false positives. Silence with `# NOSONAR` (and a one-line reason) only when the
  finding clearly does not apply. Default is to fix, not silence.
- When you change views, querysets, permissions, middleware, or auth code, consider spawning the
  `security-reviewer` subagent for a second pass (cross-event leaks, auth bypasses, PII in logs).
  Optional, not mandatory.

### SonarQube and Django templates

Its HTML analyzer does not know Django syntax, which produces two recurring classes of false
positive in `templates/`. Both are avoidable when writing the template:

- **A comment body is parsed as markup.** `{# ... #}` and `{% comment %}` are invisible to the
  analyzer, so a tag written literally in one becomes a real element in its parse, and prose inside
  an interactive element becomes that element's visible text. Name elements in prose
  (`a nav element`, `output elements`), use `{placeholder}` not `<placeholder>` for id patterns, and
  keep a comment out of a `<button>` or `<a>`.
- **A partial is analyzed as a standalone file.** Anything the including template supplies is
  invisible, so a labelled control in a partial still reports as unlabelled. Not fixable in the
  template; mark it false positive with the including template named as the reason.

`mcp__sonarqube__analyze_code_snippet` runs the real analyzer on one file, so a suspected false
positive can be confirmed (and a fix checked) without waiting for a full `/ci` upload.

## Before committing

```bash
uv run ruff check --fix .   # Lint + auto-fix
uv run ruff format .        # Format
zuban check                 # Strict type check (mypy-compatible, with django-stubs)
prek run -a                 # Run all pre-commit hooks (drop-in pre-commit replacement)
```

Anything under `.github/workflows/` is audited by [`zizmor`](https://docs.zizmor.sh)
(`uv run zizmor .`), as a pre-commit hook and in `zizmor.yml`, which also uploads SARIF to the
Security tab. A workflow edit must keep it clean: actions pinned to a full commit SHA,
`persist-credentials: false` on every checkout, and the narrowest `permissions` per job.

The full local CI + SonarQube refresh pipeline lives in the `/ci` skill
([.claude/skills/ci.md](.claude/skills/ci.md)). Claude **may** invoke it, but should do so
sparingly:

- Each run takes ~1-2 minutes and uploads to SonarCloud, so treat it as a verification step, not a
  loop.
- Run it at most twice per round of fixes, to confirm the findings actually cleared. Do not re-run
  just because the `mcp__sonarqube__*` tools still show yesterday's data; wait until there is a real
  set of changes to verify.

The `mcp__sonarqube__*` tools query findings from the last upload.

Two MCP servers are configured in `.mcp.json`: `sonarqube` (self-hosted Docker, full toolset) and
`sonarqubeCloud` (cloud-native HTTP, smaller toolset). Default is `sonarqube`. Only switch to
`sonarqubeCloud` if the Docker-based server is unavailable (e.g., Docker not running).

## Git

- Make small, atomic commits. One logical change per commit.
- **Commit as you go.** After finishing a discrete change (a single fix, one refactor, one file's
  worth of related edits), run the pre-commit checks and create the commit before moving to the next
  change. Do not batch many unrelated edits into one large commit at the end of a session.
- Write clear commit messages: short imperative subject, body describing the _why_.

## Things Claude must never do

- **Never push to GitHub** unless the user explicitly asks in this turn. Creating local commits is
  fine; `git push` is not.
- **Never skip hooks** (`--no-verify`, `--no-gpg-sign`). If a hook fails, fix the cause.
- **gpg-agent restart is pre-authorized.** If a commit hangs, times out, or fails with a pinentry /
  gpg-agent error (common after the laptop wakes from sleep), Claude MUST run
  `gpgconf --kill gpg-agent` itself via the Bash tool and retry the commit. Do not stop and wait for
  the user: this command is the standard fix, safe to run at any time, and the commit cannot
  complete until the agent is restarted.
- **Never commit real secrets.** If `django-vars.env` or `docker/.env` shows non-placeholder values
  in a staged diff, stop and flag it.
- **Never silence lint/type/SonarQube findings just to make CI pass.** Fix the underlying issue;
  silence only with a documented reason.
- **Never rewrite shared history** (`git rebase`, `git reset --hard`, force-push) on any branch that
  has been pushed, unless the user asks.

## Environment files

`django-vars.env` (local) and `docker/.env` (Docker Compose) must stay in sync. When you add,
rename, or remove a variable in one, update the other in the same commit.

## Context management

When compacting, preserve: the list of files modified in this session, any failing tests or open
SonarQube findings not yet resolved, and any pending todos. Drop large file dumps and exploratory
search output.

## Further reading

The `docs/` tree is a [Zensical](https://zensical.org/) site, published to GitHub Pages at
<https://pioneershub.github.io/conference-portal/> by `.github/workflows/docs.yml`. Load these
sources only when relevant; they are not auto-imported.

- Day-to-day commands, setup, CI: [docs/development/index.md](docs/development/index.md)
- CI/CD pipeline, GHCR images, server deploy: [docs/deployment/ci-cd.md](docs/deployment/ci-cd.md)
- App layout and integrations: [docs/architecture/index.md](docs/architecture/index.md)
- Data model reference: [docs/architecture/data-model.md](docs/architecture/data-model.md)
- Pretalx importer (modes, detect-and-review, image regen):
  [docs/reference/pretalx-sync.md](docs/reference/pretalx-sync.md)
- Management command reference:
  [docs/reference/management-commands.md](docs/reference/management-commands.md)
- Translations / i18n (makemessages, compilemessages, adding a language):
  [docs/development/translations.md](docs/development/translations.md)
- Env var reference: [docs/getting-started/configuration.md](docs/getting-started/configuration.md)
  and [django-vars.env](django-vars.env)
- Editing the docs site: [docs/development/documentation.md](docs/development/documentation.md)

<!-- BEGIN BEADS INTEGRATION v:1 profile:minimal hash:46cd31e7 -->
## Beads Issue Tracker

This project uses **bd (beads)** for issue tracking. Run `bd prime` to see full workflow context and commands.

### Quick Reference

```bash
bd ready              # Find available work
bd show <id>          # View issue details
bd update <id> --claim  # Claim work
bd close <id>         # Complete work
```

### Rules

- Use `bd` for ALL task tracking — do NOT use TodoWrite, TaskCreate, or markdown TODO lists
- Run `bd prime` for detailed command reference and session close protocol
- Use `bd remember` for persistent knowledge — do NOT use MEMORY.md files

**Architecture in one line:** issues live in a local Dolt DB; sync uses `refs/dolt/data` on your git remote; `.beads/issues.jsonl` is a passive export. See https://github.com/gastownhall/beads/blob/main/docs/core-concepts/sync-concepts.md for details and anti-patterns.

## Agent Context Profiles

The managed Beads block is task-tracking guidance, not permission to override repository, user, or orchestrator instructions.

- **Conservative (default)**: Use `bd` for task tracking. Do not run git commits, git pushes, or Dolt remote sync unless explicitly asked. At handoff, report changed files, validation, and suggested next commands.
- **Minimal**: Keep tool instruction files as pointers to `bd prime`; use the same conservative git policy unless active instructions say otherwise.
- **Team-maintainer**: Only when the repository explicitly opts in, agents may close beads, run quality gates, commit, and push as part of session close. A current "do not commit" or "do not push" instruction still wins.

## Session Completion

This protocol applies when ending a Beads implementation workflow. It is subordinate to explicit user, repository, and orchestrator instructions.

1. **File issues for remaining work** - Create beads for anything that needs follow-up
2. **Run quality gates** (if code changed) - Tests, linters, builds
3. **Update issue status** - Close finished work, update in-progress items
4. **Handle git/sync by active profile**:
   ```bash
   # Conservative/minimal/default: report status and proposed commands; wait for approval.
   git status

   # Team-maintainer opt-in only, unless current instructions forbid it:
   git pull --rebase
   bd dolt push
   git push
   git status
   ```
5. **Hand off** - Summarize changes, validation, issue status, and any blocked sync/commit/push step

**Critical rules:**
- Explicit user or orchestrator instructions override this Beads block.
- Do not commit or push without clear authority from the active profile or the current user request.
- If a required sync or push is blocked, stop and report the exact command and error.
<!-- END BEADS INTEGRATION -->

## Beads in this repository

The managed block above is the single Beads section. Two points it leaves open:

- Commits follow the Git section of this file: commit as you go, never push unless asked. That is
  the repository instruction the Beads profiles above defer to.
- Git hooks live in `.git/hooks`, never in the work tree, where a pull request could change what runs on
  checkout. `bd init` points `core.hooksPath` at `.beads/hooks`: undo that with
  `git config --unset core.hooksPath`, then run `bd hooks install`.
- Codex loads the `beads` skill from [.agents/skills/beads/SKILL.md](.agents/skills/beads/SKILL.md),
  and [.codex/hooks.json](.codex/hooks.json) refreshes Beads context around compaction. Re-running
  `bd setup codex` appends a second Beads section here; delete it again.
