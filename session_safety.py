"""Session clock and transient observer safety policy, no trading logic."""
DAY=86400
IST=19800
GRACE=180

def session_open(now):
    local=now+IST
    return int(local//DAY)*DAY-IST+18*3600-(DAY if local%DAY<18*3600 else 0)

def active(now):
    return 0 <= now-session_open(now) < 22*3600

def feature_stale(now, boot, last_ready):
    return active(now) and now-max(session_open(now),boot,last_ready or 0)>GRACE

def recovery_ready(now, decision, timely, exact, connected, market_ts, reconciled, disk_ok):
    return bool(active(now) and session_open(now)<=decision<=now and 0<=now-decision<=45 and timely and exact and connected and 0<=now-market_ts<=12 and reconciled and disk_ok)
