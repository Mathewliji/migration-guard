#!/usr/bin/env python3
"""Migration Guard: catch database migrations that cause downtime or data loss.

Reads migration files (raw SQL, Alembic, Django, Rails, Knex; Prisma/Flyway are SQL),
turns them into a list of schema operations, and checks each one against rules for
locking, table rewrites, breaking changes and irreversibility. For drops and renames it
also searches the codebase for code that still uses the column or table.

Pure Python standard library. No network access, never starts other programs, never
connects to a database. It only reads the files you point it at.

    python3 migration_guard.py db/migrations/0042_add_phone.py --repo .
    python3 migration_guard.py migrations/ --format json
    alembic upgrade head --sql | python3 migration_guard.py --stdin --format markdown
    python3 migration_guard.py <files> --fail-on block      # CI gate (exit 2 on BLOCK)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

__version__ = "1.0.0"

BLOCK, REVIEW, INFO = "BLOCK", "REVIEW", "INFO"
RANK = {BLOCK: 3, REVIEW: 2, INFO: 1}
ICON = {BLOCK: "⛔", REVIEW: "⚠️", INFO: "ℹ️"}

# Functions whose value differs per row: as a column default they force a table rewrite.
VOLATILE_DEFAULTS = re.compile(
    r"\b(random|gen_random_uuid|uuid_generate_v[14]|clock_timestamp|nextval|"
    r"timeofday|txid_current|uuid\.uuid4|uuid4|SecureRandom)\b", re.IGNORECASE)
SERIAL_TYPES = re.compile(r"\b(small|big)?serial\b|\bgenerated\s+(always|by default)\s+as\s+identity\b"
                          r"|\bgenerated\s+always\s+as\s*\(.*\)\s*stored\b", re.IGNORECASE)
WIDENING_TYPES = re.compile(r"^\s*(text|varchar|character varying|citext)\b", re.IGNORECASE)
NUMERIC_TYPE = re.compile(r"(?:numeric|decimal)\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)", re.IGNORECASE)


@dataclass
class Op:
    kind: str
    table: str | None = None
    column: str | None = None
    line: int = 0
    text: str = ""
    attrs: dict = field(default_factory=dict)


@dataclass
class Finding:
    rule: str
    severity: str
    title: str
    file: str
    line: int
    table: str | None
    column: str | None
    why: str
    fix: str
    references: list = field(default_factory=list)


@dataclass
class Migration:
    path: str
    framework: str
    ops: list
    in_transaction: bool | None  # None = depends on the tool running it
    reversible: bool | None = None
    notes: list = field(default_factory=list)
    up_line: int = 1
    down_line: int = 1


# --------------------------------------------------------------------------- helpers

def _ident(s: str) -> str:
    """Unquote an identifier and drop the schema prefix: "public"."Users" -> Users."""
    s = s.strip().rstrip(",;")
    s = s.split(".")[-1]
    return s.strip('"`[]')


def _line_at(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def _strings(args: str) -> list[str]:
    return re.findall(r"""(?<![\w])[rbu]?['"]([^'"\n]*)['"]""", args)


def _symbols(args: str) -> list[str]:
    """Ruby symbols and strings, in order: (:users, "phone") -> [users, phone]."""
    return [a or b for a, b in re.findall(r""":(\w+)|['"]([^'"\n]+)['"]""", args)]


def _kw(args: str, name: str) -> str | None:
    """Value of a keyword argument (Python name=..., Ruby name: ...), roughly."""
    m = re.search(rf"\b{name}\s*(?:=|:)\s*(?!=)", args)
    if not m:
        return None
    rest = args[m.end():]
    depth, out = 0, []
    for ch in rest:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif ch == "," and depth == 0:
            break
        out.append(ch)
    return "".join(out).strip()


def _calls(text: str, pattern: str):
    """Yield (name, args, line) for calls matching `pattern(` with balanced parentheses."""
    for m, args, line in _calls_m(text, pattern):
        yield next((g for g in m.groups() if g), m.group(0)), args, line


def _calls_m(text: str, pattern: str):
    for m in re.finditer(r"(?:" + pattern + r")\s*\(", text):
        start = m.end()
        depth, i, in_str = 1, start, None
        while i < len(text) and depth:
            ch = text[i]
            if in_str:
                if ch == "\\":
                    i += 1
                elif ch == in_str:
                    in_str = None
            elif ch in "'\"":
                in_str = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            i += 1
        yield m, text[start:i - 1], _line_at(text, m.start())


def _split_top(s: str, sep: str = ",") -> list[str]:
    parts, depth, cur, in_str = [], 0, [], None
    for ch in s:
        if in_str:
            cur.append(ch)
            if ch == in_str:
                in_str = None
            continue
        if ch in "'\"":
            in_str = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return [p.strip() for p in parts if p.strip()]


# --------------------------------------------------------------------------- SQL

def split_sql(sql: str) -> list[tuple[str, int]]:
    """Split into (statement, line) pairs; ignores comments, quotes and $$ bodies."""
    out, cur, i, line, start_line = [], [], 0, 1, None
    n = len(sql)
    while i < n:
        ch = sql[i]
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j
            continue
        if sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            j = n if j < 0 else j + 2
            line += sql.count("\n", i, j)
            i = j
            continue
        if ch in "'\"":
            j = i + 1
            while j < n and not (sql[j] == ch and (j + 1 >= n or sql[j + 1] != ch)):
                j += 2 if sql[j] == ch else 1
            j = min(j + 1, n)
            if start_line is None:
                start_line = line
            cur.append(sql[i:j])
            line += sql.count("\n", i, j)
            i = j
            continue
        m = re.match(r"\$(\w*)\$", sql[i:])
        if m:
            tag = m.group(0)
            j = sql.find(tag, i + len(tag))
            j = n if j < 0 else j + len(tag)
            if start_line is None:
                start_line = line
            cur.append(sql[i:j])
            line += sql.count("\n", i, j)
            i = j
            continue
        if ch == ";":
            stmt = "".join(cur).strip()
            if stmt:
                out.append((stmt, start_line or line))
            cur, start_line = [], None
            i += 1
            continue
        if ch == "\n":
            line += 1
        elif not ch.isspace() and start_line is None:
            start_line = line
        cur.append(ch)
        i += 1
    stmt = "".join(cur).strip()
    if stmt:
        out.append((stmt, start_line or line))
    return out


NAME = r'((?:"[^"]+"|`[^`]+`|[\w$]+)(?:\.(?:"[^"]+"|`[^`]+`|[\w$]+))?)'


def parse_sql(sql: str, line_offset: int = 0) -> list[Op]:
    ops: list[Op] = []
    for stmt, line in split_sql(sql):
        line += line_offset
        s = re.sub(r"\s+", " ", stmt).strip()
        low = s.lower()
        short = s[:160]

        if re.match(r"set (local )?(lock_timeout|statement_timeout)", low):
            ops.append(Op("set_timeout", line=line, text=short))
            continue
        if re.match(r"(begin|start transaction)\b", low):
            ops.append(Op("begin", line=line, text=short))
            continue
        m = re.match(rf"create (?:(?:global |local )?(?:temporary |temp |unlogged ))?table (?:if not exists )?{NAME}", s, re.IGNORECASE)
        if m:
            ops.append(Op("create_table", _ident(m.group(1)), line=line, text=short))
            continue
        m = re.match(rf"create (unique )?index (concurrently )?(?:if not exists )?(?:{NAME} )?on (?:only )?{NAME}", s, re.IGNORECASE)
        if m:
            ops.append(Op("add_index", _ident(m.group(4)), line=line, text=short,
                          attrs={"unique": bool(m.group(1)), "concurrently": bool(m.group(2))}))
            continue
        m = re.match(r"drop index (concurrently )?", s, re.IGNORECASE)
        if m:
            ops.append(Op("drop_index", line=line, text=short, attrs={"concurrently": bool(m.group(1))}))
            continue
        m = re.match(r"drop table (?:if exists )?(.+?)(?: cascade| restrict)?$", s, re.IGNORECASE)
        if m:
            for t in _split_top(m.group(1)):
                ops.append(Op("drop_table", _ident(t), line=line, text=short))
            continue
        m = re.match(r"truncate (?:table )?(?:only )?(.+?)(?: restart identity| continue identity| cascade| restrict)*$", s, re.IGNORECASE)
        if m:
            for t in _split_top(m.group(1)):
                ops.append(Op("truncate", _ident(t), line=line, text=short))
            continue
        m = re.match(rf"(?:alter|rename) table (?:if exists )?(?:only )?{NAME} (.*)$", s, re.IGNORECASE)
        if m:
            table, body = _ident(m.group(1)), m.group(2)
            if low.startswith("rename table"):  # MySQL: RENAME TABLE a TO b
                ops.append(Op("rename_table", table, line=line, text=short))
                continue
            for action in _split_top(body):
                ops.extend(_alter_action(table, action, line, short))
            continue
        m = re.match(rf"update (?:only )?{NAME}", s, re.IGNORECASE)
        if m:
            ops.append(Op("data_change", _ident(m.group(1)), line=line, text=short,
                          attrs={"kind": "UPDATE", "where": " where " in low}))
            continue
        m = re.match(rf"delete from (?:only )?{NAME}", s, re.IGNORECASE)
        if m:
            ops.append(Op("data_change", _ident(m.group(1)), line=line, text=short,
                          attrs={"kind": "DELETE", "where": " where " in low}))
            continue
        m = re.match(rf"insert into {NAME}.* select ", s, re.IGNORECASE)
        if m:
            ops.append(Op("data_change", _ident(m.group(1)), line=line, text=short,
                          attrs={"kind": "INSERT ... SELECT", "where": True}))
    return ops


def _alter_action(table: str, a: str, line: int, text: str) -> list[Op]:
    low = a.lower()
    m = re.match(rf"add (?:column )?(?:if not exists )?(?!constraint\b|primary\b|unique\b|foreign\b|check\b|index\b|key\b){NAME} (.+)$", a, re.IGNORECASE)
    if m:
        col, rest = _ident(m.group(1)), m.group(2)
        rl = rest.lower()
        default = re.search(r"\bdefault\b\s*(.+?)(?:\s+(?:not null|null|references|unique|primary|check|constraint|generated)\b|$)", rest, re.IGNORECASE)
        ops = [Op("add_column", table, col, line, text, {
            "not_null": "not null" in rl or "primary key" in rl,
            "default": default.group(1).strip() if default else None,
            "volatile_default": bool((default and VOLATILE_DEFAULTS.search(default.group(1))) or SERIAL_TYPES.search(rest)),
            "type": rest.split()[0],
        })]
        if re.search(r"\breferences\b", rl):
            ops.append(Op("add_fk", table, col, line, text, {"not_valid": False, "inline": True}))
        if re.search(r"\bunique\b", rl):
            ops.append(Op("add_unique", table, col, line, text, {"using_index": False}))
        return ops
    m = re.match(rf"drop (?:column )?(?:if exists )?(?!constraint\b|index\b|primary\b|foreign\b|key\b){NAME}", a, re.IGNORECASE)
    if m:
        return [Op("drop_column", table, _ident(m.group(1)), line, text)]
    m = re.match(rf"rename (?:column )?{NAME} to {NAME}", a, re.IGNORECASE)
    if m and not low.startswith("rename to"):
        return [Op("rename_column", table, _ident(m.group(1)), line, text, {"new": _ident(m.group(2))})]
    m = re.match(rf"rename to {NAME}", a, re.IGNORECASE)
    if m:
        return [Op("rename_table", table, line=line, text=text, attrs={"new": _ident(m.group(1))})]
    m = re.match(rf"(?:alter|modify|change) (?:column )?{NAME} (?:set data )?(?:type )?(.+)$", a, re.IGNORECASE)
    if m:
        col, rest = _ident(m.group(1)), m.group(2)
        rl = rest.lower()
        if rl.startswith("set not null"):
            return [Op("set_not_null", table, col, line, text)]
        if rl.startswith(("set default", "drop default", "drop not null", "set statistics", "set storage")):
            return []
        if re.match(r"alter|modify|change", low) and (" type " in f" {low} " or low.startswith(("modify", "change"))):
            new_type = re.sub(r"^type\s+", "", rest, flags=re.IGNORECASE)
            return [Op("alter_type", table, col, line, text, {"type": new_type.split(" using ")[0].strip(),
                                                             "using": " using " in rl})]
        return []
    m = re.match(r"add (?:constraint \S+ )?(foreign key|unique|primary key|check)\b(.*)$", a, re.IGNORECASE)
    if m:
        kind, rest = m.group(1).lower(), m.group(2).lower()
        cols = re.search(r"\(([^)]*)\)", m.group(2))
        col = _ident(cols.group(1).split(",")[0]) if cols and kind != "check" else None
        if kind == "foreign key":
            return [Op("add_fk", table, col, line, text, {"not_valid": "not valid" in rest})]
        if kind == "unique":
            return [Op("add_unique", table, col, line, text, {"using_index": "using index" in rest})]
        if kind == "primary key":
            return [Op("add_pk", table, col, line, text, {"using_index": "using index" in rest})]
        return [Op("add_check", table, line=line, text=text, attrs={"not_valid": "not valid" in rest})]
    m = re.match(r"add (?:unique |fulltext |spatial )?(?:index|key)\b", a, re.IGNORECASE)  # MySQL ADD INDEX
    if m:
        return [Op("add_index", table, line=line, text=text, attrs={"unique": "unique" in low, "concurrently": False})]
    return []


# --------------------------------------------------------------------------- Alembic

def parse_alembic(text: str) -> Migration:
    up = re.search(r"def upgrade\s*\([^)]*\)[^:]*:(.*?)(?=^def |\Z)", text, re.DOTALL | re.MULTILINE)
    down = re.search(r"def downgrade\s*\([^)]*\)[^:]*:(.*?)(?=^def |\Z)", text, re.DOTALL | re.MULTILINE)
    body = up.group(1) if up else text
    offset = _line_at(text, up.start(1)) - 1 if up else 0
    ops: list[Op] = []
    for name, args, line in _calls(body, r"\bop\.(\w+)"):
        line += offset
        s = _strings(args)
        if name == "create_table" and s:
            ops.append(Op("create_table", s[0], line=line))
        elif name == "drop_table" and s:
            ops.append(Op("drop_table", s[0], line=line))
        elif name == "rename_table" and len(s) >= 2:
            ops.append(Op("rename_table", s[0], line=line, attrs={"new": s[1]}))
        elif name == "add_column" and len(s) >= 2:
            sd = _kw(args, "server_default")
            ops.append(Op("add_column", s[0], s[1], line, attrs={
                "not_null": bool(re.search(r"nullable\s*=\s*False|primary_key\s*=\s*True", args)),
                "default": sd, "volatile_default": bool(sd and VOLATILE_DEFAULTS.search(sd)),
                "python_default_only": sd is None and _kw(args, "default") is not None,
                "python_default": _kw(args, "default")}))
            if "ForeignKey(" in args:
                ops.append(Op("add_fk", s[0], s[1], line, attrs={"not_valid": False}))
        elif name == "drop_column" and len(s) >= 2:
            ops.append(Op("drop_column", s[0], s[1], line))
        elif name == "alter_column" and len(s) >= 2:
            if _kw(args, "new_column_name"):
                ops.append(Op("rename_column", s[0], s[1], line, attrs={"new": _strings(_kw(args, "new_column_name"))}))
            if _kw(args, "type_"):
                ops.append(Op("alter_type", s[0], s[1], line, attrs={"type": _kw(args, "type_"),
                                                                     "old_type": _kw(args, "existing_type"),
                                                                     "using": "postgresql_using" in args}))
            if re.search(r"\bnullable\s*=\s*False", args):
                ops.append(Op("set_not_null", s[0], s[1], line))
        elif name == "create_index" and len(s) >= 2:
            ops.append(Op("add_index", s[1], line=line, attrs={
                "unique": bool(re.search(r"unique\s*=\s*True", args)),
                "concurrently": bool(re.search(r"postgresql_concurrently\s*=\s*True", args))}))
        elif name == "drop_index":
            ops.append(Op("drop_index", line=line, attrs={
                "concurrently": bool(re.search(r"postgresql_concurrently\s*=\s*True", args))}))
        elif name == "create_foreign_key" and len(s) >= 2:
            ops.append(Op("add_fk", s[1], line=line, attrs={"not_valid": False}))
        elif name == "create_unique_constraint" and len(s) >= 2:
            ops.append(Op("add_unique", s[1], line=line, attrs={"using_index": False}))
        elif name == "create_primary_key" and len(s) >= 2:
            ops.append(Op("add_pk", s[1], line=line, attrs={"using_index": False}))
        elif name == "create_check_constraint" and len(s) >= 2:
            ops.append(Op("add_check", s[1], line=line, attrs={"not_valid": False}))
        elif name == "execute":
            for sql in _strings_multiline(args):
                ops.extend(parse_sql(sql, line - 1))
        elif name == "bulk_insert":
            pass
    # Project helpers named create_table("name", ...) (e.g. shared utils wrapping op.create_table)
    for _name, args, line in _calls(body, r"(?<![\w.])(create_table)"):
        if _strings(args):
            ops.append(Op("create_table", _strings(args)[0], line=line + offset))
    ops.sort(key=lambda o: o.line)
    # `with op.batch_alter_table("t") as batch_op:` then `batch_op.drop_column("c")` (no table argument)
    blocks = [(m.start(), m.group(2), m.group(1)) for m in re.finditer(
        r"op\.batch_alter_table\(\s*['\"](\w+)['\"][^)]*\)\s+as\s+(\w+)", body)]
    if blocks:
        alias_re = "|".join(sorted({re.escape(b[1]) for b in blocks}))
        for m, args, line in _calls_m(body, rf"\b({alias_re})\.(\w+)"):
            alias, name, line = m.group(1), m.group(2), line + offset
            owner = [b for b in blocks if b[1] == alias and b[0] < m.start()]
            if not owner:
                continue
            table, s = owner[-1][2], _strings(args)
            col = s[0] if s else None
            if name == "add_column" and s:
                sd = _kw(args, "server_default")
                ops.append(Op("add_column", table, col, line, attrs={
                    "not_null": bool(re.search(r"nullable\s*=\s*False|primary_key\s*=\s*True", args)),
                    "default": sd, "volatile_default": bool(sd and VOLATILE_DEFAULTS.search(sd)),
                    "python_default_only": sd is None and _kw(args, "default") is not None}))
            elif name == "drop_column" and s:
                ops.append(Op("drop_column", table, col, line))
            elif name == "alter_column" and s:
                if _kw(args, "new_column_name"):
                    ops.append(Op("rename_column", table, col, line))
                if _kw(args, "type_"):
                    ops.append(Op("alter_type", table, col, line, attrs={"type": _kw(args, "type_"), "using": False}))
                if re.search(r"\bnullable\s*=\s*False", args):
                    ops.append(Op("set_not_null", table, col, line))
            elif name == "create_index":
                ops.append(Op("add_index", table, line=line, attrs={
                    "unique": bool(re.search(r"unique\s*=\s*True", args)),
                    "concurrently": bool(re.search(r"postgresql_concurrently\s*=\s*True", args))}))
            elif name == "drop_index":
                ops.append(Op("drop_index", table, line=line, attrs={"concurrently": "postgresql_concurrently=True" in args}))
            elif name == "create_foreign_key":
                ops.append(Op("add_fk", table, line=line, attrs={"not_valid": False}))
            elif name in ("create_unique_constraint", "create_primary_key"):
                ops.append(Op("add_unique" if "unique" in name else "add_pk", table, line=line, attrs={"using_index": False}))
            elif name == "create_check_constraint":
                ops.append(Op("add_check", table, line=line, attrs={"not_valid": False}))
            elif name == "drop_constraint":
                pass
    # Data migrations through the ORM or a raw connection
    dm = re.search(r"\b(session\.(query|add|merge|execute|bulk_\w+)|bind\.execute|connection\.execute|conn\.execute)\s*\(", body)
    if dm:
        ops.append(Op("data_change", line=_line_at(body, dm.start()) + offset,
                      attrs={"kind": "Python data migration", "where": True}))
    reversible = None
    if down is not None:
        d = re.sub(r'(""".*?"""|#.*)', "", down.group(1), flags=re.DOTALL).strip()
        reversible = d not in ("", "pass", "...") and "NotImplementedError" not in d
    else:
        reversible = False
    autocommit = "autocommit_block" in text
    return Migration("", "alembic", ops, in_transaction=not autocommit, reversible=reversible,
                     notes=["autocommit_block"] if autocommit else [],
                     up_line=_line_at(text, up.start()) if up else 1,
                     down_line=_line_at(text, down.start()) if down else 1)


def _strings_multiline(args: str) -> list[str]:
    triple = re.findall(r'(?:"""|\'\'\')(.*?)(?:"""|\'\'\')', args, re.DOTALL)
    if triple:
        return triple
    joined = "".join(re.findall(r"""['"]([^'"]*)['"]""", args))  # implicit concatenation
    return [joined] if joined else []


# --------------------------------------------------------------------------- Django

def parse_django(text: str) -> Migration:
    ops: list[Op] = []
    for name, args, line in _calls(text, r"\bmigrations\.(\w+)|\b(AddIndexConcurrently|RemoveIndexConcurrently)"):
        name = name or ""
        model = (_strings(_kw(args, "model_name") or "") or [None])[0]
        fname = (_strings(_kw(args, "name") or "") or [None])[0]
        if name == "CreateModel":
            ops.append(Op("create_table", fname and fname.lower(), line=line))
        elif name == "DeleteModel":
            ops.append(Op("drop_table", fname and fname.lower(), line=line))
        elif name == "RenameModel":
            ops.append(Op("rename_table", (_strings(_kw(args, "old_name") or "") or [None])[0], line=line))
        elif name == "AddField":
            fld = _kw(args, "field") or ""
            null_ok = bool(re.search(r"null\s*=\s*True", fld))
            default = _kw(fld, "default")
            ops.append(Op("add_column", model, fname, line, attrs={
                "not_null": not null_ok and "ManyToManyField" not in fld,
                "default": default, "volatile_default": False,
                "callable_default": bool(default and re.search(r"(uuid\.uuid4|timezone\.now|datetime\.now|\w+\.\w+)$", default.strip())
                                         and not re.match(r"^['\"\d-]", default.strip())),
                "django": True}))
            if re.search(r"ForeignKey\(|OneToOneField\(", fld):
                ops.append(Op("add_fk", model, fname, line, attrs={"not_valid": False}))
                if "db_index=False" not in fld:
                    ops.append(Op("add_index", model, fname, line, attrs={"concurrently": False, "implicit": "ForeignKey index"}))
            elif re.search(r"db_index\s*=\s*True|unique\s*=\s*True", fld):
                ops.append(Op("add_index", model, fname, line, attrs={"concurrently": False, "unique": "unique=True" in fld}))
        elif name == "RemoveField":
            ops.append(Op("drop_column", model, fname, line))
        elif name == "RenameField":
            ops.append(Op("rename_column", model, (_strings(_kw(args, "old_name") or "") or [None])[0], line))
        elif name == "AlterField":
            ops.append(Op("alter_field", model, fname, line, attrs={"field": (_kw(args, "field") or "")[:80]}))
        elif name in ("AddIndex", "AddIndexConcurrently"):
            ops.append(Op("add_index", model, line=line, attrs={"concurrently": name == "AddIndexConcurrently"}))
        elif name in ("RemoveIndex", "RemoveIndexConcurrently"):
            ops.append(Op("drop_index", model, line=line, attrs={"concurrently": name == "RemoveIndexConcurrently"}))
        elif name == "AddConstraint":
            kind = "add_unique" if "UniqueConstraint" in args else "add_check"
            ops.append(Op(kind, model, line=line, attrs={"not_valid": False, "using_index": False}))
        elif name == "RunSQL":
            for sql in _strings_multiline(args.split("reverse_sql")[0]):
                ops.extend(parse_sql(sql, line - 1))
            if "reverse_sql" not in args and len(_split_top(args)) < 2:
                ops.append(Op("irreversible", line=line, attrs={"what": "RunSQL without reverse_sql"}))
        elif name == "RunPython":
            ops.append(Op("data_change", line=line, attrs={"kind": "RunPython", "where": True}))
            if len(_split_top(args)) < 2 and "reverse_code" not in args:
                ops.append(Op("irreversible", line=line, attrs={"what": "RunPython without reverse_code"}))
    atomic_false = bool(re.search(r"atomic\s*=\s*False", text))
    return Migration("", "django", ops, in_transaction=not atomic_false)


# --------------------------------------------------------------------------- Rails

def parse_rails(text: str) -> Migration:
    ops: list[Op] = []
    in_change = bool(re.search(r"def change\b", text))
    lines = text.splitlines()
    assured_indent, change_table, change_indent = None, None, None
    for i, raw in enumerate(lines, start=1):
        ln = raw.strip()
        indent = len(raw) - len(raw.lstrip())
        if ln.startswith("#"):
            continue
        if ln == "end" and assured_indent is not None and indent == assured_indent:
            assured_indent = None
            continue
        if ln == "end" and change_table and indent == change_indent:
            change_table = None
            continue
        if re.match(r"safety_assured\s+do\b", ln):
            assured_indent = indent
            continue
        inline = re.match(r"safety_assured\s*\{\s*(.*?)\s*\}\s*$", ln)
        assured = assured_indent is not None or bool(inline)
        if inline:
            ln = inline.group(1)
        ln = re.sub(r"^(?:ActiveRecord::Base\.)?connection\.", "", ln)
        before = len(ops)
        m = re.match(r"change_table[ (]+:?['\"]?(\w+)", ln)
        if m:
            change_table, change_indent = m.group(1), indent
            continue
        if change_table:
            t = re.match(r"\w+\.(remove|rename|index|remove_index|change|references|belongs_to|column|string|text|integer|bigint|boolean|datetime|decimal|uuid|jsonb)\b[ (]*(.*)$", ln)
            if t:
                fn, args = t.group(1), t.group(2)
                sy = _symbols(args)
                if fn == "remove":
                    ops.extend(Op("drop_column", change_table, c, i) for c in sy if c not in ("type",))
                elif fn == "rename" and len(sy) >= 2:
                    ops.append(Op("rename_column", change_table, sy[0], i, attrs={"new": sy[1]}))
                elif fn == "index":
                    ops.append(Op("add_index", change_table, line=i, attrs={"concurrently": "concurrently" in args}))
                elif fn == "remove_index":
                    ops.append(Op("drop_index", change_table, line=i, attrs={"concurrently": "concurrently" in args}))
                elif fn == "change" and len(sy) >= 2:
                    ops.append(Op("alter_type", change_table, sy[0], i, attrs={"type": sy[1], "using": False}))
                elif fn in ("references", "belongs_to") and sy:
                    ops.append(Op("add_column", change_table, f"{sy[0]}_id", i, attrs={"not_null": "null: false" in args, "default": None}))
                    if "index: false" not in args:
                        ops.append(Op("add_index", change_table, f"{sy[0]}_id", i, attrs={"concurrently": False, "implicit": "t.references index"}))
                elif sy:
                    col = sy[0]
                    ops.append(Op("add_column", change_table, col, i, attrs={
                        "not_null": bool(re.search(r"null:\s*false", args)), "default": _kw(args, "default")}))
                if assured:
                    for o in ops[before:]:
                        o.attrs["acknowledged"] = True
                continue
        m = re.match(r"(?:connection\.)?(\w+)[ (]+(.*?)\)?\s*(?:do\b.*)?$", ln)
        if not m:
            continue
        fn, args = m.group(1), m.group(2)
        sy = _symbols(args)
        if fn == "create_table" and sy:
            ops.append(Op("create_table", sy[0], line=i))
        elif fn == "drop_table" and sy:
            ops.append(Op("drop_table", sy[0], line=i))
        elif fn == "rename_table" and len(sy) >= 2:
            ops.append(Op("rename_table", sy[0], line=i, attrs={"new": sy[1]}))
        elif fn == "add_column" and len(sy) >= 2:
            default = _kw(args, "default")
            ops.append(Op("add_column", sy[0], sy[1], i, attrs={
                "not_null": bool(re.search(r"null:\s*false", args)), "default": default,
                "volatile_default": bool(default and VOLATILE_DEFAULTS.search(default))}))
        elif fn in ("add_reference", "add_belongs_to") and len(sy) >= 2:
            col = f"{sy[1]}_id"
            ops.append(Op("add_column", sy[0], col, i, attrs={"not_null": bool(re.search(r"null:\s*false", args)), "default": None}))
            if not re.search(r"index:\s*false", args):
                ops.append(Op("add_index", sy[0], col, i, attrs={"concurrently": "concurrently" in args, "implicit": "add_reference index"}))
            if re.search(r"foreign_key:\s*(true|\{)", args):
                ops.append(Op("add_fk", sy[0], col, i, attrs={"not_valid": False}))
        elif fn == "remove_column" and len(sy) >= 2:
            ops.append(Op("drop_column", sy[0], sy[1], i))
            if in_change and len(sy) < 3:
                ops.append(Op("irreversible", sy[0], sy[1], i, attrs={"what": "remove_column in `change` without a type"}))
        elif fn == "rename_column" and len(sy) >= 3:
            ops.append(Op("rename_column", sy[0], sy[1], i, attrs={"new": sy[2]}))
        elif fn == "change_column" and len(sy) >= 3:
            ops.append(Op("alter_type", sy[0], sy[1], i, attrs={"type": sy[2], "using": False}))
        elif fn == "change_column_null" and len(sy) >= 2 and re.search(r",\s*false\b", args):
            ops.append(Op("set_not_null", sy[0], sy[1], i))
        elif fn == "add_index" and sy:
            ops.append(Op("add_index", sy[0], line=i, attrs={"concurrently": "concurrently" in args,
                                                            "unique": bool(re.search(r"unique:\s*true", args))}))
        elif fn == "remove_index" and sy:
            ops.append(Op("drop_index", sy[0], line=i, attrs={"concurrently": "concurrently" in args}))
        elif fn == "add_foreign_key" and len(sy) >= 2:
            ops.append(Op("add_fk", sy[0], line=i, attrs={"not_valid": bool(re.search(r"validate:\s*false", args))}))
        elif fn == "add_check_constraint" and sy:
            ops.append(Op("add_check", sy[0], line=i, attrs={"not_valid": bool(re.search(r"validate:\s*false", args))}))
        elif fn == "execute":
            sql = "".join(re.findall(r"""['"]([^'"]*)['"]""", args))
            heredoc = re.match(r"<<[~-]?['\"]?(\w+)", args)
            if heredoc:
                tag = heredoc.group(1)
                body = []
                for nxt in lines[i:]:
                    if nxt.strip() == tag:
                        break
                    body.append(nxt)
                sql = "\n".join(body)
            ops.extend(parse_sql(sql, i if heredoc else i - 1))
        if assured:
            for o in ops[before:]:
                o.attrs["acknowledged"] = True
    no_tx = "disable_ddl_transaction!" in text
    reversible = None
    if "def up" in text and "def down" not in text:
        reversible = False
    if re.search(r"raise\s+ActiveRecord::IrreversibleMigration", text):
        reversible = False
    return Migration("", "rails", ops, in_transaction=not no_tx, reversible=reversible)


# --------------------------------------------------------------------------- Knex

def parse_knex(text: str) -> Migration:
    ops: list[Op] = []
    up = re.search(r"(?:exports\.up|export\s+(?:async\s+)?function\s+up|up\s*[:=]\s*(?:async\s*)?(?:function)?)(.*?)(?=exports\.down|export\s+(?:async\s+)?function\s+down|down\s*[:=]|\Z)", text, re.DOTALL)
    body = up.group(1) if up else text
    offset = _line_at(text, up.start(1)) - 1 if up else 0
    current, creating = None, False
    for i, raw in enumerate(body.splitlines(), start=1):
        ln, line = raw.strip(), i + offset
        m = re.search(r"\.(createTable|createTableIfNotExists|alterTable|table)\(\s*['\"`](\w+)['\"`]", ln)
        if m:
            current, creating = m.group(2), m.group(1).startswith("create")
            if creating:
                ops.append(Op("create_table", current, line=line))
            continue
        m = re.search(r"\.(dropTable|dropTableIfExists)\(\s*['\"`](\w+)", ln)
        if m:
            ops.append(Op("drop_table", m.group(2), line=line))
        m = re.search(r"\.renameTable\(\s*['\"`](\w+)['\"`]\s*,\s*['\"`](\w+)", ln)
        if m:
            ops.append(Op("rename_table", m.group(1), line=line, attrs={"new": m.group(2)}))
        raw_sql = re.findall(r"\.raw\(\s*[`'\"](.*?)[`'\"]", ln)
        for sql in raw_sql:
            ops.extend(parse_sql(sql, line - 1))
        if raw_sql or not current or creating:
            continue
        m = re.search(r"\.dropColumns?\(([^)]*)\)", ln)
        if m:
            for c in _strings(m.group(1)):
                ops.append(Op("drop_column", current, c, line))
            continue
        m = re.search(r"\.renameColumn\(\s*['\"`](\w+)['\"`]\s*,\s*['\"`](\w+)", ln)
        if m:
            ops.append(Op("rename_column", current, m.group(1), line, attrs={"new": m.group(2)}))
            continue
        m = re.search(r"\b\w+\.(index|unique|foreign|primary)\(", ln)
        if m:
            kind = {"index": "add_index", "unique": "add_unique", "foreign": "add_fk", "primary": "add_pk"}[m.group(1)]
            ops.append(Op(kind, current, line=line, attrs={"concurrently": False, "not_valid": False, "using_index": False}))
            continue
        m = re.search(r"\b\w+\.(?!index|unique|foreign|primary|dropColumn|renameColumn|drop)(\w+)\(\s*['\"`](\w+)['\"`]", ln)
        if m:
            col = m.group(2)
            if ".alter()" in ln:
                ops.append(Op("alter_type", current, col, line, attrs={"type": m.group(1), "using": False}))
                if ".notNullable()" in ln:
                    ops.append(Op("set_not_null", current, col, line))
            else:
                d = re.search(r"\.defaultTo\((.*?)\)", ln)
                ops.append(Op("add_column", current, col, line, attrs={
                    "not_null": ".notNullable()" in ln, "default": d.group(1) if d else None,
                    "volatile_default": bool(d and VOLATILE_DEFAULTS.search(d.group(1)))}))
                if ".references(" in ln:
                    ops.append(Op("add_fk", current, col, line, attrs={"not_valid": False}))
                if ".unique()" in ln:
                    ops.append(Op("add_unique", current, col, line, attrs={"using_index": False}))
    no_tx = bool(re.search(r"transaction\s*:\s*false|disableTransactions", text))
    has_down = bool(re.search(r"exports\.down|function\s+down|down\s*[:=]", text))
    return Migration("", "knex", ops, in_transaction=not no_tx, reversible=has_down or None)


# --------------------------------------------------------------------------- detection

def detect(path: str, text: str) -> str | None:
    p = path.lower()
    if p.endswith(".sql"):
        return "sql"
    if p.endswith(".py"):
        if re.search(r"migrations\.Migration\b", text):
            return "django"
        if re.search(r"def upgrade\s*\(", text) and re.search(r"alembic|\bop\.|^down_revision\s*[:=]", text, re.IGNORECASE | re.MULTILINE):
            return "alembic"
    if p.endswith(".rb") and re.search(r"ActiveRecord::Migration", text):
        return "rails"
    if p.endswith((".js", ".ts", ".mjs", ".cjs")) and re.search(r"knex|\.schema\.", text) \
            and re.search(r"exports\.up|function\s+up|up\s*[:=]", text):
        return "knex"
    return None


def parse_file(path: str, text: str, framework: str | None = None) -> Migration | None:
    fw = framework or detect(path, text)
    if fw is None:
        return None
    if fw == "sql":
        ops = parse_sql(text)
        mig = Migration(path, "sql", ops, in_transaction=True if any(o.kind == "begin" for o in ops) else None)
    else:
        mig = {"alembic": parse_alembic, "django": parse_django, "rails": parse_rails, "knex": parse_knex}[fw](text)
        mig.path = path
    return mig


# --------------------------------------------------------------------------- code references

SKIP_DIRS = {".git", "node_modules", "venv", ".venv", "env", "dist", "build", "__pycache__", "migrations", "migration",
             "migrate", "versions", "vendor", "target", "coverage", ".next", ".nuxt", ".tox", ".mypy_cache",
             ".pytest_cache", "site-packages", "tmp", "log", "logs"}
CODE_EXT = {".py", ".rb", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".java", ".kt", ".cs", ".php",
            ".erb", ".haml", ".slim", ".html", ".vue", ".svelte", ".graphql", ".gql", ".prisma", ".sql",
            ".scala", ".ex", ".exs", ".rs", ".swift", ".dart", ".yml", ".yaml"}
GENERIC = {"id", "name", "type", "status", "data", "value", "key", "code", "title", "state", "kind", "date",
           "time", "user", "email", "body", "text", "url", "slug"}


class RefIndex:
    """Lazily loads the repo's source files once, then answers identifier searches."""

    def __init__(self, root: str | None, max_files: int = 20000, max_bytes: int = 1_000_000):
        self.root, self.files = root, None
        self.max_files, self.max_bytes = max_files, max_bytes

    def _load(self):
        self.files = []
        if not self.root:
            return
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
            for f in filenames:
                if Path(f).suffix.lower() not in CODE_EXT:
                    continue
                fp = os.path.join(dirpath, f)
                try:
                    if os.path.getsize(fp) > self.max_bytes:
                        continue
                    with open(fp, encoding="utf-8", errors="ignore") as fh:
                        content = fh.read()
                    if detect(fp, content):  # other migrations aren't "code that uses the column"
                        continue
                    self.files.append((os.path.relpath(fp, self.root), content))
                except OSError:
                    continue
                if len(self.files) >= self.max_files:
                    return

    def search(self, name: str, table: str | None, exclude: set[str], limit: int = 8) -> list[dict]:
        if self.files is None:
            self._load()
        if not name or len(name) < 3:
            return []
        word = re.compile(rf"\b{re.escape(name)}\b")
        variants = _table_variants(table)
        strong, weak = [], []
        for rel, content in self.files:
            if rel in exclude:
                continue
            if not word.search(content):
                continue
            same_entity = bool(variants) and any(re.search(rf"\b{re.escape(v)}\b", content, re.IGNORECASE) for v in variants)
            for ln_no, ln in enumerate(content.splitlines(), start=1):
                if word.search(ln):
                    hit = {"file": rel, "line": ln_no, "code": ln.strip()[:120], "confidence": "likely" if same_entity else "possible"}
                    (strong if same_entity else weak).append(hit)
                    break
        return (strong + weak)[:limit]


def _table_variants(table: str | None) -> list[str]:
    if not table:
        return []
    t = table.lower()
    singular = re.sub(r"ies$", "y", t) if t.endswith("ies") else re.sub(r"(?<!s)s$", "", t)
    camel = "".join(p.capitalize() for p in singular.split("_"))
    return sorted({t, singular, camel, singular.replace("_", "")} - {""})


# --------------------------------------------------------------------------- rules

def check(mig: Migration, *, dialect: str = "postgres", small_tables: set[str] | None = None,
          refs: RefIndex | None = None) -> list[Finding]:
    small = {t.lower() for t in (small_tables or set())}
    created = {o.table.lower() for o in mig.ops if o.kind == "create_table" and o.table}
    has_timeout = any(o.kind == "set_timeout" and "lock_timeout" in o.text.lower() for o in mig.ops)
    pg = dialect == "postgres"
    out: list[Finding] = []
    fw = mig.framework

    def new_table(op: Op) -> bool:
        return bool(op.table) and op.table.lower() in created

    def big(op: Op) -> bool:
        # Tables marked small still get findings; add() downgrades lock rules to INFO for them.
        return not new_table(op)

    def add(rule, sev, title, op, why, fix, references=None):
        if sev in (BLOCK, REVIEW) and op.table and op.table.lower() in small and rule in LOCK_RULES:
            sev = INFO
            why += " (Downgraded: you marked this table as small.)"
        elif op.attrs.get("acknowledged") and sev in (BLOCK, REVIEW):
            sev = REVIEW if sev == BLOCK else INFO
            why += " (Wrapped in `safety_assured`, so someone has already reviewed it; downgraded one level. Double-check.)"
        out.append(Finding(rule, sev, title, mig.path, op.line, op.table, op.column, why, fix, references or []))

    locking = False
    for op in mig.ops:
        k, a = op.kind, op.attrs
        tc = f"`{op.table}`" + (f".`{op.column}`" if op.column else "") if op.table else "the table"

        if k == "add_index" and big(op):
            locking = True
            if pg and not a.get("concurrently"):
                extra = f" ({a['implicit']} is created automatically)" if a.get("implicit") else ""
                add("MG001", BLOCK, "Index created without CONCURRENTLY", op,
                    f"Building an index on {tc}{extra} takes a SHARE lock: every INSERT, UPDATE and DELETE on the "
                    "table waits until the index finishes. On a large table that is minutes of write downtime.",
                    FIX["concurrent_index"][fw])
            elif not pg and dialect == "mysql" and "algorithm" not in op.text.lower():
                add("MG101", REVIEW, "MySQL index without ALGORITHM/LOCK clause", op,
                    "Without ALGORITHM=INPLACE, LOCK=NONE MySQL may pick a copying or locking strategy silently.",
                    "Add `ALGORITHM=INPLACE, LOCK=NONE` so MySQL fails fast instead of locking, or use gh-ost/pt-online-schema-change for very large tables.")
        if k == "add_index" and pg and a.get("concurrently") and mig.in_transaction:
            add("MG012", BLOCK, "CONCURRENTLY inside a transaction", op,
                "Postgres refuses to run CREATE INDEX CONCURRENTLY inside a transaction block, and "
                f"{FW_NAME.get(fw, 'this tool')} wraps migrations in one by default, so this migration will fail.",
                FIX["no_transaction"][fw])
        if k == "drop_index" and pg and big(op) and not a.get("concurrently") and not new_table(op):
            add("MG013", REVIEW, "Index dropped without CONCURRENTLY", op,
                "DROP INDEX takes an ACCESS EXCLUSIVE lock on the table; queued behind a long query it blocks all reads and writes.",
                "Use `DROP INDEX CONCURRENTLY` (outside a transaction).")

        if k == "add_column" and not new_table(op):
            if a.get("not_null") and not a.get("default"):
                if a.get("python_default_only"):
                    why = (f"Adding NOT NULL column {tc} with only a Python-side `default=`: the database has no "
                           "default, so existing rows can't be filled and the migration fails on a non-empty table.")
                else:
                    why = (f"Adding NOT NULL column {tc} without a default fails on any non-empty table "
                           "(existing rows would be NULL).")
                fix = FIX["not_null_column"][fw]
                if a.get("python_default"):
                    fix = (f"Use `server_default={a['python_default']}` instead of `default=` (a database default, so existing "
                           "rows are filled; constant defaults are instant on Postgres 11+). " + fix)
                add("MG002", BLOCK, "NOT NULL column added without a default", op, why, fix)
            if a.get("volatile_default"):
                locking = True
                add("MG008", BLOCK if big(op) else REVIEW, "Column default forces a full table rewrite", op,
                    f"The default for {tc} is volatile (different per row: random/uuid/serial/identity/generated). "
                    "Postgres must rewrite every row while holding an ACCESS EXCLUSIVE lock, blocking reads and writes.",
                    "Add the column as nullable without a default, backfill in batches, then set the default for new rows "
                    "(and NOT NULL via a validated CHECK constraint if needed).")
            if a.get("callable_default"):
                add("MG014", REVIEW, "Callable default fills every existing row with the same value", op,
                    f"Django evaluates the callable default for {tc} once and writes that single value into every existing row "
                    "(e.g. all rows get the same UUID or timestamp). With unique=True the migration fails.",
                    "Add the field with null=True, backfill per row in a separate data migration (RunPython in batches), then make it non-null.")

        if k == "alter_type" and not new_table(op):
            locking = True
            t = str(a.get("type", ""))
            norm = t.strip("'\"").replace("sa.", "").replace("String", "varchar").replace("Text", "text")
            widening = pg and bool(WIDENING_TYPES.match(norm))
            note = ("Increasing a varchar length or changing varchar to text is metadata-only in Postgres, "
                    "so this may be safe; confirm the old type.") if widening else ""
            new_num, old_num = NUMERIC_TYPE.search(t), NUMERIC_TYPE.search(str(a.get("old_type") or ""))
            if pg and new_num:
                widening = True
                if old_num and old_num.group(2) == new_num.group(2) and int(new_num.group(1)) >= int(old_num.group(1)):
                    note = (f"Precision goes up ({old_num.group(1)} to {new_num.group(1)}) with the same scale: "
                            "metadata-only in Postgres 9.2+ (no rewrite, only a brief lock).")
                else:
                    note = ("If this only increases numeric precision and keeps the same scale, it's metadata-only in "
                            "Postgres 9.2+; any scale change rewrites the table. Confirm the old type.")
            add("MG003", REVIEW if widening else BLOCK, "Column type change", op,
                f"Changing the type of {tc} to `{t[:40]}` usually rewrites the whole table under an ACCESS EXCLUSIVE lock "
                "(no reads or writes until it finishes) and can break running code. " + note,
                FIX["type_change"][fw])
        if k == "alter_field":
            add("MG015", INFO, "AlterField: check the SQL it generates", op,
                f"Django's AlterField on {tc} can be harmless (e.g. help_text) or rewrite the table (type/null change). "
                "The operation alone doesn't say which.",
                "Run `python manage.py sqlmigrate <app> <migration>` and check the SQL with `--stdin`, e.g. "
                "`python manage.py sqlmigrate app 0042 | python3 migration_guard.py --stdin`.")

        if k == "set_not_null" and big(op):
            locking = True
            add("MG007", REVIEW, "SET NOT NULL scans the whole table under lock", op,
                f"Setting {tc} NOT NULL makes Postgres scan every row while holding an ACCESS EXCLUSIVE lock.",
                FIX["set_not_null"][fw])

        if k == "add_fk" and big(op) and not a.get("not_valid"):
            locking = True
            add("MG006", REVIEW, "Foreign key validated immediately", op,
                f"Adding a foreign key on {tc} validates every existing row while locking both this table and the "
                "referenced table against writes.",
                FIX["foreign_key"][fw])
        if k in ("add_unique", "add_pk") and big(op) and not a.get("using_index"):
            locking = True
            label = "UNIQUE constraint" if k == "add_unique" else "PRIMARY KEY"
            add("MG011", REVIEW, f"{label} built under lock", op,
                f"Adding a {label} on {tc} builds its index while blocking writes.",
                "Create the unique index first with `CREATE UNIQUE INDEX CONCURRENTLY`, then attach it: "
                f"`ALTER TABLE ... ADD CONSTRAINT ... {'UNIQUE' if k == 'add_unique' else 'PRIMARY KEY'} USING INDEX <index>`.")
        if k == "add_check" and big(op) and not a.get("not_valid"):
            locking = True
            add("MG016", REVIEW, "CHECK constraint validated immediately", op,
                f"Adding a CHECK constraint on {tc} scans all rows while blocking writes.",
                "Add it with `NOT VALID` (blocks only briefly), then run `VALIDATE CONSTRAINT` separately "
                "(only a SHARE UPDATE EXCLUSIVE lock; reads and writes continue).")

        if k == "drop_column" and not new_table(op):
            hits = refs.search(op.column, op.table, {mig.path}) if refs else []
            likely = [h for h in hits if h["confidence"] == "likely"]
            generic = (op.column or "").lower() in GENERIC
            sev = BLOCK if likely and not generic else REVIEW
            why = (f"Dropping {tc} breaks any running code that still reads or writes it. During a deploy the old "
                   "version of the app keeps running for a while, so even code you've already changed can fail.")
            if likely:
                why += f" {len(likely)} file(s) in the codebase still appear to use it."
            elif generic:
                why += f" (`{op.column}` is a common name, so the code search below may contain false positives.)"
            add("MG004", sev, "Column dropped", op, why, FIX["drop_column"][fw], hits)
        if k == "drop_table" and not new_table(op):
            hits = refs.search(op.table, op.table, {mig.path}) if refs else []
            add("MG017", BLOCK, "Table dropped (data loss)", op,
                f"Dropping {tc} deletes its data permanently and breaks any code still using it."
                + (f" {len(hits)} file(s) still mention it." if hits else ""),
                "Stop all reads/writes in code and deploy that first. Back up or rename the table (e.g. `_deprecated_<name>`) "
                "for a release before dropping it, so you can recover.", hits)
        if k == "truncate" and not new_table(op):
            add("MG018", BLOCK, "TRUNCATE in a migration (data loss)", op,
                f"TRUNCATE deletes every row in {tc} and takes an ACCESS EXCLUSIVE lock.",
                "Remove it unless losing all data is intended. If it is, make it an explicit, reviewed one-off operation, not a migration.")
        if k in ("rename_column", "rename_table") and not new_table(op):
            name = op.column if k == "rename_column" else op.table
            hits = refs.search(name, op.table, {mig.path}) if refs else []
            what = "column" if k == "rename_column" else "table"
            add("MG005", BLOCK, f"{what.capitalize()} renamed", op,
                f"Renaming {tc} breaks the currently running app the moment the migration runs: old code still "
                f"uses the old name until every server is on the new version."
                + (f" {len(hits)} file(s) still use the old name." if hits else ""),
                FIX["rename_column" if k == "rename_column" else "rename_table"][fw], hits)

        if k == "data_change":
            if a.get("kind") == "RunPython":
                add("MG009", REVIEW, "Data migration inside the schema migration", op,
                    "RunPython runs inside the migration transaction: large updates hold row locks for the whole run, "
                    "bloat the table and can time out the deploy.",
                    "Move backfills to a separate migration (or a background job) that processes rows in batches of ~1,000 "
                    "with short transactions; keep schema changes and data changes apart.")
            elif not new_table(op):
                add("MG009", REVIEW, f"{a.get('kind')} on existing rows in a migration", op,
                    f"{a.get('kind')} on {tc}" + ("" if a.get("where") else " without a WHERE clause touches every row and")
                    + " runs in one transaction: it locks rows for the whole run and can stall the deploy on large tables.",
                    "Backfill in batches (e.g. `WHERE id BETWEEN x AND y`, ~1,000 rows per transaction) in a separate step or background job.")

        if k == "irreversible":
            add("MG019", INFO, "Migration can't be rolled back", op,
                f"{a.get('what', 'This operation')}: if the deploy goes wrong you can't run the migration backwards.",
                FIX["irreversible"][fw])

    if mig.reversible is False and mig.ops:
        destructive = any(o.kind in ("drop_column", "drop_table", "alter_type", "truncate") and not new_table(o)
                          for o in mig.ops)
        out.append(Finding("MG019", REVIEW if destructive else INFO, "Migration has no working rollback", mig.path,
                           mig.down_line, None, None,
                           "The down/downgrade step is missing or empty, so a failed deploy can't be rolled back automatically."
                           + (" This migration also drops or rewrites data, so there'd be no way back at all." if destructive else ""),
                           FIX["irreversible"][fw]))
    locking = locking or any(o.kind in DDL_ON_EXISTING and not new_table(o) for o in mig.ops)
    if pg and locking and not has_timeout:
        out.append(Finding("MG010", INFO, "No lock_timeout set", mig.path, mig.up_line, None, None,
                           "Lock-taking DDL that waits behind a long-running query also blocks every query queued after it. "
                           "A lock_timeout makes the migration fail fast (and be retried) instead of freezing the table.",
                           FIX["lock_timeout"][fw]))
    if pg and fw == "sql" and mig.in_transaction is None and any(
            o.kind in ("add_index", "drop_index") and o.attrs.get("concurrently") for o in mig.ops):
        out.append(Finding("MG012", INFO, "Check your tool runs this outside a transaction", mig.path, 1, None, None,
                           "CONCURRENTLY can't run inside a transaction. Some tools (e.g. Flyway, Prisma) wrap each migration in one.",
                           "Flyway: put CONCURRENTLY statements in their own migration and set `executeInTransaction=false` for it. "
                           "Prisma: put them in a separate migration; if it fails, apply with `prisma db execute` and mark it applied."))
    out.sort(key=lambda f: (-RANK[f.severity], f.line))
    return out


# Any of these on an existing table takes at least a brief ACCESS EXCLUSIVE / SHARE lock.
DDL_ON_EXISTING = {"add_column", "drop_column", "rename_column", "rename_table", "alter_type", "set_not_null",
                   "add_fk", "add_unique", "add_pk", "add_check", "add_index", "drop_index", "drop_table", "truncate"}
LOCK_RULES = {"MG001", "MG003", "MG006", "MG007", "MG008", "MG011", "MG013", "MG016"}
FW_NAME = {"alembic": "Alembic", "django": "Django", "rails": "Rails", "knex": "Knex"}


def _fix(sql, alembic, django, rails, knex):
    return {"sql": sql, "alembic": alembic, "django": django, "rails": rails, "knex": knex}


FIX = {
    "concurrent_index": _fix(
        "`CREATE INDEX CONCURRENTLY ...` in a migration that does not run inside a transaction.",
        "`op.create_index(..., postgresql_concurrently=True)` inside `with op.get_context().autocommit_block():`.",
        "Use `AddIndexConcurrently` (django.contrib.postgres.operations) and set `atomic = False` on the Migration.",
        "`add_index ..., algorithm: :concurrently` and add `disable_ddl_transaction!` to the migration class.",
        "Use `knex.raw('CREATE INDEX CONCURRENTLY ...')` and set `exports.config = { transaction: false }`."),
    "no_transaction": _fix(
        "Remove the surrounding BEGIN/COMMIT or put this statement in its own migration run without a transaction.",
        "Wrap the operation in `with op.get_context().autocommit_block():`.",
        "Add `atomic = False` to the Migration class.",
        "Add `disable_ddl_transaction!` to the migration class.",
        "Add `exports.config = { transaction: false };` to the migration."),
    "not_null_column": _fix(
        "Add the column with a constant DEFAULT (`ADD COLUMN c int NOT NULL DEFAULT 0` is instant on Postgres 11+), "
        "or add it nullable, backfill in batches, then enforce NOT NULL via a validated CHECK constraint.",
        "Use `server_default=sa.text('0')` (a database default; `default=` is Python-only), or add it with "
        "`nullable=True`, backfill, then tighten in a later migration.",
        "Give the field a constant `default=` (or add `db_default=` on Django 5+), or add it with `null=True`, backfill, then make it non-null.",
        "Add `default: <constant>` together with `null: false`, or add it nullable, backfill, then `change_column_null` in a later migration.",
        "Chain `.notNullable().defaultTo(<constant>)`, or add it nullable, backfill, then make it non-null later."),
    "type_change": _fix(
        "Expand/contract: add a new column with the new type, write to both from the app, backfill in batches, switch reads, then drop the old column.",
        "Add a new column (`op.add_column`), dual-write and backfill, switch reads, then drop the old one in a later release.",
        "Add a new field, dual-write and backfill (RunPython in batches), switch reads, then remove the old field later.",
        "Add a new column, dual-write and backfill, switch reads, then remove the old one later (the strong_migrations gem automates checks like this).",
        "Add a new column, dual-write and backfill, switch reads, then drop the old one later."),
    "set_not_null": _fix(
        "`ALTER TABLE t ADD CONSTRAINT c_not_null CHECK (col IS NOT NULL) NOT VALID;` then `VALIDATE CONSTRAINT c_not_null;` "
        "then `SET NOT NULL` (Postgres 12+ uses the validated check and skips the scan) and drop the check.",
        "Run the CHECK ... NOT VALID / VALIDATE / SET NOT NULL sequence with `op.execute(...)` over separate steps.",
        "Use `RunSQL` for the CHECK ... NOT VALID / VALIDATE / SET NOT NULL sequence (or `AddConstraintNotValid` + `ValidateConstraint`).",
        "`add_check_constraint :t, \"col IS NOT NULL\", validate: false`, then `validate_check_constraint`, then `change_column_null` in a later migration.",
        "Use `knex.raw` for the CHECK ... NOT VALID / VALIDATE / SET NOT NULL sequence."),
    "foreign_key": _fix(
        "`ALTER TABLE ... ADD CONSTRAINT fk ... NOT VALID;` then, in a separate migration, `ALTER TABLE ... VALIDATE CONSTRAINT fk;`.",
        "Create it with `op.execute('ALTER TABLE ... ADD CONSTRAINT ... NOT VALID')`, then validate in a later migration.",
        "Add the field with `db_constraint=False`, then add the constraint via `RunSQL` with NOT VALID and validate separately.",
        "`add_foreign_key ..., validate: false`, then `validate_foreign_key` in a separate migration.",
        "Use `knex.raw('ALTER TABLE ... ADD CONSTRAINT ... NOT VALID')`, then validate separately."),
    "drop_column": _fix(
        "Two deploys: (1) ship code that no longer uses the column; (2) then drop it in a later migration.",
        "Two deploys: (1) remove all uses in code; (2) drop the column in a later migration.",
        "Two deploys: remove the field from the model using `SeparateDatabaseAndState` (state only) first, deploy, then drop the column.",
        "Two deploys: add `self.ignored_columns += [\"col\"]` to the model and deploy, then drop the column.",
        "Two deploys: (1) remove all uses in code; (2) drop the column in a later migration."),
    "rename_column": _fix(
        "Expand/contract: add the new column, dual-write, backfill, switch reads to it, then drop the old one. "
        "(Or rename and ship a view/compat layer if your app supports it.)",
        "Add the new column, dual-write and backfill, switch reads, then drop the old one over separate releases.",
        "Keep the DB column name and set `db_column='old_name'` on the renamed field; or add a new field and migrate in steps.",
        "Add the new column, dual-write and backfill, switch reads, then drop the old one (or use `alias_attribute` during the transition).",
        "Add the new column, dual-write and backfill, switch reads, then drop the old one."),
    "rename_table": _fix(
        "Create the new table (or a view with the new name), dual-write or point a view at the old table, switch code, then drop the old name.",
        "Create a view with the new name pointing at the old table, switch code to it, then rename for real later.",
        "Set `db_table` on the renamed model to keep the old table name, or migrate through a view in steps.",
        "Set `self.table_name = \"old_name\"` on the renamed model, or migrate through a view in steps.",
        "Create a view with the new name, switch code, then rename in a later release."),
    "irreversible": _fix(
        "Write the matching down migration (or document the manual rollback).",
        "Implement `downgrade()` with the reverse operations.",
        "Add `reverse_sql=` / `reverse_code=` (use `migrations.RunPython.noop` if nothing needs undoing).",
        "Use `up`/`down` methods, or pass the column type to `remove_column` so `change` can reverse it.",
        "Implement `exports.down`."),
    "lock_timeout": _fix(
        "Start the migration with `SET lock_timeout = '5s';` and retry on failure.",
        "Add `op.execute(\"SET lock_timeout = '5s'\")` at the start of `upgrade()`.",
        "Add `migrations.RunSQL(\"SET lock_timeout = '5s'\", migrations.RunSQL.noop)` as the first operation.",
        "Add `execute \"SET lock_timeout = '5s'\"` at the start (or configure it globally, e.g. with strong_migrations).",
        "Add `await knex.raw(\"SET lock_timeout = '5s'\")` at the start of `up`."),
}


# --------------------------------------------------------------------------- output

def verdict(findings: list[Finding]) -> str:
    if any(f.severity == BLOCK for f in findings):
        return BLOCK
    if any(f.severity == REVIEW for f in findings):
        return REVIEW
    return "SAFE"


def to_markdown(migs: list[Migration], findings: list[Finding], skipped: list[str], dialect: str) -> str:
    v = verdict(findings)
    counts = {s: sum(f.severity == s for f in findings) for s in (BLOCK, REVIEW, INFO)}
    icon = {"SAFE": "✅", REVIEW: "⚠️", BLOCK: "⛔"}[v]
    out = ["# Migration Guard report", "",
           (f"**Verdict: {icon} {v}** ({counts[BLOCK]} blocking, {counts[REVIEW]} to review, {counts[INFO]} notes) "
            f"· {len(migs)} migration(s) checked · dialect: {dialect}"), ""]
    if not findings:
        out.append("No risky operations found.")
    for mig in migs:
        mf = [f for f in findings if f.file == mig.path]
        if not mf:
            continue
        out += [f"## `{mig.path}` ({mig.framework})", "",
                "| | Rule | Line | Issue | Target |", "|---|---|---|---|---|"]
        for f in mf:
            target = f"`{f.table}`" + (f".`{f.column}`" if f.column else "") if f.table else ""
            out.append(f"| {ICON[f.severity]} {f.severity} | {f.rule} | {f.line} | {f.title} | {target} |")
        out.append("")
        for f in mf:
            out += [f"### {ICON[f.severity]} {f.rule}: {f.title} (line {f.line})", "", f"**Why:** {f.why}", "",
                    f"**Safer:** {f.fix}", ""]
            if f.references:
                out.append("**Code that still uses it:**")
                out += [f"- `{r['file']}:{r['line']}` ({r['confidence']}): `{r['code']}`" for r in f.references]
                out.append("")
    if skipped:
        out += ["", "_Not recognised as migrations (skipped):_ " + ", ".join(f"`{s}`" for s in skipped)]
    return "\n".join(out).rstrip() + "\n"


def to_json(migs, findings, skipped, dialect) -> str:
    return json.dumps({
        "version": __version__, "verdict": verdict(findings), "dialect": dialect,
        "migrations": [{"path": m.path, "framework": m.framework, "operations": len(m.ops),
                        "in_transaction": m.in_transaction, "reversible": m.reversible} for m in migs],
        "findings": [asdict(f) for f in findings], "skipped": skipped}, indent=2)


# --------------------------------------------------------------------------- CLI

MIGRATION_HINT = re.compile(r"(migrat|alembic|versions|db/migrate|prisma|flyway|schema)", re.IGNORECASE)


def collect(paths: list[str]) -> list[str]:
    files = []
    for p in paths:
        if os.path.isdir(p):
            for dirpath, dirnames, filenames in os.walk(p):
                dirnames[:] = [d for d in dirnames if d not in {".git", "node_modules", "__pycache__", ".venv", "venv"}]
                for f in sorted(filenames):
                    if Path(f).suffix.lower() in {".sql", ".py", ".rb", ".js", ".ts", ".mjs", ".cjs"} and f != "__init__.py":
                        files.append(os.path.join(dirpath, f))
        else:
            files.append(p)
    return files


def run(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="migration_guard", description="Find downtime and data-loss risks in database migrations.")
    ap.add_argument("paths", nargs="*", help="migration files or directories")
    ap.add_argument("--stdin", action="store_true", help="read SQL from stdin (e.g. output of sqlmigrate / alembic --sql)")
    ap.add_argument("--framework", choices=["sql", "alembic", "django", "rails", "knex"], help="force the parser")
    ap.add_argument("--dialect", choices=["postgres", "mysql"], default="postgres")
    ap.add_argument("--repo", default=None, help="project root to search for code that still uses dropped/renamed columns")
    ap.add_argument("--small-tables", default="", help="comma-separated tables known to be small (lock rules downgraded)")
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    ap.add_argument("--fail-on", choices=["block", "review", "never"], default="never",
                    help="exit 2 on BLOCK (and 1 on REVIEW with 'review'); default never fails")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)

    if not args.paths and not args.stdin:
        ap.error("give migration files/directories, or --stdin")

    small = {t.strip() for t in args.small_tables.split(",") if t.strip()}
    refs = RefIndex(args.repo) if args.repo else None
    migs, findings, skipped = [], [], []
    sources = [("<stdin>", sys.stdin.read())] if args.stdin else []
    for path in collect(args.paths):
        try:
            with open(path, encoding="utf-8", errors="ignore") as fh:
                sources.append((path, fh.read()))
        except OSError as exc:
            print(f"migration_guard: cannot read {path}: {exc}", file=sys.stderr)
    for path, text in sources:
        fw = args.framework or ("sql" if path == "<stdin>" else None)
        display = os.path.relpath(path, args.repo) if args.repo and path != "<stdin>" else path
        mig = parse_file(display, text, fw)
        if mig is None:
            skipped.append(display)
            continue
        migs.append(mig)
        findings.extend(check(mig, dialect=args.dialect, small_tables=small, refs=refs))

    render = to_json if args.format == "json" else to_markdown
    print(render(migs, findings, skipped, args.dialect))
    v = verdict(findings)
    if args.fail_on == "block" and v == BLOCK:
        return 2
    if args.fail_on == "review" and v in (BLOCK, REVIEW):
        return 2 if v == BLOCK else 1
    return 0


if __name__ == "__main__":
    sys.exit(run())
