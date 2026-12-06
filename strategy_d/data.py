"""Strict historical Delta BTCUSD perpetual candle loader and read-only downloader.

Only public GET /v2/history/candles. No key, no account access, no orders.
Timestamps are UTC epoch seconds denoting candle starts.
"""
from __future__ import annotations

import csv
import json
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from .secure_http import read_json_limited

API_URL = 'https://api.india.delta.exchange/v2/history/candles'
RESOLUTIONS = {'1m': 60, '3m': 180, '5m': 300, '15m': 900, '30m': 1800,
               '1h': 3600, '2h': 7200, '4h': 14400, '1d': 86400}


@dataclass(frozen=True)
class Bar:
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float


def bar_from_dict(row: dict) -> Bar:
    ts = row.get('time', row.get('ts', row.get('timestamp')))
    if isinstance(ts, str) and not ts.isdigit():
        raise ValueError('Candle timestamps must be Unix seconds')
    b = Bar(int(ts), *(float(row[k]) for k in ('open', 'high', 'low', 'close', 'volume')))
    if not all(math.isfinite(x) for x in (b.open, b.high, b.low, b.close, b.volume)):
        raise ValueError(f'Non-finite OHLCV at {b.ts}')
    if min(b.open, b.high, b.low, b.close) <= 0 or b.volume < 0:
        raise ValueError(f'Invalid price/volume at {b.ts}')
    if b.low > min(b.open, b.close) or b.high < max(b.open, b.close) or b.low > b.high:
        raise ValueError(f'Inconsistent OHLC at {b.ts}')
    return b


def normalize(rows: list[dict], step: int) -> list[Bar]:
    out = [bar_from_dict(r) for r in rows]
    out.sort(key=lambda b:b.ts)
    if any(b.ts % step for b in out):
        raise ValueError('Candle timestamp not aligned to resolution')
    for a, b in zip(out, out[1:]):
        if b.ts == a.ts:
            raise ValueError(f'Duplicate candle time {b.ts}')
        if b.ts - a.ts != step:
            raise ValueError(f'Historical candle gap {a.ts} -> {b.ts}; refuse biased backtest')
    return out


def read_csv(path: str | Path, resolution: str='5m') -> list[Bar]:
    with open(path, encoding='utf-8', newline='') as f:
        return normalize(list(csv.DictReader(f)), RESOLUTIONS[resolution])


def write_csv(path: str | Path, bars: list[Bar]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open('w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        writer.writerow(('time', 'open', 'high', 'low', 'close', 'volume'))
        for b in bars:
            writer.writerow((b.ts, b.open, b.high, b.low, b.close, b.volume))


def parse_utc_date(s: str) -> int:
    return int(datetime.strptime(s, '%Y-%m-%d').replace(tzinfo=timezone.utc).timestamp())


def download(start: int, end: int, resolution: str='5m', symbol: str='BTCUSD', *,
             request_timeout=20, attempts=4, budget_seconds=None) -> list[Bar]:
    """Fail closed for incomplete/missing observations. Public market data only."""
    if symbol != 'BTCUSD':
        raise ValueError('This research tool is restricted to BTCUSD perpetual candles')
    if resolution not in RESOLUTIONS:
        raise ValueError('Unsupported resolution')
    step = RESOLUTIONS[resolution]
    if start >= end or start % step or end % step:
        raise ValueError('Date bounds must be ordered and aligned UTC candle boundaries')
    if end > int(time.time() // step) * step:
        raise ValueError('End must be no later than the current candle start (exclusive end)')
    if request_timeout <= 0 or attempts < 1 or (budget_seconds is not None and budget_seconds <= 0):
        raise ValueError('Invalid request budget')
    deadline = None if budget_seconds is None else time.monotonic() + budget_seconds
    rows: list[dict] = []
    cursor = start
    while cursor < end:
        chunk_end = min(end, cursor + 1000 * step)
        query = urlencode({'symbol':symbol, 'resolution':resolution, 'start':cursor, 'end':chunk_end})
        req = Request(f'{API_URL}?{query}', headers={'Accept':'application/json', 'User-Agent':'DeltaSRResearch/1.0'})
        err = None
        for attempt in range(attempts):
            remaining = request_timeout if deadline is None else min(request_timeout, deadline - time.monotonic())
            if remaining <= 0:
                raise TimeoutError('BTC candle synchronization budget exhausted')
            try:
                with urlopen(req, timeout=remaining) as response:
                    payload = read_json_limited(response, 8 * 1024 * 1024)
                if payload.get('success') is False or not isinstance(payload.get('result'), list):
                    raise ValueError('Delta returned an unsuccessful/non-list candle response')
                chunk = payload['result']
                if not chunk:
                    raise ValueError('Delta returned no candles for requested interval')
                rows.extend(r for r in chunk if cursor <= int(r.get('time', r.get('timestamp', 0))) < chunk_end)
                break
            except (OSError, TimeoutError, ValueError, KeyError, TypeError) as e:
                err = e
                if attempt == attempts - 1:
                    raise RuntimeError(f'Historical data request failed for UTC {cursor}..{chunk_end}: {type(err).__name__}: {err}') from err
                time.sleep(0.7 * (2 ** attempt))
        cursor = chunk_end
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError('BTC candle synchronization budget exhausted')
        time.sleep(0.2)
    bars = normalize(rows, step)
    if not bars or bars[0].ts != start or bars[-1].ts != end - step or len(bars) != (end - start) // step:
        raise ValueError('Data API returned incomplete sample; check archive/endpoint before backtest')
    return bars


def download_live(start: int, end: int) -> list[Bar]:
    """Short REST synchronization attempt; retry on a later market cycle."""
    return download(start, end, request_timeout=5, attempts=1, budget_seconds=18)
