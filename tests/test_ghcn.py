import csv
import datetime as dt
import gzip
import io
import json
from pathlib import Path

import pytest

import ghcn

DATA = Path(__file__).parent / "data"
SAMPLE = DATA / "USW00093134_sample.dly"


def sample_lines():
    return SAMPLE.read_text().splitlines()


def blank_line(station="USW00093134", year=2001, month=4, element="TMAX"):
    return f"{station}{year:04d}{month:02d}{element}" + "-9999   " * 31


def set_day(line, day, value, flags="   "):
    i = 21 + (day - 1) * 8
    return line[:i] + f"{value:>5}" + flags + line[i + 8 :]


# --- parsing ------------------------------------------------------------------


def test_every_non_missing_value_becomes_one_observation():
    # The v1 tool silently dropped days that lacked its first-parsed element.
    lines = sample_lines()
    expected = sum(line[21 + 8 * d : 26 + 8 * d] != "-9999" for line in lines for d in range(31))
    assert len(list(ghcn.parse_dly(lines))) == expected == 148


def test_lossless_round_trip_to_raw_fields():
    lines = sample_lines()
    rebuilt = {}
    for o in ghcn.parse_dly(lines):
        divisor, _ = ghcn.unit_of(o.element)
        raw = round(o.value * divisor)
        flags = f"{o.mflag or ' '}{o.qflag or ' '}{o.sflag or ' '}"
        key = f"{o.station}{o.date.year:04d}{o.date.month:02d}{o.element}"
        rebuilt[key] = set_day(rebuilt.get(key, key + "-9999   " * 31), o.date.day, raw, flags)
    for line in lines:
        assert rebuilt[line[:21]] == line


def test_day_kept_when_only_precip_reported():
    obs = [o for o in ghcn.parse_dly(sample_lines()) if o.date == dt.date(1907, 5, 7)]
    assert obs == [ghcn.Obs("USW00093134", dt.date(1907, 5, 7), "PRCP", 1.3, "mm", "", "", "6")]


def test_scaling_flags_and_leap_day():
    obs = {(o.date, o.element): o for o in ghcn.parse_dly(sample_lines())}
    tmax = obs[dt.date(1906, 4, 1), "TMAX"]
    assert (tmax.value, tmax.unit) == (16.1, "degC")
    assert obs[dt.date(1906, 7, 3), "TMAX"].qflag == "I"
    assert obs[dt.date(1907, 10, 5), "PRCP"].mflag == "T"  # trace, value 0
    assert (dt.date(1908, 2, 29), "PRCP") in obs
    assert obs[dt.date(2024, 2, 1), "WT01"].unit == "occurred"


@pytest.mark.parametrize(
    "element,expected",
    [("TMAX", (10, "degC")), ("SNOW", (1, "mm")), ("AWND", (10, "mps")), ("SN32", (10, "degC")), ("ZZZZ", (1, "raw"))],
)
def test_unit_of(element, expected):
    assert ghcn.unit_of(element) == expected


@pytest.mark.parametrize(
    "line,message",
    [
        (blank_line()[:-1], "expected 269 characters"),
        (blank_line(station="usw0009313x"), "bad station id"),
        (blank_line(month=13), "bad year/month"),
        (blank_line(element="tm-x"), "bad element"),
        (set_day(blank_line(), 2, "abc"), "not an integer"),
        (set_day(blank_line(month=4), 31, 100), "nonexistent date 2001-04-31"),
        (set_day(blank_line(year=2001, month=2), 29, 100), "nonexistent date 2001-02-29"),
    ],
)
def test_malformed_lines_raise(line, message):
    with pytest.raises(ValueError, match=message):
        list(ghcn.parse_dly([line]))


def test_station_mismatch_and_duplicates_raise():
    with pytest.raises(ValueError, match="does not match"):
        list(ghcn.parse_dly([blank_line()], station="USC00000001"))
    with pytest.raises(ValueError, match="duplicate"):
        list(ghcn.parse_dly([blank_line(), blank_line()]))


def test_unknown_flag_warns():
    with pytest.warns(UserWarning, match="unknown QFLAG"):
        list(ghcn.parse_dly([set_day(blank_line(), 1, 100, " ?0")]))


def test_tolerates_crlf_and_blank_lines():
    lines = [line + "\r\n" for line in sample_lines()] + ["\n"]
    assert len(list(ghcn.parse_dly(lines))) == 148


# --- selection and output -------------------------------------------------------


def test_select_filters_and_sorts():
    obs = ghcn.select(
        ghcn.parse_dly(sample_lines()),
        elements={"TMAX", "PRCP"},
        start=dt.date(1906, 7, 1),
        end=dt.date(1907, 12, 31),
        drop_flagged=True,
    )
    assert {o.element for o in obs} == {"TMAX", "PRCP"}
    assert all(not o.qflag and dt.date(1906, 7, 1) <= o.date <= dt.date(1907, 12, 31) for o in obs)
    assert obs == sorted(obs, key=lambda o: (o.date, o.element))


def test_long_csv_matches_golden():
    buf = io.StringIO()
    ghcn.write_csv(ghcn.select(ghcn.parse_dly(sample_lines())), buf)
    assert buf.getvalue() == (DATA / "USW00093134_sample_long.csv").read_text()


def test_wide_csv_matches_golden():
    buf = io.StringIO()
    ghcn.write_csv(ghcn.select(ghcn.parse_dly(sample_lines())), buf, wide=True)
    assert buf.getvalue() == (DATA / "USW00093134_sample_wide.csv").read_text()


def test_wide_has_one_row_per_date_and_keeps_every_value():
    obs = ghcn.select(ghcn.parse_dly(sample_lines()))
    header, rows = ghcn.to_wide(obs)
    assert len(rows) == len({o.date for o in obs})
    value_cols = [c for c in header if c.count("_") == 1 and not c.endswith("flag") and c not in ("station", "date")]
    assert sum(c in r for r in rows for c in value_cols) == len(obs)
    assert header[2:6] == ["PRCP_mm", "PRCP_mflag", "PRCP_qflag", "PRCP_sflag"]  # core elements first


@pytest.mark.parametrize("wide", [False, True])
def test_parquet_round_trip(tmp_path, wide):
    pq = pytest.importorskip("pyarrow.parquet")
    obs = ghcn.select(ghcn.parse_dly(sample_lines()))
    ghcn.write_parquet(obs, tmp_path / "x.parquet", wide=wide)
    table = pq.read_table(tmp_path / "x.parquet")
    if wide:
        assert table.num_rows == len({o.date for o in obs})
    else:
        assert [ghcn.Obs(**r) for r in table.to_pylist()] == obs


def test_ghcnd_version():
    text = "The current version of GHCN Daily is 3.35-upd-2026121618 (i.e, an update ..."
    assert ghcn._ghcnd_version(text) == "3.35-upd-2026121618"
    assert ghcn._ghcnd_version("garbage") == "unknown"


# --- stations ---------------------------------------------------------------------


STATIONS = """\
USW00093134  34.0236 -118.2911   54.6 CA LOS ANGELES DOWNTOWN/USC
USW00023183  33.4278 -112.0036  339.2 AZ PHOENIX AP                     GSN     72278
ASN00000001 -12.0000  130.0000 -999.9    SOMEWHERE                          HCN
"""


def test_parse_stations():
    s = list(ghcn.parse_stations(STATIONS.splitlines()))
    assert s[0] == ghcn.Station("USW00093134", 34.0236, -118.2911, 54.6, "CA", "LOS ANGELES DOWNTOWN/USC", "", "", "")
    assert (s[1].gsn, s[1].wmo_id) == ("GSN", "72278")
    assert (s[2].elevation_m, s[2].state, s[2].hcn_crn) == (None, "", "HCN")


def test_search_stations():
    s = list(ghcn.parse_stations(STATIONS.splitlines()))
    assert [x.id for x in ghcn.search_stations(s, "phoenix")] == ["USW00023183"]
    assert [x.id for x in ghcn.search_stations(s, "usw00093134")] == ["USW00093134"]
    assert ghcn.search_stations(s, "phoenix", state="CA") == []


# --- CLI ------------------------------------------------------------------------


def test_cli_local_file_to_csv_writes_sidecar(tmp_path):
    out = tmp_path / "out.csv"
    assert ghcn.main(["get", str(SAMPLE), "-o", str(out), "--elements", "tmax,tmin"]) == 0
    rows = list(csv.DictReader(io.StringIO(out.read_text())))
    assert {r["element"] for r in rows} == {"TMAX", "TMIN"}
    meta = json.loads(Path(f"{out}.json").read_text())
    assert meta["rows_observations"] == len(rows)
    assert meta["units"] == {"TMAX": "degC", "TMIN": "degC"}


def test_cli_stdout(capsys):
    assert ghcn.main(["get", str(SAMPLE), "--wide", "--start", "1907-05-07", "--end", "1907-05-07"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("station,date,PRCP_mm") and out[1].startswith("USW00093134,1907-05-07,1.3")


@pytest.mark.parametrize(
    "argv,message",
    [
        (["get", "not-a-station"], "neither a file nor"),
        (["get", str(SAMPLE), "-o", "x.txt"], "must end in .csv or .parquet"),
        (["get", str(SAMPLE), "--elements", "NOPE"], "no observations"),
    ],
)
def test_cli_errors(argv, message, capsys):
    assert ghcn.main(argv) == 1
    assert message in capsys.readouterr().err


def test_cli_bad_date_exits():
    with pytest.raises(SystemExit):
        ghcn.main(["get", str(SAMPLE), "--start", "1907/05/07"])


# --- live check against NOAA's own CSV (differential test) ---------------------------


@pytest.mark.network
def test_matches_noaa_by_station_csv():
    station = "USW00093134"
    dly = ghcn.fetch(f"{ghcn.BASE_URL}/all/{station}.dly").decode("ascii").splitlines()
    ours = {
        (o.date.strftime("%Y%m%d"), o.element): (
            round(o.value * ghcn.unit_of(o.element)[0]),
            o.mflag + o.qflag + o.sflag,
        )
        for o in ghcn.parse_dly(dly, station)
    }
    raw = gzip.decompress(ghcn.fetch(f"{ghcn.BASE_URL}/by_station/{station}.csv.gz")).decode("ascii")
    theirs = {(r[1], r[2]): (int(r[3]), r[4] + r[5] + r[6]) for r in csv.reader(io.StringIO(raw))}
    # by_station is regenerated on a different schedule; compare the dates both cover.
    cutoff = min(max(d for d, _ in ours), max(d for d, _ in theirs))
    ours = {k: v for k, v in ours.items() if k[0] <= cutoff}
    theirs = {k: v for k, v in theirs.items() if k[0] <= cutoff}
    assert ours == theirs
