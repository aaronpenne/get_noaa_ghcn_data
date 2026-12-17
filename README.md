# get_noaa_ghcn_data

[![CI](https://github.com/aaronpenne/get_noaa_ghcn_data/actions/workflows/ci.yml/badge.svg)](https://github.com/aaronpenne/get_noaa_ghcn_data/actions/workflows/ci.yml)

Turn NOAA's [GHCN-Daily](https://www.ncei.noaa.gov/products/land-based-station/global-historical-climatology-network-daily) station archive (100+ years of daily weather for 100,000+ stations) into clean CSV, JSON Lines or Parquet, with real units and validated output.

![Searching for a station and downloading it](docs/cli.png)

![Raw .dly file versus converted table](docs/wide.png)

## Install

```sh
pip install git+https://github.com/aaronpenne/get_noaa_ghcn_data            # no dependencies
pip install "get-noaa-ghcn-data[parquet] @ git+https://github.com/aaronpenne/get_noaa_ghcn_data"
```

Python 3.10+. Or run without installing: `uvx --from git+https://github.com/aaronpenne/get_noaa_ghcn_data ghcn --help`.

## Find a station

```sh
ghcn stations "san francisco"                          # by name
ghcn stations --near 37.77,-122.42                     # nearest first, with distance in km
ghcn stations --near 37.77,-122.42 --years 1950-2020   # ...that recorded temperature every year in that range
ghcn stations --state CO --elements SNOW,SNWD          # ...or any elements you need
```

Coverage comes from NOAA's [inventory file](https://www.ncei.noaa.gov/pub/data/ghcn/daily/ghcnd-inventory.txt), cached for 7 days in `~/.cache/ghcn`. A station that "covers" 1950–2020 has data in both end years, but may still have gaps in between.

## Get the data

```sh
ghcn get USW00023234 -o sf.csv                         # every element, one row per observation
ghcn get USW00023234 -o sf.csv --wide                  # one row per day
ghcn get USW00023234 -o sf.parquet --elements TMAX,TMIN,PRCP --start 1990-01-01
ghcn get USW00023234 --units imperial -o sf.jsonl      # °F, inches, mph
ghcn get USC00042319 --obs-time                        # add observation time; CSV to stdout
ghcn get USW00023234.dly                               # convert a .dly you already have
```

| Option | Effect |
|---|---|
| `-o FILE` | `.csv`, `.jsonl` or `.parquet`; also writes `FILE.json` with provenance. Omit for CSV on stdout |
| `--wide` | one row per date, columns `<ELEMENT>_<unit>` plus `_mflag`/`_qflag`/`_sflag` |
| `--elements` | comma-separated codes, e.g. `TMAX,TMIN,PRCP` ([full list](https://www.ncei.noaa.gov/pub/data/ghcn/daily/readme.txt)) |
| `--start`, `--end` | inclusive `YYYY-MM-DD` |
| `--units imperial` | °F, in, mph, mi instead of °C, mm, m/s, km |
| `--obs-time` | add an `obs_time` column (local `HHMM`) from NOAA's per-station CSV |
| `--drop-flagged` | drop values that failed a NOAA quality check |
| `--keep-dly` | also save the raw `.dly` |

## Output

**Long** (default), one row per observation:

```
station,date,element,value,unit,mflag,qflag,sflag
USW00093134,1906-04-01,TMAX,16.1,degC,,,6
USW00093134,1906-04-04,PRCP,7.6,mm,,,6
```

- **value** is in real units. NOAA stores tenths of °C, tenths of mm and so on; the tool divides them out. Elements without a documented unit are passed through unscaled with unit `raw`.
- **Missing** values (`-9999` in the source) are left out. A day with no row has no measurement.
- **Flags** come straight from NOAA ([readme §III](https://www.ncei.noaa.gov/pub/data/ghcn/daily/readme.txt)), empty when not set:
  - `mflag`: how it was measured. Watch for `T` = trace: precipitation or snow too small to measure, recorded as 0.
  - `qflag`: failed quality check. NOAA flags about 0.3% of values and keeps them; drop them with `--drop-flagged`.
  - `sflag`: data source.
- **Sidecar** `FILE.json`: source URL, GHCN version, retrieval time, row count, date range, units and data notes, so the output can be traced back and cited.

## Caveats in the data

- **Multi-day totals.** After a weekend or holiday, an observer may report one total for several days. Those values go in `MDPR` (precipitation) and `MDSF` (snowfall), not `PRCP`/`SNOW`, with `DAPR`/`DASF` giving the number of days. Summing `PRCP` alone undercounts. The tool prints a note, and records it in the sidecar, whenever both are present.
- **Observing day.** Many US co-op stations end their "day" at 7–8 am, so a cold morning can count toward the previous date. Use `--obs-time` to see each station's time.
- **No bias adjustment.** Stations move, change instruments and have gaps. NOAA quality-checks GHCN-Daily but [does not homogenize it](https://www.ncei.noaa.gov/products/land-based-station/global-historical-climatology-network-daily#bias-adjustment), so long-term trends from one station need care.
- **Recent data can change.** Real-time values are replaced by archive-quality sources about 45–60 days after a month ends. Re-download before relying on recent data.
- **Citation.** Cite the dataset as NOAA requests, using the version from the sidecar: Menne et al. (2012), GHCN-Daily Version 3, [doi:10.7289/V5D21VHZ](https://doi.org/10.7289/V5D21VHZ).

## Validation

Each `.dly` line is checked as it is parsed. Any of these errors stops the run instead of writing bad output:

- line length other than 269
- malformed station id, month or element
- a station id that doesn't match the requested one
- duplicate month records
- a value that isn't an integer
- a value on a date that doesn't exist (e.g. April 31)

Unknown flag codes produce a warning.

Tests (`uv run pytest`) cover:

- a golden-file fixture from real station data
- a lossless round trip back to the raw fields
- one output row per non-missing source value
- every validation error and CLI path

The `network` tests compare output value by value against NOAA's own CSV export for six station types: a city weather station, a co-op, a CoCoRaHS volunteer gauge, SNOTEL, a hyphenated ID and Antarctica. They run weekly in CI.

## Development

```sh
uv sync
uv run pytest -m "not network"
uv run ruff check . && uv run ruff format --check .
```

Releases publish to PyPI from `.github/workflows/release.yml` when a GitHub release tagged `vX.Y.Z` is published.

## License

[MIT](LICENSE.md) © Aaron Penne. Not affiliated with NOAA.
