# Test results

- PostgreSQL 16 in Docker, 1,000,000 orders + about 5,000,000 child rows
- 12 app workers writing and reading the whole time, each request = one transaction, **no retries**

## Verdict

| Check | Result | Detail |
|---|---|---|
| orders primary key is (uuid) | ✅ PASS | ['uuid'] |
| 3 child FKs reference orders(uuid) and are VALIDATED | ✅ PASS | order_items: FOREIGN KEY (order_uuid) REFERENCES orders(uuid) validated=True; payments: FOREIGN KEY (order_uuid) REFERENCES orders(uuid) validated=True; shipments: FOREIGN KEY (order_uuid) REFERENCES orders(uuid) validated=True |
| every orders.uuid is a version-7 UUID | ✅ PASS | 0 non-v7 |
| backfilled UUIDs encode the row's created_at (time-ordered) | ✅ PASS | 0 mismatches among 1,000,000 pre-existing rows |
| no duplicate UUIDs | ✅ PASS | 0 |
| legacy integer id still uniquely indexed (orders_id_key) | ✅ PASS |  |
| child order_id columns dropped (Phase 7) | ✅ PASS | [] |
| order_items: no orphan rows | ✅ PASS | 0 orphans |
| payments: no orphan rows | ✅ PASS | 0 orphans |
| shipments: no orphan rows | ✅ PASS | 0 orphans |
| no lost writes: every order the app created still exists | ✅ PASS | 24,683 of 24,683 found |
| no lost deletes: every order the app deleted is gone | ✅ PASS | 0 still present |
| app-created orders kept their items and payment through the migration | ✅ PASS | 0 orders with missing children |
| ZERO app requests failed during the migration | ✅ PASS | 0 errors out of 122,759 requests |
| SET NOT NULL skipped the table scan (PostgreSQL said so) | ✅ PASS | 4 of 4 SET NOT NULL steps: 'existing constraints on column "orders.uuid" are sufficient to prove that it does not contain nulls' |

## App traffic during each phase

Latency is for write transactions (create/update/delete/add item/ship). *What the app waited on* comes from sampling `pg_stat_activity` every 200 ms: `Lock:*` is waiting for a lock, `IO:*` / `LWLock:WAL*` is waiting for the disk, `CPU:running` is doing work.

| Phase | Duration | Requests/s | Writes | Errors | Write p50 | Write p99 | Write max | What the app waited on |
|---|---|---|---|---|---|---|---|---|
| Baseline (no migration) | 5.0 s | 1,331 | 4,660 | 0 | 6.1 ms | 20.7 ms | 273 ms | LWLock:WALWrite 81%, IO:WALSync 13%, CPU:running 4% |
| Phase 0: prep | 0.0 s | 1,879 | 49 | 0 | 4.9 ms | 7.5 ms | 7 ms | - |
| Phase 1: expand | 0.0 s | 1,241 | 27 | 0 | 6.8 ms | 13.3 ms | 13 ms | Lock:relation 100% |
| Phase 2: backfill orders | 8.8 s | 1,517 | 9,385 | 0 | 5.8 ms | 25.0 ms | 260 ms | LWLock:WALWrite 75%, IO:WALSync 15%, CPU:running 5% |
| Phase 3: index + NOT NULL | 1.2 s | 712 | 630 | 0 | 10.5 ms | 226.0 ms | 227 ms | LWLock:WALWrite 85%, IO:WALSync 9%, IO:WALWrite 2% |
| Phase 4: child tables | 120.7 s | 563 | 47,675 | 0 | 6.7 ms | 226.0 ms | 22833 ms | LWLock:WALWrite 81%, LWLock:WALInsert 8%, IO:WALSync 7% |
| Phase 5: app on UUIDs | 13.2 s | 1,250 | 11,576 | 0 | 6.6 ms | 22.4 ms | 297 ms | LWLock:WALWrite 76%, IO:WALSync 16%, CPU:running 5% |
| Phase 6: PK swap | 8.1 s | 1,125 | 6,377 | 0 | 6.7 ms | 142.0 ms | 277 ms | LWLock:WALWrite 52%, Lock:relation 23%, IO:WALSync 14% |
| Phase 7: contract | 0.1 s | 1,422 | 119 | 0 | 6.4 ms | 15.1 ms | 17 ms | CPU:running 50%, IO:WALSync 50% |
| After migration | 5.0 s | 1,597 | 5,511 | 0 | 5.3 ms | 9.5 ms | 291 ms | LWLock:WALWrite 55%, IO:WALSync 26%, CPU:running 11% |
| **Total** | 162.3 s | 756 | 86,011 | 0 | 6.4 ms | 158.2 ms | 22833 ms | LWLock:WALWrite 79%, IO:WALSync 8%, LWLock:WALInsert 6% |

## Every migration step

Steps marked *online* take locks that never block writes. For the rest, the time shown is how long the transaction held its lock.

| Phase | Step | Time | Lock retries | Note |
|---|---|---|---|---|
| 0 | aggressive autovacuum on orders | 6.2 ms |  |  |
| 0 | aggressive autovacuum on order_items | 4.5 ms |  |  |
| 0 | aggressive autovacuum on payments | 5.0 ms |  |  |
| 0 | aggressive autovacuum on shipments | 4.0 ms |  |  |
| 1 | ADD COLUMN uuid + SET DEFAULT uuid_v7() | 9.9 ms |  |  |
| 1 | CREATE TRIGGER orders_uuid_guard | 10.1 ms |  |  |
| 2 | backfill orders_uuid | 432.2 ms |  | (41,033 rows, 5 batches, slowest batch 90 ms) |
| 2 | backfill orders_uuid | 8,412.0 ms |  | (958,587 rows, 53 batches, slowest batch 340 ms) |
| 3 | CREATE UNIQUE INDEX CONCURRENTLY orders_uuid_key | 759.6 ms |  | (online, does not block writes) |
| 3 | sweep stragglers left by SKIP LOCKED | 1.6 ms |  | (0 rows) |
| 3 | orders: ADD CHECK (uuid IS NOT NULL) NOT VALID | 6.2 ms |  |  |
| 3 | orders: VALIDATE CONSTRAINT orders_uuid_not_null | 58.0 ms |  | (online, does not block writes) |
| 3 | orders: SET NOT NULL uuid (scan skipped) | 18.5 ms |  |  |
| 3 | orders: DROP redundant CHECK | 23.7 ms |  |  |
| 3 | CREATE UNIQUE INDEX CONCURRENTLY orders_id_key (spare, for rollback) | 346.3 ms |  | (online, does not block writes) |
| 4 | order_items: ADD COLUMN order_uuid | 9.9 ms |  |  |
| 4 | order_items: CREATE TRIGGER sync_order_ref | 9.5 ms |  |  |
| 4 | backfill order_items_order_uuid | 64,881.4 ms |  | (3,009,959 rows, 252 batches, slowest batch 12045 ms) |
| 4 | order_items: CREATE INDEX CONCURRENTLY on order_uuid | 1,766.7 ms |  | (online, does not block writes) |
| 4 | order_items: ADD CHECK (order_uuid IS NOT NULL) NOT VALID | 15.7 ms |  |  |
| 4 | order_items: VALIDATE CONSTRAINT order_items_order_uuid_not_null | 172.8 ms |  | (online, does not block writes) |
| 4 | order_items: SET NOT NULL order_uuid (scan skipped) | 8.3 ms |  |  |
| 4 | order_items: DROP redundant CHECK | 7.2 ms |  |  |
| 4 | order_items: consistency check | 0.0 ms |  | (mismatches = 0) |
| 4 | payments: ADD COLUMN order_uuid | 19.1 ms |  |  |
| 4 | payments: CREATE TRIGGER sync_order_ref | 6.1 ms |  |  |
| 4 | backfill payments_order_uuid | 12,492.3 ms |  | (1,012,972 rows, 58 batches, slowest batch 2829 ms) |
| 4 | payments: CREATE INDEX CONCURRENTLY on order_uuid | 27,334.3 ms |  | (online, does not block writes) |
| 4 | payments: ADD CHECK (order_uuid IS NOT NULL) NOT VALID | 8.2 ms |  |  |
| 4 | payments: VALIDATE CONSTRAINT payments_order_uuid_not_null | 64.9 ms |  | (online, does not block writes) |
| 4 | payments: SET NOT NULL order_uuid (scan skipped) | 16.5 ms |  |  |
| 4 | payments: DROP redundant CHECK | 24.2 ms |  |  |
| 4 | payments: consistency check | 0.0 ms |  | (mismatches = 0) |
| 4 | shipments: ADD COLUMN order_uuid | 13.5 ms |  |  |
| 4 | shipments: CREATE TRIGGER sync_order_ref | 7.1 ms |  |  |
| 4 | backfill shipments_order_uuid | 9,755.4 ms |  | (1,002,287 rows, 56 batches, slowest batch 424 ms) |
| 4 | shipments: CREATE INDEX CONCURRENTLY on order_uuid | 498.3 ms |  | (online, does not block writes) |
| 4 | shipments: ADD CHECK (order_uuid IS NOT NULL) NOT VALID | 7.9 ms |  |  |
| 4 | shipments: VALIDATE CONSTRAINT shipments_order_uuid_not_null | 49.1 ms |  | (online, does not block writes) |
| 4 | shipments: SET NOT NULL order_uuid (scan skipped) | 7.0 ms |  |  |
| 4 | shipments: DROP redundant CHECK | 6.2 ms |  |  |
| 4 | shipments: consistency check | 0.0 ms |  | (mismatches = 0) |
| 5 | feature flag: app switched to uuid reads/writes (v2) | 0.0 ms |  |  |
| 6 | preflight checks passed | 0.0 ms |  |  |
| 6 | PK SWAP (drop old FKs, PK USING INDEX, new FKs NOT VALID) | 32.1 ms | 6 | (all locks held for 25.3 ms) |
| 6 | order_items: VALIDATE new FK | 857.0 ms |  | (online, does not block writes) |
| 6 | payments: VALIDATE new FK | 561.1 ms |  | (online, does not block writes) |
| 6 | shipments: VALIDATE new FK | 679.8 ms |  | (online, does not block writes) |
| 7 | order_items: DROP sync trigger + DROP COLUMN order_id | 31.6 ms |  |  |
| 7 | payments: DROP sync trigger + DROP COLUMN order_id | 16.5 ms |  |  |
| 7 | shipments: DROP sync trigger + DROP COLUMN order_id | 14.5 ms |  |  |
| 7 | guard trigger reduced to immutability check | 0.0 ms |  |  |
| 7 | reset autovacuum on orders | 5.3 ms |  |  |
| 7 | reset autovacuum on order_items | 8.5 ms |  |  |
| 7 | reset autovacuum on payments | 5.2 ms |  |  |
| 7 | reset autovacuum on shipments | 5.3 ms |  |  |

## Fault injection

- Phase 2: the backfill was stopped after 5 batches (simulated crash) and resumed from its checkpoint.
- Phase 3: 0 rows were skipped by `SKIP LOCKED` because the app held them, and were caught by the sweep.
- Phase 6: a slow reader held a lock on `orders` for 2.5 s right before the swap. The swap gave up and retried 6 time(s) instead of making the app queue behind it.
- Consistency mismatches between order_id and order_uuid: after Phase 4 {'order_items': 0, 'payments': 0, 'shipments': 0}, after Phase 5 {'order_items': 0, 'payments': 0, 'shipments': 0}.
