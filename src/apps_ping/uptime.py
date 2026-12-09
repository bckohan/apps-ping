"""
Render uptime bars from the monthly results CSVs as SVG images for the README.

Each image has four rows covering rolling windows that end now (UTC):

* Last Day: 24 cells, one per hour
* Last Week: 28 cells, one per 6 hours
* Last Month: 30 cells, one per day
* Last Year: 26 cells, one per 2 weeks (starting on Mondays)

A cell is

* green if every check in it succeeded
* yellow if some, but not all, succeeded
* red if every check in it failed
* gray if there were no checks in it

The *service* image counts a run as up if any processor succeeded in it.
"""

from __future__ import annotations

import argparse
import csv
import os
import typing as t
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path

from .ping import DEFAULT_PROCESSORS, LOG_TIME_FORMAT, parse_processors


@dataclass(frozen=True)
class Row:
    name: str
    period: timedelta
    cells: int
    label_format: str


ROWS = (
    Row("Last Day", timedelta(hours=1), 24, "%Y-%m-%d %H:00"),
    Row("Last Week", timedelta(hours=6), 28, "%Y-%m-%d %H:00"),
    Row("Last Month", timedelta(days=1), 30, "%Y-%m-%d"),
    Row("Last Year", timedelta(weeks=2), 26, "%Y-%m-%d"),
)

COLORS = {
    "green": "#2da44e",
    "yellow": "#d4a72c",
    "red": "#cf222e",
    "none": "#8c959f",
}

SERVICE = "service"


@dataclass(frozen=True)
class Check:
    time: datetime
    processor: str
    up: bool


@dataclass
class Cell:
    label: str
    up: int = 0
    total: int = 0

    @property
    def ratio(self) -> float | None:
        return self.up / self.total if self.total else None

    @property
    def color(self) -> str:
        ratio = self.ratio
        if ratio is None:
            return "none"
        if ratio == 1:
            return "green"
        if ratio > 0:
            return "yellow"
        return "red"


def read_csv(path: Path) -> list[Check]:
    """Read one results file, skipping rows that don't parse."""
    checks: list[Check] = []
    with path.open(newline="") as f:
        for row in csv.DictReader(f):
            try:
                when = datetime.strptime(row["checked_at"], LOG_TIME_FORMAT)
                checks.append(
                    Check(
                        when.replace(tzinfo=timezone.utc),
                        row["processor"],
                        row["status"] == "OK",
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
    return checks


def load_checks(data_dir: Path, since: datetime | None = None) -> list[Check]:
    """
    Read the checks in ``<data_dir>/<processor>/<year>/<mm>.csv``, oldest first.

    Months that end before ``since`` are not read.
    """
    first = f"{since:%Y/%m}" if since else ""
    checks: list[Check] = []
    for path in data_dir.glob("*/*/*.csv"):
        if f"{path.parent.name}/{path.stem}" >= first:
            checks.extend(read_csv(path))
    return sorted(checks, key=lambda c: c.time)


def service_checks(checks: list[Check], processors: list[str]) -> list[Check]:
    """One check per run: up if any of the processors was up in that run."""
    runs: dict[datetime, bool] = {}
    for check in checks:
        if check.processor in processors:
            runs[check.time] = runs.get(check.time, False) or check.up
    return [Check(when, SERVICE, up) for when, up in sorted(runs.items())]


def period_start(when: datetime, period: timedelta) -> datetime:
    """
    The start of the UTC-aligned period of the given length containing when.

    Periods are counted from a Monday, so multi-week periods start on Mondays.
    """
    epoch = datetime(1970, 1, 5, tzinfo=timezone.utc)
    return when - (when - epoch) % period


def build_rows(checks: t.Iterable[Check], now: datetime) -> dict[str, list[Cell]]:
    """Bucket checks into the cells of each row, oldest cell first."""
    rows: dict[str, list[Cell]] = {}
    firsts: dict[str, datetime] = {}
    for row in ROWS:
        last = period_start(now, row.period)
        first = last - row.period * (row.cells - 1)
        firsts[row.name] = first
        rows[row.name] = []
        for i in range(row.cells):
            start = first + row.period * i
            label = start.strftime(row.label_format)
            if row.period < timedelta(days=1):
                label += (start + row.period).strftime("-%H:00")
            elif row.period > timedelta(days=1):
                label += (start + row.period - timedelta(days=1)).strftime(
                    f" to {row.label_format}"
                )
            rows[row.name].append(Cell(f"{label} UTC"))

    for check in checks:
        for row in ROWS:
            idx = (check.time - firsts[row.name]) // row.period
            if 0 <= idx < row.cells:
                cell = rows[row.name][idx]
                cell.total += 1
                cell.up += check.up
    return rows


def window_uptime(cells: list[Cell]) -> str:
    up = sum(c.up for c in cells)
    total = sum(c.total for c in cells)
    return f"{100 * up / total:.1f}%" if total else "no data"


def render_svg(title: str, rows: dict[str, list[Cell]]) -> str:
    label_w, bar_w, pct_w = 80, 480, 70
    row_h, cell_h, gap = 22, 16, 2
    top = 26
    width = label_w + bar_w + pct_w
    height = top + row_h * len(rows) + 4
    text = (
        'fill="#8c959f" font-family="-apple-system,Segoe UI,Helvetica,Arial,sans-serif"'
    )

    out = [
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" '
            f'height="{height}" viewBox="0 0 {width} {height}" role="img" '
            f'aria-label="{escape(title)} uptime">'
        ),
        (
            f'<text x="0" y="16" font-size="14" font-weight="600" {text}>'
            f"{escape(title)}</text>"
        ),
    ]
    for i, (name, cells) in enumerate(rows.items()):
        y = top + i * row_h
        out.append(
            f'<text x="0" y="{y + cell_h - 4}" font-size="12" {text}>{name}</text>'
        )
        step = bar_w / len(cells)
        for j, cell in enumerate(cells):
            ratio = cell.ratio
            tip = (
                f"{cell.label}: {100 * ratio:.1f}% ({cell.up}/{cell.total})"
                if ratio is not None
                else f"{cell.label}: no data"
            )
            opacity = ' fill-opacity="0.25"' if cell.color == "none" else ""
            out.append(
                f'<rect x="{label_w + j * step:.2f}" y="{y}" '
                f'width="{step - gap:.2f}" height="{cell_h}" rx="2" '
                f'fill="{COLORS[cell.color]}"{opacity}><title>{escape(tip)}</title></rect>'
            )
        out.append(
            f'<text x="{width}" y="{y + cell_h - 4}" font-size="12" '
            f'text-anchor="end" {text}>{window_uptime(cells)}</text>'
        )
    out.append("</svg>")
    return "\n".join(out) + "\n"


def render(
    data_dir: Path, out_dir: Path, processors: list[str], now: datetime | None = None
) -> list[Path]:
    now = now or datetime.now(timezone.utc)
    oldest = max(row.period * row.cells for row in ROWS)
    checks = load_checks(data_dir, since=now - oldest)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    targets = [(SERVICE, "APPS service", service_checks(checks, processors))]
    targets += [
        (proc, proc, [c for c in checks if c.processor == proc]) for proc in processors
    ]
    for stem, title, subset in targets:
        path = out_dir / f"{stem}.svg"
        path.write_text(render_svg(title, build_rows(subset, now)))
        written.append(path)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render uptime SVGs from the results CSVs."
    )
    parser.add_argument(
        "data", type=Path, help="Directory of <processor>/<year>/<mm>.csv files."
    )
    parser.add_argument("out", type=Path, help="Directory to write SVGs to.")
    parser.add_argument(
        "--processors",
        type=parse_processors,
        default=parse_processors(
            os.environ.get("APPS_PING_PROCESSORS") or DEFAULT_PROCESSORS
        ),
        help="Comma separated processor labels (env: APPS_PING_PROCESSORS).",
    )
    args = parser.parse_args(argv)
    for path in render(args.data, args.out, args.processors):
        print(f"Wrote {path}")
    return 0
