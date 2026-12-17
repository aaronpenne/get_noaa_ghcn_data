# get_noaa_ghcn_data

[![CI](https://github.com/aaronpenne/get_noaa_ghcn_data/actions/workflows/ci.yml/badge.svg)](https://github.com/aaronpenne/get_noaa_ghcn_data/actions/workflows/ci.yml)

Turn NOAA's [GHCN-Daily](https://www.ncei.noaa.gov/products/land-based-station/global-historical-climatology-network-daily) station archive (100+ years of daily weather for 100,000+ stations) into clean CSV or Parquet, with real units and validated output.

![Searching for a station and downloading it](docs/cli.png)

![Raw .dly file versus converted table](docs/wide.png)

## Install

```sh
pip install git+https://github.com/aaronpenne/get_noaa_ghcn_data            # CSV only, no dependencies
pip install "get-noaa-ghcn-data[parquet] @ git+https://github.com/aaronpenne/get_noaa_ghcn_data"
```

Python 3.10+. Or run without installing: `uvx --from git+https://github.com/aaronpenne/get_noaa_ghcn_data ghcn --help`.

## Use

```sh
ghcn stations "san francisco"                 # find a station id
ghcn get USW00023234 -o sf.csv                # every element, long format
ghcn get USW00023234 -o sf.csv --wide         # one row per day
ghcn get USW00023234 -o sf.parquet --elements TMAX,TMIN,PRCP --start 1990-01-01
ghcn get USW00023234.dly                      # convert a local .dly, CSV to stdout
```

| Option | Effect |
|---|---|
| `-o FILE` | `.csv` or `.parquet`; writes `FILE.json` with provenance alongside. Omit for CSV on stdout |
| `--wide` | one row per date, columns `<ELEMENT>_<unit>` plus `_mflag`/`_qflag`/`_sflag` |
| `--elements` | comma-separated codes, e.g. `TMAX,TMIN,PRCP` |
| `--start`, `--end` | inclusive `YYYY-MM-DD` |
| `--drop-flagged` | drop values that failed a NOAA quality check |
| `--keep-dly` | also save the raw `.dly` |

## Output

**Long** (default), one row per observation:

```
station,date,element,value,unit,mflag,qflag,sflag
USW00093134,1906-04-01,TMAX,16.1,degC,,,6
USW00093134,1906-04-04,PRCP,7.6,mm,,,6
```

- **value** is in real units. NOAA stores tenths of °C, tenths of mm and so on; the tool divides them out. The `unit` column and the `.json` sidecar list the unit for every element.
- **Missing** values (`-9999` in the source) are left out. A day with no row has no measurement.
- **Flags** come straight from NOAA ([readme §III](https://www.ncei.noaa.gov/pub/data/ghcn/daily/readme.txt)), empty when not set:
  - `mflag`: how it was measured. Watch for `T` = trace: precipitation or snow too small to measure, recorded as 0.
  - `qflag`: failed quality check. NOAA flags about 0.3% of values and keeps them; drop them with `--drop-flagged`.
  - `sflag`: data source.
- **Sidecar** `FILE.json`: source URL, GHCN version, retrieval time, row count, date range and units, so the output can be traced back and cited.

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
- every validation error

The `network` test compares output against NOAA's own CSV export for a live station, value by value.

## Notes on the data

- **Daily totals:** precipitation can be reported as multi-day totals (`MDPR` with `DAPR` days), so summing `PRCP` alone undercounts.
- **Observing day:** many US cooperative stations end their "day" in the morning, not at midnight.
- **Citation:** cite the dataset as NOAA requests, using the version from the sidecar: Menne et al. (2012), GHCN-Daily Version 3, [doi:10.7289/V5D21VHZ](https://doi.org/10.7289/V5D21VHZ).

## Development

```sh
uv sync
uv run pytest -m "not network"
uv run ruff check . && uv run ruff format --check .
```

## License

[MIT](LICENSE.md) © Aaron Penne. Not affiliated with NOAA.
