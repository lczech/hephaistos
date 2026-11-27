"""Brings a database of hephaistos to the schema of this working tree, keeping its data.

A schema change bumps `SCHEMA_VERSION` without migration code in hephaistos; this script carries
the data of a database over instead. Run it with the code of the new schema:

    uv run scripts/migrate_db.py [--dry-run] [<database>]

With no database, it migrates that of this Machine, which HEPHAISTOS_HOME or the XDG directories
give, as the CLI finds it. `--dry-run` says what it would do and changes nothing.

Try it on a copy first, made as one consistent snapshot:

    sqlite3 <database> "VACUUM INTO '/tmp/copy.db'" && uv run scripts/migrate_db.py /tmp/copy.db

Never run it on a database that a Daemon uses: it refuses while the Daemon of this Machine runs,
and while any other process has the database open, e.g. the GUI through the Daemon, or a command.

It first backs the database up next to it (`<name>.schema-<version>.<time>`). Then, in one
transaction, tables whose columns or statement (constraints, collations) differ from the schema
are rebuilt as https://www.sqlite.org/lang_altertable.html says (section 7): a new table, the
rows copied by column name, the old one dropped and the new one renamed; new columns take their
default or NULL. Missing tables and indexes are created, and the schema version and hash set.
Then it checks the result: integrity, foreign keys, the rows of each table, and the schema, its
version and hash against those of the working tree.
"""

import argparse
import sqlite3
import sys
import time
from pathlib import Path
from typing import NoReturn

from hephaistos.core.db.sessions import SCHEMA, SCHEMA_HASH, SCHEMA_VERSION
from hephaistos.core.utils.paths import Paths
from hephaistos.daemon import status

LOCK_TIMEOUT = 1.0  # seconds to wait for the database

type Columns = list[tuple[object, ...]]


def fail(message: str) -> NoReturn:
    """Ends with an error that says what happened and what to do."""
    print(f"error: {message}", file=sys.stderr)
    sys.exit(1)


def columns(conn: sqlite3.Connection, table: str) -> Columns:
    """The columns of a table: name, type, not null, default, primary key."""
    return [tuple(row)[1:] for row in conn.execute(f'PRAGMA table_info("{table}")')]


def objects(conn: sqlite3.Connection, kind: str) -> dict[str, str]:
    """The tables or indexes we created (not those of SQLite), with their SQL, by name."""
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_schema WHERE type = ? AND sql IS NOT NULL"
        " AND name NOT LIKE 'sqlite_%' ORDER BY rowid",
        (kind,),
    )
    return dict(rows.fetchall())


def same_table(stored: str, wanted: str, table: str) -> bool:
    """Whether the stored statement of a table is that of the schema.

    Its constraints and collations count too, which its columns do not show. A table renamed by
    ALTER TABLE keeps its name quoted.
    """
    return stored.replace(f'CREATE TABLE "{table}"', f"CREATE TABLE {table}", 1) == wanted


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    """The number of rows of each table."""
    return {
        table: conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]  # noqa: S608 - names of the database
        for table in objects(conn, "table")
    }


def differences(conn: sqlite3.Connection, reference: sqlite3.Connection) -> list[str]:
    """The tables and indexes that differ from those of the reference, or are missing."""
    found: list[str] = []
    stored = objects(conn, "table")
    for table, sql in objects(reference, "table").items():
        if (
            table not in stored
            or columns(conn, table) != columns(reference, table)
            or not same_table(stored[table], sql, table)
        ):
            found.append(table)
    indexes = objects(conn, "index")
    found += [name for name, sql in objects(reference, "index").items() if indexes.get(name) != sql]
    return found


def carry_over(conn: sqlite3.Connection, reference: sqlite3.Connection) -> list[str]:
    """Brings the database to the schema of the reference, in the open transaction.

    Returns what it did, one line each.
    """
    done: list[str] = []
    present = objects(conn, "table")
    wanted = objects(reference, "table")
    for table, sql in wanted.items():
        if table not in present:
            conn.execute(sql)
            done.append(f"created {table}")
            continue
        old, new = columns(conn, table), columns(reference, table)
        if old == new and same_table(present[table], sql, table):
            continue
        old_names = {column[0] for column in old}
        kept = [column[0] for column in new if column[0] in old_names]
        names = ", ".join(f'"{name}"' for name in kept)
        prefix = f"CREATE TABLE {table} "
        if not sql.startswith(prefix):
            fail(f"the schema creates {table} by {sql[:40]!r}, which this script does not know")
        conn.execute(f"CREATE TABLE {table}__new " + sql.removeprefix(prefix))
        conn.execute(f"INSERT INTO {table}__new ({names}) SELECT {names} FROM {table}")  # noqa: S608 - names of the schema
        conn.execute(f"DROP TABLE {table}")  # its indexes too, created again below
        conn.execute(f"ALTER TABLE {table}__new RENAME TO {table}")
        added = [str(column[0]) for column in new if column[0] not in kept]
        dropped = [str(column[0]) for column in old if column[0] not in kept]
        done.append(f"rebuilt {table}: added {added or '-'}, dropped {dropped or '-'}")
    done += [f"left {table}, which the schema does not have" for table in present.keys() - wanted]
    indexes = objects(conn, "index")
    for index, sql in objects(reference, "index").items():
        if indexes.get(index) != sql:
            conn.execute(f'DROP INDEX IF EXISTS "{index}"')
            conn.execute(sql)
            done.append(f"created {index}")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_hash'", (SCHEMA_HASH,))
    if broken := conn.execute("PRAGMA foreign_key_check").fetchall():
        fail(f"{len(broken)} rows break foreign keys, e.g. in {broken[0][0]}; nothing changed")
    if different := differences(conn, reference):
        fail(f"{', '.join(different)} still differ from the schema; nothing changed")
    return done


def lock(database: Path) -> sqlite3.Connection:
    """A connection that alone holds the database until closed; fails if another has it open.

    In exclusive locking mode, SQLite keeps its lock on the file and uses no shared memory, so
    any other connection, even an idle one, makes taking it fail.
    """
    conn = sqlite3.connect(database, timeout=LOCK_TIMEOUT, autocommit=True)
    conn.execute("PRAGMA locking_mode = EXCLUSIVE")
    conn.execute("PRAGMA foreign_keys = OFF")  # step 1 of the rebuild, only outside a transaction
    try:
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError as error:
        conn.close()
        if error.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY:
            fail(
                f"another process has {database} open, e.g. a daemon, the GUI or a command of"
                " hephaistos; stop it (`hephaistos daemon stop` for the daemon), and run this again"
            )
        raise
    return conn


def version_and_hash(conn: sqlite3.Connection) -> tuple[int, str | None]:
    """The schema version of a database, and the hash it stores."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_hash'").fetchone()
    return version, None if row is None else row[0]


def check(conn: sqlite3.Connection, what: str) -> None:
    """Fails unless the database is sound."""
    integrity = [row[0] for row in conn.execute("PRAGMA integrity_check")]
    if integrity != ["ok"]:
        fail(f"{what}: the integrity check reports {'; '.join(integrity[:5])}")


def migrate(database: Path, *, dry_run: bool) -> None:
    """Migrates the database, or says what that would do."""
    reference = sqlite3.connect(":memory:")
    reference.executescript(SCHEMA)
    conn = lock(database)
    try:
        version, stored = version_and_hash(conn)
        print(f"{database}: schema {version}; that of the working tree is {SCHEMA_VERSION}")
        if (version, stored) == (SCHEMA_VERSION, SCHEMA_HASH):
            print("it has the schema of the working tree already; nothing to do")
            return
        if version > SCHEMA_VERSION:
            fail(f"{database} is newer than the working tree; run this with the code of its schema")
        check(conn, str(database))
        before = counts(conn)

        backup = database.with_name(f"{database.name}.schema-{version}.{int(time.time())}")
        restore = f"restore it with `mv {backup} {database}`"
        if not dry_run:
            if backup.exists():
                fail(f"the backup {backup} exists already; move it away, and run this again")
            conn.execute("VACUUM INTO ?", (str(backup),))
            print(f"backed up to {backup}")

        conn.execute("BEGIN EXCLUSIVE")
        try:
            done = carry_over(conn, reference)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        print("\n".join(done))
        if dry_run:
            conn.execute("ROLLBACK")
            print("dry run: nothing changed")
            return
        conn.execute("COMMIT")
        check(conn, f"{database}, migrated; {restore}")
        after = counts(conn)
        if lost := [table for table, rows in before.items() if after.get(table, rows) != rows]:
            fail(f"the rows of {', '.join(lost)} differ after migrating; {restore}")
        if different := differences(conn, reference):
            fail(f"{', '.join(different)} differ from the schema after migrating; {restore}")
        if version_and_hash(conn) != (SCHEMA_VERSION, SCHEMA_HASH):
            fail(f"the schema version or hash did not change; {restore}")
    finally:
        conn.close()
    print(f"now schema {SCHEMA_VERSION}, with the rows of {len(before)} tables")
    print(f"once hephaistos runs well on it, the backup may go: rm {backup}")


def main() -> None:
    """Migrates the database given, or that of this Machine."""
    parser = argparse.ArgumentParser(description="Brings a database to the schema of this tree.")
    parser.add_argument("database", nargs="?", type=Path, help="default: that of this Machine")
    parser.add_argument("--dry-run", action="store_true", help="say what it would do, only")
    arguments = parser.parse_args()
    paths = Paths.from_environment()
    database = (arguments.database or paths.database).resolve()
    if not database.is_file():
        fail(f"{database} does not exist")
    if database == paths.database.resolve() and status.is_running(paths.state_dir):
        fail("the daemon runs on this database; run `hephaistos daemon stop`, and run this again")
    migrate(database, dry_run=arguments.dry_run)


if __name__ == "__main__":
    main()
