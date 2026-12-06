# Delta BTCUSD v1.6.3 — code audit & signal attribution (PAPER ONLY)

In-place upgrade for the existing v1.6.2 EC2 installation. Retains the four frozen strategies, 12 independent $100 paper accounts, all journal records and risk controls. No real-order routes, credentials, LIVE or demo switch. This is a reliability/observability release, not a new fitted strategy; no promise of 2–3 trades per day or profitability.

## Install on existing EC2

Upload `delta_market_microstructure_v1_6_3_ec2.zip` to `/home/ubuntu/`. Do not remove the old directory or its volumes. Prefer upgrading only when `/positions` confirms all PAPER accounts flat; exits cannot be monitored during the brief stopped-service interval. Do not issue Telegram commands during upgrade.

```bash
cd ~
unzip delta_market_microstructure_v1_6_3_ec2.zip
cd delta_market_microstructure_v1_6_3_ec2
sudo bash scripts/upgrade.sh
```

The script checks the release manifest and the original frozen seed hash, builds the pinned Docker image and runs offline tests before stopping either old service. It stops the two old containers, takes a root-only stopped project/journal backup excluding secrets, then copies release files into the original `~/delta_market_microstructure_v1_6_ec2` directory and recreates the existing Compose project. All runtime directories, existing manual pause/close/hard fault flags and Telegram identity are retained. Independent automatic startup gates are armed. Do not delete old project or reset the database. No daily `/resume` is required during normal recovery; intentional manual pauses and serious faults remain latched. Do not send `/resume` to clear a fault blindly.

If upgrade fails, retain the printed backup and terminal output. Do not blindly rerun, delete or restore the journal over newer evidence. Docker image build and EC2 deployment must be verified on your host. No new tokens or inbound ports are needed.

## Verify and diagnose

Telegram header should show v1.6.3. Use `/diagnostics`, `/session`, `/status`, `/positions`, `/latency`, `/risk`, `/readiness`, `/signals`, `/rejections`, `/filters`, `/errors`.

- `/filters` counts each frozen rule's first failing gate and highest independent indicator failure/near miss, since v1.6.3. Counts are per option row and rule, not trades. A near miss is one failed clause after the other gates pass; it is not an entry signal. Counts persist across restarts.
- `/errors` reads the most recent eight DATA_ERROR journal records (including previous versions).
- `/rejections` reports the last 24 hours of profile decision reasons, including previous versions' decisions. `/signals` retains cumulative original account counters.
- Read-only replay of the last 24 hours of recorded option feature pairs, including pre-upgrade evidence; this attributes failed filters using frozen rules and prints data error messages. No fills are simulated and no historical trades are added:

```bash
cd ~/delta_market_microstructure_v1_6_ec2
sudo docker compose -f compose.ec2.yaml exec -T observer python -m micro audit
```

If a rule never passes, don't weaken the thresholds just to produce trades. Use saved feature data and a separate historical/forward validation before proposing a new strategy. The original ANCHOR seed metadata records n=39 and cycles=27; other frozen rules also have restrictive conditions. Those are research metadata, not expected future trade counts. Since the 5 December report has no recent detailed rejection journal, the exact post-recovery no-trade reason and five data errors cannot be established remotely. This release improves collection and diagnostics but does not assert that any one fix caused the current zero trades.

## Code corrections

1. Match live feature collector's required mark history to the historical feature calculation; do not discard a row for absent marks unused by all features. Missing required marks are fetched once more if still within the bounded decision window; missing data is never fabricated. Retain two valid option rows or reject the decision. Refresh the product catalog once when no exact pair is available.
2. Keep the last candidate option pair subscribed between decisions during the entry window. Use REST fallback only for underlying/open-position management, never entry. Do not replace a pending feature result or unresolved decision with the next minute's work; log busy minutes. Continue to require timely, fresh WS books and exact ATM checks.
3. Enforce exact expiry and contract multiplier in final ATM selection. Reject negative decision latency. Record exact-ATM minute count separately from book-ready count.
4. Attribute rule failures: session/horizon, absent prior trade, low activity, price divergence, indicator, and rule pass. Keep identical frozen thresholds, formula coefficients, conflict logic and cost profiles. Journal affordability and price-cap details whenever sizing is reached. Preserve original entry/exit logic.
5. Retain v1.6.2 automatic startup/session/stream/feature recovery and independent manual, close and hard-fault flags. No forced trades or auto live approval.

## Risk and research

Same exact daily expiry; 18:00 IST session opens, latest entry 16:00 IST (individual horizons can stop earlier), expiry 17:30 IST. Per profile: 5% premium+fee budget and realized cycle loss limit, max 3 entries per expiry, 90-minute cooldown, 2 consecutive-loss restriction, 10% sampled drawdown lock. These are not guarantees of maximum loss. Minimum quantity, spread, price cap and costs may reject entries. 50 closed trades and 20 active cycles per profile remain minimum research review, not LIVE authorization. No authenticated exchange integration.

## Backup and maintenance

Backup is printed as `/home/ubuntu/delta_v162_backup_XXXXXXXX`; it is root-only and includes stopped state, journal and code, not secrets. Never run two Telegram pollers or observers against the same project. If rollback is necessary, preserve newer journal evidence and restore only original code/config with services stopped; do not blindly overwrite the newer database. Existing `/data` and `/control` bind mounts are kept unchanged.

For fresh installation only, `scripts/deploy.sh` starts manually paused, tests and probes public feeds, and requires a one-time operator activation. Existing users use upgrade.sh. Check services with `sudo docker compose -f compose.ec2.yaml ps` in the original directory. Export full journal with `sudo docker compose -f compose.ec2.yaml exec observer python -m micro export`.

## Verification

See RELEASE_TESTS.txt. Offline tests exercise synthetic data, feature parity, same-expiry checks, signal attribution, journal read-only replay, affordability, automatic session recovery and manual pause protection. No live market feed or actual Docker build in the authoring environment; the upgrade script reruns tests inside the image. No verified forward performance evidence yet.
