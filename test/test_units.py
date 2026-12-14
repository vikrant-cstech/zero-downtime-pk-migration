"""Focused tests for the pieces the load test can't check directly:
the UUIDv7 function, the guard and sync triggers, and the Phase 6 rollback.

Usage:
    python test_units.py          (uses a separate database, pkmig_units)
"""
from __future__ import annotations

import sys
import uuid

import psycopg
from psycopg import errors

import migration as m
from run_test import HERE

ADMIN = "host=127.0.0.1 port=55432 user=postgres password=postgres dbname=postgres"
DSN = ADMIN.replace("dbname=postgres", "dbname=pkmig_units")
RESULTS: list[tuple[str, bool]] = []


def check(name: str, ok: bool) -> None:
    RESULTS.append((name, bool(ok)))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}", flush=True)


def raises(conn, sql, params, exc) -> bool:
    try:
        with conn.transaction():
            conn.execute(sql, params)
    except exc:
        return True
    return False


def fk_targets(conn):
    return sorted(r[0] for r in conn.execute(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE contype = 'f' AND confrelid = 'orders'::regclass AND convalidated").fetchall())


def pk_cols(conn):
    return [r[0] for r in conn.execute("""
        SELECT a.attname FROM pg_index i JOIN pg_attribute a
          ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey)
        WHERE i.indrelid = 'orders'::regclass AND i.indisprimary""").fetchall()]


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    with psycopg.connect(ADMIN, autocommit=True) as admin:
        admin.execute("DROP DATABASE IF EXISTS pkmig_units WITH (FORCE)")
        admin.execute("CREATE DATABASE pkmig_units")
    conn = psycopg.connect(DSN, autocommit=True)
    conn.execute((HERE / "schema.sql").read_text())
    conn.execute("""
        INSERT INTO orders (customer_id, status, total_cents, created_at)
        SELECT g, 'new', 100, timestamptz '2024-01-01 00:00:00+00' + g * interval '1 minute'
        FROM generate_series(1, 1000) g;
        INSERT INTO order_items (order_id, sku, qty, price_cents) SELECT id, 'A', 1, 1 FROM orders;
        INSERT INTO payments (order_id, amount_cents, status) SELECT id, 1, 'ok' FROM orders;
        INSERT INTO shipments (order_id, carrier, status) SELECT id, 'ups', 'x' FROM orders;
    """)

    print("uuid_v7()")
    m.phase0(conn)
    u, ms = conn.execute("SELECT uuid_v7(timestamptz '2025-06-01 12:34:56.789+00'), "
                         "(extract(epoch FROM timestamptz '2025-06-01 12:34:56.789+00') * 1000)::bigint").fetchone()
    check("version nibble is 7", u.version == 7)
    check("variant is RFC 4122", u.variant == uuid.RFC_4122)
    check("first 48 bits are the Unix time in ms", int(u.hex[:12], 16) == ms)
    a, b = conn.execute("SELECT uuid_v7(), uuid_v7()").fetchone()
    check("two calls in the same ms give different values", a != b)

    print("\nPhase 1 guard trigger")
    m.phase1(conn)
    conn.execute("UPDATE orders SET status = 'paid' WHERE id = 10")       # an old, not-yet-backfilled row
    healed, expected_ms = conn.execute(
        "SELECT uuid, (extract(epoch FROM created_at) * 1000)::bigint FROM orders WHERE id = 10").fetchone()
    check("app UPDATE of an un-backfilled row self-heals its uuid", healed is not None)
    check("self-healed uuid is derived from created_at", healed and int(healed.hex[:12], 16) == expected_ms)
    (new_u,) = conn.execute("INSERT INTO orders (customer_id, status, total_cents) "
                            "VALUES (1, 'new', 1) RETURNING uuid").fetchone()
    check("new row gets a uuid from the column default", new_u is not None and new_u.version == 7)
    (null_u,) = conn.execute("INSERT INTO orders (customer_id, status, total_cents, uuid) "
                             "VALUES (1, 'new', 1, NULL) RETURNING uuid").fetchone()
    check("explicit NULL uuid on INSERT is filled in", null_u is not None)
    check("changing an assigned uuid is rejected",
          raises(conn, "UPDATE orders SET uuid = gen_random_uuid() WHERE id = 10", None, errors.RaiseException))
    check("setting an assigned uuid back to NULL is rejected",
          raises(conn, "UPDATE orders SET uuid = NULL WHERE id = 10", None, errors.RaiseException))

    print("\nPhases 2-4")
    m.phase2(conn, simulate_crash=False)
    m.phase3(conn)
    m.phase4(conn)

    print("\nPhase 4 sync trigger")
    o1_id, o1_u = conn.execute("SELECT id, uuid FROM orders WHERE id = 1").fetchone()
    o2_id, o2_u = conn.execute("SELECT id, uuid FROM orders WHERE id = 2").fetchone()
    (got_u,) = conn.execute("INSERT INTO order_items (order_id, sku, qty, price_cents) "
                            "VALUES (%s, 'L', 1, 1) RETURNING order_uuid", (o1_id,)).fetchone()
    check("legacy writer (order_id only): order_uuid is filled in", got_u == o1_u)
    item_id, got_id = conn.execute("INSERT INTO order_items (order_uuid, sku, qty, price_cents) "
                                   "VALUES (%s, 'N', 1, 1) RETURNING id, order_id", (o1_u,)).fetchone()
    check("new writer (order_uuid only): order_id is filled in", got_id == o1_id)
    (got_u,) = conn.execute("UPDATE order_items SET order_id = %s WHERE id = %s RETURNING order_uuid",
                            (o2_id, item_id)).fetchone()
    check("legacy writer moves item via order_id: order_uuid follows", got_u == o2_u)
    (got_id,) = conn.execute("UPDATE order_items SET order_uuid = %s WHERE id = %s RETURNING order_id",
                             (o1_u, item_id)).fetchone()
    check("new writer moves item via order_uuid: order_id follows", got_id == o1_id)
    (got_id, got_u) = conn.execute("UPDATE order_items SET qty = 5 WHERE id = %s RETURNING order_id, order_uuid",
                                   (item_id,)).fetchone()
    check("unrelated UPDATE leaves both references alone", (got_id, got_u) == (o1_id, o1_u))

    print("\nPhase 6 swap, then the rollback from DESIGN.md §7")
    m.phase6(conn, DSN, inject_slow_reader=False)
    check("after swap: PK is (uuid)", pk_cols(conn) == ["uuid"])
    check("after swap: FKs reference orders(uuid)",
          all("REFERENCES orders(uuid)" in d for d in fk_targets(conn)) and len(fk_targets(conn)) == 3)
    rollback = (
        [f"ALTER TABLE {c} DROP CONSTRAINT {c}_order_uuid_fkey" for c in m.CHILDREN]
        + ["ALTER TABLE orders DROP CONSTRAINT orders_pkey",
           "ALTER TABLE orders ADD CONSTRAINT orders_pkey PRIMARY KEY USING INDEX orders_id_key"]
        + [f"ALTER TABLE {c} ADD CONSTRAINT {c}_order_id_fkey FOREIGN KEY (order_id) "
           f"REFERENCES orders (id) NOT VALID" for c in m.CHILDREN])
    m.ddl(conn, "rollback", "reverse swap", rollback, lock_first=["orders"] + m.CHILDREN)
    for c in m.CHILDREN:
        m.online(conn, "rollback", f"{c}: VALIDATE old FK", f"ALTER TABLE {c} VALIDATE CONSTRAINT {c}_order_id_fkey")
    check("after rollback: PK is (id) again", pk_cols(conn) == ["id"])
    check("after rollback: FKs reference orders(id) and are validated",
          all("REFERENCES orders(id)" in d for d in fk_targets(conn)) and len(fk_targets(conn)) == 3)
    (oid,) = conn.execute("INSERT INTO orders (customer_id, status, total_cents) VALUES (1,'new',1) "
                          "RETURNING id").fetchone()
    conn.execute("INSERT INTO order_items (order_id, sku, qty, price_cents) VALUES (%s,'R',1,1)", (oid,))
    check("after rollback: legacy writes still work", True)
    (has_uuid_idx,) = conn.execute("SELECT count(*) FROM pg_indexes WHERE tablename = 'orders' "
                                   "AND indexdef LIKE '%%(uuid)%%'").fetchone()
    check("after rollback: the uuid unique index is gone, so it must be rebuilt before a retry",
          has_uuid_idx == 0)

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
