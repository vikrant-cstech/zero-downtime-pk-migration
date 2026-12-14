# Design Doc: Zero-Downtime Primary Key Migration (BIGINT → UUID) on a 500M-Row Table

| | |
|---|---|
| **Status** | Proposed |
| **Challenge** | #1: Zero-Downtime PK Migration |
| **Scope** | Change `orders.id BIGINT` (sequence) to `orders.uuid UUID` as the primary key, including every table that references it |
| **Hard constraints** | No write is rejected or lost because of the migration, and no statement holds a write-blocking lock on the table for longer than a few hundred milliseconds |

---

## 1. Summary

We change the primary key of a 500M-row PostgreSQL table from a sequential `BIGINT` to a `UUID` using the **expand → migrate → contract** pattern. Every slow step (backfill, index build, constraint checks) runs online. It either holds no lock that blocks writes, or it holds row locks on a small batch for about 100 ms. Every step that needs an `ACCESS EXCLUSIVE` lock changes only the catalog, finishes in milliseconds, and is wrapped in a short `lock_timeout` with retries. If such a step cannot get its lock quickly, it gives up and lets traffic through instead of making writes wait behind it.

The PK swap itself is one transaction that changes only metadata, because every expensive prerequisite is already in place by then:

- a `UNIQUE` index on `uuid`, built `CONCURRENTLY`
- `NOT NULL` on `uuid`, proven through a `CHECK` constraint validated online
- child-table `order_uuid` columns, already backfilled and indexed
- a spare unique index on the old `id`, so the swap can be reversed

We use **UUIDv7** (time-ordered) rather than UUIDv4. With v4, every insert lands at a random place in the B-tree, which causes page splits, full-page-image WAL bloat and cache misses. v7 values arrive in roughly increasing order, so they behave much like the old sequence.

---

## 2. Context and assumptions

The challenge allows any stack. These are the assumptions behind the numbers below. Section 12 covers what changes on MySQL.

| Item | Assumption |
|---|---|
| Database | PostgreSQL 16 (self-managed or RDS/Aurora), 1 primary with 2 streaming replicas |
| Table | `orders(id BIGINT PK DEFAULT nextval(...), created_at TIMESTAMPTZ NOT NULL, …)`, 500M rows, average tuple about 300 B, heap about 150 GB |
| Referencing tables | `order_items`, `payments`, `shipments` hold `order_id BIGINT REFERENCES orders(id)`, about 2B rows in total |
| Traffic | Peak about 3k writes/s and 20k reads/s on `orders`, 24/7 with no maintenance window |
| Infra | PgBouncer (transaction pooling), Debezium CDC to Kafka (search index, warehouse), Redis cache keyed by order id |
| App | Several services, deployed with feature flags. Public API currently exposes integer ids |

### Why the obvious approach fails

```sql
ALTER TABLE orders ADD COLUMN uuid uuid NOT NULL DEFAULT gen_random_uuid();  -- volatile default: full table rewrite
ALTER TABLE orders DROP CONSTRAINT orders_pkey, ADD PRIMARY KEY (uuid);      -- full scan plus index build
```

Both statements hold an `ACCESS EXCLUSIVE` lock while they rewrite or scan 150 GB, which means hours of complete read and write outage. Even a statement that only needs the lock for a millisecond can cause an outage. If it waits in the lock queue behind one long-running transaction, every query that arrives after it queues behind it too. Most "online migration" incidents come from this queueing.

---

## 3. Goals and non-goals

**Goals**

1. `orders.uuid` becomes the primary key, and every foreign key points at it.
2. Zero writes are dropped. No `INSERT`/`UPDATE`/`DELETE` fails because of the migration.
3. No write-blocking lock is held for more than the `lock_timeout` budget (200 ms). In practice locks are held for about 10 ms.
4. Every phase until the final cleanup can be reversed with a metadata-only operation.
5. Existing integer ids keep resolving during a deprecation window, for API clients, caches and CDC consumers.

**Non-goals**

- Reclaiming disk space during the migration. That is done afterwards with `pg_repack` (Phase 7).
- Changing how the table is sharded or partitioned.
- Hiding creation time. UUIDv7 encodes a millisecond timestamp (see §11).

> **Is the PK swap needed at all?** If the real goal is non-guessable public ids, it is enough to stop after Phase 5: keep `BIGINT` as the internal PK and expose `uuid` as a unique public id. That is cheaper and keeps narrow 8-byte FKs. This doc assumes the PK itself must change, for example to merge with another system that generates its own ids, or to let clients generate ids offline.

---

## 4. Design at a glance

```mermaid
flowchart LR
    P0["Phase 0<br/>Prep and guard rails"] --> P1["Phase 1<br/>Expand: add uuid column,<br/>default and guard trigger"]
    P1 --> P2["Phase 2<br/>Backfill orders.uuid<br/>(batched, throttled)"]
    P2 --> P3["Phase 3<br/>UNIQUE index CONCURRENTLY<br/>and NOT NULL via CHECK"]
    P3 --> P4["Phase 4<br/>Child tables: order_uuid,<br/>sync trigger, backfill, index"]
    P4 --> P5["Phase 5<br/>App, cache and CDC cutover<br/>(feature flags)"]
    P5 --> P6["Phase 6<br/>PK swap<br/>(one metadata-only txn)"]
    P6 --> P7["Phase 7<br/>Contract: drop legacy<br/>columns, pg_repack"]

    style P6 fill:#ffe9a8,stroke:#b38f00
    style P7 fill:#f8c4c4,stroke:#a33
```

Phases 0 to 6 can each be reversed cheaply. Phase 7 is the only point of no return, and it runs only after a bake period of several weeks.

### Schema state after each phase

| After phase | `orders` | Child tables | Source of truth for writes |
|---|---|---|---|
| 0 | PK `id` | FK `order_id → orders.id` | `id` |
| 1 | `+ uuid` (nullable, default v7, guard trigger) | unchanged | `id` (new rows also get `uuid`) |
| 2 | every row has `uuid` | unchanged | `id` |
| 3 | `UNIQUE(uuid)`, `uuid NOT NULL`, `UNIQUE(id)` spare index | unchanged | `id` |
| 4 | same | `+ order_uuid` (synced, backfilled, indexed) | `id`, mirrored to `uuid` |
| 5 | same | same | **`uuid`**, mirrored back to `id` |
| 6 | **PK `uuid`**, `UNIQUE(id)` | **FK `order_uuid → orders.uuid`** | `uuid` |
| 7 | `id` removed or kept as `legacy_id` | `order_id` dropped | `uuid` |

---

## 5. Lock budget: the zero-downtime rule

Every DDL statement in this plan runs through one wrapper:

```sql
SET lock_timeout      = '200ms'; -- give up quickly instead of queueing traffic behind us
SET statement_timeout = '5s';    -- metadata-only DDL should never get close to this
-- run the DDL; on lock_not_available (55P03), retry with jittered backoff, up to ~100 times
```

**Why 200 ms and not 1 s.** While our `ACCESS EXCLUSIVE` request waits in the lock queue, every app query on that table queues behind it, so each failed attempt stalls the app for up to `lock_timeout`. The first load test used 1 s. The `ADD COLUMN` needed 6 attempts on a busy table, which showed up as repeated stalls of about 1 s in app write latency. A short timeout with more retries turns that into a few pauses of at most 200 ms.

A pre-flight check refuses to start if any transaction on the table has been open longer than 30 s. That transaction would make us wait the full `lock_timeout` on every attempt, and app queries would queue behind us each time:

```sql
SELECT pid, now() - xact_start AS age, state, left(query, 80)
FROM   pg_stat_activity
WHERE  xact_start < now() - interval '30 seconds'
  AND  backend_type = 'client backend';
```

**App-side invariant:** the app's `statement_timeout` (5 s) is larger than the DDL `lock_timeout` (200 ms) plus the DDL run time (about 10 ms). In the worst case an app write waits about 200 ms, then either runs or sees our DDL give up. It never times out. That is what "zero writes dropped" means here.

### Multi-table DDL: never let the app lose a deadlock

*Found by the load test (see [test/RESULTS.md](test/RESULTS.md)).* A DDL step that touches one table waits on one lock while holding none, so it can never be part of a deadlock. The PK swap touches four tables. Written naively, it locks `order_items`, then waits for `orders`. Meanwhile an app transaction that holds `orders` (it just inserted an order) waits for `order_items` (to insert the order's items). That is a deadlock cycle. PostgreSQL breaks it by aborting **whichever process runs the deadlock check first**, and that can be the app's transaction, which means a dropped write.

The rule for any DDL that locks more than one table:

1. Take **every** lock up front with a single `LOCK TABLE orders, order_items, payments, shipments IN ACCESS EXCLUSIVE MODE`.
2. Cap the total wait of that one statement (`lock_timeout` and `statement_timeout`) **below the server's `deadlock_timeout`**: for example 150 ms against a 200 ms `deadlock_timeout`, or 500 ms against the default 1 s.

If the locks can't all be taken in time, the migration backs off before any app process has waited long enough to run a deadlock check. The cycle dissolves without a victim, and the migration simply retries. In the test, the swap retried 4 to 6 times while a slow reader held `orders`, then held all four locks for 9 to 33 ms. The app saw zero errors.

### Every lock this plan takes

| Step | Statement | Lock on `orders` | Blocks writes? | Held for |
|---|---|---|---|---|
| 1 | `ADD COLUMN uuid uuid` (nullable, no default) | ACCESS EXCLUSIVE | yes, briefly | ms (catalog only) |
| 1 | `ALTER COLUMN uuid SET DEFAULT uuid_v7()` | ACCESS EXCLUSIVE | yes, briefly | ms (catalog only, applies to future rows) |
| 1 | `CREATE TRIGGER orders_uuid_guard` | SHARE ROW EXCLUSIVE | yes, briefly | ms |
| 2 | backfill `UPDATE` of a batch of ≤20k rows | ROW EXCLUSIVE + row locks | only the rows in that batch | about 100 ms per batch |
| 3 | `CREATE UNIQUE INDEX CONCURRENTLY` | SHARE UPDATE EXCLUSIVE | **no** | hours |
| 3 | `ADD CONSTRAINT … CHECK (uuid IS NOT NULL) NOT VALID` | ACCESS EXCLUSIVE | yes, briefly | ms |
| 3 | `VALIDATE CONSTRAINT` | SHARE UPDATE EXCLUSIVE | **no** | one table scan |
| 3 | `ALTER COLUMN uuid SET NOT NULL` (scan skipped thanks to the valid CHECK) | ACCESS EXCLUSIVE | yes, briefly | ms |
| 4 | `ADD COLUMN`, `CREATE TRIGGER` on children | ACCESS EXCLUSIVE / SHARE ROW EXCL. on the child | yes, briefly | ms |
| 4 | `CREATE INDEX CONCURRENTLY` on children | SHARE UPDATE EXCLUSIVE | **no** | hours |
| 6 | `LOCK TABLE` all four (150 ms budget), drop old FKs, swap PK `USING INDEX`, add new FKs `NOT VALID` | ACCESS EXCLUSIVE on `orders` and children | yes, briefly | about 10 to 50 ms total |
| 6 | `VALIDATE CONSTRAINT` on new FKs | SHARE UPDATE EXCL. (child), ROW SHARE (`orders`) | **no** | one scan per child |

No step scans or rewrites the table while holding a lock that blocks writes.

---

## 6. Detailed plan

### Phase 0: Preparation and guard rails

1. **Inventory everything that touches `orders.id`:** FKs (`pg_constraint`), views, functions, triggers, CDC connectors, ETL jobs, cache keys, search documents, BI dashboards, and public API contracts.
2. **Find writes that break when a column is added.** `INSERT INTO orders VALUES (...)` without a column list, and `COPY orders FROM` without a column list, both start failing once the column count changes. Search `pg_stat_statements` and the codebase and fix them **before** Phase 1:
   ```sql
   SELECT query FROM pg_stat_statements
   WHERE  query ILIKE 'insert into orders values%' OR query ILIKE 'copy orders from%';
   ```
3. **Capacity check** (see §8): about 400 GB of extra WAL archive, about 40 GB of extra disk for indexes, and short-lived heap bloat.
4. **Tune autovacuum on the table for the backfill.** Every `UPDATE` leaves a dead tuple:
   ```sql
   ALTER TABLE orders SET (autovacuum_vacuum_scale_factor = 0,
                           autovacuum_vacuum_threshold   = 5000000,
                           autovacuum_vacuum_cost_limit  = 2000);
   ```
5. **Create the UUIDv7 generator.** PostgreSQL 18 has a built-in `uuidv7()`. On 16 we use a SQL function that builds a version 7 UUID from a timestamp and random bits:
   ```sql
   CREATE OR REPLACE FUNCTION uuid_v7(ts timestamptz DEFAULT clock_timestamp())
   RETURNS uuid LANGUAGE sql VOLATILE PARALLEL SAFE AS $$
     SELECT encode(
              set_bit(set_bit(
                overlay(uuid_send(gen_random_uuid())
                        PLACING substring(int8send((extract(epoch FROM ts) * 1000)::bigint) FROM 3)
                        FROM 1 FOR 6),           -- bytes 1-6 hold the 48-bit Unix time in ms
              52, 1), 53, 1),                    -- version nibble 0100 -> 0111 (v7)
            'hex')::uuid;
   $$;
   ```
6. **Create migration bookkeeping**, a resumable checkpoint and a kill switch:
   ```sql
   CREATE TABLE migration_checkpoint (
     name          text PRIMARY KEY,
     last_id       bigint NOT NULL,
     target_max_id bigint,
     paused        boolean NOT NULL DEFAULT false,
     updated_at    timestamptz NOT NULL DEFAULT now()
   );
   ```
7. **Rehearse** the whole runbook on a restored production snapshot with replayed traffic (§10).

### Phase 1: Expand (add the column, default and guard trigger)

```sql
-- run through the lock-budget wrapper (§5)
BEGIN;
SET LOCAL lock_timeout = '200ms';
ALTER TABLE orders ADD COLUMN uuid uuid;                         -- nullable, no default: catalog-only
ALTER TABLE orders ALTER COLUMN uuid SET DEFAULT uuid_v7();      -- applies to new rows only
COMMIT;
```

From this moment every new row gets a UUID. The backfill only has to cover rows that existed before this commit.

Next we add a **guard trigger**. It does two jobs:

```sql
CREATE OR REPLACE FUNCTION orders_uuid_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'UPDATE' AND OLD.uuid IS NOT NULL AND NEW.uuid IS DISTINCT FROM OLD.uuid THEN
    RAISE EXCEPTION 'orders.uuid is immutable (id=%)', OLD.id;
  END IF;
  IF NEW.uuid IS NULL THEN                       -- self-heal: explicit NULLs, and old rows touched by the app
    NEW.uuid := uuid_v7(NEW.created_at);
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER orders_uuid_guard
  BEFORE INSERT OR UPDATE ON orders
  FOR EACH ROW EXECUTE FUNCTION orders_uuid_guard();
```

1. **Immutability.** Once assigned, a UUID never changes. Anything else would break the FK mirroring in Phase 4.
2. **Self-healing.** Any old row the app updates gets a UUID on the spot. This also means the `NOT NULL` CHECK added in Phase 3 can never reject an app write, because `BEFORE` triggers run before constraint checks. Without the trigger, adding the CHECK while a single un-backfilled row remained would make every app `UPDATE` of that row fail, which is exactly a dropped write.

Finally we record the backfill boundary. This must run **after** the commit above. Any transaction that inserted rows before Phase 1 held a lock that conflicted with our `ACCESS EXCLUSIVE`, so it has already committed. Every row that still needs a backfill therefore has `id <= max(id)` as read now:

```sql
INSERT INTO migration_checkpoint (name, last_id, target_max_id)
SELECT 'orders_uuid', min(id) - 1, max(id) FROM orders;    -- both are index-only lookups on the PK
```

### Phase 2: Backfill `orders.uuid`

We derive each UUID from the row's `created_at` (`uuid_v7(created_at)`). Old and new UUIDs then sort in the same order as the data was created, so the future PK index and any range scans on it stay compact.

**The batch statement never waits on app locks:**

```sql
WITH batch AS (
  SELECT id
  FROM   orders
  WHERE  id > $1 AND id <= $2
    AND  uuid IS NULL
  ORDER  BY id
  FOR UPDATE SKIP LOCKED              -- never wait on a row the app is writing
)
UPDATE orders o
SET    uuid = uuid_v7(o.created_at)
FROM   batch
WHERE  o.id = batch.id;
```

- `SKIP LOCKED` means the backfill never waits on app transactions, so it can never be part of a deadlock and can never cause an app transaction to be aborted. Skipped rows are picked up by the sweep in Phase 3. In practice the guard trigger has usually already filled them, since being locked means the app was updating them.
- App transactions can wait on a backfill batch, but only for that batch's duration (target 200 ms, hard cap `statement_timeout = 2s`, below the app's 5 s). A batch that hits the cap rolls back and is retried smaller. The cap does not cover the commit's WAL flush, which is one reason for the WAL budget below.
- The column is **not indexed yet**. The backfill does no index maintenance, and updates can be HOT (heap-only tuple) whenever the page has room. This is why the unique index is built after the backfill.

**Adaptive, resumable driver** (Python/psycopg 3, about 70 lines):

```python
import time
import psycopg
from psycopg import errors

BACKFILL_SQL = """
WITH batch AS (
  SELECT id FROM orders
  WHERE id > %s AND id <= %s AND uuid IS NULL
  ORDER BY id FOR UPDATE SKIP LOCKED
)
UPDATE orders o SET uuid = uuid_v7(o.created_at) FROM batch WHERE o.id = batch.id
"""

BATCH_MIN, BATCH_MAX = 1_000, 20_000
TARGET_BATCH_MS = 200          # grow the batch while under this, shrink when over
MAX_REPLICA_LAG_S = 5          # protect read replicas
MAX_WAL_MB_PER_S = 20          # WAL budget for the whole server, app included (~1.7 TB/day)
PAUSE_BETWEEN_S = 0.05         # leave the primary some breathing room


def replica_lag_seconds(conn) -> float:
    (lag,) = conn.execute(
        "SELECT COALESCE(MAX(EXTRACT(EPOCH FROM replay_lag)), 0) FROM pg_stat_replication"
    ).fetchone()
    return float(lag)


def wal_bytes(conn) -> int:
    (lsn,) = conn.execute("SELECT pg_current_wal_lsn() - '0/0'::pg_lsn").fetchone()
    return int(lsn)


def run(dsn: str, name: str = "orders_uuid") -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        batch = 5_000
        while True:
            lo, hi_water, paused = conn.execute(
                "SELECT last_id, target_max_id, paused FROM migration_checkpoint WHERE name = %s",
                (name,),
            ).fetchone()
            if lo >= hi_water:
                break
            if paused:                                     # operator kill switch
                time.sleep(5)
                continue
            if replica_lag_seconds(conn) > MAX_REPLICA_LAG_S:
                batch = max(BATCH_MIN, batch // 2)
                time.sleep(2)
                continue

            hi = min(lo + batch, hi_water)
            wal_before = wal_bytes(conn)
            started = time.monotonic()
            try:
                with conn.transaction():                   # batch and checkpoint commit together
                    conn.execute("SET LOCAL statement_timeout = '2s'")   # below the app's 5 s
                    conn.execute(BACKFILL_SQL, (lo, hi))
                    conn.execute(
                        "UPDATE migration_checkpoint SET last_id = %s, updated_at = now() WHERE name = %s",
                        (hi, name),
                    )
            except errors.QueryCanceled:                   # rolled back, checkpoint unchanged
                batch = max(BATCH_MIN, batch // 4)
                time.sleep(1)
                continue
            elapsed_s = time.monotonic() - started

            # AIMD: grow slowly while healthy, back off hard when slow
            if elapsed_s * 1000 < TARGET_BATCH_MS:
                batch = min(BATCH_MAX, int(batch * 1.25))
            else:
                batch = max(BATCH_MIN, batch // 2)

            # WAL budget: app commits wait on the same WAL flushes, so pace the WAL rate
            wal_mb = (wal_bytes(conn) - wal_before) / 1e6
            time.sleep(max(PAUSE_BETWEEN_S, wal_mb / MAX_WAL_MB_PER_S - elapsed_s))
```

Operational properties:

- **Crash-safe and resumable.** The checkpoint commits in the same transaction as the batch, so a killed process restarts exactly where it stopped, with no gaps and no double work.
- **Self-throttling.** It backs off on replica lag and on slow batches, and paces itself to a WAL budget (see the lesson in §9). It can be paused instantly with `UPDATE migration_checkpoint SET paused = true`.
- **Ranges are by `id`**, not `OFFSET`. Every batch is a PK range scan whatever its position in the table. Gaps in the sequence only make some batches smaller.
- At a sustained 20k rows/s, the 500M rows take about 7 hours. In practice the WAL budget is the limit: 150 to 300 GB of WAL at 20 MB/s is 2 to 4 hours of pure WAL time, spread over 1 to 2 days with throttling at peak. Raise the budget off-peak if the disks and replicas have headroom.

### Phase 3: Unique index and NOT NULL

**3a. Build the unique index online.**

```sql
SET maintenance_work_mem = '4GB';
CREATE UNIQUE INDEX CONCURRENTLY orders_uuid_key ON orders (uuid);
```

If the build fails (for example it is cancelled), it leaves an `INVALID` index behind. We check `pg_index.indisvalid`, `DROP INDEX CONCURRENTLY` it, and retry. A uniqueness violation is practically impossible: v7 has 74 random bits per millisecond. If one did happen, the build would fail loudly and nothing would be corrupted.

**3b. Sweep stragglers using the new index.** PostgreSQL B-trees index NULLs, so this query is an index scan, not a 150 GB table scan:

```sql
SELECT count(*) FROM orders WHERE uuid IS NULL;        -- expected: 0, or a handful of SKIP LOCKED rows
UPDATE orders SET uuid = uuid_v7(created_at) WHERE uuid IS NULL;   -- small, uses the index
```

**3c. Make NOT NULL official without a locked scan.** `ALTER COLUMN … SET NOT NULL` normally scans the whole table under `ACCESS EXCLUSIVE`. Since PostgreSQL 12 it skips that scan when a **validated** `CHECK (col IS NOT NULL)` already exists:

```sql
ALTER TABLE orders ADD CONSTRAINT orders_uuid_not_null CHECK (uuid IS NOT NULL) NOT VALID;  -- ms
ALTER TABLE orders VALIDATE CONSTRAINT orders_uuid_not_null;    -- full scan, does NOT block writes
ALTER TABLE orders ALTER COLUMN uuid SET NOT NULL;               -- ms, scan skipped
ALTER TABLE orders DROP CONSTRAINT orders_uuid_not_null;         -- ms, now redundant
```

This step is required. Phase 6 uses `ADD PRIMARY KEY USING INDEX`, which needs the column to already be `NOT NULL`. Otherwise PostgreSQL would quietly run the locked scan itself.

**3d. Build the spare index for the old id.** Dropping `orders_pkey` in Phase 6 also drops its index. Building a replacement now keeps legacy lookups by `id` fast after the swap, and makes rolling back Phase 6 a metadata-only operation:

```sql
CREATE UNIQUE INDEX CONCURRENTLY orders_id_key ON orders (id);
```

### Phase 4: Child tables

For each referencing table (`order_items` is the example):

**4a. Add the mirror column and a two-way sync trigger.**

```sql
ALTER TABLE order_items ADD COLUMN order_uuid uuid;      -- catalog-only

CREATE OR REPLACE FUNCTION order_items_sync_order_ref() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.order_uuid IS NULL AND NEW.order_id IS NOT NULL THEN        -- legacy writer
      SELECT o.uuid INTO NEW.order_uuid FROM orders o WHERE o.id = NEW.order_id;
    ELSIF NEW.order_id IS NULL AND NEW.order_uuid IS NOT NULL THEN     -- new writer (Phase 5+)
      SELECT o.id INTO NEW.order_id FROM orders o WHERE o.uuid = NEW.order_uuid;
    END IF;
  ELSE  -- UPDATE: whichever side the writer changed wins, the other side follows
    IF NEW.order_id IS DISTINCT FROM OLD.order_id
       AND NEW.order_uuid IS NOT DISTINCT FROM OLD.order_uuid THEN
      SELECT o.uuid INTO NEW.order_uuid FROM orders o WHERE o.id = NEW.order_id;
    ELSIF NEW.order_uuid IS DISTINCT FROM OLD.order_uuid
       AND NEW.order_id IS NOT DISTINCT FROM OLD.order_id
       AND OLD.order_uuid IS NOT NULL THEN                            -- skip the backfill's NULL -> value
      SELECT o.id INTO NEW.order_id FROM orders o WHERE o.uuid = NEW.order_uuid;
    ELSIF NEW.order_uuid IS NULL AND NEW.order_id IS NOT NULL THEN     -- self-heal un-backfilled rows
      SELECT o.uuid INTO NEW.order_uuid FROM orders o WHERE o.id = NEW.order_id;
    END IF;
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER order_items_sync_order_ref
  BEFORE INSERT OR UPDATE ON order_items
  FOR EACH ROW EXECUTE FUNCTION order_items_sync_order_ref();
```

The trigger costs one PK lookup per child write (about 50 µs). Phase 4 starts only after Phase 3, so `orders.uuid` is fully populated and indexed in both directions by the time the trigger runs.

**4b. Backfill** with the same driver as Phase 2, ranged by the child's own PK:

```sql
WITH batch AS (
  SELECT id, order_id FROM order_items
  WHERE  id > $1 AND id <= $2 AND order_uuid IS NULL
  ORDER  BY id FOR UPDATE SKIP LOCKED
)
UPDATE order_items c
SET    order_uuid = o.uuid
FROM   batch b JOIN orders o ON o.id = b.order_id
WHERE  c.id = b.id;
```

**4c. Index the column and set NOT NULL.** We use the same CHECK, VALIDATE and SET NOT NULL pattern as 3c, but only if `order_id` was `NOT NULL`:

```sql
CREATE INDEX CONCURRENTLY order_items_order_uuid_idx ON order_items (order_uuid);
```

The index serves FK checks on parent delete/update and joins. Without it, every `DELETE FROM orders` would scan `order_items`.

**4d. Check consistency** in batches, before relying on the data:

```sql
SELECT count(*)
FROM   order_items c JOIN orders o ON o.id = c.order_id
WHERE  c.id > $1 AND c.id <= $2
  AND  c.order_uuid IS DISTINCT FROM o.uuid;            -- must be 0 in every range
```

At about 2B child rows and 20k rows/s, Phase 4 is the longest stage, about 28 hours of active backfill. It can run on several child tables in parallel if replica lag allows.

> We deliberately do **not** add the new FKs in Phase 4. They would depend on `orders_uuid_key` before that index is promoted with `ADD PRIMARY KEY USING INDEX` in Phase 6, which tangles the dependency graph and makes rollback harder. Creating the FKs inside the swap transaction keeps both directions of the swap simple. It costs nothing in integrity: the old FKs stay enforced until the same instant.

### Phase 5: Application, cache and CDC cutover

This is the riskiest phase in terms of logic, even though the database does nothing new. Each step is behind a feature flag and rolled out by percentage.

| Step | Change | Verification |
|---|---|---|
| 5a | ORM models expose `uuid`. API responses return `id` **and** `uuid` | contract tests |
| 5b | Read paths accept either id: `GET /orders/{uuid}` and the legacy `GET /orders/{int}` (served by `orders_id_key`) | shadow-read comparison, mismatch alert |
| 5c | Writers set `order_uuid` on child rows (the trigger back-fills `order_id`) | 4d consistency query stays at 0 |
| 5d | Cache: write under a new key namespace `order:u:{uuid}`, read new then old, let the old keys expire | hit-rate dashboard |
| 5e | CDC: Debezium sends the new column automatically (schema registry: optional field, backward-compatible). Consumers (search, warehouse) switch their entity key to `uuid` | consumer lag, document count parity |
| 5f | Pagination: cursors move from `ORDER BY id` to `ORDER BY uuid` (v7 is time-ordered), old cursor tokens still decoded | API tests |
| 5g | Clients that can generate ids may now generate UUIDv7 before inserting (idempotent retries, offline creation) | — |

**CDC must be switched before Phase 6.** Logical decoding uses the table's *replica identity*, which by default is the PK. When the PK changes, the key in every change event changes from `id` to `uuid`. Consumers that still use `id` as their key would see deletes and updates for keys they don't recognise. Exit criterion for Phase 5: every consumer uses `uuid` as its key.

### Phase 6: PK swap

The swap is a single, short transaction that only changes metadata. Its preconditions are checked by the runbook and abort the swap if any fails:

- [ ] `orders.uuid` is `NOT NULL`, and `orders_uuid_key` is valid and unique
- [ ] `orders_id_key` is valid (needed for legacy lookups and rollback)
- [ ] Every child `order_uuid` is backfilled, indexed, and the 4d check reports 0
- [ ] Every CDC consumer and cache uses `uuid`
- [ ] No transaction on `orders` or its children has been open more than 30 s

```sql
BEGIN;
-- 0. Take every lock first, with a total wait budget below deadlock_timeout (see §5).
--    On timeout: ROLLBACK, sleep with jitter, retry.
SET LOCAL lock_timeout      = '150ms';
SET LOCAL statement_timeout = '150ms';
LOCK TABLE orders, order_items, payments, shipments IN ACCESS EXCLUSIVE MODE;
SET LOCAL statement_timeout = '5s';

-- 1. Drop the old FKs. They depend on orders_pkey's index
ALTER TABLE order_items DROP CONSTRAINT order_items_order_id_fkey;
ALTER TABLE payments    DROP CONSTRAINT payments_order_id_fkey;
ALTER TABLE shipments   DROP CONSTRAINT shipments_order_id_fkey;

-- 2. Swap the PK: the existing unique index becomes the PK index. No build, no scan
ALTER TABLE orders DROP CONSTRAINT orders_pkey;
ALTER TABLE orders ADD CONSTRAINT orders_pkey PRIMARY KEY USING INDEX orders_uuid_key;

-- 3. Add the new FKs as NOT VALID: enforced for every new write right away, no scan
ALTER TABLE order_items ADD CONSTRAINT order_items_order_uuid_fkey
  FOREIGN KEY (order_uuid) REFERENCES orders (uuid) NOT VALID;
ALTER TABLE payments    ADD CONSTRAINT payments_order_uuid_fkey
  FOREIGN KEY (order_uuid) REFERENCES orders (uuid) NOT VALID;
ALTER TABLE shipments   ADD CONSTRAINT shipments_order_uuid_fkey
  FOREIGN KEY (order_uuid) REFERENCES orders (uuid) NOT VALID;
COMMIT;
```

- Referential integrity has **no gap**. The old FKs and the new ones swap atomically inside one transaction, and `NOT VALID` FKs are still enforced for every new write.
- The transaction holds `ACCESS EXCLUSIVE` on four tables for about 10 to 50 ms (9 to 33 ms measured across the test runs). If the locks are not all granted within the 150 ms budget, the whole transaction aborts with no effect and the runbook retries with backoff.

Then, online:

```sql
ALTER TABLE order_items VALIDATE CONSTRAINT order_items_order_uuid_fkey;   -- scan, no write blocking
ALTER TABLE payments    VALIDATE CONSTRAINT payments_order_uuid_fkey;
ALTER TABLE shipments   VALIDATE CONSTRAINT shipments_order_uuid_fkey;
```

`orders.id` stays as a `NOT NULL`, uniquely indexed column with its sequence default, so legacy readers keep working.

### Phase 7: Contract (after a 2 to 4 week bake period)

1. Stop writing `order_id` in services. For each child, drop its sync trigger and `DROP COLUMN order_id` **in the same transaction** (catalog-only, space is reclaimed lazily). If the trigger were dropped first, new rows would arrive with a NULL `order_id` and break its `NOT NULL` constraint.
2. Retire integer ids in the public API once traffic to the legacy endpoints reaches 0, after the deprecation notice period.
3. On `orders`, either drop `id` along with its sequence and `orders_id_key`, or rename it to `legacy_id` and keep it for audit and support lookups.
4. Remove the self-heal branch of `orders_uuid_guard` and keep the immutability check. Reset the autovacuum overrides.
5. Reclaim bloat online with `pg_repack --table=orders` (and children). It holds brief locks only at the start and end.

---

## 7. Rollback plan

| Failure found in | Rollback | Cost |
|---|---|---|
| Phase 1 to 2 | Pause the backfill. `DROP TRIGGER`, `ALTER TABLE orders DROP COLUMN uuid` | ms (catalog only) |
| Phase 3 | `DROP INDEX CONCURRENTLY orders_uuid_key` / `orders_id_key`, `ALTER COLUMN uuid DROP NOT NULL` | online |
| Phase 4 | Drop the child trigger, index and column | online |
| Phase 5 | Turn the feature flags off. Reads and writes go back to `id`, which is still fully maintained by the triggers | seconds |
| Phase 6 | Reverse swap, under the same up-front `LOCK TABLE` rule: drop the new FKs, `DROP CONSTRAINT orders_pkey`, `ADD PRIMARY KEY USING INDEX orders_id_key`, re-add the old FKs `NOT VALID`, then `VALIDATE`. **Possible only because `orders_id_key` was kept.** Dropping the UUID PK also drops its index, so rebuild `orders_uuid_key` `CONCURRENTLY` before trying the swap again (verified in `test/test_units.py`) | ms, then online validation |
| Phase 7 | **Point of no return.** That is why it runs only after the bake period and after legacy traffic reaches 0 | — |

---

## 8. Capacity and duration estimates

| Resource | Estimate | Notes |
|---|---|---|
| New `uuid` column | +8 GB heap | 16 B × 500M |
| `orders_uuid_key` (future PK) | about 16 GB | (8 B tuple header + 16 B key + 4 B line pointer) × 500M ÷ 0.9 fill |
| `orders_id_key` (spare) | about 11 GB | removed in Phase 7 |
| Child `order_uuid` columns and indexes | about 32 GB + about 60 GB | for about 2B child rows |
| WAL from the parent backfill | about 150 to 300 GB | one new tuple version per row, plus full-page images. Raise `max_wal_size` to cut FPIs. Size the WAL archive and replica bandwidth for it |
| Temporary heap bloat | up to about 1.5× | from dead tuples. Aggressive autovacuum keeps it bounded, `pg_repack` reclaims it in Phase 7 |
| Duration | Phase 2 about 1 to 2 days, Phase 3 about 6 h, Phase 4 about 2 to 3 days, Phase 5 about 2 weeks, Phase 6 minutes | Elapsed time is dominated by the app rollout, not the database |

```mermaid
gantt
    dateFormat  YYYY-MM-DD
    title Migration timeline (illustrative)
    section Database
    Phase 0 prep and rehearsal     :p0, 2027-01-04, 5d
    Phase 1 expand                 :milestone, p1, after p0, 0d
    Phase 2 backfill orders        :p2, after p0, 2d
    Phase 3 index and NOT NULL     :p3, after p2, 1d
    Phase 4 child tables           :p4, after p3, 3d
    section Application
    Phase 5 app, cache, CDC cutover :p5, after p4, 14d
    Phase 6 PK swap                :milestone, p6, after p5, 0d
    Bake period                    :bake, after p5, 21d
    Phase 7 contract               :p7, after bake, 3d
```

---

## 9. Observability and abort criteria

**Dashboards, watched for the whole migration:**

- Write error rate on `orders` and its children, split by SQLSTATE. **Any** `55P03` (lock timeout), `40P01` (deadlock) or `23xxx` (constraint violation) seen by the app pages the operator.
- Write latency p50/p99, compared with the same hour last week.
- Lock waits: `pg_locks` where `granted = false`, plus `log_lock_waits = on` with `deadlock_timeout = 200ms`.
- Replica `replay_lag`, WAL generation rate, WAL archive backlog, free disk.
- Backfill progress: `last_id / target_max_id`, current batch size, rows/s, WAL MB/s against the budget.
- `n_dead_tup` and the last autovacuum time for each table.
- CDC connector lag and consumer lag.

**Abort or pause triggers.** The backfill throttles itself on the first two. On-call acts on the others.

| Signal | Threshold | Action |
|---|---|---|
| Replica lag | > 5 s | backfill backs off, then pauses |
| WAL generation rate | > budget (20 MB/s) | backfill sleeps until the server is back under budget |
| App write p99 | > 1.2× baseline for 1 min | lower the WAL budget, or pause the backfill (`paused = true`) |
| App write error attributable to the migration | ≥ 1 | stop, investigate, roll back the current phase |
| Free disk | < 25% | pause, vacuum, add storage |
| DDL lock retries | > 50 in a row (at 200 ms each) | stop and find the long-running transaction |

> **Lesson from the load test.** The backfill's main cost to the app is not row locks but **WAL**: every backfilled row is a new tuple version that must be written to the log, and app commits wait for the same WAL flushes. On the test machine, app waits were mostly WAL flushes (`LWLock:WALWrite`, `IO:WALSync`) even with no migration running. Without a WAL limit the backfill ran as fast as the disk allowed: app write p99 reached 226 ms and single backfill batches stalled for up to 12 s in commit. A throttle that only watches replica lag misses this on a primary with no lagging replica, so the driver also paces itself to a WAL budget. With a 20 MB/s budget, write p99 stayed under 51 ms in every phase.

---

## 10. Testing strategy

1. **Rehearsal on production-sized data.** Restore a snapshot to staging and replay captured production traffic (for example with `pgreplay` from statement logs, or a shadow-traffic mirror) while the full runbook runs. Pass criteria: zero app errors, and the p99 and lock-wait budgets met.
2. **Fault injection during the rehearsal:**
   - Kill the backfill process mid-batch. It must resume with no gap (check with the 3b count).
   - Cancel `CREATE INDEX CONCURRENTLY`. The runbook must detect the INVALID index and rebuild it.
   - Hold a long-running transaction during a DDL step. The DDL must time out and retry, and app latency stays bounded by the 200 ms `lock_timeout`.
   - Fail over the primary during the backfill. The checkpoint must survive, and the driver reconnects.
3. **Correctness checks**, run before Phase 6 and again after it:
   - `orders`: `count(*) WHERE uuid IS NULL` = 0. Uniqueness is guaranteed by the index.
   - Children: the 4d mismatch query returns 0 for every range. After the swap, `VALIDATE CONSTRAINT` succeeds.
   - Sampled end-to-end: for random orders, the API by `id` and by `uuid` return identical payloads.
4. **Unit tests for the triggers:** immutability raises, NULL self-heals, the legacy writer and new writer paths both fill the other column, and an `order_id` change re-derives `order_uuid`.

---

## 11. Risks and mitigations

| Risk | Mitigation |
|---|---|
| A DDL statement queues behind a long transaction and stalls traffic | 200 ms `lock_timeout` with retries, plus the pre-flight check for long transactions (§5) |
| Column-count-dependent `INSERT … VALUES` / `COPY` breaks in Phase 1 | Phase 0 audit of `pg_stat_statements` and the code |
| The `NOT NULL` CHECK rejects an update to an un-backfilled row | Guard trigger self-heals NULLs before constraint checks, and the 3b sweep runs first |
| Deadlocks between the backfill and app transactions | `FOR UPDATE SKIP LOCKED`: the backfill never waits on app locks |
| The multi-table PK swap deadlocks with an app transaction, and PostgreSQL aborts the app's side (**seen in testing**) | Take all locks in one up-front `LOCK TABLE`, with a wait budget below `deadlock_timeout` (§5) |
| WAL volume overwhelms replicas or the archive | Throttle on replica lag, raise `max_wal_size`, pre-size the archive |
| Table bloat and slower scans | Aggressive per-table autovacuum during the migration, `pg_repack` afterwards |
| CDC consumers break when the replica identity changes | CDC consumers must use `uuid` as their key before Phase 6 (exit criterion of Phase 5) |
| Wider FKs (16 B vs 8 B) grow indexes and joins | Accepted cost, about 30% larger FK indexes. v7 keeps them append-mostly and cache-friendly |
| UUIDv7 reveals creation time | Acceptable for orders. If not acceptable for other entities, expose a v4 or encrypted id externally |
| An ORM or framework assumes an integer PK | Inventory in Phase 0. Model changes ship behind flags in Phase 5 |

---

## 12. Alternatives considered

| Option | Why not chosen |
|---|---|
| **Direct `ALTER TABLE … ADD PRIMARY KEY`** | Rewrite or scan under `ACCESS EXCLUSIVE`: hours of downtime |
| **Shadow table, copy with triggers, then rename** (pg-osc, gh-ost style) | Needs about 2× storage (150 GB+), and the triggers double write cost for the whole copy. Child FKs point at the old table's OID, so a rename does not move them. They would all have to be rebuilt. Rollback is harder. Its advantage, a compact table with no bloat, is matched by `pg_repack` afterwards |
| **Logical replication to a new cluster with the new schema** | Needs a write freeze at cutover (seconds), which breaks "zero writes dropped" without a write-buffering proxy. Doubles infrastructure |
| **`pgroll`** (versioned schemas through views) | Automates much of expand/contract. A good fit for greenfield use, but adds a view layer and new tooling to a hot 500M-row table. The manual plan keeps every lock explicit and auditable |
| **UUIDv4** | Random inserts: index fragmentation, more WAL, poor cache locality |
| **ULID / KSUID stored as `text`** | 26 to 27 B instead of 16 B, and slower comparisons. UUIDv7 gives the same ordering in the native 16-byte `uuid` type |

### If the database were MySQL (InnoDB)

InnoDB tables are **clustered on the PK**, so changing the PK always rebuilds the whole table. There is no metadata-only swap. The approach becomes:

1. `ALTER TABLE orders ADD COLUMN uuid BINARY(16) NULL, ALGORITHM=INSTANT` (8.0+).
2. Batched backfill with `UUID_TO_BIN(…, 1)` time-ordered values, as in Phase 2.
3. Use **gh-ost** (triggerless, binlog-based) for `DROP PRIMARY KEY, ADD PRIMARY KEY (uuid), ADD UNIQUE KEY (id)`. The `id` column, unique in both the old and the shadow table, is the key gh-ost uses to apply changes. The cut-over is gh-ost's atomic rename, with a short configurable lock and automatic retries.
4. The child-table, app and CDC phases stay the same as above.

---

## 13. Runbook checklist

- [ ] Phase 0: inventory done, column-list audit clean, capacity confirmed, rehearsal passed, `uuid_v7()` and checkpoint table deployed
- [ ] Phase 1: column, default and guard trigger added. Checkpoint `target_max_id` recorded **after** the commit
- [ ] Phase 2: backfill reached `target_max_id`. No app errors, lag within budget
- [ ] Phase 3: `orders_uuid_key` valid, straggler sweep = 0, `uuid NOT NULL`, `orders_id_key` valid
- [ ] Phase 4: each child has `order_uuid` with its sync trigger, backfilled, indexed, consistency check = 0
- [ ] Phase 5: flags at 100%, shadow-read mismatches = 0, caches on the new keys, all CDC consumers keyed on `uuid`
- [ ] Phase 6: swap committed, new FKs validated, legacy-id lookups still served
- [ ] Bake period: 2 to 4 weeks with no rollback
- [ ] Phase 7: legacy columns and triggers dropped, `pg_repack` done, autovacuum overrides reset

---

## 14. Validation: running the plan for real

The whole plan was run end to end against PostgreSQL 16, with a fake app writing nonstop. The harness and full numbers are in [`test/`](test/README.md) and [`test/RESULTS.md`](test/RESULTS.md).

**Setup:** 1M orders and about 5M child rows, 12 app threads at roughly 1,100 to 2,000 requests/s. Each request is one transaction with no retries, so any error is a dropped write. Fault injection: the backfill is killed mid-run and resumed, and a slow reader holds `orders` for 2.5 s right before the PK swap.

**Results (latest run, after the fixes below):**

| What | Result |
|---|---|
| App requests failed | **0 of 252,787** |
| Lost writes or deletes | **0**. All 51,009 orders the app created exist with their children, and every deleted order is gone |
| Final schema | PK `orders(uuid)`, 3 validated FKs to it, every UUID is v7 and encodes its row's `created_at` |
| `SET NOT NULL` | PostgreSQL confirmed it skipped the table scan, 4 times out of 4 |
| PK swap | backed off 5 times during the injected slow reader, then held all 4 table locks for **33 ms** |
| App write latency during the migration | p50 5.5 ms, p99 ≤ 51 ms in every phase (baseline p99 7.8 ms). One outlier of 22 s in Phase 4. No lock wait over 200 ms was logged during the whole run, so it was the disk of the test machine (Docker Desktop on Windows, which logged single fsyncs of 8.6 s in an earlier run), not a lock |
| Trigger and rollback tests (`test_units.py`) | 21 of 21 pass, including the full Phase 6 rollback |

**Design bugs the tests found and fixed in this document:**

1. **Deadlock in the PK swap** (§5). The naive swap locked the child tables and `orders` one by one, in the opposite order to the app's own transactions. PostgreSQL detected the deadlock, and its victim could have been an app write. Fix: one up-front `LOCK TABLE` with a wait budget below `deadlock_timeout`.
2. **Long app stalls from a 1 s `lock_timeout`** (§5). Each failed DDL attempt froze app traffic on the table for the full second, and it took 6 attempts. Fix: 200 ms with more retries. Together with letting the test disk settle after seeding (the first run also suffered disk stalls), Phase 1 write p99 fell from 10 s to 13 ms.
3. **Stale `order_id` in the child sync trigger** (Phase 4). When the new app moved an item by changing `order_uuid`, the old `order_id` kept pointing at the previous order. Fix: the trigger now follows whichever side changed.
4. **WAL, not locks, is the backfill's real cost to the app** (§9). Without a WAL limit, write p99 reached 226 ms during the backfills. Fix: the driver paces itself to a WAL budget (20 MB/s), and its batch `statement_timeout` (2 s) is now below the app's (5 s). Write p99 then stayed under 51 ms in every phase, at the cost of a slower backfill (about 2.7 minutes instead of 1.6 for 6M rows).

**Not covered by the test:** 500M-row scale (lock hold times don't depend on table size, but backfill time and WAL volume do, see §8), streaming replicas, CDC, caches, and `pg_repack`.

---

## Appendix A: PostgreSQL behaviours this design relies on

| Behaviour | Version |
|---|---|
| `ADD COLUMN` without a default (or with a non-volatile default) changes only the catalog | 11+ |
| `SET DEFAULT` affects only future rows and changes only the catalog | all |
| `CREATE INDEX CONCURRENTLY` does not block writes | all modern |
| `ADD CONSTRAINT … NOT VALID` followed by `VALIDATE CONSTRAINT` (SHARE UPDATE EXCLUSIVE) | 9.4+ (CHECK and FK) |
| `SET NOT NULL` skips the table scan when a valid `CHECK (col IS NOT NULL)` exists | 12+ |
| `ADD PRIMARY KEY USING INDEX` turns an existing unique index into the PK without a rebuild (the column must already be NOT NULL) | 9.1+ |
| `FOR UPDATE SKIP LOCKED` | 9.5+ |
| B-tree indexes store NULLs, so `WHERE col IS NULL` can use the index | all |
| `NOT VALID` constraints are enforced for new and updated rows | all |
| Built-in `uuidv7()` | 18+ (a SQL function is used on older versions) |
