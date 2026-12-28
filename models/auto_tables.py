"""Tables that create themselves.

Nothing has to be imported by hand into a SQL terminal: when a query hits a table that does not exist yet
(MySQL error 1146), the table is created from models/schema_defs.py (built from schema.sql) and the query
is run again. Tables that this table points at with a foreign key are created first.

AUTO_CREATE_TABLES (environment variable):
    lazy   (default)  create a table the first time something needs it
    all               also create every table when the server starts
    off               never create anything (use when the schema is managed elsewhere)

The same module renames the old "story" tables to their "update" names once, at start-up, so an existing
database keeps its data (see TABLE_RENAMES in schema_defs.py).
"""
import re
import threading

import pymysql

from config import AUTO_CREATE_TABLES
from models.schema_defs import TABLES, VIEWS, TABLE_RENAMES

_lock = threading.RLock()
_done = set()          # tables / views known to exist in this process
_warned = set()

MODE = AUTO_CREATE_TABLES if AUTO_CREATE_TABLES in ("lazy", "all", "off") else "lazy"

# errors that mean "a table is missing" or "a foreign key could not find its parent table"
_MISSING_TABLE = 1146
_FK_PARENT_MISSING = (1824, 1215, 1005, 1822)


# TiDB refuses an expression as a column default such as DEFAULT (current_timestamp() + interval 24 hour)
# (error 1064). MariaDB accepts it. The value is always supplied by the INSERT in routes/update_create.py, so the
# default is replaced with NULL, which behaves the same for every insert the app makes.
_EXPR_DEFAULT = re.compile(r"DEFAULT\s*\(\s*(?:current_timestamp\(\)|now\(\))\s*[+-]\s*interval\s+\d+\s+\w+\s*\)", re.I)


_CONSTRAINT_LINE = re.compile(r"^\s*CONSTRAINT\s+`([^`]+)`", re.I)


def _drop_repeated_constraints(sql):
    """The same CONSTRAINT written twice in one table (the dump of `moments` has this) is accepted by MariaDB
    but TiDB answers 1826 (duplicate foreign key name) and the table would lose all its foreign keys."""
    lines, seen, out = sql.split("\n"), set(), []
    for ln in lines:
        m = _CONSTRAINT_LINE.match(ln)
        if m:
            if m.group(1).lower() in seen:
                continue
            seen.add(m.group(1).lower())
        out.append(ln)
    if len(out) != len(lines):                                   # the last definition may have been the repeated one
        for i in range(len(out) - 1, 0, -1):
            if out[i].lstrip().startswith(")"):
                out[i - 1] = out[i - 1].rstrip().rstrip(",")
                break
    return "\n".join(out)


def compat(sql):
    """DDL text that both MariaDB and TiDB accept."""
    return _drop_repeated_constraints(_EXPR_DEFAULT.sub("DEFAULT NULL", sql))


def _log(msg):
    print(f"[tables] {msg}", flush=True)


def _plain(conn):
    return conn.cursor(pymysql.cursors.Cursor)


def table_exists(conn, name):
    with _plain(conn) as cur:
        cur.execute("SELECT 1 FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name = %s LIMIT 1",
                    (name,))
        return cur.fetchone() is not None


def ensure(conn, name, _chain=()):
    """Create table (or view) `name` if it is missing. Returns True when `name` is a known table/view."""
    if name in _done:
        return True
    if name not in TABLES and name not in VIEWS:
        return False
    if name in _chain:                       # circular reference guard
        return True
    with _lock:
        if name in _done:
            return True
        chain = _chain + (name,)
        if name in VIEWS:
            for dep in VIEWS[name]["tables"]:
                ensure(conn, dep, chain)
            with _plain(conn) as cur:
                cur.execute(compat(VIEWS[name]["ddl"]))
            _done.add(name)
            _log(f"view {name} created")
            return True
        info = TABLES[name]
        for parent in info["parents"]:
            ensure(conn, parent, chain)
        try:
            with _plain(conn) as cur:
                cur.execute(compat(info["ddl"]))
        except pymysql.MySQLError as e:
            # Foreign keys or CHECK rules this server does not accept: create the table without them.
            if name not in _warned:
                _warned.add(name)
                _log(f"{name}: created without foreign keys/checks ({e})")
            with _plain(conn) as cur:
                cur.execute(compat(info["plain"]))
        _done.add(name)
        _apply_deferred(conn)
        return True


_deferred_applied = set()


def _fk_exists(conn, table, constraint):
    try:
        with _plain(conn) as cur:
            cur.execute("SELECT 1 FROM information_schema.referential_constraints "
                        "WHERE constraint_schema = DATABASE() AND table_name = %s AND constraint_name = %s LIMIT 1",
                        (table, constraint))
            return cur.fetchone() is not None
    except pymysql.MySQLError:
        return False


def _apply_deferred(conn):
    """Foreign keys that were left out of CREATE TABLE because two tables point at each other
    (updates <-> update_sounds). Added as soon as both tables exist."""
    for child, info in TABLES.items():
        for d in info.get("deferred", []):
            key = (child, d["parent"])
            if key in _deferred_applied or child not in _done or d["parent"] not in _done:
                continue
            _deferred_applied.add(key)
            name = re.search(r"CONSTRAINT\s+`([^`]+)`", d["sql"])
            if name and _fk_exists(conn, child, name.group(1)):
                continue                                           # already there (an earlier start added it)
            try:
                with _plain(conn) as cur:
                    cur.execute(d["sql"])
            except pymysql.MySQLError as e:
                if e.args and e.args[0] == 1826 and name and _fk_exists(conn, child, name.group(1)):
                    continue
                _log(f"{child}: could not add foreign key to {d['parent']} ({e})")


def missing_table_from_error(err):
    """Name of the table in "Table 'db.name' doesn't exist", or None."""
    msg = str(err.args[1]) if len(err.args) > 1 else str(err)
    m = re.search(r"Table '(?:[^'.]+\.)?([^']+)' doesn't exist", msg)
    return m.group(1) if m else None


def recover(conn, err, query):
    """Called after a failed query. True if something was created and the query is worth running again."""
    if MODE == "off" or not err.args:
        return False
    code = err.args[0]
    if code == _MISSING_TABLE:
        name = missing_table_from_error(err)
        if name and (name in TABLES or name in VIEWS):
            _done.discard(name)
            return ensure(conn, name)
        return False
    if code in _FK_PARENT_MISSING:
        # "CREATE TABLE ... FOREIGN KEY" written in a route before its parent table exists
        m = re.match(r"\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?(\w+)`?", query or "", re.I)
        if m and m.group(1) in TABLES:
            return ensure(conn, m.group(1))
    return False


def before(conn, query):
    """Called before a query. A hand-written 'CREATE TABLE IF NOT EXISTS x' for a known table is answered
    from the schema first, so its parent tables are guaranteed to exist."""
    if MODE == "off" or not isinstance(query, str) or "CREATE" not in query[:40].upper():
        return
    m = re.match(r"\s*CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+`?(\w+)`?", query, re.I)
    if m and m.group(1) in TABLES and m.group(1) not in _done:
        ensure(conn, m.group(1))


# "MySQL server has gone away" / "Lost connection to MySQL server (during query)" and the error pymysql
# raises when it is used after being closed
_LOST_CONNECTION = (2006, 2013, 2055)
_READ_ONLY = re.compile(r"\s*\(?\s*(?:SELECT|SHOW|WITH|DESCRIBE|EXPLAIN)\b", re.I)
_NOT_REPEATABLE = re.compile(r"LAST_INSERT_ID|GET_LOCK|RELEASE_LOCK|FOR\s+UPDATE|FOR\s+SHARE|SLEEP\(", re.I)


def _connection_lost(err):
    if isinstance(err, pymysql.err.OperationalError) and err.args and err.args[0] in _LOST_CONNECTION:
        return True
    iface = getattr(pymysql.err, "InterfaceError", None)
    return bool(iface and isinstance(err, iface) and err.args and err.args[0] in (0, "0"))


class AutoTableCursor(pymysql.cursors.DictCursor):
    """DictCursor that creates a missing table and retries once.

    It also survives a pooled connection the database closed behind our back (TiDB Cloud restarts or
    replaces servers now and then): the connection is re-opened and the statement runs once more -
    but only when that cannot repeat something. Never inside a transaction (its earlier statements died
    with the connection). A read is always safe to repeat. A write is repeated only if it was the first
    statement on a connection that had been sitting in the pool, because then the connection was already
    dead before the statement was sent.
    """

    def execute(self, query, args=None):
        before(self.connection, query)
        try:
            result = super().execute(query, args)
        except pymysql.MySQLError as e:
            if recover(self.connection, e, query):
                result = super().execute(query, args)
            elif _connection_lost(e) and self._can_repeat(query):
                print(f"database connection was lost ({e.args[0]}), reconnecting and repeating the statement once")
                self.connection.ping(reconnect=True)
                result = super().execute(query, args)
            else:
                raise
        try:
            self.connection._pool_fresh = False
        except Exception:
            pass
        return result

    def _can_repeat(self, query):
        conn = self.connection
        if conn is None:
            return False
        owner = getattr(self, "_pool_owner", None)
        if owner is not None and (getattr(owner, "_txn", False) or getattr(owner, "_manual", False)):
            return False
        if (getattr(conn, "server_status", 0) or 0) & 1:               # inside a transaction
            return False
        text = query if isinstance(query, str) else ""
        if _NOT_REPEATABLE.search(text):
            return False
        if _READ_ONLY.match(text):
            return True
        return bool(getattr(conn, "_pool_fresh", False))


def migrate_legacy_names(conn):
    """RENAME TABLE stories TO updates, ... for every old name that still exists while the new one does not."""
    done = []
    for old, new in TABLE_RENAMES.items():
        try:
            if table_exists(conn, old) and not table_exists(conn, new):
                with _plain(conn) as cur:
                    cur.execute(f"RENAME TABLE `{old}` TO `{new}`")
                done.append(f"{old} -> {new}")
        except pymysql.MySQLError as e:
            _log(f"could not rename {old} to {new}: {e}")
    if done:
        _log("renamed: " + ", ".join(done))
    return done


def ensure_all(conn):
    for name in TABLES:
        try:
            ensure(conn, name)
        except pymysql.MySQLError as e:
            _log(f"could not create {name}: {e}")
    for name in VIEWS:
        try:
            ensure(conn, name)
        except pymysql.MySQLError as e:
            _log(f"could not create view {name}: {e}")


def startup(conn):
    """Run once when the server starts."""
    if MODE == "off":
        return
    migrate_legacy_names(conn)
    if MODE == "all":
        ensure_all(conn)
    _log(f"mode={MODE}, {len(TABLES)} tables known")
