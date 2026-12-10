# AGENTS.md

This file is for Claude Code and other Claude-based AI assistants working in this repository.

## What This Repo Is

**apps-ping** — an end-to-end health check of JPL's APPS precise point
positioning service. It runs as a GitHub Actions workflow every 16 minutes; see
the README for how a check works, the results data and the uptime images.

## Tooling

Uses `just` as a task runner, `uv` for dependency management, and `hatchling` as the build backend.

### Setup
```bash
just setup        # create .venv and install the dev dependencies
just install      # sync the dev dependencies
```

### Tests
```bash
just test                              # run tests against project venv (fast iteration)
just test tests/test_ping.py           # run a specific file
just test-all                          # run full suite in an isolated environment
```

`just test` uses the project venv with `--no-sync` for speed. `just test-all` runs in a fully isolated environment and accepts any `uv run` flags.

### Linting / Formatting
```bash
just fix          # auto-fix lint + format
just check        # all static checks (lint, format, mypy, pyright) without modifying files
```

### Type Checking
```bash
just check-types  # mypy + pyright (project venv)
just check-types-isolated   # mypy + pyright in isolated env
```

## Project Structure

```
src/apps_ping/ping.py    # the check: verify the last submission, upload a new one, notify
src/apps_ping/uptime.py  # renders the uptime SVGs from the results CSVs
tests/                   # pytest test suite
data/                    # the RINEX file that is submitted
pypi/                    # empty packages that reserve the gdgps* names on PyPI
dispatcher/              # Cloudflare Worker that triggers the workflow every 16 minutes
.github/workflows/       # the ping workflow
```

Run `just zizmor` after changing a workflow; CI fails on any finding.

Results are committed to the separate `data` branch, never to `main`.
`.apps_settings` holds the APPS credential: it is gitignored and must never be
committed or printed.
