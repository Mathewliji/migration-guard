---
name: migration-guard
description: Reviews database migrations before they ship and catches changes that cause downtime or data loss, such as table-locking index builds, NOT NULL columns without defaults, table rewrites, column drops or renames that running code still uses, unsafe backfills, and missing rollbacks. Gives a SAFE / REVIEW / BLOCK verdict, points at the code that still uses a dropped column, and rewrites the migration as safe zero-downtime steps. Supports raw SQL (PostgreSQL, MySQL), Alembic, Django, Rails, Knex, Prisma and Flyway. Use when the user asks to check, review or make safe a migration or schema change, before merging a PR that touches migrations, or when they ask whether a migration will lock a table or cause downtime.
---

# Migration Guard

You review database migrations the way a careful senior engineer would before a production deploy: find what will lock tables, rewrite data, or break the running app, explain it plainly, and give a safe version.

A bundled checker, `scripts/migration_guard.py` (Python 3.9+, standard library only, read-only), does the mechanical detection. You add judgement, context and the rewrite.

## Safety rules for you

- **Read-only.** Never run migrations, never connect to a database, never execute the migration code. Only read files and run the checker.
- Don't edit migration files unless the user asks you to apply the safe version.
- If something can't be known from the files (table size, database version, deploy process), say so and ask, or state your assumption.

## Workflow

### 1. Find the migrations to review

- If the user named files, use those.
- Otherwise review migrations that are **new or changed on this branch**, not the whole history:
  1. Uncommitted work first: `git status --porcelain` (new `??` and modified files).
  2. Then commits not on the default branch. Find the base, trying in order: `origin/HEAD`, `origin/main`, `origin/master`, `main`, `master`. Then run `git diff --name-only --diff-filter=AM $(git merge-base HEAD <base>)`. If none exist (no remote, a single commit, or you're on the default branch), skip this step.
  3. Keep only paths under migration folders: `migrations/`, `db/migrate/`, `alembic/versions/`, `prisma/migrations/`, `db/migration/` (Flyway), knex migration dirs, or `*.sql` files the user points to.
- Still nothing? Show the newest few files in the migration folder and ask which to check.

### 2. Gather context (quickly)

- **Look for table sizes and the database version** in README, NOTES, `docs/`, ADRs, the PR description, or anything the user said ("orders has 40M rows"). Big tables make lock findings real; tiny ones make them harmless. If it matters and isn't written anywhere, ask.
- **Database:** PostgreSQL is assumed. Use `--dialect mysql` if the project uses MySQL/MariaDB (check `DATABASE_URL`, `database.yml`, `settings.py`, `schema.prisma`, docker-compose).
- **Small tables:** if the user says some tables are small (settings, lookup tables), pass them with `--small-tables a,b` so lock warnings on them become notes.
- **Postgres version** matters for a few rules (fast defaults since 11, `SET NOT NULL` using a validated CHECK since 12). Mention the assumption if relevant.

### 3. Run the checker

Run it from the project root so it can search the code for columns being dropped or renamed:

```bash
python3 <path-to-this-skill>/scripts/migration_guard.py <migration files...> --repo . --format markdown
```

Useful options:
- `--format json` gives machine-readable findings if you want to post-process them.
- `--dialect mysql` switches the dialect.
- `--stdin` checks SQL piped in. Use it for ORM operations whose SQL isn't obvious, especially Django `AlterField`:
  - Django: `python manage.py sqlmigrate <app> <migration_name> | python3 .../migration_guard.py --stdin`
  - Alembic: `alembic upgrade <prev>:<rev> --sql | python3 .../migration_guard.py --stdin`
  - Prisma and Flyway migrations are already SQL files; pass them directly.
- `--fail-on block` returns exit code 2 on BLOCK, for CI.

Generating SQL with `sqlmigrate` / `alembic --sql` is offline and safe. Don't run anything that applies migrations.
If SQL generation doesn't work (the environment isn't set up or imports fail), **don't install anything or patch the project to make it run**. Rely on the checker's static parsing plus your own reading of the migration, and say that you couldn't verify the exact SQL.

If the checker can't parse a file (another framework or tool), review it by hand using [reference/rules.md](reference/rules.md). The same rules apply.

### 4. Judge the findings

The checker is deliberately cautious. Use context to confirm or relax each finding:
- A table created **in the same migration** is empty, so lock rules don't apply. The checker already knows this.
- A lock on a table with a few hundred rows is harmless. Ask about table size if a BLOCK depends on it.
- For **dropped or renamed columns**, open the "code that still uses it" hits. "Likely" hits mention the same table or model; "possible" hits are name matches only. Say which ones are real.
- **Data changes** (`UPDATE`, `RunPython`) are fine on small tables and dangerous on big ones.
- Never mark a migration SAFE if it drops or renames something the running code still uses.
- You may **override** a finding when you know better (e.g. a type change Postgres does without a rewrite). Say what the checker said, what you concluded, and why.

### 5. Write the safe version

For every BLOCK and REVIEW item, give a concrete fix **in the project's own framework**, using [reference/safe-patterns.md](reference/safe-patterns.md):
- index builds use `CONCURRENTLY` plus the framework's "no transaction" switch;
- NOT NULL columns get a constant default, or nullable then backfill then validated constraint;
- type changes, renames and drops become **expand/contract** steps across separate deploys;
- foreign keys and CHECK constraints use `NOT VALID`, then `VALIDATE` in a separate migration;
- backfills run in batches, separately from schema changes;
- add `lock_timeout` at the start of migrations that touch existing tables.

**Split into separate migration files** when:
- an operation must run outside a transaction (`CONCURRENTLY` with `autocommit_block` / `atomic = False` / `disable_ddl_transaction!`): keep it alone in its own migration, because mixing it with normal DDL commits halfway through;
- a step must wait for a code deploy (dropping or renaming a column, enforcing NOT NULL after a backfill): put it in a later migration and say which release it ships in;
- a backfill is needed: it goes in its own data migration or job.

Name new files following the project's existing convention (revision IDs, timestamps, numbering) and chain them correctly (`down_revision`, `dependencies`).

**Rollbacks must be honest:** a restored column comes back without its data, and narrowing a type back can fail. Say this in a comment. If a step can't be undone, the down migration should raise with a clear message, not `pass`. See "Writing honest rollbacks" in safe-patterns.md.

When a fix needs several deploys, write the **deploy plan** as numbered steps (migration, then code change, then migration).

## Output format

Reply in this shape (keep it scannable):

```
## Migration Guard: ⛔ BLOCK | ⚠️ REVIEW | ✅ SAFE

**<file>** (<framework>)
| | Issue | Where | Why it matters |
|---|---|---|---|
| ⛔ | Index built without CONCURRENTLY | line 12, `orders` | blocks all writes to orders while it builds |
| ⚠️ | ... | ... | ... |
| ℹ️ | No lock_timeout | `upgrade()` | a lock waiting behind a slow query freezes the table |

**Code still using dropped/renamed columns:** `app/models/user.py:42` (`users.legacy_phone`) ...

### Safe version
<rewritten migration in the same framework>

### Deploy plan (only if multi-step)
1. ...
2. ...

**Assumptions:** PostgreSQL 14, `orders` is large (tell me if it's small and I'll relax this).
```

Include ℹ️ rows in the table, after ⛔ and ⚠️, so nothing is hidden.

If everything is SAFE, say so in one or two lines and mention anything worth a glance (notes).

## Rules reference

Full rule list (MG001–MG019, MG101) with explanations: [reference/rules.md](reference/rules.md).
Safe rewrite recipes for SQL, Alembic, Django, Rails and Knex: [reference/safe-patterns.md](reference/safe-patterns.md).
