"""Database: the queue, the glossaries, and what was read and translated.

PostgreSQL when config.yaml has a postgres section, otherwise the SQLite file scantradarr.db in the data folder.
Both run the same SQL: write it with ? placeholders and only what the two understand."""

import contextlib
import json
import os
import sqlite3

import config

VERSION = 2  # 2: lettering.align
TABLES = {
    "state": "key TEXT PRIMARY KEY, value TEXT NOT NULL",
    # the queue and its history; data is the whole item in JSON
    "queue": "id TEXT PRIMARY KEY, position INTEGER NOT NULL, data TEXT NOT NULL",
    # text blocks of each page (JSON), shared by all languages; file is the name without .cbz
    "pages": "file TEXT, page TEXT, position INTEGER NOT NULL, blocks TEXT NOT NULL, PRIMARY KEY (file, page)",
    "lines": "file TEXT, language TEXT, block TEXT, position INTEGER NOT NULL, en TEXT NOT NULL, text TEXT NOT NULL, "
             "skip INTEGER NOT NULL, PRIMARY KEY (file, language, block)",
    # SHA-1 of each finished page image, to recognise it in another file
    "prints": "print TEXT PRIMARY KEY, file TEXT NOT NULL, page TEXT NOT NULL",
    # notes and chapters are JSON lists
    "glossaries": "series TEXT, language TEXT, notes TEXT NOT NULL, chapters TEXT NOT NULL, PRIMARY KEY (series, language)",
    "terms": "series TEXT, language TEXT, en TEXT, text TEXT NOT NULL, PRIMARY KEY (series, language, en)",
    # what someone should look at: fit (the text was too long), missing (Claude left it out), glossary (only once it is fine).
    # text is what it was about: when the line changes, the row no longer counts. fine is 1 once the user has accepted it.
    "checks": "file TEXT, language TEXT, block TEXT, kind TEXT, text TEXT NOT NULL, fine INTEGER NOT NULL, "
              "PRIMARY KEY (file, language, block, kind)",
    # how the user wants a line lettered: small is 1 to let it go under the usual sizes, turn is 0, 90 or -90 degrees
    # (or STACKED in translate.py), align is center, left or justify, or empty for as in the original
    "lettering": "file TEXT, language TEXT, block TEXT, small INTEGER NOT NULL, turn INTEGER NOT NULL, "
                 "align TEXT NOT NULL DEFAULT '', PRIMARY KEY (file, language, block)",
    "address": "series TEXT, language TEXT, pair TEXT, form TEXT NOT NULL, PRIMARY KEY (series, language, pair)",
}
LOCK = 7226872  # PostgreSQL: one writer at a time, as SQLite does by itself


class Unavailable(Exception):
    pass


def password_from_environment():
    """When it is set, it is used instead of the one in config.yaml."""
    return os.environ.get("SCANTRADARR_POSTGRES_PASSWORD") or None


class Database:
    """The database is chosen once, at the first use: editing config.yaml changes nothing until a restart.
    The web app hands its choice to translate.py in SCANTRADARR_DATABASE."""

    def __init__(self, data, config_path):
        self.file = data / "scantradarr.db"
        self.config_path = config_path
        self.server = None  # how to reach PostgreSQL; None is SQLite
        self.ready = False

    def configured(self):
        if os.environ.get("SCANTRADARR_DATABASE"):
            return json.loads(os.environ["SCANTRADARR_DATABASE"])
        return config.postgres(self.config_path)

    @property
    def where(self):
        return (f"PostgreSQL, database {self.server['database']} on {self.server['host']}" if self.server
                else f"SQLite, {self.file}")

    def open(self):
        self.use(self.configured())

    def use(self, server):
        """Switch to a database, once it is ready. Returns whether the SQLite file was copied into it."""
        copied = self.prepare(server)
        self.server, self.ready = server, True
        return copied

    def reading(self):
        return self.transaction(write=False)

    def writing(self):
        """Everything inside is saved together or not at all, with other writers kept out."""
        return self.transaction(write=True)

    @contextlib.contextmanager
    def transaction(self, write):
        """Gives run(sql, values) -> rows, and run.many(sql, [values]). Connects each time: the database may restart."""
        if not self.ready:
            self.open()
        with (connect_postgres(self.server, write) if self.server else connect_sqlite(self.file, write)) as run:
            yield run

    def prepare(self, server):
        """Create the tables. A new PostgreSQL database takes over what the SQLite file holds."""
        copied = False
        self.file.parent.mkdir(parents=True, exist_ok=True)
        with (connect_postgres(server, True) if server else connect_sqlite(self.file, True)) as run:
            for name, columns in TABLES.items():
                run(f"CREATE TABLE IF NOT EXISTS {name} ({columns})")
            version = run("SELECT value FROM state WHERE key = 'version'")
            if version and int(version[0][0]) > VERSION:
                raise Unavailable("The database was made by a newer version of the app. Update the app.")
            if version and int(version[0][0]) < VERSION:
                upgrade(run, int(version[0][0]))
            if not version:
                if server and self.file.exists():
                    self.copy_sqlite(run)
                    copied = True
                run("INSERT INTO state (key, value) VALUES ('version', ?) ON CONFLICT (key) DO NOTHING", (str(VERSION),))
        return copied

    def copy_sqlite(self, run):
        with connect_sqlite(self.file, False) as old:
            there = {name for name, in old("SELECT name FROM sqlite_master WHERE type = 'table'")}
            for name in TABLES:
                rows = old(f"SELECT * FROM {name}") if name in there else []
                if rows:  # by name: a file of an older version has fewer columns, the others take their default
                    columns = ", ".join(row[1] for row in old(f"PRAGMA table_info({name})"))
                    run.many(f"INSERT INTO {name} ({columns}) VALUES ({', '.join('?' * len(rows[0]))})", rows)
        print(f"Database: copied {self.file} into PostgreSQL. The file is not used any more.", flush=True)


def upgrade(run, version):
    """Convert what an older version of the app left, in the transaction that creates the tables."""
    if version < 2:
        run("ALTER TABLE lettering ADD COLUMN align TEXT NOT NULL DEFAULT ''")
    run("UPDATE state SET value = ? WHERE key = 'version'", (str(VERSION),))


class Run:
    def __init__(self, cursor, mark, errors):
        self.cursor, self.mark, self.errors = cursor, mark, errors

    def __call__(self, sql, values=()):
        with explained(self.errors):
            self.cursor.execute(sql.replace("?", self.mark), tuple(values))
            return self.cursor.fetchall() if self.cursor.description else []

    def many(self, sql, rows):
        if rows:
            with explained(self.errors):
                self.cursor.executemany(sql.replace("?", self.mark), rows)


@contextlib.contextmanager
def explained(errors):
    try:
        yield
    except errors as error:
        raise Unavailable(f"Database: {' '.join(str(error).split())}") from error


@contextlib.contextmanager
def connect_sqlite(path, write):
    with explained(sqlite3.Error):
        link = sqlite3.connect(path, timeout=30, isolation_level=None)
    try:
        run = Run(link.cursor(), "?", sqlite3.Error)
        run("BEGIN IMMEDIATE" if write else "BEGIN")
        yield run
        run("COMMIT")
    finally:
        link.close()  # rolls back what was not committed


@contextlib.contextmanager
def connect_postgres(server, write):
    import psycopg
    with explained(psycopg.Error):
        link = psycopg.connect(host=server["host"], port=server["port"], dbname=server["database"], user=server["user"],
                               password=password_from_environment() or server["password"],
                               require_auth="!password",  # never send it readable to a server
                               connect_timeout=10, application_name="scantradarr")
    try:
        if not write:  # several SELECTs see the same moment
            link.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        run = Run(link.cursor(), "%s", psycopg.Error)
        if write:
            run("SELECT pg_advisory_xact_lock(?)", (LOCK,))
        yield run
        with explained(psycopg.Error):
            link.commit()
    finally:
        link.close()
