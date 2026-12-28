import os
import select
import pymysql
from config import *
import time
from threading import RLock

def _ca_bundle():
    """CA file used to verify a TLS database (TiDB Cloud). DB_SSL_CA wins, then the system list."""
    if DB_SSL_CA:
        return DB_SSL_CA
    try:
        import certifi
        return certifi.where()
    except Exception:
        pass
    for path in ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt",
                 "/etc/ssl/cert.pem", "/data/data/com.termux/files/usr/etc/tls/cert.pem"):
        if os.path.exists(path):
            return path
    return None


def _cursor_class():
    """DictCursor that creates a missing table from schema_defs and retries (see models/auto_tables.py)."""
    from models.auto_tables import AutoTableCursor
    return AutoTableCursor


# A pooled connection that has been idle for longer than this is pinged before it is used again
# (one network round trip). Fresh ones are used straight away: over a remote database
# (TiDB Cloud) every extra round trip is felt on the phone.
IDLE_PING_AFTER = 20


def _peer_closed(conn):
    """True if the database already hung up on this connection. Costs no network round trip: an idle
    connection has nothing to read, so a socket that is 'readable' has been closed (or is out of step)
    by the other side. This is what happens to every pooled connection when TiDB Cloud restarts or
    replaces a server, so such a connection must never be handed out."""
    if not hasattr(conn, "_sock"):            # not a pymysql connection: cannot tell, assume it is fine
        return False
    sock = conn._sock
    if sock is None:                          # pymysql sets it to None once the connection is closed
        return True
    try:
        readable, _, _ = select.select([sock], [], [], 0)
        return bool(readable)
    except Exception:
        return False              # the check itself failed: use it; the retry in the cursor covers a dead one


class PooledConnection:
    """What db.get_connection() hands out: a thin wrapper around the real connection.

    Why it exists - the routes were written as   conn = db.get_connection() ... (no return) ,
    so ~130 call sites never gave their connection back and every such request opened a brand
    new, encrypted connection to the database. Now the connection goes back to the pool by
    itself when the request is done (or on conn.close() / db.return_connection(conn)),
    whichever comes first, and only once.

    Also: connections run in autocommit mode, so conn.commit() / conn.rollback() have nothing
    to do unless a transaction was started with conn.begin() or conn.autocommit(False) -
    outside of that they are skipped instead of costing a network round trip each.
    """
    __slots__ = ("_conn", "_db", "_released", "_txn", "_manual")

    def __init__(self, conn, database):
        self._conn = conn
        self._db = database
        self._released = False
        self._txn = False        # conn.begin() was called
        self._manual = False     # conn.autocommit(False) was called

    def __getattr__(self, name):          # everything else is the real connection
        if name in PooledConnection.__slots__:
            raise AttributeError(name)
        return getattr(self._conn, name)

    def cursor(self, *args, **kwargs):
        cur = self._conn.cursor(*args, **kwargs)
        try:
            cur._pool_owner = self        # the cursor keeps this wrapper alive, so the connection
        except Exception:                 # cannot go back to the pool while a cursor still uses it
            pass
        return cur

    def begin(self):
        self._txn = True
        return self._conn.begin()

    def autocommit(self, value):
        self._manual = not bool(value)
        return self._conn.autocommit(value)

    def commit(self):
        if self._txn or self._manual:
            self._conn.commit()
        self._txn = False

    def rollback(self):
        if self._txn or self._manual:
            self._conn.rollback()
        self._txn = False

    def close(self):                      # "close" = give it back to the pool
        self._db.return_connection(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._db.return_connection(self)
        return False

    def __del__(self):
        try:
            if not self._released:
                self._db.return_connection(self)
        except Exception:
            pass


class Database:
    _instance = None
    _lock = RLock()

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super(Database, cls).__new__(cls)
        return cls._instance

    def __init__(self):
        self._connection = None
        self._last_used = 0
        self._pool = []            # [(connection, time it was put back)]
        self._pool_size = 10
        # re-entrant on purpose: a wrapper that is garbage collected can give its connection back
        # while this same thread is inside one of the short locked sections below
        self._pool_lock = RLock()

    def get_connection(self):
        """A pooled connection (wrapped, see PooledConnection); a new one only if the pool is empty."""
        return PooledConnection(self._take(), self)

    def _take(self):
        while True:
            with self._pool_lock:
                item = self._pool.pop() if self._pool else None
            if item is None:
                return self._create_connection()
            conn, put_back = item
            if getattr(conn, "open", True) is False:
                continue
            if _peer_closed(conn):                   # the server closed it while it sat in the pool
                print("Connection closed by the database, discarding it")
                try:
                    conn.close()
                except Exception:
                    pass
                continue
            if time.time() - put_back > IDLE_PING_AFTER:
                try:
                    conn.ping(reconnect=False)       # idle for a while: make sure it is still alive
                except Exception as e:
                    print(f"Connection invalid, discarding: {e}")
                    try:
                        conn.close()
                    except Exception:
                        pass
                    continue
            self._last_used = time.time()
            conn._pool_fresh = True                  # no statement has run on it since it left the pool
            return conn

    def _create_connection(self):
        """Create a new database connection"""
        if not DB_USER:
            raise RuntimeError("DB_USER is not set. Put DB_USER and DB_PASSWORD in server/.env (Termux) "
                               "or in the Render Environment tab.")
        try:
            kwargs = dict(
                host=DB_HOST,
                port=DB_PORT,
                user=DB_USER,
                password=DB_PASSWORD,
                database=DB_NAME,
                cursorclass=_cursor_class(),
                autocommit=True,
                connect_timeout=30,
                read_timeout=30,
                write_timeout=30,
                charset='utf8mb4',
            )
            if DB_SSL:                       # TiDB Cloud: encrypted connection, certificate checked
                kwargs.update(ssl_verify_cert=True, ssl_verify_identity=True)
                ca = _ca_bundle()
                if ca:
                    kwargs["ssl_ca"] = ca
            else:                            # local MariaDB in Termux
                kwargs.update(ssl=None, ssl_disabled=True)
            conn = pymysql.connect(**kwargs)
            self._last_used = time.time()
            return conn
        except Exception as e:
            print(f"Error creating database connection: {e}")
            raise

    def return_connection(self, conn):
        """Give a connection back to the pool (safe to call more than once)."""
        if conn is None:
            return
        reset = True
        manual = False
        if isinstance(conn, PooledConnection):
            if conn._released:
                return
            conn._released = True
            reset = conn._txn or conn._manual
            manual = conn._manual
            conn = conn._conn
        try:
            # a few money paths start their transaction on the raw connection (cursor.connection.begin());
            # the server tells us for free (no network call) if one is still open - never pool it like that
            if not reset and (getattr(conn, "server_status", 0) or 0) & 1:      # SERVER_STATUS_IN_TRANS
                reset = True
            if reset:
                # a request that failed half-way must not leave a transaction (and its row locks) open
                try:
                    conn.rollback()
                except Exception:
                    pass
                if manual:
                    try:
                        conn.autocommit(True)
                    except Exception:
                        pass
            if getattr(conn, "open", True) is False:
                return                          # already closed (network error): drop it
        except Exception as e:
            print(f"Connection invalid, closing: {e}")
            try:
                conn.close()
            except Exception:
                pass
            return
        with self._pool_lock:
            if len(self._pool) < self._pool_size:
                self._pool.append((conn, time.time()))
                return
        try:
            conn.close()
        except Exception:
            pass

    def get_new_connection(self):
        """Kept for old callers; a pooled connection too (opening a new encrypted one each time was the slow part)."""
        return self.get_connection()

    def close(self):
        """Used by app.py at shutdown (it called db.close() but only close_all() existed)."""
        self.close_all()

    def close_all(self):
        """Close all connections in the pool"""
        with self._pool_lock:
            items, self._pool = self._pool, []
            self._connection = None
        for conn, _ in items:
            try:
                conn.close()
            except Exception:
                pass

# Singleton instance
db = Database()

# For backward compatibility - create a new connection each time it's accessed
def get_connection():
    return db.get_connection()

# models/__init__.py imports this name (nothing uses it). It used to hold one connection for the whole
# life of the server; now it only checks at start-up that the database answers, warms the pool with that
# connection and keeps no connection of its own.
connection = None
try:
    db.return_connection(db.get_connection())
except Exception as _e:               # database not reachable right now: still start, /health reports it
    print(f"⚠️ database not reachable at start-up: {_e}")
