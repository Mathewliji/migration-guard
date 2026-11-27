import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import migration_guard as mg

FIX = ROOT / "tests" / "fixtures"


def findings(rel, dialect="postgres", small=None, repo=True):
    path = FIX / rel
    mig = mg.parse_file(str(path.relative_to(FIX)), path.read_text())
    refs = mg.RefIndex(str(FIX)) if repo else None
    return mg.check(mig, dialect=dialect, small_tables=small, refs=refs)


def rules(fs, severity=None):
    return {(f.rule, f.column or f.table) for f in fs if severity is None or f.severity == severity}


# ------------------------------------------------------------------ raw SQL

def test_dangerous_sql_catches_every_trap():
    fs = findings("sql/001_dangerous.sql")
    assert mg.verdict(fs) == "BLOCK"
    assert rules(fs, "BLOCK") >= {
        ("MG001", "orders"), ("MG002", "signup_source"), ("MG003", "age"), ("MG004", "legacy_phone"),
        ("MG005", "customer_ref"), ("MG008", "token")}
    assert rules(fs, "REVIEW") >= {("MG006", "user_id"), ("MG007", "email"), ("MG009", "users")}
    assert ("MG010", None) in {(f.rule, f.table) for f in fs}


def test_safe_sql_passes():
    fs = findings("sql/002_safe.sql")
    assert mg.verdict(fs) == "SAFE"
    assert {f.rule for f in fs} <= {"MG012"}  # only the "check your tool's transaction mode" note


def test_concurrently_inside_begin_is_blocked():
    assert ("MG012", "users") in rules(findings("sql/003_tx_concurrent.sql"), "BLOCK")


def test_mysql_dialect():
    fs = findings("sql/004_mysql.sql", dialect="mysql")
    assert ("MG003", "bio") in rules(fs, "BLOCK")
    assert ("MG101", "users") in rules(fs, "REVIEW")
    assert not any(f.rule in ("MG001", "MG010") for f in fs)  # Postgres-only rules stay quiet


def test_new_table_is_exempt_from_lock_rules():
    ops = mg.parse_sql("CREATE TABLE t (id int); CREATE INDEX i ON t (id); ALTER TABLE t ADD COLUMN c int NOT NULL;")
    fs = mg.check(mg.Migration("m.sql", "sql", ops, None))
    assert mg.verdict(fs) == "SAFE"


def test_small_tables_downgrade_lock_rules_only():
    fs = findings("sql/001_dangerous.sql", small={"orders"})
    by = {(f.rule, f.table): f.severity for f in fs}
    assert by[("MG001", "orders")] == "INFO"  # locking a tiny table is fine
    assert by[("MG005", "orders")] == "BLOCK"  # a rename still breaks running code


def test_widening_varchar_is_only_review():
    fs = mg.check(mg.Migration("m.sql", "sql", mg.parse_sql("ALTER TABLE u ALTER COLUMN bio TYPE text;"), None))
    assert [(f.rule, f.severity) for f in fs if f.rule == "MG003"] == [("MG003", "REVIEW")]


def test_sql_splitter_handles_comments_quotes_and_dollar_bodies():
    sql = """
    -- comment; with semicolon
    CREATE FUNCTION f() RETURNS trigger AS $$ BEGIN NEW.x := 'a;b'; RETURN NEW; END $$ LANGUAGE plpgsql;
    /* block; comment */ ALTER TABLE users DROP COLUMN "Legacy";
    INSERT INTO notes VALUES ('it''s; fine');
    """
    stmts = mg.split_sql(sql)
    assert len(stmts) == 3
    assert stmts[1][1] == 4  # line number of the ALTER
    ops = mg.parse_sql(sql)
    assert [(o.kind, o.table, o.column) for o in ops] == [("drop_column", "users", "Legacy")]


def test_volatile_and_serial_defaults():
    ops = mg.parse_sql("ALTER TABLE a ADD COLUMN n bigserial; ALTER TABLE a ADD COLUMN created timestamptz DEFAULT now();")
    vol = {o.column: o.attrs["volatile_default"] for o in ops}
    assert vol == {"n": True, "created": False}  # now() is stable: Postgres 11+ fast default


# ------------------------------------------------------------------ frameworks

def test_alembic_dangerous():
    fs = findings("alembic/a1b2_add_phone.py")
    assert rules(fs, "BLOCK") >= {("MG002", "phone"), ("MG001", "orders"), ("MG005", "full_name")}
    phone = next(f for f in fs if f.rule == "MG002")
    assert "Python-side" in phone.why  # default= is not a database default
    assert ("MG019", None) in {(f.rule, f.table) for f in fs}  # empty downgrade


def test_alembic_safe_and_concurrent_in_tx():
    assert mg.verdict(findings("alembic/c3d4_safe.py")) == "SAFE"
    assert ("MG012", "users") in rules(findings("alembic/e5f6_concurrent_in_tx.py"), "BLOCK")


def test_django_dangerous():
    fs = findings("django/0042_user_changes.py")
    assert rules(fs, "BLOCK") >= {("MG001", "public_id"), ("MG001", "customer"), ("MG004", "legacy_phone")}
    assert rules(fs, "REVIEW") >= {("MG014", "public_id"), ("MG006", "customer"), ("MG009", None)}
    assert ("MG015", "bio") in rules(fs, "INFO")  # AlterField: the skill checks sqlmigrate output instead


def test_django_safe():
    assert mg.verdict(findings("django/0043_safe_index.py")) == "SAFE"


def test_rails_dangerous_and_safe():
    fs = findings("rails/20261126_change_users.rb")
    assert rules(fs, "BLOCK") >= {("MG002", "signup_source"), ("MG001", "orders"), ("MG004", "legacy_phone"),
                                  ("MG005", "customer_ref"), ("MG003", "age"), ("MG001", "order_id")}
    assert ("MG019", "legacy_phone") in rules(fs, "INFO")  # remove_column without type in `change`
    assert mg.verdict(findings("rails/20261127_safe.rb")) == "SAFE"


def test_knex_dangerous_and_safe():
    fs = findings("knex/20261126_users.js")
    assert rules(fs, "BLOCK") >= {("MG002", "signup_source"), ("MG004", "legacy_phone"), ("MG005", "full_name"),
                                  ("MG001", "users"), ("MG003", "age")}
    assert not any(f.column == "users" for f in fs)  # alterTable('users') is not a column
    assert mg.verdict(findings("knex/20261127_create.js")) == "SAFE"


# ------------------------------------------------------------------ code references

def test_drop_column_finds_code_still_using_it_and_ignores_migrations():
    drop = next(f for f in findings("sql/001_dangerous.sql") if f.rule == "MG004")
    assert drop.references and drop.references[0]["file"] == "app/models/user.py"
    assert drop.references[0]["confidence"] == "likely"
    assert all(not r["file"].startswith(("sql/", "alembic/", "rails/", "knex/", "django/")) for r in drop.references)


def test_drop_column_without_references_is_review():
    fs = findings("sql/001_dangerous.sql", repo=False)
    assert next(f for f in fs if f.rule == "MG004").severity == "REVIEW"


# ------------------------------------------------------------------ CLI

def cli(*args, stdin=None):
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "migration_guard.py"), *args],
                          input=stdin, capture_output=True, text=True, check=False)


def test_cli_markdown_report():
    r = cli(str(FIX / "sql" / "001_dangerous.sql"), "--repo", str(FIX))
    assert r.returncode == 0
    assert "**Verdict: ⛔ BLOCK**" in r.stdout and "app/models/user.py:4" in r.stdout


def test_cli_json_directory_and_skips():
    r = cli(str(FIX), "--format", "json")
    data = json.loads(r.stdout)
    assert len(data["migrations"]) == 13
    assert "app/models/user.py" in " ".join(data["skipped"]).replace("\\", "/")


def test_cli_stdin_and_fail_on():
    r = cli("--stdin", "--fail-on", "block", stdin="CREATE INDEX i ON big (x);")
    assert r.returncode == 2 and "MG001" in r.stdout
    r = cli("--stdin", "--fail-on", "review", stdin="ALTER TABLE big ALTER COLUMN c SET NOT NULL;")
    assert r.returncode == 1
    r = cli("--stdin", "--fail-on", "block", stdin="SET lock_timeout='5s'; ALTER TABLE big ADD COLUMN c int;")
    assert r.returncode == 0 and "SAFE" in r.stdout


def test_no_network_or_subprocess_in_checker():
    # Marketplace scanners (and users) should be able to trust this: it only reads files.
    src = (ROOT / "scripts" / "migration_guard.py").read_text()
    for banned in ("import socket", "import urllib", "import requests", "import http", "import subprocess",
                   "os.system", "os.popen", "eval(", "exec("):
        assert banned not in src, banned


@pytest.mark.parametrize("bad", ["", "SELECT 1;", "ALTER TABLE", "-- just a comment"])
def test_garbage_input_does_not_crash(bad):
    mg.check(mg.Migration("x.sql", "sql", mg.parse_sql(bad), None))


# ------------------------------------------------------------------ regressions from real-world repos

def test_alembic_batch_ops_map_to_the_right_table():
    src = '''
from alembic import op
import sqlalchemy as sa

def upgrade():
    with op.batch_alter_table("dbs") as batch_op:
        batch_op.alter_column("allow_csv_upload", new_column_name="allow_file_upload")
    with op.batch_alter_table("slices") as batch_op:
        batch_op.drop_column("legacy")
        batch_op.add_column(sa.Column("x", sa.Integer(), nullable=False))

def downgrade():
    pass
'''
    ops = mg.parse_alembic(src).ops
    assert [(o.kind, o.table, o.column) for o in ops] == [
        ("rename_column", "dbs", "allow_csv_upload"), ("drop_column", "slices", "legacy"), ("add_column", "slices", "x")]


def test_alembic_helper_create_table_exempts_new_table_index():
    src = '''
from alembic import op
from app.migrations.utils import create_table

def upgrade():
    create_table("alerts", sa.Column("id", sa.Integer()))
    op.create_index(op.f("ix_alerts_active"), "alerts", ["active"])

def downgrade():
    op.drop_table("alerts")
'''
    mig = mg.parse_alembic(src)
    mig.path = "x.py"
    assert not any(f.rule == "MG001" for f in mg.check(mig))


def test_alembic_orm_data_migration_and_merge_revision():
    data = 'from alembic import op\nfrom sqlalchemy.orm import Session\n\ndef upgrade():\n    session = Session(bind=op.get_bind())\n    for row in session.query(Slice):\n        row.x = 1\n    session.commit()\n\ndef downgrade():\n    pass\n'
    assert any(o.kind == "data_change" for o in mg.parse_alembic(data).ops)
    merge = '"""merge\n\nRevision ID: abc\n"""\n# revision identifiers, used by Alembic.\nrevision = "abc"\ndown_revision = ("a", "b")\n\ndef upgrade():\n    pass\n'
    assert mg.detect("versions/abc.py", merge) == "alembic"


def test_rails_change_table_and_safety_assured():
    src = '''class X < ActiveRecord::Migration[7.1]
  def change
    change_table :accounts do |t|
      t.remove :legacy_bio
      t.rename :nick, :display_name
      t.index :created_at
    end
    safety_assured { remove_column :statuses, :old_flag, :boolean }
    safety_assured do
      add_index :users, :email
    end
  end
end
'''
    mig = mg.parse_rails(src)
    mig.path = "x.rb"
    got = {(f.rule, f.table, f.column): f.severity for f in mg.check(mig)}
    assert got[("MG004", "accounts", "legacy_bio")] == "REVIEW"
    assert got[("MG005", "accounts", "nick")] == "BLOCK"
    assert got[("MG001", "accounts", None)] == "BLOCK"
    assert got[("MG004", "statuses", "old_flag")] == "INFO"   # reviewed via safety_assured: one level down
    assert got[("MG001", "users", None)] == "REVIEW"


# ------------------------------------------------------------------ from the end-to-end agent test

DEMO = '''from alembic import op
import sqlalchemy as sa

revision = "b002"
down_revision = "a001"


def upgrade():
    op.add_column("orders", sa.Column("status", sa.String(20), nullable=False, default="pending"))
    op.drop_column("orders", "coupon_code")
    op.alter_column("orders", "total", type_=sa.Numeric(12, 2), existing_type=sa.Numeric(10, 2))


def downgrade():
    pass
'''


def _demo():
    mig = mg.parse_alembic(DEMO)
    mig.path = "b002.py"
    return {f.rule: f for f in mg.check(mig)}


def test_mg002_fix_reuses_the_python_default():
    assert 'server_default="pending"' in _demo()["MG002"].fix


def test_numeric_precision_increase_same_scale_is_review():
    f = _demo()["MG003"]
    assert f.severity == "REVIEW" and "10 to 12" in f.why
    ops = mg.parse_sql("ALTER TABLE t ALTER COLUMN x TYPE numeric(12,4);")
    assert mg.check(mg.Migration("m.sql", "sql", ops, None))[0].severity == "REVIEW"  # old type unknown: ask


def test_empty_rollback_escalates_when_data_is_destroyed_and_points_at_functions():
    fs = _demo()
    assert fs["MG019"].severity == "REVIEW" and fs["MG019"].line == 14
    assert fs["MG010"].line == 8
