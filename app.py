import os
import re
import time
import hashlib
import logging
import datetime
import random
import string
import secrets
from functools import wraps
import threading
import requests
from flask import Flask, render_template, request, jsonify, session, redirect, url_for
from werkzeug.exceptions import HTTPException

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from database import (get_db, init_db, ensure_referral_code, USE_SQLITE, USE_MONGO, DB_BACKEND, IS_SERVERLESS,
                      DATABASE_URL as RESOLVED_DB_URL,
                      process_referral_signup, process_referral_commission,
                      get_daily_claim_info, process_daily_claim,
                      utc_to_ist, now_ist, format_ist,
                      is_bank_account_used, lock_bank_account, is_bank_blocked,
                      check_withdrawal_eligibility)

# Cricket imports
from cricket.cricbuzz_api import CricbuzzAPI
from cricket.odds_engine import OddsEngine
from cricket.bet_processor import BetProcessor
from cricket.activity_logger import ActivityLogger


def _resolve_secret_key():
    env_key = (os.getenv('SECRET_KEY') or '').strip()
    if env_key:
        return env_key
    secret_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.flask_secret')
    try:
        if os.path.exists(secret_file):
            with open(secret_file, 'r', encoding='utf-8') as f:
                saved = f.read().strip()
                if saved:
                    return saved
        generated = secrets.token_hex(32)
        with open(secret_file, 'w', encoding='utf-8') as f:
            f.write(generated)
        return generated
    except Exception:
        return secrets.token_hex(32)


app = Flask(__name__)
app.secret_key = _resolve_secret_key()
logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger(__name__)
app.config['DEBUG'] = False
app.config['PROPAGATE_EXCEPTIONS'] = False
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
if os.getenv('COOKIE_SECURE', '').lower() == 'true':
    app.config['SESSION_COOKIE_SECURE'] = True

app.jinja_env.globals.update(enumerate=enumerate)

from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

@app.before_request
def force_https():
    if os.getenv('FORCE_HTTPS', 'true').lower() != 'true':
        return
    host = (request.host or '').split(':')[0].lower()
    if host in ('localhost', '127.0.0.1'):
        return
    if request.headers.get('X-Forwarded-Proto') == 'http':
        url = request.url.replace('http://', 'https://', 1)
        return redirect(url, code=301)

@app.route('/health')
def health_check():
    return jsonify({'status': 'ok', 'db': DB_BACKEND}), 200

@app.after_request
def add_no_cache_headers(response):
    if request.path.startswith('/admin') or request.path.startswith('/api/') or request.path == '/whichdb':
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
        response.headers['X-Accel-Expires'] = '0'
    return response

BASE_URL = "https://www.mantripk.com/lottery-backend/glserver"

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

# ================================================================
# JINJA2 FILTERS
# ================================================================
@app.template_filter('ist')
def ist_filter(dt):
    if dt is None:
        return 'N/A'
    try:
        if hasattr(dt, 'tzinfo') and dt.tzinfo:
            dt = dt.replace(tzinfo=None)
        ist_dt = dt + datetime.timedelta(hours=5, minutes=30)
        return ist_dt.strftime('%d %b %Y %H:%M') + ' IST'
    except Exception:
        return 'N/A'

@app.template_filter('ist_short')
def ist_short_filter(dt):
    if dt is None:
        return 'N/A'
    try:
        if hasattr(dt, 'tzinfo') and dt.tzinfo:
            dt = dt.replace(tzinfo=None)
        ist_dt = dt + datetime.timedelta(hours=5, minutes=30)
        return ist_dt.strftime('%d %b %Y')
    except Exception:
        return 'N/A'

# ================================================================
# ERROR HANDLERS
# ================================================================
@app.errorhandler(404)
def not_found(e):
    return render_template('errors/404.html'), 404

@app.errorhandler(500)
def server_error(e):
    logger.error(f"500: {e}")
    return render_template('errors/500.html'), 500

@app.errorhandler(403)
def forbidden(e):
    return render_template('errors/403.html'), 403

@app.errorhandler(Exception)
def handle_exception(e):
    if isinstance(e, HTTPException):
        if request.path.startswith('/api/') or request.is_json:
            return jsonify({'success': False, 'message': e.description or e.name}), e.code
        return e
    logger.error(f"Exception: {e}", exc_info=True)
    if request.path.startswith('/api/') or request.is_json:
        return jsonify({'success': False, 'message': 'Something went wrong'}), 500
    return render_template('errors/500.html'), 500

# ================================================================
# HELPERS
# ================================================================
def md5(text):
    return hashlib.md5(text.encode()).hexdigest()

def hash_password(p):
    return hashlib.sha256(p.encode()).hexdigest()

def fmt_mobile(mobile):
    m = str(mobile).strip().replace(' ', '').replace('-', '')
    m = m.replace('+91', '').replace('+', '')
    if m.startswith('91') and len(m) > 10:
        m = m[2:]
    return '+91' + m

def get_setting(key, default=''):
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute('SELECT value FROM admin_settings WHERE key = %s', (key,))
        row = cur.fetchone()
        cur.close()
        conn.close()
        return row['value'] if row else default
    except Exception as e:
        logger.error(f"get_setting error: {e}")
        return default

def set_setting(key, value):
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute('''
            INSERT INTO admin_settings (key, value) VALUES (%s, %s)
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
        ''', (key, str(value)))
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        logger.error(f"set_setting error: {e}")
        raise

def safe_int(val, default=0):
    try:
        return int(float(str(val).strip()))
    except (ValueError, TypeError):
        return default

def safe_float(val, default=0.0):
    try:
        return float(str(val).strip())
    except (ValueError, TypeError):
        return default

def get_client_ip():
    try:
        if request.headers.get('X-Forwarded-For'):
            return request.headers.get('X-Forwarded-For').split(',')[0].strip()
        return request.remote_addr or 'unknown'
    except Exception:
        return 'unknown'

# ================================================================
# API HELPER
# ================================================================
def api_call_with_retry(url, params, max_retries=3, delay=2, token=None):
    if IS_SERVERLESS:
        max_retries = min(max_retries, 2)
        delay = min(delay, 1)
    req_timeout = safe_int(os.getenv('MANTRIPK_TIMEOUT', '10' if IS_SERVERLESS else '25'), 10)
    last_error = None
    for attempt in range(max_retries):
        try:
            session_req = requests.Session()
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
                "Referer": "https://www.mantripk.com/",
                "Origin": "https://www.mantripk.com",
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "*/*"
            }
            if token:
                headers['web-token'] = token
                headers['app-token'] = token
            session_req.headers.update(headers)
            if token:
                session_req.cookies.set('token', token, domain='mantripk.com')
            logger.info(f"🔵 API [{attempt+1}/{max_retries}]: {url.split('/')[-1]}")
            r = session_req.post(url, params=params, timeout=req_timeout)
            logger.info(f"🟢 Status: {r.status_code} | Response: {r.text[:200]}")
            data = r.json()
            if data.get('res') == 1 or data.get('res') == '1':
                return data
            last_error = data
            err_msg = (data.get('resMsg', '') or '').lower()
            if any(x in err_msg for x in ['code', 'otp', 'verification',
                                           'already', 'exist', 'registered']):
                return data
            if attempt < max_retries - 1:
                time.sleep(delay)
        except Exception as e:
            logger.error(f"❌ Exception: {str(e)}")
            last_error = {"res": 0, "resMsg": str(e)}
            if attempt < max_retries - 1:
                time.sleep(delay)
    return last_error or {"res": 0, "resMsg": "Failed after retries"}


def api_call_authenticated(login_url, login_params, target_url, target_params, max_retries=3, delay=2):
    if IS_SERVERLESS:
        max_retries = min(max_retries, 2)
        delay = min(delay, 1)
    req_timeout = safe_int(os.getenv('MANTRIPK_TIMEOUT', '10' if IS_SERVERLESS else '25'), 10)
    last_error = None
    for attempt in range(max_retries):
        try:
            persistent_session = requests.Session()
            persistent_session.headers.update({
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
                "Referer": "https://www.mantripk.com/",
                "Origin": "https://www.mantripk.com",
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "*/*"
            })
            logger.info(f"🔵 Auth Login: {login_url.split('/')[-1]}")
            login_r = persistent_session.post(login_url, params=login_params, timeout=req_timeout)
            login_result = login_r.json()
            logger.info(f"🟢 Login Status: {login_r.status_code} | res={login_result.get('res')} | msg={str(login_result.get('resMsg',''))[:120]}")
            token = ''
            if str(login_result.get('res', '')) == '1':
                obj = login_result.get('obj')
                if isinstance(obj, dict):
                    token = obj.get('token', '') or ''
                if not token:
                    token = login_result.get('token', '') or ''
            if not token:
                login_msg = (login_result.get('resMsg') or '').strip()
                logger.error(f"❌ No token: {login_r.text[:200]}")
                low_lm = login_msg.lower()
                if any(x in low_lm for x in ['password', 'wrong', 'invalid', 'not exist', 'unregister', 'block', 'lock', 'forbidden']):
                    return {"res": 0, "resMsg": login_msg or "Account login rejected"}
                if attempt < max_retries - 1:
                    time.sleep(delay)
                    continue
                return {"res": 0, "resMsg": login_msg or "Login failed"}
            persistent_session.headers.update({
                'web-token': token,
                'app-token': token
            })
            persistent_session.cookies.set('token', token, domain='mantripk.com')
            logger.info(f"🔵 Auth Call: {target_url.split('/')[-1]}")
            r = persistent_session.post(target_url, params=target_params, timeout=req_timeout)
            logger.info(f"🟢 Target Status: {r.status_code} | Response: {r.text[:200]}")
            data = r.json()
            if data.get('res') == 1 or data.get('res') == '1':
                return data
            last_error = data
            err_msg = (data.get('resMsg', '') or '').lower()
            if any(x in err_msg for x in ['code', 'otp', 'verification',
                                           'already', 'exist', 'registered',
                                           'invalid', 'expire']):
                return data
            if attempt < max_retries - 1:
                time.sleep(delay)
        except Exception as e:
            logger.error(f"❌ Auth call exception: {str(e)}")
            last_error = {"res": 0, "resMsg": str(e)}
            if attempt < max_retries - 1:
                time.sleep(delay)
    return last_error or {"res": 0, "resMsg": "Failed after retries"}


# ================================================================
# VALID REFERRAL SYSTEM
# ================================================================
def count_valid_referrals(user_id):
    try:
        min_tasks = safe_int(get_setting('valid_referral_min_tasks', '2'), 2)
        conn = get_db(); cur = conn.cursor()
        cur.execute('''
            SELECT COUNT(*) AS c FROM users
            WHERE referred_by = %s AND tasks_completed >= %s
        ''', (user_id, min_tasks))
        valid_count = cur.fetchone()['c']
        cur.close(); conn.close()
        return valid_count
    except Exception as e:
        logger.error(f"count_valid_referrals error: {e}")
        return 0


def get_referral_breakdown(user_id):
    try:
        min_tasks = safe_int(get_setting('valid_referral_min_tasks', '2'), 2)
        conn = get_db(); cur = conn.cursor()
        cur.execute('''
            SELECT id, username, email, created_at, tasks_completed,
                   (tasks_completed >= %s) AS is_valid
            FROM users WHERE referred_by = %s
            ORDER BY created_at DESC
        ''', (min_tasks, user_id))
        all_refs = cur.fetchall()
        cur.close(); conn.close()
        total = len(all_refs)
        valid = sum(1 for r in all_refs if r['is_valid'])
        invalid = total - valid
        return {
            'total': total,
            'valid': valid,
            'invalid': invalid,
            'min_tasks_required': min_tasks,
            'referrals': [dict(r) for r in all_refs]
        }
    except Exception as e:
        logger.error(f"get_referral_breakdown error: {e}")
        return {'total': 0, 'valid': 0, 'invalid': 0, 'min_tasks_required': 2, 'referrals': []}


def check_withdrawal_eligibility_smart(user_id, amount):
    try:
        if get_setting('withdrawal_referral_required', 'true').lower() != 'true':
            return True, 0, 0, "OK"
        tiers_str = get_setting('withdrawal_referral_tiers', '120:0,500:2,1000:5,2000:8,5000:15')
        tiers = []
        try:
            for tier in tiers_str.split(','):
                amt, refs = tier.strip().split(':')
                tiers.append((safe_float(amt), safe_int(refs)))
            tiers.sort(key=lambda x: x[0])
        except Exception:
            tiers = [(120, 0), (500, 2), (1000, 5), (2000, 8), (5000, 15)]
        required = 0
        for tier_amount, tier_refs in tiers:
            if amount >= tier_amount:
                required = tier_refs
        current_valid = count_valid_referrals(user_id)
        if current_valid >= required:
            return True, required, current_valid, "OK"
        needed_more = required - current_valid
        min_tasks = safe_int(get_setting('valid_referral_min_tasks', '2'), 2)
        message = (f'⚠️ You need {required} VALID referrals to withdraw ₹{amount:.0f}. '
                  f'You have {current_valid} valid ({needed_more} more needed). '
                  f'A valid referral = friend who completed {min_tasks}+ tasks.')
        return False, required, current_valid, message
    except Exception as e:
        logger.error(f"check_withdrawal_eligibility_smart error: {e}")
        return True, 0, 0, "OK"


# ================================================================
# SECURE STEP TRACKING
# ================================================================
def get_task_steps():
    if 'task_steps' not in session:
        session['task_steps'] = {}
    return session['task_steps']

def mark_step_done(mobile, step_name, api_response):
    if not mobile:
        return False
    is_success = (api_response.get('res') == 1 or api_response.get('res') == '1')
    if not is_success:
        return False
    steps = get_task_steps()
    clean_mobile = mobile.replace('+91', '').replace('+', '').strip()
    if clean_mobile not in steps:
        steps[clean_mobile] = {
            'step1_otp_sent': False,
            'step2_verified': False,
            'step3_bank_added': False,
            'step4_password_set': False,
            'flow_type': 'new',
            'created_at': time.time()
        }
    steps[clean_mobile][step_name] = True
    session['task_steps'] = steps
    session.modified = True
    return True

def set_task_flow_type(mobile, flow_type):
    if not mobile or flow_type not in ('new', 'forgot'):
        return
    steps = get_task_steps()
    clean_mobile = mobile.replace('+91', '').replace('+', '').strip()
    if clean_mobile not in steps:
        steps[clean_mobile] = {
            'step1_otp_sent': False,
            'step2_verified': False,
            'step3_bank_added': False,
            'step4_password_set': False,
            'flow_type': flow_type,
            'created_at': time.time()
        }
    else:
        steps[clean_mobile]['flow_type'] = flow_type
    session['task_steps'] = steps
    session.modified = True

def get_task_flow_type(mobile):
    if not mobile:
        return 'new'
    steps = get_task_steps()
    clean_mobile = mobile.replace('+91', '').replace('+', '').strip()
    ft = (steps.get(clean_mobile) or {}).get('flow_type', 'new')
    return 'forgot' if ft == 'forgot' else 'new'

def verify_all_steps_done(mobile):
    if not mobile:
        return False, "No mobile provided"
    steps = get_task_steps()
    clean_mobile = mobile.replace('+91', '').replace('+', '').strip()
    if clean_mobile not in steps:
        return False, "No steps recorded — please start over"
    task = steps[clean_mobile]
    if time.time() - task.get('created_at', 0) > 900:
        del steps[clean_mobile]
        session['task_steps'] = steps
        session.modified = True
        return False, "Session expired — please start over"
    required = ['step1_otp_sent', 'step2_verified', 'step3_bank_added', 'step4_password_set']
    for step in required:
        if not task.get(step, False):
            return False, f"Step not completed: {step}"
    return True, "All steps verified"

def clear_task_steps(mobile):
    steps = get_task_steps()
    clean_mobile = mobile.replace('+91', '').replace('+', '').strip()
    if clean_mobile in steps:
        del steps[clean_mobile]
        session['task_steps'] = steps
        session.modified = True

# ================================================================
# DECORATORS
# ================================================================
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            if request.is_json or request.path.startswith('/api/'):
                return jsonify({'success': False, 'message': 'Login required'}), 401
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get('is_admin'):
            if request.is_json:
                return jsonify({'success': False, 'message': 'Unauthorized'}), 403
            return redirect(url_for('admin_login'))
        return f(*args, **kwargs)
    return decorated

# ================================================================
# DEBUG ROUTES
# ================================================================
@app.route('/whichdb')
@admin_required
def whichdb():
    db_url = RESOLVED_DB_URL or 'NOT SET (SQLite local fallback)'
    host = 'local sqlite' if USE_SQLITE else (db_url.split('@')[1].split('/')[0].split('?')[0] if '@' in db_url else DB_BACKEND)
    is_pooled = '-pooler' in db_url
    is_neon = 'neon.tech' in db_url
    is_mongo = USE_MONGO
    is_railway = 'railway' in db_url or 'rlwy.net' in db_url
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) as cnt FROM users")
        total = cur.fetchone()['cnt']
        cur.execute("SELECT id, username, email, created_at FROM users ORDER BY id DESC LIMIT 5")
        latest = cur.fetchall()
        cur.close()
        conn.close()
        html = f"""
        <html><head><title>DB Check</title>
        <style>body{{font-family:Arial;padding:30px;background:#0a0a0a;color:#fff;}}
        .box{{background:#1a1a1a;padding:20px;border-radius:10px;margin:15px 0;}}
        .ok{{color:#10b981;font-weight:bold;}} .bad{{color:#ef4444;font-weight:bold;}}
        table{{border-collapse:collapse;width:100%;}} th,td{{padding:10px;border:1px solid #333;}}
        </style></head><body>
        <h1>🔍 DB Check</h1>
        <div class="box"><p>Backend: <b>{DB_BACKEND.upper()}</b> | Host: {host}</p>
        <p>MongoDB: <span class="{'ok' if is_mongo else 'bad'}">{'YES' if is_mongo else 'NO'}</span> | Neon: <span class="{'ok' if is_neon else 'bad'}">{'YES' if is_neon else 'NO'}</span></p>
        <p>Total Users: <b>{total}</b></p></div>
        <div class="box"><h2>Latest 5 Users</h2><table>
        <tr><th>ID</th><th>Username</th><th>Email</th><th>Created</th></tr>
        """
        for u in latest:
            html += f"<tr><td>{u['id']}</td><td>{u['username']}</td><td>{u['email']}</td><td>{u['created_at']}</td></tr>"
        html += "</table></div></body></html>"
        return html
    except Exception as e:
        return f"<h1>Error</h1><p>{str(e)}</p>", 500

# ================================================================
# USER PAGES
# ================================================================
@app.route('/')
def index():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute('SELECT * FROM users WHERE id = %s', (session['user_id'],))
        user = cur.fetchone()
        if not user:
            session.clear()
            cur.close(); conn.close()
            return redirect(url_for('login'))
        if user['is_banned']:
            session.clear()
            cur.close(); conn.close()
            return redirect(url_for('banned'))
        if not user['referral_code']:
            try:
                ensure_referral_code(user['id'], user['username'])
                cur.execute('SELECT * FROM users WHERE id = %s', (session['user_id'],))
                user = cur.fetchone()
            except Exception as re:
                logger.error(f"ensure_referral_code: {re}")
        cur.execute('SELECT * FROM tasks WHERE user_id = %s ORDER BY created_at DESC LIMIT 50',
                    (session['user_id'],))
        tasks = cur.fetchall()
        cur.execute('SELECT * FROM withdrawals WHERE user_id = %s ORDER BY created_at DESC LIMIT 20',
                    (session['user_id'],))
        withdrawals = cur.fetchall()
        cur.execute('''
            SELECT rt.*, u.username AS referred_username
            FROM referral_transactions rt
            JOIN users u ON u.id = rt.referred_id
            WHERE rt.referrer_id = %s ORDER BY rt.created_at DESC LIMIT 50
        ''', (session['user_id'],))
        referral_txns = cur.fetchall()
        cur.execute('''
            SELECT id, username, created_at, tasks_completed
            FROM users WHERE referred_by = %s ORDER BY created_at DESC
        ''', (session['user_id'],))
        referred_users = cur.fetchall()
        cur.execute('''
            SELECT * FROM deposits WHERE user_id = %s ORDER BY created_at DESC LIMIT 10
        ''', (session['user_id'],))
        deposits = cur.fetchall()
        cur.close(); conn.close()
        daily_info = get_daily_claim_info(session['user_id'])
        valid_refs = count_valid_referrals(session['user_id'])
        def _fmt_reward_num(val):
            f = safe_float(val, 0.0)
            return str(int(f)) if f == int(f) else f"{f:.2f}".rstrip('0').rstrip('.')

        # Build dynamic user-facing reward tiers without exposing internal forgot/new logic
        _r_new_raw = get_setting('task_reward', '20')
        _r_forgot_raw = get_setting('task_reward_forgot', _r_new_raw)
        _r_vals = sorted([safe_float(_r_new_raw, 20.0), safe_float(_r_forgot_raw, 20.0)])
        settings = {
            'task_reward': _r_new_raw,
            'task_reward_forgot': _r_forgot_raw,
            'normal_reward': _fmt_reward_num(_r_vals[0]),
            'special_reward': _fmt_reward_num(_r_vals[1]),
            'has_tiered_reward': _r_vals[0] != _r_vals[1],
            'min_withdrawal': get_setting('min_withdrawal', '120'),
            'announcement': get_setting('announcement', ''),
            'referral_signup_bonus': get_setting('referral_signup_bonus', '10'),
            'referral_commission_pct': get_setting('referral_commission_pct', '10'),
            'referral_enabled': get_setting('referral_enabled', 'true'),
            'daily_reward_rate': get_setting('daily_reward_rate', '1'),
            'daily_reward_enabled': get_setting('daily_reward_enabled', 'true'),
            'support_telegram': get_setting('support_telegram', 'https://t.me/yourusername'),
            'color_game_enabled': get_setting('color_game_enabled', 'false'),
            'cricket_enabled': get_setting('cricket_enabled', 'false'),
            'deposit_enabled': get_setting('deposit_enabled', 'false'),
            'valid_referral_min_tasks': get_setting('valid_referral_min_tasks', '2'),
            'valid_referrals_count': valid_refs,
        }
        return render_template('index.html',
            user=dict(user),
            tasks=[dict(t) for t in tasks],
            withdrawals=[dict(w) for w in withdrawals],
            referral_txns=[dict(r) for r in referral_txns],
            referred_users=[dict(u) for u in referred_users],
            deposits=[dict(d) for d in deposits],
            settings=settings,
            daily_info=daily_info,
            valid_referrals=valid_refs,
        )
    except Exception as e:
        logger.error(f"index error: {e}", exc_info=True)
        return render_template('errors/500.html'), 500


@app.route('/login', methods=['GET', 'POST'])
def login():
    if 'user_id' in session:
        return redirect(url_for('index'))
    if request.method == 'POST':
        try:
            data = request.json or request.form
            email = str(data.get('email', '')).strip().lower()
            password = str(data.get('password', '')).strip()
            if not email or not password:
                return jsonify({'success': False, 'message': 'Email and password required'})
            conn = get_db(); cur = conn.cursor()
            cur.execute('SELECT * FROM users WHERE email = %s', (email,))
            user = cur.fetchone()
            cur.close(); conn.close()
            if not user or user['password'] != hash_password(password):
                return jsonify({'success': False, 'message': 'Invalid email or password'})
            if user['is_banned']:
                return jsonify({'success': False, 'message': 'Account suspended'})
            session['user_id'] = user['id']
            session['username'] = user['username']
            session['task_steps'] = {}
            try:
                ActivityLogger.log_safe(user['id'], 'login', 'User logged in',
                                        0, None, None, get_client_ip())
            except Exception:
                pass
            return jsonify({'success': True})
        except Exception as e:
            logger.error(f"login error: {e}")
            return jsonify({'success': False, 'message': 'Something went wrong'})
    return render_template('login.html')


@app.route('/register_user', methods=['GET', 'POST'])
def register_user():
    if 'user_id' in session:
        return redirect(url_for('index'))
    if request.method == 'POST':
        conn = None; cur = None
        try:
            data = request.json or request.form
            username = str(data.get('username', '')).strip()
            email = str(data.get('email', '')).strip().lower()
            password = str(data.get('password', '')).strip()
            referral_code = str(data.get('referral_code', '')).strip().upper()
            if not username or not email or not password:
                return jsonify({'success': False, 'message': 'All fields required'})
            if len(username) < 3:
                return jsonify({'success': False, 'message': 'Username min 3 characters'})
            if len(password) < 6:
                return jsonify({'success': False, 'message': 'Password min 6 characters'})
            conn = get_db(); cur = conn.cursor()
            cur.execute('SELECT id FROM users WHERE username = %s', (username,))
            if cur.fetchone():
                cur.close(); conn.close()
                return jsonify({'success': False, 'message': 'Username already taken.'})
            cur.execute('SELECT id FROM users WHERE email = %s', (email,))
            if cur.fetchone():
                cur.close(); conn.close()
                return jsonify({'success': False, 'message': 'Email already registered.'})
            cur.execute(
                'INSERT INTO users (username, email, password) VALUES (%s, %s, %s) RETURNING id',
                (username, email, hash_password(password)))
            uid = cur.fetchone()['id']
            conn.commit(); cur.close(); conn.close()
            ensure_referral_code(uid, username)
            referral_used = False
            bonus_amount = get_setting('referral_signup_bonus', '10')
            if referral_code:
                try:
                    referral_used = process_referral_signup(uid, referral_code)
                except Exception as re:
                    logger.error(f"referral signup error: {re}")
            session['user_id'] = uid
            session['username'] = username
            session['task_steps'] = {}
            try:
                ActivityLogger.log_safe(uid, 'register', 'New account registered',
                                        0, None, None, get_client_ip())
            except Exception:
                pass
            return jsonify({'success': True, 'referral_bonus': referral_used,
                           'bonus_amount': bonus_amount})
        except Exception as e:
            err = str(e).lower()
            logger.error(f"register error: {e}")
            try:
                if conn: conn.rollback()
                if cur: cur.close()
                if conn: conn.close()
            except Exception: pass
            if 'username' in err or 'users_username_key' in err:
                return jsonify({'success': False, 'message': 'Username already taken.'})
            if 'email' in err or 'users_email_key' in err:
                return jsonify({'success': False, 'message': 'Email already registered.'})
            return jsonify({'success': False, 'message': 'Registration failed. Try again.'})
    ref_code = request.args.get('ref', '')
    return render_template('register.html', ref_code=ref_code)


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))

@app.route('/banned')
def banned():
    return render_template('errors/banned.html'), 403

# ================================================================
# DASHBOARD DATA
# ================================================================
@app.route('/dashboard_data')
@login_required
def dashboard_data():
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT * FROM users WHERE id = %s', (session['user_id'],))
        user = cur.fetchone()
        cur.execute('SELECT * FROM tasks WHERE user_id = %s ORDER BY created_at DESC',
                    (session['user_id'],))
        tasks = cur.fetchall()
        cur.execute('SELECT * FROM withdrawals WHERE user_id = %s ORDER BY created_at DESC',
                    (session['user_id'],))
        wds = cur.fetchall()
        cur.close(); conn.close()
        daily_info = get_daily_claim_info(session['user_id'])
        valid_refs = count_valid_referrals(session['user_id'])
        return jsonify({
            'success': True,
            'balance': round(safe_float(user['balance']), 2),
            'total_earned': round(safe_float(user['total_earned']), 2),
            'tasks_completed': user['tasks_completed'],
            'referral_earnings': round(safe_float(user['referral_earnings']), 2),
            'total_referrals': user['total_referrals'] or 0,
            'valid_referrals': valid_refs,
            'referral_code': user['referral_code'] or '',
            'total_withdrawn': round(safe_float(user['total_withdrawn']), 2),
            'bank_blocked': user['bank_blocked'] or False,
            'bank_block_reason': user['bank_block_reason'] or '',
            'tasks': [dict(t) for t in tasks],
            'withdrawals': [dict(w) for w in wds],
            'daily_info': daily_info,
        })
    except Exception as e:
        logger.error(f"dashboard_data error: {e}")
        return jsonify({'success': False})

# ================================================================
# DAILY CLAIM
# ================================================================
@app.route('/api/claim_daily', methods=['POST'])
@login_required
def claim_daily():
    try:
        result = process_daily_claim(session['user_id'])
        if result.get('success'):
            try:
                ActivityLogger.log_safe(session['user_id'], 'daily_claim',
                                        f'Claimed daily reward ₹{result["amount"]:.2f}',
                                        result['amount'])
            except Exception:
                pass
        return jsonify(result)
    except Exception as e:
        logger.error(f"claim_daily error: {e}")
        return jsonify({'success': False, 'message': 'Something went wrong'})

@app.route('/api/daily_claim_info')
@login_required
def daily_claim_info():
    try:
        info = get_daily_claim_info(session['user_id'])
        return jsonify({'success': True, **info})
    except Exception as e:
        logger.error(f"daily_claim_info error: {e}")
        return jsonify({'success': False})

# ================================================================
# REFERRAL DATA
# ================================================================
@app.route('/api/referral_data')
@login_required
def referral_data():
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT * FROM users WHERE id = %s', (session['user_id'],))
        user = cur.fetchone()
        cur.execute('''
            SELECT rt.*, u.username AS referred_username
            FROM referral_transactions rt
            JOIN users u ON u.id = rt.referred_id
            WHERE rt.referrer_id = %s ORDER BY rt.created_at DESC LIMIT 50
        ''', (session['user_id'],))
        txns = cur.fetchall()
        min_tasks = safe_int(get_setting('valid_referral_min_tasks', '2'), 2)
        cur.execute('''
            SELECT id, username, created_at, tasks_completed,
                   (tasks_completed >= %s) AS is_valid
            FROM users WHERE referred_by = %s ORDER BY created_at DESC
        ''', (min_tasks, session['user_id']))
        referred = cur.fetchall()
        cur.close(); conn.close()
        valid_count = sum(1 for r in referred if r['is_valid'])
        invalid_count = len(referred) - valid_count
        return jsonify({
            'success': True,
            'referral_code': user['referral_code'] or '',
            'referral_earnings': round(safe_float(user['referral_earnings']), 2),
            'total_referrals': len(referred),
            'valid_referrals': valid_count,
            'invalid_referrals': invalid_count,
            'min_tasks_required': min_tasks,
            'transactions': [dict(t) for t in txns],
            'referred_users': [dict(u) for u in referred],
        })
    except Exception as e:
        logger.error(f"referral_data error: {e}")
        return jsonify({'success': False})

# ================================================================
# TASK CONFIG
# ================================================================
@app.route('/api/get_task_config')
@login_required
def get_task_config():
    new_reward = get_setting('task_reward', '20')
    return jsonify({
        'password': get_setting('task_account_password', 'quantum'),
        'referral': get_setting('referral_code', ''),
        'task_reward': new_reward,
        'task_reward_forgot': get_setting('task_reward_forgot', new_reward),
    })

def is_mobile_used(mobile):
    clean = str(mobile or '').replace('+91', '').replace('+', '').replace('-', '').replace(' ', '').strip()
    if clean.startswith('91') and len(clean) > 10:
        clean = clean[2:]
    if not clean:
        return False
    conn = get_db(); cur = conn.cursor()
    try:
        cur.execute('SELECT id FROM tasks WHERE mobile = %s OR mobile = %s', (clean, '+91' + clean))
        return bool(cur.fetchone())
    finally:
        cur.close(); conn.close()

@app.route('/api/check_mobile', methods=['POST'])
@login_required
def check_mobile():
    try:
        raw = (request.json or {}).get('mobile', '')
        return jsonify({'exists': is_mobile_used(raw)})
    except Exception as e:
        logger.error(f"check_mobile error: {e}")
        return jsonify({'exists': False})

# ================================================================
# MANTRIPK API ROUTES
# ================================================================
@app.route('/api/sendOTP', methods=['POST'])
@login_required
def send_otp():
    try:
        mobile = fmt_mobile((request.json or {}).get('mobile', ''))
        if is_mobile_used(mobile):
            return jsonify({"res": 0, "resMsg": "This mobile number is already used or blocked."})
        result = api_call_with_retry(f"{BASE_URL}/smsserver/getCode",
                                     {"mobile": mobile}, max_retries=3, delay=2)
        if result.get('res') == 1 or result.get('res') == '1':
            mark_step_done(mobile, 'step1_otp_sent', result)
        return jsonify(result)
    except Exception as e:
        logger.error(f"sendOTP error: {e}")
        return jsonify({"res": 0, "resMsg": "Failed to send OTP"})

@app.route('/api/sendBankOTP', methods=['POST'])
@login_required
def send_bank_otp():
    try:
        mobile = fmt_mobile((request.json or {}).get('mobile', ''))
        if is_mobile_used(mobile):
            return jsonify({"res": 0, "resMsg": "This mobile number is already used or blocked."})
        result = api_call_with_retry(f"{BASE_URL}/smsserver/getCode",
                                     {"mobile": mobile}, max_retries=3, delay=2)
        return jsonify(result)
    except Exception as e:
        return jsonify({"res": 0, "resMsg": "Failed"})

@app.route('/api/sendWithdrawOTP', methods=['POST'])
@login_required
def send_withdraw_otp():
    try:
        mobile = fmt_mobile((request.json or {}).get('mobile', ''))
        if is_mobile_used(mobile):
            return jsonify({"res": 0, "resMsg": "This mobile number is already used or blocked."})
        result = api_call_with_retry(f"{BASE_URL}/smsserver/getCode",
                                     {"mobile": mobile}, max_retries=3, delay=2)
        return jsonify(result)
    except Exception as e:
        return jsonify({"res": 0, "resMsg": "Failed"})

@app.route('/api/register', methods=['POST'])
@login_required
def api_register():
    try:
        d = request.json or {}
        mobile = fmt_mobile(d.get('mobile', ''))
        if is_mobile_used(mobile):
            return jsonify({"res": 0, "resMsg": "This mobile number is already used or blocked."})
        password = get_setting('task_account_password', 'quantum')
        code = d.get('code', '')
        referral = d.get('referral', get_setting('referral_code', ''))
        ph = md5(password)
        params = {"mobile": mobile, "password": ph, "code": code, "recommendation": referral}
        result = api_call_with_retry(f"{BASE_URL}/user/regist", params, max_retries=3, delay=2)
        if result.get('res') == 1 or result.get('res') == '1':
            mark_step_done(mobile, 'step2_verified', result)
            set_task_flow_type(mobile, 'new')
        return jsonify(result)
    except Exception as e:
        return jsonify({"res": 0, "resMsg": "Registration failed"})

@app.route('/api/resetPassword', methods=['POST'])
@login_required
def api_reset_password():
    try:
        d = request.json or {}
        mobile = fmt_mobile(d.get('mobile', ''))
        if is_mobile_used(mobile):
            return jsonify({"res": 0, "resMsg": "This mobile number is already used or blocked."})
        code = d.get('code', '')
        password = get_setting('task_account_password', 'quantum')
        ph = md5(password)
        result = api_call_with_retry(f"{BASE_URL}/user/fogetPSW",
                                     {"mobile": mobile, "code": code, "password": ph},
                                     max_retries=3, delay=2)
        if result.get('res') == 1 or result.get('res') == '1':
            mark_step_done(mobile, 'step2_verified', result)
            set_task_flow_type(mobile, 'forgot')
        return jsonify(result)
    except Exception as e:
        return jsonify({"res": 0, "resMsg": "Reset failed"})

@app.route('/api/login', methods=['POST'])
@login_required
def api_login():
    try:
        d = request.json or {}
        mobile = fmt_mobile(d.get('mobile', ''))
        password = get_setting('task_account_password', 'quantum')
        ph = md5(password)
        result = api_call_with_retry(f"{BASE_URL}/user/login",
                                     {"mobile": mobile, "password": ph},
                                     max_retries=3, delay=2)
        return jsonify(result)
    except Exception as e:
        return jsonify({"res": 0, "resMsg": "Login failed"})

@app.route('/api/addBankCard', methods=['POST'])
@login_required
def add_bank_card():
    try:
        d = request.json or {}
        mobile = fmt_mobile(d.get('mobileNumber', ''))
        code = d.get('code', '')
        password = get_setting('task_account_password', 'quantum')
        ph = md5(password)
        login_url = f"{BASE_URL}/user/login"
        login_params = {"mobile": mobile, "password": ph}
        target_url = f"{BASE_URL}/cash/addBankCard"
        target_params = {
            "mobileNumber": mobile,
            "IFSCCode": get_setting('bank_ifsc_code', ''),
            "UPIAccount": get_setting('bank_upi_id', ''),
            "email": get_setting('bank_email', ''),
            "bankName": get_setting('bank_name', ''),
            "bankType": get_setting('bank_type', '3'),
            "actualName": get_setting('bank_holder_name', ''),
            "code": code
        }
        result = api_call_authenticated(login_url, login_params, target_url, target_params,
                                        max_retries=3, delay=2)
        msg = (result.get('resMsg', '') or '').lower()
        is_success = (result.get('res') == 1 or result.get('res') == '1')
        is_already_exists = (('exist' in msg or 'already' in msg) and
                             'code' not in msg and 'otp' not in msg and
                             'invalid' not in msg and 'expire' not in msg)
        if is_success or is_already_exists:
            mark_step_done(mobile, 'step3_bank_added', {'res': 1, 'resMsg': 'OK'})
        return jsonify(result)
    except Exception as e:
        logger.error(f"add_bank_card error: {e}")
        return jsonify({"res": 0, "resMsg": "Failed"})

@app.route('/api/changeWithdrawPsw', methods=['POST'])
@login_required
def change_withdraw_psw():
    try:
        d = request.json or {}
        mobile = fmt_mobile(d.get('mobile', ''))
        code = d.get('code', '')
        password = get_setting('task_account_password', 'quantum')
        ph_login = md5(password)
        pw = get_setting('withdraw_password', 'quantum123')
        ph = md5(pw)
        login_url = f"{BASE_URL}/user/login"
        login_params = {"mobile": mobile, "password": ph_login}
        target_url = f"{BASE_URL}/user/changeWithdrawPsw"
        target_params = {"mobile": mobile, "code": code, "password": ph}
        result = api_call_authenticated(login_url, login_params, target_url, target_params,
                                        max_retries=3, delay=2)
        if result.get('res') == 1 or result.get('res') == '1':
            mark_step_done(mobile, 'step4_password_set', result)
        return jsonify(result)
    except Exception as e:
        logger.error(f"change_withdraw_psw error: {e}")
        return jsonify({"res": 0, "resMsg": "Failed"})
      # ================================================================
# TASK COMPLETE
# ================================================================
@app.route('/task/complete', methods=['POST'])
@login_required
def task_complete():
    try:
        data = request.json or {}
        mobile = data.get('mobile', '')
        if not mobile:
            return jsonify({'success': False, 'message': 'No mobile provided'})
        all_done, msg = verify_all_steps_done(mobile)
        if not all_done:
            return jsonify({'success': False, 'message': 'Please complete all steps. ' + msg})
        flow_type = get_task_flow_type(mobile)
        base_reward = get_setting('task_reward', '20')
        if flow_type == 'forgot':
            reward = safe_float(get_setting('task_reward_forgot', base_reward))
            flow_label = 'Forgot / Existing ID'
        else:
            reward = safe_float(base_reward)
            flow_label = 'New ID'
        conn = get_db(); cur = conn.cursor()
        clean = mobile.replace('+91', '').replace('+', '').strip()
        cur.execute('SELECT id FROM tasks WHERE mobile = %s OR mobile = %s',
                    (clean, '+91' + clean))
        if cur.fetchone():
            cur.close(); conn.close()
            clear_task_steps(mobile)
            return jsonify({'success': False, 'message': 'Mobile already used'})
        cur.execute(
            "INSERT INTO tasks (user_id, mobile, status, earned) "
            "VALUES (%s, %s, 'completed', %s) RETURNING id",
            (session['user_id'], '+91' + clean, reward))
        task_id = cur.fetchone()['id']
        cur.execute(
            'UPDATE users SET balance = balance + %s, total_earned = total_earned + %s, '
            'tasks_completed = tasks_completed + 1 WHERE id = %s',
            (reward, reward, session['user_id']))
        conn.commit(); cur.close(); conn.close()
        clear_task_steps(mobile)
        try:
            process_referral_commission(task_id, session['user_id'], reward)
        except Exception as ce:
            logger.error(f"commission error: {ce}")
        try:
            ActivityLogger.log_safe(session['user_id'], 'task_completed',
                                    f'Completed task [{flow_label}] for mobile +91{clean}',
                                    reward, task_id, None, get_client_ip())
        except Exception:
            pass
        daily_info = get_daily_claim_info(session['user_id'])
        try:
            conn2 = get_db(); cur2 = conn2.cursor()
            cur2.execute('SELECT balance, total_earned, tasks_completed, referred_by FROM users WHERE id = %s',
                        (session['user_id'],))
            updated_user = cur2.fetchone()
            cur2.close(); conn2.close()
            if updated_user and updated_user['referred_by']:
                min_tasks = safe_int(get_setting('valid_referral_min_tasks', '2'), 2)
                if updated_user['tasks_completed'] == min_tasks:
                    logger.info(f"User {session['user_id']} became VALID referral")
        except Exception:
            updated_user = None
        return jsonify({
            'success': True, 'earned': reward, 'flow_type': flow_type, 'daily_info': daily_info,
            'new_balance': round(safe_float(updated_user['balance']), 2) if updated_user else None,
            'new_tasks': updated_user['tasks_completed'] if updated_user else None,
            'total_earned': round(safe_float(updated_user['total_earned']), 2) if updated_user else None,
        })
    except Exception as e:
        logger.error(f"task_complete error: {e}")
        return jsonify({'success': False, 'message': 'Something went wrong'})

# ================================================================
# WITHDRAWAL
# ================================================================
@app.route('/api/check_withdrawal', methods=['POST'])
@login_required
def check_withdrawal_api():
    try:
        data = request.json or {}
        amount = safe_float(data.get('amount', 0))
        if amount <= 0:
            return jsonify({'success': False, 'message': 'Invalid amount'})
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT bank_blocked, bank_block_reason FROM users WHERE id = %s',
                    (session['user_id'],))
        user = cur.fetchone()
        cur.close(); conn.close()
        if user and user['bank_blocked']:
            return jsonify({'success': False, 'blocked': True,
                          'message': f'Your bank is blocked. Reason: {user["bank_block_reason"] or "Contact support"}'})
        can_withdraw, required, current, message = check_withdrawal_eligibility_smart(
            session['user_id'], amount)
        return jsonify({
            'success': True, 'can_withdraw': can_withdraw,
            'required_referrals': required, 'current_referrals': current,
            'needed_more': max(0, required - current), 'message': message
        })
    except Exception as e:
        logger.error(f"check_withdrawal error: {e}")
        return jsonify({'success': False, 'message': 'Error'})

@app.route('/withdrawal/request', methods=['POST'])
@login_required
def withdrawal_request():
    conn = None
    cur = None
    try:
        data = request.json or {}
        amount = safe_float(data.get('amount', 0))
        bank_name = data.get('bank_name', '').strip()
        bank_acc = data.get('bank_acc', '').strip()
        ifsc = data.get('ifsc', '').strip().upper()
        holder_name = data.get('holder_name', '').strip()
        mobile = data.get('mobile', '').strip()
        min_wd = safe_float(get_setting('min_withdrawal', '120'))
        if amount < min_wd:
            return jsonify({'success': False, 'message': f'Minimum withdrawal is ₹{min_wd:.0f}'})
        if not all([bank_name, bank_acc, ifsc, holder_name]):
            return jsonify({'success': False, 'message': 'Fill all bank details'})
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT balance, bank_blocked, bank_block_reason FROM users WHERE id = %s',
                    (session['user_id'],))
        user = cur.fetchone()
        if not user:
            return jsonify({'success': False, 'message': 'User not found'})
        if user['bank_blocked']:
            return jsonify({'success': False,
                          'message': f'Bank blocked: {user["bank_block_reason"] or "Contact support"}'})
        if user['balance'] < min_wd or amount > user['balance']:
            return jsonify({'success': False, 'message': 'Insufficient balance'})
        is_blocked, block_reason = is_bank_blocked(bank_acc, ifsc)
        if is_blocked:
            return jsonify({'success': False, 'message': f'This bank account is blocked: {block_reason}'})
        if is_bank_account_used(bank_acc, ifsc, exclude_user_id=session['user_id']):
            return jsonify({'success': False,
                          'message': '❌ This bank account is already linked to another user!'})
        can_withdraw, required, current, message = check_withdrawal_eligibility_smart(
            session['user_id'], amount)
        if not can_withdraw:
            return jsonify({'success': False, 'referral_required': True,
                          'required_referrals': required, 'current_referrals': current,
                          'needed_more': required - current, 'message': message})
        cur.execute(
            'UPDATE users SET balance = balance - %s, total_withdrawn = total_withdrawn + %s '
            'WHERE id = %s AND balance >= %s',
            (amount, amount, session['user_id'], amount))
        if cur.rowcount == 0:
            conn.rollback()
            return jsonify({'success': False, 'message': 'Insufficient balance'})
        cur.execute(
            'INSERT INTO bank_accounts_locked '
            '(user_id, bank_acc, ifsc_code, holder_name, bank_name) '
            'VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING',
            (session['user_id'], bank_acc, ifsc, holder_name, bank_name))
        cur.execute(
            'INSERT INTO withdrawals '
            '(user_id, amount, method, bank_name, bank_acc, ifsc_code, holder_name, mobile, status) '
            'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id',
            (session['user_id'], amount, 'bank', bank_name, bank_acc,
             ifsc, holder_name, mobile, 'pending'))
        wid = cur.fetchone()['id']
        conn.commit()
        try:
            ActivityLogger.log_safe(session['user_id'], 'withdrawal_requested',
                                    f'Withdrawal request ₹{amount:.0f} to {bank_name}',
                                    amount, wid, None, get_client_ip())
        except Exception:
            pass
        return jsonify({'success': True,
                       'message': f'₹{amount:.0f} withdrawal submitted! Processed in 24-48 hours.'})
    except Exception as e:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        logger.error(f"withdrawal error: {e}")
        return jsonify({'success': False, 'message': 'Something went wrong'})
    finally:
        if cur:
            try: cur.close()
            except Exception: pass
        if conn:
            try: conn.close()
            except Exception: pass

# ================================================================
# ADMIN LOGIN
# ================================================================
@app.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    if session.get('is_admin'):
        return redirect(url_for('admin_dashboard'))
    if request.method == 'POST':
        try:
            password = str((request.json or request.form).get('password', '')).strip()
            env_admin_pw = os.getenv('ADMIN_PASSWORD')
            db_admin_pw = get_setting('admin_password', env_admin_pw or 'admin123')
            expected_pw = env_admin_pw if (env_admin_pw and db_admin_pw == 'admin123') else db_admin_pw
            if password and password == expected_pw:
                session['is_admin'] = True
                return jsonify({'success': True})
            return jsonify({'success': False, 'message': 'Wrong password'})
        except Exception as e:
            return jsonify({'success': False, 'message': 'Error'})
    return render_template('admin/login.html')

@app.route('/admin/logout')
def admin_logout():
    session.pop('is_admin', None)
    return redirect(url_for('admin_login'))

# ================================================================
# ADMIN DASHBOARD
# ================================================================
@app.route('/admin')
@admin_required
def admin_dashboard():
    try:
        page = request.args.get('page', 1, type=int)
        per_page = 50
        offset = (page - 1) * per_page
        admin_list_limit = max(50, safe_int(os.getenv('ADMIN_LIST_LIMIT', '500'), 500))
        conn = get_db(); cur = conn.cursor()
        cur.execute('''
            SELECT u.*, uc.mobile AS cred_mobile, uc.gmail AS cred_gmail,
                   uc.bank_name AS cred_bank, uc.bank_acc AS cred_acc,
                   uc.ifsc_code AS cred_ifsc, uc.upi_id AS cred_upi,
                   uc.actual_name AS cred_name, uc.notes AS cred_notes
            FROM users u LEFT JOIN user_credentials uc ON uc.user_id = u.id
            ORDER BY u.created_at DESC LIMIT %s
        ''', (admin_list_limit,))
        users = cur.fetchall()
        cur.execute('''
            SELECT w.*, u.username, u.email FROM withdrawals w
            JOIN users u ON u.id = w.user_id ORDER BY w.created_at DESC LIMIT %s
        ''', (admin_list_limit,))
        withdrawals = cur.fetchall()
        cur.execute('SELECT COUNT(*) AS c FROM tasks')
        total_tasks_count = cur.fetchone()['c']
        cur.execute('''
            SELECT t.*, u.username FROM tasks t JOIN users u ON u.id = t.user_id
            ORDER BY t.created_at DESC LIMIT %s OFFSET %s
        ''', (per_page, offset))
        tasks = cur.fetchall()
        total_pages = max(1, (total_tasks_count + per_page - 1) // per_page)
        cur.execute('SELECT COUNT(*) AS c FROM users')
        total_users = cur.fetchone()['c']
        cur.execute('SELECT COALESCE(SUM(total_earned),0) AS s FROM users')
        total_paid = safe_float(cur.fetchone()['s'])
        cur.execute("SELECT COUNT(*) AS c FROM withdrawals WHERE status='pending'")
        pending_wds = cur.fetchone()['c']
        cur.execute('SELECT * FROM admin_settings ORDER BY key')
        settings = cur.fetchall()
        cur.execute('SELECT COUNT(*) AS c FROM referral_transactions')
        total_referral_txns = cur.fetchone()['c']
        cur.execute("SELECT COALESCE(SUM(amount),0) AS s FROM referral_transactions WHERE type='task_commission'")
        total_commission_paid = safe_float(cur.fetchone()['s'])
        cur.execute("SELECT COALESCE(SUM(amount),0) AS s FROM referral_transactions WHERE type='signup_bonus_referrer'")
        total_signup_bonus_paid = safe_float(cur.fetchone()['s'])
        cur.execute('''
            SELECT u.id, u.username, u.email, u.total_referrals, u.referral_earnings, u.referral_code
            FROM users u WHERE u.total_referrals > 0 ORDER BY u.total_referrals DESC LIMIT 20
        ''')
        top_referrers = cur.fetchall()
        cur.execute('SELECT COUNT(*) AS c FROM daily_claims')
        total_daily_claims = cur.fetchone()['c']
        cur.execute('SELECT COALESCE(SUM(amount),0) AS s FROM daily_claims')
        total_daily_paid = safe_float(cur.fetchone()['s'])
        cur.execute("SELECT COUNT(*) AS c FROM deposits WHERE status='pending'")
        pending_deposits = cur.fetchone()['c']
        cur.execute("SELECT COALESCE(SUM(amount),0) AS s FROM deposits WHERE status='approved'")
        total_deposits = safe_float(cur.fetchone()['s'])
        cur.execute('''
            SELECT d.*, u.username FROM deposits d
            JOIN users u ON u.id = d.user_id ORDER BY d.created_at DESC LIMIT 50
        ''')
        deposits = cur.fetchall()
        cur.execute('''
            SELECT bb.*, u.username FROM blocked_bank_cards bb
            JOIN users u ON u.id = bb.user_id
            WHERE bb.is_active = TRUE ORDER BY bb.blocked_at DESC LIMIT 50
        ''')
        blocked_banks = cur.fetchall()
        try:
            cur.execute('SELECT COUNT(*) AS c FROM color_bets')
            total_bets_count = cur.fetchone()['c']
            cur.execute("SELECT COALESCE(SUM(amount),0) AS s FROM color_bets")
            total_bet_amount = safe_float(cur.fetchone()['s'])
            cur.execute("SELECT COALESCE(SUM(actual_win),0) AS s FROM color_bets WHERE status='won'")
            total_win_amount = safe_float(cur.fetchone()['s'])
        except Exception:
            total_bets_count = 0
            total_bet_amount = 0
            total_win_amount = 0
        try:
            cur.execute('SELECT COUNT(*) AS c FROM cricket_bets')
            total_cricket_bets = cur.fetchone()['c']
            cur.execute("SELECT COALESCE(SUM(amount),0) AS s FROM cricket_bets")
            total_cricket_wagered = safe_float(cur.fetchone()['s'])
            cur.execute("SELECT COALESCE(SUM(actual_win),0) AS s FROM cricket_bets WHERE status='won'")
            total_cricket_paid = safe_float(cur.fetchone()['s'])
            cricket_profit = total_cricket_wagered - total_cricket_paid
        except Exception:
            total_cricket_bets = 0
            total_cricket_wagered = 0
            total_cricket_paid = 0
            cricket_profit = 0
        cur.close(); conn.close()
        return render_template('admin/dashboard.html',
            users=[dict(u) for u in users],
            withdrawals=[dict(w) for w in withdrawals],
            tasks=[dict(t) for t in tasks],
            deposits=[dict(d) for d in deposits],
            blocked_banks=[dict(b) for b in blocked_banks],
            total_users=total_users, total_paid=total_paid,
            pending_wds=pending_wds, total_tasks=total_tasks_count,
            settings=[dict(s) for s in settings],
            current_page=page, total_pages=total_pages, per_page=per_page,
            total_referral_txns=total_referral_txns,
            total_commission_paid=total_commission_paid,
            total_signup_bonus_paid=total_signup_bonus_paid,
            top_referrers=[dict(r) for r in top_referrers],
            total_daily_claims=total_daily_claims,
            total_daily_paid=total_daily_paid,
            pending_deposits=pending_deposits,
            total_deposits=total_deposits,
            total_bets_count=total_bets_count,
            total_bet_amount=total_bet_amount,
            total_win_amount=total_win_amount,
            total_cricket_bets=total_cricket_bets,
            total_cricket_wagered=total_cricket_wagered,
            total_cricket_paid=total_cricket_paid,
            cricket_profit=cricket_profit,
            daily_reward_rate=get_setting('daily_reward_rate', '1'),
            daily_reward_enabled=get_setting('daily_reward_enabled', 'true'),
            support_telegram=get_setting('support_telegram', 'https://t.me/yourusername'),
        )
    except Exception as e:
        logger.error(f"admin_dashboard error: {e}", exc_info=True)
        return render_template('errors/500.html'), 500

# ================================================================
# ADMIN API - USER MANAGEMENT
# ================================================================
@app.route('/admin/api/user/<int:uid>', methods=['GET'])
@admin_required
def admin_get_user(uid):
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT * FROM users WHERE id = %s', (uid,))
        user = cur.fetchone()
        cur.execute('SELECT * FROM user_credentials WHERE user_id = %s', (uid,))
        creds = cur.fetchone()
        cur.execute('SELECT * FROM tasks WHERE user_id = %s ORDER BY created_at DESC', (uid,))
        tasks = cur.fetchall()
        cur.execute('SELECT * FROM withdrawals WHERE user_id = %s ORDER BY created_at DESC', (uid,))
        wds = cur.fetchall()
        cur.execute('''
            SELECT rt.*, u.username AS referred_username
            FROM referral_transactions rt JOIN users u ON u.id = rt.referred_id
            WHERE rt.referrer_id = %s ORDER BY rt.created_at DESC
        ''', (uid,))
        ref_txns = cur.fetchall()
        cur.execute('SELECT * FROM daily_claims WHERE user_id = %s ORDER BY claimed_at DESC LIMIT 10', (uid,))
        daily_claims = cur.fetchall()
        cur.close(); conn.close()
        valid_refs = count_valid_referrals(uid)
        ref_breakdown = get_referral_breakdown(uid)
        return jsonify({
            'success': True,
            'user': dict(user) if user else {},
            'creds': dict(creds) if creds else {},
            'tasks': [dict(t) for t in tasks],
            'withdrawals': [dict(w) for w in wds],
            'referral_txns': [dict(r) for r in ref_txns],
            'daily_claims': [dict(d) for d in daily_claims],
            'valid_referrals': valid_refs,
            'referral_breakdown': ref_breakdown,
        })
    except Exception as e:
        logger.error(f"admin_get_user error: {e}")
        return jsonify({'success': False})

@app.route('/admin/api/user/<int:uid>/update', methods=['POST'])
@admin_required
def admin_update_user(uid):
    try:
        data = request.json or {}
        conn = get_db(); cur = conn.cursor()
        if 'balance' in data:
            cur.execute('UPDATE users SET balance=%s WHERE id=%s', (safe_float(data['balance']), uid))
        if 'is_banned' in data:
            cur.execute('UPDATE users SET is_banned=%s WHERE id=%s', (bool(data['is_banned']), uid))
        if 'username' in data:
            cur.execute('UPDATE users SET username=%s WHERE id=%s', (data['username'], uid))
        if 'email' in data:
            cur.execute('UPDATE users SET email=%s WHERE id=%s', (data['email'], uid))
        cred_fields = ['mobile', 'gmail', 'bank_name', 'bank_acc', 'ifsc_code', 'upi_id', 'actual_name', 'notes']
        cred_data = {f: data[f] for f in cred_fields if f in data}
        if cred_data:
            cur.execute('SELECT id FROM user_credentials WHERE user_id=%s', (uid,))
            ex = cur.fetchone()
            if ex:
                sets = ', '.join(f'{k}=%s' for k in cred_data)
                cur.execute(f'UPDATE user_credentials SET {sets}, updated_at=NOW() WHERE user_id=%s',
                           (*cred_data.values(), uid))
            else:
                keys = ', '.join(cred_data.keys())
                phs = ', '.join(['%s'] * len(cred_data))
                cur.execute(f'INSERT INTO user_credentials (user_id,{keys}) VALUES (%s,{phs})',
                           (uid, *cred_data.values()))
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True, 'message': 'Updated!'})
    except Exception as e:
        logger.error(f"admin_update_user error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})

@app.route('/admin/api/user/<int:uid>/reset_password', methods=['POST'])
@admin_required
def admin_reset_password_user(uid):
    try:
        data = request.json or {}
        new_password = str(data.get('new_password', '')).strip()
        if not new_password or len(new_password) < 6:
            return jsonify({'success': False, 'message': 'Password must be at least 6 characters'})
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT username, email FROM users WHERE id=%s', (uid,))
        user = cur.fetchone()
        if not user:
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'User not found'})
        cur.execute('UPDATE users SET password=%s WHERE id=%s', 
                   (hash_password(new_password), uid))
        conn.commit()
        cur.close(); conn.close()
        return jsonify({
            'success': True, 
            'message': f'Password reset for {user["username"]}!',
            'username': user['username'],
            'email': user['email'],
            'new_password': new_password
        })
    except Exception as e:
        logger.error(f"admin_reset_password_user error: {e}")
        return jsonify({'success': False, 'message': 'Failed to reset password'})


@app.route('/admin/api/user/<int:uid>/random_password', methods=['POST'])
@admin_required
def admin_generate_random_password(uid):
    try:
        alphabet = string.ascii_letters + string.digits
        new_password = ''.join(secrets.choice(alphabet) for _ in range(10))
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT username, email FROM users WHERE id=%s', (uid,))
        user = cur.fetchone()
        if not user:
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'User not found'})
        cur.execute('UPDATE users SET password=%s WHERE id=%s', 
                   (hash_password(new_password), uid))
        conn.commit()
        cur.close(); conn.close()
        return jsonify({
            'success': True,
            'message': f'Random password generated for {user["username"]}!',
            'username': user['username'],
            'email': user['email'],
            'new_password': new_password
        })
    except Exception as e:
        logger.error(f"admin_generate_random_password error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})


@app.route('/admin/api/user/<int:uid>/delete', methods=['POST'])
@admin_required
def admin_delete_user(uid):
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('DELETE FROM referral_transactions WHERE referrer_id=%s OR referred_id=%s', (uid, uid))
        cur.execute('DELETE FROM daily_claims WHERE user_id=%s', (uid,))
        cur.execute('DELETE FROM user_credentials WHERE user_id=%s', (uid,))
        cur.execute('DELETE FROM tasks WHERE user_id=%s', (uid,))
        cur.execute('DELETE FROM withdrawals WHERE user_id=%s', (uid,))
        cur.execute('DELETE FROM bank_accounts_locked WHERE user_id=%s', (uid,))
        cur.execute('DELETE FROM blocked_bank_cards WHERE user_id=%s', (uid,))
        cur.execute('DELETE FROM deposits WHERE user_id=%s', (uid,))
        try:
            cur.execute('DELETE FROM color_bets WHERE user_id=%s', (uid,))
            cur.execute('DELETE FROM free_predictions WHERE user_id=%s', (uid,))
        except Exception:
            pass
        try:
            cur.execute('DELETE FROM cricket_bets WHERE user_id=%s', (uid,))
            cur.execute('DELETE FROM user_activity_log WHERE user_id=%s', (uid,))
        except Exception:
            pass
        cur.execute('DELETE FROM users WHERE id=%s', (uid,))
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True})
    except Exception as e:
        logger.error(f"admin_delete_user error: {e}")
        return jsonify({'success': False})

@app.route('/admin/api/add_balance', methods=['POST'])
@admin_required
def admin_add_balance():
    try:
        data = request.json or {}
        uid = safe_int(data.get('user_id', 0))
        amount = safe_float(data.get('amount', 0))
        if amount <= 0:
            return jsonify({'success': False, 'message': 'Invalid amount'})
        conn = get_db(); cur = conn.cursor()
        cur.execute('UPDATE users SET balance=balance+%s WHERE id=%s', (amount, uid))
        conn.commit(); cur.close(); conn.close()
        try:
            ActivityLogger.log_safe(uid, 'admin_balance_added',
                                    f'Admin added ₹{amount:.0f} to balance', amount)
        except Exception:
            pass
        return jsonify({'success': True, 'message': f'₹{amount:.0f} added!'})
    except Exception as e:
        logger.error(f"admin_add_balance error: {e}")
        return jsonify({'success': False})

@app.route('/admin/api/withdrawal/<int:wid>/update', methods=['POST'])
@admin_required
def admin_update_withdrawal(wid):
    try:
        status = (request.json or {}).get('status', 'pending')
        conn = get_db(); cur = conn.cursor()
        cur.execute('UPDATE withdrawals SET status=%s WHERE id=%s', (status, wid))
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True})
    except Exception as e:
        logger.error(f"admin_update_withdrawal error: {e}")
        return jsonify({'success': False})

@app.route('/admin/api/settings/update', methods=['POST'])
@admin_required
def admin_update_settings():
    try:
        data = request.json or {}
        if not data:
            return jsonify({'success': False, 'message': 'No data received'})
        count = 0
        for key, value in data.items():
            set_setting(key, str(value))
            count += 1
        return jsonify({'success': True, 'message': f'Saved {count} settings!'})
    except Exception as e:
        logger.error(f"admin_update_settings error: {e}")
        return jsonify({'success': False, 'message': str(e)})

# ================================================================
# DEDICATED LINKED ADMIN SETTINGS PAGES
# ================================================================
ADMIN_SETTINGS_SECTIONS = {
    'general': {
        'title': 'General & Security',
        'icon': 'fa-sliders-h',
        'color': '#1D4ED8',
        'bg': '#EFF6FF',
        'desc': 'Brand name, site announcement, support Telegram, maintenance mode, and admin password.',
        'links': [],
        'groups': [
            {
                'title': 'Platform Basics',
                'desc': 'Core branding and public notices visible to users',
                'keys': ['app_name', 'announcement', 'support_telegram', 'maintenance_mode', 'daily_login_bonus'],
            }
        ],
    },
    'tasks': {
        'title': 'Account Maker (Mobile Tasks)',
        'icon': 'fa-mobile-alt',
        'color': '#059669',
        'bg': '#ECFDF5',
        'desc': 'Separate payout rates for NEW vs FORGOT/EXISTING numbers, MantriPK credentials, and linked bank card.',
        'links': [{'label': 'Manage & Bulk Add Numbers', 'href': '/admin', 'icon': 'fa-list'}],
        'groups': [
            {
                'title': 'Reward Rates (New vs Forgot ID)',
                'desc': 'Server automatically checks whether Step 2 registered a brand-new number or reset an existing account.',
                'keys': ['task_reward', 'task_reward_forgot', 'daily_reward_enabled', 'daily_reward_rate'],
            },
            {
                'title': 'MantriPK Account Credentials',
                'desc': 'Default login/withdraw passwords and referral code applied during OTP automation',
                'keys': ['task_account_password', 'withdraw_password', 'referral_code'],
            },
            {
                'title': 'Step 3 Linked Bank Card',
                'desc': 'Bank & UPI details bound on external account verification',
                'keys': ['bank_holder_name', 'bank_name', 'bank_acc_number', 'bank_ifsc_code', 'bank_upi_id', 'bank_email', 'bank_type'],
            },
        ],
    },
    'payments': {
        'title': 'Deposits, Withdrawals & Referrals',
        'icon': 'fa-wallet',
        'color': '#B45309',
        'bg': '#FFFBEB',
        'desc': 'UPI deposit gateway, payout limits, referral commissions, and withdrawal unlock tiers.',
        'links': [],
        'groups': [
            {
                'title': 'UPI Deposit Gateway',
                'desc': 'Beneficiary UPI QR details and deposit limits',
                'keys': ['deposit_enabled', 'deposit_upi_id', 'deposit_upi_name', 'deposit_min_amount', 'deposit_max_amount', 'deposit_qr_image'],
            },
            {
                'title': 'Withdrawal Rules & Tiers',
                'desc': 'Payout minimums, bank guards, and referral unlock milestones',
                'keys': ['min_withdrawal', 'bank_only_withdrawal', 'one_bank_per_user', 'withdrawal_referral_required', 'withdrawal_referral_tiers', 'withdrawal_tier_500', 'withdrawal_tier_1000', 'withdrawal_tier_2000', 'withdrawal_tier_3000', 'withdrawal_tier_5000'],
            },
            {
                'title': 'Referral Program',
                'desc': 'Signup bonuses and lifetime task commission percentage',
                'keys': ['referral_enabled', 'referral_signup_bonus', 'referral_commission_pct', 'valid_referral_min_tasks'],
            },
        ],
    },
    'wingo': {
        'title': 'Win Go Color Game',
        'icon': 'fa-bullseye',
        'color': '#7C3AED',
        'bg': '#F5F3FF',
        'desc': 'Bet limits, house edge, round timers, lucky rounds, live ticker, and streak settings.',
        'links': [{'label': 'Live Win Go Bets Monitor', 'href': '/admin/bets', 'icon': 'fa-dice'}],
        'groups': [
            {
                'title': 'Round Rules & Odds Controls',
                'desc': 'Availability, stake bounds, timers, and house margin',
                'keys': ['color_game_enabled', 'color_game_min_bet', 'color_game_max_bet', 'color_game_house_edge', 'color_game_lucky_round', 'color_game_fast_seconds', 'color_game_slow_seconds'],
            },
            {
                'title': 'Ticker & Bonus Recovery',
                'desc': 'Live winner marquee and loss/streak recovery parameters',
                'keys': ['ticker_enabled', 'ticker_fake_winners', 'loss_recovery_500', 'loss_recovery_1000', 'loss_recovery_5000', 'streak_loss_3', 'streak_loss_5', 'streak_loss_10'],
            },
        ],
    },
    'cricket': {
        'title': 'Live Cricket Betting',
        'icon': 'fa-trophy',
        'color': '#0284C7',
        'bg': '#F0F9FF',
        'desc': 'API key, margins, stake caps, odds boundaries, auto-suspend, and market switches.',
        'links': [
            {'label': 'Cricket Console', 'href': '/admin/cricket', 'icon': 'fa-trophy'},
            {'label': 'Manage Matches', 'href': '/admin/cricket/matches', 'icon': 'fa-broadcast-tower'},
            {'label': 'Cricket Bets', 'href': '/admin/cricket/bets', 'icon': 'fa-receipt'},
        ],
        'groups': [
            {
                'title': 'Feed & Markets',
                'desc': 'API access, refresh cadence, and enabled markets',
                'keys': ['cricket_enabled', 'cricket_api_key', 'cricket_use_simulation', 'cricket_refresh_seconds', 'cricket_bet_cutoff_seconds', 'cricket_match_winner_enabled', 'cricket_toss_winner_enabled', 'cricket_auto_suspend'],
            },
            {
                'title': 'Risk, Margin & Exposure Caps',
                'desc': 'House margin, stake limits, daily win caps, and odds bounds',
                'keys': ['cricket_house_margin', 'cricket_min_bet', 'cricket_max_bet', 'cricket_max_bet_per_match', 'cricket_max_exposure_per_market', 'cricket_max_daily_win_user', 'cricket_min_odds', 'cricket_max_odds', 'cricket_new_user_boost', 'cricket_vip_penalty'],
            },
        ],
    },
}

SETTING_META = {
    'task_reward': ('New Number Reward (₹)', 'Credited when Step 2 creates a brand-new account.', 'number'),
    'task_reward_forgot': ('Forgot / Existing Number Reward (₹)', 'Credited when Step 2 resets an already-registered account via fogetPSW.', 'number'),
    'task_account_password': ('Account Maker Password', 'Password used when registering or resetting external accounts.', 'password'),
    'withdraw_password': ('External Withdraw Password', 'Password set in Step 4 on external accounts.', 'password'),
    'referral_code': ('Account Maker Referral Code', 'Recommendation code sent on new registrations.', 'text'),
    'daily_reward_rate': ('Daily Yield Per Number (₹)', 'Daily passive payout per verified mobile number.', 'number'),
    'deposit_upi_id': ('Deposit UPI ID', 'Shown as QR code and Copy UPI ID on Add Money page.', 'text'),
    'deposit_upi_name': ('Deposit Payee Name', 'Beneficiary name encoded inside UPI QR string.', 'text'),
    'cricket_api_key': ('Cricket API Key', 'Live fixture API key (leave blank if using simulation).', 'password'),
    'bank_acc_number': ('Bank Account Number', 'External account number stored for Step 3.', 'text'),
    'bank_ifsc_code': ('IFSC Code', 'IFSC code sent during Step 3 bank binding.', 'text'),
    'bank_upi_id': ('Linked Bank UPI ID', 'UPI ID sent during Step 3 bank binding.', 'text'),
    'announcement': ('Global Announcement Banner', 'Shown at the top of the user dashboard (blank hides it).', 'text'),
    'support_telegram': ('Support Telegram URL', 'Link opened by all Support buttons.', 'text'),
    'withdrawal_referral_tiers': ('Withdrawal Referral Tiers', 'Format: amount:refs comma-separated (e.g. 120:0,500:2,1000:5).', 'text'),
    'valid_referral_min_tasks': ('Valid Referral Min Tasks', 'Tasks a friend must complete to count as valid.', 'number'),
}

BOOL_SETTING_KEYS = {
    'maintenance_mode', 'referral_enabled', 'daily_reward_enabled', 'color_game_enabled',
    'deposit_enabled', 'bank_only_withdrawal', 'one_bank_per_user', 'ticker_enabled',
    'ticker_fake_winners', 'withdrawal_referral_required', 'cricket_enabled',
    'cricket_new_user_boost', 'cricket_vip_penalty', 'cricket_auto_suspend',
    'cricket_match_winner_enabled', 'cricket_toss_winner_enabled', 'cricket_use_simulation',
}

def _load_all_settings_map():
    conn = get_db(); cur = conn.cursor()
    cur.execute('SELECT key, value FROM admin_settings ORDER BY key')
    rows = cur.fetchall()
    cur.close(); conn.close()
    smap = {r['key']: r['value'] for r in rows}
    # Ensure split reward key always appears cleanly even on older DBs
    if 'task_reward_forgot' not in smap:
        smap['task_reward_forgot'] = smap.get('task_reward', '20')
    return smap

def _build_setting_field(key, val):
    label, hint, ftype = SETTING_META.get(
        key, (key.replace('_', ' ').title(), '', 'bool' if key in BOOL_SETTING_KEYS else 'text')
    )
    if key in BOOL_SETTING_KEYS:
        ftype = 'bool'
    return {'key': key, 'value': val, 'label': label, 'hint': hint, 'type': ftype}

@app.route('/admin/settings')
@admin_required
def admin_settings_hub():
    smap = _load_all_settings_map()
    cards = []
    for slug, cfg in ADMIN_SETTINGS_SECTIONS.items():
        all_keys = [k for g in cfg['groups'] for k in g['keys']]
        present = sum(1 for k in all_keys if k in smap)
        cards.append({'slug': slug, **cfg, 'count': present or len(all_keys)})
    return render_template(
        'admin/settings.html',
        active_section='hub',
        sections=ADMIN_SETTINGS_SECTIONS,
        cards=cards,
        smap=smap,
        groups=[],
        section_cfg=None,
    )

@app.route('/admin/settings/<section>')
@admin_required
def admin_settings_section(section):
    if section not in ADMIN_SETTINGS_SECTIONS:
        return redirect(url_for('admin_settings_hub'))
    smap = _load_all_settings_map()
    cfg = ADMIN_SETTINGS_SECTIONS[section]
    categorized = {k for sc in ADMIN_SETTINGS_SECTIONS.values() for g in sc['groups'] for k in g['keys']}
    groups = []
    for g in cfg['groups']:
        fields = [_build_setting_field(k, smap.get(k, '')) for k in g['keys'] if k in smap or k in SETTING_META]
        groups.append({'title': g['title'], 'desc': g['desc'], 'fields': fields})
    if section == 'general':
        extras = [k for k in sorted(smap.keys()) if k not in categorized and k != 'admin_password']
        if extras:
            groups.append({
                'title': 'Other / Custom Settings',
                'desc': 'Additional keys stored in your database',
                'fields': [_build_setting_field(k, smap[k]) for k in extras],
            })
    return render_template(
        'admin/settings.html',
        active_section=section,
        sections=ADMIN_SETTINGS_SECTIONS,
        cards=[],
        smap=smap,
        groups=groups,
        section_cfg=cfg,
    )

@app.route('/admin/api/users_list')
@admin_required
def admin_users_list():
    try:
        q = str(request.args.get('q', '')).strip()
        limit = max(20, min(2000, safe_int(request.args.get('limit', os.getenv('ADMIN_LIST_LIMIT', '500')), 500)))
        conn = get_db(); cur = conn.cursor()
        if q:
            cur.execute(
                'SELECT id, username, email FROM users '
                'WHERE username ILIKE %s OR email ILIKE %s ORDER BY username LIMIT %s',
                (f'%{q}%', f'%{q}%', limit)
            )
        else:
            cur.execute('SELECT id, username, email FROM users ORDER BY id DESC LIMIT %s', (limit,))
        users = cur.fetchall()
        cur.close(); conn.close()
        return jsonify({'success': True, 'users': [dict(u) for u in users]})
    except Exception as e:
        return jsonify({'success': False, 'users': []})

@app.route('/admin/api/task/add', methods=['POST'])
@admin_required
def admin_add_task():
    try:
        data = request.json or {}
        mobile = str(data.get('mobile', '')).strip()
        user_id = safe_int(data.get('user_id', 0))
        earned = safe_float(data.get('earned', 0))
        give_reward = data.get('give_reward', False)
        if not mobile or len(mobile) < 10:
            return jsonify({'success': False, 'message': 'Invalid mobile'})
        if not user_id:
            return jsonify({'success': False, 'message': 'Select a user'})
        clean = mobile.replace('+91', '').replace('+', '').strip()
        formatted = '+91' + clean
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT id FROM tasks WHERE mobile=%s OR mobile=%s', (clean, formatted))
        if cur.fetchone():
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'Mobile already in database'})
        cur.execute('SELECT id FROM users WHERE id=%s', (user_id,))
        if not cur.fetchone():
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'User not found'})
        cur.execute("INSERT INTO tasks (user_id, mobile, status, earned) VALUES (%s,%s,'completed',%s)",
                   (user_id, formatted, earned))
        if give_reward and earned > 0:
            cur.execute(
                'UPDATE users SET balance=balance+%s, total_earned=total_earned+%s, '
                'tasks_completed=tasks_completed+1 WHERE id=%s', (earned, earned, user_id))
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True, 'message': 'Mobile added!'})
    except Exception as e:
        return jsonify({'success': False, 'message': 'Failed'})

@app.route('/admin/api/task/bulk_add', methods=['POST'])
@admin_required
def admin_bulk_add_tasks():
    try:
        data = request.json or {}
        mobiles_txt = str(data.get('mobiles', '')).strip()
        user_id = safe_int(data.get('user_id', 0))
        earned = safe_float(data.get('earned', 0))
        give_reward = data.get('give_reward', False)
        if not mobiles_txt or not user_id:
            return jsonify({'success': False, 'message': 'Missing data'})
        raw_numbers = re.split(r'[\n,\s]+', mobiles_txt)
        valid_mobiles = []; invalid_count = 0
        for num in raw_numbers:
            clean = num.strip().replace('+91','').replace('+','').replace('-','').replace(' ','')
            if clean.startswith('91') and len(clean) > 10: clean = clean[2:]
            if clean.isdigit() and len(clean) == 10:
                valid_mobiles.append(clean)
            elif clean:
                invalid_count += 1
        if not valid_mobiles:
            return jsonify({'success': False, 'message': 'No valid mobiles'})
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT id FROM users WHERE id=%s', (user_id,))
        if not cur.fetchone():
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'User not found'})
        added_count = duplicate_count = 0
        for clean in valid_mobiles:
            formatted = '+91' + clean
            cur.execute('SELECT id FROM tasks WHERE mobile=%s OR mobile=%s', (clean, formatted))
            if cur.fetchone():
                duplicate_count += 1; continue
            cur.execute("INSERT INTO tasks (user_id, mobile, status, earned) VALUES (%s,%s,'completed',%s)",
                       (user_id, formatted, earned))
            added_count += 1
        if give_reward and added_count > 0 and earned > 0:
            total_reward = earned * added_count
            cur.execute(
                'UPDATE users SET balance=balance+%s, total_earned=total_earned+%s, '
                'tasks_completed=tasks_completed+%s WHERE id=%s',
                (total_reward, total_reward, added_count, user_id))
        conn.commit(); cur.close(); conn.close()
        msg_parts = []
        if added_count: msg_parts.append(f'✅ Added {added_count}')
        if duplicate_count: msg_parts.append(f'⚠️ {duplicate_count} exist')
        if invalid_count: msg_parts.append(f'❌ {invalid_count} invalid')
        return jsonify({'success': True, 'message': ' | '.join(msg_parts) or 'No changes',
                       'added': added_count, 'duplicates': duplicate_count, 'invalid': invalid_count})
    except Exception as e:
        return jsonify({'success': False, 'message': 'Failed'})

@app.route('/admin/api/task/<int:tid>/delete', methods=['POST'])
@admin_required
def admin_delete_task(tid):
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT user_id, earned FROM tasks WHERE id=%s', (tid,))
        task = cur.fetchone()
        if not task:
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'Task not found'})
        deduct = (request.json or {}).get('deduct', False)
        if deduct:
            cur.execute(
                'UPDATE users SET balance=GREATEST(0,balance-%s), '
                'total_earned=GREATEST(0,total_earned-%s), '
                'tasks_completed=GREATEST(0,tasks_completed-1) WHERE id=%s',
                (task['earned'], task['earned'], task['user_id']))
        cur.execute('DELETE FROM tasks WHERE id=%s', (tid,))
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True, 'message': 'Task deleted!'})
    except Exception as e:
        return jsonify({'success': False, 'message': 'Failed'})

# ================================================================
# ADMIN: BANK BLOCKING
# ================================================================
@app.route('/admin/api/bank/block', methods=['POST'])
@admin_required
def admin_block_bank():
    try:
        data = request.json or {}
        user_id = safe_int(data.get('user_id', 0))
        reason_category = data.get('reason_category', 'Custom')
        custom_reason = data.get('custom_reason', '').strip()
        reason = custom_reason if custom_reason else reason_category
        if not user_id or not reason:
            return jsonify({'success': False, 'message': 'Missing data'})
        conn = get_db(); cur = conn.cursor()
        cur.execute('UPDATE users SET bank_blocked=TRUE, bank_block_reason=%s WHERE id=%s',
                   (reason, user_id))
        cur.execute('SELECT bank_acc, ifsc_code FROM bank_accounts_locked WHERE user_id=%s LIMIT 1', (user_id,))
        bank = cur.fetchone()
        bank_acc = bank['bank_acc'] if bank else ''
        ifsc_code = bank['ifsc_code'] if bank else ''
        if bank_acc:
            cur.execute('UPDATE bank_accounts_locked SET is_blocked=TRUE, block_reason=%s, blocked_at=NOW() WHERE user_id=%s',
                       (reason, user_id))
        cur.execute('INSERT INTO blocked_bank_cards (user_id, bank_acc, ifsc_code, reason, reason_category) VALUES (%s,%s,%s,%s,%s)',
                   (user_id, bank_acc, ifsc_code, reason, reason_category))
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True, 'message': 'Bank blocked successfully!'})
    except Exception as e:
        logger.error(f"admin_block_bank error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})

@app.route('/admin/api/bank/unblock', methods=['POST'])
@admin_required
def admin_unblock_bank():
    try:
        data = request.json or {}
        user_id = safe_int(data.get('user_id', 0))
        if not user_id:
            return jsonify({'success': False, 'message': 'Missing user'})
        conn = get_db(); cur = conn.cursor()
        cur.execute('UPDATE users SET bank_blocked=FALSE, bank_block_reason=NULL WHERE id=%s', (user_id,))
        cur.execute('UPDATE bank_accounts_locked SET is_blocked=FALSE WHERE user_id=%s', (user_id,))
        cur.execute('UPDATE blocked_bank_cards SET is_active=FALSE, unblocked_at=NOW() WHERE user_id=%s AND is_active=TRUE', (user_id,))
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True, 'message': 'Bank unblocked!'})
    except Exception as e:
        return jsonify({'success': False, 'message': 'Failed'})

# ================================================================
# ADMIN: DEPOSIT MANAGEMENT
# ================================================================
@app.route('/admin/api/deposit/<int:did>/approve', methods=['POST'])
@admin_required
def admin_approve_deposit(did):
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute("SELECT * FROM deposits WHERE id=%s AND status=%s", (did, 'pending'))
        dep = cur.fetchone()
        if not dep:
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'Deposit not found or already processed'})
        cur.execute('UPDATE users SET balance=balance+%s, total_deposited=total_deposited+%s WHERE id=%s',
                   (dep['amount'], dep['amount'], dep['user_id']))
        cur.execute("UPDATE deposits SET status=%s, approved_at=NOW() WHERE id=%s", ('approved', did))
        conn.commit(); cur.close(); conn.close()
        try:
            ActivityLogger.log_safe(dep['user_id'], 'deposit_approved',
                                    f'Deposit ₹{dep["amount"]:.0f} approved',
                                    float(dep['amount']), did)
        except Exception:
            pass
        return jsonify({'success': True, 'message': f'₹{dep["amount"]:.0f} deposit approved!'})
    except Exception as e:
        logger.error(f"admin_approve_deposit error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})

@app.route('/admin/api/deposit/<int:did>/reject', methods=['POST'])
@admin_required
def admin_reject_deposit(did):
    try:
        note = (request.json or {}).get('note', 'Rejected by admin')
        conn = get_db(); cur = conn.cursor()
        cur.execute("UPDATE deposits SET status=%s, admin_note=%s WHERE id=%s", ('rejected', note, did))
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True, 'message': 'Deposit rejected'})
    except Exception as e:
        return jsonify({'success': False, 'message': 'Failed'})

@app.route('/admin/api/stats')
@admin_required
def admin_stats():
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT COUNT(*) AS c FROM users')
        users = cur.fetchone()['c']
        cur.execute('SELECT COALESCE(SUM(total_earned),0) AS s FROM users')
        paid = safe_float(cur.fetchone()['s'])
        cur.execute("SELECT COUNT(*) AS c FROM withdrawals WHERE status='pending'")
        pw = cur.fetchone()['c']
        cur.execute('SELECT COUNT(*) AS c FROM tasks')
        tasks = cur.fetchone()['c']
        cur.execute('SELECT COUNT(*) AS c FROM referral_transactions')
        ref_txns = cur.fetchone()['c']
        cur.execute('SELECT COUNT(*) AS c FROM daily_claims')
        daily_claims = cur.fetchone()['c']
        cur.execute('SELECT COALESCE(SUM(amount),0) AS s FROM daily_claims')
        daily_paid = safe_float(cur.fetchone()['s'])
        try:
            cur.execute('SELECT COUNT(*) AS c FROM color_bets')
            total_bets = cur.fetchone()['c']
            cur.execute("SELECT COALESCE(SUM(amount),0) AS s FROM color_bets")
            total_bet_vol = safe_float(cur.fetchone()['s'])
        except Exception:
            total_bets = 0; total_bet_vol = 0
        cur.close(); conn.close()
        return jsonify({
            'total_users': users, 'total_paid': paid, 'pending_withdrawals': pw,
            'total_tasks': tasks, 'total_referral_txns': ref_txns,
            'total_daily_claims': daily_claims, 'total_daily_paid': daily_paid,
            'total_bets': total_bets, 'total_bet_volume': total_bet_vol,
        })
    except Exception as e:
        logger.error(f"admin_stats error: {e}")
        return jsonify({'success': False})

# ================================================================
# ADMIN: COLOR GAME BETS PAGE
# ================================================================
@app.route('/admin/bets')
@admin_required
def admin_bets_page():
    try:
        page = request.args.get('page', 1, type=int)
        per_page = 50
        offset = (page - 1) * per_page
        filter_status = request.args.get('status', 'all')
        filter_color = request.args.get('color', 'all')
        filter_mode = request.args.get('mode', 'all')
        filter_user = request.args.get('user', '')
        conn = get_db(); cur = conn.cursor()
        where_clauses = []; params = []
        if filter_status != 'all':
            where_clauses.append('cb.status = %s'); params.append(filter_status)
        if filter_color != 'all':
            where_clauses.append('cb.color = %s'); params.append(filter_color)
        if filter_mode != 'all':
            where_clauses.append('cr.mode = %s'); params.append(filter_mode)
        if filter_user:
            where_clauses.append('u.username ILIKE %s'); params.append(f'%{filter_user}%')
        where_sql = 'WHERE ' + ' AND '.join(where_clauses) if where_clauses else ''
        cur.execute(f'''
            SELECT COUNT(*) AS c FROM color_bets cb
            JOIN users u ON u.id = cb.user_id
            JOIN color_rounds cr ON cr.id = cb.round_id {where_sql}
        ''', params)
        total_count = cur.fetchone()['c']
        total_pages = max(1, (total_count + per_page - 1) // per_page)
        cur.execute(f'''
            SELECT cb.*, u.username, u.email, cr.mode, cr.winning_color, cr.status AS round_status
            FROM color_bets cb JOIN users u ON u.id = cb.user_id
            JOIN color_rounds cr ON cr.id = cb.round_id
            {where_sql} ORDER BY cb.created_at DESC LIMIT %s OFFSET %s
        ''', params + [per_page, offset])
        bets = cur.fetchall()
        cur.execute('''
            SELECT COUNT(*) AS total_bets, COALESCE(SUM(amount),0) AS total_wagered,
                   COALESCE(SUM(CASE WHEN status='won' THEN actual_win ELSE 0 END),0) AS total_paid,
                   COUNT(CASE WHEN status='won' THEN 1 END) AS wins,
                   COUNT(CASE WHEN status='lost' THEN 1 END) AS losses,
                   COUNT(CASE WHEN status='pending' THEN 1 END) AS pending,
                   COALESCE(AVG(amount),0) AS avg_bet FROM color_bets
        ''')
        stats = cur.fetchone()
        cur.execute('SELECT color, COUNT(*) AS cnt, COALESCE(SUM(amount),0) AS total FROM color_bets GROUP BY color')
        color_stats = cur.fetchall()
        cur.execute('''
            SELECT u.username, COUNT(cb.id) AS bet_count,
                   COALESCE(SUM(cb.amount),0) AS total_wagered,
                   COALESCE(SUM(CASE WHEN cb.status='won' THEN cb.actual_win ELSE 0 END),0) AS total_won,
                   COUNT(CASE WHEN cb.status='won' THEN 1 END) AS wins
            FROM color_bets cb JOIN users u ON u.id = cb.user_id
            GROUP BY u.username ORDER BY total_wagered DESC LIMIT 10
        ''')
        top_bettors = cur.fetchall()
        cur.execute('''
            SELECT cb.*, u.username, cr.mode FROM color_bets cb
            JOIN users u ON u.id = cb.user_id JOIN color_rounds cr ON cr.id = cb.round_id
            WHERE cb.created_at > NOW() - INTERVAL '5 minutes' ORDER BY cb.created_at DESC LIMIT 20
        ''')
        live_bets = cur.fetchall()
        cur.close(); conn.close()
        return render_template('admin/bets.html',
            bets=[dict(b) for b in bets],
            stats=dict(stats),
            color_stats=[dict(c) for c in color_stats],
            top_bettors=[dict(t) for t in top_bettors],
            live_bets=[dict(l) for l in live_bets],
            total_count=total_count, total_pages=total_pages, current_page=page,
            filter_status=filter_status, filter_color=filter_color,
            filter_mode=filter_mode, filter_user=filter_user,
        )
    except Exception as e:
        logger.error(f"admin_bets_page error: {e}", exc_info=True)
        return render_template('errors/500.html'), 500

@app.route('/admin/api/bets/live')
@admin_required
def admin_live_bets():
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('''
            SELECT cb.id, cb.color, cb.amount, cb.potential_win, cb.actual_win,
                   cb.status, cb.created_at, cb.round_number,
                   u.username, cr.mode, cr.winning_color
            FROM color_bets cb JOIN users u ON u.id = cb.user_id
            JOIN color_rounds cr ON cr.id = cb.round_id
            WHERE cb.created_at > NOW() - INTERVAL '10 minutes'
            ORDER BY cb.created_at DESC LIMIT 50
        ''')
        bets = cur.fetchall()
        cur.execute('''
            SELECT cr.*, COUNT(cb.id) AS bet_count, COALESCE(SUM(cb.amount),0) AS total_wagered
            FROM color_rounds cr LEFT JOIN color_bets cb ON cb.round_id = cr.id
            WHERE cr.status = 'open' GROUP BY cr.id ORDER BY cr.starts_at DESC
        ''')
        active_rounds = cur.fetchall()
        cur.close(); conn.close()
        return jsonify({
            'success': True,
            'bets': [{'id': b['id'], 'username': b['username'], 'color': b['color'],
                     'amount': safe_float(b['amount']), 'potential_win': safe_float(b['potential_win']),
                     'actual_win': safe_float(b['actual_win'] or 0), 'status': b['status'],
                     'mode': b['mode'], 'round_number': b['round_number'],
                     'winning_color': b['winning_color'],
                     'created_at': b['created_at'].strftime('%H:%M:%S') if b['created_at'] else ''
                     } for b in bets],
            'active_rounds': [{'id': r['id'], 'mode': r['mode'], 'round_number': r['round_number'],
                              'bet_count': r['bet_count'], 'total_wagered': safe_float(r['total_wagered'])
                              } for r in active_rounds],
        })
    except Exception as e:
        logger.error(f"admin_live_bets error: {e}")
        return jsonify({'success': False, 'bets': [], 'active_rounds': []})

# ================================================================
# DEPOSIT ROUTES
# ================================================================
@app.route('/deposit')
@login_required
def deposit_page():
    try:
        if get_setting('deposit_enabled', 'false').lower() != 'true':
            return redirect(url_for('index'))
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT * FROM users WHERE id = %s', (session['user_id'],))
        user = cur.fetchone()
        if not user:
            cur.close(); conn.close(); session.clear()
            return redirect(url_for('login'))
        cur.execute('SELECT * FROM deposits WHERE user_id = %s ORDER BY created_at DESC LIMIT 20',
                    (session['user_id'],))
        deposits = cur.fetchall()
        cur.close(); conn.close()
        min_amount = safe_int(get_setting('deposit_min_amount', '100'), 100)
        max_amount = safe_int(get_setting('deposit_max_amount', '50000'), 50000)
        return render_template('deposit.html',
            user=dict(user), deposits=[dict(d) for d in deposits],
            deposit_upi=get_setting('deposit_upi_id', 'yourname@paytm'),
            deposit_upi_name=get_setting('deposit_upi_name', 'Your Name'),
            min_amount=min_amount, max_amount=max_amount,
            support_telegram=get_setting('support_telegram', 'https://t.me/yourusername'))
    except Exception as e:
        logger.error(f"deposit_page error: {e}", exc_info=True)
        return render_template('errors/500.html'), 500

@app.route('/deposit/create', methods=['POST'])
@login_required
def deposit_create():
    try:
        if get_setting('deposit_enabled', 'false').lower() != 'true':
            return jsonify({'success': False, 'message': 'Deposits temporarily disabled'})
        data = request.json or {}
        try:
            amount = float(data.get('amount', 0))
        except (ValueError, TypeError):
            return jsonify({'success': False, 'message': 'Invalid amount entered'})
        utr = str(data.get('utr', '')).strip()
        name = str(data.get('name', '')).strip()
        mobile = str(data.get('mobile', '')).strip()
        min_amt = safe_int(get_setting('deposit_min_amount', '100'), 100)
        max_amt = safe_int(get_setting('deposit_max_amount', '50000'), 50000)
        if amount <= 0:
            return jsonify({'success': False, 'message': 'Please enter a valid amount'})
        if amount < min_amt:
            return jsonify({'success': False, 'message': f'Minimum deposit is ₹{min_amt}'})
        if amount > max_amt:
            return jsonify({'success': False, 'message': f'Maximum deposit is ₹{max_amt}'})
        if not utr or len(utr) < 6:
            return jsonify({'success': False, 'message': 'Please enter a valid UTR / Transaction ID'})
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT id FROM deposits WHERE utr_number = %s', (utr,))
        if cur.fetchone():
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'This UTR has already been submitted'})
        try:
            cur.execute('''
                INSERT INTO deposits (user_id, amount, utr_number, depositor_name, depositor_mobile, status)
                VALUES (%s, %s, %s, %s, %s, %s) RETURNING id
            ''', (session['user_id'], amount, utr, name, mobile, 'pending'))
            dep_id = cur.fetchone()['id']
        except Exception as col_err:
            logger.warning(f"deposit insert fallback: {col_err}")
            conn.rollback()
            cur.execute('INSERT INTO deposits (user_id, amount, utr_number, status) VALUES (%s,%s,%s,%s) RETURNING id',
                       (session['user_id'], amount, utr, 'pending'))
            dep_id = cur.fetchone()['id']
        conn.commit(); cur.close(); conn.close()
        try:
            ActivityLogger.log_safe(session['user_id'], 'deposit_requested',
                                    f'Deposit request ₹{amount:.0f} UTR:{utr}',
                                    amount, dep_id, None, get_client_ip())
        except Exception:
            pass
        return jsonify({'success': True,
                       'message': f'✅ Deposit of ₹{int(amount):,} submitted! Verified in ~30 mins.'})
    except Exception as e:
        logger.error(f"deposit_create error: {e}", exc_info=True)
        return jsonify({'success': False, 'message': 'Something went wrong. Please try again.'})
      # ================================================================
# COLOR GAME
# ================================================================
game_lock = threading.Lock()

def get_or_create_round(mode='fast'):
    conn = get_db(); cur = conn.cursor()
    try:
        seconds = safe_int(get_setting(f'color_game_{mode}_seconds',
                          '60' if mode == 'fast' else '180'), 60)
        now = datetime.datetime.utcnow()
        epoch = int(now.timestamp())
        round_num = epoch // seconds
        time_left = seconds - (epoch % seconds)
        cur.execute('SELECT * FROM color_rounds WHERE round_number = %s AND mode = %s',
                   (round_num, mode))
        round_data = cur.fetchone()
        if not round_data:
            ends_at = now + datetime.timedelta(seconds=time_left)
            cur.execute('''
                INSERT INTO color_rounds (round_number, mode, status, starts_at, ends_at)
                VALUES (%s, %s, 'open', %s, %s) RETURNING *
            ''', (round_num, mode, now, ends_at))
            round_data = cur.fetchone()
            conn.commit()
        return dict(round_data), time_left
    finally:
        cur.close(); conn.close()

def calculate_winning_color_smart(round_id):
    conn = get_db(); cur = conn.cursor()
    try:
        cur.execute('''
            SELECT cb.*, u.game_wins, u.game_losses, u.game_total_bet, u.game_total_won
            FROM color_bets cb JOIN users u ON u.id = cb.user_id
            WHERE cb.round_id = %s
        ''', (round_id,))
        all_bets = cur.fetchall()
        if not all_bets:
            return random.choices(['red', 'green', 'violet'], weights=[47, 47, 6], k=1)[0]
        color_data = {
            'red': {'total': 0, 'payout': 0, 'bettors': []},
            'green': {'total': 0, 'payout': 0, 'bettors': []},
            'violet': {'total': 0, 'payout': 0, 'bettors': []}
        }
        for bet in all_bets:
            c = bet['color']
            color_data[c]['total'] += safe_float(bet['amount'])
            color_data[c]['payout'] += safe_float(bet['potential_win'])
            color_data[c]['bettors'].append({
                'user_id': bet['user_id'],
                'amount': safe_float(bet['amount']),
                'wins': bet['game_wins'] or 0,
                'losses': bet['game_losses'] or 0,
            })
        cur.execute('SELECT round_number FROM color_rounds WHERE id = %s', (round_id,))
        round_info = cur.fetchone()
        round_num = round_info['round_number']
        violet_total = color_data['violet']['total']
        violet_win_chance = safe_float(get_setting('color_violet_win_chance', '8')) / 100
        new_user_colors = set()
        for c in ['red', 'green']:
            for bettor in color_data[c]['bettors']:
                total_games = bettor['wins'] + bettor['losses']
                if total_games < 3 and bettor['amount'] > 0:
                    new_user_colors.add(c)
        if new_user_colors and random.random() < 0.25:
            chosen = random.choice(list(new_user_colors))
            logger.info(f"Round {round_num}: New user boost → {chosen}")
            return chosen
        recovery_colors = set()
        for c in ['red', 'green']:
            for bettor in color_data[c]['bettors']:
                if bettor['losses'] >= bettor['wins'] + 5:
                    recovery_colors.add(c)
        if recovery_colors and random.random() < 0.25:
            chosen = random.choice(list(recovery_colors))
            logger.info(f"Round {round_num}: Loss recovery → {chosen}")
            return chosen
        if violet_total > 0:
            if random.random() < violet_win_chance:
                total_pool = color_data['red']['total'] + color_data['green']['total'] + violet_total
                violet_payout = color_data['violet']['payout']
                if violet_payout <= total_pool * 1.2:
                    logger.info(f"Round {round_num}: Violet win → violet")
                    return 'violet'
        red_payout = color_data['red']['payout']
        green_payout = color_data['green']['payout']
        if red_payout == 0 and green_payout == 0:
            return random.choice(['red', 'green'])
        if random.random() < 0.65:
            if red_payout < green_payout:
                chosen = 'red'
            elif green_payout < red_payout:
                chosen = 'green'
            else:
                chosen = random.choice(['red', 'green'])
        else:
            if red_payout > green_payout:
                chosen = 'red'
            elif green_payout > red_payout:
                chosen = 'green'
            else:
                chosen = random.choice(['red', 'green'])
        logger.info(f"Round {round_num}: House edge → {chosen} (R:{red_payout} G:{green_payout} V:{violet_total})")
        return chosen
    except Exception as e:
        logger.error(f"calculate_winning_color_smart error: {e}")
        return random.choice(['red', 'green'])
    finally:
        cur.close(); conn.close()

def settle_round(round_id):
    with game_lock:
        conn = get_db(); cur = conn.cursor()
        try:
            cur.execute('SELECT * FROM color_rounds WHERE id = %s', (round_id,))
            round_data = cur.fetchone()
            if not round_data or round_data['status'] == 'settled':
                return None
            winning_color = calculate_winning_color_smart(round_id)
            cur.execute("UPDATE color_rounds SET status='settled', winning_color=%s, settled_at=NOW() WHERE id=%s",
                       (winning_color, round_id))
            cur.execute('SELECT * FROM color_bets WHERE round_id = %s', (round_id,))
            bets = cur.fetchall()
            total_payout = 0
            for bet in bets:
                if bet['color'] == winning_color:
                    win_amount = safe_float(bet['potential_win'])
                    cur.execute('UPDATE color_bets SET status=%s, actual_win=%s WHERE id=%s',
                               ('won', win_amount, bet['id']))
                    cur.execute('UPDATE users SET balance=balance+%s, game_wins=game_wins+1, game_total_won=game_total_won+%s WHERE id=%s',
                               (win_amount, win_amount, bet['user_id']))
                    total_payout += win_amount
                    cur.execute('SELECT username FROM users WHERE id=%s', (bet['user_id'],))
                    user = cur.fetchone()
                    if user:
                        cur.execute('INSERT INTO winner_ticker (username, amount, game_type) VALUES (%s,%s,%s)',
                                   (user['username'], win_amount, 'color'))
                else:
                    cur.execute('UPDATE color_bets SET status=%s WHERE id=%s', ('lost', bet['id']))
                    cur.execute('UPDATE users SET game_losses=game_losses+1 WHERE id=%s', (bet['user_id'],))
            cur.execute('UPDATE color_rounds SET total_payout=%s WHERE id=%s', (total_payout, round_id))
            conn.commit()
            return winning_color
        except Exception as e:
            conn.rollback()
            logger.error(f"settle_round error: {e}")
            return None
        finally:
            cur.close(); conn.close()

@app.route('/api/color/current_round')
@login_required
def color_current_round():
    try:
        if get_setting('color_game_enabled', 'false').lower() != 'true':
            return jsonify({'success': False, 'message': 'Game disabled'})
        mode = request.args.get('mode', 'fast')
        seconds = safe_int(get_setting(f'color_game_{mode}_seconds', '60'), 60)
        now = datetime.datetime.utcnow()
        epoch = int(now.timestamp())
        round_num = epoch // seconds
        time_left = seconds - (epoch % seconds)
        return jsonify({'success': True, 'round_number': round_num, 'mode': mode,
                       'time_left': time_left,
                       'min_bet': safe_float(get_setting('color_game_min_bet', '10')),
                       'max_bet': safe_float(get_setting('color_game_max_bet', '5000'))})
    except Exception as e:
        logger.error(f"color_current_round error: {e}")
        return jsonify({'success': False})

@app.route('/api/color/round')
@login_required
def color_round():
    try:
        if get_setting('color_game_enabled', 'false').lower() != 'true':
            return jsonify({'success': False, 'message': 'Game disabled'})
        mode = request.args.get('mode', 'fast')
        round_data, time_left = get_or_create_round(mode)
        conn = get_db(); cur = conn.cursor()
        prev_round_num = round_data['round_number'] - 1
        cur.execute('SELECT * FROM color_rounds WHERE round_number=%s AND mode=%s AND status=%s',
                   (prev_round_num, mode, 'open'))
        prev_round = cur.fetchone()
        if prev_round:
            settle_round(prev_round['id'])
        cur.execute('''
            SELECT round_number, winning_color, settled_at FROM color_rounds
            WHERE mode=%s AND status='settled' ORDER BY round_number DESC LIMIT 20
        ''', (mode,))
        history = cur.fetchall()
        cur.execute('''
            SELECT color, SUM(amount) as total, SUM(potential_win) as potential
            FROM color_bets WHERE user_id=%s AND round_id=%s GROUP BY color
        ''', (session['user_id'], round_data['id']))
        user_bets = cur.fetchall()
        cur.execute('''
            SELECT cb.*, cr.winning_color, cr.round_number AS rn
            FROM color_bets cb JOIN color_rounds cr ON cr.id=cb.round_id
            WHERE cb.user_id=%s AND cr.status='settled' ORDER BY cb.created_at DESC LIMIT 1
        ''', (session['user_id'],))
        last_bet = cur.fetchone()
        cur.execute('SELECT balance, game_wins, game_losses FROM users WHERE id=%s', (session['user_id'],))
        user = cur.fetchone()
        cur.close(); conn.close()
        result = {
            'success': True,
            'round_id': round_data['id'],
            'round_number': round_data['round_number'],
            'mode': mode,
            'time_left': time_left,
            'min_bet': safe_float(get_setting('color_game_min_bet', '10')),
            'max_bet': safe_float(get_setting('color_game_max_bet', '5000')),
            'max_violet_bet': safe_float(get_setting('color_game_max_violet_bet', '500')),
            'fee_percent': safe_float(get_setting('color_game_fee_percent', '5')),
            'history': [{'round': h['round_number'], 'color': h['winning_color']} for h in history],
            'user_bets': [{'color': b['color'], 'amount': safe_float(b['total']),
                          'potential': safe_float(b['potential'])} for b in user_bets],
            'is_lucky': (round_data['round_number'] %
                        safe_int(get_setting('color_game_lucky_round', '5'), 5) == 0),
            'user_balance': safe_float(user['balance']) if user else 0,
            'user_wins': user['game_wins'] if user else 0,
            'user_losses': user['game_losses'] if user else 0,
        }
        if last_bet:
            result['last_bet'] = {
                'color': last_bet['color'],
                'winning': last_bet['winning_color'],
                'amount': safe_float(last_bet['amount']),
                'won': last_bet['status'] == 'won',
                'win_amount': safe_float(last_bet['actual_win'] or 0),
                'round_number': last_bet['rn'],
            }
        return jsonify(result)
    except Exception as e:
        logger.error(f"color_round error: {e}")
        return jsonify({'success': False, 'message': str(e)})

@app.route('/api/color/bet', methods=['POST'])
@login_required
def color_bet():
    conn = None
    cur = None
    try:
        if get_setting('color_game_enabled', 'false').lower() != 'true':
            return jsonify({'success': False, 'message': 'Game disabled'})
        data = request.json or {}
        color = data.get('color', '').lower()
        amount = safe_float(data.get('amount', 0))
        mode = data.get('mode', 'fast')
        if color not in ['red', 'green', 'violet']:
            return jsonify({'success': False, 'message': 'Invalid color'})
        min_bet = safe_float(get_setting('color_game_min_bet', '10'))
        max_bet = safe_float(get_setting('color_game_max_bet', '5000'))
        max_violet_bet = safe_float(get_setting('color_game_max_violet_bet', '500'))
        if amount < min_bet:
            return jsonify({'success': False, 'message': f'Minimum bet ₹{min_bet:.0f}'})
        if amount > max_bet:
            return jsonify({'success': False, 'message': f'Maximum bet ₹{max_bet:.0f}'})
        if color == 'violet' and amount > max_violet_bet:
            return jsonify({'success': False,
                          'message': f'Maximum violet bet is ₹{max_violet_bet:.0f}'})
        round_data, time_left = get_or_create_round(mode)
        if time_left < 5:
            return jsonify({'success': False, 'message': 'Betting closed for this round'})
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT balance FROM users WHERE id=%s', (session['user_id'],))
        user = cur.fetchone()
        if not user or safe_float(user['balance']) < amount:
            return jsonify({'success': False, 'message': 'Insufficient balance. Please deposit.'})
        fee_percent = safe_float(get_setting('color_game_fee_percent', '5'))
        fee_amount = round((amount * fee_percent) / 100, 2)
        net_bet = amount - fee_amount
        multiplier = 4.5 if color == 'violet' else 2.0
        potential_win = net_bet * multiplier
        is_bonus = False
        cur.execute(
            'UPDATE users SET balance=balance-%s, game_total_bet=game_total_bet+%s '
            'WHERE id=%s AND balance >= %s',
            (amount, amount, session['user_id'], amount))
        if cur.rowcount == 0:
            conn.rollback()
            return jsonify({'success': False, 'message': 'Insufficient balance. Please deposit.'})
        cur.execute('''
            INSERT INTO color_bets (user_id, round_id, round_number, color, amount, multiplier, potential_win, is_bonus)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        ''', (session['user_id'], round_data['id'], round_data['round_number'],
              color, amount, multiplier, potential_win, is_bonus))
        cur.execute(f'UPDATE color_rounds SET total_bets=total_bets+%s, bets_{color}=bets_{color}+%s WHERE id=%s',
                   (amount, amount, round_data['id']))
        conn.commit()
        cur.execute('SELECT balance FROM users WHERE id=%s', (session['user_id'],))
        new_balance = cur.fetchone()['balance']
        return jsonify({
            'success': True,
            'message': f'Bet placed: ₹{amount:.0f} on {color.upper()} (Fee: ₹{fee_amount:.2f})',
            'is_bonus': False,
            'potential_win': potential_win,
            'fee': fee_amount,
            'net_bet': net_bet,
            'new_balance': new_balance,
            'multiplier': multiplier
        })
    except Exception as e:
        if conn:
            try: conn.rollback()
            except Exception: pass
        logger.error(f"color_bet error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})
    finally:
        if cur:
            try: cur.close()
            except Exception: pass
        if conn:
            try: conn.close()
            except Exception: pass

@app.route('/api/color/ticker')
@login_required
def color_ticker():
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('''
            SELECT username, amount, created_at FROM winner_ticker
            WHERE is_fake=FALSE AND created_at > NOW() - INTERVAL '30 minutes'
            ORDER BY created_at DESC LIMIT 10
        ''')
        real_winners = cur.fetchall()
        cur.close(); conn.close()
        fake_names = ['Rahul', 'Priya', 'Amit', 'Sneha', 'Vikas', 'Neha', 'Rajesh', 'Pooja', 'Suresh', 'Anjali']
        fake_amounts = [120, 250, 480, 750, 1200, 1850, 2500, 3200, 4500, 5800]
        ticker = [{'name': w['username'], 'amount': safe_float(w['amount']), 'real': True} for w in real_winners]
        if get_setting('ticker_fake_winners', 'true').lower() == 'true':
            for _ in range(5):
                ticker.append({'name': random.choice(fake_names), 'amount': random.choice(fake_amounts), 'real': False})
        random.shuffle(ticker)
        return jsonify({'success': True, 'winners': ticker[:15]})
    except Exception as e:
        logger.error(f"color_ticker error: {e}")
        return jsonify({'success': False, 'winners': []})

@app.route('/api/color/my_bets')
@login_required
def color_my_bets():
    try:
        mode = request.args.get('mode', 'all')
        page = request.args.get('page', 1, type=int)
        per_page = 20
        offset = (page - 1) * per_page
        conn = get_db(); cur = conn.cursor()
        where = 'WHERE cb.user_id = %s'
        params = [session['user_id']]
        if mode != 'all':
            where += ' AND cr.mode = %s'
            params.append(mode)
        cur.execute(f'SELECT COUNT(*) AS c FROM color_bets cb JOIN color_rounds cr ON cr.id=cb.round_id {where}', params)
        total = cur.fetchone()['c']
        cur.execute(f'''
            SELECT cb.*, cr.winning_color, cr.mode, cr.status AS round_status
            FROM color_bets cb JOIN color_rounds cr ON cr.id=cb.round_id
            {where} ORDER BY cb.created_at DESC LIMIT %s OFFSET %s
        ''', params + [per_page, offset])
        bets = cur.fetchall()
        cur.execute(f'''
            SELECT COUNT(*) AS total_bets,
                   COALESCE(SUM(cb.amount),0) AS total_wagered,
                   COUNT(CASE WHEN cb.status='won' THEN 1 END) AS total_wins,
                   COUNT(CASE WHEN cb.status='lost' THEN 1 END) AS total_losses,
                   COALESCE(SUM(CASE WHEN cb.status='won' THEN cb.actual_win ELSE 0 END),0) AS total_won
            FROM color_bets cb JOIN color_rounds cr ON cr.id=cb.round_id {where}
        ''', params)
        summary = cur.fetchone()
        cur.close(); conn.close()
        return jsonify({
            'success': True,
            'bets': [{
                'id': b['id'], 'color': b['color'],
                'amount': safe_float(b['amount']),
                'multiplier': safe_float(b['multiplier']),
                'potential_win': safe_float(b['potential_win']),
                'actual_win': safe_float(b['actual_win'] or 0),
                'status': b['status'],
                'round_number': b['round_number'],
                'winning_color': b['winning_color'],
                'mode': b['mode'],
                'created_at': b['created_at'].strftime('%d %b %Y %H:%M') if b['created_at'] else '',
            } for b in bets],
            'summary': {
                'total_bets': summary['total_bets'],
                'total_wagered': safe_float(summary['total_wagered']),
                'total_wins': summary['total_wins'],
                'total_losses': summary['total_losses'],
                'total_won': safe_float(summary['total_won']),
                'net_profit': safe_float(summary['total_won']) - safe_float(summary['total_wagered']),
            },
            'total': total, 'page': page,
            'total_pages': max(1, (total + per_page - 1) // per_page),
        })
    except Exception as e:
        logger.error(f"color_my_bets error: {e}")
        return jsonify({'success': True, 'bets': [], 'summary': {}, 'total': 0})

@app.route('/api/color/free_prediction', methods=['POST'])
@login_required
def free_prediction():
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('''
            CREATE TABLE IF NOT EXISTS free_predictions (
                id SERIAL PRIMARY KEY,
                user_id INTEGER REFERENCES users(id),
                predicted_color VARCHAR(20) NOT NULL,
                claimed_at TIMESTAMP DEFAULT NOW()
            )
        ''')
        conn.commit()
        cur.execute('SELECT id FROM free_predictions WHERE user_id=%s AND DATE(claimed_at)=CURRENT_DATE',
                   (session['user_id'],))
        if cur.fetchone():
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'Already claimed today! Come back tomorrow.',
                          'already_claimed': True})
        colors = ['red', 'green', 'violet']
        weights = [42, 42, 16]
        predicted = random.choices(colors, weights=weights, k=1)[0]
        cur.execute('INSERT INTO free_predictions (user_id, predicted_color) VALUES (%s,%s)',
                   (session['user_id'], predicted))
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True, 'color': predicted,
                       'message': f'Your lucky color is {predicted.upper()}!'})
    except Exception as e:
        logger.error(f"free_prediction error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})

@app.route('/api/color/free_status')
@login_required
def free_prediction_status():
    conn = None
    cur = None
    try:
        conn = get_db(); cur = conn.cursor()
        try:
            cur.execute('SELECT predicted_color FROM free_predictions WHERE user_id=%s AND DATE(claimed_at)=CURRENT_DATE',
                       (session['user_id'],))
            row = cur.fetchone()
        except Exception:
            conn.rollback()
            row = None
        return jsonify({'success': True, 'claimed': bool(row),
                       'color': row['predicted_color'] if row else None})
    except Exception as e:
        return jsonify({'success': True, 'claimed': False})
    finally:
        if cur:
            try: cur.close()
            except Exception: pass
        if conn:
            try: conn.close()
            except Exception: pass

@app.route('/color-game')
@login_required
def color_game_page():
    if get_setting('color_game_enabled', 'false').lower() != 'true':
        return redirect(url_for('index'))
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT * FROM users WHERE id=%s', (session['user_id'],))
        user = cur.fetchone()
        if not user:
            cur.close(); conn.close(); session.clear()
            return redirect(url_for('login'))
        cur.close(); conn.close()
        return render_template('color_game.html',
            user=dict(user),
            min_bet=safe_int(get_setting('color_game_min_bet', '10'), 10),
            max_bet=safe_int(get_setting('color_game_max_bet', '5000'), 5000),
            support_telegram=get_setting('support_telegram', 'https://t.me/yourusername'))
    except Exception as e:
        logger.error(f"color_game_page error: {e}")
        return render_template('errors/500.html'), 500


# ================================================================
# CRICKET BETTING MODULE
# ================================================================
CRICKET_CACHE = {'matches': [], 'last_fetch': 0}
CRICKET_CACHE_LOCK = threading.Lock()


def get_cricket_matches_cached():
    """Fetch matches with SMART FALLBACK - always shows FRESH matches"""
    from cricket.cricbuzz_api import MatchSimulator
    
    with CRICKET_CACHE_LOCK:
        refresh_seconds = safe_int(get_setting('cricket_refresh_seconds', '60'), 60)
        now = time.time()
        
        if now - CRICKET_CACHE['last_fetch'] < refresh_seconds and CRICKET_CACHE['matches']:
            return CRICKET_CACHE['matches']
        
        api_key = get_setting('cricket_api_key', '')
        all_matches = []
        
        # Try real API first
        if api_key:
            try:
                live = CricbuzzAPI.get_live_matches(api_key)
                upcoming = CricbuzzAPI.get_upcoming_matches(api_key)
                recent = CricbuzzAPI.get_recent_matches(api_key)
                
                seen_ids = set()
                for m in list(live) + list(upcoming) + list(recent):
                    if m.get('match_id') and m['match_id'] not in seen_ids:
                        seen_ids.add(m['match_id'])
                        all_matches.append(m)
                
                logger.info(f"🏏 Real API: Live={len(live)}, Upcoming={len(upcoming)}, Recent={len(recent)}, Total={len(all_matches)}")
            except Exception as e:
                logger.error(f"Real API error: {e}")
        
        real_live = [m for m in all_matches if m.get('status') == 'live']
        real_upcoming = [m for m in all_matches if m.get('status') == 'upcoming']
        real_completed = [m for m in all_matches if m.get('status') == 'completed']
        
        # SIMULATION FALLBACK
        use_simulation = get_setting('cricket_use_simulation', 'true').lower() == 'true'
        
        if use_simulation:
            need_live = max(0, 3 - len(real_live))
            need_upcoming = max(0, 5 - len(real_upcoming))
            need_completed = max(0, 4 - len(real_completed))
            
            if need_live > 0 or need_upcoming > 0 or need_completed > 0:
                sim_matches = MatchSimulator.generate_matches(
                    count_live=need_live,
                    count_upcoming=need_upcoming,
                    count_completed=need_completed
                )
                all_matches += sim_matches
                logger.info(f"🏏 Added {len(sim_matches)} simulated matches")
        
        # Update DB
        try:
            conn = get_db(); cur = conn.cursor()
            
            # DELETE all old simulated matches first (they get regenerated fresh)
            try:
                cur.execute("DELETE FROM cricket_matches WHERE match_id LIKE 'sim_%'")
                logger.info(f"🏏 Deleted old simulated matches")
            except Exception:
                pass
            
            # DELETE very old completed matches (older than 3 days)
            try:
                cur.execute("""
                    DELETE FROM cricket_matches 
                    WHERE status = 'completed' 
                    AND last_updated < NOW() - INTERVAL '3 days'
                """)
            except Exception:
                pass
            
            for m in all_matches:
                try:
                    cur.execute('''
                        INSERT INTO cricket_matches 
                        (match_id, series_name, match_desc, match_format,
                         team1_name, team1_short, team1_flag, team1_score, team1_wickets, team1_overs,
                         team2_name, team2_short, team2_flag, team2_score, team2_wickets, team2_overs,
                         status, state, status_text, venue, start_time, last_updated)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
                        ON CONFLICT (match_id) DO UPDATE SET
                            team1_score = EXCLUDED.team1_score,
                            team1_wickets = EXCLUDED.team1_wickets,
                            team1_overs = EXCLUDED.team1_overs,
                            team2_score = EXCLUDED.team2_score,
                            team2_wickets = EXCLUDED.team2_wickets,
                            team2_overs = EXCLUDED.team2_overs,
                            status = EXCLUDED.status,
                            state = EXCLUDED.state,
                            status_text = EXCLUDED.status_text,
                            last_updated = NOW()
                    ''', (
                        m['match_id'], m['series_name'], m['match_desc'], m['match_format'],
                        m['team1_name'], m['team1_short'], m['team1_flag'],
                        m['team1_score'], m['team1_wickets'], m['team1_overs'],
                        m['team2_name'], m['team2_short'], m['team2_flag'],
                        m['team2_score'], m['team2_wickets'], m['team2_overs'],
                        m['status'], m['state'], m['status_text'], m['venue'],
                        m.get('start_time', 0)
                    ))
                except Exception as ins_err:
                    logger.error(f"insert error: {ins_err}")
                    continue
            
            conn.commit()
            
            try:
                settle_completed_matches(conn, all_matches)
            except Exception as se:
                logger.error(f"auto-settle error: {se}")
            
            cur.close(); conn.close()
        except Exception as db_err:
            logger.error(f"DB cache error: {db_err}")
        
        CRICKET_CACHE['matches'] = all_matches
        CRICKET_CACHE['last_fetch'] = now
        return all_matches
def settle_completed_matches(conn, matches):
    try:
        cur = conn.cursor()
        try:
            for m in matches:
                if m['status'] != 'completed':
                    continue
                status_text = (m.get('status_text') or '').lower()
                if not status_text:
                    continue
                winner = None
                t1_short = (m.get('team1_short') or '').lower()
                t2_short = (m.get('team2_short') or '').lower()
                t1_name = (m.get('team1_name') or '').lower()
                t2_name = (m.get('team2_name') or '').lower()
                if 'won' in status_text or 'win' in status_text or 'beat' in status_text:
                    if t1_name and t1_name in status_text:
                        winner = m.get('team1_short')
                    elif t2_name and t2_name in status_text:
                        winner = m.get('team2_short')
                    elif t1_short and t1_short in status_text:
                        winner = m.get('team1_short')
                    elif t2_short and t2_short in status_text:
                        winner = m.get('team2_short')
                if any(x in status_text for x in ['abandon', 'no result', 'cancelled', 'washed']):
                    cur.execute('SELECT match_winner FROM cricket_matches WHERE match_id=%s', (m['match_id'],))
                    row = cur.fetchone()
                    if row and not row['match_winner']:
                        cur.execute("UPDATE cricket_matches SET match_winner='REFUND' WHERE match_id=%s", (m['match_id'],))
                        BetProcessor.refund_match_bets(conn, m['match_id'], 'Match abandoned/no result')
                        logger.info(f"Refunded match {m['match_id']} - abandoned")
                    continue
                if winner:
                    cur.execute('SELECT match_winner FROM cricket_matches WHERE match_id=%s', (m['match_id'],))
                    row = cur.fetchone()
                    if row and not row['match_winner']:
                        cur.execute('UPDATE cricket_matches SET match_winner=%s WHERE match_id=%s',
                                   (winner, m['match_id']))
                        result = BetProcessor.settle_match_bets(conn, m['match_id'], winner, 'match_winner')
                        logger.info(f"Auto-settled match {m['match_id']}, winner: {winner}")
            conn.commit()
        finally:
            cur.close()
    except Exception as e:
        logger.error(f"settle_completed_matches error: {e}")


# ═══ CRICKET USER PAGES ═══
@app.route('/cricket')
@login_required
def cricket_page():
    if get_setting('cricket_enabled', 'false').lower() != 'true':
        return redirect(url_for('index'))
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT * FROM users WHERE id=%s', (session['user_id'],))
        user = cur.fetchone()
        cur.close(); conn.close()
        return render_template('cricket/matches.html',
            user=dict(user),
            support_telegram=get_setting('support_telegram', 'https://t.me/yourusername'))
    except Exception as e:
        logger.error(f"cricket_page error: {e}")
        return render_template('errors/500.html'), 500


@app.route('/cricket/match/<match_id>')
@login_required
def cricket_match_detail(match_id):
    if get_setting('cricket_enabled', 'false').lower() != 'true':
        return redirect(url_for('index'))
    try:
        get_cricket_matches_cached()
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT * FROM users WHERE id=%s', (session['user_id'],))
        user = cur.fetchone()
        cur.execute('SELECT * FROM cricket_matches WHERE match_id=%s', (match_id,))
        match = cur.fetchone()
        cur.close(); conn.close()
        if not match:
            return redirect(url_for('cricket_page'))
        return render_template('cricket/match_detail.html',
            user=dict(user), match=dict(match),
            support_telegram=get_setting('support_telegram', 'https://t.me/yourusername'))
    except Exception as e:
        logger.error(f"cricket_match_detail error: {e}")
        return render_template('errors/500.html'), 500


@app.route('/cricket/my-bets')
@login_required
def cricket_my_bets_page():
    if get_setting('cricket_enabled', 'false').lower() != 'true':
        return redirect(url_for('index'))
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT * FROM users WHERE id=%s', (session['user_id'],))
        user = cur.fetchone()
        cur.close(); conn.close()
        return render_template('cricket/my_bets.html',
            user=dict(user),
            support_telegram=get_setting('support_telegram', 'https://t.me/yourusername'))
    except Exception as e:
        logger.error(f"cricket_my_bets_page error: {e}")
        return render_template('errors/500.html'), 500


@app.route('/cricket/history')
@login_required
def cricket_history_page():
    if get_setting('cricket_enabled', 'false').lower() != 'true':
        return redirect(url_for('index'))
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT * FROM users WHERE id=%s', (session['user_id'],))
        user = cur.fetchone()
        cur.close(); conn.close()
        return render_template('cricket/my_history.html',
            user=dict(user),
            support_telegram=get_setting('support_telegram', 'https://t.me/yourusername'))
    except Exception as e:
        logger.error(f"cricket_history_page error: {e}")
        return render_template('errors/500.html'), 500


# ═══ CRICKET USER APIs ═══
@app.route('/api/cricket/matches')
@login_required
def api_cricket_matches():
    if get_setting('cricket_enabled', 'false').lower() != 'true':
        return jsonify({'success': False, 'message': 'Cricket disabled'})
    try:
        # Force fresh fetch every time user visits
        try:
            get_cricket_matches_cached()
        except Exception as ce:
            logger.error(f"cache refresh error: {ce}")
        
        # Clean up OLD simulated matches (older than 2 hours)
        try:
            conn = get_db(); cur = conn.cursor()
            cur.execute("""
                DELETE FROM cricket_matches 
                WHERE match_id LIKE 'sim_%' 
                AND last_updated < NOW() - INTERVAL '2 hours'
            """)
            # Clean up very old completed matches (older than 2 days)
            cur.execute("""
                DELETE FROM cricket_matches 
                WHERE status = 'completed' 
                AND last_updated < NOW() - INTERVAL '2 days'
            """)
            conn.commit()
            cur.close(); conn.close()
        except Exception:
            pass
        
        # Read fresh data from database
        conn = get_db(); cur = conn.cursor()
        cur.execute('''
            SELECT * FROM cricket_matches 
            WHERE last_updated > NOW() - INTERVAL '6 hours'
            ORDER BY 
                CASE status 
                    WHEN 'live' THEN 1 
                    WHEN 'upcoming' THEN 2 
                    WHEN 'completed' THEN 3 
                    ELSE 4 
                END,
                start_time DESC,
                last_updated DESC
            LIMIT 100
        ''')
        rows = cur.fetchall()
        cur.close(); conn.close()
        
        all_matches = []
        for r in rows:
            m = dict(r)
            for key in ['last_updated', 'created_at']:
                if m.get(key):
                    try:
                        m[key] = m[key].strftime('%Y-%m-%d %H:%M:%S')
                    except Exception:
                        m[key] = str(m[key])
            all_matches.append(m)
        
        live = [m for m in all_matches if m['status'] == 'live']
        upcoming = [m for m in all_matches if m['status'] == 'upcoming']
        recent = [m for m in all_matches if m['status'] == 'completed']
        
        logger.info(f"🏏 API returning: Live={len(live)}, Upcoming={len(upcoming)}, Recent={len(recent)}")
        
        return jsonify({
            'success': True,
            'live': live,
            'upcoming': upcoming[:15],
            'recent': recent[:10],
            'total': len(all_matches)
        })
    except Exception as e:
        logger.error(f"api_cricket_matches error: {e}", exc_info=True)
        return jsonify({'success': False, 'live': [], 'upcoming': [], 'recent': [], 'message': str(e)})


@app.route('/api/cricket/match/<match_id>')
@login_required
def api_cricket_match_detail(match_id):
    if get_setting('cricket_enabled', 'false').lower() != 'true':
        return jsonify({'success': False})
    try:
        get_cricket_matches_cached()
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT * FROM cricket_matches WHERE match_id=%s', (match_id,))
        match = cur.fetchone()
        if not match:
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'Match not found'})
        match_dict = dict(match)
        house_margin = safe_float(get_setting('cricket_house_margin', '12'))
        mw_exposure = BetProcessor.get_exposure(conn, match_id, 'match_winner')
        exp_data = {
            'team1': mw_exposure.get(match['team1_short'], {'bets': 0, 'exposure': 0}),
            'team2': mw_exposure.get(match['team2_short'], {'bets': 0, 'exposure': 0}),
        }
        user_stats = BetProcessor.get_user_stats(conn, session['user_id'])
        new_user_boost = get_setting('cricket_new_user_boost', 'true').lower() == 'true'
        vip_penalty = get_setting('cricket_vip_penalty', 'true').lower() == 'true'
        markets = {}
        if (get_setting('cricket_match_winner_enabled', 'true').lower() == 'true' 
            and match['status'] != 'completed' and match['is_bettable']):
            mw_odds = OddsEngine.get_match_winner_odds(match_dict, exp_data, house_margin)
            markets['match_winner'] = {
                'name': '🏆 Match Winner',
                'description': 'Predict who will win the match',
                'selections': [
                    {
                        'id': match['team1_short'],
                        'label': match['team1_name'],
                        'short': match['team1_short'],
                        'flag': match['team1_flag'],
                        'odds': OddsEngine.apply_user_adjustments(mw_odds['team1'], user_stats, new_user_boost, vip_penalty),
                    },
                    {
                        'id': match['team2_short'],
                        'label': match['team2_name'],
                        'short': match['team2_short'],
                        'flag': match['team2_flag'],
                        'odds': OddsEngine.apply_user_adjustments(mw_odds['team2'], user_stats, new_user_boost, vip_penalty),
                    },
                ]
            }
        if (get_setting('cricket_toss_winner_enabled', 'true').lower() == 'true'
            and match['status'] == 'upcoming' and match['is_bettable']):
            toss_exposure = BetProcessor.get_exposure(conn, match_id, 'toss_winner')
            toss_exp_data = {
                'team1': toss_exposure.get(match['team1_short'], {'bets': 0, 'exposure': 0}),
                'team2': toss_exposure.get(match['team2_short'], {'bets': 0, 'exposure': 0}),
            }
            toss_odds = OddsEngine.get_toss_winner_odds(toss_exp_data)
            markets['toss_winner'] = {
                'name': '🎯 Toss Winner',
                'description': 'Predict who will win the toss',
                'selections': [
                    {'id': match['team1_short'], 'label': match['team1_name'], 'short': match['team1_short'],
                     'flag': match['team1_flag'], 'odds': toss_odds['team1']},
                    {'id': match['team2_short'], 'label': match['team2_name'], 'short': match['team2_short'],
                     'flag': match['team2_flag'], 'odds': toss_odds['team2']},
                ]
            }
        cur.execute('''
            SELECT * FROM cricket_bets 
            WHERE user_id=%s AND match_id=%s 
            ORDER BY placed_at DESC
        ''', (session['user_id'], match_id))
        my_bets_raw = cur.fetchall()
        my_bets = []
        for b in my_bets_raw:
            bd = dict(b)
            if bd.get('placed_at'):
                bd['placed_at'] = bd['placed_at'].strftime('%d %b %H:%M')
            if bd.get('settled_at'):
                bd['settled_at'] = bd['settled_at'].strftime('%d %b %H:%M')
            for k in ['amount', 'odds', 'potential_win', 'actual_win']:
                if k in bd:
                    bd[k] = safe_float(bd[k])
            my_bets.append(bd)
        cur.execute('SELECT balance FROM users WHERE id=%s', (session['user_id'],))
        balance = safe_float(cur.fetchone()['balance'])
        cur.close(); conn.close()
        return jsonify({
            'success': True,
            'match': {
                'match_id': match['match_id'],
                'series_name': match['series_name'],
                'match_desc': match['match_desc'],
                'match_format': match['match_format'],
                'team1_name': match['team1_name'],
                'team1_short': match['team1_short'],
                'team1_flag': match['team1_flag'],
                'team1_score': match['team1_score'],
                'team1_wickets': match['team1_wickets'],
                'team1_overs': match['team1_overs'],
                'team2_name': match['team2_name'],
                'team2_short': match['team2_short'],
                'team2_flag': match['team2_flag'],
                'team2_score': match['team2_score'],
                'team2_wickets': match['team2_wickets'],
                'team2_overs': match['team2_overs'],
                'status': match['status'],
                'status_text': match['status_text'],
                'venue': match['venue'],
                'is_bettable': match['is_bettable'],
                'match_winner': match['match_winner'],
            },
            'markets': markets,
            'my_bets': my_bets,
            'balance': balance,
            'min_bet': safe_float(get_setting('cricket_min_bet', '10')),
            'max_bet': safe_float(get_setting('cricket_max_bet', '5000')),
        })
    except Exception as e:
        logger.error(f"api_cricket_match_detail error: {e}", exc_info=True)
        return jsonify({'success': False, 'message': 'Failed to load match'})


@app.route('/api/cricket/place_bet', methods=['POST'])
@login_required
def api_cricket_place_bet():
    if get_setting('cricket_enabled', 'false').lower() != 'true':
        return jsonify({'success': False, 'message': 'Cricket betting disabled'})
    conn = None
    cur = None
    try:
        data = request.json or {}
        match_id = str(data.get('match_id', '')).strip()
        market_type = str(data.get('market_type', '')).strip()
        selection = str(data.get('selection', '')).strip()
        amount = safe_float(data.get('amount', 0))
        expected_odds = safe_float(data.get('odds', 0))
        if not all([match_id, market_type, selection]) or amount <= 0:
            return jsonify({'success': False, 'message': 'Invalid bet data'})
        min_bet = safe_float(get_setting('cricket_min_bet', '10'))
        max_bet = safe_float(get_setting('cricket_max_bet', '5000'))
        max_per_match = safe_float(get_setting('cricket_max_bet_per_match', '10000'))
        max_exposure = safe_float(get_setting('cricket_max_exposure_per_market', '100000'))
        max_daily_win = safe_float(get_setting('cricket_max_daily_win_user', '50000'))
        if amount < min_bet:
            return jsonify({'success': False, 'message': f'Minimum bet ₹{min_bet:.0f}'})
        if amount > max_bet:
            return jsonify({'success': False, 'message': f'Maximum bet ₹{max_bet:.0f}'})
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT * FROM cricket_matches WHERE match_id=%s', (match_id,))
        match = cur.fetchone()
        if not match:
            return jsonify({'success': False, 'message': 'Match not found'})
        if match['status'] == 'completed':
            return jsonify({'success': False, 'message': 'Match already completed'})
        if not match['is_bettable']:
            return jsonify({'success': False, 'message': 'Betting suspended'})
        cur.execute('SELECT balance FROM users WHERE id=%s', (session['user_id'],))
        user = cur.fetchone()
        if not user:
            return jsonify({'success': False, 'message': 'User not found'})
        balance = safe_float(user['balance'])
        if balance < amount:
            return jsonify({'success': False, 'message': 'Insufficient balance. Please deposit.'})
        ok, current = BetProcessor.check_user_match_bet_limit(
            conn, session['user_id'], match_id, amount, max_per_match)
        if not ok:
            return jsonify({'success': False, 
                'message': f'You already bet ₹{current:.0f} on this match. Max ₹{max_per_match:.0f} per match.'})
        user_stats = BetProcessor.get_user_stats(conn, session['user_id'])
        if user_stats['today_won'] >= max_daily_win:
            return jsonify({'success': False, 
                'message': f'Daily win limit ₹{max_daily_win:.0f} reached.'})
        house_margin = safe_float(get_setting('cricket_house_margin', '12'))
        match_dict = dict(match)
        exposure = BetProcessor.get_exposure(conn, match_id, market_type)
        current_odds = 0
        selection_label = selection
        if market_type == 'match_winner':
            exp_data = {
                'team1': exposure.get(match['team1_short'], {'bets': 0, 'exposure': 0}),
                'team2': exposure.get(match['team2_short'], {'bets': 0, 'exposure': 0}),
            }
            odds_calc = OddsEngine.get_match_winner_odds(match_dict, exp_data, house_margin)
            if selection == match['team1_short']:
                current_odds = odds_calc['team1']
                selection_label = match['team1_name']
            elif selection == match['team2_short']:
                current_odds = odds_calc['team2']
                selection_label = match['team2_name']
            new_user_boost = get_setting('cricket_new_user_boost', 'true').lower() == 'true'
            vip_penalty = get_setting('cricket_vip_penalty', 'true').lower() == 'true'
            current_odds = OddsEngine.apply_user_adjustments(
                current_odds, user_stats, new_user_boost, vip_penalty)
        elif market_type == 'toss_winner':
            toss_exp_data = {
                'team1': exposure.get(match['team1_short'], {'bets': 0, 'exposure': 0}),
                'team2': exposure.get(match['team2_short'], {'bets': 0, 'exposure': 0}),
            }
            toss = OddsEngine.get_toss_winner_odds(toss_exp_data)
            if selection == match['team1_short']:
                current_odds = toss['team1']
                selection_label = match['team1_name']
            elif selection == match['team2_short']:
                current_odds = toss['team2']
                selection_label = match['team2_name']
        if current_odds <= 0:
            return jsonify({'success': False, 'message': 'Invalid selection'})
        if expected_odds > 0 and abs(current_odds - expected_odds) / expected_odds > 0.10:
            return jsonify({'success': False, 
                'message': f'Odds changed to {current_odds}. Please try again.',
                'new_odds': current_odds})
        potential_win = round(amount * current_odds, 2)
        current_selection_exposure = exposure.get(selection, {}).get('exposure', 0)
        ok, new_exp = OddsEngine.check_exposure_limit(
            current_selection_exposure, potential_win, max_exposure)
        if not ok:
            return jsonify({'success': False, 
                'message': 'This market is fully booked. Try smaller amount.'})
        cur.execute(
            'UPDATE users SET balance = balance - %s, cricket_total_bet = cricket_total_bet + %s, '
            'cricket_bets_count = cricket_bets_count + 1 WHERE id=%s AND balance >= %s',
            (amount, amount, session['user_id'], amount))
        if cur.rowcount == 0:
            conn.rollback()
            return jsonify({'success': False, 'message': 'Insufficient balance. Please deposit.'})
        cur.execute('''
            INSERT INTO cricket_bets 
            (user_id, match_id, market_type, selection, selection_label,
             amount, odds, potential_win, match_desc, team1, team2)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id
        ''', (session['user_id'], match_id, market_type, selection, selection_label,
              amount, current_odds, potential_win, match['match_desc'],
              match['team1_short'], match['team2_short']))
        bet_id = cur.fetchone()['id']
        conn.commit()
        cur.execute('SELECT balance FROM users WHERE id=%s', (session['user_id'],))
        new_balance = safe_float(cur.fetchone()['balance'])
        try:
            cur.execute('''
                INSERT INTO user_activity_log 
                (user_id, activity_type, description, amount, balance_before, balance_after, reference_id, ip_address)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            ''', (session['user_id'], 'cricket_bet_placed',
                  f'Bet ₹{amount:.0f} @ {current_odds} on {selection_label} ({match["match_desc"]})',
                  amount, balance, new_balance, str(bet_id), get_client_ip()))
            conn.commit()
        except Exception:
            conn.rollback()
        return jsonify({
            'success': True,
            'message': f'✅ Bet placed: ₹{amount:.0f} @ {current_odds} on {selection_label}',
            'bet_id': bet_id,
            'amount': amount,
            'odds': current_odds,
            'potential_win': potential_win,
            'new_balance': new_balance,
        })
    except Exception as e:
        if conn:
            try: conn.rollback()
            except Exception: pass
        logger.error(f"api_cricket_place_bet error: {e}", exc_info=True)
        return jsonify({'success': False, 'message': 'Failed to place bet'})
    finally:
        if cur:
            try: cur.close()
            except Exception: pass
        if conn:
            try: conn.close()
            except Exception: pass


@app.route('/api/cricket/my_bets')
@login_required
def api_cricket_my_bets():
    try:
        status_filter = request.args.get('status', 'all')
        page = request.args.get('page', 1, type=int)
        per_page = 20
        offset = (page - 1) * per_page
        conn = get_db(); cur = conn.cursor()
        where = 'WHERE user_id = %s'
        params = [session['user_id']]
        if status_filter != 'all':
            where += ' AND status = %s'
            params.append(status_filter)
        cur.execute(f'SELECT COUNT(*) as c FROM cricket_bets {where}', params)
        total = cur.fetchone()['c']
        cur.execute(f'''
            SELECT * FROM cricket_bets 
            {where}
            ORDER BY placed_at DESC 
            LIMIT %s OFFSET %s
        ''', params + [per_page, offset])
        bets = cur.fetchall()
        cur.execute('''
            SELECT COUNT(*) as total_bets,
                   COALESCE(SUM(amount), 0) as total_wagered,
                   COUNT(CASE WHEN status='won' THEN 1 END) as wins,
                   COUNT(CASE WHEN status='lost' THEN 1 END) as losses,
                   COUNT(CASE WHEN status='pending' THEN 1 END) as pending,
                   COALESCE(SUM(CASE WHEN status='won' THEN actual_win ELSE 0 END), 0) as total_won
            FROM cricket_bets WHERE user_id = %s
        ''', (session['user_id'],))
        summary = cur.fetchone()
        cur.close(); conn.close()
        return jsonify({
            'success': True,
            'bets': [{
                'id': b['id'],
                'match_desc': b['match_desc'] or '',
                'team1': b['team1'] or '',
                'team2': b['team2'] or '',
                'market_type': b['market_type'],
                'selection': b['selection'],
                'selection_label': b['selection_label'] or b['selection'],
                'amount': safe_float(b['amount']),
                'odds': safe_float(b['odds']),
                'potential_win': safe_float(b['potential_win']),
                'actual_win': safe_float(b['actual_win'] or 0),
                'status': b['status'],
                'result': b['result'] or '',
                'placed_at': b['placed_at'].strftime('%d %b %Y %H:%M') if b['placed_at'] else '',
                'settled_at': b['settled_at'].strftime('%d %b %Y %H:%M') if b['settled_at'] else '',
            } for b in bets],
            'summary': {
                'total_bets': summary['total_bets'],
                'total_wagered': safe_float(summary['total_wagered']),
                'wins': summary['wins'],
                'losses': summary['losses'],
                'pending': summary['pending'],
                'total_won': safe_float(summary['total_won']),
                'net_profit': safe_float(summary['total_won']) - safe_float(summary['total_wagered']),
            },
            'total': total,
            'page': page,
            'total_pages': max(1, (total + per_page - 1) // per_page),
        })
    except Exception as e:
        logger.error(f"api_cricket_my_bets error: {e}")
        return jsonify({'success': False, 'bets': [], 'summary': {}})


@app.route('/api/cricket/my_history')
@login_required
def api_cricket_my_history():
    try:
        page = request.args.get('page', 1, type=int)
        per_page = 30
        offset = (page - 1) * per_page
        conn = get_db(); cur = conn.cursor()
        cur.execute('''
            SELECT COUNT(*) as c FROM user_activity_log 
            WHERE user_id = %s AND activity_type LIKE 'cricket%%'
        ''', (session['user_id'],))
        total = cur.fetchone()['c']
        cur.execute('''
            SELECT * FROM user_activity_log 
            WHERE user_id = %s AND activity_type LIKE 'cricket%%'
            ORDER BY created_at DESC LIMIT %s OFFSET %s
        ''', (session['user_id'], per_page, offset))
        history = cur.fetchall()
        cur.close(); conn.close()
        return jsonify({
            'success': True,
            'history': [{
                'id': h['id'],
                'type': h['activity_type'],
                'description': h['description'],
                'amount': safe_float(h['amount']),
                'balance_before': safe_float(h['balance_before']),
                'balance_after': safe_float(h['balance_after']),
                'created_at': h['created_at'].strftime('%d %b %Y %H:%M') if h['created_at'] else '',
            } for h in history],
            'total': total,
            'page': page,
            'total_pages': max(1, (total + per_page - 1) // per_page),
        })
    except Exception as e:
        logger.error(f"api_cricket_my_history error: {e}")
        return jsonify({'success': False, 'history': []})


# ═══ CRICKET ADMIN PAGES ═══
@app.route('/admin/cricket')
@admin_required
def admin_cricket_page():
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT COUNT(*) as c FROM cricket_bets')
        total_bets = cur.fetchone()['c']
        cur.execute("SELECT COALESCE(SUM(amount),0) as s FROM cricket_bets")
        total_wagered = safe_float(cur.fetchone()['s'])
        cur.execute("SELECT COALESCE(SUM(actual_win),0) as s FROM cricket_bets WHERE status='won'")
        total_paid = safe_float(cur.fetchone()['s'])
        cur.execute("SELECT COUNT(*) as c FROM cricket_bets WHERE status='pending'")
        pending_bets = cur.fetchone()['c']
        cur.execute("SELECT COALESCE(SUM(potential_win),0) as s FROM cricket_bets WHERE status='pending'")
        exposure = safe_float(cur.fetchone()['s'])
        cur.execute("SELECT COUNT(*) as c FROM cricket_bets WHERE status='won'")
        wins_count = cur.fetchone()['c']
        cur.execute("SELECT COUNT(*) as c FROM cricket_bets WHERE status='lost'")
        losses_count = cur.fetchone()['c']
        house_profit = total_wagered - total_paid
        profit_margin = (house_profit / total_wagered * 100) if total_wagered > 0 else 0
        cur.execute('SELECT COUNT(*) as c FROM cricket_matches')
        total_matches = cur.fetchone()['c']
        cur.execute("SELECT COUNT(*) as c FROM cricket_matches WHERE status='live'")
        live_matches = cur.fetchone()['c']
        cur.execute('''
            SELECT cb.*, u.username FROM cricket_bets cb
            JOIN users u ON u.id = cb.user_id
            ORDER BY cb.placed_at DESC LIMIT 100
        ''')
        recent_bets = cur.fetchall()
        cur.execute('''
            SELECT cm.*, 
                   COUNT(cb.id) as bet_count,
                   COALESCE(SUM(cb.amount), 0) as total_bet_amount,
                   COALESCE(SUM(CASE WHEN cb.status='pending' THEN cb.potential_win ELSE 0 END), 0) as market_exposure
            FROM cricket_matches cm
            LEFT JOIN cricket_bets cb ON cb.match_id = cm.match_id
            WHERE cm.status IN ('live', 'upcoming')
            GROUP BY cm.id
            ORDER BY cm.status DESC, cm.start_time DESC 
            LIMIT 30
        ''')
        active_matches = cur.fetchall()
        cur.execute('''
            SELECT u.username, u.id,
                   COUNT(cb.id) as bet_count,
                   COALESCE(SUM(cb.amount), 0) as total_wagered,
                   COALESCE(SUM(CASE WHEN cb.status='won' THEN cb.actual_win ELSE 0 END), 0) as total_won,
                   COUNT(CASE WHEN cb.status='won' THEN 1 END) as wins
            FROM cricket_bets cb 
            JOIN users u ON u.id = cb.user_id
            GROUP BY u.username, u.id 
            ORDER BY total_wagered DESC LIMIT 10
        ''')
        top_bettors = cur.fetchall()
        cur.close(); conn.close()
        return render_template('admin/cricket.html',
            total_bets=total_bets,
            total_wagered=total_wagered,
            total_paid=total_paid,
            house_profit=house_profit,
            profit_margin=profit_margin,
            pending_bets=pending_bets,
            exposure=exposure,
            wins_count=wins_count,
            losses_count=losses_count,
            total_matches=total_matches,
            live_matches=live_matches,
            recent_bets=[dict(b) for b in recent_bets],
            active_matches=[dict(m) for m in active_matches],
            top_bettors=[dict(b) for b in top_bettors],
            settings={
                'cricket_enabled': get_setting('cricket_enabled', 'false'),
                'cricket_house_margin': get_setting('cricket_house_margin', '12'),
                'cricket_min_bet': get_setting('cricket_min_bet', '10'),
                'cricket_max_bet': get_setting('cricket_max_bet', '5000'),
                'cricket_max_bet_per_match': get_setting('cricket_max_bet_per_match', '10000'),
                'cricket_max_exposure_per_market': get_setting('cricket_max_exposure_per_market', '100000'),
                'cricket_max_daily_win_user': get_setting('cricket_max_daily_win_user', '50000'),
                'cricket_new_user_boost': get_setting('cricket_new_user_boost', 'true'),
                'cricket_vip_penalty': get_setting('cricket_vip_penalty', 'true'),
                'cricket_api_key': get_setting('cricket_api_key', ''),
                'cricket_refresh_seconds': get_setting('cricket_refresh_seconds', '30'),
                'cricket_match_winner_enabled': get_setting('cricket_match_winner_enabled', 'true'),
                'cricket_toss_winner_enabled': get_setting('cricket_toss_winner_enabled', 'true'),
            }
        )
    except Exception as e:
        logger.error(f"admin_cricket_page error: {e}", exc_info=True)
        return render_template('errors/500.html'), 500


@app.route('/admin/cricket/bets')
@admin_required
def admin_cricket_bets_page():
    try:
        page = request.args.get('page', 1, type=int)
        per_page = 50
        offset = (page - 1) * per_page
        filter_status = request.args.get('status', 'all')
        filter_user = request.args.get('user', '')
        conn = get_db(); cur = conn.cursor()
        where_clauses = []
        params = []
        if filter_status != 'all':
            where_clauses.append('cb.status = %s')
            params.append(filter_status)
        if filter_user:
            where_clauses.append('u.username ILIKE %s')
            params.append(f'%{filter_user}%')
        where_sql = 'WHERE ' + ' AND '.join(where_clauses) if where_clauses else ''
        cur.execute(f'''
            SELECT COUNT(*) as c FROM cricket_bets cb
            JOIN users u ON u.id = cb.user_id
            {where_sql}
        ''', params)
        total = cur.fetchone()['c']
        total_pages = max(1, (total + per_page - 1) // per_page)
        cur.execute(f'''
            SELECT cb.*, u.username, u.email
            FROM cricket_bets cb
            JOIN users u ON u.id = cb.user_id
            {where_sql}
            ORDER BY cb.placed_at DESC LIMIT %s OFFSET %s
        ''', params + [per_page, offset])
        bets = cur.fetchall()
        cur.close(); conn.close()
        return render_template('admin/cricket_bets.html',
            bets=[dict(b) for b in bets],
            total=total, total_pages=total_pages, current_page=page,
            filter_status=filter_status, filter_user=filter_user)
    except Exception as e:
        logger.error(f"admin_cricket_bets_page error: {e}", exc_info=True)
        return render_template('errors/500.html'), 500


@app.route('/admin/cricket/matches')
@admin_required
def admin_cricket_matches_page():
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('''
            SELECT cm.*,
                   COUNT(cb.id) as bet_count,
                   COALESCE(SUM(cb.amount), 0) as total_bet_amount,
                   COALESCE(SUM(CASE WHEN cb.status='pending' THEN cb.potential_win ELSE 0 END), 0) as market_exposure
            FROM cricket_matches cm
            LEFT JOIN cricket_bets cb ON cb.match_id = cm.match_id
            GROUP BY cm.id
            ORDER BY cm.last_updated DESC LIMIT 100
        ''')
        matches = cur.fetchall()
        cur.close(); conn.close()
        return render_template('admin/cricket_matches.html',
            matches=[dict(m) for m in matches])
    except Exception as e:
        logger.error(f"admin_cricket_matches_page error: {e}")
        return render_template('errors/500.html'), 500


@app.route('/admin/cricket/user/<int:uid>')
@admin_required
def admin_cricket_user_history(uid):
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT * FROM users WHERE id=%s', (uid,))
        user = cur.fetchone()
        if not user:
            cur.close(); conn.close()
            return redirect(url_for('admin_cricket_page'))
        cur.execute('''
            SELECT * FROM cricket_bets WHERE user_id=%s
            ORDER BY placed_at DESC LIMIT 200
        ''', (uid,))
        bets = cur.fetchall()
        cur.execute('''
            SELECT * FROM user_activity_log 
            WHERE user_id=%s 
            ORDER BY created_at DESC LIMIT 200
        ''', (uid,))
        activities = cur.fetchall()
        cur.execute('''
            SELECT 
                COUNT(*) as total_bets,
                COALESCE(SUM(amount), 0) as total_wagered,
                COALESCE(SUM(CASE WHEN status='won' THEN actual_win ELSE 0 END), 0) as total_won,
                COUNT(CASE WHEN status='won' THEN 1 END) as wins,
                COUNT(CASE WHEN status='lost' THEN 1 END) as losses,
                COUNT(CASE WHEN status='pending' THEN 1 END) as pending
            FROM cricket_bets WHERE user_id=%s
        ''', (uid,))
        stats = cur.fetchone()
        cur.close(); conn.close()
        return render_template('admin/cricket_user_history.html',
            user=dict(user),
            bets=[dict(b) for b in bets],
            activities=[dict(a) for a in activities],
            stats=dict(stats) if stats else {})
    except Exception as e:
        logger.error(f"admin_cricket_user_history error: {e}", exc_info=True)
        return render_template('errors/500.html'), 500


# ═══ CRICKET ADMIN APIs ═══
@app.route('/admin/api/cricket/suspend_match/<match_id>', methods=['POST'])
@admin_required
def admin_cricket_suspend_match(match_id):
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('UPDATE cricket_matches SET is_bettable=FALSE WHERE match_id=%s', (match_id,))
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True, 'message': 'Match suspended'})
    except Exception as e:
        return jsonify({'success': False, 'message': 'Failed'})


@app.route('/admin/api/cricket/resume_match/<match_id>', methods=['POST'])
@admin_required
def admin_cricket_resume_match(match_id):
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('UPDATE cricket_matches SET is_bettable=TRUE WHERE match_id=%s', (match_id,))
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True, 'message': 'Match resumed'})
    except Exception as e:
        return jsonify({'success': False, 'message': 'Failed'})


@app.route('/admin/api/cricket/manual_settle/<match_id>', methods=['POST'])
@admin_required
def admin_cricket_manual_settle(match_id):
    try:
        data = request.json or {}
        winner_short = data.get('winner', '').strip()
        market_type = data.get('market_type', 'match_winner')
        if not winner_short:
            return jsonify({'success': False, 'message': 'Winner required'})
        conn = get_db(); cur = conn.cursor()
        cur.execute('UPDATE cricket_matches SET match_winner=%s, status=%s WHERE match_id=%s',
                   (winner_short, 'completed', match_id))
        result = BetProcessor.settle_match_bets(conn, match_id, winner_short, market_type)
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True, 
            'message': f'Settled {result["settled"]} bets. Payout: ₹{result["total_payout"]:.0f}. Winners: {result["winners"]}'})
    except Exception as e:
        logger.error(f"admin_cricket_manual_settle error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})


@app.route('/admin/api/cricket/refund_match/<match_id>', methods=['POST'])
@admin_required
def admin_cricket_refund_match(match_id):
    try:
        data = request.json or {}
        reason = data.get('reason', 'Admin refund')
        conn = get_db(); cur = conn.cursor()
        result = BetProcessor.refund_match_bets(conn, match_id, reason)
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True,
            'message': f'Refunded {result["refunded"]} bets, ₹{result["amount"]:.0f}'})
    except Exception as e:
        return jsonify({'success': False, 'message': 'Failed'})


@app.route('/admin/api/cricket/refund_bet/<int:bet_id>', methods=['POST'])
@admin_required
def admin_cricket_refund_bet(bet_id):
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT * FROM cricket_bets WHERE id=%s AND status=%s', (bet_id, 'pending'))
        bet = cur.fetchone()
        if not bet:
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'Bet not found or already settled'})
        cur.execute('UPDATE users SET balance = balance + %s WHERE id=%s',
                   (bet['amount'], bet['user_id']))
        cur.execute("UPDATE cricket_bets SET status='refunded', settled_at=NOW() WHERE id=%s", (bet_id,))
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True, 'message': f'Refunded ₹{bet["amount"]:.0f}'})
    except Exception as e:
        return jsonify({'success': False, 'message': 'Failed'})


@app.route('/admin/api/cricket/force_refresh', methods=['POST'])
@admin_required
def admin_cricket_force_refresh():
    try:
        CRICKET_CACHE['last_fetch'] = 0
        matches = get_cricket_matches_cached()
        return jsonify({'success': True, 'message': f'Refreshed {len(matches)} matches'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})
@app.route('/admin/cricket/reset')
@admin_required
def admin_cricket_reset():
    """COMPLETE reset - delete everything and refetch"""
    try:
        conn = get_db(); cur = conn.cursor()
        
        # Count old data
        cur.execute("SELECT COUNT(*) as c FROM cricket_matches")
        old_matches = cur.fetchone()['c']
        
        cur.execute("SELECT COUNT(*) as c FROM cricket_bets WHERE status='pending'")
        pending_bets = cur.fetchone()['c']
        
        # DELETE EVERYTHING
        cur.execute("DELETE FROM cricket_matches")
        cur.execute("DELETE FROM cricket_exposure")
        
        # Optionally refund pending bets from old matches
        cur.execute("""
            SELECT id, user_id, amount FROM cricket_bets WHERE status='pending'
        """)
        pending = cur.fetchall()
        refunded = 0
        for b in pending:
            cur.execute('UPDATE users SET balance = balance + %s WHERE id=%s',
                       (b['amount'], b['user_id']))
            cur.execute("UPDATE cricket_bets SET status='refunded', settled_at=NOW() WHERE id=%s",
                       (b['id'],))
            refunded += 1
        
        conn.commit()
        cur.close(); conn.close()
        
        # Clear memory cache
        CRICKET_CACHE['matches'] = []
        CRICKET_CACHE['last_fetch'] = 0
        
        # Force fresh fetch
        matches = get_cricket_matches_cached()
        
        live_count = len([m for m in matches if m.get('status') == 'live'])
        upcoming_count = len([m for m in matches if m.get('status') == 'upcoming'])
        completed_count = len([m for m in matches if m.get('status') == 'completed'])
        real_count = len([m for m in matches if not m.get('match_id', '').startswith('sim_')])
        sim_count = len([m for m in matches if m.get('match_id', '').startswith('sim_')])
        
        html = f"""
        <html><head><title>Cricket Reset Complete</title>
        <style>
        body{{font-family:monospace;background:#000;color:#0f0;padding:30px;}}
        .box{{background:#111;padding:20px;border-radius:10px;margin:15px 0;border:1px solid #333;}}
        .ok{{color:#0f0;font-weight:bold;font-size:20px;}}
        .warn{{color:#fa0;}}
        .bad{{color:#f00;}}
        a{{color:#0af;padding:8px 16px;background:#222;border-radius:6px;display:inline-block;margin:5px;text-decoration:none;}}
        a:hover{{background:#333;}}
        h1{{color:#0f0;}}
        h2{{color:#fa0;border-bottom:1px solid #333;padding-bottom:8px;}}
        </style></head><body>
        <h1>🧹 CRICKET RESET COMPLETE!</h1>
        
        <div class="box">
        <h2>🗑️ Cleanup Done</h2>
        <p>✅ Deleted <b>{old_matches}</b> old matches from database</p>
        <p>✅ Refunded <b>{refunded}</b> pending bets to users</p>
        <p>✅ Cleared memory cache</p>
        </div>
        
        <div class="box">
        <h2>🏏 Fresh Data Loaded</h2>
        <p class="ok">📊 Total: {len(matches)} matches</p>
        <p>🔴 Live: <b>{live_count}</b></p>
        <p>📅 Upcoming: <b>{upcoming_count}</b></p>
        <p>✅ Completed: <b>{completed_count}</b></p>
        <p class="warn">📡 From Real API: <b>{real_count}</b></p>
        <p class="warn">🎬 Simulated: <b>{sim_count}</b></p>
        </div>
        
        <div class="box">
        <h2>➡️ Next Steps</h2>
        <a href='/admin/cricket'>← Cricket Admin</a>
        <a href='/cricket'>👤 User View</a>
        <a href='/admin/cricket/debug'>🐛 Debug</a>
        <a href='/admin/cricket/reset'>🔄 Reset Again</a>
        </div>
        </body></html>
        """
        return html
    except Exception as e:
        import traceback
        return f"<h1 style='color:red'>Error: {str(e)}</h1><pre>{traceback.format_exc()}</pre>", 500

# ================================================================
# CRICKET DEBUG ROUTE
# ================================================================
@app.route('/admin/cricket/debug')
@admin_required
def admin_cricket_debug():
    """Debug endpoint for Cricbuzz RapidAPI"""
    import requests as req_lib
    
    api_key = get_setting('cricket_api_key', '')
    
    html = f"""
    <html><head><title>Cricket Debug</title>
    <style>
    body{{font-family:monospace;background:#0a0a0a;color:#0f0;padding:20px;}}
    .box{{background:#1a1a1a;padding:15px;margin:10px 0;border-radius:8px;border:1px solid #333;}}
    .ok{{color:#0f0;}} .bad{{color:#f00;}} .warn{{color:#fa0;}}
    pre{{background:#000;padding:10px;overflow-x:auto;max-height:400px;overflow-y:auto;color:#0af;font-size:11px;}}
    h2{{color:#fa0;border-bottom:1px solid #333;padding-bottom:5px;}}
    a{{color:#0af;}}
    </style></head><body>
    <h1>🏏 Cricbuzz API Debug</h1>
    <p><a href='/admin/cricket/reset'>🧹 RESET</a> | 
    <a href='/admin/cricket'>← Cricket Admin</a> | 
    <a href='/cricket'>👤 User View</a></p>
    """
    
    html += f"<div class='box'><h2>1. API Key Check</h2>"
    if not api_key:
        html += "<span class='bad'>❌ NO API KEY SET!</span>"
    else:
        html += f"<span class='ok'>✅ Key: {api_key[:20]}...{api_key[-10:]}</span>"
    html += "</div>"
    
    enabled = get_setting('cricket_enabled', 'false')
    html += f"<div class='box'><h2>2. Cricket Enabled</h2>"
    html += f"<span class='{'ok' if enabled=='true' else 'bad'}'>{enabled.upper()}</span></div>"
    
    # Test 3: Live Matches
    html += "<div class='box'><h2>3. Cricbuzz - LIVE Matches</h2>"
    try:
        headers = {
            "x-rapidapi-host": "cricbuzz-cricket.p.rapidapi.com",
            "x-rapidapi-key": api_key
        }
        r = req_lib.get("https://cricbuzz-cricket.p.rapidapi.com/matches/v1/live",
                        headers=headers, timeout=15)
        html += f"<p>Status: <span class='{'ok' if r.status_code==200 else 'bad'}'>{r.status_code}</span></p>"
        html += f"<p>Response length: {len(r.text)} bytes</p>"
        html += f"<pre>{r.text[:2500]}</pre>"
    except Exception as e:
        html += f"<span class='bad'>❌ ERROR: {str(e)}</span>"
    html += "</div>"
    
    # Test 4: Upcoming Matches
    html += "<div class='box'><h2>4. Cricbuzz - UPCOMING Matches</h2>"
    try:
        r = req_lib.get("https://cricbuzz-cricket.p.rapidapi.com/matches/v1/upcoming",
                        headers=headers, timeout=15)
        html += f"<p>Status: <span class='{'ok' if r.status_code==200 else 'bad'}'>{r.status_code}</span></p>"
        html += f"<pre>{r.text[:2500]}</pre>"
    except Exception as e:
        html += f"<span class='bad'>❌ ERROR: {str(e)}</span>"
    html += "</div>"
    
    # Test 5: Recent Matches
    html += "<div class='box'><h2>5. Cricbuzz - RECENT Matches</h2>"
    try:
        r = req_lib.get("https://cricbuzz-cricket.p.rapidapi.com/matches/v1/recent",
                        headers=headers, timeout=15)
        html += f"<p>Status: <span class='{'ok' if r.status_code==200 else 'bad'}'>{r.status_code}</span></p>"
        html += f"<pre>{r.text[:2500]}</pre>"
    except Exception as e:
        html += f"<span class='bad'>❌ ERROR: {str(e)}</span>"
    html += "</div>"
    
    # Test 6: Our Parser
    html += "<div class='box'><h2>6. Our Parser Test</h2>"
    try:
        live = CricbuzzAPI.get_live_matches(api_key)
        upcoming = CricbuzzAPI.get_upcoming_matches(api_key)
        recent = CricbuzzAPI.get_recent_matches(api_key)
        html += f"<p>Live: <span class='ok'>{len(live)}</span></p>"
        html += f"<p>Upcoming: <span class='ok'>{len(upcoming)}</span></p>"
        html += f"<p>Recent: <span class='ok'>{len(recent)}</span></p>"
        
        all_parsed = live + upcoming + recent
        if all_parsed:
            html += "<h3>Sample Parsed Match:</h3><pre>"
            import json
            html += json.dumps(all_parsed[0], indent=2, default=str)
            html += "</pre>"
    except Exception as e:
        import traceback
        html += f"<span class='bad'>❌ Parser Error: {str(e)}</span>"
        html += f"<pre>{traceback.format_exc()}</pre>"
    html += "</div>"
    
    # Test 7: Database
    html += "<div class='box'><h2>7. Database Cricket Matches</h2>"
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute("SELECT status, COUNT(*) as c FROM cricket_matches GROUP BY status")
        counts = cur.fetchall()
        html += "<p>Status counts: "
        for c in counts:
            html += f"<span class='ok'>{c['status']}={c['c']}</span> "
        html += "</p>"
        
        cur.execute("SELECT match_id, team1_short, team2_short, status, status_text FROM cricket_matches ORDER BY last_updated DESC LIMIT 10")
        rows = cur.fetchall()
        html += "<table border='1' style='color:#fff;border-collapse:collapse;width:100%;'>"
        html += "<tr><th style='padding:8px;background:#333;'>ID</th><th style='padding:8px;background:#333;'>Teams</th><th style='padding:8px;background:#333;'>Status</th><th style='padding:8px;background:#333;'>Text</th></tr>"
        for r in rows:
            html += f"<tr><td style='padding:8px;'>{r['match_id'][:20]}</td><td style='padding:8px;'>{r['team1_short']} vs {r['team2_short']}</td><td style='padding:8px;'>{r['status']}</td><td style='padding:8px;'>{(r['status_text'] or '')[:40]}</td></tr>"
        html += "</table>"
        cur.close(); conn.close()
    except Exception as e:
        html += f"<span class='bad'>❌ DB Error: {str(e)}</span>"
    html += "</div>"
    
    html += "</body></html>"
    return html


# ================================================================
# BACKGROUND SCHEDULER
# ================================================================
_scheduler_started = False
_scheduler_lock = threading.Lock()

def cricket_background_worker():
    logger.info("🏏 Cricket background worker started")
    while True:
        try:
            time.sleep(30)
            if get_setting('cricket_enabled', 'false').lower() == 'true':
                try:
                    matches = get_cricket_matches_cached()
                    logger.info(f"🏏 Auto-refreshed {len(matches)} matches")
                except Exception as e:
                    logger.error(f"cricket worker error: {e}")
        except Exception as e:
            logger.error(f"cricket_background_worker outer error: {e}")
            time.sleep(60)

def start_scheduler():
    global _scheduler_started
    with _scheduler_lock:
        if _scheduler_started:
            return
        _scheduler_started = True
        t = threading.Thread(target=cricket_background_worker, daemon=True)
        t.start()
        logger.info("✅ Cricket scheduler started")


@app.route('/api/cron/cricket', methods=['GET', 'POST'])
def cron_refresh_cricket():
    """Serverless-friendly cricket refresh endpoint protected by CRON_SECRET or admin session."""
    cron_secret = (os.getenv('CRON_SECRET') or '').strip()
    auth_header = request.headers.get('Authorization', '')
    is_cron_auth = bool(cron_secret and auth_header == f'Bearer {cron_secret}')
    if not (is_cron_auth or session.get('is_admin')):
        return jsonify({'success': False, 'message': 'Unauthorized'}), 403
    if get_setting('cricket_enabled', 'false').lower() != 'true':
        return jsonify({'success': True, 'skipped': True, 'message': 'Cricket disabled'})
    CRICKET_CACHE['last_fetch'] = 0
    matches = get_cricket_matches_cached()
    return jsonify({'success': True, 'refreshed': len(matches)})


# ================================================================
# START
# ================================================================
if os.getenv('SKIP_INIT_DB', '').lower() not in ('1', 'true', 'yes'):
    try:
        init_db()
        logger.info(f"✅ Database initialized successfully ({DB_BACKEND})")
    except Exception as e:
        logger.error(f"❌ DB init error: {e}")

if not IS_SERVERLESS and os.getenv('DISABLE_SCHEDULER', '').lower() not in ('1', 'true', 'yes'):
    try:
        start_scheduler()
    except Exception as e:
        logger.error(f"❌ Scheduler start error: {e}")

if __name__ == '__main__':
    port = int(os.getenv('PORT', 5000))
    host = os.getenv('HOST', '0.0.0.0')
    debug_mode = os.getenv('FLASK_DEBUG', '').lower() == 'true'
    app.run(debug=debug_mode, host=host, port=port)
