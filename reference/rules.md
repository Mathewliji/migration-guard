# Migration Guard rules

Severity: **⛔ BLOCK** (will cause downtime, failure or data loss: don't ship as is) · **⚠️ REVIEW** (risky on large tables or depends on context) · **ℹ️ INFO** (good practice).

Lock rules don't apply to tables created in the same migration (they're empty). Tables passed with `--small-tables` get lock rules downgraded to INFO; breaking-change rules (drops, renames) stay.

| Rule | Severity | What | Why it hurts | Safe approach |
|---|---|---|---|---|
| MG001 | ⛔ | `CREATE INDEX` without `CONCURRENTLY` (incl. indexes created implicitly by Django `ForeignKey`/`db_index`, Rails `add_reference`) | SHARE lock: all INSERT/UPDATE/DELETE wait until the build ends: minutes on big tables | `CREATE INDEX CONCURRENTLY`, outside a transaction |
| MG002 | ⛔ | `ADD COLUMN ... NOT NULL` without a database default (Alembic `default=` is Python-only!) | Fails on any non-empty table | Constant default (instant on PG 11+), or nullable then backfill then validated constraint |
| MG003 | ⛔ / ⚠️ | Column type change | Usually a full table rewrite under ACCESS EXCLUSIVE (no reads or writes); may break code. Widening varchar, varchar→text, or raising numeric precision with the same scale is metadata-only (⚠️) | Expand/contract: new column, dual-write, backfill, switch, drop |
| MG004 | ⛔ / ⚠️ | `DROP COLUMN` | Running code (including the old version during a rolling deploy) breaks. ⛔ when code still uses it | Two deploys: stop using it (Rails `ignored_columns`, Django `SeparateDatabaseAndState`), then drop |
| MG005 | ⛔ | Rename column or table | Breaks the running app the moment it runs | Expand/contract, or keep the DB name (`db_column`, `db_table`, `table_name`) |
| MG006 | ⚠️ | Foreign key added without `NOT VALID` | Validates every row while blocking writes on both tables | `ADD CONSTRAINT ... NOT VALID`, then `VALIDATE CONSTRAINT` separately |
| MG007 | ⚠️ | `SET NOT NULL` on an existing column | Full scan under ACCESS EXCLUSIVE | `CHECK (col IS NOT NULL) NOT VALID` → `VALIDATE` → `SET NOT NULL` (PG 12+ skips the scan) |
| MG008 | ⛔ | Volatile default (`gen_random_uuid()`, `random()`, `clock_timestamp()`, serial/identity, stored generated column) | Rewrites every row under ACCESS EXCLUSIVE | Add nullable, backfill in batches, then set default for new rows |
| MG009 | ⚠️ | Data change in a migration (`UPDATE`, `DELETE`, `INSERT…SELECT`, Django `RunPython`) | One long transaction: row locks, bloat, deploy timeouts | Separate step, batches of ~1,000 rows, short transactions |
| MG010 | ℹ️ | No `lock_timeout` while touching existing tables | A DDL lock waiting behind a slow query blocks every query queued behind it | `SET lock_timeout = '5s'` and retry |
| MG011 | ⚠️ | `UNIQUE` / `PRIMARY KEY` constraint added directly | Builds the index while blocking writes | `CREATE UNIQUE INDEX CONCURRENTLY`, then `ADD CONSTRAINT ... USING INDEX` |
| MG012 | ⛔ / ℹ️ | `CONCURRENTLY` inside a transaction | Postgres rejects it, so the migration fails | Alembic `autocommit_block()`, Django `atomic = False`, Rails `disable_ddl_transaction!`, Knex `config.transaction = false`; Flyway/Prisma: separate migration |
| MG013 | ⚠️ | `DROP INDEX` without `CONCURRENTLY` | ACCESS EXCLUSIVE lock | `DROP INDEX CONCURRENTLY` |
| MG014 | ⚠️ | Django `AddField` with a callable default (`uuid.uuid4`, `timezone.now`) | Every existing row gets the **same** value; `unique=True` makes it fail | `null=True`, backfill per row, then non-null |
| MG015 | ⚠️ | Django `AlterField` | Could be harmless or a rewrite; the operation alone doesn't say | Check `sqlmigrate` output with `--stdin` |
| MG016 | ⚠️ | `CHECK` constraint without `NOT VALID` | Full scan while blocking writes | `NOT VALID`, then `VALIDATE CONSTRAINT` |
| MG017 | ⛔ | `DROP TABLE` | Permanent data loss; breaks code still using it | Stop using it, rename to `_deprecated_*` for a release, then drop |
| MG018 | ⛔ | `TRUNCATE` | Deletes all rows; ACCESS EXCLUSIVE | Don't do it in a migration |
| MG019 | ℹ️ | No working rollback (empty `downgrade`, `RunSQL`/`RunPython` without reverse, Rails `remove_column` without type in `change`) | A bad deploy can't be rolled back automatically | Write the reverse step (or `noop` when nothing needs undoing) |
| MG101 | ⚠️ | MySQL `ALTER` adding an index without `ALGORITHM`/`LOCK` | MySQL may silently choose a copying or locking strategy | `ALGORITHM=INPLACE, LOCK=NONE`, or gh-ost / pt-online-schema-change |

## Lock cheat-sheet (PostgreSQL)

| Lock | Taken by | Blocks |
|---|---|---|
| ACCESS EXCLUSIVE | most `ALTER TABLE`, `DROP`, `TRUNCATE`, `DROP INDEX`, `SET NOT NULL`, type changes | everything, including SELECT |
| SHARE | `CREATE INDEX` (non-concurrent) | INSERT, UPDATE, DELETE |
| SHARE ROW EXCLUSIVE | `ADD FOREIGN KEY` (both tables) | writes |
| SHARE UPDATE EXCLUSIVE | `CREATE INDEX CONCURRENTLY`, `VALIDATE CONSTRAINT` | other DDL only; reads and writes continue |

Even a brief ACCESS EXCLUSIVE lock is dangerous if it **waits**: while it queues behind a long-running query, every new query on the table queues behind it. That's why `lock_timeout` matters for every migration on a busy table.
