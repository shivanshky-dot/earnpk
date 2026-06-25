import os
import re
import time
import hashlib
import logging
import datetime
import random
from functools import wraps
import threading
import requests
from flask import Flask, render_template, request, jsonify, session, redirect, url_for
from database import (get_db, init_db, ensure_referral_code,
                      process_referral_signup, process_referral_commission,
                      get_daily_claim_info, process_daily_claim,
                      utc_to_ist, now_ist, format_ist,
                      is_bank_account_used, lock_bank_account, is_bank_blocked,
                      check_withdrawal_eligibility)

app = Flask(__name__)
app.secret_key = os.getenv('SECRET_KEY', 'EARNPK_SECRET_2024_XYZ')
logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger(__name__)
app.config['DEBUG'] = False
app.config['PROPAGATE_EXCEPTIONS'] = False

from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

@app.before_request
def force_https():
    if request.headers.get('X-Forwarded-Proto') == 'http':
        url = request.url.replace('http://', 'https://', 1)
        return redirect(url, code=301)

BASE_URL = "https://www.mantripk.com/lottery-backend/glserver"
api_session = requests.Session()
api_session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 Chrome/148.0.0.0 Safari/537.36",
    "Referer": "https://www.mantripk.com/",
    "Origin": "https://www.mantripk.com",
    "Content-Type": "application/x-www-form-urlencoded",
    "Accept": "*/*"
})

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
    """Safely convert value to int"""
    try:
        return int(float(str(val).strip()))
    except (ValueError, TypeError):
        return default

def safe_float(val, default=0.0):
    """Safely convert value to float"""
    try:
        return float(str(val).strip())
    except (ValueError, TypeError):
        return default

def api_call_with_retry(url, params, max_retries=3, delay=2):
    last_error = None
    for attempt in range(max_retries):
        try:
            r = api_session.post(url, params=params, timeout=30)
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
            last_error = {"res": 0, "resMsg": str(e)}
            if attempt < max_retries - 1:
                time.sleep(delay)
    return last_error or {"res": 0, "resMsg": "Failed after retries"}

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
            'created_at': time.time()
        }
    steps[clean_mobile][step_name] = True
    session['task_steps'] = steps
    session.modified = True
    return True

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
            cur.close()
            conn.close()
            return redirect(url_for('login'))

        if user['is_banned']:
            session.clear()
            cur.close()
            conn.close()
            return redirect(url_for('banned'))

        if not user['referral_code']:
            try:
                ensure_referral_code(user['id'], user['username'])
                cur.execute('SELECT * FROM users WHERE id = %s', (session['user_id'],))
                user = cur.fetchone()
            except Exception as re:
                logger.error(f"ensure_referral_code: {re}")

        cur.execute(
            'SELECT * FROM tasks WHERE user_id = %s ORDER BY created_at DESC LIMIT 50',
            (session['user_id'],))
        tasks = cur.fetchall()

        cur.execute(
            'SELECT * FROM withdrawals WHERE user_id = %s ORDER BY created_at DESC LIMIT 20',
            (session['user_id'],))
        withdrawals = cur.fetchall()

        cur.execute('''
            SELECT rt.*, u.username AS referred_username
            FROM referral_transactions rt
            JOIN users u ON u.id = rt.referred_id
            WHERE rt.referrer_id = %s
            ORDER BY rt.created_at DESC LIMIT 50
        ''', (session['user_id'],))
        referral_txns = cur.fetchall()

        cur.execute('''
            SELECT id, username, created_at, tasks_completed
            FROM users WHERE referred_by = %s
            ORDER BY created_at DESC
        ''', (session['user_id'],))
        referred_users = cur.fetchall()

        cur.execute('''
            SELECT * FROM investments WHERE user_id = %s
            ORDER BY started_at DESC LIMIT 20
        ''', (session['user_id'],))
        investments = cur.fetchall()

        cur.execute('''
            SELECT * FROM deposits WHERE user_id = %s
            ORDER BY created_at DESC LIMIT 10
        ''', (session['user_id'],))
        deposits = cur.fetchall()

        cur.close()
        conn.close()

        daily_info = get_daily_claim_info(session['user_id'])

        settings = {
            'task_reward': get_setting('task_reward', '20'),
            'min_withdrawal': get_setting('min_withdrawal', '120'),
            'announcement': get_setting('announcement', ''),
            'referral_signup_bonus': get_setting('referral_signup_bonus', '10'),
            'referral_commission_pct': get_setting('referral_commission_pct', '10'),
            'referral_enabled': get_setting('referral_enabled', 'true'),
            'daily_reward_rate': get_setting('daily_reward_rate', '1'),
            'daily_reward_enabled': get_setting('daily_reward_enabled', 'true'),
            'support_telegram': get_setting('support_telegram', 'https://t.me/yourusername'),
            'color_game_enabled': get_setting('color_game_enabled', 'false'),
            'investment_enabled': get_setting('investment_enabled', 'false'),
            'deposit_enabled': get_setting('deposit_enabled', 'false'),
        }

        return render_template('index.html',
            user=dict(user),
            tasks=[dict(t) for t in tasks],
            withdrawals=[dict(w) for w in withdrawals],
            referral_txns=[dict(r) for r in referral_txns],
            referred_users=[dict(u) for u in referred_users],
            investments=[dict(i) for i in investments],
            deposits=[dict(d) for d in deposits],
            settings=settings,
            daily_info=daily_info,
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

            conn = get_db()
            cur = conn.cursor()
            cur.execute('SELECT * FROM users WHERE email = %s', (email,))
            user = cur.fetchone()
            cur.close()
            conn.close()

            if not user or user['password'] != hash_password(password):
                return jsonify({'success': False, 'message': 'Invalid email or password'})

            if user['is_banned']:
                return jsonify({'success': False, 'message': 'Account suspended'})

            session['user_id'] = user['id']
            session['username'] = user['username']
            session['task_steps'] = {}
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
        conn = None
        cur = None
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

            conn = get_db()
            cur = conn.cursor()

            cur.execute('SELECT id FROM users WHERE username = %s', (username,))
            if cur.fetchone():
                cur.close()
                conn.close()
                return jsonify({'success': False,
                                'message': 'Username already taken. Please choose another.'})

            cur.execute('SELECT id FROM users WHERE email = %s', (email,))
            if cur.fetchone():
                cur.close()
                conn.close()
                return jsonify({'success': False,
                                'message': 'Email already registered. Please login instead.'})

            cur.execute(
                'INSERT INTO users (username, email, password) VALUES (%s, %s, %s) RETURNING id',
                (username, email, hash_password(password))
            )
            uid = cur.fetchone()['id']
            conn.commit()
            cur.close()
            conn.close()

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
            return jsonify({
                'success': True,
                'referral_bonus': referral_used,
                'bonus_amount': bonus_amount
            })

        except Exception as e:
            err = str(e).lower()
            logger.error(f"register error: {e}")
            try:
                if conn:
                    conn.rollback()
                if cur:
                    cur.close()
                if conn:
                    conn.close()
            except Exception:
                pass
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
        conn = get_db()
        cur = conn.cursor()
        cur.execute('SELECT * FROM users WHERE id = %s', (session['user_id'],))
        user = cur.fetchone()
        cur.execute(
            'SELECT * FROM tasks WHERE user_id = %s ORDER BY created_at DESC',
            (session['user_id'],))
        tasks = cur.fetchall()
        cur.execute(
            'SELECT * FROM withdrawals WHERE user_id = %s ORDER BY created_at DESC',
            (session['user_id'],))
        wds = cur.fetchall()
        cur.close()
        conn.close()

        daily_info = get_daily_claim_info(session['user_id'])

        return jsonify({
            'success': True,
            'balance': round(safe_float(user['balance']), 2),
            'total_earned': round(safe_float(user['total_earned']), 2),
            'tasks_completed': user['tasks_completed'],
            'referral_earnings': round(safe_float(user['referral_earnings']), 2),
            'total_referrals': user['total_referrals'] or 0,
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
        conn = get_db()
        cur = conn.cursor()
        cur.execute('SELECT * FROM users WHERE id = %s', (session['user_id'],))
        user = cur.fetchone()
        cur.execute('''
            SELECT rt.*, u.username AS referred_username
            FROM referral_transactions rt
            JOIN users u ON u.id = rt.referred_id
            WHERE rt.referrer_id = %s
            ORDER BY rt.created_at DESC LIMIT 50
        ''', (session['user_id'],))
        txns = cur.fetchall()
        cur.execute('''
            SELECT id, username, created_at, tasks_completed
            FROM users WHERE referred_by = %s
            ORDER BY created_at DESC
        ''', (session['user_id'],))
        referred = cur.fetchall()
        cur.close()
        conn.close()

        return jsonify({
            'success': True,
            'referral_code': user['referral_code'] or '',
            'referral_earnings': round(safe_float(user['referral_earnings']), 2),
            'total_referrals': user['total_referrals'] or 0,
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
    return jsonify({
        'password': get_setting('task_account_password', 'quantum'),
        'referral': get_setting('referral_code', ''),
        'task_reward': get_setting('task_reward', '20'),
    })


@app.route('/api/check_mobile', methods=['POST'])
@login_required
def check_mobile():
    try:
        raw = (request.json or {}).get('mobile', '')
        clean = raw.replace('+91', '').replace('+', '').strip()
        mobile = '+91' + clean
        conn = get_db()
        cur = conn.cursor()
        cur.execute('SELECT id FROM tasks WHERE mobile = %s OR mobile = %s', (clean, mobile))
        found = cur.fetchone()
        cur.close()
        conn.close()
        return jsonify({'exists': bool(found)})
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
        result = api_call_with_retry(
            f"{BASE_URL}/smsserver/getCode",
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
        result = api_call_with_retry(
            f"{BASE_URL}/smsserver/getCode",
            {"mobile": mobile}, max_retries=3, delay=2)
        return jsonify(result)
    except Exception as e:
        return jsonify({"res": 0, "resMsg": "Failed"})


@app.route('/api/sendWithdrawOTP', methods=['POST'])
@login_required
def send_withdraw_otp():
    try:
        mobile = fmt_mobile((request.json or {}).get('mobile', ''))
        result = api_call_with_retry(
            f"{BASE_URL}/smsserver/getCode",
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
        password = d.get('password', get_setting('task_account_password', 'quantum'))
        code = d.get('code', '')
        referral = d.get('referral', get_setting('referral_code', ''))
        ph = md5(password)
        params = {"mobile": mobile, "password": ph, "code": code, "recommendation": referral}
        result = api_call_with_retry(
            f"{BASE_URL}/user/regist", params, max_retries=3, delay=2)
        if result.get('res') == 1 or result.get('res') == '1':
            mark_step_done(mobile, 'step2_verified', result)
        return jsonify(result)
    except Exception as e:
        return jsonify({"res": 0, "resMsg": "Registration failed"})


@app.route('/api/resetPassword', methods=['POST'])
@login_required
def api_reset_password():
    try:
        d = request.json or {}
        mobile = fmt_mobile(d.get('mobile', ''))
        code = d.get('code', '')
        password = get_setting('task_account_password', 'quantum')
        ph = md5(password)
        result = api_call_with_retry(
            f"{BASE_URL}/user/fogetPSW",
            {"mobile": mobile, "code": code, "password": ph},
            max_retries=3, delay=2)
        if result.get('res') == 1 or result.get('res') == '1':
            mark_step_done(mobile, 'step2_verified', result)
        return jsonify(result)
    except Exception as e:
        return jsonify({"res": 0, "resMsg": "Reset failed"})


@app.route('/api/login', methods=['POST'])
@login_required
def api_login():
    try:
        d = request.json or {}
        mobile = fmt_mobile(d.get('mobile', ''))
        password = d.get('password', get_setting('task_account_password', 'quantum'))
        ph = md5(password)
        result = api_call_with_retry(
            f"{BASE_URL}/user/login",
            {"mobile": mobile, "password": ph},
            max_retries=3, delay=2)
        if result.get('res') == 1:
            token = result.get('obj', {}).get('token', '')
            if token:
                api_session.headers.update({'web-token': token, 'app-token': token})
                api_session.cookies.set('token', token, domain='mantripk.com')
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
        login_result = api_call_with_retry(
            f"{BASE_URL}/user/login",
            {"mobile": mobile, "password": ph},
            max_retries=2, delay=1)
        if login_result.get('res') == 1:
            token = login_result.get('obj', {}).get('token', '')
            if token:
                api_session.headers.update({'web-token': token, 'app-token': token})
                api_session.cookies.set('token', token, domain='mantripk.com')

        params = {
            "mobileNumber": mobile,
            "IFSCCode": get_setting('bank_ifsc_code', ''),
            "UPIAccount": get_setting('bank_upi_id', ''),
            "email": get_setting('bank_email', ''),
            "bankName": get_setting('bank_name', ''),
            "bankType": get_setting('bank_type', '3'),
            "actualName": get_setting('bank_holder_name', ''),
            "code": code
        }
        result = api_call_with_retry(
            f"{BASE_URL}/cash/addBankCard",
            params, max_retries=3, delay=2)
        msg = (result.get('resMsg', '') or '').lower()
        is_success = (result.get('res') == 1 or result.get('res') == '1')
        is_already_exists = (
            ('exist' in msg or 'already' in msg) and
            'code' not in msg and 'otp' not in msg and
            'invalid' not in msg and 'expire' not in msg
        )
        if is_success or is_already_exists:
            mark_step_done(mobile, 'step3_bank_added', {'res': 1, 'resMsg': 'OK'})
        return jsonify(result)
    except Exception as e:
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
        login_result = api_call_with_retry(
            f"{BASE_URL}/user/login",
            {"mobile": mobile, "password": ph_login},
            max_retries=2, delay=1)
        if login_result.get('res') == 1:
            token = login_result.get('obj', {}).get('token', '')
            if token:
                api_session.headers.update({'web-token': token, 'app-token': token})
                api_session.cookies.set('token', token, domain='mantripk.com')
        pw = get_setting('withdraw_password', 'quantum123')
        ph = md5(pw)
        result = api_call_with_retry(
            f"{BASE_URL}/user/changeWithdrawPsw",
            {"mobile": mobile, "code": code, "password": ph},
            max_retries=3, delay=2)
        is_success = (result.get('res') == 1 or result.get('res') == '1')
        if is_success:
            mark_step_done(mobile, 'step4_password_set', result)
        return jsonify(result)
    except Exception as e:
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
            return jsonify({'success': False,
                            'message': 'Please complete all steps. ' + msg})

        reward = safe_float(get_setting('task_reward', '20'))
        conn = get_db()
        cur = conn.cursor()
        clean = mobile.replace('+91', '').replace('+', '').strip()
        cur.execute(
            'SELECT id FROM tasks WHERE mobile = %s OR mobile = %s',
            (clean, '+91' + clean))
        if cur.fetchone():
            cur.close()
            conn.close()
            clear_task_steps(mobile)
            return jsonify({'success': False, 'message': 'Mobile already used'})

        cur.execute(
            "INSERT INTO tasks (user_id, mobile, status, earned) "
            "VALUES (%s, %s, 'completed', %s) RETURNING id",
            (session['user_id'], '+91' + clean, reward)
        )
        task_id = cur.fetchone()['id']
        cur.execute(
            'UPDATE users SET balance = balance + %s, '
            'total_earned = total_earned + %s, '
            'tasks_completed = tasks_completed + 1 WHERE id = %s',
            (reward, reward, session['user_id'])
        )
        conn.commit()
        cur.close()
        conn.close()

        clear_task_steps(mobile)

        try:
            process_referral_commission(task_id, session['user_id'], reward)
        except Exception as ce:
            logger.error(f"commission error: {ce}")

        daily_info = get_daily_claim_info(session['user_id'])

        try:
            conn2 = get_db()
            cur2 = conn2.cursor()
            cur2.execute(
                'SELECT balance, total_earned, tasks_completed FROM users WHERE id = %s',
                (session['user_id'],))
            updated_user = cur2.fetchone()
            cur2.close()
            conn2.close()
        except Exception:
            updated_user = None

        return jsonify({
            'success': True,
            'earned': reward,
            'daily_info': daily_info,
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

        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            'SELECT bank_blocked, bank_block_reason FROM users WHERE id = %s',
            (session['user_id'],))
        user = cur.fetchone()
        cur.close()
        conn.close()

        if user and user['bank_blocked']:
            return jsonify({
                'success': False,
                'blocked': True,
                'message': f'Your bank is blocked. Reason: {user["bank_block_reason"] or "Contact support"}'
            })

        can_withdraw, required, current, message = check_withdrawal_eligibility(
            session['user_id'], amount)

        return jsonify({
            'success': True,
            'can_withdraw': can_withdraw,
            'required_referrals': required,
            'current_referrals': current,
            'needed_more': max(0, required - current),
            'message': message
        })
    except Exception as e:
        logger.error(f"check_withdrawal error: {e}")
        return jsonify({'success': False, 'message': 'Error'})


@app.route('/withdrawal/request', methods=['POST'])
@login_required
def withdrawal_request():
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
            return jsonify({'success': False,
                            'message': f'Minimum withdrawal is ₹{min_wd:.0f}'})

        if not all([bank_name, bank_acc, ifsc, holder_name]):
            return jsonify({'success': False, 'message': 'Fill all bank details'})

        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            'SELECT balance, bank_blocked, bank_block_reason FROM users WHERE id = %s',
            (session['user_id'],))
        user = cur.fetchone()

        if user['bank_blocked']:
            cur.close()
            conn.close()
            return jsonify({'success': False,
                          'message': f'Bank blocked: {user["bank_block_reason"] or "Contact support"}'})

        if user['balance'] < min_wd or amount > user['balance']:
            cur.close()
            conn.close()
            return jsonify({'success': False, 'message': 'Insufficient balance'})

        is_blocked, block_reason = is_bank_blocked(bank_acc, ifsc)
        if is_blocked:
            cur.close()
            conn.close()
            return jsonify({'success': False,
                          'message': f'This bank account is blocked: {block_reason}'})

        if is_bank_account_used(bank_acc, ifsc, exclude_user_id=session['user_id']):
            cur.close()
            conn.close()
            return jsonify({'success': False,
                          'message': '❌ This bank account is already linked to another user!'})

        can_withdraw, required, current, message = check_withdrawal_eligibility(
            session['user_id'], amount)

        if not can_withdraw:
            cur.close()
            conn.close()
            return jsonify({
                'success': False,
                'referral_required': True,
                'required_referrals': required,
                'current_referrals': current,
                'needed_more': required - current,
                'message': message
            })

        lock_bank_account(session['user_id'], bank_acc, ifsc, holder_name, bank_name)

        cur.execute(
            'INSERT INTO withdrawals '
            '(user_id, amount, method, bank_name, bank_acc, ifsc_code, holder_name, mobile, status) '
            'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)',
            (session['user_id'], amount, 'bank', bank_name, bank_acc,
             ifsc, holder_name, mobile, 'pending')
        )
        cur.execute(
            'UPDATE users SET balance = balance - %s, total_withdrawn = total_withdrawn + %s WHERE id = %s',
            (amount, amount, session['user_id'])
        )
        conn.commit()
        cur.close()
        conn.close()

        return jsonify({'success': True,
                        'message': f'₹{amount:.0f} withdrawal submitted! Will be processed in 24-48 hours.'})
    except Exception as e:
        logger.error(f"withdrawal error: {e}")
        return jsonify({'success': False, 'message': 'Something went wrong'})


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
            if password == get_setting('admin_password', 'admin123'):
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

        conn = get_db()
        cur = conn.cursor()

        cur.execute('''
            SELECT u.*,
                   uc.mobile AS cred_mobile, uc.gmail AS cred_gmail,
                   uc.bank_name AS cred_bank, uc.bank_acc AS cred_acc,
                   uc.ifsc_code AS cred_ifsc, uc.upi_id AS cred_upi,
                   uc.actual_name AS cred_name, uc.notes AS cred_notes
            FROM users u
            LEFT JOIN user_credentials uc ON uc.user_id = u.id
            ORDER BY u.created_at DESC
        ''')
        users = cur.fetchall()

        cur.execute('''
            SELECT w.*, u.username, u.email
            FROM withdrawals w JOIN users u ON u.id = w.user_id
            ORDER BY w.created_at DESC
        ''')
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
        cur.execute(
            "SELECT COALESCE(SUM(amount),0) AS s FROM referral_transactions WHERE type='task_commission'")
        total_commission_paid = safe_float(cur.fetchone()['s'])
        cur.execute(
            "SELECT COALESCE(SUM(amount),0) AS s FROM referral_transactions WHERE type='signup_bonus_referrer'")
        total_signup_bonus_paid = safe_float(cur.fetchone()['s'])

        cur.execute('''
            SELECT u.id, u.username, u.email, u.total_referrals, u.referral_earnings, u.referral_code
            FROM users u WHERE u.total_referrals > 0
            ORDER BY u.total_referrals DESC LIMIT 20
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
            JOIN users u ON u.id = d.user_id
            ORDER BY d.created_at DESC LIMIT 50
        ''')
        deposits = cur.fetchall()

        cur.execute('''
            SELECT bb.*, u.username FROM blocked_bank_cards bb
            JOIN users u ON u.id = bb.user_id
            WHERE bb.is_active = TRUE
            ORDER BY bb.blocked_at DESC LIMIT 50
        ''')
        blocked_banks = cur.fetchall()

        cur.close()
        conn.close()

        return render_template('admin/dashboard.html',
            users=[dict(u) for u in users],
            withdrawals=[dict(w) for w in withdrawals],
            tasks=[dict(t) for t in tasks],
            deposits=[dict(d) for d in deposits],
            blocked_banks=[dict(b) for b in blocked_banks],
            total_users=total_users,
            total_paid=total_paid,
            pending_wds=pending_wds,
            total_tasks=total_tasks_count,
            settings=[dict(s) for s in settings],
            current_page=page,
            total_pages=total_pages,
            per_page=per_page,
            total_referral_txns=total_referral_txns,
            total_commission_paid=total_commission_paid,
            total_signup_bonus_paid=total_signup_bonus_paid,
            top_referrers=[dict(r) for r in top_referrers],
            total_daily_claims=total_daily_claims,
            total_daily_paid=total_daily_paid,
            pending_deposits=pending_deposits,
            total_deposits=total_deposits,
            daily_reward_rate=get_setting('daily_reward_rate', '1'),
            daily_reward_enabled=get_setting('daily_reward_enabled', 'true'),
            support_telegram=get_setting('support_telegram', 'https://t.me/yourusername'),
        )
    except Exception as e:
        logger.error(f"admin_dashboard error: {e}", exc_info=True)
        return render_template('errors/500.html'), 500


# ================================================================
# ADMIN API
# ================================================================
@app.route('/admin/api/user/<int:uid>', methods=['GET'])
@admin_required
def admin_get_user(uid):
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute('SELECT * FROM users WHERE id = %s', (uid,))
        user = cur.fetchone()
        cur.execute('SELECT * FROM user_credentials WHERE user_id = %s', (uid,))
        creds = cur.fetchone()
        cur.execute(
            'SELECT * FROM tasks WHERE user_id = %s ORDER BY created_at DESC', (uid,))
        tasks = cur.fetchall()
        cur.execute(
            'SELECT * FROM withdrawals WHERE user_id = %s ORDER BY created_at DESC', (uid,))
        wds = cur.fetchall()
        cur.execute('''
            SELECT rt.*, u.username AS referred_username
            FROM referral_transactions rt
            JOIN users u ON u.id = rt.referred_id
            WHERE rt.referrer_id = %s ORDER BY rt.created_at DESC
        ''', (uid,))
        ref_txns = cur.fetchall()
        cur.execute(
            'SELECT * FROM daily_claims WHERE user_id = %s ORDER BY claimed_at DESC LIMIT 10',
            (uid,))
        daily_claims = cur.fetchall()
        cur.close()
        conn.close()

        return jsonify({
            'success': True,
            'user': dict(user) if user else {},
            'creds': dict(creds) if creds else {},
            'tasks': [dict(t) for t in tasks],
            'withdrawals': [dict(w) for w in wds],
            'referral_txns': [dict(r) for r in ref_txns],
            'daily_claims': [dict(d) for d in daily_claims],
        })
    except Exception as e:
        logger.error(f"admin_get_user error: {e}")
        return jsonify({'success': False})


@app.route('/admin/api/user/<int:uid>/update', methods=['POST'])
@admin_required
def admin_update_user(uid):
    try:
        data = request.json or {}
        conn = get_db()
        cur = conn.cursor()
        if 'balance' in data:
            cur.execute('UPDATE users SET balance=%s WHERE id=%s',
                       (safe_float(data['balance']), uid))
        if 'is_banned' in data:
            cur.execute('UPDATE users SET is_banned=%s WHERE id=%s',
                       (bool(data['is_banned']), uid))
        if 'username' in data:
            cur.execute('UPDATE users SET username=%s WHERE id=%s', (data['username'], uid))
        if 'email' in data:
            cur.execute('UPDATE users SET email=%s WHERE id=%s', (data['email'], uid))

        cred_fields = ['mobile', 'gmail', 'bank_name', 'bank_acc',
                      'ifsc_code', 'upi_id', 'actual_name', 'notes']
        cred_data = {f: data[f] for f in cred_fields if f in data}
        if cred_data:
            cur.execute('SELECT id FROM user_credentials WHERE user_id=%s', (uid,))
            ex = cur.fetchone()
            if ex:
                sets = ', '.join(f'{k}=%s' for k in cred_data)
                cur.execute(
                    f'UPDATE user_credentials SET {sets}, updated_at=NOW() WHERE user_id=%s',
                    (*cred_data.values(), uid))
            else:
                keys = ', '.join(cred_data.keys())
                phs = ', '.join(['%s'] * len(cred_data))
                cur.execute(
                    f'INSERT INTO user_credentials (user_id,{keys}) VALUES (%s,{phs})',
                    (uid, *cred_data.values()))

        conn.commit()
        cur.close()
        conn.close()
        return jsonify({'success': True, 'message': 'Updated!'})
    except Exception as e:
        logger.error(f"admin_update_user error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})


@app.route('/admin/api/user/<int:uid>/delete', methods=['POST'])
@admin_required
def admin_delete_user(uid):
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            'DELETE FROM referral_transactions WHERE referrer_id=%s OR referred_id=%s', (uid, uid))
        cur.execute('DELETE FROM daily_claims WHERE user_id=%s', (uid,))
        cur.execute('DELETE FROM user_credentials WHERE user_id=%s', (uid,))
        cur.execute('DELETE FROM tasks WHERE user_id=%s', (uid,))
        cur.execute('DELETE FROM withdrawals WHERE user_id=%s', (uid,))
        cur.execute('DELETE FROM bank_accounts_locked WHERE user_id=%s', (uid,))
        cur.execute('DELETE FROM blocked_bank_cards WHERE user_id=%s', (uid,))
        cur.execute('DELETE FROM deposits WHERE user_id=%s', (uid,))
        cur.execute('DELETE FROM investments WHERE user_id=%s', (uid,))
        cur.execute('DELETE FROM users WHERE id=%s', (uid,))
        conn.commit()
        cur.close()
        conn.close()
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
        conn = get_db()
        cur = conn.cursor()
        cur.execute('UPDATE users SET balance=balance+%s WHERE id=%s', (amount, uid))
        conn.commit()
        cur.close()
        conn.close()
        return jsonify({'success': True, 'message': f'₹{amount:.0f} added!'})
    except Exception as e:
        logger.error(f"admin_add_balance error: {e}")
        return jsonify({'success': False})


@app.route('/admin/api/withdrawal/<int:wid>/update', methods=['POST'])
@admin_required
def admin_update_withdrawal(wid):
    try:
        status = (request.json or {}).get('status', 'pending')
        conn = get_db()
        cur = conn.cursor()
        cur.execute('UPDATE withdrawals SET status=%s WHERE id=%s', (status, wid))
        conn.commit()
        cur.close()
        conn.close()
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


@app.route('/admin/api/users_list')
@admin_required
def admin_users_list():
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute('SELECT id, username, email FROM users ORDER BY username')
        users = cur.fetchall()
        cur.close()
        conn.close()
        return jsonify({'success': True, 'users': [dict(u) for u in users]})
    except Exception as e:
        logger.error(f"admin_users_list error: {e}")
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

        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            'SELECT id FROM tasks WHERE mobile=%s OR mobile=%s', (clean, formatted))
        if cur.fetchone():
            cur.close()
            conn.close()
            return jsonify({'success': False, 'message': 'Mobile already in database'})

        cur.execute('SELECT id FROM users WHERE id=%s', (user_id,))
        if not cur.fetchone():
            cur.close()
            conn.close()
            return jsonify({'success': False, 'message': 'User not found'})

        cur.execute(
            "INSERT INTO tasks (user_id, mobile, status, earned) VALUES (%s,%s,'completed',%s)",
            (user_id, formatted, earned))
        if give_reward and earned > 0:
            cur.execute(
                'UPDATE users SET balance=balance+%s, total_earned=total_earned+%s, '
                'tasks_completed=tasks_completed+1 WHERE id=%s',
                (earned, earned, user_id))
        conn.commit()
        cur.close()
        conn.close()
        return jsonify({'success': True, 'message': 'Mobile added!'})
    except Exception as e:
        logger.error(f"admin_add_task error: {e}")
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
        valid_mobiles = []
        invalid_count = 0
        for num in raw_numbers:
            clean = (num.strip().replace('+91', '').replace('+', '')
                    .replace('-', '').replace(' ', ''))
            if clean.startswith('91') and len(clean) > 10:
                clean = clean[2:]
            if clean.isdigit() and len(clean) == 10:
                valid_mobiles.append(clean)
            elif clean:
                invalid_count += 1

        if not valid_mobiles:
            return jsonify({'success': False, 'message': 'No valid mobiles'})

        conn = get_db()
        cur = conn.cursor()
        cur.execute('SELECT id FROM users WHERE id=%s', (user_id,))
        if not cur.fetchone():
            cur.close()
            conn.close()
            return jsonify({'success': False, 'message': 'User not found'})

        added_count = duplicate_count = 0
        for clean in valid_mobiles:
            formatted = '+91' + clean
            cur.execute(
                'SELECT id FROM tasks WHERE mobile=%s OR mobile=%s', (clean, formatted))
            if cur.fetchone():
                duplicate_count += 1
                continue
            cur.execute(
                "INSERT INTO tasks (user_id, mobile, status, earned) VALUES (%s,%s,'completed',%s)",
                (user_id, formatted, earned))
            added_count += 1

        if give_reward and added_count > 0 and earned > 0:
            total_reward = earned * added_count
            cur.execute(
                'UPDATE users SET balance=balance+%s, total_earned=total_earned+%s, '
                'tasks_completed=tasks_completed+%s WHERE id=%s',
                (total_reward, total_reward, added_count, user_id))

        conn.commit()
        cur.close()
        conn.close()

        msg_parts = []
        if added_count:
            msg_parts.append(f'✅ Added {added_count}')
        if duplicate_count:
            msg_parts.append(f'⚠️ {duplicate_count} exist')
        if invalid_count:
            msg_parts.append(f'❌ {invalid_count} invalid')

        return jsonify({
            'success': True,
            'message': ' | '.join(msg_parts) or 'No changes',
            'added': added_count,
            'duplicates': duplicate_count,
            'invalid': invalid_count
        })
    except Exception as e:
        logger.error(f"admin_bulk_add_tasks error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})


@app.route('/admin/api/task/<int:tid>/delete', methods=['POST'])
@admin_required
def admin_delete_task(tid):
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute('SELECT user_id, earned FROM tasks WHERE id=%s', (tid,))
        task = cur.fetchone()
        if not task:
            cur.close()
            conn.close()
            return jsonify({'success': False, 'message': 'Task not found'})
        deduct = (request.json or {}).get('deduct', False)
        if deduct:
            cur.execute(
                'UPDATE users SET balance=GREATEST(0,balance-%s), '
                'total_earned=GREATEST(0,total_earned-%s), '
                'tasks_completed=GREATEST(0,tasks_completed-1) WHERE id=%s',
                (task['earned'], task['earned'], task['user_id']))
        cur.execute('DELETE FROM tasks WHERE id=%s', (tid,))
        conn.commit()
        cur.close()
        conn.close()
        return jsonify({'success': True, 'message': 'Task deleted!'})
    except Exception as e:
        logger.error(f"admin_delete_task error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})


# ================================================================
# ADMIN: BLOCK BANK CARDS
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

        conn = get_db()
        cur = conn.cursor()

        cur.execute(
            'UPDATE users SET bank_blocked=TRUE, bank_block_reason=%s WHERE id=%s',
            (reason, user_id))

        cur.execute('''
            SELECT bank_acc, ifsc_code FROM bank_accounts_locked
            WHERE user_id=%s LIMIT 1
        ''', (user_id,))
        bank = cur.fetchone()
        bank_acc = bank['bank_acc'] if bank else ''
        ifsc_code = bank['ifsc_code'] if bank else ''

        if bank_acc:
            cur.execute(
                'UPDATE bank_accounts_locked SET is_blocked=TRUE, block_reason=%s, blocked_at=NOW() '
                'WHERE user_id=%s', (reason, user_id))

        cur.execute('''
            INSERT INTO blocked_bank_cards (user_id, bank_acc, ifsc_code, reason, reason_category)
            VALUES (%s, %s, %s, %s, %s)
        ''', (user_id, bank_acc, ifsc_code, reason, reason_category))

        conn.commit()
        cur.close()
        conn.close()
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

        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            'UPDATE users SET bank_blocked=FALSE, bank_block_reason=NULL WHERE id=%s', (user_id,))
        cur.execute(
            'UPDATE bank_accounts_locked SET is_blocked=FALSE WHERE user_id=%s', (user_id,))
        cur.execute(
            'UPDATE blocked_bank_cards SET is_active=FALSE, unblocked_at=NOW() '
            'WHERE user_id=%s AND is_active=TRUE', (user_id,))
        conn.commit()
        cur.close()
        conn.close()
        return jsonify({'success': True, 'message': 'Bank unblocked!'})
    except Exception as e:
        logger.error(f"admin_unblock_bank error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})


# ================================================================
# ADMIN: DEPOSIT MANAGEMENT
# ================================================================
@app.route('/admin/api/deposit/<int:did>/approve', methods=['POST'])
@admin_required
def admin_approve_deposit(did):
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM deposits WHERE id=%s AND status=%s", (did, 'pending'))
        dep = cur.fetchone()
        if not dep:
            cur.close()
            conn.close()
            return jsonify({'success': False, 'message': 'Deposit not found or already processed'})

        cur.execute(
            'UPDATE users SET balance=balance+%s, total_deposited=total_deposited+%s WHERE id=%s',
            (dep['amount'], dep['amount'], dep['user_id']))
        cur.execute(
            "UPDATE deposits SET status=%s, approved_at=NOW() WHERE id=%s",
            ('approved', did))

        conn.commit()
        cur.close()
        conn.close()
        return jsonify({'success': True, 'message': f'₹{dep["amount"]:.0f} deposit approved!'})
    except Exception as e:
        logger.error(f"admin_approve_deposit error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})


@app.route('/admin/api/deposit/<int:did>/reject', methods=['POST'])
@admin_required
def admin_reject_deposit(did):
    try:
        note = (request.json or {}).get('note', 'Rejected by admin')
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            "UPDATE deposits SET status=%s, admin_note=%s WHERE id=%s",
            ('rejected', note, did))
        conn.commit()
        cur.close()
        conn.close()
        return jsonify({'success': True, 'message': 'Deposit rejected'})
    except Exception as e:
        logger.error(f"admin_reject_deposit error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})


@app.route('/admin/api/stats')
@admin_required
def admin_stats():
    try:
        conn = get_db()
        cur = conn.cursor()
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
        cur.close()
        conn.close()

        return jsonify({
            'total_users': users,
            'total_paid': paid,
            'pending_withdrawals': pw,
            'total_tasks': tasks,
            'total_referral_txns': ref_txns,
            'total_daily_claims': daily_claims,
            'total_daily_paid': daily_paid,
        })
    except Exception as e:
        logger.error(f"admin_stats error: {e}")
        return jsonify({'success': False})


# ================================================================
# DEPOSIT ROUTES — FIXED & COMPLETE
# ================================================================
@app.route('/deposit')
@login_required
def deposit_page():
    """Deposit page - fully fixed"""
    try:
        # Check if deposit is enabled
        if get_setting('deposit_enabled', 'false').lower() != 'true':
            return redirect(url_for('index'))

        conn = get_db()
        cur = conn.cursor()

        # Get full user data
        cur.execute('SELECT * FROM users WHERE id = %s', (session['user_id'],))
        user = cur.fetchone()

        if not user:
            cur.close()
            conn.close()
            session.clear()
            return redirect(url_for('login'))

        # Get user deposits
        cur.execute('''
            SELECT * FROM deposits
            WHERE user_id = %s
            ORDER BY created_at DESC
            LIMIT 20
        ''', (session['user_id'],))
        deposits = cur.fetchall()

        cur.close()
        conn.close()

        # Safe int conversion for min/max amounts
        min_amount = safe_int(get_setting('deposit_min_amount', '100'), 100)
        max_amount = safe_int(get_setting('deposit_max_amount', '50000'), 50000)

        return render_template('deposit.html',
            user=dict(user),
            deposits=[dict(d) for d in deposits],
            deposit_upi=get_setting('deposit_upi_id', 'yourname@paytm'),
            deposit_upi_name=get_setting('deposit_upi_name', 'Your Name'),
            min_amount=min_amount,
            max_amount=max_amount,
            support_telegram=get_setting('support_telegram', 'https://t.me/yourusername')
        )

    except Exception as e:
        logger.error(f"deposit_page error: {e}", exc_info=True)
        return render_template('errors/500.html'), 500


@app.route('/deposit/create', methods=['POST'])
@login_required
def deposit_create():
    """User submits deposit request — fixed"""
    try:
        # Check if deposit enabled
        if get_setting('deposit_enabled', 'false').lower() != 'true':
            return jsonify({'success': False, 'message': 'Deposits temporarily disabled'})

        data = request.json or {}

        # Safe amount extraction
        try:
            amount = float(data.get('amount', 0))
        except (ValueError, TypeError):
            return jsonify({'success': False, 'message': 'Invalid amount entered'})

        utr = str(data.get('utr', '')).strip()
        name = str(data.get('name', '')).strip()
        mobile = str(data.get('mobile', '')).strip()

        # Get limits safely
        min_amt = safe_int(get_setting('deposit_min_amount', '100'), 100)
        max_amt = safe_int(get_setting('deposit_max_amount', '50000'), 50000)

        # Validations
        if amount <= 0:
            return jsonify({'success': False, 'message': 'Please enter a valid amount'})
        if amount < min_amt:
            return jsonify({'success': False,
                          'message': f'Minimum deposit is ₹{min_amt}'})
        if amount > max_amt:
            return jsonify({'success': False,
                          'message': f'Maximum deposit is ₹{max_amt}'})
        if not utr or len(utr) < 6:
            return jsonify({'success': False,
                          'message': 'Please enter a valid UTR / Transaction ID'})

        conn = get_db()
        cur = conn.cursor()

        # Check for duplicate UTR
        cur.execute('SELECT id FROM deposits WHERE utr_number = %s', (utr,))
        if cur.fetchone():
            cur.close()
            conn.close()
            return jsonify({'success': False,
                          'message': 'This UTR has already been submitted before'})

        # Try insert with name and mobile columns (with fallback)
        try:
            cur.execute('''
                INSERT INTO deposits
                (user_id, amount, utr_number, depositor_name, depositor_mobile, status)
                VALUES (%s, %s, %s, %s, %s, %s)
            ''', (session['user_id'], amount, utr, name, mobile, 'pending'))
        except Exception as col_err:
            logger.warning(f"deposit insert with name/mobile failed, trying fallback: {col_err}")
            conn.rollback()
            # Fallback without name/mobile columns
            cur.execute('''
                INSERT INTO deposits
                (user_id, amount, utr_number, status)
                VALUES (%s, %s, %s, %s)
            ''', (session['user_id'], amount, utr, 'pending'))

        conn.commit()
        cur.close()
        conn.close()

        return jsonify({
            'success': True,
            'message': f'✅ Deposit of ₹{int(amount):,} submitted! '
                      f'Will be verified within 30 minutes.'
        })

    except Exception as e:
        logger.error(f"deposit_create error: {e}", exc_info=True)
        return jsonify({'success': False,
                       'message': 'Something went wrong. Please try again.'})


# ================================================================
# COLOR GAME ROUTES
# ================================================================
game_lock = threading.Lock()


def get_or_create_round(mode='fast'):
    conn = get_db()
    cur = conn.cursor()
    try:
        seconds = safe_int(
            get_setting(f'color_game_{mode}_seconds', '60' if mode == 'fast' else '180'), 60)
        now = datetime.datetime.utcnow()
        epoch = int(now.timestamp())
        round_num = epoch // seconds
        time_left = seconds - (epoch % seconds)

        cur.execute(
            'SELECT * FROM color_rounds WHERE round_number = %s AND mode = %s',
            (round_num, mode))
        round_data = cur.fetchone()

        if not round_data:
            ends_at = now + datetime.timedelta(seconds=time_left)
            cur.execute('''
                INSERT INTO color_rounds
                (round_number, mode, status, starts_at, ends_at)
                VALUES (%s, %s, 'open', %s, %s)
                RETURNING *
            ''', (round_num, mode, now, ends_at))
            round_data = cur.fetchone()
            conn.commit()

        return dict(round_data), time_left
    finally:
        cur.close()
        conn.close()


def calculate_winning_color(round_id):
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute('''
            SELECT color, SUM(amount) as total, SUM(potential_win) as payout
            FROM color_bets WHERE round_id = %s GROUP BY color
        ''', (round_id,))
        bets = cur.fetchall()

        payouts = {'red': 0, 'green': 0, 'violet': 0}
        for b in bets:
            payouts[b['color']] = safe_float(b['payout'])

        house_edge = safe_float(get_setting('color_game_house_edge', '30')) / 100

        cur.execute('SELECT round_number FROM color_rounds WHERE id = %s', (round_id,))
        round_info = cur.fetchone()
        lucky_interval = safe_int(get_setting('color_game_lucky_round', '5'), 5)
        is_lucky = (round_info['round_number'] % lucky_interval == 0)

        if is_lucky and random.random() < 0.6:
            colors_by_bet = sorted(payouts.items(), key=lambda x: x[1], reverse=True)
            if colors_by_bet[0][1] > 0:
                return colors_by_bet[0][0]

        total_bets = sum(payouts.values())
        if total_bets == 0:
            return random.choice(['red', 'green', 'violet'])

        colors_sorted = sorted(payouts.items(), key=lambda x: x[1])

        if random.random() < house_edge:
            return colors_sorted[0][0]
        elif random.random() < 0.7:
            return colors_sorted[1][0] if len(colors_sorted) > 1 else colors_sorted[0][0]
        else:
            return colors_sorted[2][0] if len(colors_sorted) > 2 else colors_sorted[0][0]
    finally:
        cur.close()
        conn.close()


def settle_round(round_id):
    with game_lock:
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute('SELECT * FROM color_rounds WHERE id = %s', (round_id,))
            round_data = cur.fetchone()
            if not round_data or round_data['status'] == 'settled':
                return None

            winning_color = calculate_winning_color(round_id)

            cur.execute('''
                UPDATE color_rounds
                SET status='settled', winning_color=%s, settled_at=NOW()
                WHERE id=%s
            ''', (winning_color, round_id))

            cur.execute('SELECT * FROM color_bets WHERE round_id = %s', (round_id,))
            bets = cur.fetchall()

            total_payout = 0
            for bet in bets:
                if bet['color'] == winning_color:
                    win_amount = safe_float(bet['potential_win'])
                    cur.execute(
                        'UPDATE color_bets SET status=%s, actual_win=%s WHERE id=%s',
                        ('won', win_amount, bet['id']))
                    cur.execute(
                        'UPDATE users SET balance=balance+%s, game_wins=game_wins+1, '
                        'game_total_won=game_total_won+%s WHERE id=%s',
                        (win_amount, win_amount, bet['user_id']))
                    total_payout += win_amount

                    cur.execute('SELECT username FROM users WHERE id=%s', (bet['user_id'],))
                    user = cur.fetchone()
                    if user:
                        cur.execute(
                            'INSERT INTO winner_ticker (username, amount, game_type) '
                            'VALUES (%s,%s,%s)',
                            (user['username'], win_amount, 'color'))
                else:
                    cur.execute(
                        'UPDATE color_bets SET status=%s WHERE id=%s',
                        ('lost', bet['id']))
                    cur.execute(
                        'UPDATE users SET game_losses=game_losses+1 WHERE id=%s',
                        (bet['user_id'],))

            cur.execute(
                'UPDATE color_rounds SET total_payout=%s WHERE id=%s',
                (total_payout, round_id))

            conn.commit()
            return winning_color
        except Exception as e:
            conn.rollback()
            logger.error(f"settle_round error: {e}")
            return None
        finally:
            cur.close()
            conn.close()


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

        return jsonify({
            'success': True,
            'round_number': round_num,
            'mode': mode,
            'time_left': time_left,
            'min_bet': safe_float(get_setting('color_game_min_bet', '10')),
            'max_bet': safe_float(get_setting('color_game_max_bet', '5000')),
        })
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

        conn = get_db()
        cur = conn.cursor()

        prev_round_num = round_data['round_number'] - 1
        cur.execute(
            'SELECT * FROM color_rounds WHERE round_number = %s AND mode = %s AND status = %s',
            (prev_round_num, mode, 'open'))
        prev_round = cur.fetchone()
        if prev_round:
            settle_round(prev_round['id'])

        cur.execute('''
            SELECT round_number, winning_color, settled_at
            FROM color_rounds
            WHERE mode = %s AND status = 'settled'
            ORDER BY round_number DESC LIMIT 10
        ''', (mode,))
        history = cur.fetchall()

        cur.execute('''
            SELECT color, SUM(amount) as total, SUM(potential_win) as potential
            FROM color_bets
            WHERE user_id = %s AND round_id = %s
            GROUP BY color
        ''', (session['user_id'], round_data['id']))
        user_bets = cur.fetchall()

        cur.execute('''
            SELECT cb.*, cr.winning_color FROM color_bets cb
            JOIN color_rounds cr ON cr.id = cb.round_id
            WHERE cb.user_id = %s AND cr.status = 'settled'
            ORDER BY cb.created_at DESC LIMIT 1
        ''', (session['user_id'],))
        last_bet = cur.fetchone()

        cur.close()
        conn.close()

        result = {
            'success': True,
            'round_id': round_data['id'],
            'round_number': round_data['round_number'],
            'mode': mode,
            'time_left': time_left,
            'min_bet': safe_float(get_setting('color_game_min_bet', '10')),
            'max_bet': safe_float(get_setting('color_game_max_bet', '5000')),
            'history': [{'round': h['round_number'], 'color': h['winning_color']} for h in history],
            'user_bets': [
                {'color': b['color'], 'amount': safe_float(b['total']),
                 'potential': safe_float(b['potential'])}
                for b in user_bets
            ],
            'is_lucky': (
                round_data['round_number'] %
                safe_int(get_setting('color_game_lucky_round', '5'), 5) == 0
            ),
        }

        if last_bet:
            result['last_bet'] = {
                'color': last_bet['color'],
                'winning': last_bet['winning_color'],
                'amount': safe_float(last_bet['amount']),
                'won': last_bet['status'] == 'won',
                'win_amount': safe_float(last_bet['actual_win'])
            }

        return jsonify(result)
    except Exception as e:
        logger.error(f"color_round error: {e}")
        return jsonify({'success': False, 'message': str(e)})


@app.route('/api/color/bet', methods=['POST'])
@login_required
def color_bet():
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

        if amount < min_bet:
            return jsonify({'success': False, 'message': f'Minimum bet ₹{min_bet:.0f}'})
        if amount > max_bet:
            return jsonify({'success': False, 'message': f'Maximum bet ₹{max_bet:.0f}'})

        round_data, time_left = get_or_create_round(mode)

        if time_left < 5:
            return jsonify({'success': False, 'message': 'Betting closed for this round'})

        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            'SELECT balance, last_daily_bonus FROM users WHERE id = %s', (session['user_id'],))
        user = cur.fetchone()

        if safe_float(user['balance']) < amount:
            cur.close()
            conn.close()
            return jsonify({'success': False, 'message': 'Insufficient balance. Please deposit.'})

        multiplier = 4.5 if color == 'violet' else 2.0
        potential_win = amount * multiplier

        is_bonus = False
        now = datetime.datetime.utcnow()
        if user['last_daily_bonus']:
            last = user['last_daily_bonus']
            if hasattr(last, 'tzinfo') and last.tzinfo:
                last = last.replace(tzinfo=None)
            if (now - last).total_seconds() > 86400:
                is_bonus = True
        else:
            is_bonus = True

        if is_bonus:
            potential_win = potential_win * 2
            cur.execute(
                'UPDATE users SET last_daily_bonus = %s WHERE id = %s',
                (now, session['user_id']))

        cur.execute(
            'UPDATE users SET balance = balance - %s, game_total_bet = game_total_bet + %s '
            'WHERE id = %s',
            (amount, amount, session['user_id']))

        cur.execute('''
            INSERT INTO color_bets
            (user_id, round_id, round_number, color, amount, multiplier, potential_win, is_bonus)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        ''', (session['user_id'], round_data['id'], round_data['round_number'],
              color, amount, multiplier, potential_win, is_bonus))

        cur.execute(
            f'UPDATE color_rounds SET total_bets = total_bets + %s, '
            f'bets_{color} = bets_{color} + %s WHERE id = %s',
            (amount, amount, round_data['id']))

        conn.commit()

        cur.execute('SELECT balance FROM users WHERE id = %s', (session['user_id'],))
        new_balance = cur.fetchone()['balance']

        cur.close()
        conn.close()

        return jsonify({
            'success': True,
            'message': f'Bet placed: ₹{amount:.0f} on {color.upper()}',
            'is_bonus': is_bonus,
            'potential_win': potential_win,
            'new_balance': new_balance,
            'multiplier': multiplier * (2 if is_bonus else 1)
        })
    except Exception as e:
        logger.error(f"color_bet error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})


@app.route('/api/color/ticker')
@login_required
def color_ticker():
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute('''
            SELECT username, amount, created_at
            FROM winner_ticker
            WHERE is_fake = FALSE
            AND created_at > NOW() - INTERVAL '30 minutes'
            ORDER BY created_at DESC LIMIT 10
        ''')
        real_winners = cur.fetchall()
        cur.close()
        conn.close()

        fake_names = ['Rahul', 'Priya', 'Amit', 'Sneha', 'Vikas',
                     'Neha', 'Rajesh', 'Pooja', 'Suresh', 'Anjali']
        fake_amounts = [120, 250, 480, 750, 1200, 1850, 2500, 3200, 4500, 5800]

        ticker = []
        for w in real_winners:
            ticker.append({'name': w['username'], 'amount': safe_float(w['amount']), 'real': True})

        if get_setting('ticker_fake_winners', 'true').lower() == 'true':
            for _ in range(5):
                ticker.append({
                    'name': random.choice(fake_names),
                    'amount': random.choice(fake_amounts),
                    'real': False
                })

        random.shuffle(ticker)
        return jsonify({'success': True, 'winners': ticker[:15]})
    except Exception as e:
        logger.error(f"color_ticker error: {e}")
        return jsonify({'success': False, 'winners': []})


@app.route('/color-game')
@login_required
def color_game_page():
    if get_setting('color_game_enabled', 'false').lower() != 'true':
        return redirect(url_for('index'))

    conn = get_db()
    cur = conn.cursor()
    cur.execute('SELECT balance FROM users WHERE id = %s', (session['user_id'],))
    user = cur.fetchone()
    cur.close()
    conn.close()

    return render_template('color_game.html',
        user=dict(user),
        min_bet=get_setting('color_game_min_bet', '10'),
        max_bet=get_setting('color_game_max_bet', '5000'),
        support_telegram=get_setting('support_telegram', 'https://t.me/yourusername')
    )


# ================================================================
# INVESTMENT PLANS
# ================================================================
@app.route('/api/invest/plans')
@login_required
def invest_plans():
    try:
        if get_setting('investment_enabled', 'false').lower() != 'true':
            return jsonify({'success': False, 'message': 'Investments disabled'})

        conn = get_db()
        cur = conn.cursor()
        cur.execute('SELECT * FROM investment_plans WHERE is_active=TRUE ORDER BY display_order')
        plans = cur.fetchall()
        cur.close()
        conn.close()
        return jsonify({'success': True, 'plans': [dict(p) for p in plans]})
    except Exception as e:
        logger.error(f"invest_plans error: {e}")
        return jsonify({'success': False})


@app.route('/api/invest/list')
@login_required
def invest_list_plans():
    try:
        if get_setting('investment_enabled', 'false').lower() != 'true':
            return jsonify({'success': False, 'message': 'Investments disabled'})

        conn = get_db()
        cur = conn.cursor()
        cur.execute('SELECT * FROM investment_plans WHERE is_active=TRUE ORDER BY display_order')
        plans = cur.fetchall()

        cur.execute('''
            SELECT i.*, ip.name, ip.icon, ip.color
            FROM investments i
            LEFT JOIN investment_plans ip ON ip.id = i.plan_id
            WHERE i.user_id = %s AND i.status = 'active'
            ORDER BY i.matures_at ASC
        ''', (session['user_id'],))
        active = cur.fetchall()

        cur.execute('''
            SELECT i.*, ip.name, ip.icon
            FROM investments i
            LEFT JOIN investment_plans ip ON ip.id = i.plan_id
            WHERE i.user_id = %s AND i.status != 'active'
            ORDER BY i.started_at DESC LIMIT 20
        ''', (session['user_id'],))
        completed = cur.fetchall()

        cur.execute(
            'SELECT balance, total_invested FROM users WHERE id = %s', (session['user_id'],))
        user = cur.fetchone()

        cur.close()
        conn.close()

        return jsonify({
            'success': True,
            'plans': [dict(p) for p in plans],
            'active': [dict(a) for a in active],
            'completed': [dict(c) for c in completed],
            'balance': safe_float(user['balance']),
            'total_invested': safe_float(user['total_invested']),
        })
    except Exception as e:
        logger.error(f"invest_list_plans error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})


@app.route('/api/invest/create', methods=['POST'])
@login_required
def invest_create():
    try:
        if get_setting('investment_enabled', 'false').lower() != 'true':
            return jsonify({'success': False, 'message': 'Investments disabled'})

        data = request.json or {}
        plan_id = safe_int(data.get('plan_id', 0))
        amount = safe_float(data.get('amount', 0))

        if not plan_id or amount <= 0:
            return jsonify({'success': False, 'message': 'Invalid data'})

        conn = get_db()
        cur = conn.cursor()

        cur.execute(
            'SELECT * FROM investment_plans WHERE id = %s AND is_active = TRUE', (plan_id,))
        plan = cur.fetchone()
        if not plan:
            cur.close()
            conn.close()
            return jsonify({'success': False, 'message': 'Plan not found'})

        if amount < safe_float(plan['min_amount']):
            cur.close()
            conn.close()
            return jsonify({'success': False,
                          'message': f'Minimum ₹{plan["min_amount"]:.0f} required'})
        if amount > safe_float(plan['max_amount']):
            cur.close()
            conn.close()
            return jsonify({'success': False,
                          'message': f'Maximum ₹{plan["max_amount"]:.0f} allowed'})

        cur.execute('SELECT balance FROM users WHERE id = %s', (session['user_id'],))
        user = cur.fetchone()
        if safe_float(user['balance']) < amount:
            cur.close()
            conn.close()
            return jsonify({'success': False,
                          'message': 'Insufficient balance. Please deposit money first.'})

        return_amount = round(
            (amount * safe_float(plan['return_amount'])) / safe_float(plan['min_amount']), 2)

        now = datetime.datetime.utcnow()
        matures_at = now + datetime.timedelta(hours=safe_int(plan['duration_hours'], 24))

        cur.execute(
            'UPDATE users SET balance = balance - %s, total_invested = total_invested + %s '
            'WHERE id = %s',
            (amount, amount, session['user_id']))

        cur.execute('''
            INSERT INTO investments
            (user_id, plan_id, plan_code, invested_amount, return_amount, duration_hours, matures_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        ''', (session['user_id'], plan_id, plan['plan_code'], amount, return_amount,
              plan['duration_hours'], matures_at))

        inv_id = cur.fetchone()['id']
        conn.commit()
        cur.close()
        conn.close()

        return jsonify({
            'success': True,
            'message': f'₹{amount:.0f} invested in {plan["name"]}! '
                      f'Matures on {matures_at.strftime("%d %b %Y %H:%M")} IST',
            'investment_id': inv_id,
            'return_amount': return_amount,
            'matures_at': matures_at.isoformat()
        })
    except Exception as e:
        logger.error(f"invest_create error: {e}")
        return jsonify({'success': False, 'message': 'Failed to invest'})


@app.route('/api/invest/claim/<int:inv_id>', methods=['POST'])
@login_required
def invest_claim(inv_id):
    try:
        conn = get_db()
        cur = conn.cursor()

        cur.execute(
            'SELECT * FROM investments WHERE id = %s AND user_id = %s',
            (inv_id, session['user_id']))
        inv = cur.fetchone()

        if not inv:
            cur.close()
            conn.close()
            return jsonify({'success': False, 'message': 'Investment not found'})

        if inv['status'] != 'active':
            cur.close()
            conn.close()
            return jsonify({'success': False, 'message': 'Already claimed'})

        now = datetime.datetime.utcnow()
        matures_at = inv['matures_at']
        if hasattr(matures_at, 'tzinfo') and matures_at.tzinfo:
            matures_at = matures_at.replace(tzinfo=None)

        if now < matures_at:
            time_left = (matures_at - now).total_seconds()
            hours = int(time_left // 3600)
            minutes = int((time_left % 3600) // 60)
            cur.close()
            conn.close()
            return jsonify({'success': False,
                          'message': f'Not matured yet. Time left: {hours}h {minutes}m'})

        return_amount = safe_float(inv['return_amount'])

        cur.execute(
            'UPDATE users SET balance = balance + %s, total_earned = total_earned + %s '
            'WHERE id = %s',
            (return_amount, return_amount, session['user_id']))

        cur.execute(
            "UPDATE investments SET status = 'claimed', claimed_at = NOW() WHERE id = %s",
            (inv_id,))

        conn.commit()

        cur.execute('SELECT balance FROM users WHERE id = %s', (session['user_id'],))
        new_balance = cur.fetchone()['balance']

        cur.close()
        conn.close()

        return jsonify({
            'success': True,
            'message': f'₹{return_amount:.0f} credited to your wallet!',
            'amount': return_amount,
            'new_balance': new_balance
        })
    except Exception as e:
        logger.error(f"invest_claim error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})


@app.route('/invest')
@login_required
def invest_page():
    if get_setting('investment_enabled', 'false').lower() != 'true':
        return redirect(url_for('index'))

    conn = get_db()
    cur = conn.cursor()
    cur.execute('SELECT balance FROM users WHERE id = %s', (session['user_id'],))
    user = cur.fetchone()
    cur.close()
    conn.close()

    return render_template('invest.html',
        user=dict(user),
        support_telegram=get_setting('support_telegram', 'https://t.me/yourusername')
    )


# ================================================================
# START
# ================================================================
try:
    init_db()
    logger.info("✅ Database initialized successfully")
except Exception as e:
    logger.error(f"❌ DB init error: {e}")

if __name__ == '__main__':
    app.run(debug=False, port=5000)
