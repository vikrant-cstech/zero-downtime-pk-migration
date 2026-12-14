"""End-to-end test of DESIGN.md: run every phase while a fake app writes continuously.

Usage:
    python run_test.py --orders 1000000 --workers 12

Needs a disposable PostgreSQL 16 server (see test/README.md). The script DROPS and
recreates the database named by --db.
"""
from __future__ import annotations

import argparse
import statistics
import sys
import threading
import time
from collections import Counter
from pathlib import Path

import psycopg

import load
import migration as m

HERE = Path(__file__).parent


def dsn_for(args, db: str) -> str:
    return f"host={args.host} port={args.port} user={args.user} password={args.password} dbname={db}"


def setup_database(args) -> int:
    with psycopg.connect(dsn_for(args, "postgres"), autocommit=True) as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {args.db} WITH (FORCE)")
        admin.execute(f"CREATE DATABASE {args.db}")
    with psycopg.connect(dsn_for(args, args.db), autocommit=True) as conn:
        conn.execute((HERE / "schema.sql").read_text())
        n = args.orders
        t0 = time.perf_counter()
        print(f"Seeding {n:,} orders and about {5 * n:,} child rows...", flush=True)
        # created_at spread over the past 3 years, ascending with id, like real data
        conn.execute("""
            INSERT INTO orders (customer_id, status, total_cents, created_at, updated_at)
            SELECT (random() * 100000)::bigint, 'delivered', (random() * 50000)::bigint, ts, ts
            FROM (SELECT now() - interval '3 years' + g * (interval '3 years' / %s) AS ts
                  FROM generate_series(1, %s) g) s
        """, (n, n))
        conn.execute("""
            INSERT INTO order_items (order_id, sku, qty, price_cents)
            SELECT o.id, 'SKU-' || k, 1 + (random() * 3)::int, (random() * 10000)::bigint
            FROM orders o, generate_series(1, 3) k
        """)
        conn.execute("INSERT INTO payments (order_id, amount_cents, status) "
                     "SELECT id, total_cents, 'captured' FROM orders")
        conn.execute("INSERT INTO shipments (order_id, carrier, status) "
                     "SELECT id, 'ups', 'delivered' FROM orders")
        conn.execute("VACUUM ANALYZE")
        conn.execute("CHECKPOINT")
        (seed_max,) = conn.execute("SELECT max(id) FROM orders").fetchone()
        print(f"Seeded in {time.perf_counter() - t0:.0f} s. Letting the disk settle for {args.settle} s...",
              flush=True)
        time.sleep(args.settle)      # the OS flushes the GBs the seed just wrote; don't time that
        return seed_max


def sample_waits(dsn: str, shared: load.Shared, samples: list) -> None:
    """Every 200 ms, record what each busy app connection is waiting on (lock, disk, CPU...)."""
    with psycopg.connect(dsn, autocommit=True) as c:
        while not shared.stop.is_set():
            rows = c.execute("""
                SELECT COALESCE(wait_event_type, 'CPU'), COALESCE(wait_event, 'running')
                FROM pg_stat_activity
                WHERE application_name = 'pkmig-app' AND state = 'active'""").fetchall()
            now = time.time()
            samples.extend((now, f"{t}:{e}") for t, e in rows)
            time.sleep(0.2)


def top_waits(samples, start, end, n=3) -> str:
    counts = Counter(w for t, w in samples if start <= t < end)
    total = sum(counts.values())
    if not total:
        return "-"
    return ", ".join(f"{w} {c * 100 // total}%" for w, c in counts.most_common(n))


def pct(values, p):
    if not values:
        return 0.0
    values = sorted(values)
    return values[min(len(values) - 1, int(round(p / 100 * (len(values) - 1))))]


def window_stats(records, start, end):
    rows = [r for r in records if start <= r[0] < end]
    writes = [r for r in rows if r[1] in load.WRITE_OPS]
    lat = [r[2] for r in writes]
    return dict(ops=len(rows), writes=len(writes), errors=sum(1 for r in rows if r[3]),
                p50=statistics.median(lat) if lat else 0, p99=pct(lat, 99), max=max(lat, default=0),
                secs=end - start)


def verify(conn, shared: load.Shared, seed_max: int) -> list[tuple[str, bool, str]]:
    checks = []

    def check(name, ok, detail=""):
        checks.append((name, bool(ok), str(detail)))

    pk_cols = [r[0] for r in conn.execute("""
        SELECT a.attname FROM pg_index i
        JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey)
        WHERE i.indrelid = 'orders'::regclass AND i.indisprimary""").fetchall()]
    check("orders primary key is (uuid)", pk_cols == ["uuid"], pk_cols)

    fks = conn.execute("""
        SELECT conrelid::regclass::text, pg_get_constraintdef(oid), convalidated
        FROM pg_constraint WHERE contype = 'f' AND confrelid = 'orders'::regclass ORDER BY 1""").fetchall()
    check("3 child FKs reference orders(uuid) and are VALIDATED",
          len(fks) == 3 and all("REFERENCES orders(uuid)" in d and v for _, d, v in fks),
          "; ".join(f"{t}: {d} validated={v}" for t, d, v in fks))

    (bad_version,) = conn.execute(
        "SELECT count(*) FROM orders WHERE substr(uuid::text, 15, 1) <> '7'").fetchone()
    check("every orders.uuid is a version-7 UUID", bad_version == 0, f"{bad_version} non-v7")

    (ts_mismatch,) = conn.execute("""
        SELECT count(*) FROM orders
        WHERE id <= %s
          AND ('x' || substr(replace(uuid::text, '-', ''), 1, 12))::bit(48)::bigint
              <> (extract(epoch FROM created_at) * 1000)::bigint""", (seed_max,)).fetchone()
    check("backfilled UUIDs encode the row's created_at (time-ordered)", ts_mismatch == 0,
          f"{ts_mismatch} mismatches among {seed_max:,} pre-existing rows")

    (dupes,) = conn.execute("SELECT count(*) - count(DISTINCT uuid) FROM orders").fetchone()
    check("no duplicate UUIDs", dupes == 0, dupes)

    (id_key_valid,) = conn.execute(
        "SELECT indisvalid AND indisunique FROM pg_index WHERE indexrelid = 'orders_id_key'::regclass").fetchone()
    check("legacy integer id still uniquely indexed (orders_id_key)", id_key_valid)

    leftover = conn.execute("""
        SELECT table_name FROM information_schema.columns
        WHERE column_name = 'order_id' AND table_name IN ('order_items', 'payments', 'shipments')""").fetchall()
    check("child order_id columns dropped (Phase 7)", not leftover, leftover)

    for child in m.CHILDREN:
        (n,) = conn.execute(f"SELECT count(*) FROM {child} c LEFT JOIN orders o ON o.uuid = c.order_uuid "
                            f"WHERE o.uuid IS NULL").fetchone()
        check(f"{child}: no orphan rows", n == 0, f"{n} orphans")

    alive = sorted(shared.created - shared.deleted)
    gone = sorted(shared.deleted)
    (found,) = conn.execute("SELECT count(*) FROM orders WHERE id = ANY(%s)", (alive,)).fetchone()
    check("no lost writes: every order the app created still exists", found == len(alive),
          f"{found:,} of {len(alive):,} found")
    (ghosts,) = conn.execute("SELECT count(*) FROM orders WHERE id = ANY(%s)", (gone,)).fetchone()
    check("no lost deletes: every order the app deleted is gone", ghosts == 0, f"{ghosts} still present")
    (bad_children,) = conn.execute("""
        SELECT count(*) FROM orders o
        WHERE o.id = ANY(%s)
          AND ((SELECT count(*) FROM payments p WHERE p.order_uuid = o.uuid) <> 1
            OR (SELECT count(*) FROM order_items i WHERE i.order_uuid = o.uuid) < 2)""", (alive,)).fetchone()
    check("app-created orders kept their items and payment through the migration", bad_children == 0,
          f"{bad_children} orders with missing children")

    errors = [r for r in shared.records if r[3]]
    check("ZERO app requests failed during the migration", not errors,
          f"{len(errors)} errors out of {len(shared.records):,} requests")

    not_null_proofs = [n for n in m.NOTICES if "sufficient to prove" in n]
    check("SET NOT NULL skipped the table scan (PostgreSQL said so)", len(not_null_proofs) == 4,
          f"{len(not_null_proofs)} of 4 SET NOT NULL steps: '{not_null_proofs[0] if not_null_proofs else ''}'")
    return checks


def report(args, seed_max, phases, shared, checks, extras, samples) -> str:
    lines = ["# Test results", "",
             f"- PostgreSQL 16 in Docker, {args.orders:,} orders + about {5 * args.orders:,} child rows",
             f"- {args.workers} app workers writing and reading the whole time, "
             f"each request = one transaction, **no retries**", ""]

    lines += ["## Verdict", "", "| Check | Result | Detail |", "|---|---|---|"]
    for name, ok, detail in checks:
        lines.append(f"| {name} | {'✅ PASS' if ok else '❌ FAIL'} | {detail} |")

    lines += ["", "## App traffic during each phase", "",
              "Latency is for write transactions (create/update/delete/add item/ship). "
              "*What the app waited on* comes from sampling `pg_stat_activity` every 200 ms: "
              "`Lock:*` is waiting for a lock, `IO:*` / `LWLock:WAL*` is waiting for the disk, "
              "`CPU:running` is doing work.", "",
              "| Phase | Duration | Requests/s | Writes | Errors | Write p50 | Write p99 | Write max "
              "| What the app waited on |",
              "|---|---|---|---|---|---|---|---|---|"]
    for name, start, end in phases:
        s = window_stats(shared.records, start, end)
        lines.append(f"| {name} | {s['secs']:.1f} s | {s['ops'] / max(s['secs'], 0.001):,.0f} | "
                     f"{s['writes']:,} | {s['errors']} | "
                     f"{s['p50']:.1f} ms | {s['p99']:.1f} ms | {s['max']:.0f} ms | "
                     f"{top_waits(samples, start, end)} |")
    total = window_stats(shared.records, phases[0][1], phases[-1][2])
    lines.append(f"| **Total** | {total['secs']:.1f} s | {total['ops'] / max(total['secs'], 0.001):,.0f} | "
                 f"{total['writes']:,} | {total['errors']} | {total['p50']:.1f} ms | {total['p99']:.1f} ms | "
                 f"{total['max']:.0f} ms | {top_waits(samples, phases[0][1], phases[-1][2])} |")

    lines += ["", "## Every migration step", "",
              "Steps marked *online* take locks that never block writes. For the rest, the time "
              "shown is how long the transaction held its lock.", "",
              "| Phase | Step | Time | Lock retries | Note |", "|---|---|---|---|---|"]
    for e in m.LOG:
        lines.append(f"| {e['phase']} | {e['step']} | {e['ms']:,.1f} ms | {e['retries'] or ''} | {e['note']} |")

    errors = Counter(r[3] for r in shared.records if r[3])
    if errors:
        lines += ["", "## Errors", "", "| Count | Error |", "|---|---|"]
        lines += [f"| {c} | `{e}` |" for e, c in errors.most_common(20)]

    lines += ["", "## Fault injection", ""]
    lines += [f"- {x}" for x in extras]
    return "\n".join(lines) + "\n"


def main():
    sys.stdout.reconfigure(encoding="utf-8")       # the report uses ✅ / ❌; the Windows console default is cp1252
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", default=55432, type=int)
    p.add_argument("--user", default="postgres")
    p.add_argument("--password", default="postgres")
    p.add_argument("--db", default="pkmig")
    p.add_argument("--orders", default=1_000_000, type=int)
    p.add_argument("--workers", default=12, type=int)
    p.add_argument("--settle", default=30, type=float, help="seconds to wait after seeding")
    p.add_argument("--out", default=str(HERE / "RESULTS.md"))
    args = p.parse_args()

    seed_max = setup_database(args)
    dsn = dsn_for(args, args.db)
    conn = psycopg.connect(dsn, autocommit=True)
    m.capture_notices(conn)

    shared, threads = load.start(dsn, args.workers, seed_max)
    samples: list = []
    threads.append(threading.Thread(target=sample_waits, args=(dsn, shared, samples), daemon=True))
    threads[-1].start()

    def set_stage(stage):
        shared.stage = stage

    phases, extras = [], []

    def run(name, fn, *a, **kw):
        print(f"\n== {name}", flush=True)
        start = time.time()
        out = fn(*a, **kw)
        phases.append((name, start, time.time()))
        return out

    run("Baseline (no migration)", time.sleep, 5)
    run("Phase 0: prep", m.phase0, conn)
    run("Phase 1: expand", m.phase1, conn)
    run("Phase 2: backfill orders", m.phase2, conn)
    extras.append("Phase 2: the backfill was stopped after 5 batches (simulated crash) and resumed "
                  "from its checkpoint.")
    p3 = run("Phase 3: index + NOT NULL", m.phase3, conn)
    extras.append(f"Phase 3: {p3['stragglers']} rows were skipped by `SKIP LOCKED` because the app held "
                  "them, and were caught by the sweep.")
    p4 = run("Phase 4: child tables", m.phase4, conn)
    p5 = run("Phase 5: app on UUIDs", m.phase5, conn, set_stage, 10)
    p6 = run("Phase 6: PK swap", m.phase6, conn, dsn)
    extras.append(f"Phase 6: a slow reader held a lock on `orders` for 2.5 s right before the swap. "
                  f"The swap gave up and retried {p6['swap_retries']} time(s) instead of making the app "
                  f"queue behind it.")
    run("Phase 7: contract", m.phase7, conn)
    run("After migration", time.sleep, 5)

    shared.stop.set()
    for t in threads:
        t.join()

    extras.append(f"Consistency mismatches between order_id and order_uuid: after Phase 4 {p4}, "
                  f"after Phase 5 {p5}.")
    checks = verify(conn, shared, seed_max)
    text = report(args, seed_max, phases, shared, checks, extras, samples)
    Path(args.out).write_text(text, encoding="utf-8")
    print("\n" + text)
    failed = [c for c in checks if not c[1]]
    print("ALL CHECKS PASSED" if not failed else f"{len(failed)} CHECK(S) FAILED")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
