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
| no lost writes: every order the app created still exists | ✅ PASS | 51,009 of 51,009 found |
| no lost deletes: every order the app deleted is gone | ✅ PASS | 0 still present |
| app-created orders kept their items and payment through the migration | ✅ PASS | 0 orders with missing children |
| ZERO app requests failed during the migration | ✅ PASS | 0 errors out of 252,787 requests |
| SET NOT NULL skipped the table scan (PostgreSQL said so) | ✅ PASS | 4 of 4 SET NOT NULL steps: 'existing constraints on column "orders.uuid" are sufficient to prove that it does not contain nulls' |

## App traffic during each phase

Latency is for write transactions (create/update/delete/add item/ship). *What the app waited on* comes from sampling `pg_stat_activity` every 200 ms: `Lock:*` is waiting for a lock, `IO:*` / `LWLock:WAL*` is waiting for the disk, `CPU:running` is doing work.

| Phase | Duration | Requests/s | Writes | Errors | Write p50 | Write p99 | Write max | What the app waited on |
|---|---|---|---|---|---|---|---|---|
| Baseline (no migration) | 5.0 s | 2,001 | 6,979 | 0 | 3.8 ms | 7.8 ms | 252 ms | LWLock:WALWrite 56%, IO:WALSync 24%, CPU:running 16% |
| Phase 0: prep | 0.0 s | 2,065 | 57 | 0 | 3.7 ms | 5.8 ms | 6 ms | - |
| Phase 1: expand | 0.0 s | 1,660 | 25 | 0 | 4.9 ms | 11.2 ms | 11 ms | IO:WALSync 33%, CPU:running 33%, LWLock:WALWrite 33% |
| Phase 2: backfill orders | 20.8 s | 1,531 | 22,356 | 0 | 5.0 ms | 21.5 ms | 283 ms | LWLock:WALWrite 75%, IO:WALSync 15%, CPU:running 6% |
| Phase 3: index + NOT NULL | 0.9 s | 923 | 605 | 0 | 10.9 ms | 50.7 ms | 56 ms | LWLock:WALWrite 73%, IO:WALSync 13%, CPU:running 8% |
| Phase 4: child tables | 174.9 s | 1,018 | 124,757 | 0 | 5.8 ms | 40.4 ms | 22034 ms | LWLock:WALWrite 82%, IO:WALSync 10%, CPU:running 4% |
| Phase 5: app on UUIDs | 12.5 s | 1,039 | 9,217 | 0 | 10.7 ms | 22.4 ms | 281 ms | LWLock:WALWrite 78%, IO:WALSync 13%, CPU:running 7% |
| Phase 6: PK swap | 7.9 s | 1,153 | 6,471 | 0 | 5.8 ms | 34.2 ms | 169 ms | LWLock:WALWrite 63%, Lock:relation 16%, IO:WALSync 13% |
| Phase 7: contract | 0.1 s | 1,253 | 142 | 0 | 7.0 ms | 20.4 ms | 22 ms | - |
| After migration | 5.0 s | 1,906 | 6,619 | 0 | 4.4 ms | 7.6 ms | 13 ms | LWLock:WALWrite 44%, IO:WALSync 32%, CPU:running 23% |
| **Total** | 227.3 s | 1,112 | 177,229 | 0 | 5.5 ms | 32.1 ms | 22034 ms | LWLock:WALWrite 80%, IO:WALSync 11%, CPU:running 4% |

## Every migration step

Steps marked *online* take locks that never block writes. For the rest, the time shown is how long the transaction held its lock.

| Phase | Step | Time | Lock retries | Note |
|---|---|---|---|---|
| 0 | aggressive autovacuum on orders | 4.6 ms |  |  |
| 0 | aggressive autovacuum on order_items | 3.7 ms |  |  |
| 0 | aggressive autovacuum on payments | 4.1 ms |  |  |
| 0 | aggressive autovacuum on shipments | 3.7 ms |  |  |
| 1 | ADD COLUMN uuid + SET DEFAULT uuid_v7() | 7.1 ms |  |  |
| 1 | CREATE TRIGGER orders_uuid_guard | 7.7 ms |  |  |
| 2 | backfill orders_uuid | 957.9 ms |  | (41,028 rows, 5 batches, slowest batch 85 ms, 0.5 s paused for the WAL budget, 0 batches timed out and retried) |
| 2 | backfill orders_uuid | 19,856.3 ms |  | (956,981 rows, 58 batches, slowest batch 315 ms, 11.0 s paused for the WAL budget, 0 batches timed out and retried) |
| 3 | CREATE UNIQUE INDEX CONCURRENTLY orders_uuid_key | 401.4 ms |  | (online, does not block writes) |
| 3 | sweep stragglers left by SKIP LOCKED | 47.3 ms |  | (1 rows) |
| 3 | orders: ADD CHECK (uuid IS NOT NULL) NOT VALID | 27.1 ms |  |  |
| 3 | orders: VALIDATE CONSTRAINT orders_uuid_not_null | 59.6 ms |  | (online, does not block writes) |
| 3 | orders: SET NOT NULL uuid (scan skipped) | 13.5 ms |  |  |
| 3 | orders: DROP redundant CHECK | 22.1 ms |  |  |
| 3 | CREATE UNIQUE INDEX CONCURRENTLY orders_id_key (spare, for rollback) | 299.3 ms |  | (online, does not block writes) |
| 4 | order_items: ADD COLUMN order_uuid | 12.3 ms |  |  |
| 4 | order_items: CREATE TRIGGER sync_order_ref | 11.3 ms |  |  |
| 4 | backfill order_items_order_uuid | 80,491.6 ms |  | (3,020,204 rows, 169 batches, slowest batch 3693 ms, 45.8 s paused for the WAL budget, 0 batches timed out and retried) |
| 4 | order_items: CREATE INDEX CONCURRENTLY on order_uuid | 1,445.7 ms |  | (online, does not block writes) |
| 4 | order_items: ADD CHECK (order_uuid IS NOT NULL) NOT VALID | 23.5 ms | 2 |  |
| 4 | order_items: VALIDATE CONSTRAINT order_items_order_uuid_not_null | 157.1 ms |  | (online, does not block writes) |
| 4 | order_items: SET NOT NULL order_uuid (scan skipped) | 5.7 ms |  |  |
| 4 | order_items: DROP redundant CHECK | 6.9 ms |  |  |
| 4 | order_items: consistency check | 0.0 ms |  | (mismatches = 0) |
| 4 | payments: ADD COLUMN order_uuid | 19.5 ms |  |  |
| 4 | payments: CREATE TRIGGER sync_order_ref | 6.1 ms |  |  |
| 4 | backfill payments_order_uuid | 36,222.7 ms |  | (1,031,050 rows, 102 batches, slowest batch 1416 ms, 15.5 s paused for the WAL budget, 0 batches timed out and retried) |
| 4 | payments: CREATE INDEX CONCURRENTLY on order_uuid | 26,546.8 ms |  | (online, does not block writes) |
| 4 | payments: ADD CHECK (order_uuid IS NOT NULL) NOT VALID | 130.7 ms |  |  |
| 4 | payments: VALIDATE CONSTRAINT payments_order_uuid_not_null | 50.2 ms |  | (online, does not block writes) |
| 4 | payments: SET NOT NULL order_uuid (scan skipped) | 8.4 ms |  |  |
| 4 | payments: DROP redundant CHECK | 6.9 ms |  |  |
| 4 | payments: consistency check | 0.0 ms |  | (mismatches = 0) |
| 4 | shipments: ADD COLUMN order_uuid | 5.1 ms |  |  |
| 4 | shipments: CREATE TRIGGER sync_order_ref | 4.5 ms |  |  |
| 4 | backfill shipments_order_uuid | 25,417.8 ms |  | (1,005,649 rows, 56 batches, slowest batch 338 ms, 15.6 s paused for the WAL budget, 0 batches timed out and retried) |
| 4 | shipments: CREATE INDEX CONCURRENTLY on order_uuid | 421.5 ms |  | (online, does not block writes) |
| 4 | shipments: ADD CHECK (order_uuid IS NOT NULL) NOT VALID | 21.9 ms |  |  |
| 4 | shipments: VALIDATE CONSTRAINT shipments_order_uuid_not_null | 45.4 ms |  | (online, does not block writes) |
| 4 | shipments: SET NOT NULL order_uuid (scan skipped) | 12.2 ms |  |  |
| 4 | shipments: DROP redundant CHECK | 10.3 ms |  |  |
| 4 | shipments: consistency check | 0.0 ms |  | (mismatches = 0) |
| 5 | feature flag: app switched to uuid reads/writes (v2) | 0.0 ms |  |  |
| 6 | preflight checks passed | 0.0 ms |  |  |
| 6 | PK SWAP (drop old FKs, PK USING INDEX, new FKs NOT VALID) | 38.4 ms | 5 | (all locks held for 32.7 ms) |
| 6 | order_items: VALIDATE new FK | 1,019.2 ms |  | (online, does not block writes) |
| 6 | payments: VALIDATE new FK | 498.7 ms |  | (online, does not block writes) |
| 6 | shipments: VALIDATE new FK | 327.7 ms |  | (online, does not block writes) |
| 7 | order_items: DROP sync trigger + DROP COLUMN order_id | 59.7 ms |  |  |
| 7 | payments: DROP sync trigger + DROP COLUMN order_id | 22.8 ms |  |  |
| 7 | shipments: DROP sync trigger + DROP COLUMN order_id | 15.7 ms |  |  |
| 7 | guard trigger reduced to immutability check | 0.0 ms |  |  |
| 7 | reset autovacuum on orders | 7.7 ms |  |  |
| 7 | reset autovacuum on order_items | 7.4 ms |  |  |
| 7 | reset autovacuum on payments | 5.5 ms |  |  |
| 7 | reset autovacuum on shipments | 4.8 ms |  |  |

## Fault injection

- Phase 2: the backfill was stopped after 5 batches (simulated crash) and resumed from its checkpoint.
- Phase 3: 1 rows were skipped by `SKIP LOCKED` because the app held them, and were caught by the sweep.
- Phase 6: a slow reader held a lock on `orders` for 2.5 s right before the swap. The swap gave up and retried 5 time(s) instead of making the app queue behind it.
- Consistency mismatches between order_id and order_uuid: after Phase 4 {'order_items': 0, 'payments': 0, 'shipments': 0}, after Phase 5 {'order_items': 0, 'payments': 0, 'shipments': 0}.
