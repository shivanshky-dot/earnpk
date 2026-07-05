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

app.jinja_env.globals.update(enumerate=enumerate)

from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

@app.before_request
def force_https():
    if request.headers.get('X-Forwarded-Proto') == 'http':
        url = request.url.replace('http://', 'https://', 1)
        return redirect(url, code=301)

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

# ================================================================
# API HELPER - Fresh session per call
# ================================================================
def api_call_with_retry(url, params, max_retries=3, delay=2, token=None):
    """Create FRESH session for every request"""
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
            
            r = session_req.post(url, params=params, timeout=30)
            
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
    """
    Login and call authenticated endpoint in SAME session.
    This is critical for calls that need token authentication.
    """
    last_error = None
    
    for attempt in range(max_retries):
        try:
            # Create ONE session that will be used for both login and target call
            persistent_session = requests.Session()
            persistent_session.headers.update({
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
                "Referer": "https://www.mantripk.com/",
                "Origin": "https://www.mantripk.com",
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "*/*"
            })
            
            # STEP 1: Login
            logger.info(f"🔵 Auth Login: {login_url.split('/')[-1]}")
            login_r = persistent_session.post(login_url, params=login_params, timeout=30)
            login_result = login_r.json()
            logger.info(f"🟢 Login Status: {login_r.status_code}")
            
            token = ''
            if login_result.get('res') == 1:
                token = login_result.get('obj', {}).get('token', '')
            
            if not token:
                logger.error(f"❌ No token from login: {login_r.text[:200]}")
                if attempt < max_retries - 1:
                    time.sleep(delay)
                    continue
                return {"res": 0, "resMsg": "Login failed - no token received"}
            
            # STEP 2: Add token to SAME session
            persistent_session.headers.update({
                'web-token': token,
                'app-token': token
            })
            persistent_session.cookies.set('token', token, domain='mantripk.com')
            
            # STEP 3: Call target endpoint with authenticated session
            logger.info(f"🔵 Auth Call: {target_url.split('/')[-1]}")
            r = persistent_session.post(target_url, params=target_params, timeout=30)
            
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
# DEBUG ROUTE
# ================================================================
@app.route('/whichdb')
def whichdb():
    db_url = os.getenv('DATABASE_URL', 'NOT SET')
    host = db_url.split('@')[1].split('/')[0] if '@' in db_url else 'unknown'
    is_pooled = '-pooler' in db_url
    is_neon = 'neon.tech' in db_url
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
        <html><head><title>Database Check</title>
        <meta http-equiv="Cache-Control" content="no-cache, no-store, must-revalidate">
        <style>
        body {{ font-family: Arial; padding: 30px; background: #0a0a0a; color: #fff; }}
        .box {{ background: #1a1a1a; padding: 20px; border-radius: 10px; margin: 15px 0; border: 2px solid #333; }}
        .ok {{ color: #10b981; font-weight: bold; font-size: 18px; }}
        .bad {{ color: #ef4444; font-weight: bold; font-size: 18px; }}
        h2 {{ color: #fbbf24; margin-top: 0; }}
        table {{ border-collapse: collapse; width: 100%; }}
        th, td {{ padding: 10px; border: 1px solid #333; text-align: left; }}
        th {{ background: #2a2a2a; }}
        </style></head><body>
        <h1>🔍 Database Connection Status</h1>
        <div class="box">
            <h2>Connection Info</h2>
            <p><b>Host:</b> {host}</p>
            <p><b>Using Neon:</b> <span class="{'ok' if is_neon else 'bad'}">{'YES ✅' if is_neon else 'NO ❌'}</span></p>
            <p><b>Using Railway:</b> <span class="{'bad' if is_railway else 'ok'}">{'YES ❌' if is_railway else 'NO ✅'}</span></p>
            <p><b>Pooled Connection:</b> <span class="{'ok' if is_pooled else 'bad'}">{'YES ✅' if is_pooled else 'NO'}</span></p>
        </div>
        <div class="box">
            <h2>Live Data</h2>
            <p><b>Total Users:</b> <span style="font-size:24px;color:#fbbf24">{total}</span></p>
            <p><b>Server Time:</b> {datetime.datetime.now()}</p>
        </div>
        <div class="box">
            <h2>Latest 5 Users</h2>
            <table>
            <tr><th>ID</th><th>Username</th><th>Email</th><th>Created</th></tr>
        """
        for u in latest:
            html += f"<tr><td>{u['id']}</td><td>{u['username']}</td><td>{u['email']}</td><td>{u['created_at']}</td></tr>"
        html += """
            </table>
        </div>
        </body></html>
        """
        return html
    except Exception as e:
        return f"<h1 style='color:red'>Error</h1><p>Host: {host}</p><p>Error: {str(e)}</p>", 500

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
            SELECT * FROM investments WHERE user_id = %s ORDER BY started_at DESC LIMIT 20
        ''', (session['user_id'],))
        investments = cur.fetchall()
        cur.execute('''
            SELECT * FROM deposits WHERE user_id = %s ORDER BY created_at DESC LIMIT 10
        ''', (session['user_id'],))
        deposits = cur.fetchall()
        cur.close(); conn.close()
        daily_info = get_daily_claim_info(session['user_id'])
        
        valid_refs = count_valid_referrals(session['user_id'])
        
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
            'valid_referral_min_tasks': get_setting('valid_referral_min_tasks', '2'),
            'valid_referrals_count': valid_refs,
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
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT id FROM tasks WHERE mobile = %s OR mobile = %s', (clean, mobile))
        found = cur.fetchone()
        cur.close(); conn.close()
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
        password = d.get('password', get_setting('task_account_password', 'quantum'))
        code = d.get('code', '')
        referral = d.get('referral', get_setting('referral_code', ''))
        ph = md5(password)
        params = {"mobile": mobile, "password": ph, "code": code, "recommendation": referral}
        result = api_call_with_retry(f"{BASE_URL}/user/regist", params, max_retries=3, delay=2)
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
        result = api_call_with_retry(f"{BASE_URL}/user/fogetPSW",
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
        result = api_call_with_retry(f"{BASE_URL}/user/login",
                                     {"mobile": mobile, "password": ph},
                                     max_retries=3, delay=2)
        return jsonify(result)
    except Exception as e:
        return jsonify({"res": 0, "resMsg": "Login failed"})

# ================================================================
# ✅ FIXED: addBankCard - Uses persistent session with token
# ================================================================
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
        
        # Use authenticated call helper (login + call in SAME session)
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

# ================================================================
# ✅ FIXED: changeWithdrawPsw - Uses persistent session with token
# ================================================================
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
        
        # Use authenticated call helper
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
        reward = safe_float(get_setting('task_reward', '20'))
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
                    logger.info(f"User {session['user_id']} just became a VALID referral")
        except Exception:
            updated_user = None
        
        return jsonify({
            'success': True, 'earned': reward, 'daily_info': daily_info,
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
        if user['bank_blocked']:
            cur.close(); conn.close()
            return jsonify({'success': False,
                          'message': f'Bank blocked: {user["bank_block_reason"] or "Contact support"}'})
        if user['balance'] < min_wd or amount > user['balance']:
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'Insufficient balance'})
        is_blocked, block_reason = is_bank_blocked(bank_acc, ifsc)
        if is_blocked:
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': f'This bank account is blocked: {block_reason}'})
        if is_bank_account_used(bank_acc, ifsc, exclude_user_id=session['user_id']):
            cur.close(); conn.close()
            return jsonify({'success': False,
                          'message': '❌ This bank account is already linked to another user!'})
        
        can_withdraw, required, current, message = check_withdrawal_eligibility_smart(
            session['user_id'], amount)
        
        if not can_withdraw:
            cur.close(); conn.close()
            return jsonify({'success': False, 'referral_required': True,
                          'required_referrals': required, 'current_referrals': current,
                          'needed_more': required - current, 'message': message})
        
        lock_bank_account(session['user_id'], bank_acc, ifsc, holder_name, bank_name)
        cur.execute(
            'INSERT INTO withdrawals '
            '(user_id, amount, method, bank_name, bank_acc, ifsc_code, holder_name, mobile, status) '
            'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)',
            (session['user_id'], amount, 'bank', bank_name, bank_acc,
             ifsc, holder_name, mobile, 'pending'))
        cur.execute(
            'UPDATE users SET balance = balance - %s, total_withdrawn = total_withdrawn + %s WHERE id = %s',
            (amount, amount, session['user_id']))
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True,
                       'message': f'₹{amount:.0f} withdrawal submitted! Processed in 24-48 hours.'})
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
        conn = get_db(); cur = conn.cursor()
        cur.execute('''
            SELECT u.*, uc.mobile AS cred_mobile, uc.gmail AS cred_gmail,
                   uc.bank_name AS cred_bank, uc.bank_acc AS cred_acc,
                   uc.ifsc_code AS cred_ifsc, uc.upi_id AS cred_upi,
                   uc.actual_name AS cred_name, uc.notes AS cred_notes
            FROM users u LEFT JOIN user_credentials uc ON uc.user_id = u.id
            ORDER BY u.created_at DESC
        ''')
        users = cur.fetchall()
        cur.execute('''
            SELECT w.*, u.username, u.email FROM withdrawals w
            JOIN users u ON u.id = w.user_id ORDER BY w.created_at DESC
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
            cur.execute('SELECT COUNT(*) AS c FROM investments')
            total_investments = cur.fetchone()['c']
            cur.execute("SELECT COALESCE(SUM(invested_amount),0) AS s FROM investments")
            total_invested_amount = safe_float(cur.fetchone()['s'])
            cur.execute("SELECT COUNT(*) AS c FROM investments WHERE status='active'")
            active_investments = cur.fetchone()['c']
        except Exception:
            total_investments = 0
            total_invested_amount = 0
            active_investments = 0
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
            total_investments=total_investments,
            total_invested_amount=total_invested_amount,
            active_investments=active_investments,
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
        cur.execute('DELETE FROM investments WHERE user_id=%s', (uid,))
        try:
            cur.execute('DELETE FROM color_bets WHERE user_id=%s', (uid,))
            cur.execute('DELETE FROM free_predictions WHERE user_id=%s', (uid,))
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

@app.route('/admin/api/users_list')
@admin_required
def admin_users_list():
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT id, username, email FROM users ORDER BY username')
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
# ADMIN: INVESTMENT PLANS MANAGEMENT
# ================================================================
@app.route('/admin/invest-plans')
@admin_required
def admin_invest_plans_page():
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT * FROM investment_plans ORDER BY display_order ASC, id ASC')
        plans = cur.fetchall()
        cur.close(); conn.close()
        return render_template('admin/invest_plans.html', plans=[dict(p) for p in plans])
    except Exception as e:
        logger.error(f"admin_invest_plans_page error: {e}", exc_info=True)
        return render_template('errors/500.html'), 500

@app.route('/admin/api/invest_plan/create', methods=['POST'])
@admin_required
def admin_create_plan():
    try:
        data = request.json or {}
        name = str(data.get('name', '')).strip()
        plan_code = str(data.get('plan_code', '')).strip().upper()
        min_amount = safe_float(data.get('min_amount', 0))
        max_amount = safe_float(data.get('max_amount', 0))
        return_amount = safe_float(data.get('return_amount', 0))
        duration_hours = safe_int(data.get('duration_hours', 24))
        icon = str(data.get('icon', '💰')).strip()
        color = str(data.get('color', '#10b981')).strip()
        display_order = safe_int(data.get('display_order', 0))
        is_active = data.get('is_active', True)
        if not name or not plan_code:
            return jsonify({'success': False, 'message': 'Name and plan code required'})
        if min_amount <= 0 or max_amount <= 0 or return_amount <= 0:
            return jsonify({'success': False, 'message': 'Amounts must be positive'})
        if max_amount < min_amount:
            return jsonify({'success': False, 'message': 'Max must be >= Min'})
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT id FROM investment_plans WHERE plan_code=%s', (plan_code,))
        if cur.fetchone():
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'Plan code already exists'})
        cur.execute('''
            INSERT INTO investment_plans 
            (name, plan_code, min_amount, max_amount, return_amount, duration_hours, 
             icon, color, display_order, is_active)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ''', (name, plan_code, min_amount, max_amount, return_amount, duration_hours,
              icon, color, display_order, is_active))
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True, 'message': 'Plan created!'})
    except Exception as e:
        logger.error(f"admin_create_plan error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})

@app.route('/admin/api/invest_plan/<int:pid>/update', methods=['POST'])
@admin_required
def admin_update_plan(pid):
    try:
        data = request.json or {}
        conn = get_db(); cur = conn.cursor()
        updates = []; params = []
        if 'name' in data:
            updates.append('name=%s'); params.append(str(data['name']).strip())
        if 'min_amount' in data:
            updates.append('min_amount=%s'); params.append(safe_float(data['min_amount']))
        if 'max_amount' in data:
            updates.append('max_amount=%s'); params.append(safe_float(data['max_amount']))
        if 'return_amount' in data:
            updates.append('return_amount=%s'); params.append(safe_float(data['return_amount']))
        if 'duration_hours' in data:
            updates.append('duration_hours=%s'); params.append(safe_int(data['duration_hours']))
        if 'icon' in data:
            updates.append('icon=%s'); params.append(str(data['icon']).strip())
        if 'color' in data:
            updates.append('color=%s'); params.append(str(data['color']).strip())
        if 'display_order' in data:
            updates.append('display_order=%s'); params.append(safe_int(data['display_order']))
        if 'is_active' in data:
            updates.append('is_active=%s'); params.append(bool(data['is_active']))
        if not updates:
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'No data to update'})
        params.append(pid)
        cur.execute(f'UPDATE investment_plans SET {", ".join(updates)} WHERE id=%s', params)
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True, 'message': 'Plan updated!'})
    except Exception as e:
        logger.error(f"admin_update_plan error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})

@app.route('/admin/api/invest_plan/<int:pid>/delete', methods=['POST'])
@admin_required
def admin_delete_plan(pid):
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT COUNT(*) AS c FROM investments WHERE plan_id=%s AND status=%s',
                   (pid, 'active'))
        active_count = cur.fetchone()['c']
        if active_count > 0:
            cur.close(); conn.close()
            return jsonify({'success': False,
                          'message': f'Cannot delete: {active_count} active investments using this plan. Disable it instead.'})
        cur.execute('DELETE FROM investment_plans WHERE id=%s', (pid,))
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True, 'message': 'Plan deleted!'})
    except Exception as e:
        logger.error(f"admin_delete_plan error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})

@app.route('/admin/api/invest_plan/<int:pid>/toggle', methods=['POST'])
@admin_required
def admin_toggle_plan(pid):
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('UPDATE investment_plans SET is_active = NOT is_active WHERE id=%s RETURNING is_active', (pid,))
        result = cur.fetchone()
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True, 'is_active': result['is_active'],
                       'message': 'Plan ' + ('enabled' if result['is_active'] else 'disabled')})
    except Exception as e:
        logger.error(f"admin_toggle_plan error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})

# ================================================================
# ADMIN: INVESTMENTS TRACKING PAGE
# ================================================================
@app.route('/admin/investments')
@admin_required
def admin_investments_page():
    try:
        page = request.args.get('page', 1, type=int)
        per_page = 50
        offset = (page - 1) * per_page
        filter_status = request.args.get('status', 'all')
        filter_plan = request.args.get('plan', 'all')
        filter_user = request.args.get('user', '')

        conn = get_db(); cur = conn.cursor()

        where_clauses = []
        params = []

        if filter_status != 'all':
            where_clauses.append('i.status = %s')
            params.append(filter_status)
        if filter_plan != 'all':
            where_clauses.append('i.plan_id = %s')
            params.append(safe_int(filter_plan))
        if filter_user:
            where_clauses.append('u.username ILIKE %s')
            params.append(f'%{filter_user}%')

        where_sql = 'WHERE ' + ' AND '.join(where_clauses) if where_clauses else ''

        cur.execute(f'''
            SELECT COUNT(*) AS c FROM investments i
            JOIN users u ON u.id = i.user_id
            LEFT JOIN investment_plans ip ON ip.id = i.plan_id
            {where_sql}
        ''', params)
        total_count = cur.fetchone()['c']
        total_pages = max(1, (total_count + per_page - 1) // per_page)

        cur.execute(f'''
            SELECT i.*, u.username, u.email,
                   ip.name AS plan_name, ip.icon AS plan_icon, ip.color AS plan_color
            FROM investments i
            JOIN users u ON u.id = i.user_id
            LEFT JOIN investment_plans ip ON ip.id = i.plan_id
            {where_sql}
            ORDER BY i.started_at DESC
            LIMIT %s OFFSET %s
        ''', params + [per_page, offset])
        investments = cur.fetchall()

        cur.execute('''
            SELECT 
                COUNT(*) AS total_investments,
                COALESCE(SUM(invested_amount),0) AS total_invested,
                COALESCE(SUM(return_amount),0) AS total_returns_promised,
                COALESCE(SUM(CASE WHEN status='claimed' THEN return_amount ELSE 0 END),0) AS total_paid_out,
                COALESCE(SUM(CASE WHEN status='active' THEN return_amount ELSE 0 END),0) AS pending_payout,
                COUNT(CASE WHEN status='active' THEN 1 END) AS active_count,
                COUNT(CASE WHEN status='claimed' THEN 1 END) AS claimed_count,
                COUNT(DISTINCT user_id) AS unique_investors
            FROM investments
        ''')
        stats = cur.fetchone()

        cur.execute('''
            SELECT 
                ip.id, ip.name, ip.icon, ip.color,
                COUNT(i.id) AS total_investments,
                COUNT(DISTINCT i.user_id) AS unique_users,
                COALESCE(SUM(i.invested_amount),0) AS total_invested,
                COALESCE(SUM(i.return_amount),0) AS total_returns,
                COUNT(CASE WHEN i.status='active' THEN 1 END) AS active_count,
                COUNT(CASE WHEN i.status='claimed' THEN 1 END) AS claimed_count
            FROM investment_plans ip
            LEFT JOIN investments i ON i.plan_id = ip.id
            GROUP BY ip.id, ip.name, ip.icon, ip.color
            ORDER BY total_invested DESC NULLS LAST
        ''')
        plan_stats = cur.fetchall()

        cur.execute('''
            SELECT u.id, u.username, u.email,
                   COUNT(i.id) AS total_investments,
                   COALESCE(SUM(i.invested_amount),0) AS total_invested,
                   COALESCE(SUM(CASE WHEN i.status='claimed' THEN i.return_amount ELSE 0 END),0) AS total_earned
            FROM users u
            JOIN investments i ON i.user_id = u.id
            GROUP BY u.id, u.username, u.email
            ORDER BY total_invested DESC LIMIT 10
        ''')
        top_investors = cur.fetchall()

        cur.execute('SELECT id, name, icon FROM investment_plans ORDER BY display_order')
        all_plans = cur.fetchall()

        cur.execute('''
            SELECT i.*, u.username, ip.name AS plan_name, ip.icon AS plan_icon
            FROM investments i
            JOIN users u ON u.id = i.user_id
            LEFT JOIN investment_plans ip ON ip.id = i.plan_id
            WHERE i.started_at > NOW() - INTERVAL '24 hours'
            ORDER BY i.started_at DESC LIMIT 20
        ''')
        recent_activity = cur.fetchall()

        cur.execute('''
            SELECT COUNT(*) AS c FROM (
                SELECT user_id, plan_id, invested_amount, DATE_TRUNC('minute', started_at)
                FROM investments
                GROUP BY user_id, plan_id, invested_amount, DATE_TRUNC('minute', started_at)
                HAVING COUNT(*) > 1
            ) AS dups
        ''')
        duplicate_groups = cur.fetchone()['c']

        cur.close(); conn.close()

        return render_template('admin/investments.html',
            investments=[dict(i) for i in investments],
            stats=dict(stats),
            plan_stats=[dict(p) for p in plan_stats],
            top_investors=[dict(t) for t in top_investors],
            all_plans=[dict(p) for p in all_plans],
            recent_activity=[dict(r) for r in recent_activity],
            total_count=total_count,
            total_pages=total_pages,
            current_page=page,
            filter_status=filter_status,
            filter_plan=filter_plan,
            filter_user=filter_user,
            duplicate_groups=duplicate_groups,
        )
    except Exception as e:
        logger.error(f"admin_investments_page error: {e}", exc_info=True)
        return render_template('errors/500.html'), 500


@app.route('/admin/api/investment/<int:inv_id>/cancel', methods=['POST'])
@admin_required
def admin_cancel_investment(inv_id):
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute("SELECT * FROM investments WHERE id=%s AND status='active'", (inv_id,))
        inv = cur.fetchone()
        if not inv:
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'Investment not found or already completed'})
        
        cur.execute(
            'UPDATE users SET balance=balance+%s, total_invested=GREATEST(0, total_invested-%s) WHERE id=%s',
            (inv['invested_amount'], inv['invested_amount'], inv['user_id']))
        cur.execute("UPDATE investments SET status='cancelled', claimed_at=NOW() WHERE id=%s", (inv_id,))
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True, 
                       'message': f'Investment cancelled. ₹{inv["invested_amount"]:.0f} refunded to user.'})
    except Exception as e:
        logger.error(f"admin_cancel_investment error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})


@app.route('/admin/api/investment/<int:inv_id>/mature', methods=['POST'])
@admin_required
def admin_force_mature(inv_id):
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute("SELECT * FROM investments WHERE id=%s AND status='active'", (inv_id,))
        inv = cur.fetchone()
        if not inv:
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'Investment not found'})
        
        return_amount = safe_float(inv['return_amount'])
        cur.execute(
            'UPDATE users SET balance=balance+%s, total_earned=total_earned+%s WHERE id=%s',
            (return_amount, return_amount, inv['user_id']))
        cur.execute("UPDATE investments SET status='claimed', claimed_at=NOW(), matures_at=NOW() WHERE id=%s",
                   (inv_id,))
        conn.commit(); cur.close(); conn.close()
        return jsonify({'success': True,
                       'message': f'Investment matured. ₹{return_amount:.0f} credited to user.'})
    except Exception as e:
        logger.error(f"admin_force_mature error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})


@app.route('/admin/api/investments/live')
@admin_required
def admin_live_investments():
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('''
            SELECT i.*, u.username, ip.name AS plan_name, ip.icon AS plan_icon
            FROM investments i
            JOIN users u ON u.id = i.user_id
            LEFT JOIN investment_plans ip ON ip.id = i.plan_id
            WHERE i.started_at > NOW() - INTERVAL '1 hour'
            ORDER BY i.started_at DESC LIMIT 30
        ''')
        recent = cur.fetchall()
        
        cur.execute('''
            SELECT 
                COUNT(*) AS today_count,
                COALESCE(SUM(invested_amount),0) AS today_amount
            FROM investments 
            WHERE DATE(started_at) = CURRENT_DATE
        ''')
        today = cur.fetchone()
        
        cur.close(); conn.close()
        return jsonify({
            'success': True,
            'recent': [{
                'id': r['id'],
                'username': r['username'],
                'plan_name': r['plan_name'] or 'Unknown',
                'plan_icon': r['plan_icon'] or '💰',
                'invested': safe_float(r['invested_amount']),
                'return': safe_float(r['return_amount']),
                'status': r['status'],
                'started_at': r['started_at'].strftime('%H:%M:%S') if r['started_at'] else '',
            } for r in recent],
            'today_count': today['today_count'],
            'today_amount': safe_float(today['today_amount']),
        })
    except Exception as e:
        logger.error(f"admin_live_investments error: {e}")
        return jsonify({'success': False, 'recent': []})


# ================================================================
# ADMIN: EMERGENCY DUPLICATE CLEANUP
# ================================================================
@app.route('/admin/api/emergency_cleanup', methods=['POST'])
@admin_required
def admin_emergency_cleanup():
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('''
            WITH ranked AS (
                SELECT 
                    id, user_id, plan_id, invested_amount, started_at, status, return_amount,
                    ROW_NUMBER() OVER (
                        PARTITION BY user_id, plan_id, invested_amount,
                                    DATE_TRUNC('minute', started_at)
                        ORDER BY started_at ASC, id ASC
                    ) AS rn
                FROM investments
            )
            SELECT id, user_id, invested_amount, status, return_amount
            FROM ranked WHERE rn > 1
        ''')
        duplicates = cur.fetchall()
        if not duplicates:
            cur.close(); conn.close()
            return jsonify({'success': True, 'message': '✅ No duplicates found! All clean.'})
        total_refunded = 0
        total_deleted = 0
        already_claimed_loss = 0
        for dup in duplicates:
            inv_id = dup['id']
            user_id = dup['user_id']
            invested = safe_float(dup['invested_amount'])
            return_amt = safe_float(dup['return_amount'])
            status = dup['status']
            if status == 'active':
                cur.execute(
                    'UPDATE users SET balance=balance+%s, total_invested=GREATEST(0,total_invested-%s) WHERE id=%s',
                    (invested, invested, user_id))
                total_refunded += invested
            elif status == 'claimed':
                cur.execute(
                    'UPDATE users SET balance=GREATEST(0, balance-%s), total_earned=GREATEST(0, total_earned-%s) WHERE id=%s',
                    (return_amt, return_amt, user_id))
                already_claimed_loss += return_amt
            cur.execute('DELETE FROM investments WHERE id=%s', (inv_id,))
            total_deleted += 1
        conn.commit(); cur.close(); conn.close()
        msg = f'🧹 Deleted {total_deleted} duplicates. '
        msg += f'Refunded ₹{total_refunded:.0f} (active). '
        if already_claimed_loss > 0:
            msg += f'Recovered ₹{already_claimed_loss:.0f} from already-claimed users.'
        return jsonify({'success': True, 'message': msg})
    except Exception as e:
        logger.error(f"emergency_cleanup error: {e}", exc_info=True)
        return jsonify({'success': False, 'message': 'Failed: ' + str(e)})


@app.route('/admin/api/investments/bulk_delete', methods=['POST'])
@admin_required
def admin_bulk_delete_investments():
    try:
        data = request.json or {}
        ids = data.get('ids', [])
        refund = data.get('refund', True)
        if not ids:
            return jsonify({'success': False, 'message': 'No investments selected'})
        conn = get_db(); cur = conn.cursor()
        deleted = 0
        refunded = 0
        for inv_id in ids:
            inv_id = safe_int(inv_id)
            cur.execute('SELECT * FROM investments WHERE id=%s', (inv_id,))
            inv = cur.fetchone()
            if not inv:
                continue
            if refund and inv['status'] == 'active':
                cur.execute(
                    'UPDATE users SET balance=balance+%s, total_invested=GREATEST(0, total_invested-%s) WHERE id=%s',
                    (inv['invested_amount'], inv['invested_amount'], inv['user_id']))
                refunded += 1
            cur.execute('DELETE FROM investments WHERE id=%s', (inv_id,))
            deleted += 1
        conn.commit(); cur.close(); conn.close()
        msg = f'Deleted {deleted} investments'
        if refunded > 0:
            msg += f' ({refunded} refunded to users)'
        return jsonify({'success': True, 'message': msg})
    except Exception as e:
        logger.error(f"admin_bulk_delete_investments error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})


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
                VALUES (%s, %s, %s, %s, %s, %s)
            ''', (session['user_id'], amount, utr, name, mobile, 'pending'))
        except Exception as col_err:
            logger.warning(f"deposit insert fallback: {col_err}")
            conn.rollback()
            cur.execute('INSERT INTO deposits (user_id, amount, utr_number, status) VALUES (%s,%s,%s,%s)',
                       (session['user_id'], amount, utr, 'pending'))
        conn.commit(); cur.close(); conn.close()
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
        if safe_float(user['balance']) < amount:
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'Insufficient balance. Please deposit.'})
        fee_percent = safe_float(get_setting('color_game_fee_percent', '5'))
        fee_amount = round((amount * fee_percent) / 100, 2)
        net_bet = amount - fee_amount
        multiplier = 4.5 if color == 'violet' else 2.0
        potential_win = net_bet * multiplier
        is_bonus = False
        cur.execute('UPDATE users SET balance=balance-%s, game_total_bet=game_total_bet+%s WHERE id=%s',
                   (amount, amount, session['user_id']))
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
        cur.close(); conn.close()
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
        logger.error(f"color_bet error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})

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
    try:
        conn = get_db(); cur = conn.cursor()
        try:
            cur.execute('SELECT predicted_color FROM free_predictions WHERE user_id=%s AND DATE(claimed_at)=CURRENT_DATE',
                       (session['user_id'],))
            row = cur.fetchone()
        except Exception:
            row = None
        cur.close(); conn.close()
        return jsonify({'success': True, 'claimed': bool(row),
                       'color': row['predicted_color'] if row else None})
    except Exception as e:
        return jsonify({'success': True, 'claimed': False})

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
# INVESTMENT PLANS
# ================================================================
@app.route('/api/invest/plans')
@login_required
def invest_plans():
    try:
        if get_setting('investment_enabled', 'false').lower() != 'true':
            return jsonify({'success': False, 'message': 'Investments disabled'})
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT * FROM investment_plans WHERE is_active=TRUE ORDER BY display_order')
        plans = cur.fetchall()
        cur.close(); conn.close()
        return jsonify({'success': True, 'plans': [dict(p) for p in plans]})
    except Exception as e:
        logger.error(f"invest_plans error: {e}")
        return jsonify({'success': False})


def get_investable_balance(user_id):
    try:
        conn = get_db(); cur = conn.cursor()
        
        cur.execute('SELECT COALESCE(SUM(amount),0) AS total FROM deposits WHERE user_id=%s AND status=%s',
                   (user_id, 'approved'))
        total_deposited = safe_float(cur.fetchone()['total'])
        
        cur.execute('''
            SELECT COALESCE(SUM(invested_amount),0) AS total FROM investments 
            WHERE user_id=%s AND status IN ('active', 'claimed')
        ''', (user_id,))
        total_invested_so_far = safe_float(cur.fetchone()['total'])
        
        cur.execute('SELECT balance FROM users WHERE id=%s', (user_id,))
        user = cur.fetchone()
        current_balance = safe_float(user['balance']) if user else 0
        
        cur.close(); conn.close()
        
        deposit_remaining = max(0, total_deposited - total_invested_so_far)
        investable = min(deposit_remaining, current_balance)
        
        return {
            'total_deposited': total_deposited,
            'total_invested_so_far': total_invested_so_far,
            'deposit_remaining': deposit_remaining,
            'current_balance': current_balance,
            'investable': investable,
        }
    except Exception as e:
        logger.error(f"get_investable_balance error: {e}")
        return {'total_deposited': 0, 'total_invested_so_far': 0, 
                'deposit_remaining': 0, 'current_balance': 0, 'investable': 0}


@app.route('/api/invest/list')
@login_required
def invest_list_plans():
    try:
        if get_setting('investment_enabled', 'false').lower() != 'true':
            return jsonify({'success': False, 'message': 'Investments disabled'})
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT * FROM investment_plans WHERE is_active=TRUE ORDER BY display_order')
        plans = cur.fetchall()
        cur.execute('''
            SELECT i.*, ip.name, ip.icon, ip.color FROM investments i
            LEFT JOIN investment_plans ip ON ip.id=i.plan_id
            WHERE i.user_id=%s AND i.status='active' ORDER BY i.matures_at ASC
        ''', (session['user_id'],))
        active = cur.fetchall()
        cur.execute('''
            SELECT i.*, ip.name, ip.icon FROM investments i
            LEFT JOIN investment_plans ip ON ip.id=i.plan_id
            WHERE i.user_id=%s AND i.status!='active' ORDER BY i.started_at DESC LIMIT 20
        ''', (session['user_id'],))
        completed = cur.fetchall()
        cur.execute('SELECT balance, total_invested FROM users WHERE id=%s', (session['user_id'],))
        user = cur.fetchone()
        cur.close(); conn.close()
        
        inv_info = get_investable_balance(session['user_id'])
        
        return jsonify({
            'success': True,
            'plans': [dict(p) for p in plans],
            'active': [dict(a) for a in active],
            'completed': [dict(c) for c in completed],
            'balance': safe_float(user['balance']),
            'total_invested': safe_float(user['total_invested']),
            'total_deposited': inv_info['total_deposited'],
            'investable_balance': inv_info['investable'],
            'deposit_remaining': inv_info['deposit_remaining'],
            'can_invest': inv_info['investable'] > 0,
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

        conn = get_db(); cur = conn.cursor()

        cur.execute('''
            SELECT id FROM investments 
            WHERE user_id=%s AND started_at > NOW() - INTERVAL '30 seconds'
            LIMIT 1
        ''', (session['user_id'],))
        if cur.fetchone():
            cur.close(); conn.close()
            return jsonify({
                'success': False,
                'message': '⏳ Please wait 30 seconds between investments!'
            })

        cur.execute('''
            SELECT id FROM investments 
            WHERE user_id=%s AND plan_id=%s AND status='active'
            LIMIT 1
        ''', (session['user_id'], plan_id))
        if cur.fetchone():
            cur.close(); conn.close()
            return jsonify({
                'success': False,
                'message': '⚠️ You already have an active investment in this plan! Wait for it to mature.'
            })

        cur.execute('SELECT COUNT(*) AS c FROM investments WHERE user_id=%s AND status=%s',
                   (session['user_id'], 'active'))
        active_count = cur.fetchone()['c']
        max_active = safe_int(get_setting('max_active_investments', '3'), 3)
        if active_count >= max_active:
            cur.close(); conn.close()
            return jsonify({
                'success': False,
                'message': f'⚠️ Max {max_active} active investments allowed. You have {active_count}. Wait for some to mature!'
            })

        cur.close(); conn.close()

        inv_info = get_investable_balance(session['user_id'])
        
        if inv_info['total_deposited'] == 0:
            return jsonify({
                'success': False,
                'message': '⚠️ You must deposit money first before investing! Tasks earnings cannot be used for investment.',
                'need_deposit': True
            })
        
        if inv_info['investable'] <= 0:
            return jsonify({
                'success': False,
                'message': f'⚠️ You have already invested all your deposited money (₹{inv_info["total_deposited"]:.0f}). Deposit more to invest again.',
                'need_deposit': True
            })
        
        if amount > inv_info['investable']:
            return jsonify({
                'success': False,
                'message': f'⚠️ You can only invest ₹{inv_info["investable"]:.0f} more (from your remaining deposit). Total deposited: ₹{inv_info["total_deposited"]:.0f}, Already invested: ₹{inv_info["total_invested_so_far"]:.0f}',
                'need_deposit': True,
                'investable': inv_info['investable']
            })

        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT * FROM investment_plans WHERE id=%s AND is_active=TRUE', (plan_id,))
        plan = cur.fetchone()
        if not plan:
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'Plan not found'})
        if amount < safe_float(plan['min_amount']):
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': f'Minimum ₹{plan["min_amount"]:.0f} required'})
        if amount > safe_float(plan['max_amount']):
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': f'Maximum ₹{plan["max_amount"]:.0f} allowed'})
        
        cur.execute('SELECT balance FROM users WHERE id=%s', (session['user_id'],))
        user = cur.fetchone()
        if safe_float(user['balance']) < amount:
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'Insufficient wallet balance.'})
        
        return_amount = round((amount * safe_float(plan['return_amount'])) / safe_float(plan['min_amount']), 2)
        now = datetime.datetime.utcnow()
        matures_at = now + datetime.timedelta(hours=safe_int(plan['duration_hours'], 24))
        
        cur.execute('UPDATE users SET balance=balance-%s, total_invested=total_invested+%s WHERE id=%s',
                   (amount, amount, session['user_id']))
        cur.execute('''
            INSERT INTO investments (user_id, plan_id, plan_code, invested_amount, return_amount, duration_hours, matures_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id
        ''', (session['user_id'], plan_id, plan['plan_code'], amount, return_amount, plan['duration_hours'], matures_at))
        inv_id = cur.fetchone()['id']
        conn.commit(); cur.close(); conn.close()
        
        new_inv_info = get_investable_balance(session['user_id'])
        
        return jsonify({'success': True,
                       'message': f'✅ ₹{amount:.0f} invested in {plan["name"]}! Remaining investable: ₹{new_inv_info["investable"]:.0f}',
                       'investment_id': inv_id, 'return_amount': return_amount, 
                       'matures_at': matures_at.isoformat(),
                       'remaining_investable': new_inv_info['investable']})
    except Exception as e:
        logger.error(f"invest_create error: {e}")
        return jsonify({'success': False, 'message': 'Failed to invest'})


@app.route('/api/invest/claim/<int:inv_id>', methods=['POST'])
@login_required
def invest_claim(inv_id):
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute('SELECT * FROM investments WHERE id=%s AND user_id=%s', (inv_id, session['user_id']))
        inv = cur.fetchone()
        if not inv:
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'Investment not found'})
        if inv['status'] != 'active':
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'Already claimed'})
        now = datetime.datetime.utcnow()
        matures_at = inv['matures_at']
        if hasattr(matures_at, 'tzinfo') and matures_at.tzinfo:
            matures_at = matures_at.replace(tzinfo=None)
        if now < matures_at:
            time_left = (matures_at - now).total_seconds()
            hours = int(time_left // 3600)
            minutes = int((time_left % 3600) // 60)
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': f'Not matured yet. Time left: {hours}h {minutes}m'})
        return_amount = safe_float(inv['return_amount'])
        cur.execute('UPDATE users SET balance=balance+%s, total_earned=total_earned+%s WHERE id=%s',
                   (return_amount, return_amount, session['user_id']))
        cur.execute("UPDATE investments SET status='claimed', claimed_at=NOW() WHERE id=%s", (inv_id,))
        conn.commit()
        cur.execute('SELECT balance FROM users WHERE id=%s', (session['user_id'],))
        new_balance = cur.fetchone()['balance']
        cur.close(); conn.close()
        return jsonify({'success': True, 'message': f'₹{return_amount:.0f} credited!',
                       'amount': return_amount, 'new_balance': new_balance})
    except Exception as e:
        logger.error(f"invest_claim error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})


@app.route('/invest')
@login_required
def invest_page():
    if get_setting('investment_enabled', 'false').lower() != 'true':
        return redirect(url_for('index'))
    conn = get_db(); cur = conn.cursor()
    cur.execute('SELECT balance FROM users WHERE id=%s', (session['user_id'],))
    user = cur.fetchone()
    cur.close(); conn.close()
    
    inv_info = get_investable_balance(session['user_id'])
    
    return render_template('invest.html', user=dict(user),
                          investable_info=inv_info,
                          support_telegram=get_setting('support_telegram', 'https://t.me/yourusername'))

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
