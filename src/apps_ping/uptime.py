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

Under each bar is a chart of the processor's load (the ``load`` column, from
0 to 100%) over the same ticks: the mean load in each tick, with a lighter band
up to the peak.

The *service* image counts a run as up if any processor succeeded in it, and
uses the mean load of the processors in each run.

A check that couldn't connect to APPS while the dispatcher reached APPS from
Cloudflare (see ``ping.is_github_network``) most likely hit a problem in the
network between GitHub and JPL. Its tick gets a dark dot. With
EXCUSE_GITHUB_NETWORK on, such checks are also left out of the tick, the uptime
and the current status, as if they hadn't run.
"""

from __future__ import annotations

import argparse
import csv
import os
import typing as t
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path

from .ping import (
    DEFAULT_PROCESSORS,
    LOG_TIME_FORMAT,
    is_github_network,
    parse_processors,
)

TICKS = 90

# failed checks a tick may have and still be green
BLIPS_TOLERATED = 1

# Leave failures that Cloudflare contradicts (GitHub network problems) out of
# the ticks, uptime and status. Off until there's data on how often it happens:
# until then they only get a dot.
EXCUSE_GITHUB_NETWORK = False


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

# the load chart, kept in a neutral blue so it doesn't read as a status
LOAD_COLOR = "#5b8def"

# the dot on a tick with a check that failed from GitHub only
GITHUB_NETWORK_COLOR = "#57606a"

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
    load: float | None = None  # the processor's load, 0 to 1
    # failed to connect while Cloudflare reached APPS
    github_network: bool = False

    @property
    def excused(self) -> bool:
        return EXCUSE_GITHUB_NETWORK and self.github_network


@dataclass
class Cell:
    label: str
    up: int = 0
    total: int = 0
    load_sum: float = 0.0
    load_count: int = 0
    load_peak: float | None = None
    github_network: int = 0  # checks that failed from GitHub only

    def add(self, check: Check) -> None:
        self.github_network += check.github_network
        if not check.excused:
            self.total += 1
            self.up += check.up
        if check.load is not None:
            self.load_sum += check.load
            self.load_count += 1
            self.load_peak = max(self.load_peak or 0.0, check.load)

    @property
    def load(self) -> float | None:
        """The mean load in this tick."""
        return self.load_sum / self.load_count if self.load_count else None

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
                load = row.get("load") or None
                checks.append(
                    Check(
                        when.replace(tzinfo=UTC),
                        row["processor"],
                        row["status"] == "OK",
                        float(load) if load is not None else None,
                        is_github_network(
                            row["status"],
                            row.get("detail") or "",
                            row.get("cf_probe") or "",
                        ),
                    )
                )
            except KeyError, TypeError, ValueError:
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


def mean(values: t.Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def service_checks(checks: list[Check], processors: list[str]) -> list[Check]:
    """
    One check per run: up if any of the processors was up in that run, with the
    mean load of the processors. A run that failed is a GitHub network failure
    if every processor's check was one. Excused checks are left out first.
    """
    runs: dict[datetime, list[Check]] = {}
    for check in checks:
        if check.processor in processors and not check.excused:
            runs.setdefault(check.time, []).append(check)
    service = []
    for when, run in sorted(runs.items()):
        up = any(c.up for c in run)
        service.append(
            Check(
                when,
                SERVICE,
                up,
                mean([c.load for c in run if c.load is not None]),
                not up and all(c.github_network for c in run),
            )
        )
    return service


def period_start(when: datetime, period: timedelta) -> datetime:
    """
    The start of the UTC-aligned period of the given length containing when.

    Periods are counted from a Monday, so multi-week periods start on Mondays.
    """
    epoch = datetime(1970, 1, 5, tzinfo=UTC)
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
                rows[row][idx].add(check)
    return rows


def window_uptime(cells: list[Cell]) -> str:
    up = sum(c.up for c in cells)
    total = sum(c.total for c in cells)
    return f"{100 * up / total:.2f} % uptime" if total else "No data"


def window_load(cells: list[Cell]) -> str:
    count = sum(c.load_count for c in cells)
    if not count:
        return ""
    return f"{100 * sum(c.load_sum for c in cells) / count:.0f} % mean load"


def current_load(checks: list[Check], processors: list[str]) -> float | None:
    """The mean load of the processors in the latest run that recorded one."""
    loaded = [c for c in checks if c.processor in processors and c.load is not None]
    if not loaded:
        return None
    latest = max(c.time for c in loaded)
    return mean([c.load for c in loaded if c.time == latest and c.load is not None])


def current_status(checks: list[Check], processors: list[str]) -> tuple[str, str]:
    """The status in the latest run: how many of the processors were up in it."""
    runs = [c for c in checks if c.processor in processors and not c.excused]
    if not runs:
        return NO_DATA
    latest = max(c.time for c in runs)
    ups = [c.up for c in runs if c.time == latest]
    if all(ups):
        return OPERATIONAL
    return DEGRADED if any(ups) else OUTAGE


FONT = "-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif"
MUTED = "#8c959f"


# (color, opacity, label) for each legend entry
LEGEND = (
    ("green", 1.0, "Success"),
    ("yellow", 1.0, "Degraded"),
    ("red", 1.0, "Outage"),
    ("none", 1.0, "No checks"),
    ("github", 1.0, "GitHub network"),
    ("load", 1.0, "Mean load"),
    ("load", 0.3, "Peak load"),
)


def render_svg(
    title: str,
    status: tuple[str, str],
    rows: dict[Row, list[Cell]],
    load: float | None = None,
) -> str:
    width, gap = 640, 2
    bar_h, load_h = 34, 22  # the status bar and the load chart under it
    top, row_h = 44, 108
    legend_y = top + row_h * len(rows) + 4
    height = legend_y + 12
    step = (width + gap) / TICKS
    tick_w = step - gap
    dot_r = min(2.0, tick_w / 2 - 0.5)
    status_text, status_color = status

    def text(x: float, y: float, body: str, **attrs: str | int) -> str:
        attrs = {"fill": MUTED, **attrs}
        extra = "".join(f' {k.replace("_", "-")}="{v}"' for k, v in attrs.items())
        return (
            f'<text x="{x:g}" y="{y:g}" font-family="{FONT}"{extra}>'
            f"{escape(body)}</text>"
        )

    header = status_text if load is None else f"{status_text} · load {100 * load:.0f}%"
    out = [
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" '
            f'height="{height}" viewBox="0 0 {width} {height}" role="img" '
            f'aria-label="{escape(title)}: {escape(header)}">'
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
    if load is not None:
        # sits to the left of the status, which is right aligned
        out.append(
            text(
                width - 18 - 8.6 * len(status_text) - 10,
                18,
                f"load {100 * load:.0f}%",
                font_size=13,
                text_anchor="end",
            )
        )
    for i, (row, cells) in enumerate(rows.items()):
        y = top + i * row_h
        load_bottom = y + bar_h + 4 + load_h
        out.append(f'<g aria-label="{escape(row.name)}">')
        for j, cell in enumerate(cells):
            x = j * step
            ratio = cell.ratio
            tip = (
                f"{cell.label}: {100 * ratio:.1f}% up ({cell.up}/{cell.total})"
                if ratio is not None
                else f"{cell.label}: no data"
            )
            if cell.load is not None:
                tip += f", load {100 * cell.load:.0f}%"
            if cell.github_network:
                tip += (
                    f", {cell.github_network} unreachable from GitHub but "
                    "reached from Cloudflare"
                    + (" (not counted)" if EXCUSE_GITHUB_NETWORK else "")
                )
            out.append(
                f'<rect x="{x:.2f}" y="{y}" width="{tick_w:.2f}" '
                f'height="{bar_h}" rx="1.5" fill="{COLORS[cell.color]}">'
                f"<title>{escape(tip)}</title></rect>"
            )
            if cell.github_network:
                out.append(
                    f'<circle cx="{x + tick_w / 2:.2f}" cy="{y + bar_h - 5}" '
                    f'r="{dot_r:.2f}" fill="{GITHUB_NETWORK_COLOR}">'
                    f"<title>{escape(tip)}</title></circle>"
                )
            for value, opacity in ((cell.load_peak, 0.3), (cell.load, 1.0)):
                if value is None:
                    continue
                h = max(1.0, load_h * min(value, 1.0))
                out.append(
                    f'<rect x="{x:.2f}" y="{load_bottom - h:.2f}" '
                    f'width="{tick_w:.2f}" height="{h:.2f}" fill="{LOAD_COLOR}" '
                    f'fill-opacity="{opacity}"/>'
                )
        # the load chart's baseline, so an idle node still shows a chart
        out.append(
            f'<line x1="0" y1="{load_bottom + 0.5}" x2="{width}" '
            f'y2="{load_bottom + 0.5}" stroke="{MUTED}" stroke-opacity="0.4"/>'
        )
        out.append("</g>")
        caption_y = load_bottom + 18
        middle = " · ".join(p for p in (window_uptime(cells), window_load(cells)) if p)
        out += [
            text(0, caption_y, row.since, font_size=12),
            text(width / 2, caption_y, middle, font_size=12, text_anchor="middle"),
            text(width, caption_y, row.until, font_size=12, text_anchor="end"),
        ]

    # the legend along the bottom, each entry placed after the last one
    x = 0.0
    for color, opacity, label in LEGEND:
        if color == "github":
            out.append(
                f'<circle cx="{x + 5:.2f}" cy="{legend_y - 4}" r="{dot_r:.2f}" '
                f'fill="{GITHUB_NETWORK_COLOR}"/>'
            )
        else:
            fill = LOAD_COLOR if color == "load" else COLORS[color]
            out.append(
                f'<rect x="{x:.2f}" y="{legend_y - 9}" width="10" height="10" '
                f'rx="1.5" fill="{fill}" fill-opacity="{opacity}"/>'
            )
        out.append(text(x + 14, legend_y, label, font_size=11))
        x += 14 + 6.3 * len(label) + 18  # about 6.3px a character at 11px
    out.append("</svg>")
    return "\n".join(out) + "\n"


def render(
    data_dir: Path, out_dir: Path, processors: list[str], now: datetime | None = None
) -> list[Path]:
    now = now or datetime.now(UTC)
    oldest = max(row.period * TICKS for row in ROWS)
    checks = load_checks(data_dir, since=now - oldest)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    targets = [
        (SERVICE, "APPS service", processors, service_checks(checks, processors))
    ]
    for proc in processors:
        targets.append((proc, proc, [proc], [c for c in checks if c.processor == proc]))
    for stem, title, procs, subset in targets:
        path = out_dir / f"{stem}.svg"
        path.write_text(
            render_svg(
                title,
                current_status(checks, procs),
                build_rows(subset, now),
                current_load(checks, procs),
            )
        )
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
