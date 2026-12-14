"""A fake application that keeps reading and writing while the migration runs.

Stage "v1" is the old app: it only knows integer ids.
Stage "v2" is the new app (feature flag on in Phase 5): it uses UUIDs, still
accepts legacy integer ids on reads, and never touches child.order_id.

Each operation is one transaction with no retries, so any error counts as a dropped request.
"""
from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass, field

import psycopg

WRITE_OPS = {"create", "update", "add_item", "ship", "delete"}
OP_WEIGHTS = {"create": 25, "update": 30, "read": 30, "add_item": 7, "ship": 3, "delete": 5}


@dataclass
class Shared:
    stage: str = "v1"
    stop: threading.Event = field(default_factory=threading.Event)
    records: list = field(default_factory=list)        # (wall_time, op, ms, error, stage)
    created: set = field(default_factory=set)           # order ids created and committed by the app
    deleted: set = field(default_factory=set)           # order ids deleted and committed by the app
    lock: threading.Lock = field(default_factory=threading.Lock)


def order_uuid_by_id(conn, oid):
    row = conn.execute("SELECT uuid FROM orders WHERE id = %s", (oid,)).fetchone()
    return row[0] if row else None


def op_create(conn, stage, rng, mine, seed_max):
    cust, total = rng.randint(1, 100_000), rng.randint(100, 50_000)
    if stage == "v1":
        (oid,) = conn.execute(
            "INSERT INTO orders (customer_id, status, total_cents) VALUES (%s, 'new', %s) RETURNING id",
            (cust, total)).fetchone()
        for _ in range(2):
            conn.execute("INSERT INTO order_items (order_id, sku, qty, price_cents) VALUES (%s, %s, %s, %s)",
                         (oid, f"SKU-{rng.randint(1, 5000)}", rng.randint(1, 4), rng.randint(100, 10_000)))
        conn.execute("INSERT INTO payments (order_id, amount_cents, status) VALUES (%s, %s, 'authorized')",
                     (oid, total))
    else:
        oid, ou = conn.execute(
            "INSERT INTO orders (customer_id, status, total_cents) VALUES (%s, 'new', %s) RETURNING id, uuid",
            (cust, total)).fetchone()
        for _ in range(2):
            conn.execute("INSERT INTO order_items (order_uuid, sku, qty, price_cents) VALUES (%s, %s, %s, %s)",
                         (ou, f"SKU-{rng.randint(1, 5000)}", rng.randint(1, 4), rng.randint(100, 10_000)))
        conn.execute("INSERT INTO payments (order_uuid, amount_cents, status) VALUES (%s, %s, 'authorized')",
                     (ou, total))
    return ("created", oid)


def pick_order(rng, mine, seed_max):
    if mine and rng.random() < 0.5:
        return rng.choice(mine)
    return rng.randint(1, seed_max)


def op_update(conn, stage, rng, mine, seed_max):
    oid = pick_order(rng, mine, seed_max)
    status = rng.choice(["paid", "packed", "shipped", "delivered"])
    if stage == "v1":
        conn.execute("UPDATE orders SET status = %s, updated_at = now() WHERE id = %s", (status, oid))
    else:
        ou = order_uuid_by_id(conn, oid)          # legacy id -> uuid, as an API gateway would
        conn.execute("UPDATE orders SET status = %s, updated_at = now() WHERE uuid = %s", (status, ou))


def op_read(conn, stage, rng, mine, seed_max):
    oid = pick_order(rng, mine, seed_max)
    if stage == "v1":
        conn.execute("""SELECT o.id, o.status, count(i.id) FROM orders o
                        LEFT JOIN order_items i ON i.order_id = o.id
                        WHERE o.id = %s GROUP BY o.id, o.status""", (oid,)).fetchall()
    else:
        ou = order_uuid_by_id(conn, oid)
        conn.execute("""SELECT o.uuid, o.status, count(i.id) FROM orders o
                        LEFT JOIN order_items i ON i.order_uuid = o.uuid
                        WHERE o.uuid = %s GROUP BY o.uuid, o.status""", (ou,)).fetchall()


def op_add_item(conn, stage, rng, mine, seed_max):
    oid = pick_order(rng, mine, seed_max)
    args = (f"SKU-{rng.randint(1, 5000)}", rng.randint(1, 4), rng.randint(100, 10_000))
    if stage == "v1":
        conn.execute("INSERT INTO order_items (order_id, sku, qty, price_cents) VALUES (%s, %s, %s, %s)",
                     (oid, *args))
    else:
        conn.execute("INSERT INTO order_items (order_uuid, sku, qty, price_cents) VALUES (%s, %s, %s, %s)",
                     (order_uuid_by_id(conn, oid), *args))


def op_ship(conn, stage, rng, mine, seed_max):
    oid = pick_order(rng, mine, seed_max)
    carrier = rng.choice(["ups", "dhl", "fedex"])
    if stage == "v1":
        conn.execute("INSERT INTO shipments (order_id, carrier, status) VALUES (%s, %s, 'label')", (oid, carrier))
    else:
        conn.execute("INSERT INTO shipments (order_uuid, carrier, status) VALUES (%s, %s, 'label')",
                     (order_uuid_by_id(conn, oid), carrier))


def op_delete(conn, stage, rng, mine, seed_max):
    if not mine:
        return None
    oid = mine[-1]                                   # only this worker touches the children of its own orders
    if stage == "v1":
        for child in ("order_items", "payments", "shipments"):
            conn.execute(f"DELETE FROM {child} WHERE order_id = %s", (oid,))
        conn.execute("DELETE FROM orders WHERE id = %s", (oid,))
    else:
        ou = order_uuid_by_id(conn, oid)
        for child in ("order_items", "payments", "shipments"):
            conn.execute(f"DELETE FROM {child} WHERE order_uuid = %s", (ou,))
        conn.execute("DELETE FROM orders WHERE uuid = %s", (ou,))
    return ("deleted", oid)


OPS = {"create": op_create, "update": op_update, "read": op_read,
       "add_item": op_add_item, "ship": op_ship, "delete": op_delete}


def worker(dsn: str, wid: int, shared: Shared, seed_max: int) -> None:
    rng = random.Random(wid)
    mine: list[int] = []
    names, weights = list(OP_WEIGHTS), list(OP_WEIGHTS.values())
    with psycopg.connect(dsn, autocommit=True, application_name="pkmig-app") as conn:
        conn.execute("SET statement_timeout = '5s'")       # app-side invariant from DESIGN.md §5
        while not shared.stop.is_set():
            stage = shared.stage
            op = rng.choices(names, weights)[0]
            err, result = None, None
            t0 = time.perf_counter()
            try:
                with conn.transaction():
                    result = OPS[op](conn, stage, rng, mine, seed_max)
            except Exception as e:  # noqa: BLE001  - every failure is a dropped request
                err = f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"
            ms = (time.perf_counter() - t0) * 1000
            if err is None and result:
                kind, oid = result
                with shared.lock:
                    if kind == "created":
                        mine.append(oid)
                        shared.created.add(oid)
                    else:
                        mine.remove(oid)
                        shared.deleted.add(oid)
            shared.records.append((time.time(), op, ms, err, stage))
            time.sleep(0.002)


def start(dsn: str, workers: int, seed_max: int) -> tuple[Shared, list[threading.Thread]]:
    shared = Shared()
    threads = [threading.Thread(target=worker, args=(dsn, i, shared, seed_max), daemon=True)
               for i in range(workers)]
    for t in threads:
        t.start()
    return shared, threads
