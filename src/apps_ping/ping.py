"""
End-to-end health check of the APPS PPP service, run every 16 minutes.

Each invocation is short and stateless; all state lives in APPS itself as
submissions named ``apps-ping-<processor>-<upload time>``.

Every configured processor is checked independently. For each one:

1. Find the most recent ping submission and check it:

   * processed, and its position is within ``TOLERANCE_M`` (3D distance) of
     ``REFERENCE_XYZ`` -> fine
   * processed, but the position is off or can't be read from the results ->
     notify
   * in the Error state, or carrying an error flag -> notify
   * still in progress and older than ``max_age`` -> notify (stuck)
   * still in progress and younger than ``max_age`` -> approve it if it is
     waiting on approval, then exit *without* uploading so we do not pile
     submissions onto a busy service

2. Delete old ping submissions so we stay under the account quota.

3. Upload a fresh submission to that processor, wait for it to be verified and
   approve it. Any failure here notifies immediately. Whether it processes is
   checked by the next invocation.

All problems found in one invocation are sent as a single notification.
"""

from __future__ import annotations

import argparse
import csv
import io
import math
import os
import re
import sys
import tarfile
import time
import traceback
import typing as t
import warnings
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import requests

# httpsig (a gdgps_apps dependency) imports the deprecated pkg_resources
warnings.filterwarnings("ignore", message="pkg_resources is deprecated")

from gdgps_apps.apps import APPS
from gdgps_apps.defines import Data, DataFlag, GIPSYXData
from gdgps_apps.exceptions import DataNotFound

PREFIX = "apps-ping-"
NAME_TIME_FORMAT = "%Y%m%dT%H%M%SZ"
# older pings had no processor in the name, those fall back to their location
NAME_RE = re.compile(
    rf"^{re.escape(PREFIX)}(?:(?P<processor>\S+?)-)?(?P<time>\d{{8}}T\d{{6}}Z)"
)
LOG_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

DEFAULT_PROCESSORS = "apps01ca"

NTFY_URL = "https://ntfy.sh"
DEFAULT_NTFY_TOPIC = "apps-ping-usn8"

# Only results that are actually available count as a success. Done is the
# short step between processing and the results being available.
SUCCESS_STATES = {Data.AVAILABLE, Data.RETRIEVED}
PRE_VERIFY_STATES = {Data.NASCENT, Data.SUBMITTED}
IN_PROGRESS_STATES = {
    Data.NASCENT,
    Data.SUBMITTED,
    Data.VERIFIED,
    Data.WAITING,
    Data.APPROVED,
    Data.QUEUED,
    Data.PROCESSING,
    Data.DONE,
}

# The position of USN8 on 2026-11-21, as APPS computed it (with JPL Rapid
# products) for apps-ping-apps01ca-20261124T210803Z. The data is uploaded as
# data/usn83250.26d.xz (Hatanaka compressed RINEX 2.11). Each new result
# must land within TOLERANCE_M of it, as a straight-line (3D) distance.
REFERENCE_XYZ = (1112161.955049965, -4842854.681741786, 3985497.097385227)
TOLERANCE_M = 0.020

# the file in the results archive with the final position
SUMMARY_FILE = "gd2e_summary.txt"

# how many errored ping submissions to keep around for inspection
KEEP_ERRORED = 3


@dataclass
class Ping:
    id: str
    name: str
    processor: str | None
    uploaded: datetime
    state: str
    flags: list[dict[str, t.Any]]

    @classmethod
    def from_data(cls, data: dict[str, t.Any]) -> Ping | None:
        match = NAME_RE.match(data.get("name") or "")
        if not match:
            return None
        return cls(
            id=data["id"],
            name=data["name"],
            processor=match.group("processor") or data.get("location"),
            uploaded=datetime.strptime(match.group("time"), NAME_TIME_FORMAT).replace(
                tzinfo=UTC
            ),
            state=data.get("state", ""),
            flags=data.get("flags") or [],
        )

    @property
    def state_name(self) -> str:
        try:
            return Data.get_verbose_state(self.state)
        except KeyError:
            return repr(self.state)

    def error_flags(self) -> list[str]:
        return [
            f"{flag.get('header')}: {flag.get('detail')}"
            if flag.get("detail")
            else str(flag.get("header"))
            for flag in self.flags
            if flag.get("level") == DataFlag.ERROR
        ]

    def age(self, now: datetime) -> timedelta:
        return now - self.uploaded


class PingProblem(Exception):
    """A condition that warrants notifying the user."""


def log(msg: str) -> None:
    print(msg, flush=True)


def run_url() -> str | None:
    """Link to the GitHub Actions run, if we're in one."""
    server = os.environ.get("GITHUB_SERVER_URL")
    repo = os.environ.get("GITHUB_REPOSITORY")
    run_id = os.environ.get("GITHUB_RUN_ID")
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return None


def notify(
    title: str,
    message: str,
    topic: str | None = None,
    tags: str = "satellite,warning",
    priority: str = "high",
) -> bool:
    """Send a push notification via ntfy.sh. Never raises."""
    topic = topic or os.environ.get("NTFY_TOPIC") or DEFAULT_NTFY_TOPIC
    headers = {"Title": title, "Tags": tags, "Priority": priority}
    if url := run_url():
        headers["Click"] = url
    try:
        requests.post(
            f"{NTFY_URL}/{topic}",
            data=message.encode(),
            headers=headers,
            timeout=10,
        ).raise_for_status()
        return True
    except Exception as err:  # noqa: BLE001 - notification must never raise
        log(f"ntfy notification failed: {err}")
        return False


def list_pings(apps: APPS) -> list[Ping]:
    """All ping submissions, newest first."""
    # the server ignores filter{} queries, so filter client side
    pings = [p for d in apps.list_data() if (p := Ping.from_data(d))]
    return sorted(pings, key=lambda p: p.uploaded, reverse=True)


def pings_for(pings: list[Ping], processor: str) -> list[Ping]:
    return [p for p in pings if p.processor == processor]


def check_previous(apps: APPS, prev: Ping, now: datetime, max_age: timedelta) -> bool:
    """
    Check the state of the previous ping submission.

    :return: True if a new submission should be uploaded, False if the previous
        one is still legitimately in progress.
    :raises PingProblem: if the previous submission failed or is stuck
    """
    age_min = int(prev.age(now).total_seconds() // 60)
    log(
        f"Previous ping {prev.name} ({prev.id}) is {prev.state_name}, {age_min} min old"
    )

    if prev.state == Data.ERROR:
        errors = "\n".join(prev.error_flags()) or "(no error flags)"
        raise PingProblem(f"Submission {prev.name} failed to process:\n{errors}")

    if prev.state in SUCCESS_STATES:
        if flagged := prev.error_flags():
            raise PingProblem(
                f"Submission {prev.name} finished with errors:\n" + "\n".join(flagged)
            )
        check_position(apps, prev)
        log("Previous ping processed successfully.")
        return True

    if prev.state in IN_PROGRESS_STATES:
        if prev.age(now) > max_age:
            raise PingProblem(
                f"Submission {prev.name} has not processed after {age_min} minutes "
                f"(stuck in {prev.state_name})."
            )
        if prev.state == Data.VERIFIED:
            # the run that uploaded it timed out before verification finished
            approve(apps, prev.id, prev.name)
        log("Previous ping still in progress, not uploading another.")
        return False

    raise PingProblem(
        f"Submission {prev.name} is in unexpected state {prev.state_name}"
    )


def parse_position(summary: str) -> tuple[float, float, float]:
    """
    Read the PPP solution from a gd2e_summary.txt. It is the line after the
    ``PPP Solution: XYZ`` header: ``<station> <X> <Y> <Z> <deltas...>``.
    """
    lines = iter(summary.splitlines())
    for line in lines:
        if "PPP Solution: XYZ" in line:
            for row in lines:
                if parts := row.split():
                    x, y, z = (float(v) for v in parts[1:4])
                    return x, y, z
    raise ValueError("no PPP Solution: XYZ line")


def position_error(xyz: t.Sequence[float], ref: t.Sequence[float]) -> float:
    """The straight-line (3D) distance between two XYZ positions, in meters."""
    return math.dist(xyz, ref)


def read_summary(archive: bytes) -> str:
    """Pull gd2e_summary.txt out of a results archive, without writing to disk."""
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as tar:
        for member in tar:
            if (
                member.isfile()
                and Path(member.name).name == SUMMARY_FILE
                and (f := tar.extractfile(member))
            ):
                return f.read().decode(errors="replace")
    raise ValueError(f"no {SUMMARY_FILE} in the results")


def check_position(
    apps: APPS,
    ping: Ping,
    ref: t.Sequence[float] = REFERENCE_XYZ,
    tolerance: float = TOLERANCE_M,
) -> float:
    """
    Download the results of a processed ping and check its position.

    :return: the distance from the reference in meters
    :raises PingProblem: if the results can't be read or the position is off
    """
    try:
        resp = apps.download_result(ping.id, stream=False, write_to_disk=False)
        if resp is None:
            raise ValueError("APPS has no results to download")
        resp.raise_for_status()
        xyz = parse_position(read_summary(resp.content))
    except Exception as err:
        raise PingProblem(
            f"Could not read the position from the results of {ping.name}: {err}"
        ) from err
    error = position_error(xyz, ref)
    deltas = ", ".join(
        f"d{axis}={1000 * (a - b):+.1f}" for axis, a, b in zip("XYZ", xyz, ref)
    )
    log(f"Position is {1000 * error:.1f} mm from the reference ({deltas} mm)")
    if error > tolerance:
        raise PingProblem(
            f"Submission {ping.name} position is {1000 * error:.1f} mm from the "
            f"reference, over the {1000 * tolerance:.0f} mm limit ({deltas} mm)."
        )
    return error


def approve(apps: APPS, data_id: str, name: str) -> None:
    log(f"Approving {name} ({data_id}) for processing.")
    try:
        ok = apps.approve(data_id)
    except Exception as err:
        raise PingProblem(f"Approval of {name} failed: {err}") from err
    if not ok:
        raise PingProblem(f"Approval of {name} was rejected.")


def cleanup(apps: APPS, pings: list[Ping]) -> None:
    """
    Delete old ping submissions to stay under quota. The newest ping is always
    kept (the next run checks it), as are the most recent errored pings.
    Deletion failures are logged but are not fatal.
    """
    errored = 0
    for ping in pings[1:]:
        if ping.state in IN_PROGRESS_STATES:
            continue
        if ping.state == Data.ERROR:
            errored += 1
            if errored <= KEEP_ERRORED:
                continue
        try:
            log(f"Deleting old ping {ping.name} ({ping.state_name}).")
            apps.delete_data(ping.id)
        except Exception as err:  # noqa: BLE001 - cleanup is best effort
            log(f"Unable to delete {ping.name}: {err}")


def upload(
    apps: APPS,
    file: Path,
    now: datetime,
    verify_timeout: timedelta,
    processor: str,
    poll_interval: float = 15,
) -> None:
    """
    Upload a new ping submission to the given processor and approve it once
    verified.

    If verification does not finish within ``verify_timeout`` we exit quietly:
    the next run approves it or reports it as stuck.

    :raises PingProblem: if the upload, verification or approval fails
    """
    name = f"{PREFIX}{processor}-{now.strftime(NAME_TIME_FORMAT)}"
    log(f"Uploading {file} to {processor} as {name}.")
    try:
        resp = apps.upload_gipsyx(
            str(file),
            processor=processor,
            name=name,
            email_notify=False,
            processing_mode=GIPSYXData.STATIC,
        )
    except Exception as err:
        raise PingProblem(f"Upload of {name} failed: {err}") from err

    data_id = resp.get("id") if isinstance(resp, dict) else None
    if not data_id:
        raise PingProblem(f"Upload of {name} returned no id: {resp}")
    log(f"Uploaded {name} ({data_id}).")

    deadline = time.monotonic() + verify_timeout.total_seconds()
    state = resp.get("state", Data.SUBMITTED)
    detail: dict[str, t.Any] = resp
    while True:
        if state not in PRE_VERIFY_STATES:
            break
        if time.monotonic() >= deadline:
            log(
                f"{name} still {Data.get_verbose_state(state)} after "
                f"{verify_timeout}; leaving it for the next run."
            )
            return
        time.sleep(poll_interval)
        try:
            detail = apps.detail(data_id)
        except DataNotFound:
            # may not have replicated to the portal yet
            continue
        state = detail.get("state", state)

    ping = Ping.from_data({**detail, "id": data_id, "name": name})
    assert ping
    log(f"{name} is {ping.state_name}.")
    if state == Data.ERROR:
        errors = "\n".join(ping.error_flags()) or "(no error flags)"
        raise PingProblem(f"Submission {name} failed verification:\n{errors}")
    if state == Data.VERIFIED:
        approve(apps, data_id, name)
    elif state not in IN_PROGRESS_STATES | SUCCESS_STATES:
        raise PingProblem(f"Submission {name} is in unexpected state {ping.state_name}")


def run(
    apps: APPS,
    file: Path,
    max_age: timedelta,
    verify_timeout: timedelta,
    processor: str,
    pings: list[Ping],
    now: datetime | None = None,
    poll_interval: float = 15,
) -> str:
    """
    Run one ping cycle against one processor.

    :param pings: This processor's ping submissions, newest first.
    :return: A short note on what happened, empty if a new ping was uploaded.
    :raises PingProblem: on any condition the user should be notified of
    """
    now = now or datetime.now(UTC)
    should_upload = True
    problem: PingProblem | None = None
    if pings:
        try:
            should_upload = check_previous(apps, pings[0], now, max_age)
        except PingProblem as err:
            # report it, but still upload a fresh submission so the next run
            # checks that one instead of re-reporting this one
            problem = err
    else:
        log("No previous ping submission found.")

    cleanup(apps, pings)

    if should_upload:
        try:
            upload(
                apps, file, now, verify_timeout, processor, poll_interval=poll_interval
            )
        except PingProblem as err:
            if problem is None:
                raise
            raise PingProblem(f"{problem}\n\nAlso: {err}") from err

    if problem:
        raise problem
    return "" if should_upload else "previous ping still processing"


CSV_FIELDS: tuple[str, ...] = (
    "checked_at",
    "processor",
    "status",
    "load",
    "compute_load",
    "storage_load",
    "detail",
    "cf_probe",
    "cf_ms",
)

# The node's api/usr/load/ fields, as fractions from 0 to 1, by column. "load"
# combines the other two.
LOAD_FIELDS = {"load": "load", "compute_load": "compute", "storage_load": "store"}


def node_load(apps: APPS, processor: str) -> dict[str, float]:
    """
    Read a processor's load, keyed by column. Never raises: if the load can't
    be read the columns are left empty.
    """
    try:
        client = apps.get_processor(processor)
        if client is None:
            raise ValueError("unknown processor")
        ok, meta = client.ping()
        if not ok or not isinstance(meta, dict):
            raise ValueError(meta)
        return {col: float(meta[key]) for col, key in LOAD_FIELDS.items()}
    except Exception as err:  # noqa: BLE001 - the load is extra information
        log(f"Could not read the load of {processor}: {err}")
        return {}


# Errors that mean the runner never got a connection to APPS. When the
# dispatcher reached APPS from Cloudflare at the same time, the likely cause is
# the network between GitHub and JPL, not APPS.
CONNECTION_ERRORS = frozenset({"ConnectTimeout", "ConnectionError"})

PROBE_RE = re.compile(r"ok|timeout|error|http_\d{3}", re.ASCII)
PROBE_MS_RE = re.compile(r"\d{1,6}", re.ASCII)


@dataclass(frozen=True)
class Probe:
    """
    The dispatcher's own check that APPS answers, made from Cloudflare just
    before it starts this run: ``ok`` if APPS answered (below HTTP 500),
    ``http_<code>`` for a server error, ``timeout`` or ``error``, and how long
    it took in milliseconds. Empty when the run wasn't started by the
    dispatcher.
    """

    result: str = ""
    ms: str = ""

    @classmethod
    def parse(cls, result: str | None, ms: str | None) -> Probe:
        """Keep only well formed values: these come from workflow inputs."""
        result, ms = (result or "").strip(), (ms or "").strip()
        return cls(
            result if PROBE_RE.fullmatch(result) else "",
            ms if PROBE_MS_RE.fullmatch(ms) else "",
        )


def is_connection_failure(status: str, detail: str) -> bool:
    """Whether a recorded check failed because APPS couldn't be connected to."""
    return status == "ERROR" and detail.split(":", 1)[0].strip() in CONNECTION_ERRORS


def is_github_network(status: str, detail: str, probe: str) -> bool:
    """
    A connection failure while Cloudflare reached APPS: most likely the
    network between GitHub's runners and JPL rather than APPS itself.
    """
    return probe == "ok" and is_connection_failure(status, detail)


def record_path(data_dir: Path, processor: str, when: datetime) -> Path:
    """The monthly results file: ``<data_dir>/<processor>/<year>/<mm>.csv``."""
    return data_dir / processor / f"{when:%Y}" / f"{when:%m}.csv"


def upgrade_columns(path: Path) -> None:
    """Rewrite a results file written with older columns to have CSV_FIELDS."""
    with path.open(newline="") as f:
        reader = csv.DictReader(f)
        if tuple(reader.fieldnames or ()) == CSV_FIELDS:
            return
        rows = list(reader)
    with path.open("w", newline="") as out:
        writer = csv.DictWriter(
            out, CSV_FIELDS, extrasaction="ignore", lineterminator="\n"
        )
        writer.writeheader()
        writer.writerows(rows)


def write_record(
    data_dir: Path,
    now: datetime,
    processor: str,
    status: str,
    detail: str = "",
    load: t.Mapping[str, float] | None = None,
    probe: Probe | None = None,
) -> Path:
    """Append a check result to the processor's monthly CSV file."""
    path = record_path(data_dir, processor, now)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        upgrade_columns(path)
    new = not path.exists()
    load = load or {}
    probe = probe or Probe()
    with path.open("a", newline="") as out:
        writer = csv.writer(out, lineterminator="\n")
        if new:
            writer.writerow(CSV_FIELDS)
        writer.writerow(
            [
                now.strftime(LOG_TIME_FORMAT),
                processor,
                status,
                *(f"{load[col]:.4f}" if col in load else "" for col in LOAD_FIELDS),
                " ".join(detail.split())[:200],  # keep it on one line
                probe.result,
                probe.ms,
            ]
        )
    return path


# While a processor keeps failing, remind this often (from when it started).
REMIND_EVERY = timedelta(hours=1)


@dataclass
class Streak:
    """The run of failed checks at the end of a processor's recorded results."""

    failures: int = 0
    since: datetime | None = None  # the first failed check in the run
    last: datetime | None = None  # the latest recorded check


def failure_streak(data_dir: Path, processor: str, now: datetime) -> Streak:
    """Read this month's and last month's results for the current failure run."""
    last_month = now.replace(day=1) - timedelta(days=1)
    rows: list[tuple[datetime, str]] = []
    for month in (last_month, now):
        path = record_path(data_dir, processor, month)
        if not path.exists():
            continue
        with path.open(newline="") as f:
            for row in csv.DictReader(f):
                try:
                    when = datetime.strptime(row["checked_at"], LOG_TIME_FORMAT)
                except KeyError, TypeError, ValueError:
                    continue
                rows.append((when.replace(tzinfo=UTC), row["status"]))
    rows.sort()
    streak = Streak(last=rows[-1][0] if rows else None)
    for when, status in reversed(rows):
        if status == "OK":
            break
        streak.failures += 1
        streak.since = when
    return streak


def should_notify(streak: Streak, now: datetime) -> bool:
    """
    Whether a failure in this run should be notified, given the failures
    recorded before it.

    A single failed check is tolerated as a blip. The second in a row is
    notified, then once every REMIND_EVERY (counted from the first) while the
    failures last.
    """
    if not streak.failures or streak.since is None or streak.last is None:
        return False
    if streak.failures == 1:
        return True
    return (now - streak.since) // REMIND_EVERY > (
        streak.last - streak.since
    ) // REMIND_EVERY


def set_output(key: str, value: str) -> None:
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a") as out:
            out.write(f"{key}={value}\n")


def parse_processors(value: str) -> list[str]:
    return [p for p in re.split(r"[\s,]+", value) if p]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check the last APPS ping submissions and upload new ones."
    )
    parser.add_argument("file", type=Path, help="RINEX file to submit.")
    parser.add_argument(
        "--settings",
        default=os.environ.get("APPS_SETTINGS_FILE", "~/.apps_settings"),
        help="Path to the APPS credential file (env: APPS_SETTINGS_FILE).",
    )
    parser.add_argument(
        "--processors",
        type=parse_processors,
        default=parse_processors(
            os.environ.get("APPS_PING_PROCESSORS") or DEFAULT_PROCESSORS
        ),
        help=(
            "Comma separated labels of the processors to ping "
            f"(env: APPS_PING_PROCESSORS, default: {DEFAULT_PROCESSORS})."
        ),
    )
    parser.add_argument(
        "--max-age",
        type=int,
        default=60,
        help="Minutes a submission may take to process before it is stuck.",
    )
    parser.add_argument(
        "--verify-timeout",
        type=int,
        default=10,
        help="Minutes to wait for a new upload to be verified.",
    )
    parser.add_argument(
        "--data",
        type=Path,
        default=None,
        help="Append each result to <DATA>/<processor>/<year>/<mm>.csv.",
    )
    parser.add_argument(
        "--cf-probe",
        default=os.environ.get("CF_PROBE"),
        help="Result of the dispatcher's check of APPS from Cloudflare (env: CF_PROBE).",
    )
    parser.add_argument(
        "--cf-ms",
        default=os.environ.get("CF_MS"),
        help="How long the dispatcher's check took, in milliseconds (env: CF_MS).",
    )
    args = parser.parse_args(argv)
    probe = Probe.parse(args.cf_probe, args.cf_ms)
    if probe.result:
        log(f"Cloudflare's check of APPS: {probe.result} in {probe.ms or '?'} ms")
    if not args.processors:
        parser.error("no processors configured")
    now = datetime.now(UTC)

    # processor -> (status, note)
    results: dict[str, tuple[str, str]] = {}
    # processor -> load columns, read before its check
    loads: dict[str, dict[str, float]] = {}

    def unexpected(err: Exception) -> str:
        log(traceback.format_exc())
        return f"{type(err).__name__}: {err}"

    try:
        if not args.file.is_file():
            raise FileNotFoundError(args.file)
        apps = APPS(settings_file=os.path.expanduser(args.settings))
        pings = list_pings(apps)
    except Exception as err:  # noqa: BLE001 - report anything unexpected
        msg = unexpected(err)
        results = {proc: ("ERROR", msg) for proc in args.processors}
    else:
        for proc in args.processors:
            log(f"--- {proc} ---")
            loads[proc] = node_load(apps, proc)
            try:
                note = run(
                    apps,
                    args.file,
                    max_age=timedelta(minutes=args.max_age),
                    verify_timeout=timedelta(minutes=args.verify_timeout),
                    processor=proc,
                    pings=pings_for(pings, proc),
                    now=now,
                )
                log("OK")
                results[proc] = ("OK", note)
            except PingProblem as problem:
                log(f"PROBLEM: {problem}")
                results[proc] = ("FAIL", str(problem))
            except Exception as err:  # noqa: BLE001 - report anything unexpected
                results[proc] = ("ERROR", unexpected(err))

    # Read the failure history before this run's results are added to it.
    streaks = {
        proc: failure_streak(args.data, proc, now) if args.data else Streak()
        for proc in results
    }
    if args.data:
        for proc, (status, note) in results.items():
            write_record(
                args.data,
                now,
                proc,
                status,
                note.split("\n")[0],
                loads.get(proc),
                probe,
            )

    # only failures that were notified (two or more in a row) get a recovery
    recovered = [
        proc
        for proc, (status, _) in results.items()
        if status == "OK" and streaks[proc].failures > 1
    ]
    if recovered:
        notify(
            f"APPS ping recovered: {', '.join(recovered)}",
            "\n".join(
                f"[{proc}] passed again after {streaks[proc].failures} failed checks."
                for proc in recovered
            ),
            tags="satellite,white_check_mark",
            priority="default",
        )

    failed = {proc: res for proc, res in results.items() if res[0] != "OK"}
    if not failed:
        return 0

    # Without a results history there's no way to tell a blip, so notify.
    if not args.data or any(should_notify(streaks[proc], now) for proc in failed):
        if len(failed) == len(results):
            title = "APPS service DOWN"
        else:
            title = f"APPS ping failed: {', '.join(failed)}"
        parts = []
        for proc, (status, note) in failed.items():
            if probe.result and is_connection_failure(status, note):
                note += (
                    "\n(Cloudflare reached APPS at the same time: likely GitHub's "
                    "network, not APPS)"
                    if probe.result == "ok"
                    else f"\n(also unreachable from Cloudflare: {probe.result})"
                )
            if since := streaks[proc].since:
                note += f"\n(failing since {since.strftime(LOG_TIME_FORMAT)})"
            parts.append(f"[{proc}] {note}")
        sent = notify(title, "\n\n".join(parts))
    else:
        log("A first failure, or one notified recently; not notifying.")
        sent = True  # handled, so the workflow shouldn't send its own alert
    set_output("notified", str(sent).lower())
    return 1


if __name__ == "__main__":
    sys.exit(main())
