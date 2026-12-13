#!/usr/bin/env python3
"""Detect a repository's database stack and conventions.

Usage:
    python3 detect_stack.py [repo_path] [--json]

Read-only. Never prints secrets: for connection strings only the scheme and
whether the host looks local are reported. Standard library only.
"""
from __future__ import annotations

import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

SKIP_DIRS = {
    ".git", "node_modules", ".venv", "venv", "env", "__pycache__", "dist", "build",
    ".next", ".nuxt", "target", "vendor", ".idea", ".vscode", "coverage", ".turbo",
    ".cache", "bin", "obj", ".gradle", ".terraform", "site-packages",
}
MAX_FILES = 40000
MAX_READ = 400_000  # bytes per file

# (manifest token, label, kind)
JS_DEPS = {
    "prisma": ("Prisma", "orm"), "@prisma/client": ("Prisma", "orm"),
    "drizzle-orm": ("Drizzle", "orm"), "drizzle-kit": ("Drizzle", "migrations"),
    "typeorm": ("TypeORM", "orm"), "sequelize": ("Sequelize", "orm"),
    "knex": ("Knex", "query-builder"), "kysely": ("Kysely", "query-builder"),
    "@mikro-orm/core": ("MikroORM", "orm"), "mongoose": ("Mongoose", "odm"),
    "pg": ("node-postgres", "driver"), "postgres": ("postgres.js", "driver"),
    "mysql2": ("mysql2", "driver"), "better-sqlite3": ("better-sqlite3", "driver"),
    "@supabase/supabase-js": ("Supabase client", "platform"),
    "@neondatabase/serverless": ("Neon serverless", "driver"),
    "node-pg-migrate": ("node-pg-migrate", "migrations"),
}
PY_DEPS = {
    "django": ("Django ORM", "orm"), "sqlalchemy": ("SQLAlchemy", "orm"),
    "sqlmodel": ("SQLModel", "orm"), "alembic": ("Alembic", "migrations"),
    "psycopg": ("psycopg", "driver"), "psycopg2": ("psycopg2", "driver"),
    "psycopg2-binary": ("psycopg2", "driver"), "asyncpg": ("asyncpg", "driver"),
    "tortoise-orm": ("Tortoise ORM", "orm"), "peewee": ("Peewee", "orm"),
    "pymongo": ("PyMongo", "driver"), "mysqlclient": ("mysqlclient", "driver"),
    "pymysql": ("PyMySQL", "driver"), "yoyo-migrations": ("yoyo", "migrations"),
}
RB_DEPS = {"rails": ("ActiveRecord (Rails)", "orm"), "activerecord": ("ActiveRecord", "orm"),
           "pg": ("pg gem", "driver"), "mysql2": ("mysql2 gem", "driver"),
           "sequel": ("Sequel", "orm"), "strong_migrations": ("strong_migrations", "safety")}
PHP_DEPS = {"laravel/framework": ("Laravel Eloquent", "orm"), "doctrine/orm": ("Doctrine ORM", "orm"),
            "doctrine/doctrine-migrations-bundle": ("Doctrine Migrations", "migrations"),
            "doctrine/migrations": ("Doctrine Migrations", "migrations")}
GO_DEPS = {"gorm.io/gorm": ("GORM", "orm"), "github.com/golang-migrate/migrate": ("golang-migrate", "migrations"),
           "github.com/pressly/goose": ("goose", "migrations"), "github.com/jackc/pgx": ("pgx", "driver"),
           "github.com/lib/pq": ("lib/pq", "driver"), "entgo.io/ent": ("Ent", "orm"),
           "github.com/jmoiron/sqlx": ("sqlx", "query-builder"), "ariga.io/atlas": ("Atlas", "migrations"),
           "github.com/uptrace/bun": ("Bun", "orm")}
DOTNET_DEPS = {"microsoft.entityframeworkcore": ("EF Core", "orm"),
               "npgsql.entityframeworkcore.postgresql": ("Npgsql EF provider", "driver"),
               "npgsql": ("Npgsql", "driver"), "dapper": ("Dapper", "query-builder"),
               "pomelo.entityframeworkcore.mysql": ("Pomelo MySQL", "driver")}
JVM_DEPS = {"flyway": ("Flyway", "migrations"), "liquibase": ("Liquibase", "migrations"),
            "hibernate": ("Hibernate/JPA", "orm"), "spring-boot-starter-data-jpa": ("Spring Data JPA", "orm"),
            "jooq": ("jOOQ", "query-builder"), "org.postgresql": ("PostgreSQL JDBC", "driver"),
            "exposed": ("Exposed", "orm")}

ENGINE_FROM_DEP = {
    "node-postgres": "PostgreSQL", "postgres.js": "PostgreSQL", "psycopg": "PostgreSQL",
    "psycopg2": "PostgreSQL", "asyncpg": "PostgreSQL", "pg gem": "PostgreSQL", "pgx": "PostgreSQL",
    "lib/pq": "PostgreSQL", "Npgsql": "PostgreSQL", "Npgsql EF provider": "PostgreSQL",
    "PostgreSQL JDBC": "PostgreSQL", "Neon serverless": "PostgreSQL", "Supabase client": "PostgreSQL",
    "mysql2": "MySQL", "mysql2 gem": "MySQL", "mysqlclient": "MySQL", "PyMySQL": "MySQL",
    "Pomelo MySQL": "MySQL", "better-sqlite3": "SQLite", "Mongoose": "MongoDB", "PyMongo": "MongoDB",
}

MIGRATION_DIR_HINTS = [
    ("prisma/migrations", "Prisma"),
    ("db/migrate", "Rails"),
    ("database/migrations", "Laravel"),
    ("alembic/versions", "Alembic"),
    ("migrations/versions", "Alembic"),
    ("supabase/migrations", "Supabase"),
    ("src/main/resources/db/migration", "Flyway"),
    ("db/migration", "Flyway"),
    ("db/migrations", "SQL migrations"),
    ("drizzle", "Drizzle"),
    ("migrations", "migrations"),
    ("Migrations", "EF Core"),
]

COMMANDS = {
    "Prisma": {"create": "npx prisma migrate dev --create-only --name <name>",
               "sql": "read prisma/migrations/<ts>_<name>/migration.sql",
               "status": "npx prisma migrate status"},
    "Drizzle": {"create": "npx drizzle-kit generate --name <name>",
                "sql": "read the generated .sql in the drizzle `out` folder",
                "status": "npx drizzle-kit check"},
    "TypeORM": {"create": "npx typeorm migration:generate -d <datasource> <path>/<Name>",
                "sql": "queryRunner.query(...) strings in the generated file",
                "status": "npx typeorm migration:show -d <datasource>"},
    "Sequelize": {"create": "npx sequelize-cli migration:generate --name <name>",
                  "sql": "log queries while migrating a local DB", "status": "npx sequelize-cli db:migrate:status"},
    "Knex": {"create": "npx knex migrate:make <name>", "sql": ".toString() on builders / knex.raw strings",
             "status": "npx knex migrate:status"},
    "Django ORM": {"create": "python manage.py makemigrations <app> --name <name>",
                   "sql": "python manage.py sqlmigrate <app> <NNNN>",
                   "status": "python manage.py makemigrations --check --dry-run"},
    "Alembic": {"create": "alembic revision --autogenerate -m \"<name>\"",
                "sql": "alembic upgrade <prev>:<rev> --sql", "status": "alembic check"},
    "ActiveRecord (Rails)": {"create": "bin/rails g migration <Name>",
                             "sql": "migrate a local DB and diff db/structure.sql / read log",
                             "status": "bin/rails db:migrate:status"},
    "Laravel Eloquent": {"create": "php artisan make:migration <name>", "sql": "php artisan migrate --pretend",
                         "status": "php artisan migrate:status"},
    "Doctrine Migrations": {"create": "bin/console doctrine:migrations:diff",
                            "sql": "bin/console doctrine:migrations:migrate --dry-run --write-sql",
                            "status": "bin/console doctrine:migrations:status"},
    "EF Core": {"create": "dotnet ef migrations add <Name>",
                "sql": "dotnet ef migrations script <From> <To> --idempotent -o migration.sql",
                "status": "dotnet ef migrations list"},
    "golang-migrate": {"create": "migrate create -ext sql -dir <dir> -seq <name>", "sql": "the .up.sql file",
                       "status": "migrate -path <dir> -database $DATABASE_URL version"},
    "goose": {"create": "goose -dir <dir> create <name> sql", "sql": "the .sql file", "status": "goose status"},
    "Flyway": {"create": "add V<next>__<desc>.sql", "sql": "the V*.sql file", "status": "flyway info"},
    "Liquibase": {"create": "add a changeset", "sql": "liquibase update-sql", "status": "liquibase status"},
    "Supabase": {"create": "supabase migration new <name>  (or supabase db diff -f <name>)",
                 "sql": "the file in supabase/migrations", "status": "supabase migration list"},
}

SCHEMA_SYNC_PATTERNS = [
    (re.compile(r"synchronize\s*:\s*true"), "TypeORM synchronize: true"),
    (re.compile(r"\bdb\s+push\b|prisma\s+db\s+push"), "prisma db push"),
    (re.compile(r"drizzle-kit\s+push"), "drizzle-kit push"),
    (re.compile(r"\.AutoMigrate\("), "GORM AutoMigrate"),
    (re.compile(r"ddl-auto\s*[=:]\s*(update|create|create-drop)"), "Hibernate ddl-auto update/create"),
    (re.compile(r"sync\(\s*\{\s*(alter|force)\s*:\s*true"), "Sequelize sync alter/force"),
]

URL_RE = re.compile(r"""(?P<key>[A-Z0-9_]*(DATABASE|DB|POSTGRES|PG|MYSQL)[A-Z0-9_]*(URL|URI|DSN))\s*[=:]\s*["']?(?P<scheme>[a-z0-9+]+)://(?:[^@\s"'/]*@)?(?P<host>[^:/\s"'?]+)""", re.I)
LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "db", "postgres", "postgresql", "database", "mysql", "pg"}


def walk(root: Path):
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and (not d.startswith(".") or d == ".github")]
        for f in filenames:
            count += 1
            if count > MAX_FILES:
                return
            yield Path(dirpath) / f


def read(p: Path) -> str:
    try:
        with open(p, "rb") as fh:
            return fh.read(MAX_READ).decode("utf-8", "replace")
    except OSError:
        return ""


def rel(p: Path, root: Path) -> str:
    try:
        return str(p.relative_to(root))
    except ValueError:
        return str(p)


def main(argv: list[str]) -> int:
    as_json = "--json" in argv
    args = [a for a in argv if not a.startswith("--")]
    root = Path(args[0] if args else ".").resolve()
    if not root.is_dir():
        print(f"Not a directory: {root}", file=sys.stderr)
        return 2

    found: dict[str, set] = {"orm": set(), "migrations": set(), "driver": set(), "query-builder": set(),
                             "odm": set(), "platform": set(), "safety": set()}
    evidence: list[str] = []
    engines: Counter = Counter()
    engine_versions: set[str] = set()
    schema_files: list[str] = []
    sql_files: list[Path] = []
    migration_files: dict[str, list[str]] = {}
    schema_sync: set[str] = set()
    conn: list[dict] = []
    prisma_texts: list[str] = []

    def add(dep_map, text, source, lower=True):
        t = text.lower() if lower else text
        for token, (label, kind) in dep_map.items():
            pat = r'["\'\s/=:@<>]' + re.escape(token.lower()) + r'["\'\s/=:@<>,~^\]\[]'
            if re.search(pat, " " + t + " "):
                found[kind].add(label)
                evidence.append(f"{label} <- {source}")
                if label in ENGINE_FROM_DEP:
                    engines[ENGINE_FROM_DEP[label]] += 1

    for p in walk(root):
        name = p.name
        r = rel(p, root)
        low = name.lower()
        if name == "package.json":
            add(JS_DEPS, read(p), r)
        elif name in {"requirements.txt", "pyproject.toml", "Pipfile", "setup.py", "setup.cfg", "poetry.lock"} or low.startswith("requirements") and low.endswith(".txt"):
            add(PY_DEPS, read(p), r)
        elif name in {"Gemfile"}:
            add(RB_DEPS, read(p), r)
        elif name == "composer.json":
            add(PHP_DEPS, read(p), r)
        elif name == "go.mod":
            add(GO_DEPS, read(p), r, lower=False)
        elif low.endswith((".csproj", ".fsproj")):
            add(DOTNET_DEPS, read(p), r)
        elif name in {"pom.xml", "build.gradle", "build.gradle.kts"}:
            add(JVM_DEPS, read(p), r)
        elif name == "schema.prisma" or (low.endswith(".prisma") and "migrations" not in r):
            schema_files.append(r)
            found["orm"].add("Prisma")
            txt = read(p)
            prisma_texts.append(txt)
            m = re.search(r'provider\s*=\s*"(postgresql|mysql|sqlite|sqlserver|mongodb|cockroachdb)"', txt)
            if m:
                engines[{"postgresql": "PostgreSQL", "mysql": "MySQL", "sqlite": "SQLite", "sqlserver": "SQL Server",
                         "mongodb": "MongoDB", "cockroachdb": "CockroachDB"}[m.group(1)]] += 3
        elif low.startswith("drizzle.config"):
            schema_files.append(r)
            found["orm"].add("Drizzle")
            txt = read(p)
            m = re.search(r'dialect\s*:\s*["\'](\w+)', txt)
            if m:
                engines[{"postgresql": "PostgreSQL", "mysql": "MySQL", "sqlite": "SQLite"}.get(m.group(1), m.group(1))] += 3
        elif name == "alembic.ini":
            found["migrations"].add("Alembic")
            schema_files.append(r)
        elif name == "manage.py":
            found["orm"].add("Django ORM")
        elif name == "models.py":
            schema_files.append(r)
        elif name in {"schema.rb", "structure.sql"} and "db" in p.parts:
            schema_files.append(r)
        elif name in {"sqlc.yaml", "sqlc.yml", "sqlc.json"}:
            found["query-builder"].add("sqlc")
            schema_files.append(r)
        elif low in {"flyway.conf", "flyway.toml"}:
            found["migrations"].add("Flyway")
        elif low.startswith("docker-compose") or low.startswith("compose.") or low == "dockerfile":
            txt = read(p)
            for m in re.finditer(r"image:\s*['\"]?([\w./-]*(postgres|postgis|timescaledb|mysql|mariadb|mongo|supabase/postgres)[\w./-]*)(?::([\w.-]+))?", txt, re.I):
                img, tag = m.group(1), m.group(3) or "latest"
                engine = "PostgreSQL" if re.search(r"postg|timescale", img, re.I) else ("MySQL" if "mysql" in img.lower() else ("MariaDB" if "maria" in img.lower() else "MongoDB"))
                engines[engine] += 3
                engine_versions.add(f"{engine} image {img}:{tag} ({r})")
                if tag == "latest":
                    evidence.append(f"WARNING image tag 'latest' for {img} in {r}: pin the major version")
        if low.startswith(".env") or low in {"config.yml", "database.yml", "appsettings.json", "application.properties", "application.yml", "settings.py", "config.toml"}:
            txt = read(p)
            for m in re.finditer(r"DB_CONNECTION\s*=\s*['\"]?(pgsql|mysql|mariadb|sqlite)|django\.db\.backends\.(postgresql|postgis|mysql|sqlite3)", txt):
                v = (m.group(1) or m.group(2)).lower()
                engines[{"pgsql": "PostgreSQL", "postgresql": "PostgreSQL", "postgis": "PostgreSQL", "mysql": "MySQL",
                         "mariadb": "MariaDB", "sqlite": "SQLite", "sqlite3": "SQLite"}[v]] += 2
            for m in URL_RE.finditer(txt):
                host = m.group("host").lower()
                conn.append({"file": r, "key": m.group("key"), "scheme": m.group("scheme").lower(),
                             "host_looks_local": host in LOCAL_HOSTS or host.endswith(".local") or host.startswith("$")})
                sch = m.group("scheme").lower()
                if sch.startswith("postgres"):
                    engines["PostgreSQL"] += 1
                elif sch.startswith("mysql"):
                    engines["MySQL"] += 1
        if low.endswith((".ts", ".js", ".mjs", ".py", ".go", ".java", ".kt", ".properties", ".yml", ".yaml", ".json")) and p.stat().st_size < MAX_READ:
            txt = read(p)
            for pat, label in SCHEMA_SYNC_PATTERNS:
                if pat.search(txt):
                    schema_sync.add(f"{label} ({r})")
        if low.endswith(".sql"):
            sql_files.append(p)
        # migration folders
        parts = r.replace("\\", "/")
        for hint, tool in MIGRATION_DIR_HINTS:
            if f"/{hint}/" in f"/{parts}" and low.endswith((".sql", ".py", ".rb", ".php", ".ts", ".js", ".cs", ".go", ".xml", ".yaml", ".yml")):
                idx = f"/{parts}".find(f"/{hint}/")
                base = parts[: idx + len(hint)]
                if low.endswith(".py") and name == "__init__.py":
                    break
                if low.endswith((".cs",)) and low.endswith(".designer.cs"):
                    break
                migration_files.setdefault(base, []).append(parts)
                break

    # Infer tools from migration dirs and file contents
    for base, files in migration_files.items():
        if base.endswith("prisma/migrations"):
            found["migrations"].add("Prisma")
        elif base.endswith("db/migrate"):
            found["migrations"].add("ActiveRecord (Rails)")
        elif base.endswith("database/migrations"):
            found["migrations"].add("Laravel Eloquent")
        elif base.endswith("versions"):
            found["migrations"].add("Alembic")
        elif base.endswith("supabase/migrations"):
            found["migrations"].add("Supabase")
            engines["PostgreSQL"] += 2
        elif any(re.search(r"/V\d+(_\d+)*__", f) for f in files):
            found["migrations"].add("Flyway")
        elif any(f.endswith(".up.sql") for f in files):
            found["migrations"].add("golang-migrate")
        elif any(f.endswith(".py") for f in files) and "Django ORM" in found["orm"]:
            found["migrations"].add("Django ORM")
        elif any(f.endswith(".cs") for f in files):
            found["migrations"].add("EF Core")

    for o in list(found["orm"]):
        if o in {"Prisma", "Drizzle", "TypeORM", "Sequelize", "Django ORM", "ActiveRecord (Rails)", "Laravel Eloquent", "EF Core"}:
            found["migrations"].add(o)
    if "Knex" in found["query-builder"]:
        found["migrations"].add("Knex")
    if "Alembic" in found["migrations"] and "SQLAlchemy" not in found["orm"]:
        found["orm"].add("SQLAlchemy")

    # Conventions from SQL migrations and prisma
    conv = Counter()
    table_names: list[str] = []
    for p in sql_files[:800]:
        t = read(p).lower()
        conv["timestamptz"] += len(re.findall(r"timestamptz|timestamp(\(\d\))? with time zone", t))
        conv["timestamp_no_tz"] += len(re.findall(r"\btimestamp\b(?!\s*(?:\(\d\)\s*)?with time zone)", t))
        conv["uuid_pk"] += len(re.findall(r"\buuid\b[^,\n]*primary key", t))
        conv["identity_pk"] += len(re.findall(r"generated (always|by default) as identity", t))
        conv["serial_pk"] += len(re.findall(r"\b(big)?serial\b", t))
        conv["create_index_concurrently"] += len(re.findall(r"create (unique )?index concurrently", t))
        conv["create_index_plain"] += len(re.findall(r"create (unique )?index (?!concurrently)", t))
        conv["lock_timeout"] += t.count("lock_timeout")
        table_names += re.findall(r'create table (?:if not exists )?(?:"?\w+"?\.)?"?(\w+)"?', t)
    for txt in prisma_texts:
        conv["prisma_uuid_id"] += len(re.findall(r"@id[^\n]*@default\((uuid|cuid|nanoid|ulid)", txt))
        conv["prisma_int_id"] += len(re.findall(r"@id[^\n]*@default\(autoincrement\(\)\)", txt))
        conv["prisma_@@map"] += txt.count("@@map")
        conv["prisma_timestamptz"] += txt.count("@db.Timestamptz")
        conv["prisma_models"] += len(re.findall(r"^model\s+\w+", txt, re.M))
    if table_names:
        plural = sum(1 for n in table_names if n.endswith("s"))
        conv["tables_seen"] = len(table_names)
        conv["tables_plural"] = plural
        conv["tables_snake_case"] = sum(1 for n in table_names if n == n.lower())

    engine = engines.most_common(1)[0][0] if engines else "unknown"
    tools = sorted(found["migrations"])
    latest = {}
    for base, files in migration_files.items():
        files_sorted = sorted(set(files))
        latest[base] = {"count": len(files_sorted), "latest": files_sorted[-5:]}

    result = {
        "repo": str(root),
        "engine_guess": engine,
        "engine_signals": dict(engines),
        "engine_versions": sorted(engine_versions),
        "orm": sorted(found["orm"] | found["odm"]),
        "migration_tools": tools,
        "query_builders": sorted(found["query-builder"]),
        "drivers": sorted(found["driver"]),
        "platform": sorted(found["platform"]),
        "safety_tools": sorted(found["safety"]),
        "schema_source_files": sorted(set(schema_files))[:30],
        "migration_dirs": latest,
        "connection_strings": conn[:20],
        "schema_sync_risks": sorted(schema_sync),
        "conventions": dict(conv),
        "commands": {t: COMMANDS[t] for t in tools if t in COMMANDS},
        "warnings": [e for e in evidence if e.startswith("WARNING")],
    }

    if as_json:
        print(json.dumps(result, indent=2))
        return 0

    out = []
    out.append(f"# Database stack report: {root}")
    out.append(f"\n**Engine (best guess):** {engine}  signals={dict(engines) or 'none'}")
    for v in result["engine_versions"]:
        out.append(f"- {v}")
    out.append(f"**ORM/ODM:** {', '.join(result['orm']) or 'none detected'}")
    out.append(f"**Migration tools:** {', '.join(tools) or 'none detected'}")
    if result["query_builders"]:
        out.append(f"**Query builders:** {', '.join(result['query_builders'])}")
    if result["drivers"]:
        out.append(f"**Drivers:** {', '.join(result['drivers'])}")
    if result["platform"]:
        out.append(f"**Platform:** {', '.join(result['platform'])}")
    if result["safety_tools"]:
        out.append(f"**Safety tools:** {', '.join(result['safety_tools'])}")
    out.append("\n## Schema source of truth (read these first)")
    out += [f"- {s}" for s in result["schema_source_files"]] or ["- none found (schema may live only in migrations)"]
    out.append("\n## Migration folders (copy the style of the latest files)")
    if latest:
        for base, info in latest.items():
            out.append(f"- `{base}`: {info['count']} files; latest:")
            out += [f"    - {f}" for f in info["latest"]]
    else:
        out.append("- none found")
    out.append("\n## Conventions observed")
    out += [f"- {k}: {v}" for k, v in sorted(conv.items()) if v] or ["- not enough SQL/schema to infer"]
    if result["commands"]:
        out.append("\n## Commands for this stack")
        for t, c in result["commands"].items():
            out.append(f"- **{t}**: create `{c['create']}` | SQL to lint: {c['sql']} | status `{c['status']}`")
    out.append("\n## Connection strings (scheme/host type only, no secrets)")
    out += [f"- {c['file']}: {c['key']} scheme={c['scheme']} host_looks_local={c['host_looks_local']}" for c in conn[:20]] or ["- none found"]
    if any(not c["host_looks_local"] for c in conn):
        out.append("  -> At least one non-local database URL: treat it as PRODUCTION. Do not run writes against it.")
    out.append("\n## Risks")
    risks = result["schema_sync_risks"] + result["warnings"]
    out += [f"- schema-sync / risky config: {r}" if not r.startswith("WARNING") else f"- {r}" for r in risks] or ["- none detected"]
    if conv.get("create_index_plain") and not conv.get("create_index_concurrently"):
        out.append("- Existing migrations build indexes without CONCURRENTLY (fine for new tables; risky on large live ones).")
    print("\n".join(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
