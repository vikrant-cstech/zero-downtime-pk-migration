"""The migration from DESIGN.md, phase by phase, as runnable code.

Every SQL statement here matches the design doc. Each phase function takes an
autocommit connection used only by the migration.
"""
from __future__ import annotations

import random
import threading
import time
from typing import Callable

import psycopg
from psycopg import errors

CHILDREN = ["order_items", "payments", "shipments"]

# Every DDL step is recorded here so the test report can show lock durations and retries.
LOG: list[dict] = []
NOTICES: list[str] = []


def log(phase: str, step: str, ms: float, retries: int = 0, note: str = "") -> None:
    LOG.append(dict(phase=phase, step=step, ms=round(ms, 1), retries=retries, note=note))
    extra = f" (lock retries: {retries})" if retries else ""
    extra += f" {note}" if note else ""
    print(f"    [phase {phase}] {step}: {ms:,.1f} ms{extra}", flush=True)


# ---------------------------------------------------------------------------
# §5 Lock budget: every write-blocking DDL goes through this wrapper
# ---------------------------------------------------------------------------
LONG_TXN_SQL = """
SELECT count(*) FROM pg_stat_activity
WHERE xact_start < now() - interval '30 seconds'
  AND backend_type = 'client backend'
  AND pid <> pg_backend_pid()
"""


DDL_LOCK_TIMEOUT = "200ms"   # each failed attempt stalls queued app traffic for up to this long


def ddl(conn, phase: str, step: str, statements, max_retries: int = 100, debug_notices: bool = False,
        lock_first: list[str] | None = None, lock_budget_ms: int = 150) -> int:
    """Run short DDL under a short lock_timeout, retrying with jitter. Returns the retry count.

    While our ACCESS EXCLUSIVE request waits in the lock queue, every app query on the table
    queues behind it. So each failed attempt costs the app up to lock_timeout of stall. A short
    timeout with many retries spreads that cost into small pauses instead of one long one.

    Single-table DDL waits on one lock while holding none, so it can never be part of a deadlock.
    Multi-table DDL (the PK swap) can be: it holds one table while waiting for the next, and the
    app may lock the same tables in the opposite order. For that case, pass lock_first. All locks
    are then taken up front by one LOCK TABLE statement whose total wait is capped below the
    server's deadlock_timeout. If the locks can't all be taken in time, we back off before any
    deadlock check runs, so PostgreSQL never has to kill an app transaction to break a cycle.
    """
    (n,) = conn.execute(LONG_TXN_SQL).fetchone()
    if n:
        raise RuntimeError(f"{step}: {n} transaction(s) open > 30s, refusing to run DDL")
    if isinstance(statements, str):
        statements = [statements]
    if lock_first:
        (dt,) = conn.execute("SELECT setting::int FROM pg_settings WHERE name = 'deadlock_timeout'").fetchone()
        assert lock_budget_ms < dt, f"lock budget {lock_budget_ms} ms must be below deadlock_timeout {dt} ms"
    for attempt in range(max_retries + 1):
        started = time.perf_counter()
        locked_at = started
        try:
            with conn.transaction():
                if lock_first:
                    conn.execute(f"SET LOCAL lock_timeout = '{lock_budget_ms}ms'")
                    conn.execute(f"SET LOCAL statement_timeout = '{lock_budget_ms}ms'")
                    conn.execute(f"LOCK TABLE {', '.join(lock_first)} IN ACCESS EXCLUSIVE MODE")
                    locked_at = time.perf_counter()
                conn.execute(f"SET LOCAL lock_timeout = '{DDL_LOCK_TIMEOUT}'")
                conn.execute("SET LOCAL statement_timeout = '5s'")
                if debug_notices:
                    conn.execute("SET LOCAL client_min_messages = debug1")
                for sql in statements:
                    conn.execute(sql)
            done = time.perf_counter()
            note = f"(all locks held for {(done - locked_at) * 1000:.1f} ms)" if lock_first else ""
            log(phase, step, (done - started) * 1000, attempt, note)
            return attempt
        except (errors.LockNotAvailable, errors.QueryCanceled):
            time.sleep(random.uniform(0.05, 0.5) * (attempt + 1) ** 0.5)
    raise RuntimeError(f"{step}: lock not acquired after {max_retries} retries")


def online(conn, phase: str, step: str, sql: str) -> None:
    """Statements whose locks never block writes (CONCURRENTLY, VALIDATE): no timeout needed."""
    started = time.perf_counter()
    conn.execute("SET lock_timeout = 0")
    conn.execute("SET statement_timeout = 0")
    conn.execute(sql)
    log(phase, step, (time.perf_counter() - started) * 1000, note="(online, does not block writes)")


def assert_index_valid(conn, index: str) -> None:
    (valid,) = conn.execute("SELECT indisvalid FROM pg_index WHERE indexrelid = %s::regclass", (index,)).fetchone()
    if not valid:
        raise RuntimeError(f"index {index} is INVALID")


# ---------------------------------------------------------------------------
# Phase 0: preparation
# ---------------------------------------------------------------------------
UUID_V7_SQL = r"""
CREATE OR REPLACE FUNCTION uuid_v7(ts timestamptz DEFAULT clock_timestamp())
RETURNS uuid LANGUAGE sql VOLATILE PARALLEL SAFE AS $$
  SELECT encode(
           set_bit(set_bit(
             overlay(uuid_send(gen_random_uuid())
                     PLACING substring(int8send((extract(epoch FROM ts) * 1000)::bigint) FROM 3)
                     FROM 1 FOR 6),
           52, 1), 53, 1),
         'hex')::uuid;
$$;
"""

CHECKPOINT_SQL = """
CREATE TABLE IF NOT EXISTS migration_checkpoint (
  name          text PRIMARY KEY,
  last_id       bigint NOT NULL,
  target_max_id bigint,
  paused        boolean NOT NULL DEFAULT false,
  updated_at    timestamptz NOT NULL DEFAULT now()
);
"""


def phase0(conn) -> None:
    conn.execute(UUID_V7_SQL)
    conn.execute(CHECKPOINT_SQL)
    for table in ["orders"] + CHILDREN:
        ddl(conn, "0", f"aggressive autovacuum on {table}",
            f"ALTER TABLE {table} SET (autovacuum_vacuum_scale_factor = 0, "
            f"autovacuum_vacuum_threshold = 50000, autovacuum_vacuum_cost_limit = 2000)")


# ---------------------------------------------------------------------------
# Phase 1: expand
# ---------------------------------------------------------------------------
GUARD_FN_SQL = """
CREATE OR REPLACE FUNCTION orders_uuid_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'UPDATE' AND OLD.uuid IS NOT NULL AND NEW.uuid IS DISTINCT FROM OLD.uuid THEN
    RAISE EXCEPTION 'orders.uuid is immutable (id=%)', OLD.id;
  END IF;
  IF NEW.uuid IS NULL THEN
    NEW.uuid := uuid_v7(NEW.created_at);
  END IF;
  RETURN NEW;
END $$;
"""

# Phase 7 version: the self-heal branch is no longer needed, immutability stays.
GUARD_FN_FINAL_SQL = """
CREATE OR REPLACE FUNCTION orders_uuid_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'UPDATE' AND NEW.uuid IS DISTINCT FROM OLD.uuid THEN
    RAISE EXCEPTION 'orders.uuid is immutable (id=%)', OLD.id;
  END IF;
  RETURN NEW;
END $$;
"""


def phase1(conn) -> None:
    ddl(conn, "1", "ADD COLUMN uuid + SET DEFAULT uuid_v7()", [
        "ALTER TABLE orders ADD COLUMN uuid uuid",
        "ALTER TABLE orders ALTER COLUMN uuid SET DEFAULT uuid_v7()",
    ])
    conn.execute(GUARD_FN_SQL)
    ddl(conn, "1", "CREATE TRIGGER orders_uuid_guard",
        "CREATE TRIGGER orders_uuid_guard BEFORE INSERT OR UPDATE ON orders "
        "FOR EACH ROW EXECUTE FUNCTION orders_uuid_guard()")
    # Must run after the commit above (see DESIGN.md Phase 1).
    conn.execute("""
        INSERT INTO migration_checkpoint (name, last_id, target_max_id)
        SELECT 'orders_uuid', COALESCE(min(id), 1) - 1, COALESCE(max(id), 0) FROM orders
    """)


# ---------------------------------------------------------------------------
# Phase 2: backfill driver (the Python from DESIGN.md, generalised to any table)
# ---------------------------------------------------------------------------
ORDERS_BACKFILL_SQL = """
WITH batch AS (
  SELECT id FROM orders
  WHERE id > %s AND id <= %s AND uuid IS NULL
  ORDER BY id FOR UPDATE SKIP LOCKED
)
UPDATE orders o SET uuid = uuid_v7(o.created_at) FROM batch WHERE o.id = batch.id
"""

BATCH_MIN, BATCH_MAX = 1_000, 20_000
TARGET_BATCH_MS = 200
MAX_REPLICA_LAG_S = 5
MAX_WAL_MB_PER_S = 20          # WAL budget for the whole server while the backfill runs
PAUSE_BETWEEN_S = 0.02


def replica_lag_seconds(conn) -> float:
    (lag,) = conn.execute(
        "SELECT COALESCE(MAX(EXTRACT(EPOCH FROM replay_lag)), 0) FROM pg_stat_replication"
    ).fetchone()
    return float(lag)


def wal_bytes(conn) -> int:
    (lsn,) = conn.execute("SELECT pg_current_wal_lsn() - '0/0'::pg_lsn").fetchone()
    return int(lsn)


def backfill(conn, name: str, sql: str, phase: str, stop_after_batches: int | None = None) -> dict:
    batch, batches, rows = 5_000, 0, 0
    max_batch_ms, wal_sleep_s, timeouts = 0.0, 0.0, 0
    started = time.perf_counter()
    while True:
        lo, hi_water, paused = conn.execute(
            "SELECT last_id, target_max_id, paused FROM migration_checkpoint WHERE name = %s", (name,)
        ).fetchone()
        if lo >= hi_water:
            break
        if paused:
            time.sleep(1)
            continue
        if replica_lag_seconds(conn) > MAX_REPLICA_LAG_S:
            batch = max(BATCH_MIN, batch // 2)
            time.sleep(2)
            continue
        hi = min(lo + batch, hi_water)
        wal_before = wal_bytes(conn)
        t0 = time.perf_counter()
        try:
            with conn.transaction():
                conn.execute("SET LOCAL statement_timeout = '2s'")    # below the app's 5 s (DESIGN.md §5)
                cur = conn.execute(sql, (lo, hi))
                conn.execute(
                    "UPDATE migration_checkpoint SET last_id = %s, updated_at = now() WHERE name = %s", (hi, name)
                )
            rows += cur.rowcount
        except errors.QueryCanceled:          # batch too slow: it rolled back, checkpoint unchanged
            timeouts += 1
            batch = max(BATCH_MIN, batch // 4)
            time.sleep(1)
            continue
        elapsed_s = time.perf_counter() - t0
        elapsed_ms = elapsed_s * 1000
        max_batch_ms = max(max_batch_ms, elapsed_ms)
        batch = min(BATCH_MAX, int(batch * 1.25)) if elapsed_ms < TARGET_BATCH_MS else max(BATCH_MIN, batch // 2)
        batches += 1
        # WAL budget: app commits queue behind the same WAL flushes, so pace the server's WAL rate.
        wal_mb = (wal_bytes(conn) - wal_before) / 1e6
        pause = max(PAUSE_BETWEEN_S, wal_mb / MAX_WAL_MB_PER_S - elapsed_s)
        wal_sleep_s += pause - PAUSE_BETWEEN_S
        time.sleep(pause)
        if stop_after_batches and batches >= stop_after_batches:
            break
    total_ms = (time.perf_counter() - started) * 1000
    result = dict(rows=rows, batches=batches, max_batch_ms=round(max_batch_ms, 1))
    log(phase, f"backfill {name}", total_ms,
        note=f"({rows:,} rows, {batches} batches, slowest batch {max_batch_ms:.0f} ms, "
             f"{wal_sleep_s:.1f} s paused for the WAL budget, {timeouts} batches timed out and retried)")
    return result


def phase2(conn, simulate_crash: bool = True) -> dict:
    if simulate_crash:
        # Fault injection (DESIGN.md §10): stop after a few batches as if the process died, then resume.
        first = backfill(conn, "orders_uuid", ORDERS_BACKFILL_SQL, "2", stop_after_batches=5)
        print("    [phase 2] simulated crash of backfill process, resuming from checkpoint...", flush=True)
        second = backfill(conn, "orders_uuid", ORDERS_BACKFILL_SQL, "2")
        return dict(rows=first["rows"] + second["rows"], resumed=True)
    return backfill(conn, "orders_uuid", ORDERS_BACKFILL_SQL, "2")


# ---------------------------------------------------------------------------
# Phase 3: unique index and NOT NULL
# ---------------------------------------------------------------------------
def not_null_via_check(conn, phase: str, table: str, column: str) -> None:
    check = f"{table}_{column}_not_null"
    ddl(conn, phase, f"{table}: ADD CHECK ({column} IS NOT NULL) NOT VALID",
        f"ALTER TABLE {table} ADD CONSTRAINT {check} CHECK ({column} IS NOT NULL) NOT VALID")
    online(conn, phase, f"{table}: VALIDATE CONSTRAINT {check}", f"ALTER TABLE {table} VALIDATE CONSTRAINT {check}")
    ddl(conn, phase, f"{table}: SET NOT NULL {column} (scan skipped)",
        f"ALTER TABLE {table} ALTER COLUMN {column} SET NOT NULL", debug_notices=True)
    ddl(conn, phase, f"{table}: DROP redundant CHECK", f"ALTER TABLE {table} DROP CONSTRAINT {check}")


def phase3(conn) -> dict:
    conn.execute("SET maintenance_work_mem = '256MB'")
    online(conn, "3", "CREATE UNIQUE INDEX CONCURRENTLY orders_uuid_key",
           "CREATE UNIQUE INDEX CONCURRENTLY orders_uuid_key ON orders (uuid)")
    assert_index_valid(conn, "orders_uuid_key")

    (stragglers,) = conn.execute("SELECT count(*) FROM orders WHERE uuid IS NULL").fetchone()
    t0 = time.perf_counter()
    conn.execute("UPDATE orders SET uuid = uuid_v7(created_at) WHERE uuid IS NULL")
    log("3", "sweep stragglers left by SKIP LOCKED", (time.perf_counter() - t0) * 1000,
        note=f"({stragglers} rows)")

    not_null_via_check(conn, "3", "orders", "uuid")

    online(conn, "3", "CREATE UNIQUE INDEX CONCURRENTLY orders_id_key (spare, for rollback)",
           "CREATE UNIQUE INDEX CONCURRENTLY orders_id_key ON orders (id)")
    assert_index_valid(conn, "orders_id_key")
    return dict(stragglers=stragglers)


# ---------------------------------------------------------------------------
# Phase 4: child tables
# ---------------------------------------------------------------------------
def child_sync_fn_sql(child: str) -> str:
    return f"""
CREATE OR REPLACE FUNCTION {child}_sync_order_ref() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.order_uuid IS NULL AND NEW.order_id IS NOT NULL THEN        -- legacy writer
      SELECT o.uuid INTO NEW.order_uuid FROM orders o WHERE o.id = NEW.order_id;
    ELSIF NEW.order_id IS NULL AND NEW.order_uuid IS NOT NULL THEN     -- new writer
      SELECT o.id INTO NEW.order_id FROM orders o WHERE o.uuid = NEW.order_uuid;
    END IF;
  ELSE  -- UPDATE: whichever side the writer changed wins, the other side follows
    IF NEW.order_id IS DISTINCT FROM OLD.order_id
       AND NEW.order_uuid IS NOT DISTINCT FROM OLD.order_uuid THEN
      SELECT o.uuid INTO NEW.order_uuid FROM orders o WHERE o.id = NEW.order_id;
    ELSIF NEW.order_uuid IS DISTINCT FROM OLD.order_uuid
       AND NEW.order_id IS NOT DISTINCT FROM OLD.order_id
       AND OLD.order_uuid IS NOT NULL THEN                            -- not the backfill's NULL -> value
      SELECT o.id INTO NEW.order_id FROM orders o WHERE o.uuid = NEW.order_uuid;
    ELSIF NEW.order_uuid IS NULL AND NEW.order_id IS NOT NULL THEN     -- self-heal un-backfilled rows
      SELECT o.uuid INTO NEW.order_uuid FROM orders o WHERE o.id = NEW.order_id;
    END IF;
  END IF;
  RETURN NEW;
END $$;
"""


def child_backfill_sql(child: str) -> str:
    return f"""
WITH batch AS (
  SELECT id, order_id FROM {child}
  WHERE id > %s AND id <= %s AND order_uuid IS NULL
  ORDER BY id FOR UPDATE SKIP LOCKED
)
UPDATE {child} c SET order_uuid = o.uuid
FROM batch b JOIN orders o ON o.id = b.order_id
WHERE c.id = b.id
"""


def child_consistency_mismatches(conn, child: str, range_size: int = 250_000) -> int:
    (max_id,) = conn.execute(f"SELECT COALESCE(max(id), 0) FROM {child}").fetchone()
    total = 0
    for lo in range(0, max_id, range_size):
        (n,) = conn.execute(f"""
            SELECT count(*) FROM {child} c JOIN orders o ON o.id = c.order_id
            WHERE c.id > %s AND c.id <= %s AND c.order_uuid IS DISTINCT FROM o.uuid
        """, (lo, lo + range_size)).fetchone()
        total += n
    return total


def phase4(conn) -> dict:
    mismatches = {}
    for child in CHILDREN:
        ddl(conn, "4", f"{child}: ADD COLUMN order_uuid", f"ALTER TABLE {child} ADD COLUMN order_uuid uuid")
        conn.execute(child_sync_fn_sql(child))
        ddl(conn, "4", f"{child}: CREATE TRIGGER sync_order_ref",
            f"CREATE TRIGGER {child}_sync_order_ref BEFORE INSERT OR UPDATE ON {child} "
            f"FOR EACH ROW EXECUTE FUNCTION {child}_sync_order_ref()")
        conn.execute(f"""
            INSERT INTO migration_checkpoint (name, last_id, target_max_id)
            SELECT '{child}_order_uuid', COALESCE(min(id), 1) - 1, COALESCE(max(id), 0) FROM {child}
        """)
        backfill(conn, f"{child}_order_uuid", child_backfill_sql(child), "4")
        online(conn, "4", f"{child}: CREATE INDEX CONCURRENTLY on order_uuid",
               f"CREATE INDEX CONCURRENTLY {child}_order_uuid_idx ON {child} (order_uuid)")
        assert_index_valid(conn, f"{child}_order_uuid_idx")
        conn.execute(f"UPDATE {child} SET order_uuid = o.uuid FROM orders o "
                     f"WHERE {child}.order_uuid IS NULL AND o.id = {child}.order_id")  # straggler sweep
        not_null_via_check(conn, "4", child, "order_uuid")
        mismatches[child] = child_consistency_mismatches(conn, child)
        log("4", f"{child}: consistency check", 0, note=f"(mismatches = {mismatches[child]})")
    return mismatches


# ---------------------------------------------------------------------------
# Phase 5: app cutover (the load generator reads the stage flag)
# ---------------------------------------------------------------------------
def phase5(conn, set_stage: Callable[[str], None], bake_seconds: float) -> dict:
    set_stage("v2")
    log("5", "feature flag: app switched to uuid reads/writes (v2)", 0)
    time.sleep(bake_seconds)
    return {child: child_consistency_mismatches(conn, child) for child in CHILDREN}


# ---------------------------------------------------------------------------
# Phase 6: PK swap
# ---------------------------------------------------------------------------
SWAP_STATEMENTS = (
    [f"ALTER TABLE {c} DROP CONSTRAINT {c}_order_id_fkey" for c in CHILDREN]
    + ["ALTER TABLE orders DROP CONSTRAINT orders_pkey",
       "ALTER TABLE orders ADD CONSTRAINT orders_pkey PRIMARY KEY USING INDEX orders_uuid_key"]
    + [f"ALTER TABLE {c} ADD CONSTRAINT {c}_order_uuid_fkey FOREIGN KEY (order_uuid) "
       f"REFERENCES orders (uuid) NOT VALID" for c in CHILDREN]
)


def phase6_preflight(conn) -> None:
    (notnull,) = conn.execute(
        "SELECT attnotnull FROM pg_attribute WHERE attrelid = 'orders'::regclass AND attname = 'uuid'"
    ).fetchone()
    assert notnull, "orders.uuid must be NOT NULL"
    assert_index_valid(conn, "orders_uuid_key")
    assert_index_valid(conn, "orders_id_key")
    for child in CHILDREN:
        assert_index_valid(conn, f"{child}_order_uuid_idx")
        assert child_consistency_mismatches(conn, child) == 0, f"{child} has mismatched order_uuid"


def hold_lock(dsn: str, seconds: float, ready: threading.Event) -> None:
    """Fault injection: a slow reader holds ACCESS SHARE on orders, which blocks the swap."""
    with psycopg.connect(dsn, autocommit=True) as c:
        with c.transaction():
            c.execute("SELECT 1 FROM orders LIMIT 1")
            ready.set()
            time.sleep(seconds)


def phase6(conn, dsn: str, inject_slow_reader: bool = True) -> dict:
    phase6_preflight(conn)
    log("6", "preflight checks passed", 0)
    if inject_slow_reader:
        ready = threading.Event()
        t = threading.Thread(target=hold_lock, args=(dsn, 2.5, ready), daemon=True)
        t.start()
        ready.wait()
        print("    [phase 6] injected a 2.5 s reader holding a lock on orders", flush=True)
    retries = ddl(conn, "6", "PK SWAP (drop old FKs, PK USING INDEX, new FKs NOT VALID)", SWAP_STATEMENTS,
                  max_retries=200, lock_first=["orders"] + CHILDREN)
    for child in CHILDREN:
        online(conn, "6", f"{child}: VALIDATE new FK",
               f"ALTER TABLE {child} VALIDATE CONSTRAINT {child}_order_uuid_fkey")
    return dict(swap_retries=retries)


# ---------------------------------------------------------------------------
# Phase 7: contract
# ---------------------------------------------------------------------------
def phase7(conn) -> None:
    for child in CHILDREN:
        # One transaction: the trigger must go together with the column it fills.
        ddl(conn, "7", f"{child}: DROP sync trigger + DROP COLUMN order_id", [
            f"DROP TRIGGER {child}_sync_order_ref ON {child}",
            f"ALTER TABLE {child} DROP COLUMN order_id",
        ])
        conn.execute(f"DROP FUNCTION {child}_sync_order_ref()")
    conn.execute(GUARD_FN_FINAL_SQL)
    log("7", "guard trigger reduced to immutability check", 0)
    for table in ["orders"] + CHILDREN:
        ddl(conn, "7", f"reset autovacuum on {table}",
            f"ALTER TABLE {table} RESET (autovacuum_vacuum_scale_factor, "
            f"autovacuum_vacuum_threshold, autovacuum_vacuum_cost_limit)")


def capture_notices(conn) -> None:
    conn.add_notice_handler(lambda diag: NOTICES.append(diag.message_primary or ""))
