import psycopg2
from psycopg2.extras import RealDictCursor
import os
import random
import string

DATABASE_URL = os.getenv('DATABASE_URL')

def get_db():
    return psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)

def init_db():
    conn = get_db()
    cur = conn.cursor()

    # ── USERS ─────────────────────────────────────────────────────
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
            created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Add missing columns safely for existing databases
    safe_alters = [
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_code TEXT UNIQUE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS referred_by INTEGER",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_earnings REAL DEFAULT 0.0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS total_referrals INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_claim_at TIMESTAMP",
    ]
    for q in safe_alters:
        try:
            cur.execute(q)
        except Exception:
            pass

    # ── TASKS ─────────────────────────────────────────────────────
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

    # ── WITHDRAWALS ───────────────────────────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS withdrawals (
            id          SERIAL PRIMARY KEY,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            amount      REAL NOT NULL,
            method      TEXT DEFAULT 'upi',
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

    # ── USER CREDENTIALS ──────────────────────────────────────────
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

    # ── DAILY CLAIM LOG ───────────────────────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_claims (
            id         SERIAL PRIMARY KEY,
            user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            amount     REAL NOT NULL,
            numbers    INTEGER NOT NULL,
            claimed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ── DEFAULT SETTINGS ──────────────────────────────────────────
    defaults = [
        ('task_reward',              '20'),
        ('min_withdrawal',           '120'),
        ('referral_code',            ''),
        ('maintenance_mode',         'false'),
        ('admin_password',           'admin123'),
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


# ════════════════════════════════════════════════════════
# REFERRAL CODE HELPERS
# ════════════════════════════════════════════════════════

def generate_referral_code(username):
    """Generate unique EPK-XXXXXX referral code"""
    prefix = 'EPK'
    chars  = string.ascii_uppercase + string.digits
    suffix = ''.join(random.choices(chars, k=6))
    return f"{prefix}-{suffix}"


def ensure_referral_code(user_id, username):
    """
    Make sure user has a referral code.
    Called on registration AND on every dashboard load.
    Returns the code.
    """
    conn = get_db()
    cur  = conn.cursor()
    try:
        cur.execute(
            'SELECT referral_code FROM users WHERE id = %s',
            (user_id,)
        )
        row = cur.fetchone()
        if row and row['referral_code']:
            return row['referral_code']

        # Generate unique code
        code = None
        for _ in range(20):
            candidate = generate_referral_code(username)
            cur.execute(
                'SELECT id FROM users WHERE referral_code = %s',
                (candidate,)
            )
            if not cur.fetchone():
                code = candidate
                break

        if not code:
            # Fallback using user id
            code = f"EPK-{user_id:06d}"

        cur.execute(
            'UPDATE users SET referral_code = %s WHERE id = %s',
            (code, user_id)
        )
        conn.commit()
        return code
    finally:
        cur.close()
        conn.close()


# ════════════════════════════════════════════════════════
# REFERRAL SIGNUP BONUS
# ════════════════════════════════════════════════════════

def process_referral_signup(new_user_id, referral_code):
    """
    Called when new user registers with a referral code.
    - New user gets signup bonus instantly
    - Referrer does NOT get bonus yet (gets it on friend's first task)
    - Records the referral relationship
    Returns True if processed, False if code invalid
    """
    conn = get_db()
    cur  = conn.cursor()
    try:
        # Check referral enabled
        cur.execute(
            "SELECT value FROM admin_settings WHERE key = 'referral_enabled'"
        )
        row     = cur.fetchone()
        enabled = (row['value'].lower() == 'true') if row else True
        if not enabled:
            return False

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

        # Check not already referred
        cur.execute(
            'SELECT referred_by FROM users WHERE id = %s',
            (new_user_id,)
        )
        u = cur.fetchone()
        if u and u['referred_by']:
            return False

        # Get signup bonus amount
        cur.execute(
            "SELECT value FROM admin_settings WHERE key = 'referral_signup_bonus'"
        )
        row   = cur.fetchone()
        bonus = float(row['value']) if row else 10.0

        # Link new user to referrer
        cur.execute(
            'UPDATE users SET referred_by = %s WHERE id = %s',
            (referrer_id, new_user_id)
        )

        # Give bonus ONLY to new user (referrer gets theirs on first task)
        cur.execute(
            'UPDATE users SET balance = balance + %s, '
            'total_earned = total_earned + %s WHERE id = %s',
            (bonus, bonus, new_user_id)
        )

        # Record new user bonus transaction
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


# ════════════════════════════════════════════════════════
# REFERRAL COMMISSION + FIRST TASK BONUS
# ════════════════════════════════════════════════════════

def process_referral_commission(task_id, task_user_id, task_earned):
    """
    Called after every task completion.

    If this is referred user's FIRST task:
      → Referrer gets ₹10 signup bonus (delayed)

    On EVERY task (including first):
      → Referrer gets 10% commission

    Both happen automatically, no admin approval.
    """
    conn = get_db()
    cur  = conn.cursor()
    try:
        # Check referral enabled
        cur.execute(
            "SELECT value FROM admin_settings WHERE key = 'referral_enabled'"
        )
        row     = cur.fetchone()
        enabled = (row['value'].lower() == 'true') if row else True
        if not enabled:
            return False

        # Find referrer of task user
        cur.execute(
            'SELECT referred_by, tasks_completed FROM users WHERE id = %s',
            (task_user_id,)
        )
        user = cur.fetchone()
        if not user or not user['referred_by']:
            return False

        referrer_id     = user['referred_by']
        tasks_completed = user['tasks_completed']

        # Get commission %
        cur.execute(
            "SELECT value FROM admin_settings "
            "WHERE key = 'referral_commission_pct'"
        )
        row        = cur.fetchone()
        commission = float(row['value']) if row else 10.0

        # Get signup bonus amount
        cur.execute(
            "SELECT value FROM admin_settings WHERE key = 'referral_signup_bonus'"
        )
        row   = cur.fetchone()
        bonus = float(row['value']) if row else 10.0

        total_referrer_reward = 0.0

        # ── FIRST TASK BONUS ──────────────────────────────────────
        # tasks_completed is BEFORE this task is counted
        # so if tasks_completed == 0 this IS the first task
        is_first_task = (tasks_completed == 0)

        if is_first_task:
            # Check referrer bonus not already paid
            cur.execute(
                "SELECT id FROM referral_transactions "
                "WHERE referrer_id = %s AND referred_id = %s "
                "AND type = 'signup_bonus_referrer'",
                (referrer_id, task_user_id)
            )
            already_paid = cur.fetchone()

            if not already_paid:
                # Give signup bonus to referrer
                cur.execute(
                    'UPDATE users SET balance = balance + %s, '
                    'total_earned = total_earned + %s, '
                    'referral_earnings = referral_earnings + %s, '
                    'total_referrals = total_referrals + 1 '
                    'WHERE id = %s',
                    (bonus, bonus, bonus, referrer_id)
                )
                cur.execute(
                    'INSERT INTO referral_transactions '
                    '(referrer_id, referred_id, type, amount, task_id) '
                    'VALUES (%s,%s,%s,%s,%s)',
                    (referrer_id, task_user_id,
                     'signup_bonus_referrer', bonus, task_id)
                )
                total_referrer_reward += bonus

        # ── TASK COMMISSION ───────────────────────────────────────
        comm_amount = round(task_earned * commission / 100, 2)
        if comm_amount > 0:
            cur.execute(
                'UPDATE users SET balance = balance + %s, '
                'total_earned = total_earned + %s, '
                'referral_earnings = referral_earnings + %s '
                'WHERE id = %s',
                (comm_amount, comm_amount, comm_amount, referrer_id)
            )
            cur.execute(
                'INSERT INTO referral_transactions '
                '(referrer_id, referred_id, type, amount, task_id) '
                'VALUES (%s,%s,%s,%s,%s)',
                (referrer_id, task_user_id,
                 'task_commission', comm_amount, task_id)
            )
            total_referrer_reward += comm_amount

        conn.commit()
        return total_referrer_reward > 0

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
    """
    Returns dict with:
      - total_numbers   : how many tasks this user completed
      - daily_rate      : ₹ per number per day (from settings)
      - claimable       : amount ready to claim right now
      - can_claim       : True if 24hrs have passed since last claim
      - next_claim_secs : seconds until next claim (0 if can claim now)
      - last_claim_at   : datetime of last claim (or None)
      - enabled         : whether daily reward is on
    """
    conn = get_db()
    cur  = conn.cursor()
    try:
        # Check enabled
        cur.execute(
            "SELECT value FROM admin_settings WHERE key = 'daily_reward_enabled'"
        )
        row     = cur.fetchone()
        enabled = (row['value'].lower() == 'true') if row else True

        if not enabled:
            return {
                'enabled': False,
                'total_numbers': 0,
                'daily_rate': 0,
                'claimable': 0,
                'can_claim': False,
                'next_claim_secs': 0,
                'last_claim_at': None,
            }

        # Get daily rate
        cur.execute(
            "SELECT value FROM admin_settings WHERE key = 'daily_reward_rate'"
        )
        row        = cur.fetchone()
        daily_rate = float(row['value']) if row else 1.0

        # Get user info
        cur.execute(
            'SELECT tasks_completed, last_claim_at FROM users WHERE id = %s',
            (user_id,)
        )
        user = cur.fetchone()
        if not user:
            return {
                'enabled': True,
                'total_numbers': 0,
                'daily_rate': daily_rate,
                'claimable': 0,
                'can_claim': False,
                'next_claim_secs': 86400,
                'last_claim_at': None,
            }

        total_numbers = user['tasks_completed'] or 0
        last_claim_at = user['last_claim_at']
        claimable     = round(total_numbers * daily_rate, 2)

        # Check if 24 hours have passed
        import datetime
        now = datetime.datetime.utcnow()

        if last_claim_at is None:
            # Never claimed — can claim if they have at least 1 number
            can_claim        = total_numbers > 0
            next_claim_secs  = 0
        else:
            # Make last_claim_at offset-naive if needed
            if hasattr(last_claim_at, 'tzinfo') and last_claim_at.tzinfo:
                import pytz
                last_claim_at = last_claim_at.replace(tzinfo=None)

            diff            = now - last_claim_at
            secs_passed     = diff.total_seconds()
            secs_in_day     = 86400  # 24 hours
            can_claim       = secs_passed >= secs_in_day
            next_claim_secs = max(0, int(secs_in_day - secs_passed))

        return {
            'enabled':         True,
            'total_numbers':   total_numbers,
            'daily_rate':      daily_rate,
            'claimable':       claimable,
            'can_claim':       can_claim and total_numbers > 0,
            'next_claim_secs': next_claim_secs,
            'last_claim_at':   last_claim_at,
        }

    finally:
        cur.close()
        conn.close()


def process_daily_claim(user_id):
    """
    Process daily claim for user.
    Returns dict with success, amount claimed, message.
    """
    conn = get_db()
    cur  = conn.cursor()
    try:
        import datetime

        # Check enabled
        cur.execute(
            "SELECT value FROM admin_settings WHERE key = 'daily_reward_enabled'"
        )
        row     = cur.fetchone()
        enabled = (row['value'].lower() == 'true') if row else True
        if not enabled:
            return {'success': False, 'message': 'Daily rewards are disabled'}

        # Get daily rate
        cur.execute(
            "SELECT value FROM admin_settings WHERE key = 'daily_reward_rate'"
        )
        row        = cur.fetchone()
        daily_rate = float(row['value']) if row else 1.0

        # Get user info
        cur.execute(
            'SELECT tasks_completed, last_claim_at FROM users WHERE id = %s',
            (user_id,)
        )
        user = cur.fetchone()
        if not user:
            return {'success': False, 'message': 'User not found'}

        total_numbers = user['tasks_completed'] or 0
        last_claim_at = user['last_claim_at']

        if total_numbers == 0:
            return {
                'success': False,
                'message': 'Complete tasks first to earn daily rewards'
            }

        # Check 24 hours
        now = datetime.datetime.utcnow()
        if last_claim_at is not None:
            if hasattr(last_claim_at, 'tzinfo') and last_claim_at.tzinfo:
                last_claim_at = last_claim_at.replace(tzinfo=None)
            diff        = now - last_claim_at
            secs_passed = diff.total_seconds()
            if secs_passed < 86400:
                remaining = int(86400 - secs_passed)
                hours     = remaining // 3600
                minutes   = (remaining % 3600) // 60
                return {
                    'success': False,
                    'message': f'Next claim in {hours}h {minutes}m'
                }

        # Calculate amount
        amount = round(total_numbers * daily_rate, 2)
        if amount <= 0:
            return {'success': False, 'message': 'Nothing to claim'}

        # Add to balance
        cur.execute(
            'UPDATE users SET balance = balance + %s, '
            'total_earned = total_earned + %s, '
            'last_claim_at = %s WHERE id = %s',
            (amount, amount, now, user_id)
        )

        # Log the claim
        cur.execute(
            'INSERT INTO daily_claims (user_id, amount, numbers) '
            'VALUES (%s, %s, %s)',
            (user_id, amount, total_numbers)
        )

        conn.commit()
        return {
            'success': True,
            'amount':  amount,
            'numbers': total_numbers,
            'message': f'₹{amount:.2f} claimed successfully!'
        }

    except Exception as e:
        conn.rollback()
        raise e
    finally:
        cur.close()
        conn.close()