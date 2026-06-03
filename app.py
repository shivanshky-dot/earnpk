import os
import hashlib
import logging
from functools import wraps

import requests
from flask import (Flask, render_template, request,
                   jsonify, session, redirect, url_for)

from database import get_db, init_db

# ----------------------------------------------------------------
# APP SETUP
# ----------------------------------------------------------------
app = Flask(__name__)
app.secret_key = os.getenv('SECRET_KEY', 'EARNPK_SECRET_2024_XYZ')

# ── Logging (file + console, never shown to users) ──────────────
logging.basicConfig(
    level=logging.ERROR,
    format='%(asctime)s [%(levelname)s] %(message)s'
)
logger = logging.getLogger(__name__)

# ── Disable Flask debug mode in production ───────────────────────
app.config['DEBUG']      = False
app.config['PROPAGATE_EXCEPTIONS'] = False

# ── Mantripk session ────────────────────────────────────────────
BASE_URL    = "https://mantripk.com/lottery-backend/glserver"
api_session = requests.Session()
api_session.headers.update({
    "User-Agent":   "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/148.0.0.0 Safari/537.36",
    "Referer":      "https://www.mantripk.com/",
    "Origin":       "https://www.mantripk.com",
    "Content-Type": "application/x-www-form-urlencoded"
})

# ================================================================
# ERROR HANDLERS — users NEVER see raw errors
# ================================================================
@app.errorhandler(404)
def not_found(e):
    return render_template('errors/404.html'), 404

@app.errorhandler(500)
def server_error(e):
    logger.error(f"500 error: {e}")
    return render_template('errors/500.html'), 500

@app.errorhandler(403)
def forbidden(e):
    return render_template('errors/403.html'), 403

@app.errorhandler(Exception)
def handle_exception(e):
    logger.error(f"Unhandled exception: {e}", exc_info=True)
    if request.path.startswith('/api/') or request.is_json:
        return jsonify({'success': False,
                        'message': 'Something went wrong. Please try again.'}), 500
    return render_template('errors/500.html'), 500

# ================================================================
# HELPERS
# ================================================================
def md5(text):
    return hashlib.md5(text.encode()).hexdigest()

def hash_password(p):
    return hashlib.sha256(p.encode()).hexdigest()

def fmt_mobile(mobile):
    """Always return +91XXXXXXXXXX format"""
    m = str(mobile).strip().replace(' ', '')
    m = m.replace('+91', '').replace('+', '')
    return '+91' + m

def get_setting(key, default=''):
    try:
        conn = get_db()
        cur  = conn.cursor()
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
        cur  = conn.cursor()
        cur.execute('''
            INSERT INTO admin_settings (key, value) VALUES (%s, %s)
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
        ''', (key, value))
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        logger.error(f"set_setting error: {e}")

# ================================================================
# DECORATORS
# ================================================================
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            if request.is_json or request.path.startswith('/api/'):
                return jsonify({'success': False, 'message': 'Please login first'}), 401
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
        cur  = conn.cursor()
        cur.execute('SELECT * FROM users WHERE id = %s',
                    (session['user_id'],))
        user = cur.fetchone()

        if not user:
            session.clear()
            cur.close(); conn.close()
            return redirect(url_for('login'))

        if user['is_banned']:
            session.clear()
            cur.close(); conn.close()
            return redirect(url_for('banned'))

        # Only this user's tasks
        cur.execute('''
            SELECT * FROM tasks
            WHERE user_id = %s
            ORDER BY created_at DESC
            LIMIT 50
        ''', (session['user_id'],))
        tasks = cur.fetchall()

        # Only this user's withdrawals
        cur.execute('''
            SELECT * FROM withdrawals
            WHERE user_id = %s
            ORDER BY created_at DESC
            LIMIT 20
        ''', (session['user_id'],))
        withdrawals = cur.fetchall()

        cur.close(); conn.close()

        settings = {
            'task_reward':    get_setting('task_reward',    '20'),
            'min_withdrawal': get_setting('min_withdrawal', '120'),
            'referral_code':  get_setting('referral_code',  ''),
            'announcement':   get_setting('announcement',   ''),
        }

        return render_template('index.html',
            user=dict(user),
            tasks=[dict(t) for t in tasks],
            withdrawals=[dict(w) for w in withdrawals],
            settings=settings
        )
    except Exception as e:
        logger.error(f"index error: {e}")
        return render_template('errors/500.html'), 500


@app.route('/login', methods=['GET', 'POST'])
def login():
    if 'user_id' in session:
        return redirect(url_for('index'))
    if request.method == 'POST':
        try:
            data     = request.json or request.form
            email    = str(data.get('email',    '')).strip().lower()
            password = str(data.get('password', '')).strip()

            if not email or not password:
                return jsonify({'success': False,
                                'message': 'Email and password are required'})

            conn = get_db()
            cur  = conn.cursor()
            cur.execute('SELECT * FROM users WHERE email = %s', (email,))
            user = cur.fetchone()
            cur.close(); conn.close()

            if not user or user['password'] != hash_password(password):
                return jsonify({'success': False,
                                'message': 'Invalid email or password'})

            if user['is_banned']:
                return jsonify({'success': False,
                                'message': 'Account suspended. Contact support.'})

            session['user_id']  = user['id']
            session['username'] = user['username']
            return jsonify({'success': True})

        except Exception as e:
            logger.error(f"login error: {e}")
            return jsonify({'success': False,
                            'message': 'Something went wrong. Try again.'})

    return render_template('login.html')


@app.route('/register_user', methods=['GET', 'POST'])
def register_user():
    if 'user_id' in session:
        return redirect(url_for('index'))
    if request.method == 'POST':
        try:
            data     = request.json or request.form
            username = str(data.get('username', '')).strip()
            email    = str(data.get('email',    '')).strip().lower()
            password = str(data.get('password', '')).strip()

            if not username or not email or not password:
                return jsonify({'success': False,
                                'message': 'All fields are required'})
            if len(username) < 3:
                return jsonify({'success': False,
                                'message': 'Username must be at least 3 characters'})
            if len(password) < 6:
                return jsonify({'success': False,
                                'message': 'Password must be at least 6 characters'})

            conn = get_db()
            cur  = conn.cursor()
            cur.execute(
                'INSERT INTO users (username, email, password) '
                'VALUES (%s, %s, %s) RETURNING id',
                (username, email, hash_password(password))
            )
            uid = cur.fetchone()['id']
            conn.commit()
            cur.close(); conn.close()

            session['user_id']  = uid
            session['username'] = username
            return jsonify({'success': True})

        except Exception as e:
            err = str(e)
            logger.error(f"register error: {err}")
            if 'username' in err:
                return jsonify({'success': False,
                                'message': 'Username already taken'})
            if 'email' in err:
                return jsonify({'success': False,
                                'message': 'Email already registered'})
            return jsonify({'success': False,
                            'message': 'Registration failed. Try again.'})

    return render_template('register.html')


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))


@app.route('/banned')
def banned():
    return render_template('errors/banned.html'), 403

# ================================================================
# DASHBOARD DATA — only current user's data
# ================================================================
@app.route('/dashboard_data')
@login_required
def dashboard_data():
    try:
        conn = get_db()
        cur  = conn.cursor()
        cur.execute('SELECT * FROM users WHERE id = %s',
                    (session['user_id'],))
        user = cur.fetchone()

        cur.execute('''
            SELECT * FROM tasks WHERE user_id = %s
            ORDER BY created_at DESC
        ''', (session['user_id'],))
        tasks = cur.fetchall()

        cur.execute('''
            SELECT * FROM withdrawals WHERE user_id = %s
            ORDER BY created_at DESC
        ''', (session['user_id'],))
        wds = cur.fetchall()

        cur.close(); conn.close()

        return jsonify({
            'success':         True,
            'balance':         round(user['balance'], 2),
            'total_earned':    round(user['total_earned'], 2),
            'tasks_completed': user['tasks_completed'],
            'tasks':           [dict(t) for t in tasks],
            'withdrawals':     [dict(w) for w in wds],
        })
    except Exception as e:
        logger.error(f"dashboard_data error: {e}")
        return jsonify({'success': False,
                        'message': 'Failed to load data'})

# ================================================================
# TASK CONFIG — hidden from users, served securely
# ================================================================
@app.route('/api/get_task_config')
@login_required
def get_task_config():
    return jsonify({
        'password':    get_setting('task_account_password', 'quantum'),
        'referral':    get_setting('referral_code', ''),
        'task_reward': get_setting('task_reward', '20'),
    })

# ================================================================
# CHECK MOBILE — is it already in OUR database?
# ================================================================
@app.route('/api/check_mobile', methods=['POST'])
@login_required
def check_mobile():
    try:
        raw    = (request.json or {}).get('mobile', '')
        clean  = raw.replace('+91', '').replace('+', '').strip()
        mobile = '+91' + clean

        conn = get_db()
        cur  = conn.cursor()
        cur.execute(
            'SELECT id FROM tasks WHERE mobile = %s OR mobile = %s',
            (clean, mobile)
        )
        found = cur.fetchone()
        cur.close(); conn.close()

        return jsonify({'exists': bool(found)})
    except Exception as e:
        logger.error(f"check_mobile error: {e}")
        return jsonify({'exists': False})

# ================================================================
# TASK COMPLETE — only after all API steps pass
# ================================================================
@app.route('/task/complete', methods=['POST'])
@login_required
def task_complete():
    try:
        data   = request.json or {}
        mobile = data.get('mobile', '')
        reward = float(get_setting('task_reward', '20'))

        conn = get_db()
        cur  = conn.cursor()

        # Double-check mobile not already used
        clean = mobile.replace('+91', '').replace('+', '').strip()
        cur.execute(
            'SELECT id FROM tasks WHERE mobile = %s OR mobile = %s',
            (clean, '+91' + clean)
        )
        if cur.fetchone():
            cur.close(); conn.close()
            return jsonify({'success': False,
                            'message': 'Mobile already used'})

        cur.execute(
            "INSERT INTO tasks (user_id, mobile, status, earned) "
            "VALUES (%s, %s, 'completed', %s)",
            (session['user_id'], '+91' + clean, reward)
        )
        cur.execute('''
            UPDATE users
            SET balance         = balance + %s,
                total_earned    = total_earned + %s,
                tasks_completed = tasks_completed + 1
            WHERE id = %s
        ''', (reward, reward, session['user_id']))

        conn.commit()
        cur.close(); conn.close()

        return jsonify({'success': True, 'earned': reward})

    except Exception as e:
        logger.error(f"task_complete error: {e}")
        return jsonify({'success': False,
                        'message': 'Something went wrong. Try again.'})

# ================================================================
# WITHDRAWAL REQUEST
# ================================================================
@app.route('/withdrawal/request', methods=['POST'])
@login_required
def withdrawal_request():
    try:
        data        = request.json or {}
        amount      = float(data.get('amount', 0))
        method      = data.get('method', 'upi')
        upi_id      = data.get('upi_id',      '').strip()
        bank_name   = data.get('bank_name',   '').strip()
        bank_acc    = data.get('bank_acc',     '').strip()
        ifsc        = data.get('ifsc',         '').strip()
        holder_name = data.get('holder_name',  '').strip()
        mobile      = data.get('mobile',       '').strip()
        min_wd      = float(get_setting('min_withdrawal', '120'))

        if amount < min_wd:
            return jsonify({'success': False,
                            'message': f'Minimum withdrawal is ₹{min_wd:.0f}'})

        if method == 'upi':
            if not upi_id:
                return jsonify({'success': False,
                                'message': 'Please enter your UPI ID'})
            if not holder_name:
                return jsonify({'success': False,
                                'message': 'Please enter account holder name'})
        else:
            if not all([bank_name, bank_acc, ifsc, holder_name]):
                return jsonify({'success': False,
                                'message': 'Please fill all bank details'})

        conn = get_db()
        cur  = conn.cursor()
        cur.execute('SELECT balance FROM users WHERE id = %s',
                    (session['user_id'],))
        user = cur.fetchone()

        if not user:
            cur.close(); conn.close()
            return jsonify({'success': False, 'message': 'User not found'})

        if user['balance'] < min_wd:
            cur.close(); conn.close()
            return jsonify({'success': False,
                            'message': f'Minimum balance ₹{min_wd:.0f} required'})

        if amount > user['balance']:
            cur.close(); conn.close()
            return jsonify({'success': False,
                            'message': 'Amount exceeds available balance'})

        cur.execute('''
            INSERT INTO withdrawals
                (user_id, amount, method, upi_id, bank_name,
                 bank_acc, ifsc_code, holder_name, mobile, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending')
        ''', (session['user_id'], amount, method,
              upi_id, bank_name, bank_acc, ifsc,
              holder_name, mobile))

        cur.execute(
            'UPDATE users SET balance = balance - %s WHERE id = %s',
            (amount, session['user_id'])
        )
        conn.commit()
        cur.close(); conn.close()

        return jsonify({'success': True,
                        'message': f'₹{amount:.0f} withdrawal submitted! '
                                   f'Processing in 24-48 hours.'})
    except Exception as e:
        logger.error(f"withdrawal error: {e}")
        return jsonify({'success': False,
                        'message': 'Something went wrong. Try again.'})

# ================================================================
# MANTRIPK API ROUTES
# ================================================================
@app.route('/api/sendOTP', methods=['POST'])
@login_required
def send_otp():
    try:
        mobile = fmt_mobile((request.json or {}).get('mobile', ''))
        r = api_session.post(
            f"{BASE_URL}/smsserver/getCode",
            params={"mobile": mobile},
            timeout=30
        )
        return jsonify(r.json())
    except Exception as e:
        logger.error(f"sendOTP error: {e}")
        return jsonify({"res": 0, "resMsg": "Failed to send OTP"})


@app.route('/api/register', methods=['POST'])
@login_required
def api_register():
    try:
        d        = request.json or {}
        mobile   = fmt_mobile(d.get('mobile', ''))
        password = d.get('password',
                         get_setting('task_account_password', 'quantum'))
        code     = d.get('code', '')
        referral = d.get('referral',
                         get_setting('referral_code', ''))
        ph       = md5(password)
        params   = {"mobile": mobile, "password": ph, "code": code}
        if referral:
            params['recommendation'] = referral
        r = api_session.post(f"{BASE_URL}/user/regist",
                             params=params, timeout=30)
        return jsonify(r.json())
    except Exception as e:
        logger.error(f"api_register error: {e}")
        return jsonify({"res": 0, "resMsg": "Registration failed"})


@app.route('/api/resetPassword', methods=['POST'])
@login_required
def api_reset_password():
    try:
        d        = request.json or {}
        mobile   = fmt_mobile(d.get('mobile', ''))
        code     = d.get('code', '')
        password = get_setting('task_account_password', 'quantum')
        ph       = md5(password)
        r = api_session.post(
            f"{BASE_URL}/user/fogetPSW",
            params={"mobile": mobile, "code": code, "password": ph},
            timeout=30
        )
        return jsonify(r.json())
    except Exception as e:
        logger.error(f"resetPassword error: {e}")
        return jsonify({"res": 0, "resMsg": "Reset failed"})


@app.route('/api/login', methods=['POST'])
@login_required
def api_login():
    try:
        d        = request.json or {}
        mobile   = fmt_mobile(d.get('mobile', ''))
        password = d.get('password',
                         get_setting('task_account_password', 'quantum'))
        ph       = md5(password)
        r        = api_session.post(
            f"{BASE_URL}/user/login",
            params={"mobile": mobile, "password": ph},
            timeout=30
        )
        resp = r.json()
        if resp.get('res') == 1:
            token = resp.get('obj', {}).get('token', '')
            if token:
                api_session.headers.update(
                    {'web-token': token, 'app-token': token})
                api_session.cookies.set(
                    'token', token, domain='mantripk.com')
        return jsonify(resp)
    except Exception as e:
        logger.error(f"api_login error: {e}")
        return jsonify({"res": 0, "resMsg": "Login failed"})


@app.route('/api/addBankCard', methods=['POST'])
@login_required
def api_add_bank():
    try:
        d      = request.json or {}
        params = {
            "mobileNumber": d.get('mobileNumber', ''),
            "IFSCCode":     d.get('IFSCCode',     ''),
            "UPIAccount":   d.get('UPIAccount',   ''),
            "email":        d.get('email',         ''),
            "bankName":     d.get('bankName',      ''),
            "bankType":     d.get('bankType',      '3'),
            "actualName":   d.get('actualName',    ''),
            "code":         d.get('code',          '')
        }
        r = api_session.post(f"{BASE_URL}/cash/addBankCard",
                             params=params, timeout=30)
        return jsonify(r.json())
    except Exception as e:
        logger.error(f"addBankCard error: {e}")
        return jsonify({"res": 0, "resMsg": "Failed to add bank card"})

# ================================================================
# ADMIN — LOGIN / LOGOUT
# ================================================================
@app.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    if session.get('is_admin'):
        return redirect(url_for('admin_dashboard'))
    if request.method == 'POST':
        try:
            password = str(
                (request.json or request.form).get('password', '')
            ).strip()
            if password == get_setting('admin_password', 'admin123'):
                session['is_admin'] = True
                return jsonify({'success': True})
            return jsonify({'success': False,
                            'message': 'Wrong password'})
        except Exception as e:
            logger.error(f"admin_login error: {e}")
            return jsonify({'success': False,
                            'message': 'Something went wrong'})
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
        conn = get_db()
        cur  = conn.cursor()

        cur.execute('''
            SELECT u.*,
                   uc.mobile      AS cred_mobile,
                   uc.gmail       AS cred_gmail,
                   uc.bank_name   AS cred_bank,
                   uc.bank_acc    AS cred_acc,
                   uc.ifsc_code   AS cred_ifsc,
                   uc.upi_id      AS cred_upi,
                   uc.actual_name AS cred_name,
                   uc.notes       AS cred_notes
            FROM users u
            LEFT JOIN user_credentials uc ON uc.user_id = u.id
            ORDER BY u.created_at DESC
        ''')
        users = cur.fetchall()

        cur.execute('''
            SELECT w.*, u.username, u.email
            FROM withdrawals w
            JOIN users u ON u.id = w.user_id
            ORDER BY w.created_at DESC
        ''')
        withdrawals = cur.fetchall()

        cur.execute('''
            SELECT t.*, u.username
            FROM tasks t
            JOIN users u ON u.id = t.user_id
            ORDER BY t.created_at DESC
            LIMIT 200
        ''')
        tasks = cur.fetchall()

        cur.execute('SELECT COUNT(*) AS c FROM users')
        total_users = cur.fetchone()['c']

        cur.execute(
            'SELECT COALESCE(SUM(total_earned),0) AS s FROM users')
        total_paid = float(cur.fetchone()['s'])

        cur.execute(
            "SELECT COUNT(*) AS c FROM withdrawals WHERE status='pending'")
        pending_wds = cur.fetchone()['c']

        cur.execute('SELECT COUNT(*) AS c FROM tasks')
        total_tasks = cur.fetchone()['c']

        cur.execute('SELECT * FROM admin_settings ORDER BY key')
        settings = cur.fetchall()

        cur.close(); conn.close()

        return render_template('admin/dashboard.html',
            users       = [dict(u) for u in users],
            withdrawals = [dict(w) for w in withdrawals],
            tasks       = [dict(t) for t in tasks],
            total_users = total_users,
            total_paid  = total_paid,
            pending_wds = pending_wds,
            total_tasks = total_tasks,
            settings    = [dict(s) for s in settings]
        )
    except Exception as e:
        logger.error(f"admin_dashboard error: {e}")
        return render_template('errors/500.html'), 500

# ── Admin API endpoints ─────────────────────────────────────────
@app.route('/admin/api/user/<int:uid>', methods=['GET'])
@admin_required
def admin_get_user(uid):
    try:
        conn = get_db()
        cur  = conn.cursor()
        cur.execute('SELECT * FROM users WHERE id = %s', (uid,))
        user = cur.fetchone()
        cur.execute(
            'SELECT * FROM user_credentials WHERE user_id = %s', (uid,))
        creds = cur.fetchone()
        cur.execute(
            'SELECT * FROM tasks WHERE user_id = %s '
            'ORDER BY created_at DESC', (uid,))
        tasks = cur.fetchall()
        cur.execute(
            'SELECT * FROM withdrawals WHERE user_id = %s '
            'ORDER BY created_at DESC', (uid,))
        wds = cur.fetchall()
        cur.close(); conn.close()
        return jsonify({
            'success':     True,
            'user':        dict(user)  if user  else {},
            'creds':       dict(creds) if creds else {},
            'tasks':       [dict(t) for t in tasks],
            'withdrawals': [dict(w) for w in wds],
        })
    except Exception as e:
        logger.error(f"admin_get_user error: {e}")
        return jsonify({'success': False, 'message': 'Error loading user'})


@app.route('/admin/api/user/<int:uid>/update', methods=['POST'])
@admin_required
def admin_update_user(uid):
    try:
        data = request.json or {}
        conn = get_db()
        cur  = conn.cursor()

        if 'balance' in data:
            cur.execute(
                'UPDATE users SET balance=%s WHERE id=%s',
                (float(data['balance']), uid))
        if 'is_banned' in data:
            cur.execute(
                'UPDATE users SET is_banned=%s WHERE id=%s',
                (bool(data['is_banned']), uid))
        if 'username' in data:
            cur.execute(
                'UPDATE users SET username=%s WHERE id=%s',
                (data['username'], uid))
        if 'email' in data:
            cur.execute(
                'UPDATE users SET email=%s WHERE id=%s',
                (data['email'], uid))

        cred_fields = ['mobile', 'gmail', 'bank_name', 'bank_acc',
                       'ifsc_code', 'upi_id', 'actual_name', 'notes']
        cred_data   = {f: data[f] for f in cred_fields if f in data}
        if cred_data:
            cur.execute(
                'SELECT id FROM user_credentials WHERE user_id=%s', (uid,))
            ex = cur.fetchone()
            if ex:
                sets = ', '.join(f'{k}=%s' for k in cred_data)
                cur.execute(
                    f'UPDATE user_credentials '
                    f'SET {sets}, updated_at=NOW() WHERE user_id=%s',
                    (*cred_data.values(), uid))
            else:
                keys = ', '.join(cred_data.keys())
                phs  = ', '.join(['%s'] * len(cred_data))
                cur.execute(
                    f'INSERT INTO user_credentials '
                    f'(user_id,{keys}) VALUES (%s,{phs})',
                    (uid, *cred_data.values()))

        conn.commit()
        cur.close(); conn.close()
        return jsonify({'success': True, 'message': 'User updated!'})
    except Exception as e:
        logger.error(f"admin_update_user error: {e}")
        return jsonify({'success': False, 'message': 'Update failed'})


@app.route('/admin/api/user/<int:uid>/delete', methods=['POST'])
@admin_required
def admin_delete_user(uid):
    try:
        conn = get_db()
        cur  = conn.cursor()
        # CASCADE handles tasks/withdrawals/credentials
        cur.execute('DELETE FROM users WHERE id=%s', (uid,))
        conn.commit()
        cur.close(); conn.close()
        return jsonify({'success': True})
    except Exception as e:
        logger.error(f"admin_delete_user error: {e}")
        return jsonify({'success': False, 'message': 'Delete failed'})


@app.route('/admin/api/add_balance', methods=['POST'])
@admin_required
def admin_add_balance():
    try:
        data   = request.json or {}
        uid    = int(data.get('user_id', 0))
        amount = float(data.get('amount', 0))
        if amount <= 0:
            return jsonify({'success': False,
                            'message': 'Invalid amount'})
        conn = get_db()
        cur  = conn.cursor()
        cur.execute(
            'UPDATE users SET balance=balance+%s WHERE id=%s',
            (amount, uid))
        conn.commit()
        cur.close(); conn.close()
        return jsonify({'success': True,
                        'message': f'₹{amount:.0f} added!'})
    except Exception as e:
        logger.error(f"admin_add_balance error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})


@app.route('/admin/api/withdrawal/<int:wid>/update', methods=['POST'])
@admin_required
def admin_update_withdrawal(wid):
    try:
        status = (request.json or {}).get('status', 'pending')
        conn = get_db()
        cur  = conn.cursor()
        cur.execute(
            'UPDATE withdrawals SET status=%s WHERE id=%s',
            (status, wid))
        conn.commit()
        cur.close(); conn.close()
        return jsonify({'success': True})
    except Exception as e:
        logger.error(f"admin_update_withdrawal error: {e}")
        return jsonify({'success': False, 'message': 'Failed'})


@app.route('/admin/api/settings/update', methods=['POST'])
@admin_required
def admin_update_settings():
    try:
        data = request.json or {}
        for key, value in data.items():
            set_setting(key, str(value))
        return jsonify({'success': True, 'message': 'Settings saved!'})
    except Exception as e:
        logger.error(f"admin_update_settings error: {e}")
        return jsonify({'success': False, 'message': 'Failed to save'})


@app.route('/admin/api/stats')
@admin_required
def admin_stats():
    try:
        conn = get_db()
        cur  = conn.cursor()
        cur.execute('SELECT COUNT(*) AS c FROM users')
        users = cur.fetchone()['c']
        cur.execute(
            'SELECT COALESCE(SUM(total_earned),0) AS s FROM users')
        paid = float(cur.fetchone()['s'])
        cur.execute(
            "SELECT COUNT(*) AS c FROM withdrawals WHERE status='pending'")
        pw = cur.fetchone()['c']
        cur.execute('SELECT COUNT(*) AS c FROM tasks')
        tasks = cur.fetchone()['c']
        cur.close(); conn.close()
        return jsonify({
            'total_users':        users,
            'total_paid':         paid,
            'pending_withdrawals': pw,
            'total_tasks':        tasks
        })
    except Exception as e:
        logger.error(f"admin_stats error: {e}")
        return jsonify({'success': False})


# ================================================================
# START
# ================================================================
# Auto-create database tables on startup
try:
    init_db()
    logger.info("Database ready")
except Exception as e:
    logger.error(f"DB init failed: {e}")

if __name__ == '__main__':
    app.run(debug=False, port=5000)
