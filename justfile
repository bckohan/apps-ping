set windows-shell := ["powershell.exe", "-NoLogo", "-Command"]

[private]
default:
    @just --list --list-submodules

# install the uv package manager
[linux]
[macos]
install-uv:
    curl -LsSf https://astral.sh/uv/install.sh | sh

# install the uv package manager
[windows]
install-uv:
    powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"

# create the venv and install the development dependencies
setup python="python":
    uv venv -p {{ python }}
    @just install

# update and install development dependencies
install *OPTS:
    uv sync {{ OPTS }}

# run static type checking with mypy
check-types-mypy *ENV:
    @just run {{ ENV }} --no-default-groups --group typing mypy

# run static type checking with pyright
check-types-pyright *ENV:
    @just run {{ ENV }} --no-default-groups --group typing pyright

# run all static type checking
check-types *ENV:
    @just check-types-mypy {{ ENV }}
    @just check-types-pyright {{ ENV }}

# run all static type checking in an isolated environment
check-types-isolated *ENV:
    @just check-types-mypy {{ ENV }} --exact --isolated
    @just check-types-pyright {{ ENV }} --exact --isolated

# run package checks
check-package:
    uv pip check

# remove the virtual environment and tool caches (keeps .apps_settings)
clean:
    python -c "import shutil; [shutil.rmtree(p, ignore_errors=True) for p in ('.venv', '.mypy_cache', '.pytest_cache', '.ruff_cache')]"
    python -c "import pathlib; pathlib.Path('.coverage').unlink(missing_ok=True)"

# lint the code
check-lint *ENV:
    @just run {{ ENV }} --no-default-groups --group lint ruff check --select I
    @just run {{ ENV }} --no-default-groups --group lint ruff check

# check if the code needs formatting
check-format *ENV:
    @just run {{ ENV }} --no-default-groups --group lint ruff format --check

# sort the python imports
sort-imports *ENV:
    @just run {{ ENV }} --no-default-groups --group lint ruff check --fix --select I

# format the code and sort imports
format *ENV:
    @just sort-imports {{ ENV }}
    just --fmt --unstable
    @just run {{ ENV }} --no-default-groups --group lint ruff format

# format the github workflow files
format-workflows:
    npx prettier --write ".github/workflows/*.{yml,yaml}"

# sort imports and fix linting issues
lint *ENV:
    @just sort-imports {{ ENV }}
    @just run {{ ENV }} --no-default-groups --group lint ruff check --fix

# fix formatting, linting issues and import sorting
fix *ENV:
    @just lint {{ ENV }}
    @just format {{ ENV }}

# run zizmor security analysis of the GitHub workflows
zizmor:
    uvx zizmor@1.33.1 --persona auditor .github/workflows/

# build the PyPI name placeholder packages into dist/
build-placeholders:
    uv build pypi/gdgps --out-dir dist/gdgps
    uv build pypi/gdgps-apps --out-dir dist/gdgps-apps
    uv build pypi/gdgps-apps-client --out-dir dist/gdgps-apps-client

# publish the PyPI name placeholders: push a signed pypi-v<VERSION> tag
release VERSION="0.0.0": zizmor build-placeholders
    @grep -qx 'version = "{{ VERSION }}"' pypi/gdgps/pyproject.toml
    @grep -qx 'version = "{{ VERSION }}"' pypi/gdgps-apps/pyproject.toml
    @grep -qx 'version = "{{ VERSION }}"' pypi/gdgps-apps-client/pyproject.toml
    git tag -s pypi-v{{ VERSION }} -m "PyPI placeholders {{ VERSION }}"
    git push https://github.com/bckohan/apps-ping.git pypi-v{{ VERSION }}

# run all static checks
check *ENV:
    @just check-lint {{ ENV }}
    @just check-format {{ ENV }}
    @just check-types {{ ENV }}
    @just check-package

# run all tests in an isolated environment (pass any uv run flags, e.g. -p 3.15)
test-all *ENV:
    @just run {{ ENV }} --no-default-groups --exact --group test --isolated pytest

# run specific tests (project venv)
test *TESTS:
    @just run --group test --no-sync pytest {{ TESTS }}

# debug a test
debug-test *TESTS:
    @just run pytest -o addopts='-ra -q' -s --trace {{ TESTS }}

# run the command in the virtual environment
run +ARGS:
    uv run {{ ARGS }}
