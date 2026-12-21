"""Database migrations: what has run, what still has to, and whether this program
can use the database at all (docs/DATABASE.md).

Migrations are the numbered files in ``migrations/``. ``schema_migrations`` records
each one that has run, with the file's checksum. Three operations:

- ``apply`` runs the missing ones in order, each in its own transaction, so one
  that fails leaves the earlier ones done and itself undone. It refuses a database
  whose record has gaps, or a file that changed after it ran.
- ``baseline`` repairs the record of a database that was migrated by hand. It builds
  the structure the files describe in a scratch schema, compares it with the real
  one, undoes the scratch schema, and only then records the migrations as present.
- ``check`` is what every job and command runs first: one read, which raises
  ``SchemaError`` when the database is too old or too new for this program.

How new is too new is up to each migration. Its ``-- works-with: NNN`` line says
which program still runs after it: one whose own newest migration is NNN or later.
So the previous release keeps working on a database the next one has updated, and
undoing an update is safe.
"""

import hashlib
from pathlib import Path
import re
from typing import NamedTuple, Optional

import psycopg2

FOLDER = Path(__file__).resolve().parent / "migrations"
# The oldest database this program runs on. Raise it with code that needs a newer one.
NEEDS = 1
FILE_NAME = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")
WORKS_WITH = re.compile(r"^-- works-with: (\d{3})$", re.MULTILINE)
SCRATCH = "trainer_migrate_expected"
LOCK = "SELECT pg_advisory_xact_lock(hashtext('trainer:migrate'))"


class SchemaError(RuntimeError):
    """The database and this program don't fit; the message says what to do."""


class Migration(NamedTuple):
    number: int
    name: str
    sql: str
    checksum: str
    works_with: Optional[int]


def load(folder=FOLDER):
    """The migration files in order. Raises unless they are numbered 001, 002, ..."""
    found = []
    for path in sorted(Path(folder).glob("*.sql")):
        match = FILE_NAME.match(path.name)
        if not match:
            raise SchemaError(f"{path.name} isn't named like 010_what_it_does.sql")
        sql = path.read_text(encoding="utf-8")
        works_with = WORKS_WITH.search(sql)
        found.append(
            Migration(
                int(match[1]),
                path.name,
                sql,
                hashlib.sha256(sql.encode()).hexdigest(),
                int(works_with[1]) if works_with else None,
            )
        )
    if [m.number for m in found] != list(range(1, len(found) + 1)):
        raise SchemaError(
            "migration numbers repeat or skip one: " + ", ".join(m.name for m in found)
        )
    return found


# --- what the database says has run ----------------------------------------------


def records(c):
    """{number: row} from schema_migrations; {} when there is no such table."""
    c.execute("SELECT to_regclass('schema_migrations') IS NOT NULL AS present")
    if not c.fetchone()["present"]:
        return {}
    # Every column, since an older record may lack checksum or works_with.
    c.execute("SELECT * FROM schema_migrations ORDER BY migration_name")
    found = {}
    for row in c.fetchall():
        name = row["migration_name"]
        if not FILE_NAME.match(name) or int(name[:3]) in found:
            raise SchemaError(f"schema_migrations has an unexpected entry: {name}")
        found[int(name[:3])] = dict(row)
    return found


def compatibility(done, files, needs=NEEDS):
    """Why this program can't use a database with these records, or None if it can."""
    missing = [m.name for m in files if m.number <= needs and m.number not in done]
    if missing:
        return (
            f"this database is missing {', '.join(missing)}: run `trainer migrate` "
            "(docs/DATABASE.md)"
        )
    renamed = _renamed(done, files)
    if renamed:
        return renamed
    latest = files[-1].number
    for number, row in sorted(done.items()):
        works_with = row.get("works_with")
        if number > latest and (works_with is None or works_with > latest):
            return (
                f"this database is newer than this program: {row['migration_name']} "
                "needs a later version of the trainer"
            )
    return None


def _renamed(done, files):
    for m in files:
        if m.number in done and done[m.number]["migration_name"] != m.name:
            return (
                f"this database ran {done[m.number]['migration_name']}, but this "
                f"program's number {m.number:03d} is {m.name}"
            )
    return None


def check(db):
    """Raise SchemaError unless this program can use the database. Read-only."""
    with db.get_cursor() as c:
        problem = compatibility(records(c), load())
    if problem:
        raise SchemaError(problem)


def open_database(url):
    """A checked Database for a command; exits with the reason when it doesn't fit."""
    from trainer.db import Database

    db = Database(url)
    try:
        check(db)
    except (SchemaError, psycopg2.Error) as exc:
        db.close()
        # A driver message can name the host; its type is enough.
        driver = isinstance(exc, psycopg2.Error)
        reason = f"can't read the database ({type(exc).__name__})" if driver else exc
        raise SystemExit(f"trainer: {reason}") from None
    return db


# --- applying ----------------------------------------------------------------------


def blocked(c, done, files):
    """Why `apply` must not touch this database yet, or None."""
    unrecorded = [
        m.name for m in files if done and m.number < max(done) and m.number not in done
    ]
    if not done and _has_tables(c):
        unrecorded = ["any migration, though it already has tables"]
    unchecked = [
        m.name for m in files if m.number in done and not done[m.number].get("checksum")
    ]
    if unrecorded or unchecked:
        what = (
            f"has no record of {', '.join(unrecorded)}"
            if unrecorded
            else "was migrated before checksums were kept"
        )
        return f"this database {what}: run `trainer migrate --baseline NNN` first"
    renamed = _renamed(done, files)
    if renamed:
        return renamed
    changed = [
        m.name
        for m in files
        if m.number in done and done[m.number]["checksum"] != m.checksum
    ]
    if changed:
        return (
            f"{', '.join(changed)} changed after it ran on this database; restore the "
            "file and put the change in a new migration"
        )
    if done and max(done) > files[-1].number:
        return "this database is newer than this program: nothing to apply"
    return None


def _has_tables(c):
    c.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_tables WHERE schemaname=current_schema() "
        "AND tablename <> 'schema_migrations') AS present"
    )
    return c.fetchone()["present"]


def _begin(c):
    """One migration at a time, and never queue behind a busy table for long:
    a waiting ALTER would hold up every job behind it."""
    c.execute("SET LOCAL lock_timeout = '10s'")
    c.execute(LOCK)


def _prepare_table(c):
    c.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
        migration_name TEXT PRIMARY KEY,
        applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""")
    c.execute("""ALTER TABLE schema_migrations
        ADD COLUMN IF NOT EXISTS checksum TEXT,
        ADD COLUMN IF NOT EXISTS works_with INTEGER,
        ADD COLUMN IF NOT EXISTS verified_at TIMESTAMPTZ""")


def status(db, folder=FOLDER):
    """What has run, what is pending, and what stands in the way. Read-only."""
    files = load(folder)
    with db.get_cursor() as c:
        done = records(c)
        return {
            "database_level": max(done, default=0),
            "program_level": files[-1].number,
            "empty": not done and not _has_tables(c),
            "pending": [m.name for m in files if m.number not in done],
            "blocked": blocked(c, done, files),
        }


def apply(db, folder=FOLDER):
    """Run every missing migration, each in its own transaction. Returns their names."""
    files = load(folder)
    applied = []
    for migration in files:
        with db.get_cursor() as c:
            _begin(c)
            # Read again under the lock: another run may have just applied it.
            done = records(c)
            problem = blocked(c, done, files)
            if problem:
                raise SchemaError(problem)
            if migration.number in done:
                continue
            _prepare_table(c)
            c.execute(migration.sql)
            c.execute(
                "INSERT INTO schema_migrations (migration_name, checksum, works_with) "
                "VALUES (%s, %s, %s)",
                (migration.name, migration.checksum, migration.works_with),
            )
        applied.append(migration.name)
    return applied


# --- baseline ----------------------------------------------------------------------

_STRUCTURE = {
    "column": """SELECT t.relname || '.' || a.attname || ' '
            || format_type(a.atttypid, a.atttypmod)
            || CASE WHEN a.attnotnull THEN ' NOT NULL' ELSE '' END
            || COALESCE(CASE WHEN a.attgenerated = '' THEN ' DEFAULT ' ELSE ' AS ' END
                        || pg_get_expr(d.adbin, d.adrelid), '') AS item
        FROM pg_class t JOIN pg_attribute a ON a.attrelid = t.oid
        LEFT JOIN pg_attrdef d ON d.adrelid = t.oid AND d.adnum = a.attnum
        WHERE t.relnamespace = current_schema()::regnamespace AND t.relkind IN ('r','p')
        AND a.attnum > 0 AND NOT a.attisdropped""",
    "constraint": """SELECT t.relname || ': ' || pg_get_constraintdef(k.oid) AS item
        FROM pg_constraint k JOIN pg_class t ON t.oid = k.conrelid
        WHERE t.relnamespace = current_schema()::regnamespace
        AND k.contype IN ('p','u','f','c')""",
    "index": """SELECT replace(pg_get_indexdef(i.indexrelid),
            ' ON ' || quote_ident(current_schema()) || '.', ' ON ') AS item
        FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid
        WHERE t.relnamespace = current_schema()::regnamespace""",
}


def _structure(c):
    """Every column, constraint and index of the current schema, as text."""
    found = set()
    for kind, sql in _STRUCTURE.items():
        c.execute(sql)
        found |= {f"{kind} {row['item']}" for row in c.fetchall()}
    return found


def missing_structure(c, files):
    """What these migrations create that the current schema doesn't have.

    Runs them in a scratch schema and undoes it, so nothing in the real tables is
    read or changed. Extra tables and columns in the database don't matter.
    """
    c.execute("SAVEPOINT expected")
    c.execute(f"CREATE SCHEMA {SCRATCH}")
    c.execute(f"SET LOCAL search_path TO {SCRATCH}")
    for migration in files:
        c.execute(migration.sql)
    expected = _structure(c)
    c.execute("ROLLBACK TO SAVEPOINT expected")  # also puts search_path back
    return sorted(expected - _structure(c))


def baseline(db, through, write=False, folder=FOLDER):
    """Record migrations 1 to `through` as present, after proving that they are.

    Returns the names it recorded (or would record, without `write`).
    """
    files = load(folder)
    wanted = [m for m in files if m.number <= through]
    if not 1 <= through <= files[-1].number:
        raise SchemaError(f"there is no migration {through:03d}")
    with db.get_cursor() as c:
        _begin(c)
        done = records(c)
        problem = _renamed(done, files)
        if problem:
            raise SchemaError(problem)
        later = [row["migration_name"] for n, row in done.items() if n > through]
        if later:
            raise SchemaError(f"this database already ran {', '.join(later)}")
        changed = [
            m.name
            for m in wanted
            if (done.get(m.number) or {}).get("checksum") not in (None, m.checksum)
        ]
        if changed:
            raise SchemaError(f"{', '.join(changed)} changed after it ran")
        missing = missing_structure(c, wanted)
        if missing:
            raise SchemaError(
                f"this database doesn't match migrations 001 to {through:03d}. "
                "Missing or different: " + "; ".join(missing)
            )
        new = [m for m in wanted if m.number not in done]
        if write:
            _prepare_table(c)
            for m in wanted:
                c.execute(
                    """INSERT INTO schema_migrations
                        (migration_name, checksum, works_with, verified_at)
                    VALUES (%s, %s, %s, NOW())
                    ON CONFLICT (migration_name) DO UPDATE SET
                        checksum=EXCLUDED.checksum, works_with=EXCLUDED.works_with,
                        verified_at=EXCLUDED.verified_at""",
                    (m.name, m.checksum, m.works_with),
                )
    return [m.name for m in new]


def rebaseline_squash(db, write=False, folder=FOLDER):
    """Replace a multi-file migration history with a single squashed baseline.

    Proves in a scratch schema that the live database already contains every
    column, constraint and index created by migration 001 before replacing
    ``schema_migrations`` with that single verified row.
    """
    files = load(folder)
    if len(files) != 1:
        raise SchemaError(
            "rebaseline-squash expects a single squashed 001_*.sql migration file"
        )
    target = files[0]
    with db.get_cursor() as c:
        _begin(c)
        done = records(c)
        previous = sorted(row["migration_name"] for row in done.values())
        missing = missing_structure(c, [target])
        if missing:
            raise SchemaError(
                f"this database doesn't match {target.name}. "
                "Missing or different: " + "; ".join(missing)
            )
        if write:
            _prepare_table(c)
            c.execute("DELETE FROM schema_migrations")
            c.execute(
                """INSERT INTO schema_migrations
                    (migration_name, checksum, works_with, verified_at)
                VALUES (%s, %s, %s, NOW())""",
                (target.name, target.checksum, target.works_with),
            )
    return {"previous": previous, "baseline": target.name}
