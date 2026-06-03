import psycopg2
from psycopg2.extras import RealDictCursor
import os

DATABASE_URL = os.getenv('DATABASE_URL')

def get_db():
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
    return conn

def init_db():
    conn = get_db()
    cur  = conn.cursor()
    cur.execute('''
        CREATE TABLE IF NOT EXISTS users (
            id              SERIAL PRIMARY KEY,
            username        TEXT UNIQUE NOT NULL,
            email           TEXT UNIQUE NOT NULL,
            password        TEXT NOT NULL,
            balance         REAL DEFAULT 0.0,
            total_earned    REAL DEFAULT 0.0,
            tasks_completed INTEGER DEFAULT 0,
            is_banned       BOOLEAN DEFAULT FALSE,
            created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS tasks (
            id         SERIAL PRIMARY KEY,
            user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            mobile     TEXT NOT NULL,
            status     TEXT DEFAULT 'completed',
            earned     REAL DEFAULT 0.0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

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
        );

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
        );

        CREATE TABLE IF NOT EXISTS admin_settings (
            id    SERIAL PRIMARY KEY,
            key   TEXT UNIQUE NOT NULL,
            value TEXT NOT NULL
        );

        INSERT INTO admin_settings (key, value) VALUES
            ('task_reward',           '20'),
            ('min_withdrawal',        '120'),
            ('referral_code',         ''),
            ('maintenance_mode',      'false'),
            ('admin_password',        'admin123'),
            ('task_account_password', 'quantum'),
            ('app_name',              'EarnPK Pro'),
            ('announcement',          '')
        ON CONFLICT (key) DO NOTHING;
    ''')
    conn.commit()
    cur.close()
    conn.close()