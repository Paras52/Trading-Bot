"""Resumable 365-completed-day public BTCUSD 5-minute candle acquisition.

Only authenticated by HTTPS (no Delta credentials), uses validated 3-day blocks
written atomically to cache. Aborts if any bar is missing or corrupted.
"""
from __future__ import annotations
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from .data import Bar, download, normalize, read_csv, write_csv

STEP = 300

def year_bounds(end_date: str | None = None) -> tuple[int, int]:
    end = (date.fromisoformat(end_date) if end_date else datetime.now(timezone.utc).date())
    if end > datetime.now(timezone.utc).date():
        raise ValueError('End date must not exceed today (exclusive UTC midnight)')
    start = end - timedelta(days=365)
    return (int(datetime.combine(start, datetime.min.time(), timezone.utc).timestamp()),
            int(datetime.combine(end, datetime.min.time(), timezone.utc).timestamp()))


def fetch_365(output: str | Path, cache_dir: str | Path, end_date: str | None=None,
              fetcher=download) -> list[Bar]:
    start, end = year_bounds(end_date)
    output = Path(output)
    cache = Path(cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    combined = []
    cursor = start
    while cursor < end:
        stop = min(cursor + 3 * 86400, end)
        path = cache / f'{cursor}-{stop}.csv'
        if path.exists():
            chunk = read_csv(path)
            if len(chunk) != (stop - cursor) // STEP or chunk[0].ts != cursor or chunk[-1].ts != stop - STEP:
                raise ValueError(f'Corrupt cached segment {path}; delete JUST this file to retry')
        else:
            chunk = fetcher(cursor, stop)
            if len(chunk) != (stop - cursor) // STEP or chunk[0].ts != cursor or chunk[-1].ts != stop - STEP:
                raise ValueError(f'Incomplete candle segment for {cursor} to {stop}')
            tmp = path.with_suffix('.tmp')
            try:
                write_csv(tmp, chunk)
                with tmp.open('rb') as handle:
                    os.fsync(handle.fileno())
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
        combined.extend(chunk)
        cursor = stop
    # Explicit full-year end-to-end validation before publishing CSV.
    if (len(combined) != 365 * 288 or combined[0].ts != start or
        combined[-1].ts != end - STEP or any(b.ts - a.ts != STEP for a, b in zip(combined, combined[1:]))):
        raise ValueError('Year was incomplete or discontiguous; no final output published')
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_suffix('.tmp')
    try:
        write_csv(temp, combined)
        os.replace(temp, output)
    finally:
        temp.unlink(missing_ok=True)
    return combined
