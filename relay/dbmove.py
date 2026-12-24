"""Copy the hub's databases between SQLite and PostgreSQL, and check every row that arrived.

`relay database to-postgres` and `to-sqlite` use this with the hub stopped. The source is never
changed: SQLite files are renamed afterwards, and PostgreSQL schemas are left as they are.
"""
import hashlib
import os
import socket
from contextlib import ExitStack, closing
from pathlib import Path
from urllib.parse import urlsplit

from . import db as dbs

HUB = "hub.sqlite"
RETIRED = ".before-postgres"


def paths(state):
    hub = Path(state) / HUB
    return {"hub": hub, **{p: Path(f"{hub}.{p}.sqlite") for p in dbs.PARTS if p != "hub"}}


def create_all(state):
    """Create or upgrade all databases at the current target, exactly as a starting hub does."""
    from .devices import Devices
    from .memory import Memory
    from .phones import Phones
    from .sessions import Db
    from .store import Store
    from .traces import Traces
    from .triggers import Triggers
    at = paths(state)
    Store(at["hub"], routed=True).close()
    Devices(at["devices"], None).close()
    with closing(Db(at["dashboard"])) as db:
        Phones(db)
    Memory(at["memory"]).close()
    Traces(at["traces"]).close()
    Triggers(at["triggers"], None, None).close()


def _tables(db):
    """{table: its columns}, without the rowid, the search index and bookkeeping."""
    if dbs.is_postgres(db):
        names = [r[0] for r in db.raw("SELECT table_name FROM information_schema.tables WHERE table_schema = %s", (db.schema,))]
    else:
        names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return {name: [r[1] for r in db.execute(f"PRAGMA table_info({name})")] for name in sorted(names)
            if name != "schema_version" and not name.startswith(("sqlite_", "documents"))}


def _in_order(sqlite, names):
    """Tables after the ones they refer to."""
    done, left = [], sorted(names)
    needs = {n: {r[2] for r in sqlite.execute(f"PRAGMA foreign_key_list({n})")} - {n} for n in left}
    while left:
        ready = [n for n in left if needs[n] <= set(done)]
        if not ready:
            raise ValueError("Tables refer to each other in a circle")
        done += ready
        left = [n for n in left if n not in ready]
    return done


def _own_id(sqlite, table):
    """The INTEGER PRIMARY KEY that is this table's rowid, or None."""
    keys = [r for r in sqlite.execute(f"PRAGMA table_info({table})") if r[5]]
    return keys[0][1] if len(keys) == 1 and keys[0][2].upper() == "INTEGER" else None


def _rows(db, table, columns, order):
    sql = f"SELECT {', '.join(columns)} FROM {table} ORDER BY {order}"
    for row in db.raw(sql) if dbs.is_postgres(db) else db.execute(sql):
        yield tuple(row)


def _digest(rows):
    seen, count = hashlib.sha256(), 0
    for row in rows:
        seen.update(repr(row).encode("utf-8", "surrogatepass"))
        count += 1
    return count, seen.hexdigest()


def _insert(db, table, columns, rows):
    marks = ", ".join(["%s" if dbs.is_postgres(db) else "?"] * len(columns))
    sql = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({marks})"
    for row in rows:
        if dbs.is_postgres(db):
            db.raw(sql, [dbs._pack(v) for v in row])
        else:
            db.execute(sql, row)


def _copy(source, target, name):
    """Copy one database inside the open transactions of both sides. Returns {table: rows}."""
    sqlite = target if dbs.is_postgres(source) else source
    have = _tables(source)
    if "review_notices" in have:  # made on first use: its absence means nothing was announced yet
        target.execute("CREATE TABLE IF NOT EXISTS review_notices (task_id TEXT PRIMARY KEY)")
    want = _tables(target)
    for table, columns in have.items():
        if set(columns) != set(want.get(table, ())):
            raise ValueError(f"{name}.{table} does not match this version of the hub")
    order, counts = _in_order(sqlite, have), {}
    for table in reversed(order):  # rows a new database starts with
        if table == "audit":
            if target.execute("SELECT count(*) FROM audit").fetchone()[0]:
                raise ValueError("The new database already has an audit log")
        else:
            target.execute(f"DELETE FROM {table}")
    jobs = [(t, _own_id(sqlite, t)) for t in order]
    for table, own in jobs + ([("documents", "rowid")] if name == "memory" else []):
        names = ["body"] if table == "documents" else have[table]
        columns = [f'"{c}"' for c in names]
        key = f'"{own}"' if own and own != "rowid" else "rowid"
        if key == "rowid":
            columns = ["rowid", *columns]
        _insert(target, table, columns, _rows(source, table, columns, key))
        before, after = (_digest(_rows(side, table, columns, key)) for side in (source, target))
        if before != after:
            raise ValueError(f"{name}.{table} did not arrive unchanged")
        counts[table] = after[0]
        if dbs.is_postgres(target) and table != "documents":
            last = target.raw(f"SELECT coalesce(max({key}), 0) FROM {table}").fetchone()[0]
            if source.execute("SELECT 1 FROM sqlite_master WHERE name = 'sqlite_sequence'").fetchone():
                used = source.execute("SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)).fetchone()
                last = max(last, used[0] if used else 0)  # never hand out the number of a deleted row again
            target.raw("SELECT setval(pg_get_serial_sequence(%s, %s), %s, %s)",
                       (f"{target.schema}.{table}", own or "rowid", max(last, 1), last > 0))
    return counts


def copy(state, source, target, into=None):
    """Copy everything from `source` to `target` ("sqlite" or a URL). All of it arrives, or none."""
    into = Path(into or state)
    with dbs.using(target):
        if target == "sqlite" and any(p.exists() for p in paths(into).values()):
            raise ValueError(f"{into} already holds SQLite databases")
        if target != "sqlite" and dbs.exists(paths(into)["hub"]):
            with closing(dbs.connect(paths(into)["hub"], read_only=True)) as db:
                if dbs.has_table(db, "tasks") and (db.execute("SELECT count(*) FROM tasks").fetchone()[0]
                                                   or db.execute("SELECT count(*) FROM members").fetchone()[0] > 1):
                    raise ValueError("That PostgreSQL database already holds a hub")
    try:
        for side, where in ((source, state), (target, into)):
            with dbs.using(side):
                create_all(where)
        return _copy_all(state, source, target, into)
    except BaseException:
        if target == "sqlite":  # none of these files existed when we started
            for path in paths(into).values():
                path.unlink(missing_ok=True)
        raise


def _copy_all(state, source, target, into):
    counts = {}
    with ExitStack() as stack:
        pairs = {}
        for name in dbs.PARTS:
            old = stack.enter_context(closing(dbs.connect(paths(state)[name], target=source)))
            new = stack.enter_context(closing(dbs.connect(paths(into)[name], target=target)))
            old.execute("BEGIN IMMEDIATE")
            new.execute("BEGIN IMMEDIATE")
            pairs[name] = old, new
        for name, (old, new) in pairs.items():
            counts[name] = _copy(old, new, name)
        for name, (old, new) in reversed(pairs.items()):  # tasks last: without them, the copy can be started again
            new.commit()
            old.rollback()
    return counts


def _stopped(port):
    with socket.socket() as probe:
        probe.settimeout(1)
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            raise ValueError(f"Stop the hub first: something answers on port {port}")


def _write_url(path, text):
    new = path.with_name(path.name + ".new")
    fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(text + "\n")
    new.replace(path)


def to_postgres(state, url, port):
    if dbs.url() not in (None, "sqlite"):
        raise ValueError("The hub already uses PostgreSQL")
    if urlsplit(url).scheme not in ("postgresql", "postgres"):
        raise ValueError("Expected a postgresql:// URL")
    if not paths(state)["hub"].exists():
        raise ValueError(f"No hub state in {state}")
    _stopped(port)
    counts = copy(state, "sqlite", url)
    _write_url(Path(state) / dbs.URL_FILE, url)
    # An older hub, or one that misses the setting, must not quietly go on with the old files.
    for path in paths(state).values():
        if path.exists():
            path.rename(f"{path}{RETIRED}")
    return counts


def to_sqlite(state, port):
    source = dbs.url()
    if source in (None, "sqlite"):
        raise ValueError("The hub already uses SQLite")
    if os.environ.get(dbs.URL_ENV):
        raise ValueError(f"Unset {dbs.URL_ENV} first, or the hub would go back to PostgreSQL")
    _stopped(port)
    counts = copy(state, source, "sqlite")
    (Path(state) / dbs.URL_FILE).unlink()
    return counts


def status(state):
    target = dbs.url()
    kind = "sqlite" if target in (None, "sqlite") else "postgres"
    out = {"database": kind}
    if kind == "postgres":  # never the password
        parts = urlsplit(target)
        out |= {"host": parts.hostname, "port": parts.port, "name": parts.path.lstrip("/")}
    at = paths(state)
    out["tasks"] = None
    if dbs.exists(at["hub"]):
        with closing(dbs.connect(at["hub"], read_only=True)) as db:
            out["tasks"] = db.execute("SELECT count(*) FROM tasks").fetchone()[0]
    return out
