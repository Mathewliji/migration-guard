# Safe migration patterns

Use the section for the project's framework. "Deploy" means shipping application code; schema steps that must be separate migrations are numbered.

## 1. Add an index without blocking writes

**SQL (PostgreSQL)**: must run outside a transaction:
```sql
SET lock_timeout = '5s';
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_orders_user_id ON orders (user_id);
```
If it fails midway it leaves an INVALID index: `DROP INDEX CONCURRENTLY idx_orders_user_id;` and retry.

**Alembic**
```python
def upgrade():
    with op.get_context().autocommit_block():
        op.create_index("idx_orders_user_id", "orders", ["user_id"], postgresql_concurrently=True)

def downgrade():
    with op.get_context().autocommit_block():
        op.drop_index("idx_orders_user_id", table_name="orders", postgresql_concurrently=True)
```

**Django**
```python
from django.contrib.postgres.operations import AddIndexConcurrently

class Migration(migrations.Migration):
    atomic = False
    operations = [
        AddIndexConcurrently("order", models.Index(fields=["user"], name="order_user_idx")),
    ]
```
For a new `ForeignKey`, add it with `db_index=False`, then create the index concurrently in a separate migration.

**Rails**
```ruby
class AddIndexToOrdersUserId < ActiveRecord::Migration[7.1]
  disable_ddl_transaction!
  def change
    add_index :orders, :user_id, algorithm: :concurrently
  end
end
```
For `add_reference`, pass `index: false` and add the index concurrently in its own migration.

**Knex**
```js
exports.config = { transaction: false };
exports.up = (knex) => knex.raw('CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_orders_user_id ON orders (user_id)');
exports.down = (knex) => knex.raw('DROP INDEX CONCURRENTLY IF EXISTS idx_orders_user_id');
```

## 2. Add a NOT NULL column

Constant default (instant on PostgreSQL 11+, no rewrite):
```sql
ALTER TABLE users ADD COLUMN plan text NOT NULL DEFAULT 'free';
```
- Alembic: `sa.Column("plan", sa.Text(), nullable=False, server_default="free")` (**`server_default`**, not `default`)
- Django: `models.CharField(max_length=20, default="free")` (Django 5+: `db_default="free"`)
- Rails: `add_column :users, :plan, :string, null: false, default: "free"`
- Knex: `table.string('plan').notNullable().defaultTo('free')`

No sensible default? Three steps:
1. Add the column **nullable**.
2. Deploy code that writes it; backfill existing rows in batches (pattern 7).
3. Enforce NOT NULL without a long lock (pattern 5).

## 3. Rename a column (expand/contract)

1. Migration: add the new column (nullable).
2. Deploy: write to **both** columns; read the old one.
3. Backfill the new column in batches.
4. Deploy: read the new column (still writing both).
5. Deploy: stop writing the old column.
6. Migration: drop the old column (pattern 4).

Shortcuts that avoid touching the database:
- Django: rename the field but keep `db_column="old_name"`.
- Rails: `alias_attribute :new_name, :old_name` during the transition.
- Tables: Django `db_table`, Rails `self.table_name = "old_name"`, or a view with the new name.

## 4. Drop a column

1. Deploy code that no longer reads or writes it:
   - Rails: `self.ignored_columns += ["legacy_phone"]` (ActiveRecord caches columns, so this step is required).
   - Django: remove the field with `SeparateDatabaseAndState` (state only), so the column stays in the database for now.
2. Later migration: `ALTER TABLE users DROP COLUMN legacy_phone;` (with `lock_timeout`).

## 5. Make an existing column NOT NULL (PostgreSQL 12+)

```sql
-- migration 1 (brief lock only)
ALTER TABLE users ADD CONSTRAINT users_email_not_null CHECK (email IS NOT NULL) NOT VALID;
-- migration 2 (scans without blocking reads/writes)
ALTER TABLE users VALIDATE CONSTRAINT users_email_not_null;
-- migration 3 (uses the validated check: no scan)
ALTER TABLE users ALTER COLUMN email SET NOT NULL;
ALTER TABLE users DROP CONSTRAINT users_email_not_null;
```
- Rails: `add_check_constraint :users, "email IS NOT NULL", name: "users_email_not_null", validate: false` → `validate_check_constraint :users, name: "users_email_not_null"` → `change_column_null :users, :email, false` → `remove_check_constraint`.
- Django 4.1+: `AddConstraintNotValid` + `ValidateConstraint` (django.contrib.postgres.operations), then `AlterField` to `null=False`.

## 6. Add a foreign key

```sql
ALTER TABLE orders ADD CONSTRAINT fk_orders_user FOREIGN KEY (user_id) REFERENCES users (id) NOT VALID;
-- separate migration:
ALTER TABLE orders VALIDATE CONSTRAINT fk_orders_user;
```
- Rails: `add_foreign_key :orders, :users, validate: false` then `validate_foreign_key :orders, :users`.
- Django: add the field with `db_constraint=False`, then `RunSQL` with `NOT VALID` and a separate `VALIDATE`.

## 7. Backfill data safely

Keep data changes out of schema migrations, and update in small batches with short transactions:
```sql
UPDATE users SET plan = 'free'
WHERE id IN (SELECT id FROM users WHERE plan IS NULL ORDER BY id LIMIT 1000);
-- repeat until 0 rows are updated
```
Django: a separate migration with `RunPython(forward, migrations.RunPython.noop)` that loops over `Model.objects.filter(...).values_list("pk", flat=True)` in chunks of 1,000 with `atomic = False`. Rails: `in_batches(of: 1000).update_all(...)` in a separate migration or job.

## 8. Change a column type

1. Add a new column with the new type.
2. Deploy: dual-write (old and new).
3. Backfill in batches.
4. Deploy: read the new column.
5. Drop the old column (pattern 4); rename only if you must (pattern 3).

Safe without a rewrite on PostgreSQL: increasing `varchar(n)` length, `varchar` → `text`, removing a length limit, and `numeric(p,s)` → `numeric(p2,s)` with p2 > p and the **same scale** (9.2+). These still take a brief ACCESS EXCLUSIVE lock, so keep `lock_timeout`.

## 9. Unique constraint without blocking writes

```sql
CREATE UNIQUE INDEX CONCURRENTLY users_email_key ON users (email);
ALTER TABLE users ADD CONSTRAINT users_email_unique UNIQUE USING INDEX users_email_key;
```

## 10. Always: fail fast instead of freezing the table

Put this first in migrations that alter existing tables, and retry the migration if it times out:
```sql
SET lock_timeout = '5s';
SET statement_timeout = '15min';   -- optional upper bound for long steps
```

## 11. Writing honest rollbacks

- A rollback for a dropped column restores the column, **not the data**. Say so in a comment, and export the data first if it matters.
- Rolling back a widened type (e.g. `numeric(12,2)` → `numeric(10,2)`) rewrites the table and **fails** if new values don't fit.
- If a step truly can't be undone, write a `downgrade` that raises with a clear message instead of `pass`, so nobody assumes it worked.

## MySQL notes

- Prefer `ALGORITHM=INSTANT` (MySQL 8.0.12+, e.g. adding a column at the end) or `ALGORITHM=INPLACE, LOCK=NONE`; MySQL then errors instead of silently copying the table.
- Type changes usually copy the whole table: use gh-ost or pt-online-schema-change on large tables.
