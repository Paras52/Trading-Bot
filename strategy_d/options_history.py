"""Read-only historical Delta India BTC option *traded* candle archive.

Prices here are genuine exchange OHLC trade prints, NOT historic executable bid/ask
quotes. No order endpoint / authentication. Product listing timestamps protect
against look-ahead when selecting ATM strikes.
"""
from __future__ import annotations
import csv
import json
import math
import os
import re
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from .secure_http import read_json_limited

BASE = 'https://api.india.delta.exchange/v2'
STEP = 300

@dataclass(frozen=True)
class Contract:
    symbol: str
    side: str
    strike: float
    launch_ts: int
    expiry_ts: int
    contract_value: str


def iso_ts(value):
    if value is None:
        raise ValueError('Missing product date')
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            raise ValueError('Invalid date')
        return int(value)
    s = str(value).strip()
    if s.isdigit():
        n = int(s)
        if n > 10 ** 15:
            n //= 10 ** 6
        elif n > 10 ** 12:
            n //= 1000
        return n
    return int(datetime.fromisoformat(s.replace('Z', '+00:00')).astimezone(timezone.utc).timestamp())


def parse_contract(row:dict) -> Contract | None:
    ct = row.get('contract_type')
    if ct not in ('call_options', 'put_options'):
        return None
    symbol = row.get('symbol', '')
    # Enforce BTC underlying explicitly. A C/P-BTC-... symbol is authoritative.
    if not isinstance(symbol, str) or not re.match(r'^[CP]-BTC-[0-9]+(?:\.[0-9]+)?-[0-9]{6}$', symbol):
        return None
    try:
        strike = float(row['strike_price'])
        # launch_time is preferred to created_at: contracts may be created before being tradable.
        launch_ts = iso_ts(row.get('launch_time') or row.get('created_at'))
        expiry = iso_ts(row.get('settlement_time'))
        value = str(row.get('contract_value', ''))
    except (KeyError, ValueError, TypeError, OverflowError):
        return None
    if not all(math.isfinite(v) for v in (strike,)) or strike <= 0 or expiry <= launch_ts:
        return None
    return Contract(symbol, 'CALL' if ct == 'call_options' else 'PUT', strike, launch_ts, expiry, value)


def http_json(endpoint:str, params:dict, timeout:float=25) -> dict:
    if endpoint not in ('products', 'history/candles'):
        raise ValueError('Only public product metadata and candle endpoints are allowed')
    url = BASE + '/' + endpoint + '?' + urlencode(params)
    req = Request(url, headers={'Accept':'application/json', 'User-Agent':'StrategyDHistoricalOptions/2.61'})
    error = None
    for attempt in range(5):
        try:
            with urlopen(req, timeout=timeout) as r:
                data = read_json_limited(r, 8 * 1024 * 1024)
            if not isinstance(data, dict) or data.get('success') is False or not isinstance(data.get('result'), list):
                raise ValueError('Unsuccessful/unexpected Delta response shape')
            return data
        except (OSError, TimeoutError, ValueError, TypeError) as e:
            error = e
            if attempt < 4:
                time.sleep(min(8.0, 0.8 * (2 ** attempt)))
    raise RuntimeError(f'Failed public {endpoint}: {type(error).__name__}: {error}') from error


def list_contracts(fetch=http_json, max_pages:int=4000, *,
                   window_start:int | None=None, window_end:int | None=None,
                   progress=None, max_contracts:int=250000) -> list[Contract]:
    """Page through products without retaining raw API rows in memory.

    Keep only BTC option contracts that intersect the requested historical year.
    Each page is discarded immediately after parsing. Abort rather than silently
    truncate a catalog or report a potentially biased option win rate.
    """
    if window_start is not None and type(window_start) is not int:
        raise ValueError('Historical window_start must be Unix seconds')
    if window_end is not None and type(window_end) is not int:
        raise ValueError('Historical window_end must be Unix seconds')
    if (window_start is not None and window_end is not None and
            window_start >= window_end):
        raise ValueError('Historical product window must be increasing')
    if max_contracts < 1 or max_contracts > 250000:
        raise ValueError('Unsafe catalog size limit')
    unique = {}
    scanned = 0
    for state in ('expired', 'settled', 'live'):
        cursor = None
        seen = set()
        page = 0
        while True:
            page += 1
            if page > max_pages:
                raise RuntimeError('Exceeded product pagination limit; refusing incomplete catalog')
            params = {'states':state, 'contract_types':'call_options,put_options', 'page_size':100}
            if cursor:
                params['after'] = cursor
            payload = fetch('products', params)
            batch = payload['result']
            if not isinstance(batch, list):
                raise ValueError('Product API batch must be an array')
            scanned += len(batch)
            # Do NOT accumulate the unparsed products into all_rows; the historical
            # catalog can contain hundreds of thousands of BTC and ETH options.
            for row in batch:
                c = parse_contract(row) if isinstance(row, dict) else None
                if c is None:
                    continue
                if window_start is not None and c.expiry_ts <= window_start:
                    continue
                if window_end is not None and c.launch_ts >= window_end:
                    continue
                old = unique.get(c.symbol)
                if old is not None and old != c:
                    raise RuntimeError(f'Conflicting historical contract metadata for {c.symbol}')
                unique[c.symbol] = c
                if len(unique) > max_contracts:
                    raise RuntimeError('Historical BTC option catalog exceeds bounded memory limit; '
                                       'split the backtest interval instead of risking OOM')
            meta = payload.get('meta') or {}
            next_cursor = meta.get('after')
            if progress is not None and (page == 1 or page % 25 == 0 or not next_cursor):
                progress(state, page, scanned, len(unique))
            if not next_cursor:
                if len(batch) >= 100 and 'after' not in meta:
                    raise RuntimeError('Product pagination metadata missing at page boundary')
                break
            if next_cursor in seen:
                raise RuntimeError('Repeated product page cursor')
            seen.add(next_cursor)
            cursor = next_cursor
            time.sleep(0.08)
    if not unique:
        raise RuntimeError('No BTC options in Delta product catalog for requested historical year')
    return sorted(unique.values(), key=lambda c:(c.expiry_ts, c.strike, c.side, c.symbol))


def save_contracts(contracts:list[Contract], filename:str | Path) -> None:
    p = Path(filename)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix('.tmp')
    try:
        with tmp.open('w', encoding='utf-8') as f:
            json.dump({'source':BASE + '/products', 'kind':'public_historical_product_metadata',
                       'contracts':[asdict(c) for c in contracts]}, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    finally:
        tmp.unlink(missing_ok=True)


def load_contracts(filename:str | Path) -> list[Contract]:
    payload = json.loads(Path(filename).read_text(encoding='utf-8'))
    if payload.get('kind') != 'public_historical_product_metadata':
        raise ValueError('Unrecognized products cache')
    raw = payload.get('contracts')
    if not isinstance(raw, list) or len(raw) > 250000:
        raise ValueError('Untrusted historical contract catalog size/type')
    contracts = []
    for r in raw:
        if not isinstance(r, dict):
            raise ValueError('Malformed cached contract row')
        try:
            c = Contract(**r)
        except (KeyError, TypeError) as exc:
            raise ValueError('Malformed cached contract fields') from exc
        if (not re.fullmatch(r'[CP]-BTC-[0-9]+(?:\.[0-9]+)?-[0-9]{6}', c.symbol) or
            c.side not in ('CALL', 'PUT') or
            c.symbol[0] != c.side[0] or
            type(c.launch_ts) is not int or type(c.expiry_ts) is not int or
            not c.launch_ts < c.expiry_ts or
            not isinstance(c.strike, (float, int)) or not math.isfinite(c.strike) or c.strike <= 0 or
            not isinstance(c.contract_value, str)):
            raise ValueError('Unsafe cached contract metadata')
        contracts.append(c)
    if not contracts:
        raise ValueError('Empty contract catalog')
    return contracts


def choose_contract(contracts:list[Contract], ts:int, btc_price:float, side:str, min_tte_hours:float=24) -> Contract | None:
    """Nearest eligible expiry first, nearest strike second, no future listings."""
    if side not in ('CALL', 'PUT') or btc_price <= 0 or not math.isfinite(btc_price):
        raise ValueError('Invalid ATM contract selection inputs')
    eligible = (c for c in contracts if c.side == side and c.launch_ts <= ts
              and c.expiry_ts - ts >= min_tte_hours * 3600)
    return min(eligible, key=lambda c:(c.expiry_ts, abs(c.strike - btc_price), c.symbol), default=None)


def valid_ohlc(row:dict, *, price_source:str='trade') -> tuple[int, float, float, float, float, float]:
    """Validate price candles without inventing prices.

    Delta MARK candles have no traded-volume concept. Only for MARK, an
    absent/JSON-null volume is represented as 0 for storage. This is NOT
    evidence of zero traded contracts and never influences the backtest.
    All four OHLC prices are always required and must be finite and valid.
    """
    if price_source not in ('trade', 'mark'):
        raise ValueError('price_source must be trade or mark')
    try:
        ts = int(row.get('time', row.get('ts')))
        op, hi, lo, cl = (float(row[k]) for k in ('open', 'high', 'low', 'close'))
        raw_volume = row.get('volume') if price_source == 'mark' else row['volume']
        volume = 0.0 if price_source == 'mark' and raw_volume is None else float(raw_volume)
        if ts % STEP or not all(map(math.isfinite, (op, hi, lo, cl, volume))) or min(op, hi, lo, cl) <= 0 or volume < 0:
            raise ValueError('Invalid option candle')
        if lo > min(op, cl) or hi < max(op, cl) or lo > hi:
            raise ValueError('Inconsistent option candle OHLC')
        return ts, op, hi, lo, cl, volume
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as e:
        raise ValueError(f'Bad historical option OHLC: {str(e)}') from e


def unavailable_mark_ohlc(row:dict) -> bool:
    """A MARK row with null/missing price fields has no usable price.

    Do not synthesize it, forward-fill it, or mistake it for a trade. Its
    absence is handled by the existing entry-coverage and exit-gap guards.
    """
    if not isinstance(row, dict):
        return False  # Malformed records must trigger validation errors.
    if not any(row.get(key) is None for key in ('open', 'high', 'low', 'close')):
        return False
    # Even a no-price row needs a valid, aligned timestamp to be safely
    # interpreted as a missing observation rather than corrupted metadata.
    try:
        ts = int(row.get('time', row.get('ts')))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError('Missing/invalid timestamp in unpriced MARK candle') from exc
    if ts % STEP:
        raise ValueError('Unaligned timestamp in unpriced MARK candle')
    return True


def fetch_option_candles(symbol:str, start:int, end:int, fetch=http_json, price_source:str='trade') -> list[tuple]:
    """Read actual option trade prints; sparse candles are preserved, never forward-filled."""
    if not re.match(r'^[CP]-BTC-[0-9]+(?:\.[0-9]+)?-[0-9]{6}$', symbol):
        raise ValueError('Unsupported historical option symbol')
    if price_source not in ('trade', 'mark'):
        raise ValueError('price_source must be trade or mark')
    query_symbol = symbol if price_source == 'trade' else 'MARK:' + symbol
    if start >= end or start % STEP or end % STEP:
        raise ValueError('Option candle bounds must be 5-minute aligned')
    data = {}
    cursor = start
    while cursor < end:
        last = min(end, cursor + 500 * STEP)
        result = fetch('history/candles', {'symbol':query_symbol, 'resolution':'5m', 'start':cursor, 'end':last})
        for raw in result['result']:
            # A null MARK price cannot be used as an entry or exit. Leave the
            # candle absent so the normal completeness gates remain strict.
            if price_source == 'mark' and unavailable_mark_ohlc(raw):
                continue
            row = valid_ohlc(raw, price_source=price_source)
            if cursor <= row[0] < last:
                if row[0] in data and data[row[0]] != row:
                    raise ValueError('Conflicting duplicate option candle')
                data[row[0]] = row
        cursor = last
        time.sleep(0.1)
    return [data[x] for x in sorted(data)]


def cached_option_candles(symbol:str, start:int, end:int, cache_dir:str | Path, fetch=None, price_source:str='trade') -> list[tuple]:
    """Store verified exact queried interval; no negative caching on failed requests."""
    if price_source not in ('trade', 'mark'):
        raise ValueError('price_source must be trade or mark')
    if fetch is None:
        fetch = lambda sym, st, en:fetch_option_candles(sym, st, en, price_source=price_source)
    if not re.fullmatch(r'[CP]-BTC-[0-9]+(?:\.[0-9]+)?-[0-9]{6}', symbol):
        raise ValueError('Unsafe cached option symbol')
    if type(start) is not int or type(end) is not int or start >= end or start % STEP or end % STEP:
        raise ValueError('Invalid option candle cache interval')
    root = Path(cache_dir)
    root.mkdir(parents=True, exist_ok=True)
    path = root / f'{price_source}_{symbol}_{start}_{end}.csv'
    if not path.exists():
        rows = fetch(symbol, start, end)
        tmp = path.with_suffix('.tmp')
        try:
            with tmp.open('w', newline='', encoding='utf-8') as f:
                w = csv.writer(f)
                w.writerow(('time', 'open', 'high', 'low', 'close', 'volume'))
                w.writerows(rows)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    with path.open(newline='', encoding='utf-8') as f:
        raw = list(csv.DictReader(f))
    rows = [valid_ohlc(r, price_source=price_source) for r in raw]
    if any(not start <= r[0] < end for r in rows) or any(a[0] >= b[0] for a, b in zip(rows, rows[1:])):
        raise ValueError('Corrupted option candle cache; remove only affected file')
    return rows
