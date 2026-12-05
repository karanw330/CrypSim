# CrypSim order execution baseline

Measured on November 29, 2026 against `master` at `9121b693e15474724fd5a450e18bcc475ffd16b1`. The benchmark executes the existing matching and settlement code against freshly created SQLite files. All changes in this PR are under `benchmarks/`.

## Completed orders per second

| Orders per tick | Limit, tmpfs | Stop-loss, tmpfs | Mixed, tmpfs | Mixed, ext4 |
| ---: | ---: | ---: | ---: | ---: |
| 100 | 4,893.6 | 4,990.9 | 4,963.2 | 445.0 |
| 1,000 | 4,489.7 | 4,220.8 | 4,789.0 | 645.1 |
| 10,000 | 4,299.2 | 4,256.9 | 4,429.6 | 686.6 |
| 50,000 | 4,310.7 | 4,232.1 | 4,217.3 | — |

The primary matrix uses tmpfs. The ext4 comparison covers mixed runs through 10,000 orders.

Every throughput cell is the median of five fresh-database trials. A completed order has a committed `completed` status, a trade row, and the expected wallet and holdings effects. The timer starts immediately before `price_tick()` and ends when it returns. It covers heap pops, active checks, settlement and commits, inline trigger notifications, and creation of balance-update tasks. The final drain of balance-update tasks is recorded separately. Fixture generation, schema creation, DB inserts, heap recovery, validation, and replay are outside the execution timer.

## Component timings

Mixed-workload timings in microseconds per completed order:

| Component | 10,000 on tmpfs | 50,000 on tmpfs | 10,000 on ext4 |
| --- | ---: | ---: | ---: |
| Heap push during recovery | 0.20 | 0.30 | 0.20 |
| Heap pop during matching | 1.90 | 3.43 | 3.15 |
| SQLite connection opens (two) | 41.19 | 45.67 | 61.72 |
| `is_order_active()` | 75.19 | 79.79 | 106.67 |
| `execute_trade_db()`, including commit | 141.58 | 161.10 | 1,207.31 |
| SQLite commit within settlement | 16.58 | 19.79 | 1,034.41 |
| `send_to_user()` calls, no clients (two) | 0.99 | 1.06 | 1.53 |

WebSocket comparison on tmpfs, mixed orders:

| Orders per tick | Orders/s, no clients | Orders/s, ASGI sink | Manager µs/order, no clients | Manager µs/order, ASGI sink | Post-tick drain µs/order, no clients | Post-tick drain µs/order, ASGI sink |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1,000 | 4,789.0 | 4,464.2 | 1.02 | 4.13 | 0.83 | 1.69 |
| 10,000 | 4,429.6 | 4,473.3 | 0.99 | 3.80 | 0.87 | 1.69 |

The profile wraps the actual methods and times real `sqlite3.Connection.commit()` calls. Each component value is the mean time per completed order in one separate instrumented trial. Connection-open time is summed across two opens per order and is already included in the active check and settlement. Commit time is included in settlement. `send_to_user()` is summed across two calls per order, including the queued balance update during drain. Its time excludes the caller's JSON serialization and task creation, which are included in the price-tick time when performed before return. Heap push comes from recovery before the execution timer. These measurements overlap, and timer and wrapper overhead is most visible in short operations. Throughput medians come from trials without instrumentation.

The default notification mode uses the real `WebSocketManager` with an empty client map. A second mode attaches one real Starlette WebSocket per wallet and counts messages at an in-process ASGI send callback. It includes manager lookup and the WebSocket/ASGI call path, with no socket traffic, ASGI server framing, TLS, network delay, client processing, or backpressure. Both modes exercise the same notification serialization and task creation. Inbound market WebSocket parsing and the market-data broadcast that precedes `price_tick()` are outside the timer.

## Execution path and correctness

1. `app/routes/rest.py` reserves cash or tokens, writes an active order, commits, and enqueues pending orders in memory. The benchmark seeds the same post-placement rows in bulk. Its separate fixture check compares 160 orders per workload against the real REST handler and validates the resulting settlements.
2. `recover_active_orders()` loads those rows into the production heaps. `app/routes/webs.py` normally calls `price_tick()` after receiving a market event. The suite calls it directly with a deterministic price of $100. Limit and stop order groups contain buys and sells whose thresholds all trigger on that tick. The workload uses a single BTCUSDT symbol, quantity 1, up to 16 recurring wallets per kind and side, and both portfolio insertion and update on buys.
3. `app/order_book.py` pops each eligible order, reads its status on a newly opened connection, and runs `execute_trade_db()` on another connection. Settlement writes the trade, updates order status and wallet/portfolio, reads the new balance, queues a balance notification, and commits. `app/db_init.py` supplies the real schema and connection settings throughout.

Each trial checks every order ID and completed status, the trade count and fill values, every wallet balance and reservation, holdings, and empty triggered heaps. It then restores the original heap entries and replays the tick. The status check rejects those stale entries and the database and message counts are verified again. The trades table has no order ID, so the suite checks trade cardinality and values alongside per-order state and per-wallet accounting. This exercises sequential replay. Concurrent fills and the cancellation race are outside this baseline.

Separate probes through the REST handler reproduced two reservation defects on `master`. A quantity-2 buy at $100 leaves $100 locked after filling, for both limit and stop-loss orders. When a seller has reservations on two symbols, settling one symbol can reduce the other symbol's `locked_tokens` from 1 to 0 while its order remains active. The timed fixtures use unit quantities and one symbol per wallet so they can pass the accounting checks. Stop-limit behavior, market orders, placement throughput, existing database histories, and multiple concurrent ticks are outside the workload.

## Bottlenecks and priorities

At 10,000 mixed orders the median was 686.6 orders/s on ext4 and 4,429.6 on tmpfs. The ext4 commit alone took 1.03 ms/order, 78% of that instrumented tick. On tmpfs the active check took 75.2 µs/order and the two connection opens accounted for 41.2 µs/order across the active-check and settlement calls. Heap pops stay small relative to both. The notification comparison measures local dispatch and leaves real client latency unquantified.

Before changing transaction boundaries, add regression coverage for the two reservation defects and define the expected cancellation and replay behavior.

1. Reduce commits on the matching path. Benchmark bounded batches of fills in one transaction with a rollback and retry policy. Queue completion and balance notifications after a successful commit. Compare journal and durability settings on the deployment storage.
2. Reuse a SQLite connection across a tick or batch and fold the active-state check into the settlement transaction. Use a guarded status transition to distinguish an active order from a stale heap entry. Re-run cancellation and replay tests.
3. Measure tick latency and notification delivery with real WebSocket clients and slow receivers. The matching path runs synchronous SQLite operations on the event loop, so measure loop stalls under concurrent traffic before choosing a worker or a dispatch change.

## Reproduction

Run from the repository root with Python 3.12 and the repository's dependencies installed:

```bash
python -m pip install -r requirements.txt
python -m benchmarks.check_settlement
python -m benchmarks.order_execution --db-dir /tmp --output /tmp/crypsim-tmpfs.json
python -m benchmarks.order_execution --workloads mixed --sizes 100 1000 10000 --asgi-sizes --output /tmp/crypsim-ext4.json
```

The first measured command assumes `/tmp` is backed by tmpfs. The second uses the current directory for database storage, which was ext4 in the measurement environment. Check the mount types when reproducing. Choose new JSON output paths for repeat runs. `--profile-repeats`, `--repeats`, `--sizes`, `--workloads`, and `--asgi-sizes` control the workload matrix. Every trial redirects the application database path to a new temporary directory, then removes that directory. The scripts never launch the server or open the configured application database.

Environment: CPython 3.12.14, SQLite 3.53.1, FastAPI 0.141.1, Starlette 1.6.0, and Pydantic 2.13.4. Debian 13 cloud VM, Linux-6.18.57-x86_64-with-glibc2.41, AMD EPYC 9V74, 9 visible logical CPUs, and 9.73 GiB visible RAM. SQLite used the stock application settings: `journal_mode=delete`, `synchronous=FULL` (2), 4 KiB pages, and foreign-key enforcement off.

The timed path uses one Python process and no competing application clients or writers. This is a single-tick backlog test on fresh files, with warm filesystem caches after seeding and heap recovery. The tmpfs figures quantify the engine and SQLite path on a memory-backed filesystem. The ext4 figures include that VM volume's I/O and sync behavior. Neither storage environment represents a measured Render deployment. Absolute throughput and commit cost are host-specific. The raw per-run outputs are in [baseline-results.json](baseline-results.json).

## November 30 settlement revalidation

Validated `master` at `e4dbc09bd667388167d3af6d64e0577121d11483` using the REST placement handler and the production price-tick matching and settlement functions. The checks ran on CPython 3.12.14 and SQLite 3.53.1. Every case used a new disposable database. All three bulk benchmark fixtures still matched the REST handler.

The requested scenarios passed 23 exact state comparisons, including placement, intermediate fills, final settlement, and final-tick replay. In this table, each value is **expected = actual**. Holdings show **available quantity / locked tokens**. Trades show **quantity × unit price = stored total**.

| Case and checkpoint | Cash / locked USD | Holdings | Order status | Trades |
| --- | --- | --- | --- | --- |
| Limit buy, 2 at $100 | $800 / $0 | BTC 2 / 0 | #1 completed | BTC 2 × $100 = $200 |
| Stop buy, 3 reserved at $100 and filled at $120 | $640 / $0 | BTC 3 / 0 | #1 completed | BTC 3 × $120 = $360 |
| Limit buy, 2 reserved at $120 and filled at $90 | $820 / $0 | BTC 2 / 0 | #1 completed | BTC 2 × $90 = $180 |
| Two-symbol sell, BTC filled first | $1,220 / $0 | BTC 3 / 0, ETH 4 / 3 | #1 completed, #2 active | BTC 2 × $110 = $220 |
| Two-symbol sell, both filled | $1,340 / $0 | BTC 3 / 0, ETH 4 / 0 | #1 and #2 completed | BTC $220, ETH 3 × $40 = $120 |
| Same wallet, limit filled and stop pending | $820 / $360 | BTC 3 / 0 | #1 completed, #2 active | BTC 2 × $90 = $180 |
| Same wallet, both buys filled | $460 / $0 | BTC 6 / 0 | #1 and #2 completed | BTC $180, BTC 3 × $120 = $360 |
| Single-unit buy at $100 | $900 / $0 | BTC 1 / 0 | #1 completed | BTC 1 × $100 = $100 |
| Single-unit sell at $100 | $1,100 / $0 | BTC 4 / 0 | #1 completed | BTC 1 × $100 = $100 |

**Failed regression: a stop-buy price gap can overdraw the wallet.** With $200 cash and no BTC, the REST handler accepts a buy for 2 BTC at a $100 stop, leaving $200 cash and $200 locked. A $125 tick completes the order for $250, leaves **−$50 cash** and **$0 locked**, credits **2 BTC / 0 locked tokens**, and records **one trade for 2 BTC at $125 per unit, $250 total**. The expected invariant is a cash balance of at least $0. The check leaves the choice of rejection, cancellation, or other handling to application policy.

The same reproduction on the original baseline commit also left cash at −$50, with $100 still locked. Placement checks the reservation at the stop price. Settlement debits the higher tick price without rechecking cash. The reservation fix releases the full $200 as intended, while the overdraft persists.

The correctness gate failed, so the performance suite was held. The tables above this section are historical measurements from November 29. The updated commit has no measured throughput, percentage differences, or component profile. The earlier ext4 result still identifies commit time as the dominant measured cost on the earlier commit.

Run `python -m benchmarks.check_settlement` to reproduce. It prints exact expected and actual SQLite values and exits with status 1 on the failing invariant. The full captured output is in [settlement-regression-results.json](settlement-regression-results.json).
