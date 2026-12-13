#!/usr/bin/env python3
"""Lint PostgreSQL migration SQL for locking, rewrite, data-loss and design risks.

Usage:
    python3 lint_migration.py file1.sql [file2.sql ...]
    <tool that prints SQL> | python3 lint_migration.py -
Options:
    --json          machine-readable output
    --strict        exit 1 if any HIGH finding (for CI)
    --small-tables t1,t2   tables known to be small (lock findings downgraded)

Heuristic, not a parser: it can miss things and can flag safe statements.
Treat findings as questions to answer, not verdicts. Standard library only.
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, asdict

VOLATILE_DEFAULTS = re.compile(
    r"default\s+(gen_random_uuid|uuid_generate_v[14]|random|clock_timestamp|timeofday|nextval|uuidv4|uuidv7)\s*\(",
    re.I)
MONEY_NAMES = re.compile(r"\b(\w*(price|amount|cost|total|balance|fee|salary|revenue|tax|discount|budget)\w*)\s+(real|float4|float8|float|double precision)\b", re.I)
SEVERITY_ORDER = {"HIGH": 0, "MEDIUM": 1, "LOW": 2, "INFO": 3}


@dataclass
class Finding:
    file: str
    line: int
    severity: str
    rule: str
    message: str
    fix: str
    statement: str


def split_statements(sql: str):
    """Yield (start_line, statement) splitting on ';' outside quotes, comments and dollar quotes."""
    i, n = 0, len(sql)
    buf: list[str] = []
    line = 1
    start_line = None
    while i < n:
        c = sql[i]
        if c == "-" and sql.startswith("--", i):
            j = sql.find("\n", i)
            j = n if j == -1 else j
            i = j
            continue
        if c == "/" and sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            j = n if j == -1 else j + 2
            line += sql.count("\n", i, j)
            i = j
            continue
        if start_line is None and not c.isspace():
            start_line = line
        if c in ("'", '"'):
            q = c
            j = i + 1
            while j < n:
                if sql[j] == q:
                    if j + 1 < n and sql[j + 1] == q:
                        j += 2
                        continue
                    break
                j += 1
            buf.append(sql[i:j + 1])
            line += sql.count("\n", i, j + 1)
            i = j + 1
            continue
        if c == "$":
            m = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$", sql[i:])
            if m:
                tag = m.group(0)
                j = sql.find(tag, i + len(tag))
                j = n if j == -1 else j + len(tag)
                buf.append(sql[i:j])
                line += sql.count("\n", i, j)
                i = j
                continue
        if c == ";":
            stmt = "".join(buf).strip()
            if stmt:
                yield (start_line or line, stmt)
            buf, start_line = [], None
            i += 1
            continue
        if c == "\n":
            line += 1
        buf.append(c)
        i += 1
    stmt = "".join(buf).strip()
    if stmt:
        yield (start_line or line, stmt)


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def ident(s: str) -> str:
    s = s.strip().strip('"')
    return s.split(".")[-1].strip('"').lower()


def lint(sql: str, fname: str, small_tables: set[str]) -> list[Finding]:
    out: list[Finding] = []
    stmts = list(split_statements(sql))
    created: set[str] = set()
    in_tx = False
    has_lock_timeout = bool(re.search(r"\block_timeout\b", sql, re.I))
    touches_existing = False
    has_ddl = False
    fk_cols_needing_index: list[tuple[int, str, str, str]] = []
    indexed: set[tuple[str, str]] = set()

    def add(line, sev, rule, msg, fix, stmt, table=None):
        if table and (table in created or table in small_tables) and sev == "HIGH" and rule.startswith("lock"):
            sev = "INFO"
            msg += " (table is new in this migration or marked small)"
        out.append(Finding(fname, line, sev, rule, msg, fix, norm(stmt)[:160]))

    for line, stmt in stmts:
        s = norm(stmt)
        u = s.upper()

        if re.match(r"^(BEGIN|START TRANSACTION)\b", u):
            in_tx = True
            continue
        if re.match(r"^(COMMIT|END|ROLLBACK)\b", u):
            in_tx = False
            continue

        m = re.match(r'^CREATE (?:UNLOGGED |TEMP |TEMPORARY )?TABLE (?:IF NOT EXISTS )?("?[\w.]+"?)', s, re.I)
        if m:
            t = ident(m.group(1))
            created.add(t)
            has_ddl = True
            body = s
            if not re.search(r"PRIMARY KEY", u) and not re.search(r"\bPARTITION OF\b", u):
                add(line, "MEDIUM", "design-no-pk", f"Table `{t}` has no primary key.",
                    "Add `id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY` (or the project's ID convention).", stmt)
            for cm in re.finditer(r'(?:^|,|\()\s*"?(\w+)"?\s+[\w ()]+?\bREFERENCES\s+("?[\w.]+"?)', body, re.I):
                if cm.group(1).upper() in ("FOREIGN", "CONSTRAINT"):
                    continue
                fk_cols_needing_index.append((line, t, cm.group(1).lower(), stmt))
            for cm in re.finditer(r"FOREIGN KEY\s*\(([^)]+)\)", body, re.I):
                cols = [c.strip().strip('"').lower() for c in cm.group(1).split(",")]
                fk_cols_needing_index.append((line, t, cols[0], stmt))
            for cm in re.finditer(r"PRIMARY KEY\s*\(([^)]+)\)", body, re.I):
                first = cm.group(1).split(",")[0].strip().strip('"').lower()
                indexed.add((t, first))
            for cm in re.finditer(r"UNIQUE\s*\(([^)]+)\)", body, re.I):
                first = cm.group(1).split(",")[0].strip().strip('"').lower()
                indexed.add((t, first))
            if re.search(r"\bSERIAL\b|\bBIGSERIAL\b", u):
                add(line, "INFO", "design-serial", "`serial` columns: identity columns are the modern default.",
                    "Use `bigint GENERATED ALWAYS AS IDENTITY` unless matching project convention.", stmt)
            _design_checks(add, line, stmt, s)
            continue

        m = re.match(r'^CREATE (UNIQUE )?INDEX (CONCURRENTLY )?(?:IF NOT EXISTS )?(?:"?\w+"? )?ON (?:ONLY )?("?[\w.]+"?)\s*(?:USING \w+\s*)?\(([^)]*)', s, re.I)
        if m:
            t = ident(m.group(3))
            first_col = m.group(4).split(",")[0].strip().strip('"').lower()
            indexed.add((t, first_col))
            has_ddl = True
            if m.group(2):
                if in_tx:
                    add(line, "HIGH", "concurrently-in-transaction",
                        "CREATE INDEX CONCURRENTLY cannot run inside a transaction block.",
                        "Move it to its own migration with the tool's no-transaction option.", stmt)
            elif t not in created:
                touches_existing = True
                add(line, "HIGH", "lock-index-blocks-writes",
                    f"CREATE INDEX on existing table `{t}` blocks writes for the whole build.",
                    "Use CREATE INDEX CONCURRENTLY (outside a transaction).", stmt, t)
            continue

        if re.match(r"^DROP INDEX\b", u) and "CONCURRENTLY" not in u:
            has_ddl = True
            add(line, "MEDIUM", "lock-drop-index", "DROP INDEX takes an ACCESS EXCLUSIVE lock on the table.",
                "Use DROP INDEX CONCURRENTLY (outside a transaction).", stmt)
            continue
        if re.match(r"^REINDEX\b", u) and "CONCURRENTLY" not in u:
            add(line, "HIGH", "lock-reindex", "REINDEX blocks writes.", "Use REINDEX ... CONCURRENTLY (PG12+).", stmt)
            continue
        if re.match(r"^(VACUUM\s+(\(.*FULL.*\)|FULL)|CLUSTER)\b", u):
            add(line, "HIGH", "lock-rewrite", "VACUUM FULL / CLUSTER rewrite the table under ACCESS EXCLUSIVE.",
                "Use pg_repack, or schedule a maintenance window.", stmt)
            continue
        if re.match(r"^TRUNCATE\b", u):
            add(line, "HIGH", "data-loss-truncate", "TRUNCATE deletes all rows.",
                "Confirm intent; never in an app migration without a backup.", stmt)
            continue
        m = re.match(r'^DROP TABLE (?:IF EXISTS )?("?[\w.]+"?)', s, re.I)
        if m:
            add(line, "HIGH", "data-loss-drop-table", f"DROP TABLE `{ident(m.group(1))}` destroys data.",
                "Ensure no code reads/writes it (deploy first), back it up, then drop.", stmt)
            continue
        m = re.match(r'^(UPDATE|DELETE FROM)\s+("?[\w.]+"?)', s, re.I)
        if m:
            if not re.search(r"\bWHERE\b", u):
                add(line, "HIGH", "dml-no-where", f"{m.group(1).upper()} without WHERE touches every row of `{ident(m.group(2))}` in one transaction.",
                    "Backfill in batches (see migrations-playbook.md) in a separate migration.", stmt)
            elif has_ddl:
                add(line, "MEDIUM", "dml-with-ddl", "Data change mixed with schema changes in one migration.",
                    "Split: schema migration, then a batched data migration.", stmt)
            continue

        m = re.match(r'^ALTER TABLE (?:IF EXISTS )?(?:ONLY )?("?[\w.]+"?)\s+(.*)$', s, re.I | re.S)
        if m:
            t = ident(m.group(1))
            rest = m.group(2)
            ru = rest.upper()
            has_ddl = True
            if t not in created:
                touches_existing = True
            actions = _split_actions(rest)
            for a in actions:
                au = a.upper().strip()
                if au.startswith("ADD COLUMN") or (au.startswith("ADD ") and not re.match(r"ADD (CONSTRAINT|PRIMARY|UNIQUE|FOREIGN|CHECK|EXCLUDE)", au)):
                    if VOLATILE_DEFAULTS.search(a):
                        add(line, "HIGH", "lock-rewrite-volatile-default",
                            f"ADD COLUMN on `{t}` with a volatile default rewrites the whole table.",
                            "Add the column nullable without default, backfill in batches, then SET DEFAULT.", stmt, t)
                    if re.search(r"\bNOT NULL\b", au) and "DEFAULT" not in au and t not in created:
                        add(line, "HIGH", "fails-not-null-no-default",
                            f"ADD COLUMN ... NOT NULL without DEFAULT fails if `{t}` has rows.",
                            "Add nullable → backfill → add NOT NULL with the CHECK NOT VALID recipe.", stmt)
                    if "REFERENCES" in au and t not in created:
                        add(line, "MEDIUM", "lock-fk-inline",
                            "Inline REFERENCES on an existing table validates the FK while holding locks on both tables.",
                            "Add the column, then ADD CONSTRAINT ... FOREIGN KEY ... NOT VALID, then VALIDATE separately; index the column.", stmt, t)
                    cm = re.match(r'ADD (?:COLUMN )?(?:IF NOT EXISTS )?"?(\w+)"?.*\bREFERENCES\b', a, re.I)
                    if cm:
                        fk_cols_needing_index.append((line, t, cm.group(1).lower(), stmt))
                    _design_checks(add, line, stmt, a)
                elif re.search(r"\bFOREIGN KEY\b", au):
                    cm = re.search(r"FOREIGN KEY\s*\(([^)]+)\)", a, re.I)
                    if cm:
                        fk_cols_needing_index.append((line, t, cm.group(1).split(",")[0].strip().strip('"').lower(), stmt))
                    if "NOT VALID" not in au and t not in created:
                        add(line, "HIGH", "lock-fk-validate",
                            f"Adding a FOREIGN KEY on `{t}` scans the table while locking it and the referenced table.",
                            "ADD CONSTRAINT ... NOT VALID; then ALTER TABLE ... VALIDATE CONSTRAINT in a separate migration.", stmt, t)
                elif re.search(r"\bADD (CONSTRAINT \S+ )?CHECK\b", au):
                    if "NOT VALID" not in au and t not in created:
                        add(line, "MEDIUM", "lock-check-validate",
                            f"Adding a CHECK on `{t}` scans the table under ACCESS EXCLUSIVE.",
                            "ADD CONSTRAINT ... CHECK (...) NOT VALID; then VALIDATE CONSTRAINT separately.", stmt, t)
                elif re.search(r"\bADD (CONSTRAINT \S+ )?(UNIQUE|PRIMARY KEY)\b", au) and "USING INDEX" not in au:
                    if t not in created:
                        add(line, "HIGH", "lock-unique-build",
                            f"Adding UNIQUE/PRIMARY KEY on `{t}` builds an index under ACCESS EXCLUSIVE.",
                            "CREATE UNIQUE INDEX CONCURRENTLY, then ADD CONSTRAINT ... UNIQUE USING INDEX.", stmt, t)
                elif re.search(r"\bALTER (COLUMN )?\S+ (SET DATA )?TYPE\b", au):
                    if re.search(r"TYPE (TEXT|VARCHAR)\b", au) and "USING" not in au:
                        add(line, "LOW", "type-change-maybe-safe",
                            "Type change to text/varchar: no rewrite only if it is a widening of varchar/text.",
                            "Confirm the old type is varchar/text; otherwise use expand/contract.", stmt, t)
                    elif t not in created:
                        add(line, "HIGH", "lock-rewrite-type-change",
                            f"Changing a column type on `{t}` usually rewrites the table under ACCESS EXCLUSIVE and can break app code.",
                            "Expand/contract: new column, dual write, batched backfill, switch reads, drop old.", stmt, t)
                elif re.search(r"\bSET NOT NULL\b", au):
                    if t not in created:
                        add(line, "MEDIUM", "lock-set-not-null",
                            f"SET NOT NULL on `{t}` scans the table under ACCESS EXCLUSIVE (unless a validated CHECK exists).",
                            "CHECK (col IS NOT NULL) NOT VALID → VALIDATE → SET NOT NULL (PG12+) → drop the CHECK.", stmt, t)
                elif re.search(r"\bRENAME\b", au):
                    add(line, "HIGH", "breaking-rename",
                        f"RENAME on `{t}` breaks any running app version that uses the old name.",
                        "Expand/contract over several releases, or deploy code + rename together in a maintenance window.", stmt)
                elif re.search(r"\bDROP (COLUMN|CONSTRAINT)\b", au) or re.match(r"DROP \"?\w+\"?", au):
                    if "DROP CONSTRAINT" in au:
                        add(line, "LOW", "drop-constraint", "Dropping a constraint removes a data-integrity guarantee.",
                            "Confirm it's intended (or replaced).", stmt)
                    else:
                        add(line, "HIGH", "data-loss-drop-column", f"DROP COLUMN on `{t}` destroys data and breaks code still using it.",
                            "Remove all code usage (ORM ignore-list), deploy, back up, then drop.", stmt)
                elif re.search(r"\bSET (LOGGED|UNLOGGED)\b|\bSET TABLESPACE\b", au):
                    add(line, "HIGH", "lock-rewrite", "This rewrites the table under ACCESS EXCLUSIVE.",
                        "Schedule a window or use a copy-and-swap approach.", stmt, t)
            continue

        if re.match(r"^ALTER TYPE\b", u) and "ADD VALUE" in u and in_tx:
            add(line, "LOW", "enum-add-value-tx",
                "On older PostgreSQL versions the new enum value can't be used in the same transaction.",
                "Keep ADD VALUE in its own migration.", stmt)

    # FK index check
    for line, t, col, stmt in fk_cols_needing_index:
        if (t, col) not in indexed:
            out.append(Finding(fname, line, "MEDIUM", "fk-missing-index",
                               f"FK column `{t}.{col}` has no index created in this migration (PostgreSQL doesn't create one; check earlier migrations or the live DB).",
                               f"CREATE INDEX {'' if t in created else 'CONCURRENTLY '}ix_{t}_{col} ON {t} ({col});",
                               norm(stmt)[:160]))

    if touches_existing and not has_lock_timeout:
        out.append(Finding(fname, 1, "MEDIUM", "no-lock-timeout",
                           "Migration alters existing tables but sets no lock_timeout; it can queue behind a long transaction and block all traffic.",
                           "Start with: SET lock_timeout = '5s';", ""))
    return out


def _split_actions(rest: str) -> list[str]:
    parts, depth, buf = [], 0, []
    for ch in rest:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def _design_checks(add, line, stmt, text):
    for m in MONEY_NAMES.finditer(text):
        add(line, "MEDIUM", "design-float-money", f"`{m.group(1)}` looks like money but uses a floating-point type.",
            "Use numeric(14,2) or integer minor units (bigint).", stmt)
    if re.search(r"\btimestamp\b(?!\s*(?:\(\d\)\s*)?with time zone)", text, re.I) and not re.search(r"timestamptz", text, re.I):
        add(line, "LOW", "design-timestamp-no-tz", "`timestamp` without time zone.",
            "Use timestamptz unless the project deliberately stores local times.", stmt)
    if re.search(r"\bjson\b(?!b)", text, re.I):
        add(line, "LOW", "design-json", "`json` type: `jsonb` supports indexing and is usually better.",
            "Use jsonb.", stmt)


def main(argv: list[str]) -> int:
    as_json = "--json" in argv
    strict = "--strict" in argv
    small: set[str] = set()
    files = []
    it = iter(argv)
    for a in it:
        if a == "--small-tables":
            small = {x.strip().lower() for x in next(it, "").split(",") if x.strip()}
        elif a.startswith("--small-tables="):
            small = {x.strip().lower() for x in a.split("=", 1)[1].split(",") if x.strip()}
        elif a in ("--json", "--strict"):
            continue
        else:
            files.append(a)
    if not files:
        print(__doc__)
        return 2
    findings: list[Finding] = []
    for f in files:
        if f == "-":
            findings += lint(sys.stdin.read(), "<stdin>", small)
        else:
            with open(f, encoding="utf-8", errors="replace") as fh:
                findings += lint(fh.read(), f, small)
    findings.sort(key=lambda x: (SEVERITY_ORDER[x.severity], x.file, x.line))

    if as_json:
        print(json.dumps([asdict(x) for x in findings], indent=2))
    else:
        if not findings:
            print("No findings. (Heuristic check: still review lock impact and app compatibility.)")
        counts = {s: sum(1 for x in findings if x.severity == s) for s in SEVERITY_ORDER}
        for x in findings:
            print(f"[{x.severity}] {x.file}:{x.line} {x.rule}\n    {x.message}\n    fix: {x.fix}")
            if x.statement:
                print(f"    sql: {x.statement}")
        if findings:
            print("\nSummary: " + ", ".join(f"{k}={v}" for k, v in counts.items() if v))
    return 1 if strict and any(x.severity == "HIGH" for x in findings) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
