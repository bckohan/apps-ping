"""
Render status-page style uptime bars from the monthly results CSVs as SVG
images for the README.

Each image shows the current status, then three bars of 90 ticks each, ending
now (UTC):

* Last 24 hours: one tick per 16 minutes, which is one check per tick
* Last 90 days: one tick per day
* Last year: one tick per 4 days (360 days in all)

A tick is

* green if at most one check in it failed (a single blip is tolerated), as
  long as at least one succeeded
* yellow if two or more failed, but some succeeded
* red if every check in it failed
* gray if there were no checks in it

In the 24 hour bar each tick is a single check, so it is green or red.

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

TICKS = 90

# failed checks a tick may have and still be green
BLIPS_TOLERATED = 1


@dataclass(frozen=True)
class Row:
    name: str
    period: timedelta
    since: str  # caption under the left end of the bar
    until: str  # caption under the right end of the bar


ROWS = (
    Row("Last 24 hours", timedelta(minutes=16), "24 hours ago", "Now"),
    Row("Last 90 days", timedelta(days=1), "90 days ago", "Today"),
    Row("Last year", timedelta(days=4), "360 days ago", "Today"),
)

COLORS = {
    "green": "#2fcc66",
    "yellow": "#f1c40f",
    "red": "#e74c3c",
    "none": "#b3bac5",
}

# the current status shown in the header: (text, color)
OPERATIONAL = ("Operational", "green")
DEGRADED = ("Degraded", "yellow")
OUTAGE = ("Outage", "red")
NO_DATA = ("No data", "none")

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
        if not self.total:
            return "none"
        if not self.up:
            return "red"
        return "green" if self.total - self.up <= BLIPS_TOLERATED else "yellow"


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


def cell_label(start: datetime, period: timedelta) -> str:
    end = start + period
    if period < timedelta(days=1):
        return f"{start:%Y-%m-%d %H:%M}-{end:%H:%M} UTC"
    if period == timedelta(days=1):
        return f"{start:%Y-%m-%d} UTC"
    return f"{start:%Y-%m-%d} to {end - timedelta(days=1):%Y-%m-%d} UTC"


def build_rows(checks: t.Iterable[Check], now: datetime) -> dict[Row, list[Cell]]:
    """Bucket checks into the ticks of each row, oldest first."""
    rows: dict[Row, list[Cell]] = {}
    firsts: dict[Row, datetime] = {}
    for row in ROWS:
        first = period_start(now, row.period) - row.period * (TICKS - 1)
        firsts[row] = first
        rows[row] = [
            Cell(cell_label(first + row.period * i, row.period)) for i in range(TICKS)
        ]

    for check in checks:
        for row in ROWS:
            idx = (check.time - firsts[row]) // row.period
            if 0 <= idx < TICKS:
                cell = rows[row][idx]
                cell.total += 1
                cell.up += check.up
    return rows


def window_uptime(cells: list[Cell]) -> str:
    up = sum(c.up for c in cells)
    total = sum(c.total for c in cells)
    return f"{100 * up / total:.2f} % uptime" if total else "No data"


def current_status(checks: list[Check], processors: list[str]) -> tuple[str, str]:
    """The status in the latest run: how many of the processors were up in it."""
    runs = [c for c in checks if c.processor in processors]
    if not runs:
        return NO_DATA
    latest = max(c.time for c in runs)
    ups = [c.up for c in runs if c.time == latest]
    if all(ups):
        return OPERATIONAL
    return DEGRADED if any(ups) else OUTAGE


FONT = "-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif"
MUTED = "#8c959f"


def render_svg(title: str, status: tuple[str, str], rows: dict[Row, list[Cell]]) -> str:
    width, bar_h, gap = 640, 34, 2
    top, row_h = 44, 78
    height = top + row_h * len(rows) - 14
    step = (width + gap) / TICKS
    status_text, status_color = status

    def text(x: float, y: float, body: str, **attrs: str | int) -> str:
        attrs = {"fill": MUTED, **attrs}
        extra = "".join(f' {k.replace("_", "-")}="{v}"' for k, v in attrs.items())
        return (
            f'<text x="{x:g}" y="{y:g}" font-family="{FONT}"{extra}>'
            f"{escape(body)}</text>"
        )

    out = [
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" '
            f'height="{height}" viewBox="0 0 {width} {height}" role="img" '
            f'aria-label="{escape(title)}: {status_text}">'
        ),
        text(0, 18, title, font_size=16, font_weight=600),
        f'<circle cx="{width - 6}" cy="13" r="5" fill="{COLORS[status_color]}"/>',
        text(
            width - 18,
            18,
            status_text,
            font_size=14,
            text_anchor="end",
            fill=COLORS[status_color],
            font_weight=600,
        ),
    ]
    for i, (row, cells) in enumerate(rows.items()):
        y = top + i * row_h
        out.append(f'<g aria-label="{escape(row.name)}">')
        for j, cell in enumerate(cells):
            ratio = cell.ratio
            tip = (
                f"{cell.label}: {100 * ratio:.1f}% up ({cell.up}/{cell.total})"
                if ratio is not None
                else f"{cell.label}: no data"
            )
            out.append(
                f'<rect x="{j * step:.2f}" y="{y}" width="{step - gap:.2f}" '
                f'height="{bar_h}" rx="1.5" fill="{COLORS[cell.color]}">'
                f"<title>{escape(tip)}</title></rect>"
            )
        out.append("</g>")
        caption_y = y + bar_h + 18
        out += [
            text(0, caption_y, row.since, font_size=12),
            text(
                width / 2,
                caption_y,
                window_uptime(cells),
                font_size=12,
                text_anchor="middle",
            ),
            text(width, caption_y, row.until, font_size=12, text_anchor="end"),
        ]
    out.append("</svg>")
    return "\n".join(out) + "\n"


def render(
    data_dir: Path, out_dir: Path, processors: list[str], now: datetime | None = None
) -> list[Path]:
    now = now or datetime.now(timezone.utc)
    oldest = max(row.period * TICKS for row in ROWS)
    checks = load_checks(data_dir, since=now - oldest)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    targets = [
        (
            SERVICE,
            "APPS service",
            current_status(checks, processors),
            service_checks(checks, processors),
        )
    ]
    for proc in processors:
        subset = [c for c in checks if c.processor == proc]
        targets.append((proc, proc, current_status(subset, [proc]), subset))
    for stem, title, status, subset in targets:
        path = out_dir / f"{stem}.svg"
        path.write_text(render_svg(title, status, build_rows(subset, now)))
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
