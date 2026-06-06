import psycopg2
from psycopg2.extras import RealDictCursor
import os

DATABASE_URL = os.getenv('DATABASE_URL')

def get_db():
    return psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)

def init_db():
    conn = get_db()
    cur = conn.cursor()

    # ── USERS ─────────────────────────────────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id               SERIAL PRIMARY KEY,
            username         TEXT UNIQUE NOT NULL,
            email            TEXT UNIQUE NOT NULL,
            password         TEXT NOT NULL,
            balance          REAL DEFAULT 0.0,
            total_earned     REAL DEFAULT 0.0,
            tasks_completed  INTEGER DEFAULT 0,
            is_banned        BOOLEAN DEFAULT FALSE,
            referral_code    TEXT UNIQUE,
            referred_by      INTEGER,
            referral_earnings REAL DEFAULT 0.0,
            total_referrals  INTEGER DEFAULT 0,
            created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Add missing columns safely (for existing databases)
    safe_alters = [
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_code TEXT UNIQUE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS referred_by INTEGER",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_earnings REAL DEFAULT 0.0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS total_referrals INTEGER DEFAULT 0",
    ]
    for q in safe_alters:
        try:
            cur.execute(q)
        except Exception:
            pass

    # ── TASKS ─────────────────────────────────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS tasks (
            id          SERIAL PRIMARY KEY,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            mobile      TEXT NOT NULL,
            status      TEXT DEFAULT 'completed',
            earned      REAL DEFAULT 0.0,
            created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ── WITHDRAWALS ───────────────────────────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS withdrawals (
            id           SERIAL PRIMARY KEY,
            user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            amount       REAL NOT NULL,
            method       TEXT DEFAULT 'upi',
            upi_id       TEXT,
            bank_name    TEXT,
            bank_acc     TEXT,
            ifsc_code    TEXT,
            holder_name  TEXT,
            mobile       TEXT,
            status       TEXT DEFAULT 'pending',
            created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ── USER CREDENTIALS ──────────────────────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_credentials (
            id           SERIAL PRIMARY KEY,
            user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            mobile       TEXT,
            gmail        TEXT,
            bank_name    TEXT,
            bank_acc     TEXT,
            ifsc_code    TEXT,
            upi_id       TEXT,
            actual_name  TEXT,
            notes        TEXT,
            updated_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ── ADMIN SETTINGS ────────────────────────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS admin_settings (
            id    SERIAL PRIMARY KEY,
            key   TEXT UNIQUE NOT NULL,
            value TEXT NOT NULL
        )
    """)

    # ── REFERRAL TRANSACTIONS ─────────────────────────────────────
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

    # ── DEFAULT SETTINGS ──────────────────────────────────────────
    defaults = [
        ('task_reward',             '20'),
        ('min_withdrawal',          '120'),
        ('referral_code',           ''),
        ('maintenance_mode',        'false'),
        ('admin_password',          'admin123'),
        ('task_account_password',   'quantum'),
        ('withdraw_password',       'quantum123'),
        ('app_name',                'EarnPK Pro'),
        ('announcement',            ''),
        ('bank_holder_name',        'Amreesh Kumar'),
        ('bank_upi_id',             'amreeshkumar@paytm'),
        ('bank_name',               'SBI'),
        ('bank_acc_number',         '1234567890'),
        ('bank_ifsc_code',          'SBIN0001234'),
        ('bank_email',              'amreesh@gmail.com'),
        ('bank_type',               '3'),
        ('referral_signup_bonus',   '10'),
        ('referral_commission_pct', '10'),
        ('referral_enabled',        'true'),
    ]
    for k, v in defaults:
        try:
            cur.execute(
                'INSERT INTO admin_settings (key, value) VALUES (%s, %s) '
                'ON CONFLICT (key) DO NOTHING',
                (k, v)
            )
        except Exception:
            pass

    conn.commit()
    cur.close()
    conn.close()


# ── REFERRAL HELPERS ──────────────────────────────────────────────
import random
import string

def generate_referral_code(username):
    """Generate a unique referral code like EPK-AB12CD"""
    prefix = 'EPK'
    chars  = string.ascii_uppercase + string.digits
    suffix = ''.join(random.choices(chars, k=6))
    return f"{prefix}-{suffix}"


def ensure_referral_code(user_id, username):
    """
    Make sure a user has a referral code.
    Called after registration so every user gets one.
    """
    conn = get_db()
    cur  = conn.cursor()
    try:
        cur.execute('SELECT referral_code FROM users WHERE id = %s', (user_id,))
        row = cur.fetchone()
        if row and row['referral_code']:
            return row['referral_code']

        # Generate a unique code
        for _ in range(10):
            code = generate_referral_code(username)
            cur.execute('SELECT id FROM users WHERE referral_code = %s', (code,))
            if not cur.fetchone():
                break

        cur.execute(
            'UPDATE users SET referral_code = %s WHERE id = %s',
            (code, user_id)
        )
        conn.commit()
        return code
    finally:
        cur.close()
        conn.close()


def process_referral_signup(new_user_id, referral_code):
    """
    Called when a new user registers with a referral code.
    - Give signup bonus to both referrer and new user
    - Record referral relationship
    Returns True if processed, False if code invalid
    """
    conn = get_db()
    cur  = conn.cursor()
    try:
        # Find referrer
        cur.execute(
            'SELECT id, username FROM users WHERE referral_code = %s',
            (referral_code.strip().upper(),)
        )
        referrer = cur.fetchone()
        if not referrer:
            return False

        referrer_id = referrer['id']

        # Prevent self-referral
        if referrer_id == new_user_id:
            return False

        # Get bonus amount from settings
        cur.execute(
            "SELECT value FROM admin_settings WHERE key = 'referral_signup_bonus'"
        )
        row    = cur.fetchone()
        bonus  = float(row['value']) if row else 10.0

        cur.execute(
            "SELECT value FROM admin_settings WHERE key = 'referral_enabled'"
        )
        row     = cur.fetchone()
        enabled = (row['value'].lower() == 'true') if row else True

        if not enabled:
            return False

        # Link new user to referrer
        cur.execute(
            'UPDATE users SET referred_by = %s WHERE id = %s',
            (referrer_id, new_user_id)
        )

        # Give bonus to new user
        cur.execute(
            'UPDATE users SET balance = balance + %s, '
            'total_earned = total_earned + %s WHERE id = %s',
            (bonus, bonus, new_user_id)
        )

        # Give bonus to referrer
        cur.execute(
            'UPDATE users SET balance = balance + %s, '
            'total_earned = total_earned + %s, '
            'referral_earnings = referral_earnings + %s, '
            'total_referrals = total_referrals + 1 WHERE id = %s',
            (bonus, bonus, bonus, referrer_id)
        )

        # Record both transactions
        cur.execute(
            'INSERT INTO referral_transactions '
            '(referrer_id, referred_id, type, amount) VALUES (%s,%s,%s,%s)',
            (referrer_id, new_user_id, 'signup_bonus_referrer', bonus)
        )
        cur.execute(
            'INSERT INTO referral_transactions '
            '(referrer_id, referred_id, type, amount) VALUES (%s,%s,%s,%s)',
            (referrer_id, new_user_id, 'signup_bonus_new_user', bonus)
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
    """
    Called after a task is completed.
    If the task user was referred by someone, give 10% commission to referrer.
    """
    conn = get_db()
    cur  = conn.cursor()
    try:
        # Check if referral enabled
        cur.execute(
            "SELECT value FROM admin_settings WHERE key = 'referral_enabled'"
        )
        row     = cur.fetchone()
        enabled = (row['value'].lower() == 'true') if row else True
        if not enabled:
            return False

        # Get commission %
        cur.execute(
            "SELECT value FROM admin_settings "
            "WHERE key = 'referral_commission_pct'"
        )
        row        = cur.fetchone()
        commission = float(row['value']) if row else 10.0

        # Find referrer of the task user
        cur.execute(
            'SELECT referred_by FROM users WHERE id = %s',
            (task_user_id,)
        )
        user = cur.fetchone()
        if not user or not user['referred_by']:
            return False

        referrer_id = user['referred_by']
        amount      = round(task_earned * commission / 100, 2)

        if amount <= 0:
            return False

        # Give commission to referrer
        cur.execute(
            'UPDATE users SET balance = balance + %s, '
            'total_earned = total_earned + %s, '
            'referral_earnings = referral_earnings + %s WHERE id = %s',
            (amount, amount, amount, referrer_id)
        )

        # Record transaction
        cur.execute(
            'INSERT INTO referral_transactions '
            '(referrer_id, referred_id, type, amount, task_id) '
            'VALUES (%s,%s,%s,%s,%s)',
            (referrer_id, task_user_id, 'task_commission', amount, task_id)
        )

        conn.commit()
        return True

    except Exception as e:
        conn.rollback()
        raise e
    finally:
        cur.close()
        conn.close()