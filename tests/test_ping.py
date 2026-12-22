import csv
import io
import re
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests
from gdgps_apps.defines import Data, DataFlag
from gdgps_apps.exceptions import DataNotFound

from apps_ping import ping
from apps_ping.ping import PingProblem

NOW = datetime(2026, 11, 21, 12, 0, 0, tzinfo=timezone.utc)
MAX_AGE = timedelta(minutes=60)
VERIFY_TIMEOUT = timedelta(seconds=0.05)
FILE = Path(__file__)
PROC = "apps01ca"


def name_at(minutes_ago, processor=PROC, now=NOW):
    stamp = (now - timedelta(minutes=minutes_ago)).strftime(ping.NAME_TIME_FORMAT)
    return f"{ping.PREFIX}{processor}-{stamp}"


def sub(id, minutes_ago, state, flags=(), processor=PROC):
    return {
        "id": id,
        "name": name_at(minutes_ago, processor),
        "state": state,
        "flags": list(flags),
    }


ERROR_FLAG = {"level": DataFlag.ERROR, "header": "Data Editing Failed.", "detail": "x"}
OK_FLAG = {"level": DataFlag.SUCCESS, "header": "PPP Successful", "detail": None}


SUMMARY = """---   Residual Summary:
------------------------------------------------------------------
---   IonoFreeL_1W_2W   included      4.714386e-03    2.411299e-02   -2.501957e-02      2630 (  99.8% )
------------------------------------------------------------------

                   PPP Solution: XYZ                                DeltaXYZ(Sol-Nom)               DeltaENV (meters)
USN8 {0} {1} {2} 3.795E-02  -5.544E-01  -3.844E-01  -8.711E-02  -6.439E-01  1.855E-01

"""


def results_archive(
    offset=(0.0, 0.0, 0.0), summary=SUMMARY, name="run/gd2e_summary.txt"
):
    """A results tarball whose position is REFERENCE_XYZ moved by offset meters."""
    xyz = [f"{a + b!r}" for a, b in zip(ping.REFERENCE_XYZ, offset)]
    files = {name: summary.format(*xyz), "run/APPS_summary.txt": "# not this one"}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(path)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class FakeResponse:
    def __init__(self, content, status=200):
        self.content = content
        self.status = status

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")


class FakeProcessor:
    def __init__(self, load):
        self.load = load

    def ping(self):
        if isinstance(self.load, Exception):
            return False, self.load
        return True, self.load


LOAD = {"load": 0.125, "compute": 0.0833, "store": 0.1666}


class FakeAPPS:
    def __init__(self, data=(), upload_state=Data.SUBMITTED, states=()):
        self.data = list(data)
        self.upload_state = upload_state
        self.states = list(states)  # successive states returned by detail()
        self.uploads = []
        self.approved = []
        self.deleted = []
        self.upload_error = None
        self.upload_errors = {}  # processor -> exception
        self.approve_ok = True
        self.result = FakeResponse(results_archive())
        self.loads = {}  # processor -> load reply, default LOAD
        self.downloaded = []

    def list_data(self, query=None):
        return list(self.data)

    def upload_gipsyx(self, file, **kwargs):
        if err := self.upload_error or self.upload_errors.get(kwargs["processor"]):
            raise err
        self.uploads.append(kwargs)
        return {"id": "new", "name": kwargs["name"], "state": self.upload_state}

    def detail(self, uuid, query=None):
        state = self.states.pop(0) if self.states else Data.SUBMITTED
        if state is DataNotFound:
            raise DataNotFound("nope", uuid=uuid)
        flags = [ERROR_FLAG] if state == Data.ERROR else []
        return {"id": uuid, "state": state, "flags": flags}

    def approve(self, uuid):
        self.approved.append(uuid)
        return self.approve_ok

    def get_processor(self, label):
        return FakeProcessor(self.loads.get(label, LOAD))

    def download_result(self, uuid, stream=True, write_to_disk=True):
        assert not write_to_disk
        self.downloaded.append(uuid)
        return self.result

    def delete_data(self, uuid):
        self.deleted.append(uuid)
        return True


def run(apps, processor=PROC):
    pings = ping.pings_for(ping.list_pings(apps), processor)
    ping.run(
        apps,
        FILE,
        MAX_AGE,
        VERIFY_TIMEOUT,
        processor=processor,
        pings=pings,
        now=NOW,
        poll_interval=0,
    )


def test_ignores_foreign_submissions_and_uploads_when_none():
    apps = FakeAPPS(
        [{"id": "x", "name": "sfer.crx", "state": Data.ERROR}],
        states=[Data.VERIFIED],
    )
    run(apps)
    assert apps.uploads[0]["name"] == "apps-ping-apps01ca-20261121T120000Z"
    assert apps.uploads[0]["processor"] == PROC
    assert apps.uploads[0]["email_notify"] is False
    assert apps.approved == ["new"]
    assert apps.deleted == []


def test_previous_success_uploads_and_approves():
    apps = FakeAPPS(
        [sub("a", 60, Data.AVAILABLE, [OK_FLAG])],
        states=[DataNotFound, Data.SUBMITTED, Data.VERIFIED],
    )
    run(apps)
    assert apps.downloaded == ["a"]
    assert len(apps.uploads) == 1
    assert apps.approved == ["new"]


def test_position_within_tolerance_is_fine():
    apps = FakeAPPS([sub("a", 60, Data.RETRIEVED)], states=[Data.VERIFIED])
    apps.result = FakeResponse(results_archive((0.010, -0.010, 0.010)))  # 17.3 mm
    run(apps)
    assert len(apps.uploads) == 1


def test_position_off_notifies_but_still_uploads():
    apps = FakeAPPS([sub("a", 60, Data.AVAILABLE)], states=[Data.VERIFIED])
    apps.result = FakeResponse(results_archive((0.030, 0.0, -0.030)))  # 42.4 mm
    with pytest.raises(PingProblem, match=r"42\.4 mm from .*dX=\+30\.0, dY=\+0\.0"):
        run(apps)
    assert len(apps.uploads) == 1


@pytest.mark.parametrize(
    "result, match",
    [
        (None, "no results to download"),
        (FakeResponse(b"", status=404), "HTTP 404"),
        (FakeResponse(b"not a tarball"), "Could not read the position"),
        (FakeResponse(results_archive(name="run/other.txt")), "no gd2e_summary.txt"),
        (FakeResponse(results_archive(summary="no solution {0}{1}{2}")), "no PPP"),
    ],
)
def test_unreadable_results_notify(result, match):
    apps = FakeAPPS([sub("a", 60, Data.AVAILABLE)], states=[Data.VERIFIED])
    apps.result = result
    with pytest.raises(PingProblem, match=match):
        run(apps)


def test_parse_position_from_real_summary():
    archive = Path(__file__).parent / "data" / "gd2e_summary.txt"
    assert ping.parse_position(archive.read_text()) == ping.REFERENCE_XYZ


def test_previous_error_notifies_but_still_uploads():
    apps = FakeAPPS([sub("a", 60, Data.ERROR, [ERROR_FLAG])], states=[Data.VERIFIED])
    with pytest.raises(PingProblem, match="Data Editing Failed"):
        run(apps)
    assert len(apps.uploads) == 1
    assert apps.approved == ["new"]


def test_success_with_error_flag_is_a_problem():
    apps = FakeAPPS(
        [sub("a", 60, Data.AVAILABLE, [ERROR_FLAG])], states=[Data.VERIFIED]
    )
    with pytest.raises(PingProblem, match="finished with errors"):
        run(apps)


def test_young_in_progress_skips_upload():
    apps = FakeAPPS([sub("a", 30, Data.PROCESSING)])
    run(apps)
    assert apps.uploads == []
    assert apps.approved == []


def test_young_verified_is_approved_without_new_upload():
    apps = FakeAPPS([sub("a", 30, Data.VERIFIED)])
    run(apps)
    assert apps.uploads == []
    assert apps.approved == ["a"]


def test_stuck_notifies_and_uploads_fresh():
    apps = FakeAPPS([sub("a", 61, Data.QUEUED)], states=[Data.VERIFIED])
    with pytest.raises(PingProblem, match="not processed after 61 minutes"):
        run(apps)
    assert len(apps.uploads) == 1


def test_upload_failure_notifies():
    apps = FakeAPPS([sub("a", 60, Data.AVAILABLE)])
    apps.upload_error = RuntimeError("boom")
    with pytest.raises(PingProblem, match="Upload of .* failed: boom"):
        run(apps)


def test_combined_problems_are_both_reported():
    apps = FakeAPPS([sub("a", 60, Data.ERROR, [ERROR_FLAG])])
    apps.upload_error = RuntimeError("boom")
    with pytest.raises(PingProblem, match="(?s)failed to process.*Also: Upload"):
        run(apps)


def test_verification_error_notifies():
    apps = FakeAPPS(states=[Data.ERROR])
    with pytest.raises(PingProblem, match="failed verification"):
        run(apps)


def test_approval_rejected_notifies():
    apps = FakeAPPS(states=[Data.VERIFIED])
    apps.approve_ok = False
    with pytest.raises(PingProblem, match="rejected"):
        run(apps)


def test_slow_verification_is_left_for_next_run():
    apps = FakeAPPS(states=[Data.SUBMITTED] * 1000)
    run(apps)
    assert len(apps.uploads) == 1
    assert apps.approved == []


def test_auto_approved_upload_is_fine():
    apps = FakeAPPS(upload_state=Data.APPROVED)
    run(apps)
    assert apps.approved == []


def test_done_is_still_in_progress():
    apps = FakeAPPS([sub("a", 30, Data.DONE)])
    run(apps)
    assert apps.uploads == []
    apps = FakeAPPS([sub("a", 61, Data.DONE)], states=[Data.VERIFIED])
    with pytest.raises(PingProblem, match="stuck in Done"):
        run(apps)


def test_write_record_layout(tmp_path):
    nov = datetime(2026, 11, 30, 23, 7, 1, tzinfo=timezone.utc)
    dec = datetime(2026, 12, 1, 0, 7, 2, tzinfo=timezone.utc)
    ping.write_record(tmp_path, nov, PROC, "OK")
    ping.write_record(tmp_path, nov, PROC, "FAIL", 'bad, "quoted"\nnote')
    path = ping.write_record(tmp_path, dec, PROC, "OK")
    assert path == tmp_path / PROC / "2026" / "12.csv"
    assert (tmp_path / PROC / "2026" / "11.csv").read_text() == (
        "checked_at,processor,status,load,compute_load,storage_load,detail,cf_probe,cf_ms\n"
        "2026-11-30T23:07:01Z,apps01ca,OK,,,,,,\n"
        '2026-11-30T23:07:01Z,apps01ca,FAIL,,,,"bad, ""quoted"" note",,\n'
    )
    assert path.read_text().splitlines()[1] == "2026-12-01T00:07:02Z,apps01ca,OK,,,,,,"


def test_write_record_load_and_column_upgrade(tmp_path):
    path = tmp_path / PROC / "2026" / "12.csv"
    path.parent.mkdir(parents=True)
    path.write_text(
        "checked_at,processor,status,detail\n2026-12-01T00:07:42Z,apps01ca,OK,\n"
    )
    when = datetime(2026, 12, 1, 0, 23, 39, tzinfo=timezone.utc)
    load = {"load": 0.12481394, "compute_load": 0.08333333, "storage_load": 0.1662945}
    ping.write_record(tmp_path, when, PROC, "OK", "note", load)
    assert path.read_text() == (
        "checked_at,processor,status,load,compute_load,storage_load,detail,cf_probe,cf_ms\n"
        "2026-12-01T00:07:42Z,apps01ca,OK,,,,,,\n"
        "2026-12-01T00:23:39Z,apps01ca,OK,0.1248,0.0833,0.1663,note,,\n"
    )


def test_ping_name_parsing():
    legacy = ping.Ping.from_data(
        {"id": "a", "name": "apps-ping-20261121T120000Z", "location": "apps01ca"}
    )
    assert legacy and legacy.processor == "apps01ca"
    assert legacy.uploaded == NOW
    new = ping.Ping.from_data(
        {"id": "b", "name": "apps-ping-apps02-x-20261121T120000Z (1)", "location": "z"}
    )
    assert new and new.processor == "apps02-x"
    assert ping.Ping.from_data({"id": "c", "name": "apps-ping-foo"}) is None


def test_other_processors_pings_are_ignored():
    apps = FakeAPPS(
        [sub("other", 10, Data.PROCESSING, processor="apps02")],
        states=[Data.VERIFIED],
    )
    run(apps)
    assert len(apps.uploads) == 1
    assert apps.deleted == []


def test_cleanup_keeps_newest_and_recent_errors():
    data = [sub("newest", 60, Data.AVAILABLE)]
    data += [sub(f"ok{i}", 120 + i, Data.AVAILABLE) for i in range(3)]
    data += [sub(f"err{i}", 200 + i, Data.ERROR) for i in range(5)]
    data += [sub("busy", 300, Data.PROCESSING)]
    apps = FakeAPPS(data, states=[Data.VERIFIED])
    run(apps)
    assert sorted(apps.deleted) == ["err3", "err4", "ok0", "ok1", "ok2"]


def main(monkeypatch, tmp_path, apps, *args, notified=None):
    monkeypatch.setattr(ping, "APPS", lambda settings_file: apps)
    monkeypatch.setattr(ping.time, "sleep", lambda s: None)
    sent = notified if notified is not None else []
    monkeypatch.setattr(
        ping, "notify", lambda title, msg, **kw: sent.append((title, msg)) or True
    )
    data = tmp_path / "data"
    code = ping.main([str(FILE), "--data", str(data), *args])
    return code, read_records(data)


def read_records(data):
    """All CSV rows under data as '<checked_at> <processor> <status> [detail]'."""
    lines = []
    for path in sorted(data.glob("*/*/*.csv")):
        with path.open(newline="") as f:
            for row in csv.DictReader(f):
                fields = ("checked_at", "processor", "status", "detail")
                lines.append(" ".join(row[k] for k in fields if row[k]))
    return "".join(f"{line}\n" for line in lines)


STAMP = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"


def test_main_ok_logs_each_processor(monkeypatch, tmp_path):
    sent = []
    code, log = main(
        monkeypatch,
        tmp_path,
        FakeAPPS(upload_state=Data.APPROVED),
        "--processors",
        "apps01ca, apps02",
        notified=sent,
    )
    assert code == 0
    assert sent == []
    lines = log.splitlines()
    assert re.fullmatch(rf"{STAMP} apps01ca OK", lines[0])
    assert re.fullmatch(rf"{STAMP} apps02 OK", lines[1])
    assert lines[0][:20] == lines[1][:20]


def test_main_records_load(monkeypatch, tmp_path):
    apps = FakeAPPS(upload_state=Data.APPROVED)
    apps.loads["apps02"] = ConnectionError("down")
    code, _ = main(monkeypatch, tmp_path, apps, "--processors", "apps01ca,apps02")
    assert code == 0
    rows = {}
    for path in (tmp_path / "data").glob("*/*/*.csv"):
        with path.open(newline="") as f:
            for row in csv.DictReader(f):
                rows[row["processor"]] = row
    assert (
        rows["apps01ca"]["load"],
        rows["apps01ca"]["compute_load"],
        rows["apps01ca"]["storage_load"],
    ) == ("0.1250", "0.0833", "0.1666")
    assert rows["apps02"]["status"] == "OK"  # the load is extra information
    assert rows["apps02"]["load"] == ""


def test_main_processors_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("APPS_PING_PROCESSORS", "p1,p2")
    apps = FakeAPPS(upload_state=Data.APPROVED)
    code, log = main(monkeypatch, tmp_path, apps)
    assert code == 0
    assert [u["processor"] for u in apps.uploads] == ["p1", "p2"]


def test_main_one_processor_down(monkeypatch, tmp_path):
    sent = []
    apps = FakeAPPS(upload_state=Data.APPROVED)
    apps.upload_errors["apps02"] = RuntimeError("unreachable")
    seed(tmp_path, (16, "FAIL"), processors=("apps02",))  # so this is the 2nd
    code, log = main(
        monkeypatch, tmp_path, apps, "--processors", "apps01ca,apps02", notified=sent
    )
    assert code == 1
    assert " apps01ca OK" in log
    assert re.search(r" apps02 FAIL Upload of apps-ping-apps02-.* unreachable", log)
    assert sent[0][0] == "APPS ping failed: apps02"
    assert sent[0][1].startswith("[apps02] Upload of")


def test_main_all_processors_down(monkeypatch, tmp_path):
    sent = []
    apps = FakeAPPS()
    apps.upload_error = RuntimeError("unreachable")
    seed(tmp_path, (16, "FAIL"), processors=("apps01ca", "apps02"))
    code, _ = main(
        monkeypatch, tmp_path, apps, "--processors", "apps01ca,apps02", notified=sent
    )
    assert code == 1
    assert len(sent) == 1
    assert sent[0][0] == "APPS service DOWN"
    assert "[apps01ca]" in sent[0][1] and "[apps02]" in sent[0][1]


def test_main_sets_notified_output(monkeypatch, tmp_path):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    code, log = main(monkeypatch, tmp_path, FakeAPPS(states=[Data.ERROR]))
    assert code == 1
    assert re.search(r" apps01ca FAIL Submission .* failed verification:\n$", log)
    assert out.read_text() == "notified=true\n"


def test_main_waiting_note(monkeypatch, tmp_path):
    data = [
        {
            "id": "a",
            "name": name_at(0, now=datetime.now(timezone.utc)),
            "state": Data.PROCESSING,
        }
    ]
    code, log = main(monkeypatch, tmp_path, FakeAPPS(data))
    assert code == 0
    assert log.endswith(" apps01ca OK previous ping still processing\n")


def test_main_unexpected_error_marks_all_processors(monkeypatch, tmp_path):
    sent = []
    monkeypatch.setattr(ping, "notify", lambda t, m, **kw: sent.append((t, m)) or True)

    def bad(settings_file):
        raise ValueError("bad\ncredential")

    monkeypatch.setattr(ping, "APPS", bad)
    seed(tmp_path, (16, "ERROR"), processors=("a", "b"))
    data = tmp_path / "data"
    assert ping.main([str(FILE), "--data", str(data), "--processors", "a,b"]) == 1
    lines = read_records(data).splitlines()
    assert sum(line.endswith(" a ERROR ValueError: bad") for line in lines) == 1
    assert sum(line.endswith(" b ERROR ValueError: bad") for line in lines) == 1
    assert sent[0][0] == "APPS service DOWN"


def seed(tmp_path, *results, processors=(PROC,)):
    """Record (minutes ago, status) results for processors before a run."""
    now = datetime.now(timezone.utc)
    for minutes, status in results:
        for proc in processors:
            ping.write_record(
                tmp_path / "data", now - timedelta(minutes=minutes), proc, status
            )


def failing_apps():
    apps = FakeAPPS()
    apps.upload_error = RuntimeError("unreachable")
    return apps


def test_first_failure_is_a_tolerated_blip(monkeypatch, tmp_path):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    seed(tmp_path, (16, "OK"))
    sent = []
    code, log = main(monkeypatch, tmp_path, failing_apps(), notified=sent)
    assert code == 1
    assert sent == []
    assert re.search(r" apps01ca FAIL Upload of .* unreachable\n$", log)
    assert out.read_text() == "notified=true\n"


def test_failure_without_history_notifies(monkeypatch, tmp_path):
    monkeypatch.setattr(ping, "APPS", lambda settings_file: failing_apps())
    sent = []
    monkeypatch.setattr(ping, "notify", lambda t, m, **kw: sent.append(t) or True)
    assert ping.main([str(FILE)]) == 1
    assert sent == ["APPS service DOWN"]


def test_blip_recovery_is_not_notified(monkeypatch, tmp_path):
    seed(tmp_path, (32, "OK"), (16, "FAIL"))
    sent = []
    code, _ = main(
        monkeypatch, tmp_path, FakeAPPS(upload_state=Data.APPROVED), notified=sent
    )
    assert code == 0
    assert sent == []


def test_ongoing_failure_is_not_renotified_within_the_hour(monkeypatch, tmp_path):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    seed(tmp_path, (48, "OK"), (32, "FAIL"), (16, "FAIL"))
    sent = []
    code, log = main(monkeypatch, tmp_path, failing_apps(), notified=sent)
    assert code == 1
    assert sent == []
    assert len(log.splitlines()) == 4  # still recorded
    assert re.search(r" apps01ca FAIL Upload of .* unreachable\n$", log)
    assert out.read_text() == "notified=true\n"  # so the workflow stays quiet


def test_ongoing_failure_is_renotified_hourly(monkeypatch, tmp_path):
    seed(tmp_path, (80, "OK"), (64, "FAIL"), (48, "FAIL"), (32, "FAIL"), (16, "FAIL"))
    sent = []
    code, _ = main(monkeypatch, tmp_path, failing_apps(), notified=sent)
    assert code == 1
    assert sent[0][0] == "APPS service DOWN"
    assert "(failing since " in sent[0][1]


def test_failure_streak_spans_months(tmp_path):
    dec = datetime(2026, 12, 1, 0, 7, tzinfo=timezone.utc)
    ping.write_record(tmp_path, dec - timedelta(minutes=32), PROC, "OK")
    ping.write_record(tmp_path, dec - timedelta(minutes=16), PROC, "FAIL")
    ping.write_record(tmp_path, dec, PROC, "ERROR")
    streak = ping.failure_streak(tmp_path, PROC, dec + timedelta(minutes=16))
    assert streak.failures == 2
    assert streak.since == dec - timedelta(minutes=16)
    assert streak.last == dec
    assert ping.failure_streak(tmp_path, "other", dec).failures == 0


def test_recovery_is_notified(monkeypatch, tmp_path):
    seed(tmp_path, (32, "FAIL"), (16, "FAIL"))
    sent = []
    code, _ = main(
        monkeypatch, tmp_path, FakeAPPS(upload_state=Data.APPROVED), notified=sent
    )
    assert code == 0
    assert sent == [
        (
            "APPS ping recovered: apps01ca",
            "[apps01ca] passed again after 2 failed checks.",
        )
    ]


@pytest.mark.parametrize(
    "result, ms, expected",
    [
        ("ok", "123", ("ok", "123")),
        (" timeout ", "10000", ("timeout", "10000")),
        ("http_503", "", ("http_503", "")),
        ("", None, ("", "")),
        (None, None, ("", "")),
        ("ok; rm -rf", "12a", ("", "")),
        ("OK", "1234567", ("", "")),
    ],
)
def test_probe_parse(result, ms, expected):
    probe = ping.Probe.parse(result, ms)
    assert (probe.result, probe.ms) == expected


def test_github_network_classification():
    timeout = "ConnectTimeout: HTTPSConnectionPool(host='apps.jpl.nasa.gov')"
    assert ping.is_connection_failure("ERROR", timeout)
    assert ping.is_connection_failure("ERROR", "ConnectionError: refused")
    assert not ping.is_connection_failure("ERROR", "ValueError: bad")
    assert not ping.is_connection_failure("FAIL", timeout)
    assert ping.is_github_network("ERROR", timeout, "ok")
    assert not ping.is_github_network("ERROR", timeout, "timeout")
    assert not ping.is_github_network("ERROR", timeout, "")
    assert not ping.is_github_network("OK", "", "ok")


def test_main_records_cloudflare_probe(monkeypatch, tmp_path):
    monkeypatch.setenv("CF_PROBE", "ok")
    monkeypatch.setenv("CF_MS", "87")
    code, _ = main(monkeypatch, tmp_path, FakeAPPS(upload_state=Data.APPROVED))
    assert code == 0
    (path,) = (tmp_path / "data").glob("*/*/*.csv")
    with path.open(newline="") as f:
        (row,) = csv.DictReader(f)
    assert (row["cf_probe"], row["cf_ms"]) == ("ok", "87")


@pytest.mark.parametrize(
    "probe, note",
    [
        ("ok", "Cloudflare reached APPS at the same time"),
        ("timeout", "also unreachable from Cloudflare: timeout"),
    ],
)
def test_connection_failure_alert_notes_cloudflare(monkeypatch, tmp_path, probe, note):
    sent = []
    monkeypatch.setattr(ping, "notify", lambda t, m, **kw: sent.append((t, m)) or True)

    def unreachable(settings_file):
        raise requests.ConnectTimeout("connect timed out")

    monkeypatch.setattr(ping, "APPS", unreachable)
    seed(tmp_path, (16, "ERROR"))
    data = tmp_path / "data"
    assert ping.main([str(FILE), "--data", str(data), "--cf-probe", probe]) == 1
    assert note in sent[0][1]


def test_other_failures_alert_without_cloudflare_note(monkeypatch, tmp_path):
    sent = []
    seed(tmp_path, (16, "FAIL"))
    monkeypatch.setenv("CF_PROBE", "ok")
    code, _ = main(monkeypatch, tmp_path, failing_apps(), notified=sent)
    assert code == 1
    assert "Cloudflare" not in sent[0][1]
