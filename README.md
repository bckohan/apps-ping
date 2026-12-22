# apps-ping

![APPS service uptime](https://raw.githubusercontent.com/bckohan/apps-ping/data/uptime/service.svg)

![apps01ca uptime](https://raw.githubusercontent.com/bckohan/apps-ping/data/uptime/apps01ca.svg)

An end-to-end health check of JPL's
[Automatic Precise Point Positioning service (APPS)](https://apps.jpl.nasa.gov),
run every 16 minutes (90 times a day). Each run, a GitHub Actions workflow
submits a day of RINEX data from the USN8 station to every configured APPS
processor, approves it, and on the next run checks that it was processed and
that the position is right. If anything goes wrong it sends a push
notification through [ntfy](https://ntfy.sh).

## Reading the uptime bars

Each image shows the current status (from the latest run) and three bars of
90 ticks, each ending now (newest tick on the right, times in UTC):

| Bar           | Each tick is | Window   |
| ------------- | ------------ | -------- |
| Last 24 hours | 16 minutes   | 24 hours |
| Last 90 days  | one day      | 90 days  |
| Last year     | 4 days       | 360 days |

Under each status bar is a small blue chart of the processor's load over the
same ticks, from 0 to 100%. The darker part of each column is the mean load in
that tick, and the lighter part above it reaches the peak. Lining the two up
shows whether failures happen when a processor is busy or its storage is full.

The text under each bar gives the uptime and the mean load across the whole
bar. Since there's one check every 16 minutes, each tick in the 24 hour bar is
a single check. A legend along the bottom of each image explains the colors.

| Color  | Meaning                                         |
| ------ | ----------------------------------------------- |
| Green  | at most one check failed (a single blip is tolerated) |
| Yellow | two or more checks failed, but some succeeded   |
| Red    | every check failed                              |
| Gray   | no checks ran                                   |

In the 24 hour bar each tick is a single check, so a failed check is red.

A check that couldn't connect to APPS while the dispatcher reached APPS from
Cloudflare at the same time (see [Cloudflare's check](#cloudflares-check)) is a
problem with the network between GitHub and JPL, not APPS. The images treat it
as if it hadn't run: it doesn't count towards a tick's color, the uptime or the
current status, and a tick with only such checks is gray.

The status is **Operational** if every processor passed in the latest run,
**Degraded** if only some did, and **Outage** if none did. Next to it is the
load from the latest run.

The **APPS service** image counts a run as up if at least one processor
passed its check, and shows the mean load of the processors. Each processor has its own image too.

The images are rendered from the [results data](#results-data).

## Results data

Every check result is recorded on the
[`data`](https://github.com/bckohan/apps-ping/tree/data) branch, in one CSV
file per processor per month:

```
data/<processor>/<year>/<mm>.csv
```

For example, `data/apps01ca/2026/12.csv`:

```csv
checked_at,processor,status,load,compute_load,storage_load,detail,cf_probe,cf_ms
2026-12-01T00:07:42Z,apps01ca,OK,0.1248,0.0833,0.1663,,ok,84
2026-12-01T00:23:39Z,apps01ca,OK,0.1873,0.2083,0.1662,previous ping still processing,ok,91
2026-12-01T00:39:51Z,apps01ca,FAIL,0.1250,0.0833,0.1666,Submission apps-ping-apps01ca-20261201T000742Z failed to process: ...,ok,88
```

| Column       | Meaning                                                   |
| ------------ | --------------------------------------------------------- |
| `checked_at` | when the run started, in UTC                              |
| `processor`  | the APPS processor label                                  |
| `status`     | `OK`, `FAIL` (APPS problem) or `ERROR` (the check itself failed) |
| `load`         | the processor's overall load, combining the next two      |
| `compute_load` | the processor's compute load                              |
| `storage_load` | the processor's storage load                              |
| `detail`     | the first line of the problem, or a note                  |
| `cf_probe`   | the dispatcher's check of APPS from Cloudflare just before the run: `ok`, `http_<code>` (a server error), `timeout` or `error` |
| `cf_ms`      | how long the dispatcher's check took, in milliseconds     |

The three load columns are fractions from 0 to 1, read from the processor's
`api/usr/load/` endpoint just before its check. They are empty if the load
couldn't be read, which doesn't fail the check. Files from before 2026-12-09
have empty load columns.

The two `cf_` columns are empty for runs the dispatcher didn't start (the
backup schedule, manual runs) and for checks before 2026-12-21. Every
processor's row in a run gets the same values.

`OK previous ping still processing` means the check was healthy, but no new
submission was uploaded because the last one has not finished yet (it has up to
an hour). `FAIL` and `ERROR` rows are notified as described in
[How a check works](#how-a-check-works).

The current month's file is updated every 16 minutes. Read files straight from
`https://raw.githubusercontent.com/bckohan/apps-ping/data/data/<processor>/<year>/<mm>.csv`.

Once a month is over, its files are also published as a
[release](https://github.com/bckohan/apps-ping/releases) tagged
`data-<year>-<mm>`, with one `<processor>-<year>-<mm>.csv` asset per processor.

## How a check works

The workflow ([`.github/workflows/ping.yml`](.github/workflows/ping.yml)) is
started every 16 minutes by a Cloudflare Worker (see
[Trigger](#trigger)). For each processor, the check
([`src/apps_ping/ping.py`](src/apps_ping/ping.py)):

1. Finds the newest submission named `apps-ping-<processor>-<time>` and checks
   it:
   * Processed (results Available or Retrieved): download the results and
     read the position from `gd2e_summary.txt`. If it is within 20 mm of
     the reference position, that's fine. Otherwise, or if the results can't
     be read: **notify**.
   * In the Error state, or carrying an error flag: **notify**.
   * Still in progress after more than 60 minutes: **notify** (stuck).
   * Still in progress but newer than that: approve it if it is waiting on
     approval, then stop without uploading another, so pings don't pile up on a
     busy service.
2. Deletes old ping submissions to stay under the account quota. It keeps the
   newest one and the last 3 that failed, so failures can be looked at.
3. Uploads [`data/usn83250.26d.xz`](data/usn83250.26d.xz) to that processor,
   waits up to 10 minutes for it to be verified, and approves it. Any upload,
   verification or approval failure **notifies** straight away. Whether it
   processes is checked by the next run.

The reference position is USN8's position from this data file, as APPS
computed it on 2026-11-24 (`REFERENCE_XYZ` in
[`ping.py`](src/apps_ping/ping.py)). The 20 mm limit is the straight-line
(3D) distance between the two positions.

After a problem it still uploads a fresh submission, so the next run checks the
new one instead of reporting the same problem again.

A single failed check is treated as a blip and isn't notified. The second
failure in a row is notified, then once an hour (counted from the first
failure) while the failures last. Runs in between still record the failure but
stay quiet. When a notified failure passes again, an **APPS ping recovered**
notification is sent. All problems found in one run go out as a single
notification. If every processor failed, its title is **APPS service DOWN**. If the workflow fails in
a way the check can't report (for example, installing dependencies fails), a
final workflow step sends the notification instead.

## Configuration

| Setting                | Where                     | Default          |
| ---------------------- | ------------------------- | ---------------- |
| `APPS_SETTINGS`        | repository **secret**     | (required)       |
| `APPS_PING_PROCESSORS` | repository **variable**   | `apps01ca`       |
| `NTFY_TOPIC`           | repository **variable**   | `apps-ping-usn8` |

* `APPS_SETTINGS` is the contents of the APPS credential file, which you can
  download from your [APPS account settings](https://apps.jpl.nasa.gov/account/settings).
* `APPS_PING_PROCESSORS` is a comma separated list of the processor labels to
  check.
* Subscribe to `NTFY_TOPIC` in the ntfy app to get the notifications.

Set variables under **Settings > Secrets and variables > Actions**, or with
`gh variable set APPS_PING_PROCESSORS --body "apps01ca,apps02xx"`.

## Trigger

GitHub's `schedule` trigger is best effort and often skips runs, so a small
Cloudflare Worker in [`dispatcher/`](dispatcher) starts the workflow every 16
minutes from 00:07 UTC (00:07, 00:23, 00:39, 00:55, 01:11, ...) through
GitHub's `workflow_dispatch` API. If GitHub
rejects the request (for example, because the token expired), the Worker sends
an ntfy notification.

The workflow's own hourly schedule, at 17 past the hour, is kept as a backup.
It stands down if the last recorded check is less than 20 minutes old.

### Cloudflare's check

Just before starting each run, the Worker sends a `HEAD` request to
`https://apps.jpl.nasa.gov/` (10 second timeout, no credentials) and passes the
result to the workflow as the `cf_probe` and `cf_ms` inputs, which go into the
[results data](#results-data). Any answer below HTTP 500 counts as `ok`.

When a check fails because the runner couldn't connect to APPS
(`ConnectTimeout` or `ConnectionError`), the alert says whether Cloudflare
reached APPS at the same time. If it did, the problem is most likely the
network between GitHub and JPL; if not, APPS or JPL's network was unreachable.
Such checks are left out of the uptime images, as if they hadn't run
(`EXCUSE_GITHUB_NETWORK` in `src/apps_ping/uptime.py`), but they are still
recorded in the results data and still count towards alerts.

The Worker needs a `GITHUB_TOKEN` secret: a
[fine-grained personal access token](https://github.com/settings/personal-access-tokens/new)
limited to this repository, with **Actions: Read and write** permission. To set
it up or change it:

```bash
cd dispatcher
npm install
npx wrangler login
npx wrangler secret put GITHUB_TOKEN   # paste the token when prompted
npx wrangler deploy
```

Logs are under **Workers & Pages > apps-ping-dispatcher > Logs** in the
Cloudflare dashboard, or run `npx wrangler tail` from `dispatcher/`. When the
token expires, create a new one and run `wrangler secret put` again.

## Running locally

```bash
just install
# put your credential in .apps_settings (it is gitignored)
APPS_SETTINGS_FILE=.apps_settings uv run apps-ping data/usn83250.26d.xz --data results
uv run apps-ping-uptime results uptime
```

Run `uv run apps-ping --help` for the other options. A local run sends real
notifications if something fails.

## PyPI name placeholder

`pypi/gdgps-apps-client` is a placeholder package published at version 0.0.0
on PyPI and TestPyPI. It exists only so nobody else can register that name: the
real APPS client is distributed from its own index. It installs only a stub
`gdgps_apps_client` module whose import raises an `ImportError` telling the user
they installed the wrong library.

`just release` builds it, runs zizmor and pushes a signed `pypi-v0.0.0` tag.
The release workflow (`.github/workflows/release.yml`) then:

1. checks the tag is signed by the pinned maintainer key and matches the
   package's version,
2. publishes to TestPyPI, then waits for approval on the `pypi` environment,
3. publishes to PyPI with trusted publishing (no API tokens),
4. creates a GitHub release with the Sigstore-signed distributions.

## Notes

* The workflow commits only to the `data` branch, never to `main`.
* The uptime images in this README are served from the `data` branch, so
  GitHub may show a copy that is a few minutes old.
* The APPS client library is installed from the wheel in the repository root.
  Its `httpsig` dependency still needs `pkg_resources`, so `setuptools` is
  pinned below 81.
