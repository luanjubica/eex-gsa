# EEX Market Data for Odoo 16

An installable Odoo 16 Community/Enterprise add-on for self-hosted installations. Each user selects futures from an EEX reference catalogue, creates private or shared watchlists, chooses columns and a collection interval, and views cached prices in a market board.

## Included

- EEX DataSource REST **v2**, Bearer authentication, fixed official API origin.
- Discovery of commodities, areas, trading dates and outright futures by ISIN.
- Last/open/high/low prices and volume (`stat`), bid/ask (`tob`), settlement (`spr`).
- User-owned watchlists with configurable columns for contract identity, delivery, units, every collected price/volume value, bid/ask sizes and times, trade size and time, open interest, lot size, previous-session values, net and percent change, most recent value, and per-feed diagnostics. Rows can be grouped by market or by instrument category (a line's label such as `WEEK+1`, otherwise its contract type). The compact board uses sticky headers and a sticky first column. Each board can export an `eex-data` compatible `book.yaml`, and users can import that YAML to create a board from fixed or continuous symbols. Optional company sharing grants read/refresh/export access, not editing rights.
- One shared market request per feed, regardless of how many users select that market. Cache stores selected instruments only.
- Background collection, configurable intervals, manual refresh requests, retries/backoff and job diagnostics.
- Per-feed status, trading date, source timestamp where supplied, and fetch timestamp. Missing prices remain missing; zero and negative prices remain valid.
- EEX API daily history with native Odoo tables, graphs and pivots, plus authenticated XLSX exports shaped like the former add-in output.
- Optional intraday sampling and configurable retention for both sampled and EEX API history.
- Token read from a server environment variable; never stored in Odoo fields or returned to the browser.

## Installation on the client's server

1. Copy `eex_market_data/` into an existing custom add-ons directory in Odoo's `addons_path`.
2. Ensure the Odoo Python environment contains `requests` and `xlsxwriter` (included in the official Odoo 16 Docker image).
3. Set `EEX_API_TOKEN` in the environment of **all Odoo workers**, including cron workers. For systemd, use a restricted environment file managed by the server administrator; for containers, use your deployment's secret/environment mechanism. Do not put the token in a workbook, repository or browser code.
4. Restart Odoo, update the Apps list in developer mode, remove the Apps filter if needed, and install **EEX Market Data**. CLI alternative: `odoo -d YOUR_DATABASE -i eex_market_data --stop-after-init` using your existing configuration.
5. Give administrators the **EEX Market Data / Administrator** role and other users **EEX Market Data / User** in Settings → Users.
6. Open **EEX Market Data → Configuration → Connections**. Create a connection for the company. Check **Token configured**, choose subscribed feeds and subscription timing, save, and enable collection.
7. Click **Discover markets / Test connection**. This queues a real authenticated reference-data request. Follow its result in **Collection Jobs**.
8. Open **Configuration → Markets**, enable the desired markets, and click **Sync catalogue**. The scheduled worker also picks newly enabled markets up automatically. Wait for the catalogue job to finish.
9. Create a watchlist, add instruments from the catalogue, choose columns and interval, save, then open the market board.

For the default collector, keep the Odoo scheduled action **EEX: schedule and collect market data** active. A working cron worker and outbound HTTPS to `api.eex-group.com` are required. Allow at least 90 seconds for cron execution in your deployment; normal batches target 40 seconds, with one final request able to exceed that target by its timeout.

## Refresh and retention

The default collector runs once per minute and wakes immediately when a user requests a refresh, loads history or syncs a catalogue. While jobs remain due it keeps draining the queue instead of waiting for the next minute. Watchlists default to 300 seconds; `0` means manual collection. Administrators enforce a minimum of at least 30 seconds (the connection default stays 60). For targets under a minute the cron collector schedules its own next run instead of waiting for the next minute. Each full refresh makes one request per watched market and feed, spaced 1.1 seconds apart, so with many markets a 30-second target is reached only if the requests fit in it. Intervals are targets with up to 10 seconds of tolerance for cron drift (5 seconds at a 30-second target), not latency guarantees. **Request refresh** skips the watchlist interval and only waits for the administrator minimum since that watchlist was last collected. Open boards check Odoo every 5 seconds for newly stored values with one lightweight query and reload only when something changed; they also reread the **database cache** at a company-wide configurable interval (60 seconds by default) so staleness labels stay current. None of these checks call EEX. A visible countdown shows the next full check, while a second progress indicator shows feed collection. Board timestamps are always UTC. Changed values remain highlighted for 30 seconds after a board check; initial loads and newly added instruments establish a baseline without highlighting.

The worker processes at most 20 jobs per run, with a 40-second soft budget and 1.1-second spacing before every request in cron mode. Live price feeds and trading-date checks run before catalogue, discovery and history jobs, so loading history never delays prices. In cron mode each job is committed on its own: values appear on boards as soon as they are stored, and a later failure never discards earlier results. A database advisory lock serializes workers and enqueue actions; the cron collector takes it per job, so user actions wait for one job step at most. HTTP 429 pauses all pending jobs; transient failures retry up to five attempts. A job that failed because the server token was absent resumes automatically once the token is restored and the watchlist is due. After rotating an invalid or expired token, restart each Odoo process that reads it and click **Retry after token change** on the EEX connection. Check the queued result in **Collection Jobs**. Successful feeds remain independent of failed feeds.

Use one collector per EEX account. The advisory lock cannot coordinate separate Odoo databases, servers or other software using the same EEX account; these must share an external limiter or separate authorized account allocation.

EEX API history defaults to the latest 10 available trading days. The module groups backfill into market/date requests to `/stats` and `/sprs` and splits ranges that reach the response limit. After a successful full load for the same instruments, automatic runs fetch new sessions with a two-session overlap for corrections. **Load history** explicitly reloads the configured range. The history board defaults to Settlement close and offers Last trade, OHLC, and volume separately. Settlement close exports use the EEX settlement price. Detailed Odoo list, graph, and pivot views remain available. Bid/ask history continues to come from the sampled live cache because EEX top-of-book history is tick-level and contract-specific. Use **Load history** after adding instruments, then **Export history** for one date-by-contract settlement sheet per market plus a normalized detail sheet. The lookback and retention are configurable; Odoo autovacuum removes records beyond retention.

Intraday sampling remains available and defaults to one observation per hour. It records what Odoo observed during live collection and is distinct from authoritative EEX daily history. Settlement corrections update the daily API-history row when history is loaded again.

## Fast Last pilot

Upgrade `eex_market_data` using the normal Odoo module upgrade. Cron remains the default. To run the dedicated collector:

1. On a staging database, confirm real-time statistics entitlement for the pilot areas and verify that your reverse proxy forwards Odoo 16's `/websocket` route. Start with a 10-second Last target on **Configuration → Connections**.
2. Set the Odoo system parameter `eex_market_data.service_collector` to `1`. It makes the dedicated process responsible for **all EEX jobs in this database**, including bid/ask, settlement, catalogue and history. Those jobs retain their normal intervals or queue order. Only connections with **Fast Last price** enabled use the faster interval.
3. Run the collector as the same service user, with the same Odoo configuration and restricted EEX environment file. Copy `scripts/collect_eex.py` to a path accessible to that service user and run the command below. Use a supervised process in the server deployment so it restarts on failure. Keep other applications using the same EEX account out of this pilot unless they share its request budget.

```sh
/path/to/odoo-venv/bin/python /path/to/odoo-bin shell \
  -c /etc/odoo/odoo.conf -d YOUR_DATABASE --no-http --max-cron-threads=0 \
  < /path/to/collect_eex.py
```

The collector reuses its HTTPS connection, spaces request starts at least 1.1 seconds apart, and commits each job before notifying open boards. The browser rereads statistics for the affected markets. Periodic board checks still reconcile missed notifications and slow feeds. The collection target depends on the number of markets, the EEX entitlement, request latency and other queued jobs.

For acceptance, compare against the client's ExcelTool workbook during active trading. Measure request round-trip time, response-to-render time, and the delay relative to the reference workbook. Test all five markets together, expired and rolling symbols, a connection interruption and token rotation. The proposed one-second target is **from receipt to display**. A one-second trade-to-screen target across all markets requires separate feed validation.

To return to cron, remove the `eex_market_data.service_collector` parameter or set it to `0` and stop the dedicated process. The regular scheduled action resumes on its next run.

## Data semantics and current scope

- Only `Future` / `Simple Instrument` contracts are imported. Options, spreads, gas spot, indices and transparency feeds are outside this release.
- YAML imports preserve front/offset and supported day/week/weekend symbols. Day/week/weekend symbols take an offset too: `/E.DEB_WEEK` (or `<0>`) is the week in delivery on the trading date, `/E.DEB_WEEK<1>` the next week. Week codes such as `DEB1`…`DEB4` are slots that repeat each month, so use these symbols rather than offsets on the slot codes. The catalogue resolves them again after sync, while exact dated entries keep their original contract. Reimport old YAML-created watchlists to recover rolling symbols: earlier versions stored only the resolved contract. Daily history follows each rolling line back through time: on every date it shows the contract the symbol stood for on that date, so `/E.DB_DAILY<0>` is that day's own contract.
- The importer also reads the eex-data `files.yaml` layout (`areas:` with per-area codes, `live:` and `settlement:` templates such as `/E.{week}_WEEK<1>`). Every area's live entries become board rows with their labels, settlement entries become Daily history columns, an area without a code skips that symbol, and `history_days` sets the board's history window. Export board writes `EEX_Live_<date>.xlsx` (ALL INSTRUMENT and BY INSTRUMENT tabs); Export history writes `EEX_Settlement_<date>.xlsx`; Export book YAML returns the imported `files.yaml` until the board's lines are edited.
- ISIN is the stable identity within each company/market catalogue. `Maturity` is not assumed to be the delivery month; actual `Start`/`End` delivery dates are used.
- Trading dates come from EEX reference data and are compared with Europe/Berlin's calendar. Weekends/holidays use the latest available trading date and are labelled as an earlier trading day. Dates are rechecked on a new Berlin day and at least every six hours.
- Prices are requested for that trading date. A missing same-day settlement is blank; the system does not silently substitute the previous day's settlement.
- `LastPx` and `TotTrdVol` are taken from EEX statistics, which include both exchange and trade registration activity. `stat` does not supply an event timestamp; no source time is invented.
- Settlement's `Tm` is its last correction timestamp, and top-of-book's `Tm` is its last update timestamp. Odoo stores UTC internally; the custom board/export explicitly label UTC.
- Volume uses EEX's reference UOM. Japanese POWER prices are displayed per kWh despite the reference volume UOM being MWh, as specified by EEX's guide. No currency conversion or contract-size conversion is applied.
- Staleness normally means no successful fetch within the larger of the administrator threshold or twice the watchlist interval. For Fast Last it is three times the Last collection target, with a 30-second floor. Trading date/source age are shown independently. A quiet market is not automatically an API outage.
- An empty successful quote response clears that feed's current values. Failed requests preserve the prior values with error/stale status. An empty reference catalogue preserves the existing catalogue and retries.
- A range that reaches EEX's 60,000-record cap is split into shorter history jobs. A single-day response that still reaches the cap fails visibly.
- Subscription timing is an administrator-declared label, not a measurement. Confirm account entitlements, multi-user use and permitted retention with EEX before production rollout.

## Local evaluation and tests

The included Compose file is for **local evaluation only**, binds port 18069 to localhost and uses disposable development credentials. It never connects to a client's Odoo database. Initial local Odoo credentials are `admin` / `admin`; change them before any wider access.

```sh
docker compose -p eex16 up -d
```

Open <http://localhost:18069>. Collection starts disabled; no EEX token is required to install the module. Set `EEX_API_TOKEN` in your local environment before starting Compose only when you intend to test live access.

Run the Odoo regression tests in a separate test database:

```sh
docker compose -p eex16 up -d db
docker compose -p eex16 run --rm odoo odoo -d eex_test \
  -i eex_market_data --without-demo=all --test-enable \
  --test-tags /eex_market_data --stop-after-init --max-cron-threads=0
```

Use `-u eex_market_data` instead of `-i` for subsequent runs on the same test database. Standalone tests: `python3 -m unittest discover -s tests -v` in an environment with `requests` installed. Stop local services using `docker compose -p eex16 down`; named development volumes remain for the next run.

## API sources

Implementation checked against the public [EEX derivatives OpenAPI schema](https://eds.eex-group.com/api-spec/derivatives.yaml), API version 1.0.1, and [EEX REST v2 User Guide, revision 008](https://www.eex.com/fileadmin/EEX/Downloads/Market_Data/EEX_Group_DataSource/API/EEX_Group_DataSource_REST_API__v2__User_Guide_v008.pdf).

See [architecture and acceptance checklist](docs/ARCHITECTURE.md) for rollout validation. Live acceptance with the client's account remains a deployment step; mocked tests do not establish account entitlements or real-world latency.
