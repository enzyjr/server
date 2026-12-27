import os
import pymysql
from config import *
import time
from threading import Lock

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


class Database:
    _instance = None
    _lock = Lock()
    
    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super(Database, cls).__new__(cls)
        return cls._instance
    
    def __init__(self):
        self._connection = None
        self._last_used = 0
        self._pool = []  # Connection pool
        self._pool_size = 10
        self._pool_lock = Lock()
    
    def get_connection(self):
        """Get a connection from the pool or create a new one"""
        with self._pool_lock:
            # Try to get an existing connection from the pool
            while self._pool:
                conn = self._pool.pop()
                try:
                    # Check if connection is still alive
                    conn.ping(reconnect=False)
                    self._last_used = time.time()
                    return conn
                except Exception as e:
                    print(f"Connection invalid, discarding: {e}")
                    try:
                        conn.close()
                    except:
                        pass
                    continue
            
            # No valid connection in pool, create a new one
            return self._create_connection()
    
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
        """Return a connection to the pool"""
        if conn is None:
            return
        
        with self._pool_lock:
            try:
                # a request that failed half-way must not leave a transaction (and its row locks) open
                try:
                    conn.rollback()
                except Exception:
                    pass
                # Check if connection is still alive before returning
                conn.ping(reconnect=False)
                
                # Add to pool if not full
                if len(self._pool) < self._pool_size:
                    self._pool.append(conn)
                else:
                    conn.close()
            except Exception as e:
                print(f"Connection invalid, closing: {e}")
                try:
                    conn.close()
                except:
                    pass
    
    def get_new_connection(self):
        """Create a brand new connection (for backward compatibility)"""
        return self._create_connection()
    
    def close(self):
        """Used by app.py at shutdown (it called db.close() but only close_all() existed)."""
        self.close_all()

    def close_all(self):
        """Close all connections in the pool"""
        with self._pool_lock:
            for conn in self._pool:
                try:
                    conn.close()
                except:
                    pass
            self._pool.clear()
            self._connection = None

# Singleton instance
db = Database()

# For backward compatibility - create a new connection each time it's accessed
# This is a property that returns a new connection
def get_connection():
    return db.get_connection()

# Keep this for backward compatibility but make it a function
# This way existing imports still work
try:
    connection = db.get_connection()  # This will work but it's a single connection
except Exception as _e:               # database not reachable right now: still start, /health reports it
    print(f"⚠️ database not reachable at start-up: {_e}")
    connection = None