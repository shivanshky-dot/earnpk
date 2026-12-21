import os
import random
import string
import datetime
import time
import threading
import re
import sqlite3

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
    from psycopg2 import pool
    import psycopg2.extensions
except ImportError:
    psycopg2 = None
    RealDictCursor = None
    pool = None

MONGODB_URI = (os.getenv('MONGODB_URI') or os.getenv('MONGO_URL') or '').strip()
MONGODB_DB_NAME = (os.getenv('MONGODB_DB_NAME') or '').strip()

_raw_db_url = (
    os.getenv('DATABASE_URL_POOLED')
    or os.getenv('POSTGRES_URL')
    or os.getenv('DATABASE_URL')
    or os.getenv('POSTGRES_PRISMA_URL')
    or ''
).strip()
if _raw_db_url.startswith('postgres://'):
    _raw_db_url = 'postgresql://' + _raw_db_url[len('postgres://'):]

USE_MONGO = bool(MONGODB_URI)
USE_SQLITE = (not USE_MONGO) and ((not _raw_db_url) or _raw_db_url.startswith('sqlite:///'))
DB_BACKEND = 'mongodb' if USE_MONGO else ('sqlite' if USE_SQLITE else 'postgres')
IS_SERVERLESS = bool(
    os.getenv('VERCEL')
    or os.getenv('AWS_LAMBDA_FUNCTION_NAME')
    or os.getenv('SERVERLESS', '').lower() in ('1', 'true', 'yes')
)
DATABASE_URL = MONGODB_URI if USE_MONGO else _raw_db_url
if DATABASE_URL and (not USE_MONGO) and (not USE_SQLITE) and 'sslmode=' not in DATABASE_URL:
    _is_local_pg = any(h in DATABASE_URL for h in ('@localhost', '@127.0.0.1', '@postgres:', '@db:'))
    if not _is_local_pg:
        DATABASE_URL += ('&' if '?' in DATABASE_URL else '?') + 'sslmode=require'
_default_sqlite_path = (
    '/tmp/earnpk_local.db'
    if IS_SERVERLESS
    else os.path.join(os.path.dirname(os.path.abspath(__file__)), 'earnpk_local.db')
)
SQLITE_DB_PATH = (
    _raw_db_url[len('sqlite:///'):]
    if _raw_db_url.startswith('sqlite:///')
    else os.getenv('SQLITE_DB_PATH', _default_sqlite_path)
)

# Register clean datetime adapter/converter for Python 3.12+ sqlite3
sqlite3.register_adapter(datetime.datetime, lambda dt: dt.strftime('%Y-%m-%d %H:%M:%S'))
sqlite3.register_adapter(datetime.date, lambda d: d.strftime('%Y-%m-%d'))

def _convert_sqlite_timestamp(val):
    if isinstance(val, bytes):
        val = val.decode('utf-8')
    if not val:
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M:%S.%f', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%dT%H:%M:%S.%f'):
        try:
            return datetime.datetime.strptime(val, fmt)
        except ValueError:
            continue
    return val

sqlite3.register_converter('TIMESTAMP', _convert_sqlite_timestamp)
sqlite3.register_converter('timestamp', _convert_sqlite_timestamp)

_sqlite_write_lock = threading.RLock()


def _replace_outside_quotes(sql, replacer):
    """Apply regex/string transformation only to SQL outside single-quoted string literals."""
    parts = re.split(r"('(?:''|[^'])*')", sql)
    for i in range(0, len(parts), 2):
        parts[i] = replacer(parts[i])
    return ''.join(parts)


def _pg_to_sqlite_sql(sql, has_params=False):
    """Translate PostgreSQL SQL idioms used by EarnPK into SQLite-compatible SQL."""
    s = re.sub(r'\bSERIAL\s+PRIMARY\s+KEY\b', 'INTEGER PRIMARY KEY AUTOINCREMENT', sql, flags=re.IGNORECASE)
    s = re.sub(r'\bBIGINT\b', 'INTEGER', s, flags=re.IGNORECASE)
    s = re.sub(r'ALTER\s+TABLE\s+(\w+)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\b',
               r'ALTER TABLE \1 ADD COLUMN', s, flags=re.IGNORECASE)
    s = re.sub(r"NOW\(\)\s*([+-])\s*INTERVAL\s*'(\d+\s+\w+)'",
               lambda m: f"datetime('now', '{m.group(1)}{m.group(2)}')",
               s, flags=re.IGNORECASE)
    s = re.sub(r'\bNOW\(\)', 'CURRENT_TIMESTAMP', s, flags=re.IGNORECASE)

    def _outside(chunk):
        chunk = re.sub(r'\bILIKE\b', 'LIKE', chunk, flags=re.IGNORECASE)
        if has_params:
            chunk = chunk.replace('%s', '?')
        return chunk

    s = _replace_outside_quotes(s, _outside)
    if has_params:
        # Match psycopg2's %-formatting unescaping for LIKE 'cricket%%' etc.
        s = s.replace('%%', '%')
    return s


class SQLiteCursorWrapper:
    """Dict-returning cursor wrapper matching psycopg2 RealDictCursor."""
    def __init__(self, cur):
        self._cur = cur

    def execute(self, sql, params=None):
        translated = _pg_to_sqlite_sql(sql, has_params=(params is not None))
        with _sqlite_write_lock:
            if params is not None:
                self._cur.execute(translated, tuple(params) if isinstance(params, list) else params)
            else:
                self._cur.execute(translated)
        return self

    def fetchone(self):
        row = self._cur.fetchone()
        if row is None or not self._cur.description:
            return None
        return {col[0]: row[idx] for idx, col in enumerate(self._cur.description)}

    def fetchall(self):
        rows = self._cur.fetchall()
        if not rows or not self._cur.description:
            return []
        cols = [col[0] for col in self._cur.description]
        return [{col: row[idx] for idx, col in enumerate(cols)} for row in rows]

    @property
    def rowcount(self):
        return self._cur.rowcount

    def close(self):
        self._cur.close()


class SQLiteConnectionWrapper:
    """Connection wrapper matching psycopg2 connection API."""
    def __init__(self, db_path):
        self._conn = sqlite3.connect(
            db_path,
            detect_types=sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES,
            check_same_thread=False,
            timeout=30.0,
        )
        self._conn.create_function('GREATEST', 2, lambda a, b: max(a, b) if a is not None and b is not None else (a if b is None else b))
        self._conn.execute('PRAGMA journal_mode=WAL')
        self._conn.execute('PRAGMA foreign_keys=ON')
        self._conn.execute('PRAGMA busy_timeout=15000')

    def cursor(self, *args, **kwargs):
        return SQLiteCursorWrapper(self._conn.cursor())

    def commit(self):
        with _sqlite_write_lock:
            return self._conn.commit()

    def rollback(self):
        with _sqlite_write_lock:
            return self._conn.rollback()

    def close(self):
        return self._conn.close()


# ════════════════════════════════════════════════════════
# CONNECTION POOL (For Speed Optimization)
# ════════════════════════════════════════════════════════
_connection_pool = None
_pool_pid = None
_pool_lock = threading.Lock()


def _create_pool():
    """Create PostgreSQL connection pool once per process (disabled on serverless)."""
    global _connection_pool, _pool_pid
    if USE_SQLITE or IS_SERVERLESS or psycopg2 is None:
        return None
    pid = os.getpid()
    if _connection_pool is None or _pool_pid != pid:
        with _pool_lock:
            if _connection_pool is None or _pool_pid != pid:
                try:
                    minconn = max(1, int(os.getenv('DB_POOL_MIN', '1')))
                    maxconn = max(minconn, int(os.getenv('DB_POOL_MAX', '5')))
                    _connection_pool = psycopg2.pool.ThreadedConnectionPool(
                        minconn=minconn,
                        maxconn=maxconn,
                        dsn=DATABASE_URL,
                        cursor_factory=RealDictCursor,
                        connect_timeout=10,
                        keepalives=1,
                        keepalives_idle=30,
                        keepalives_interval=10,
                        keepalives_count=5
                    )
                    _pool_pid = pid
                except Exception as e:
                    print(f"Pool creation failed: {e}")
                    _connection_pool = None
                    _pool_pid = None
    return _connection_pool


class PooledConnection:
    """Wrapper to make pool connections work like regular connections safely."""
    def __init__(self, conn):
        self._conn = conn
        self._closed = False

    def cursor(self, *args, **kwargs):
        return self._conn.cursor(*args, **kwargs)

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        """Rollback uncommitted/aborted state and return healthy connection to pool."""
        if not self._closed:
            self._closed = True
            discard = bool(getattr(self._conn, 'closed', 0))
            if not discard:
                try:
                    status = self._conn.info.transaction_status
                    if status != psycopg2.extensions.TRANSACTION_STATUS_IDLE:
                        self._conn.rollback()
                except Exception:
                    discard = True
            try:
                pool_obj = _connection_pool
                if pool_obj:
                    pool_obj.putconn(self._conn, close=discard)
                else:
                    self._conn.close()
            except Exception:
                try:
                    self._conn.close()
                except Exception:
                    pass

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _is_pg_conn_alive(conn):
    """Verify PostgreSQL connection is open and responsive (handles Neon idle suspend)."""
    if getattr(conn, 'closed', 1):
        return False
    try:
        if conn.info.transaction_status != psycopg2.extensions.TRANSACTION_STATUS_IDLE:
            conn.rollback()
        with conn.cursor() as test_cur:
            test_cur.execute('SELECT 1')
        conn.rollback()
        return True
    except Exception:
        return False


_mongo_client = None
_mongo_pid = None
_mongo_lock = threading.Lock()


def _get_mongo_database():
    global _mongo_client, _mongo_pid
    from mongo_adapter import create_mongo_client, get_mongo_db
    pid = os.getpid()
    if _mongo_client is None or _mongo_pid != pid:
        with _mongo_lock:
            if _mongo_client is None or _mongo_pid != pid:
                _mongo_client = create_mongo_client(MONGODB_URI, is_serverless=IS_SERVERLESS)
                _mongo_pid = pid
    return get_mongo_db(_mongo_client, MONGODB_DB_NAME)


def get_db():
    """Get database connection (MongoDB Atlas if MONGODB_URI set, else Postgres or local SQLite)."""
    if USE_MONGO:
        from mongo_adapter import MongoConnectionWrapper
        return MongoConnectionWrapper(_get_mongo_database())
    if USE_SQLITE:
        return SQLiteConnectionWrapper(SQLITE_DB_PATH)
    if psycopg2 is None:
        raise RuntimeError("psycopg2 is not installed, and DATABASE_URL requires PostgreSQL")

    max_retries = 3
    retry_delay = 1.5
    last_error = None

    for attempt in range(max_retries):
        try:
            pool_obj = _create_pool()
            if pool_obj:
                conn = pool_obj.getconn()
                if not _is_pg_conn_alive(conn):
                    try:
                        pool_obj.putconn(conn, close=True)
                    except Exception:
                        pass
                    conn = pool_obj.getconn()
                    if not _is_pg_conn_alive(conn):
                        try:
                            pool_obj.putconn(conn, close=True)
                        except Exception:
                            pass
                        raise psycopg2.OperationalError("Database connection dropped")
                return PooledConnection(conn)
            else:
                conn = psycopg2.connect(
                    DATABASE_URL,
                    cursor_factory=RealDictCursor,
                    connect_timeout=8 if IS_SERVERLESS else 15,
                    keepalives=1,
                    keepalives_idle=30,
                    keepalives_interval=10,
                    keepalives_count=5
                )
                return conn
        except Exception as e:
            last_error = e
            if attempt < max_retries - 1:
                time.sleep(retry_delay)
                continue
            raise

    raise last_error


def _exec_safe(cur, sql, params=None):
    """Execute optional migration/index SQL without poisoning the PostgreSQL transaction."""
    if USE_MONGO or USE_SQLITE:
        try:
            cur.execute(sql, params)
        except Exception:
            pass
        return
    try:
        cur.execute("SAVEPOINT _earnpk_sp")
        if params is not None:
            cur.execute(sql, params)
        else:
            cur.execute(sql)
        cur.execute("RELEASE SAVEPOINT _earnpk_sp")
    except Exception:
        try:
            cur.execute("ROLLBACK TO SAVEPOINT _earnpk_sp")
            cur.execute("RELEASE SAVEPOINT _earnpk_sp")
        except Exception:
            pass


def init_db():
    if USE_MONGO:
        from mongo_adapter import ensure_mongo_indexes
        ensure_mongo_indexes(_get_mongo_database())

    conn = get_db()
    cur = conn.cursor()

    # ════════════════════════════════════════════════════════
    # USERS TABLE
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id                SERIAL PRIMARY KEY,
            username          TEXT UNIQUE NOT NULL,
            email             TEXT UNIQUE NOT NULL,
            password          TEXT NOT NULL,
            balance           REAL DEFAULT 0.0,
            total_earned      REAL DEFAULT 0.0,
            tasks_completed   INTEGER DEFAULT 0,
            is_banned         BOOLEAN DEFAULT FALSE,
            referral_code     TEXT UNIQUE,
            referred_by       INTEGER,
            referral_earnings REAL DEFAULT 0.0,
            total_referrals   INTEGER DEFAULT 0,
            last_claim_at     TIMESTAMP,
            language          TEXT DEFAULT 'en',
            sound_enabled     BOOLEAN DEFAULT TRUE,
            total_deposited   REAL DEFAULT 0.0,
            total_withdrawn   REAL DEFAULT 0.0,
            total_invested    REAL DEFAULT 0.0,
            game_wins         INTEGER DEFAULT 0,
            game_losses       INTEGER DEFAULT 0,
            game_total_bet    REAL DEFAULT 0.0,
            game_total_won    REAL DEFAULT 0.0,
            last_daily_bonus  TIMESTAMP,
            bank_blocked      BOOLEAN DEFAULT FALSE,
            bank_block_reason TEXT,
            cricket_bets_count   INTEGER DEFAULT 0,
            cricket_total_bet    REAL DEFAULT 0.0,
            cricket_total_won    REAL DEFAULT 0.0,
            cricket_wins         INTEGER DEFAULT 0,
            cricket_losses       INTEGER DEFAULT 0,
            created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    safe_alters = [
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_code TEXT UNIQUE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS referred_by INTEGER",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_earnings REAL DEFAULT 0.0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS total_referrals INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_claim_at TIMESTAMP",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS language TEXT DEFAULT 'en'",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS sound_enabled BOOLEAN DEFAULT TRUE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS total_deposited REAL DEFAULT 0.0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS total_withdrawn REAL DEFAULT 0.0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS total_invested REAL DEFAULT 0.0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS game_wins INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS game_losses INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS game_total_bet REAL DEFAULT 0.0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS game_total_won REAL DEFAULT 0.0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_daily_bonus TIMESTAMP",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS bank_blocked BOOLEAN DEFAULT FALSE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS bank_block_reason TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS cricket_bets_count INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS cricket_total_bet REAL DEFAULT 0.0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS cricket_total_won REAL DEFAULT 0.0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS cricket_wins INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS cricket_losses INTEGER DEFAULT 0",
    ]
    for q in safe_alters:
        _exec_safe(cur, q)

    # ════════════════════════════════════════════════════════
    # TASKS TABLE
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS tasks (
            id         SERIAL PRIMARY KEY,
            user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            mobile     TEXT NOT NULL,
            status     TEXT DEFAULT 'completed',
            earned     REAL DEFAULT 0.0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ════════════════════════════════════════════════════════
    # WITHDRAWALS TABLE
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS withdrawals (
            id          SERIAL PRIMARY KEY,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            amount      REAL NOT NULL,
            method      TEXT DEFAULT 'bank',
            upi_id      TEXT,
            bank_name   TEXT,
            bank_acc    TEXT,
            ifsc_code   TEXT,
            holder_name TEXT,
            mobile      TEXT,
            status      TEXT DEFAULT 'pending',
            created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ════════════════════════════════════════════════════════
    # USER CREDENTIALS
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_credentials (
            id          SERIAL PRIMARY KEY,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            mobile      TEXT,
            gmail       TEXT,
            bank_name   TEXT,
            bank_acc    TEXT,
            ifsc_code   TEXT,
            upi_id      TEXT,
            actual_name TEXT,
            notes       TEXT,
            updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ════════════════════════════════════════════════════════
    # ADMIN SETTINGS
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS admin_settings (
            id    SERIAL PRIMARY KEY,
            key   TEXT UNIQUE NOT NULL,
            value TEXT NOT NULL
        )
    """)

    # ════════════════════════════════════════════════════════
    # REFERRAL TRANSACTIONS
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS referral_transactions (
            id          SERIAL PRIMARY KEY,
            referrer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            referred_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            type        TEXT NOT NULL,
            amount      REAL NOT NULL,
            task_id     INTEGER,
            created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ════════════════════════════════════════════════════════
    # DAILY CLAIMS
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_claims (
            id         SERIAL PRIMARY KEY,
            user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            amount     REAL NOT NULL,
            numbers    INTEGER NOT NULL,
            claimed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ════════════════════════════════════════════════════════
    # BANK ACCOUNTS LOCKED
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS bank_accounts_locked (
            id          SERIAL PRIMARY KEY,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            bank_acc    TEXT NOT NULL,
            ifsc_code   TEXT NOT NULL,
            holder_name TEXT,
            bank_name   TEXT,
            is_blocked  BOOLEAN DEFAULT FALSE,
            block_reason TEXT,
            blocked_at  TIMESTAMP,
            created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(bank_acc, ifsc_code)
        )
    """)

    # ════════════════════════════════════════════════════════
    # BLOCKED BANK CARDS LOG
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS blocked_bank_cards (
            id              SERIAL PRIMARY KEY,
            user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            bank_acc        TEXT,
            ifsc_code       TEXT,
            reason          TEXT NOT NULL,
            reason_category TEXT,
            blocked_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            unblocked_at    TIMESTAMP,
            is_active       BOOLEAN DEFAULT TRUE
        )
    """)

    # ════════════════════════════════════════════════════════
    # DEPOSITS
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS deposits (
            id              SERIAL PRIMARY KEY,
            user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            amount          REAL NOT NULL,
            utr_number      TEXT,
            screenshot_url  TEXT,
            payment_method  TEXT DEFAULT 'upi',
            status          TEXT DEFAULT 'pending',
            admin_note      TEXT,
            depositor_name  TEXT,
            depositor_mobile TEXT,
            created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            approved_at     TIMESTAMP
        )
    """)
    
    try:
        cur.execute("ALTER TABLE deposits ADD COLUMN IF NOT EXISTS depositor_name TEXT")
        cur.execute("ALTER TABLE deposits ADD COLUMN IF NOT EXISTS depositor_mobile TEXT")
    except Exception:
        pass

    # ════════════════════════════════════════════════════════
    # COLOR GAME ROUNDS
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS color_rounds (
            id             SERIAL PRIMARY KEY,
            round_number   BIGINT UNIQUE NOT NULL,
            mode           TEXT DEFAULT 'fast',
            winning_color  TEXT,
            total_bets     REAL DEFAULT 0.0,
            total_payout   REAL DEFAULT 0.0,
            bets_red       REAL DEFAULT 0.0,
            bets_green     REAL DEFAULT 0.0,
            bets_violet    REAL DEFAULT 0.0,
            status         TEXT DEFAULT 'open',
            starts_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            ends_at        TIMESTAMP,
            settled_at     TIMESTAMP
        )
    """)

    # ════════════════════════════════════════════════════════
    # COLOR GAME BETS
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS color_bets (
            id            SERIAL PRIMARY KEY,
            user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            round_id      INTEGER NOT NULL REFERENCES color_rounds(id) ON DELETE CASCADE,
            round_number  BIGINT NOT NULL,
            color         TEXT NOT NULL,
            amount        REAL NOT NULL,
            multiplier    REAL NOT NULL,
            potential_win REAL NOT NULL,
            actual_win    REAL DEFAULT 0.0,
            status        TEXT DEFAULT 'pending',
            is_bonus      BOOLEAN DEFAULT FALSE,
            created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ════════════════════════════════════════════════════════
    # CRICKET MATCHES (Cached from Cricbuzz API)
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS cricket_matches (
            id                SERIAL PRIMARY KEY,
            match_id          TEXT UNIQUE NOT NULL,
            series_name       TEXT,
            match_desc        TEXT,
            match_format      TEXT,
            team1_name        TEXT,
            team1_short       TEXT,
            team1_flag        TEXT,
            team1_score       TEXT DEFAULT '',
            team1_wickets     TEXT DEFAULT '',
            team1_overs       TEXT DEFAULT '',
            team2_name        TEXT,
            team2_short       TEXT,
            team2_flag        TEXT,
            team2_score       TEXT DEFAULT '',
            team2_wickets     TEXT DEFAULT '',
            team2_overs       TEXT DEFAULT '',
            status            TEXT DEFAULT 'upcoming',
            state             TEXT,
            status_text       TEXT,
            venue             TEXT,
            toss_winner       TEXT,
            match_winner      TEXT,
            start_time        BIGINT DEFAULT 0,
            last_updated      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            is_bettable       BOOLEAN DEFAULT TRUE,
            created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ════════════════════════════════════════════════════════
    # CRICKET BETS
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS cricket_bets (
            id                SERIAL PRIMARY KEY,
            user_id           INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            match_id          TEXT NOT NULL,
            match_desc        TEXT,
            team1             TEXT,
            team2             TEXT,
            market_type       TEXT NOT NULL,
            selection         TEXT NOT NULL,
            selection_label   TEXT,
            amount            REAL NOT NULL,
            odds              REAL NOT NULL,
            potential_win     REAL NOT NULL,
            actual_win        REAL DEFAULT 0.0,
            status            TEXT DEFAULT 'pending',
            result            TEXT,
            placed_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            settled_at        TIMESTAMP
        )
    """)

    # ════════════════════════════════════════════════════════
    # CRICKET MARKET EXPOSURE
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS cricket_exposure (
            id                SERIAL PRIMARY KEY,
            match_id          TEXT NOT NULL,
            market_type       TEXT NOT NULL,
            selection         TEXT NOT NULL,
            total_bets        REAL DEFAULT 0.0,
            total_exposure    REAL DEFAULT 0.0,
            bet_count         INTEGER DEFAULT 0,
            is_suspended      BOOLEAN DEFAULT FALSE,
            updated_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(match_id, market_type, selection)
        )
    """)

    # ════════════════════════════════════════════════════════
    # USER ACTIVITY LOG (Tracks every user action)
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_activity_log (
            id            SERIAL PRIMARY KEY,
            user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            activity_type TEXT NOT NULL,
            description   TEXT,
            amount        REAL DEFAULT 0.0,
            balance_before REAL DEFAULT 0.0,
            balance_after REAL DEFAULT 0.0,
            reference_id  TEXT,
            metadata      TEXT,
            ip_address    TEXT,
            created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ════════════════════════════════════════════════════════
    # LIVE WINNER TICKER
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS winner_ticker (
            id          SERIAL PRIMARY KEY,
            username    TEXT NOT NULL,
            amount      REAL NOT NULL,
            game_type   TEXT DEFAULT 'color',
            is_fake     BOOLEAN DEFAULT FALSE,
            created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ════════════════════════════════════════════════════════
    # DAILY BONUSES
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_bonuses (
            id          SERIAL PRIMARY KEY,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            bonus_type  TEXT NOT NULL,
            amount      REAL NOT NULL,
            claimed_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ════════════════════════════════════════════════════════
    # LOSS RECOVERY
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS loss_recovery (
            id              SERIAL PRIMARY KEY,
            user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            loss_amount     REAL NOT NULL,
            cashback_amount REAL NOT NULL,
            date            DATE NOT NULL,
            claimed         BOOLEAN DEFAULT FALSE,
            created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ════════════════════════════════════════════════════════
    # FREE PREDICTIONS (Color Game daily lucky color)
    # ════════════════════════════════════════════════════════
    cur.execute("""
        CREATE TABLE IF NOT EXISTS free_predictions (
            id              SERIAL PRIMARY KEY,
            user_id         INTEGER REFERENCES users(id) ON DELETE CASCADE,
            predicted_color TEXT NOT NULL,
            claimed_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ════════════════════════════════════════════════════════
    # PERFORMANCE INDEXES
    # ════════════════════════════════════════════════════════
    performance_indexes = [
        "CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)",
        "CREATE INDEX IF NOT EXISTS idx_users_username ON users(username)",
        "CREATE INDEX IF NOT EXISTS idx_users_referral_code ON users(referral_code)",
        "CREATE INDEX IF NOT EXISTS idx_users_referred_by ON users(referred_by)",
        "CREATE INDEX IF NOT EXISTS idx_tasks_user_id ON tasks(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_tasks_mobile ON tasks(mobile)",
        "CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_withdrawals_user_id ON withdrawals(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_withdrawals_status ON withdrawals(status)",
        "CREATE INDEX IF NOT EXISTS idx_referral_txns_referrer ON referral_transactions(referrer_id)",
        "CREATE INDEX IF NOT EXISTS idx_color_bets_user ON color_bets(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_color_bets_round ON color_bets(round_id)",
        "CREATE INDEX IF NOT EXISTS idx_color_bets_created ON color_bets(created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_color_rounds_mode_status ON color_rounds(mode, status)",
        "CREATE INDEX IF NOT EXISTS idx_deposits_user ON deposits(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_deposits_status ON deposits(status)",
        "CREATE INDEX IF NOT EXISTS idx_cricket_matches_status ON cricket_matches(status)",
        "CREATE INDEX IF NOT EXISTS idx_cricket_matches_match_id ON cricket_matches(match_id)",
        "CREATE INDEX IF NOT EXISTS idx_cricket_matches_updated ON cricket_matches(last_updated DESC)",
        "CREATE INDEX IF NOT EXISTS idx_cricket_bets_user ON cricket_bets(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_cricket_bets_match ON cricket_bets(match_id)",
        "CREATE INDEX IF NOT EXISTS idx_cricket_bets_status ON cricket_bets(status)",
        "CREATE INDEX IF NOT EXISTS idx_cricket_bets_placed ON cricket_bets(placed_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_cricket_exposure_match ON cricket_exposure(match_id)",
        "CREATE INDEX IF NOT EXISTS idx_activity_user ON user_activity_log(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_activity_type ON user_activity_log(activity_type)",
        "CREATE INDEX IF NOT EXISTS idx_activity_created ON user_activity_log(created_at DESC)",
    ]
    for idx in performance_indexes:
        _exec_safe(cur, idx)

    # ════════════════════════════════════════════════════════
    # DEFAULT SETTINGS
    # ════════════════════════════════════════════════════════
    defaults = [
        ('task_reward',              '20'),
        ('task_reward_forgot',       '10'),
        ('min_withdrawal',           '120'),
        ('referral_code',            ''),
        ('maintenance_mode',         'false'),
        ('admin_password',           os.getenv('ADMIN_PASSWORD', 'admin123')),
        ('task_account_password',    'quantum'),
        ('withdraw_password',        'quantum123'),
        ('app_name',                 'EarnPK Pro'),
        ('announcement',             ''),
        ('bank_holder_name',         'Amreesh Kumar'),
        ('bank_upi_id',              'amreeshkumar@paytm'),
        ('bank_name',                'SBI'),
        ('bank_acc_number',          '1234567890'),
        ('bank_ifsc_code',           'SBIN0001234'),
        ('bank_email',               'amreesh@gmail.com'),
        ('bank_type',                '3'),
        ('referral_signup_bonus',    '10'),
        ('referral_commission_pct',  '10'),
        ('referral_enabled',         'true'),
        ('daily_reward_rate',        '1'),
        ('daily_reward_enabled',     'true'),
        ('support_telegram',         'https://t.me/yourusername'),
        ('color_game_enabled',       'false'),
        ('deposit_enabled',          'false'),
        ('bank_only_withdrawal',     'true'),
        ('one_bank_per_user',        'true'),
        ('color_game_min_bet',       '10'),
        ('color_game_max_bet',       '5000'),
        ('color_game_house_edge',    '30'),
        ('color_game_lucky_round',   '5'),
        ('color_game_fast_seconds',  '60'),
        ('color_game_slow_seconds',  '180'),
        ('deposit_min_amount',       '100'),
        ('deposit_max_amount',       '50000'),
        ('deposit_upi_id',           'yourname@paytm'),
        ('deposit_upi_name',         'Your Name'),
        ('deposit_qr_image',         ''),
        ('daily_login_bonus',        '5'),
        ('loss_recovery_500',        '100'),
        ('loss_recovery_1000',       '250'),
        ('loss_recovery_5000',       '1000'),
        ('streak_loss_3',            '20'),
        ('streak_loss_5',            '50'),
        ('streak_loss_10',           '100'),
        ('ticker_enabled',           'true'),
        ('ticker_fake_winners',      'true'),
        ('withdrawal_referral_required', 'true'),
        ('withdrawal_tier_500',      '2'),
        ('withdrawal_tier_1000',     '3'),
        ('withdrawal_tier_2000',     '5'),
        ('withdrawal_tier_3000',     '7'),
        ('withdrawal_tier_5000',     '10'),
        # ═══ CRICKET SETTINGS ═══
        ('cricket_enabled',              'false'),
        ('cricket_api_key',              os.getenv('CRICKET_API_KEY', '')),
        ('cricket_house_margin',         '12'),
        ('cricket_min_bet',              '10'),
        ('cricket_max_bet',              '5000'),
        ('cricket_max_bet_per_match',    '10000'),
        ('cricket_max_exposure_per_market', '100000'),
        ('cricket_max_daily_win_user',   '50000'),
        ('cricket_new_user_boost',       'true'),
        ('cricket_vip_penalty',          'true'),
        ('cricket_auto_suspend',         'true'),
        ('cricket_refresh_seconds',      '30'),
        ('cricket_bet_cutoff_seconds',   '10'),
        ('cricket_match_winner_enabled', 'true'),
        ('cricket_toss_winner_enabled',  'true'),
        ('cricket_min_odds',             '1.30'),
        ('cricket_max_odds',             '15.00'),
        ('cricket_use_simulation',       'true'),
    ]
    
    for k, v in defaults:
        _exec_safe(
            cur,
            'INSERT INTO admin_settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO NOTHING',
            (k, v)
        )

    conn.commit()
    cur.close()
    conn.close()


# ════════════════════════════════════════════════════════
# IST TIMEZONE HELPERS
# ════════════════════════════════════════════════════════
IST_OFFSET = datetime.timedelta(hours=5, minutes=30)

def utc_to_ist(dt):
    if dt is None:
        return None
    if hasattr(dt, 'tzinfo') and dt.tzinfo:
        dt = dt.replace(tzinfo=None)
    return dt + IST_OFFSET

def now_ist():
    return datetime.datetime.utcnow() + IST_OFFSET

def format_ist(dt):
    if dt is None:
        return 'N/A'
    ist = utc_to_ist(dt)
    return ist.strftime('%d %b %Y %H:%M') + ' IST'


# ════════════════════════════════════════════════════════
# REFERRAL CODE HELPERS
# ════════════════════════════════════════════════════════

def generate_referral_code(username):
    prefix = 'EPK'
    chars = string.ascii_uppercase + string.digits
    suffix = ''.join(random.choices(chars, k=6))
    return f"{prefix}-{suffix}"


def ensure_referral_code(user_id, username):
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute('SELECT referral_code FROM users WHERE id = %s', (user_id,))
        row = cur.fetchone()
        if row and row['referral_code']:
            return row['referral_code']

        code = None
        for _ in range(20):
            candidate = generate_referral_code(username)
            cur.execute('SELECT id FROM users WHERE referral_code = %s', (candidate,))
            if not cur.fetchone():
                code = candidate
                break

        if not code:
            code = f"EPK-{user_id:06d}"

        cur.execute('UPDATE users SET referral_code = %s WHERE id = %s', (code, user_id))
        conn.commit()
        return code
    finally:
        cur.close()
        conn.close()


# ════════════════════════════════════════════════════════
# REFERRAL HELPERS
# ════════════════════════════════════════════════════════

def process_referral_signup(new_user_id, referral_code):
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT value FROM admin_settings WHERE key = 'referral_enabled'")
        row = cur.fetchone()
        enabled = (row['value'].lower() == 'true') if row else True
        if not enabled:
            return False

        cur.execute('SELECT id FROM users WHERE referral_code = %s',
                    (referral_code.strip().upper(),))
        referrer = cur.fetchone()
        if not referrer:
            return False

        referrer_id = referrer['id']
        if referrer_id == new_user_id:
            return False

        cur.execute('SELECT referred_by FROM users WHERE id = %s', (new_user_id,))
        u = cur.fetchone()
        if u and u['referred_by']:
            return False

        cur.execute("SELECT value FROM admin_settings WHERE key = 'referral_signup_bonus'")
        row = cur.fetchone()
        bonus = float(row['value']) if row else 10.0

        cur.execute('UPDATE users SET referred_by = %s WHERE id = %s',
                    (referrer_id, new_user_id))
        
        cur.execute(
            'UPDATE users SET balance = balance + %s, '
            'total_earned = total_earned + %s WHERE id = %s',
            (bonus, bonus, new_user_id)
        )
        
        cur.execute(
            'UPDATE users SET balance = balance + %s, '
            'total_earned = total_earned + %s, '
            'referral_earnings = referral_earnings + %s, '
            'total_referrals = total_referrals + 1 WHERE id = %s',
            (bonus, bonus, bonus, referrer_id)
        )
        
        cur.execute(
            'INSERT INTO referral_transactions '
            '(referrer_id, referred_id, type, amount) VALUES (%s,%s,%s,%s)',
            (referrer_id, new_user_id, 'signup_bonus_new_user', bonus)
        )
        cur.execute(
            'INSERT INTO referral_transactions '
            '(referrer_id, referred_id, type, amount) VALUES (%s,%s,%s,%s)',
            (referrer_id, new_user_id, 'signup_bonus_referrer', bonus)
        )

        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        cur.close()
        conn.close()


def process_referral_commission(task_id, task_user_id, task_earned):
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT value FROM admin_settings WHERE key = 'referral_enabled'")
        row = cur.fetchone()
        enabled = (row['value'].lower() == 'true') if row else True
        if not enabled:
            return False

        cur.execute('SELECT referred_by FROM users WHERE id = %s', (task_user_id,))
        user = cur.fetchone()
        if not user or not user['referred_by']:
            return False

        referrer_id = user['referred_by']

        cur.execute("SELECT value FROM admin_settings WHERE key = 'referral_commission_pct'")
        row = cur.fetchone()
        commission = float(row['value']) if row else 10.0

        comm_amount = round(task_earned * commission / 100, 2)
        if comm_amount > 0:
            cur.execute(
                'UPDATE users SET balance = balance + %s, '
                'total_earned = total_earned + %s, '
                'referral_earnings = referral_earnings + %s WHERE id = %s',
                (comm_amount, comm_amount, comm_amount, referrer_id)
            )
            cur.execute(
                'INSERT INTO referral_transactions '
                '(referrer_id, referred_id, type, amount, task_id) '
                'VALUES (%s,%s,%s,%s,%s)',
                (referrer_id, task_user_id, 'task_commission', comm_amount, task_id)
            )

        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        cur.close()
        conn.close()


# ════════════════════════════════════════════════════════
# DAILY CLAIM HELPERS
# ════════════════════════════════════════════════════════

def get_daily_claim_info(user_id):
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT value FROM admin_settings WHERE key = 'daily_reward_enabled'")
        row = cur.fetchone()
        enabled = (row['value'].lower() == 'true') if row else True

        if not enabled:
            return {
                'enabled': False, 'total_numbers': 0, 'daily_rate': 0,
                'claimable': 0, 'can_claim': False, 'next_claim_secs': 0,
                'last_claim_at': None,
            }

        cur.execute("SELECT value FROM admin_settings WHERE key = 'daily_reward_rate'")
        row = cur.fetchone()
        daily_rate = float(row['value']) if row else 1.0

        cur.execute('SELECT tasks_completed, last_claim_at FROM users WHERE id = %s', (user_id,))
        user = cur.fetchone()
        if not user:
            return {
                'enabled': True, 'total_numbers': 0, 'daily_rate': daily_rate,
                'claimable': 0, 'can_claim': False, 'next_claim_secs': 86400,
                'last_claim_at': None,
            }

        total_numbers = user['tasks_completed'] or 0
        last_claim_at = user['last_claim_at']
        claimable = round(total_numbers * daily_rate, 2)

        now = datetime.datetime.utcnow()

        if last_claim_at is None:
            can_claim = total_numbers > 0
            next_claim_secs = 0
        else:
            if hasattr(last_claim_at, 'tzinfo') and last_claim_at.tzinfo:
                last_claim_at = last_claim_at.replace(tzinfo=None)
            diff = now - last_claim_at
            secs_passed = diff.total_seconds()
            secs_in_day = 86400
            can_claim = secs_passed >= secs_in_day
            next_claim_secs = max(0, int(secs_in_day - secs_passed))

        return {
            'enabled': True, 'total_numbers': total_numbers, 'daily_rate': daily_rate,
            'claimable': claimable, 'can_claim': can_claim and total_numbers > 0,
            'next_claim_secs': next_claim_secs, 'last_claim_at': last_claim_at,
        }
    finally:
        cur.close()
        conn.close()


def process_daily_claim(user_id):
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT value FROM admin_settings WHERE key = 'daily_reward_enabled'")
        row = cur.fetchone()
        enabled = (row['value'].lower() == 'true') if row else True
        if not enabled:
            return {'success': False, 'message': 'Daily rewards are disabled'}

        cur.execute("SELECT value FROM admin_settings WHERE key = 'daily_reward_rate'")
        row = cur.fetchone()
        daily_rate = float(row['value']) if row else 1.0

        cur.execute('SELECT tasks_completed, last_claim_at FROM users WHERE id = %s', (user_id,))
        user = cur.fetchone()
        if not user:
            return {'success': False, 'message': 'User not found'}

        total_numbers = user['tasks_completed'] or 0
        last_claim_at = user['last_claim_at']

        if total_numbers == 0:
            return {'success': False, 'message': 'Complete tasks first to earn daily rewards'}

        now = datetime.datetime.utcnow()
        if last_claim_at is not None:
            if hasattr(last_claim_at, 'tzinfo') and last_claim_at.tzinfo:
                last_claim_at = last_claim_at.replace(tzinfo=None)
            diff = now - last_claim_at
            secs_passed = diff.total_seconds()
            if secs_passed < 86400:
                remaining = int(86400 - secs_passed)
                hours = remaining // 3600
                minutes = (remaining % 3600) // 60
                return {'success': False, 'message': f'Next claim in {hours}h {minutes}m'}

        amount = round(total_numbers * daily_rate, 2)
        if amount <= 0:
            return {'success': False, 'message': 'Nothing to claim'}

        cur.execute(
            'UPDATE users SET balance = balance + %s, '
            'total_earned = total_earned + %s, '
            'last_claim_at = %s WHERE id = %s',
            (amount, amount, now, user_id)
        )
        cur.execute(
            'INSERT INTO daily_claims (user_id, amount, numbers) VALUES (%s, %s, %s)',
            (user_id, amount, total_numbers)
        )

        conn.commit()
        return {
            'success': True, 'amount': amount, 'numbers': total_numbers,
            'message': f'₹{amount:.2f} claimed successfully!'
        }
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        cur.close()
        conn.close()


# ════════════════════════════════════════════════════════
# BANK CARD VALIDATION
# ════════════════════════════════════════════════════════

def is_bank_account_used(bank_acc, ifsc_code, exclude_user_id=None):
    conn = get_db()
    cur = conn.cursor()
    try:
        if exclude_user_id:
            cur.execute(
                'SELECT user_id FROM bank_accounts_locked '
                'WHERE bank_acc = %s AND ifsc_code = %s AND user_id != %s',
                (bank_acc, ifsc_code, exclude_user_id)
            )
        else:
            cur.execute(
                'SELECT user_id FROM bank_accounts_locked '
                'WHERE bank_acc = %s AND ifsc_code = %s',
                (bank_acc, ifsc_code)
            )
        return cur.fetchone() is not None
    finally:
        cur.close()
        conn.close()


def lock_bank_account(user_id, bank_acc, ifsc_code, holder_name='', bank_name=''):
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(
            'INSERT INTO bank_accounts_locked '
            '(user_id, bank_acc, ifsc_code, holder_name, bank_name) '
            'VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING',
            (user_id, bank_acc, ifsc_code, holder_name, bank_name)
        )
        conn.commit()
        return True
    except Exception:
        return False
    finally:
        cur.close()
        conn.close()


def is_bank_blocked(bank_acc, ifsc_code):
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(
            'SELECT is_blocked, block_reason FROM bank_accounts_locked '
            'WHERE bank_acc = %s AND ifsc_code = %s',
            (bank_acc, ifsc_code)
        )
        row = cur.fetchone()
        if row and row['is_blocked']:
            return True, row['block_reason']
        return False, None
    finally:
        cur.close()
        conn.close()


# ════════════════════════════════════════════════════════
# WITHDRAWAL REFERRAL CHECK
# ════════════════════════════════════════════════════════

def check_withdrawal_eligibility(user_id, withdraw_amount):
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT value FROM admin_settings WHERE key = 'withdrawal_referral_required'")
        row = cur.fetchone()
        if not row or row['value'].lower() != 'true':
            return True, 0, 0, ''

        cur.execute(
            'SELECT total_withdrawn, total_referrals FROM users WHERE id = %s',
            (user_id,)
        )
        user = cur.fetchone()
        if not user:
            return False, 0, 0, 'User not found'

        total_withdrawn = float(user['total_withdrawn'] or 0)
        current_referrals = int(user['total_referrals'] or 0)
        
        new_total = total_withdrawn + withdraw_amount

        tiers_query = """
            SELECT key, value FROM admin_settings 
            WHERE key IN (
                'withdrawal_tier_500', 'withdrawal_tier_1000',
                'withdrawal_tier_2000', 'withdrawal_tier_3000',
                'withdrawal_tier_5000'
            )
        """
        cur.execute(tiers_query)
        tiers = {row['key']: int(row['value']) for row in cur.fetchall()}

        required = 0
        tier_name = ''
        
        if new_total > 5000:
            required = tiers.get('withdrawal_tier_5000', 10)
            tier_name = '₹5000+'
        elif new_total > 3000:
            required = tiers.get('withdrawal_tier_3000', 7)
            tier_name = '₹3001-₹5000'
        elif new_total > 2000:
            required = tiers.get('withdrawal_tier_2000', 5)
            tier_name = '₹2001-₹3000'
        elif new_total > 1000:
            required = tiers.get('withdrawal_tier_1000', 3)
            tier_name = '₹1001-₹2000'
        elif new_total > 500:
            required = tiers.get('withdrawal_tier_500', 2)
            tier_name = '₹501-₹1000'
        else:
            return True, 0, current_referrals, ''

        if current_referrals >= required:
            return True, required, current_referrals, ''
        
        needed = required - current_referrals
        message = f'You need {needed} more referrals. Total withdrawal: ₹{new_total:.0f} (Tier: {tier_name}) requires {required} referrals. You have {current_referrals}.'
        return False, required, current_referrals, message

    finally:
        cur.close()
        conn.close()


# ════════════════════════════════════════════════════════
# USER ACTIVITY LOGGER
# ════════════════════════════════════════════════════════

def log_activity(user_id, activity_type, description='', amount=0.0, 
                 balance_before=None, balance_after=None, reference_id=None, 
                 metadata=None, ip_address=None):
    """Log every user activity for complete history tracking"""
    try:
        conn = get_db()
        cur = conn.cursor()
        try:
            if balance_before is None or balance_after is None:
                cur.execute('SELECT balance FROM users WHERE id=%s', (user_id,))
                row = cur.fetchone()
                current = float(row['balance']) if row else 0.0
                if balance_before is None:
                    balance_before = current
                if balance_after is None:
                    balance_after = current
            
            cur.execute('''
                INSERT INTO user_activity_log 
                (user_id, activity_type, description, amount, 
                 balance_before, balance_after, reference_id, metadata, ip_address)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ''', (user_id, activity_type, description, amount,
                  balance_before, balance_after, str(reference_id) if reference_id else None,
                  metadata, ip_address))
            conn.commit()
        finally:
            cur.close()
            conn.close()
        return True
    except Exception as e:
        print(f"log_activity error: {e}")
        return False


def get_user_activity(user_id, limit=100, activity_type=None):
    """Get user's activity history"""
    conn = get_db()
    cur = conn.cursor()
    try:
        if activity_type and activity_type != 'all':
            cur.execute('''
                SELECT * FROM user_activity_log 
                WHERE user_id = %s AND activity_type = %s
                ORDER BY created_at DESC LIMIT %s
            ''', (user_id, activity_type, limit))
        else:
            cur.execute('''
                SELECT * FROM user_activity_log 
                WHERE user_id = %s
                ORDER BY created_at DESC LIMIT %s
            ''', (user_id, limit))
        return [dict(r) for r in cur.fetchall()]
    finally:
        cur.close()
        conn.close()
