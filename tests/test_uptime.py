from datetime import datetime, timedelta, timezone
from xml.etree import ElementTree

import pytest

from apps_ping import uptime
from apps_ping.uptime import Cell, Check

TODAY = datetime(2026, 11, 22, tzinfo=timezone.utc)


def at(day, hour=0):
    return day + timedelta(hours=hour)


def test_cell_colors():
    assert Cell("x").color == "none"
    assert Cell("x", up=24, total=24).color == "green"
    assert Cell("x", up=23, total=24).color == "green"  # a single blip
    assert Cell("x", up=22, total=24).color == "yellow"
    assert Cell("x", up=1, total=24).color == "yellow"
    assert Cell("x", up=0, total=24).color == "red"
    assert Cell("x", up=1, total=1).color == "green"
    assert Cell("x", up=0, total=1).color == "red"  # a single check that failed
    assert Cell("x", up=1, total=2).color == "green"


HEADER = "checked_at,processor,status,detail\n"


LOAD_HEADER = "checked_at,processor,status,load,compute_load,storage_load,detail\n"


def write_csv(data, processor, year, month, *rows, header=HEADER):
    path = data / processor / year / f"{month}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(header + "".join(f"{row}\n" for row in rows))


def test_load_checks_skips_junk_and_old_months(tmp_path):
    write_csv(
        tmp_path,
        "apps01ca",
        "2026",
        "11",
        "garbage line here",
        "2026-11-22T05:17:00Z,apps01ca,OK,previous ping still processing",
        "2026-11-22T06:17:00Z,apps01ca,FAIL,Upload failed",
    )
    write_csv(tmp_path, "apps02", "2026", "10", "2026-10-31T23:00:00Z,apps02,OK,")
    write_csv(tmp_path, "apps02", "2025", "12", "2025-12-01T00:00:00Z,apps02,OK,")
    checks = uptime.load_checks(tmp_path, since=datetime(2026, 1, 15))
    assert [(c.time.month, c.processor, c.up) for c in checks] == [
        (10, "apps02", True),
        (11, "apps01ca", True),
        (11, "apps01ca", False),
    ]
    assert len(uptime.load_checks(tmp_path)) == 4
    assert uptime.load_checks(tmp_path / "missing") == []


def test_service_is_up_if_any_processor_is_up():
    t1, t2, t3 = at(TODAY, 1), at(TODAY, 2), at(TODAY, 3)
    checks = [
        Check(t1, "a", False),
        Check(t1, "b", True),
        Check(t2, "a", False),
        Check(t2, "b", False),
        Check(t3, "a", True),
        Check(t3, "gone", False),  # not configured any more
    ]
    service = uptime.service_checks(checks, ["a", "b"])
    assert [c.up for c in service] == [True, False, True]


NOW = datetime(2026, 11, 22, 5, 30, tzinfo=timezone.utc)


def test_build_rows_buckets():
    checks = [
        Check(NOW - timedelta(minutes=10), "a", True),  # 05:20, the current tick
        Check(NOW - timedelta(minutes=5), "a", False),  # 05:25, the current tick
        Check(NOW - timedelta(minutes=11), "a", True),  # 05:19, the tick before
        Check(NOW - timedelta(hours=23, minutes=50), "a", True),  # oldest 16m tick
        Check(NOW - timedelta(hours=24), "a", False),  # too old for 24 hours
        Check(NOW - timedelta(days=89), "a", False),  # oldest day tick
        Check(NOW - timedelta(days=90), "a", True),  # only in the year row
        Check(NOW - timedelta(days=359), "a", True),  # oldest 4 day tick
        Check(NOW - timedelta(days=361), "a", True),  # out of every window
    ]
    rows = uptime.build_rows(checks, NOW)
    day, days90, year = (rows[row] for row in uptime.ROWS)
    assert len(day) == len(days90) == len(year) == 90

    assert day[-1].label == "2026-11-22 05:20-05:36 UTC"
    assert (day[-1].up, day[-1].total) == (1, 2)
    assert day[-1].color == "green"  # one blip is tolerated
    assert day[-2].label == "2026-11-22 05:04-05:20 UTC"
    assert day[-2].color == "green"
    assert day[0].label == "2026-11-21 05:36-05:52 UTC"
    assert day[0].color == "green"
    assert sum(c.total for c in day) == 4

    assert days90[-1].label == "2026-11-22 UTC"
    assert days90[0].label == "2026-08-25 UTC"
    assert days90[0].color == "red"
    assert sum(c.total for c in days90) == 6

    assert year[-1].label == "2026-11-19 to 2026-11-22 UTC"
    assert year[0].label == "2025-11-28 to 2025-12-01 UTC"
    assert year[0].color == "green"
    assert sum(c.total for c in year) == 8


def test_current_status():
    t1, t2 = at(TODAY, 1), at(TODAY, 2)
    checks = [
        Check(t1, "a", False),
        Check(t1, "b", False),
        Check(t2, "a", True),
        Check(t2, "b", False),
    ]
    assert uptime.current_status(checks, ["a", "b"]) == uptime.DEGRADED
    assert uptime.current_status(checks, ["a"]) == uptime.OPERATIONAL
    assert uptime.current_status(checks, ["b"]) == uptime.OUTAGE
    assert uptime.current_status(checks, ["c"]) == uptime.NO_DATA
    assert uptime.current_status(checks[:2], ["a", "b"]) == uptime.OUTAGE


def test_render_writes_valid_svgs(tmp_path):
    data = tmp_path / "data"
    write_csv(data, "apps01ca", "2026", "11", "2026-11-22T05:17:00Z,apps01ca,OK,")
    write_csv(data, "apps02", "2026", "11", "2026-11-22T05:17:00Z,apps02,FAIL,boom")
    written = uptime.render(data, tmp_path / "out", ["apps01ca", "apps02"], NOW)
    assert [p.name for p in written] == ["service.svg", "apps01ca.svg", "apps02.svg"]
    for path in written:
        root = ElementTree.fromstring(path.read_text())
        rects = list(root.iter("{http://www.w3.org/2000/svg}rect"))
        ticks = [
            e for e in rects if e.find("{http://www.w3.org/2000/svg}title") is not None
        ]
        assert len(ticks) == 3 * 90
        assert len(rects) == 3 * 90 + len(uptime.LEGEND)  # no load data
    service = written[0].read_text()
    assert ">Degraded</text>" in service
    assert service.count("% uptime") == 3
    assert ">Outage</text>" in written[2].read_text()
    assert uptime.COLORS["green"] in written[0].read_text()
    assert uptime.COLORS["red"] in written[2].read_text()


def test_load_is_read_and_bucketed(tmp_path):
    write_csv(
        tmp_path,
        "a",
        "2026",
        "11",
        "2026-11-22T05:07:00Z,a,OK,0.2000,0.1,0.3,",
        "2026-11-22T05:23:00Z,a,FAIL,0.6000,0.5,0.7,",
        "2026-11-22T04:51:00Z,a,OK,,,,",
        header=LOAD_HEADER,
    )
    write_csv(
        tmp_path,
        "b",
        "2026",
        "11",
        "2026-11-22T05:07:00Z,b,OK,0.4000,,,",
        header=LOAD_HEADER,
    )
    checks = uptime.load_checks(tmp_path)
    assert [c.load for c in checks] == [None, 0.2, 0.4, 0.6]

    service = uptime.service_checks(checks, ["a", "b"])
    assert [round(c.load, 3) if c.load else c.load for c in service] == [None, 0.3, 0.6]
    assert uptime.current_load(checks, ["a", "b"]) == 0.6
    assert uptime.current_load(checks, ["b"]) == 0.4
    assert uptime.current_load(checks, ["c"]) is None

    day = uptime.build_rows(checks, NOW)[uptime.ROWS[1]][-1]  # 2026-11-22
    assert day.load == pytest.approx(0.4)  # mean of 0.2, 0.4, 0.6
    assert day.load_peak == 0.6
    assert uptime.window_load([day]) == "40 % mean load"
    assert uptime.window_load([uptime.Cell("x")]) == ""


def test_render_shows_load_and_legend(tmp_path):
    data = tmp_path / "data"
    write_csv(
        data,
        "a",
        "2026",
        "11",
        "2026-11-22T05:17:00Z,a,OK,0.1873,0.2,0.17,",
        header=LOAD_HEADER,
    )
    service = uptime.render(data, tmp_path / "out", ["a"], NOW)[0].read_text()
    ElementTree.fromstring(service)
    assert ">load 19%</text>" in service
    assert "100.00 % uptime · 19 % mean load" in service
    for _, _, label in uptime.LEGEND:
        assert f">{label}</text>" in service
    assert service.count(uptime.LOAD_COLOR) >= 3 * 2  # mean and peak, each bar


CF_HEADER = (
    "checked_at,processor,status,load,compute_load,storage_load,detail,cf_probe,cf_ms\n"
)
TIMEOUT = "ConnectTimeout: HTTPSConnectionPool(host='apps.jpl.nasa.gov')"


def github_network_data(tmp_path):
    data = tmp_path / "data"
    write_csv(
        data,
        "a",
        "2026",
        "11",
        "2026-11-22T05:01:00Z,a,OK,,,,,ok,80",
        f'2026-11-22T05:17:00Z,a,ERROR,,,,"{TIMEOUT}",ok,95',
        f'2026-11-22T05:33:00Z,a,ERROR,,,,"{TIMEOUT}",timeout,10000',
        f'2026-11-22T05:49:00Z,a,ERROR,,,,"{TIMEOUT}",ok,90',
        header=CF_HEADER,
    )
    return data


def test_github_network_checks_are_read(tmp_path):
    checks = uptime.load_checks(github_network_data(tmp_path))
    assert [c.github_network for c in checks] == [False, True, False, True]


def test_github_network_counted_when_not_excused(monkeypatch, tmp_path):
    monkeypatch.setattr(uptime, "EXCUSE_GITHUB_NETWORK", False)
    checks = uptime.load_checks(github_network_data(tmp_path))
    cell = Cell("x")
    for check in checks:
        cell.add(check)
    assert (cell.up, cell.total) == (1, 4)
    assert cell.color == "yellow"


def test_github_network_excused(tmp_path):
    assert uptime.EXCUSE_GITHUB_NETWORK
    checks = uptime.load_checks(github_network_data(tmp_path))
    cell = Cell("x")
    for check in checks:
        cell.add(check)
    assert (cell.up, cell.total) == (1, 2)
    assert cell.color == "green"  # one real failure is a blip
    # the latest check is excused, so the one before it is the status
    assert uptime.current_status(checks, ["a"]) == uptime.OUTAGE
    service = uptime.service_checks(checks, ["a"])
    assert [c.up for c in service] == [True, False]


def test_service_drops_only_excused_processors():
    t = datetime(2026, 11, 22, 5, 17, tzinfo=timezone.utc)
    service = uptime.service_checks(
        [Check(t, "a", False, github_network=True), Check(t, "b", False)], ["a", "b"]
    )
    assert [c.up for c in service] == [False]
    service = uptime.service_checks(
        [Check(t, "a", False, github_network=True)], ["a", "b"]
    )
    assert service == []


def test_render_shows_excused_checks_as_no_checks(tmp_path):
    data = tmp_path / "data"
    write_csv(
        data,
        "a",
        "2026",
        "11",
        "2026-11-22T05:01:00Z,a,OK,,,,,ok,80",
        f'2026-11-22T05:17:00Z,a,ERROR,,,,"{TIMEOUT}",ok,95',
        header=CF_HEADER,
    )
    now = datetime(2026, 11, 22, 5, 30, tzinfo=timezone.utc)
    svg = uptime.render(data, tmp_path / "out", ["a"], now)[1].read_text()
    root = ElementTree.fromstring(svg)
    ticks = [
        e
        for e in root.iter("{http://www.w3.org/2000/svg}rect")
        if e.find("{http://www.w3.org/2000/svg}title") is not None
    ]
    titles = [e.findtext("{http://www.w3.org/2000/svg}title") for e in ticks]
    # the 24 hour bar: the excused check's tick is empty, the one before is up
    assert "2026-11-22 05:04-05:20 UTC: no data" in titles
    assert "2026-11-22 04:48-05:04 UTC: 100.0% up (1/1)" in titles
    assert {e.get("fill") for e in ticks} == {
        uptime.COLORS["green"],
        uptime.COLORS["none"],
    }
    assert "100.00 % uptime" in svg
    assert ">Operational</text>" in svg
    assert "GitHub" not in svg and "Cloudflare" not in svg
