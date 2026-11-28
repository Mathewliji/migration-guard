# Migration Guard

**An AI-agent skill that stops database migrations from taking production down.**

Some migrations look harmless and still cause outages: an index built without `CONCURRENTLY` blocks every write, a `NOT NULL` column without a default fails on a full table, and a dropped column breaks the code that's still running mid-deploy. Migration Guard catches these **before merge**, shows the code that still depends on what you're removing, and rewrites the migration as safe, zero-downtime steps.

Works as a skill for Claude Code, Codex, Cursor and other agents, and as a plain CLI or CI gate.

**➜ [Get Migration Guard on Agensi](https://www.agensi.io/skills/migration-guard-catch-downtime-causing-database-migrations)** (free)

```
## Migration Guard: ⛔ BLOCK

| | Issue | Where | Why it matters |
|---|---|---|---|
| ⛔ | Index built without CONCURRENTLY | line 4, `orders` | blocks every INSERT/UPDATE/DELETE on orders while it builds |
| ⛔ | Column dropped | line 5, `users.legacy_phone` | still used in app/models/user.py:4 |
| ⛔ | NOT NULL column without a default | line 3, `users.signup_source` | fails on any non-empty table |
| ⚠️ | Foreign key validated immediately | line 8, `orders` | locks both tables against writes |

### Safe version   ← rewritten in your framework (Rails, Django, Alembic, Knex, SQL)
### Deploy plan    ← expand/contract steps when one migration isn't enough
```

## What it catches

| | Examples |
|---|---|
| **Locks** | index builds without `CONCURRENTLY` (including indexes Django and Rails create implicitly), foreign keys and CHECK constraints validated under lock, `SET NOT NULL` scans, `DROP INDEX`, missing `lock_timeout` |
| **Table rewrites** | column type changes, volatile defaults (`gen_random_uuid()`, serial, identity) |
| **Breaking changes** | dropped or renamed columns and tables, **with the files that still use them** |
| **Failures** | `NOT NULL` without a database default (including Alembic's Python-only `default=`), `CONCURRENTLY` inside a transaction |
| **Data risk** | `DROP TABLE`, `TRUNCATE`, unbatched backfills, Django callable defaults that give every row the same value |
| **Rollback** | empty `downgrade()`, `RunSQL`/`RunPython` without a reverse, irreversible Rails `change` |

Rules MG001–MG019 (plus MySQL MG101) are documented in [reference/rules.md](reference/rules.md), with fixes for every framework in [reference/safe-patterns.md](reference/safe-patterns.md).

**Supported:** PostgreSQL (full) and MySQL (core rules) · raw SQL, Alembic (including `batch_alter_table`), Django, Rails (including `change_table` and strong_migrations' `safety_assured`), Knex, Prisma and Flyway (SQL).

## Tested on real projects

The checker was run on **1,760 real migrations** from three large open-source projects: Mastodon (Rails), Zulip (Django) and Apache Superset (Alembic).
- **No crashes**, and the whole set took about 1 second.
- Sampled findings were checked by hand. Every false positive found became a fix and a regression test, for example Superset's own `create_table()` helper and Alembic batch operations.

## Use it

### From the Agensi marketplace
Add it to your agent from **[its Agensi listing](https://www.agensi.io/skills/migration-guard-catch-downtime-causing-database-migrations)**. It loads straight into Claude Code, Codex, Cursor, Gemini CLI and other SKILL.md agents.

### As an agent skill (Claude Code, from source)
```bash
git clone https://github.com/Mathewliji/migration-guard ~/.claude/skills/migration-guard
```
Then ask your agent: *"check my new migration"*, *"is this migration safe to deploy?"*, or *"make this migration zero-downtime"*.
The agent finds the migrations changed on your branch, runs the checker, reads the flagged code, and replies with a verdict, the safe rewrite and a deploy plan.

### As a CLI (Python 3.9+, no dependencies)
```bash
python3 scripts/migration_guard.py db/migrate/20261126_change_users.rb --repo .
python3 scripts/migration_guard.py migrations/ --format json
python manage.py sqlmigrate shop 0042 | python3 scripts/migration_guard.py --stdin     # exact SQL from Django
python3 scripts/migration_guard.py <files> --dialect mysql --small-tables settings,countries
```

### As a CI gate
```yaml
- name: Migration Guard
  run: |
    git diff --name-only origin/main...HEAD -- 'db/migrate/*' 'migrations/*' \
      | xargs -r python3 scripts/migration_guard.py --repo . --fail-on block
```
Exits with code 2 on BLOCK (`--fail-on review` also fails on REVIEW with code 1).

## Safe by design

- **Read-only:** never connects to a database, never runs your migrations, never makes network calls or starts other programs. A test enforces this.
- Standard library only, a single file, nothing to install.

## Development

```bash
pip install pytest ruff
pytest -q && ruff check .
python3 tools/build_skill.py      # builds dist/migration-guard.zip for skill marketplaces
```

---
© 2026 Liji Mariyam Mathew. All rights reserved.
