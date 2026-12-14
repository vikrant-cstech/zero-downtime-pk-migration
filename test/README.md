# Testing the design

This folder runs the migration from [DESIGN.md](../DESIGN.md) for real, against PostgreSQL 16, while a fake application reads and writes nonstop. It then checks that no request failed and no data was lost.

Latest results: **[RESULTS.md](RESULTS.md)**

## What is tested

| File | What it does |
|---|---|
| `schema.sql` | The "before" schema: `orders` with a BIGINT PK, and 3 child tables with FKs to it |
| `migration.py` | Every phase from the design doc (0 to 7) as code, using the same SQL |
| `load.py` | A fake app: N threads creating, updating, reading and deleting orders. Each request is one transaction with **no retries**, so any error counts as a dropped write. It switches from integer ids to UUIDs when Phase 5 flips the "feature flag" |
| `run_test.py` | Seeds the data, starts the app, runs all phases, then verifies the result and writes `RESULTS.md` |
| `test_units.py` | Focused checks of the UUIDv7 function, the guard and sync triggers, and the Phase 6 rollback |

Fault injection built into `run_test.py`:

- **Phase 2:** the backfill is stopped after 5 batches, as if the process crashed, and resumed from its checkpoint.
- **Phase 6:** a slow reader holds a lock on `orders` for 2.5 s right before the PK swap. The swap must back off and retry, not stall the app.

## How to run

Start a throwaway PostgreSQL 16 (port 55432, localhost only):

```powershell
docker run -d --name pkmig-pg16 -e POSTGRES_PASSWORD=postgres -p 127.0.0.1:55432:5432 postgres:16 -c shared_buffers=512MB -c max_wal_size=4GB -c deadlock_timeout=200ms -c log_lock_waits=on -c max_connections=200
```

Install the driver:

```powershell
python -m venv .venv; .venv\Scripts\python -m pip install -r requirements.txt
```

Run the end-to-end test (1M orders takes about 7 minutes):

```powershell
.venv\Scripts\python run_test.py --orders 1000000 --workers 12
```

Run the focused tests:

```powershell
.venv\Scripts\python test_units.py
```

Remove the database when done:

```powershell
docker rm -f pkmig-pg16
```

## What the tests do **not** cover

- **Scale.** The test uses 1M orders, not 500M. Lock hold times don't depend on table size (the locked steps only change the catalog), but backfill time, WAL volume and index build time do. Those are estimated in DESIGN.md §8.
- **Replicas.** There are no streaming replicas, so the replica-lag throttle always reads 0.
- **Outside systems.** CDC (Debezium), caches and search are described in the doc but not simulated.
- **Tools that aren't installed here:** `pg_repack`, and the `pg_stat_statements` audit.
