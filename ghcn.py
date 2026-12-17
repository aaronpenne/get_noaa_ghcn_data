"""Convert NOAA GHCN-Daily station files (.dly) into tidy CSV, JSON Lines or Parquet.

Format reference: https://www.ncei.noaa.gov/pub/data/ghcn/daily/readme.txt
"""

from __future__ import annotations

import argparse
import calendar
import csv
import datetime as dt
import gzip
import io
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
import warnings
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import NamedTuple

__version__ = "2.1.0"

BASE_URL = "https://www.ncei.noaa.gov/pub/data/ghcn/daily"
MISSING = -9999
LINE_LENGTH = 269
STATION_ID = re.compile(r"[A-Za-z0-9_-]{11}")  # case-sensitive: e.g. BR00C3-0020, US10adam001
ELEMENT = re.compile(r"[A-Z0-9]{4}")
CORE_ELEMENTS = ("PRCP", "SNOW", "SNWD", "TMAX", "TMIN")

# Allowed flag codes, from readme.txt section III. " " means no flag.
MFLAGS = set(" ABCDEFGHIKLOPTW")
QFLAGS = set(" DGIKLMNORSTWXZ")
SFLAGS = set(" 01267AaBbCDdEFfGHIKMmNQRrSsTUuWXZz")

# element -> (divisor, unit). Raw values are integers; value = raw / divisor.
_UNITS: dict[str, tuple[int, str]] = {}
for _names, _div, _unit in [
    ("TMAX TMIN TAVG TAXN TOBS ADPT AWBT MDTN MDTX MNPN MXPN", 10, "degC"),
    ("PRCP EVAP MDEV MDPR THIC WESD WESF", 10, "mm"),
    # MDSF is undocumented; its values are whole inches in mm (e.g. 406 = 16 in), same as SNOW.
    ("SNOW SNWD MDSF", 1, "mm"),
    ("AWND WSF1 WSF2 WSF5 WSFG WSFI WSFM", 10, "mps"),  # metres per second; no '/' so it is safe in column names
    ("ASLP ASTP", 10, "hPa"),
    ("ACMC ACMH ACSC ACSH PSUN RHAV RHMN RHMX", 1, "percent"),
    ("AWDR WDF1 WDF2 WDF5 WDFG WDFI WDFM", 1, "degrees"),
    ("DAEV DAPR DASF DATN DATX DAWM DWPR", 1, "days"),
    ("FMTM PGTM", 1, "HHMM"),
    ("FRGB FRGT FRTH GAHT", 1, "cm"),
    ("MDWM WDMV", 1, "km"),
    ("TSUN", 1, "minutes"),
]:
    for _name in _names.split():
        _UNITS[_name] = (_div, _unit)


def unit_of(element: str) -> tuple[int, str]:
    """Return (divisor, unit) for an element code."""
    if element in _UNITS:
        return _UNITS[element]
    if re.fullmatch(r"S[NX]\d\d", element):  # soil temperature, cover/depth codes
        return 10, "degC"
    if re.fullmatch(r"W[TV]\d\d", element):  # weather type: 1 = occurred
        return 1, "occurred"
    # Element not in the readme: pass through unscaled rather than guess.
    return 1, "raw"


# --units imperial: unit -> (new unit, convert, decimals). Rounded to the source precision.
IMPERIAL = {
    "degC": ("degF", lambda v: v * 9 / 5 + 32, 2),
    "mm": ("in", lambda v: v / 25.4, 3),
    "cm": ("in", lambda v: v / 2.54, 2),
    "mps": ("mph", lambda v: v * 3600 / 1609.344, 2),
    "km": ("mi", lambda v: v / 1.609344, 2),
}

# Multi-day totals: the daily element silently misses whatever these cover.
MULTIDAY = {"PRCP": "MDPR", "SNOW": "MDSF", "EVAP": "MDEV", "TMAX": "MDTX", "TMIN": "MDTN"}


class Obs(NamedTuple):
    """One observation: a station's value for one element on one day."""

    station: str
    date: dt.date
    element: str
    value: float
    unit: str
    mflag: str
    qflag: str
    sflag: str
    obs_time: str = ""  # HHMM local time, only filled with --obs-time


FIELDS = Obs._fields


def parse_dly(lines: Iterable[str], station: str | None = None) -> Iterator[Obs]:
    """Parse .dly lines into observations, validating structure as it goes.

    Raises ValueError on any malformed line. Unknown flag codes only warn,
    since NOAA occasionally adds new source codes.
    """
    seen: set[tuple[str, int, int, str]] = set()
    for n, raw in enumerate(lines, 1):
        line = raw.rstrip("\r\n")
        if not line:
            continue
        where = f"line {n}"
        if len(line) != LINE_LENGTH:
            raise ValueError(f"{where}: expected {LINE_LENGTH} characters, got {len(line)}")
        sid, year_s, month_s, element = line[0:11], line[11:15], line[15:17], line[17:21]
        if station is None:
            if not STATION_ID.fullmatch(sid):
                raise ValueError(f"{where}: bad station id {sid!r}")
            station = sid
        elif sid != station:
            raise ValueError(f"{where}: station {sid!r} does not match {station!r}")
        if not (year_s.isdigit() and month_s.isdigit() and 1 <= int(month_s) <= 12):
            raise ValueError(f"{where}: bad year/month {year_s!r}/{month_s!r}")
        if not ELEMENT.fullmatch(element):
            raise ValueError(f"{where}: bad element {element!r}")
        year, month = int(year_s), int(month_s)
        key = (sid, year, month, element)
        if key in seen:
            raise ValueError(f"{where}: duplicate record for {year}-{month:02d} {element}")
        seen.add(key)

        divisor, unit = unit_of(element)
        days_in_month = calendar.monthrange(year, month)[1]
        for day in range(1, 32):
            i = 21 + (day - 1) * 8
            try:
                raw_value = int(line[i : i + 5])
            except ValueError:
                raise ValueError(f"{where}: day {day} value {line[i : i + 5]!r} is not an integer") from None
            if raw_value == MISSING:
                continue
            if day > days_in_month:
                raise ValueError(f"{where}: value on nonexistent date {year}-{month:02d}-{day:02d}")
            m, q, s = line[i + 5], line[i + 6], line[i + 7]
            for flag, allowed, kind in ((m, MFLAGS, "MFLAG"), (q, QFLAGS, "QFLAG"), (s, SFLAGS, "SFLAG")):
                if flag not in allowed:
                    warnings.warn(f"{where}: unknown {kind} {flag!r}", stacklevel=2)
            yield Obs(
                station,
                dt.date(year, month, day),
                element,
                raw_value / divisor,
                unit,
                m.strip(),
                q.strip(),
                s.strip(),
            )


def select(
    obs: Iterable[Obs],
    elements: set[str] | None = None,
    start: dt.date | None = None,
    end: dt.date | None = None,
    drop_flagged: bool = False,
) -> list[Obs]:
    """Filter observations; returns them sorted by (date, element)."""
    out = [
        o
        for o in obs
        if (elements is None or o.element in elements)
        and (start is None or o.date >= start)
        and (end is None or o.date <= end)
        and not (drop_flagged and o.qflag)
    ]
    out.sort(key=lambda o: (o.date, o.element))
    return out


def parse_obs_times(lines: Iterable[str]) -> dict[tuple[dt.date, str], str]:
    """Map (date, element) -> HHMM from a by_station CSV (readme-by_station.txt)."""
    out = {}
    for row in csv.reader(lines):
        if len(row) != 8:
            raise ValueError(f"by_station row has {len(row)} fields, expected 8: {row}")
        if row[7]:
            out[dt.date(int(row[1][:4]), int(row[1][4:6]), int(row[1][6:])), row[2]] = row[7]
    return out


def add_obs_times(obs: list[Obs], times: dict[tuple[dt.date, str], str]) -> list[Obs]:
    return [o._replace(obs_time=times.get((o.date, o.element), "")) for o in obs]


def to_imperial(obs: list[Obs]) -> list[Obs]:
    out = []
    for o in obs:
        if o.unit in IMPERIAL:
            unit, convert, decimals = IMPERIAL[o.unit]
            o = o._replace(value=round(convert(o.value), decimals), unit=unit)
        out.append(o)
    return out


def multiday_warnings(obs: list[Obs]) -> list[str]:
    """Explain when a daily element has gaps that a multi-day total fills."""
    counts: dict[str, int] = {}
    for o in obs:
        counts[o.element] = counts.get(o.element, 0) + 1
    return [
        f"{counts[md]} {md} values hold multi-day {daily} totals not included in {daily}; sum both for totals"
        for daily, md in MULTIDAY.items()
        if daily in counts and md in counts
    ]


def _element_order(obs: list[Obs]) -> list[str]:
    present = {o.element for o in obs}
    return [e for e in CORE_ELEMENTS if e in present] + sorted(present - set(CORE_ELEMENTS))


def to_wide(obs: list[Obs]) -> tuple[list[str], list[dict]]:
    """Pivot to one row per date. Columns: <EL>_<unit>, <EL>_mflag, <EL>_qflag, <EL>_sflag."""
    units = {o.element: o.unit for o in obs}
    timed = {o.element for o in obs if o.obs_time}
    header = ["station", "date"]
    for e in _element_order(obs):
        header += [f"{e}_{units[e]}", f"{e}_mflag", f"{e}_qflag", f"{e}_sflag"]
        header += [f"{e}_obs_time"] if e in timed else []
    rows: dict[dt.date, dict] = {}
    for o in obs:
        row = rows.setdefault(o.date, {"station": o.station, "date": o.date})
        row[f"{o.element}_{o.unit}"] = o.value
        row[f"{o.element}_mflag"] = o.mflag
        row[f"{o.element}_qflag"] = o.qflag
        row[f"{o.element}_sflag"] = o.sflag
        if o.element in timed:
            row[f"{o.element}_obs_time"] = o.obs_time
    return header, [rows[d] for d in sorted(rows)]


def _fmt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:g}"  # raw values have at most 5 digits, so %g is exact
    if isinstance(v, dt.date):
        return v.isoformat()
    return str(v)


def _fields(obs: list[Obs]) -> tuple[str, ...]:
    return FIELDS if any(o.obs_time for o in obs) else FIELDS[:-1]


def write_csv(obs: list[Obs], out, wide: bool = False) -> None:
    w = csv.writer(out, lineterminator="\n")
    if wide:
        header, rows = to_wide(obs)
        w.writerow(header)
        w.writerows([_fmt(r.get(c)) for c in header] for r in rows)
    else:
        fields = _fields(obs)
        w.writerow(fields)
        w.writerows([_fmt(v) for v in o[: len(fields)]] for o in obs)


def write_jsonl(obs: list[Obs], out, wide: bool = False) -> None:
    """One JSON object per line; empty values are omitted."""
    if wide:
        header, rows = to_wide(obs)
        records = ({c: r[c] for c in header if r.get(c) not in (None, "")} for r in rows)
    else:
        fields = _fields(obs)
        records = ({f: v for f, v in zip(fields, o) if v != ""} for o in obs)
    for rec in records:
        out.write(json.dumps(rec, default=str) + "\n")


def write_parquet(obs: list[Obs], path: Path, wide: bool = False) -> None:
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError:
        raise SystemExit("error: Parquet output needs pyarrow: pip install 'get-noaa-ghcn-data[parquet]'") from None
    if wide:
        header, rows = to_wide(obs)
        table = pa.table({c: [r.get(c) for r in rows] for c in header})
    else:
        table = pa.table({f: [o[i] for o in obs] for i, f in enumerate(_fields(obs))})
    pq.write_table(table, path)


WRITERS = {".csv": write_csv, ".jsonl": write_jsonl}


# --- network -----------------------------------------------------------------


def fetch(url: str, attempts: int = 3) -> bytes:
    """GET a URL with retries on transient errors. 404 raises LookupError."""
    req = urllib.request.Request(url, headers={"User-Agent": f"get-noaa-ghcn-data/{__version__}"})
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise LookupError(f"not found: {url}") from None
            if e.code < 500 or attempt == attempts:
                raise
        except urllib.error.URLError:
            if attempt == attempts:
                raise
        time.sleep(2**attempt)
    raise AssertionError("unreachable")


def _ghcnd_version(text: str) -> str:
    """Pull e.g. '3.35-upd-2026121618' out of ghcnd-version.txt."""
    m = re.search(r"version of GHCN Daily is (\S+)", text)
    return m.group(1) if m else "unknown"


def cache_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "ghcn"


class Station(NamedTuple):
    id: str
    lat: float
    lon: float
    elevation_m: float | None
    state: str
    name: str
    gsn: str
    hcn_crn: str
    wmo_id: str


def parse_stations(lines: Iterable[str]) -> Iterator[Station]:
    """Parse ghcnd-stations.txt (readme.txt section IV)."""
    for line in lines:
        line = line.rstrip("\r\n").ljust(85)
        if not line.strip():
            continue
        elev = float(line[31:37])
        yield Station(
            line[0:11],
            float(line[12:20]),
            float(line[21:30]),
            None if elev == -999.9 else elev,
            line[38:40].strip(),
            line[41:71].strip(),
            line[72:75].strip(),
            line[76:79].strip(),
            line[80:85].strip(),
        )


def cached(name: str, max_age_days: int = 7) -> Path:
    """Download a GHCN metadata file into the cache unless a fresh copy exists."""
    path = cache_dir() / name
    if not path.exists() or time.time() - path.stat().st_mtime > max_age_days * 86400:
        path.parent.mkdir(parents=True, exist_ok=True)
        print(f"downloading {name} (cached in {path.parent})", file=sys.stderr)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(fetch(f"{BASE_URL}/{name}"))
        tmp.replace(path)  # atomic: an interrupted download never leaves a half file
    return path


def load_stations() -> list[Station]:
    with cached("ghcnd-stations.txt").open(encoding="utf-8") as f:
        return list(parse_stations(f))


def parse_inventory(lines: Iterable[str]) -> dict[str, dict[str, tuple[int, int]]]:
    """Parse ghcnd-inventory.txt into {station: {element: (first_year, last_year)}}."""
    inv: dict[str, dict[str, tuple[int, int]]] = {}
    for line in lines:
        if line.strip():
            inv.setdefault(line[0:11], {})[line[31:35]] = (int(line[36:40]), int(line[41:45]))
    return inv


def load_inventory() -> dict[str, dict[str, tuple[int, int]]]:
    with cached("ghcnd-inventory.txt").open(encoding="utf-8") as f:
        return parse_inventory(f)


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle (haversine) distance."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * 6371.0088 * math.asin(math.sqrt(a))


def search_stations(stations: Iterable[Station], query: str | None = None, state: str | None = None) -> list[Station]:
    q = (query or "").upper()
    return [
        s
        for s in stations
        if (q in s.name.upper() or s.id.upper() == q) and (state is None or s.state == state.upper())
    ]


def covers(
    inventory: dict[str, dict[str, tuple[int, int]]],
    station: str,
    elements: Iterable[str],
    years: tuple[int, int] | None = None,
) -> bool:
    """True if the station has every element (across the whole year range, if given)."""
    have = inventory.get(station, {})
    return all(e in have and (years is None or (have[e][0] <= years[0] and have[e][1] >= years[1])) for e in elements)


# --- CLI -----------------------------------------------------------------------


def _date(s: str) -> dt.date:
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {s!r}") from None


def _latlon(s: str) -> tuple[float, float]:
    try:
        lat, lon = (float(x) for x in s.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected LAT,LON, got {s!r}") from None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise argparse.ArgumentTypeError(f"lat/lon out of range: {s!r}")
    return lat, lon


def _years(s: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d{4})(?:-(\d{4}))?", s)
    if not m:
        raise argparse.ArgumentTypeError(f"expected YYYY or YYYY-YYYY, got {s!r}")
    first, last = int(m[1]), int(m[2] or m[1])
    if first > last:
        raise argparse.ArgumentTypeError(f"year range is backwards: {s!r}")
    return first, last


def _codes(s: str) -> list[str]:
    codes = [e.strip().upper() for e in s.split(",") if e.strip()]
    if not codes or not all(ELEMENT.fullmatch(e) for e in codes):
        raise argparse.ArgumentTypeError(f"expected comma-separated 4-character element codes, got {s!r}")
    return codes


def _cmd_stations(args) -> None:
    if not (args.query or args.near or args.state):
        raise ValueError("give a name, --near LAT,LON, or --state")
    found = search_stations(load_stations(), args.query, args.state)
    if args.elements or args.years:
        inventory = load_inventory()
        elements = args.elements or ["TMAX", "TMIN"]  # --years alone means "has temperature"
        found = [s for s in found if covers(inventory, s.id, elements, args.years)]
    km = {s.id: distance_km(args.near[0], args.near[1], s.lat, s.lon) for s in found} if args.near else {}
    if km:
        found.sort(key=lambda s: km[s.id])
    found = found[: args.limit]
    if not found:
        raise LookupError("no stations match")
    print(f"{'ID':<11}  {'NAME':<30}  {'ST':<2}  {'LAT':>8}  {'LON':>9}  {'ELEV_M':>7}" + ("  KM" if km else ""))
    for s in found:
        elev = "" if s.elevation_m is None else f"{s.elevation_m:.1f}"
        line = f"{s.id:<11}  {s.name:<30}  {s.state:<2}  {s.lat:>8.4f}  {s.lon:>9.4f}  {elev:>7}"
        print(line + (f"  {km[s.id]:.1f}" if km else ""))


def _cmd_get(args) -> None:
    src = Path(args.source)
    meta: dict = {"tool": f"get-noaa-ghcn-data {__version__}"}
    if src.is_file():
        text = src.read_text(encoding="ascii")
        station = None
        meta["source"] = str(src.resolve())
        if args.obs_time:
            raise ValueError("--obs-time needs a station id, not a local file")
    else:
        station = args.source
        if not STATION_ID.fullmatch(station):
            raise ValueError(f"{args.source!r} is neither a file nor an 11-character station id")
        url = f"{BASE_URL}/all/{station}.dly"
        print(f"fetching {url}", file=sys.stderr)
        text = fetch(url).decode("ascii")
        meta |= {
            "source": url,
            "ghcnd_version": _ghcnd_version(fetch(f"{BASE_URL}/ghcnd-version.txt").decode()),
            "retrieved_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        }
        if args.keep_dly:
            Path(f"{station}.dly").write_text(text, encoding="ascii")

    elements = set(args.elements) if args.elements else None
    obs = select(parse_dly(text.splitlines(), station), elements, args.start, args.end, args.drop_flagged)
    if not obs:
        raise LookupError("no observations match the given filters")
    if args.obs_time:
        url = f"{BASE_URL}/by_station/{obs[0].station}.csv.gz"
        print(f"fetching {url}", file=sys.stderr)
        raw = gzip.decompress(fetch(url)).decode("ascii")
        obs = add_obs_times(obs, parse_obs_times(io.StringIO(raw)))
        meta["obs_time_source"] = url
    if args.units == "imperial":
        obs = to_imperial(obs)
    for msg in multiday_warnings(obs):
        print(f"note: {msg}", file=sys.stderr)

    if args.output is None:
        write_csv(obs, sys.stdout, args.wide)
        return
    out = Path(args.output)
    if out.suffix == ".parquet":
        write_parquet(obs, out, args.wide)
    elif out.suffix in WRITERS:
        with out.open("w", newline="", encoding="utf-8") as f:
            WRITERS[out.suffix](obs, f, args.wide)
    else:
        raise ValueError("output must end in .csv, .jsonl or .parquet")
    meta |= {
        "station": obs[0].station,
        "layout": "wide" if args.wide else "long",
        "rows_observations": len(obs),
        "first_date": obs[0].date.isoformat(),
        "last_date": obs[-1].date.isoformat(),
        "drop_flagged": args.drop_flagged,
        "units": {e: u for e, u in sorted({(o.element, o.unit) for o in obs})},
        "notes": multiday_warnings(obs),
    }
    Path(f"{out}.json").write_text(json.dumps(meta, indent=2) + "\n")
    print(f"wrote {len(obs)} observations to {out} (+ {out}.json)", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ghcn", description="Convert NOAA GHCN-Daily station data to tidy CSV or Parquet.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(required=True)

    s = sub.add_parser("stations", help="find stations by name, place, or data coverage")
    s.add_argument("query", nargs="?", help="name substring (case-insensitive) or exact station id")
    s.add_argument("--state", help="two-letter US state / Canadian province code")
    s.add_argument("--near", type=_latlon, metavar="LAT,LON", help="sort by distance from a point")
    s.add_argument("--elements", type=_codes, help="only stations reporting these, e.g. TMAX,PRCP")
    s.add_argument("--years", type=_years, metavar="YYYY[-YYYY]", help="...across this whole year range")
    s.add_argument("--limit", type=int, default=25, help="max rows to show (default 25)")
    s.set_defaults(func=_cmd_stations)

    g = sub.add_parser("get", help="download (or read) a station's .dly and convert it")
    g.add_argument("source", help="station id (e.g. USW00093134) or path to a local .dly file")
    g.add_argument("-o", "--output", help="output .csv, .jsonl or .parquet (default: CSV to stdout)")
    g.add_argument("--wide", action="store_true", help="one row per date instead of one row per observation")
    g.add_argument("--elements", type=_codes, help="comma-separated element codes, e.g. TMAX,TMIN,PRCP")
    g.add_argument("--start", type=_date, help="first date, YYYY-MM-DD")
    g.add_argument("--end", type=_date, help="last date, YYYY-MM-DD")
    g.add_argument("--units", choices=["metric", "imperial"], default="metric", help="default metric")
    g.add_argument("--obs-time", action="store_true", help="add observation time (HHMM) from NOAA's by_station CSV")
    g.add_argument("--drop-flagged", action="store_true", help="drop values that failed NOAA quality checks")
    g.add_argument("--keep-dly", action="store_true", help="also save the raw .dly to the current directory")
    g.set_defaults(func=_cmd_get)

    args = p.parse_args(argv)
    try:
        args.func(args)
    except (ValueError, LookupError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
