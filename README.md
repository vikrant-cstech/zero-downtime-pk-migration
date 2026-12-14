# Zero-Downtime Primary Key Migration: BIGINT → UUID

This repo answers **Challenge #1**: change a 500M-row table's primary key from a sequential integer to a UUID, with zero writes dropped and no full-table lock.

👉 **The full design document is [DESIGN.md](DESIGN.md).**

## TL;DR

- **Pattern:** expand → migrate → contract on PostgreSQL 16, in 8 phases. Every phase except the last can be reversed.
- **No slow step blocks writes.** Backfill runs in resumable batches (`FOR UPDATE SKIP LOCKED`, so it never waits on app locks), throttled on replica lag and a WAL budget. Indexes are built `CONCURRENTLY`. `NOT NULL` and FKs are added `NOT VALID` and then validated online.
- **Every write-blocking lock changes only the catalog** (milliseconds), runs under `lock_timeout = 200ms`, and retries. A stuck DDL statement gives up instead of queueing traffic.
- **The PK swap is one metadata-only transaction:** `ADD PRIMARY KEY USING INDEX` on a prebuilt unique index, with old and new FKs swapped atomically.
- **UUIDv7** (time-ordered) instead of v4, to keep the B-tree append-mostly. Existing rows get v7 values derived from `created_at`.
- **Rollback stays cheap.** A spare unique index on the old `id` makes reversing the swap a metadata-only operation too.
- **Covers more than the database:** child tables, app dual-read, cache keys, CDC replica identity, capacity, monitoring, abort criteria, testing, and how the plan changes on MySQL (gh-ost).

## Contents of DESIGN.md

1. Summary
2. Context and assumptions
3. Goals and non-goals
4. Design at a glance (phase diagram, schema state per phase)
5. Lock budget: the zero-downtime rule
6. Detailed plan (Phases 0 to 7, with SQL and the backfill driver)
7. Rollback plan
8. Capacity and duration estimates
9. Observability and abort criteria
10. Testing strategy
11. Risks and mitigations
12. Alternatives considered (including MySQL/InnoDB)
13. Runbook checklist
14. Validation: running the plan for real

## Tested, not just written

The plan was run end to end on PostgreSQL 16 with 1M orders while a fake app wrote nonstop, with a crash and a lock-holding slow reader injected on purpose. Result: **0 failed requests out of 252,787, no lost data, a 33 ms PK swap, and write p99 under 51 ms in every phase.** The tests also found and fixed 4 bugs in the first draft of the design, including a deadlock in the PK swap. See [DESIGN.md §14](DESIGN.md#14-validation-running-the-plan-for-real), [test/RESULTS.md](test/RESULTS.md), and [test/README.md](test/README.md) to run it yourself.
