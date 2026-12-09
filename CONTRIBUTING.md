# Contributing

Please use the [issue page](https://github.com/bckohan/apps-ping/issues) to
report problems or suggest changes. Issues with attached PRs are more likely to
be accepted.

## Installation

The [justfile](https://just.systems/man/en/installation.html) has recipes for
all the development tasks, and [uv](https://docs.astral.sh/uv) manages the
environment and dependencies. To create the virtual environment and install the
development dependencies:

```sh
just setup
```

To update them later:

```sh
just install
```

## Static Analysis

[ruff](https://docs.astral.sh/ruff/) is used for linting, import sorting and
formatting. [mypy](http://mypy-lang.org/) and
[pyright](https://github.com/microsoft/pyright) check types. Static analysis
must pass before a PR is merged.

To fix what can be fixed automatically:

```sh
just fix
```

To run all static analysis without changing anything:

```sh
just check
```

## Running Tests

The tests use [pytest](https://docs.pytest.org) and live in `tests`. They don't
contact APPS or send notifications. All tests must pass before a PR is merged.

```sh
just test                                   # the whole suite
just test tests/test_ping.py::test_name     # one test
just debug-test tests/test_ping.py::test_name  # stop at the start of a test
```

## Just Recipes

Run `just` with no recipe to list all the commands.
