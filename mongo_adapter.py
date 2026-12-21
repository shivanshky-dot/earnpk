"""
MongoDB (PyMongo) backend adapter for EarnPK.
Provides a psycopg2-compatible Connection/Cursor wrapper so all routes,
queries, atomic balance updates, joins, and aggregations run natively on
MongoDB Atlas without altering application routes or business logic.
"""
import datetime
import operator
import re
import threading

from pymongo import ASCENDING, DESCENDING, MongoClient, ReturnDocument
from pymongo.errors import DuplicateKeyError


def _utcnow():
    return datetime.datetime.utcnow()


# Schema defaults matching database.py PostgreSQL column definitions.
TABLE_SCHEMAS = {
    'users': {
        'auto_id': True,
        'defaults': {
            'balance': 0.0,
            'total_earned': 0.0,
            'tasks_completed': 0,
            'is_banned': False,
            'referral_code': None,
            'referred_by': None,
            'referral_earnings': 0.0,
            'total_referrals': 0,
            'last_claim_at': None,
            'language': 'en',
            'sound_enabled': True,
            'total_deposited': 0.0,
            'total_withdrawn': 0.0,
            'total_invested': 0.0,
            'game_wins': 0,
            'game_losses': 0,
            'game_total_bet': 0.0,
            'game_total_won': 0.0,
            'last_daily_bonus': None,
            'bank_blocked': False,
            'bank_block_reason': None,
            'cricket_bets_count': 0,
            'cricket_total_bet': 0.0,
            'cricket_total_won': 0.0,
            'cricket_wins': 0,
            'cricket_losses': 0,
            'created_at': _utcnow,
        },
    },
    'tasks': {
        'auto_id': True,
        'defaults': {'status': 'completed', 'earned': 0.0, 'created_at': _utcnow},
    },
    'withdrawals': {
        'auto_id': True,
        'defaults': {
            'method': 'bank',
            'upi_id': None,
            'bank_name': None,
            'bank_acc': None,
            'ifsc_code': None,
            'holder_name': None,
            'mobile': None,
            'status': 'pending',
            'created_at': _utcnow,
        },
    },
    'user_credentials': {
        'auto_id': True,
        'defaults': {
            'mobile': None,
            'gmail': None,
            'bank_name': None,
            'bank_acc': None,
            'ifsc_code': None,
            'upi_id': None,
            'actual_name': None,
            'notes': None,
            'updated_at': _utcnow,
        },
    },
    'admin_settings': {
        'auto_id': True,
        'defaults': {},
    },
    'referral_transactions': {
        'auto_id': True,
        'defaults': {'task_id': None, 'created_at': _utcnow},
    },
    'daily_claims': {
        'auto_id': True,
        'defaults': {'claimed_at': _utcnow},
    },
    'bank_accounts_locked': {
        'auto_id': True,
        'defaults': {
            'holder_name': None,
            'bank_name': None,
            'is_blocked': False,
            'block_reason': None,
            'blocked_at': None,
            'created_at': _utcnow,
        },
    },
    'blocked_bank_cards': {
        'auto_id': True,
        'defaults': {
            'bank_acc': None,
            'ifsc_code': None,
            'reason_category': None,
            'blocked_at': _utcnow,
            'unblocked_at': None,
            'is_active': True,
        },
    },
    'deposits': {
        'auto_id': True,
        'defaults': {
            'utr_number': None,
            'screenshot_url': None,
            'payment_method': 'upi',
            'status': 'pending',
            'admin_note': None,
            'depositor_name': None,
            'depositor_mobile': None,
            'created_at': _utcnow,
            'approved_at': None,
        },
    },
    'color_rounds': {
        'auto_id': True,
        'defaults': {
            'mode': 'fast',
            'winning_color': None,
            'total_bets': 0.0,
            'total_payout': 0.0,
            'bets_red': 0.0,
            'bets_green': 0.0,
            'bets_violet': 0.0,
            'status': 'open',
            'starts_at': _utcnow,
            'ends_at': None,
            'settled_at': None,
        },
    },
    'color_bets': {
        'auto_id': True,
        'defaults': {'actual_win': 0.0, 'status': 'pending', 'is_bonus': False, 'created_at': _utcnow},
    },
    'cricket_matches': {
        'auto_id': True,
        'defaults': {
            'series_name': '',
            'match_desc': '',
            'match_format': '',
            'team1_name': '',
            'team1_short': '',
            'team1_flag': '',
            'team1_score': '',
            'team1_wickets': '',
            'team1_overs': '',
            'team2_name': '',
            'team2_short': '',
            'team2_flag': '',
            'team2_score': '',
            'team2_wickets': '',
            'team2_overs': '',
            'status': 'upcoming',
            'state': '',
            'status_text': '',
            'venue': '',
            'toss_winner': None,
            'match_winner': None,
            'start_time': 0,
            'last_updated': _utcnow,
            'is_bettable': True,
            'created_at': _utcnow,
        },
    },
    'cricket_bets': {
        'auto_id': True,
        'defaults': {
            'match_desc': None,
            'team1': None,
            'team2': None,
            'selection_label': None,
            'actual_win': 0.0,
            'status': 'pending',
            'result': None,
            'placed_at': _utcnow,
            'settled_at': None,
        },
    },
    'cricket_exposure': {
        'auto_id': True,
        'defaults': {
            'total_bets': 0.0,
            'total_exposure': 0.0,
            'bet_count': 0,
            'is_suspended': False,
            'updated_at': _utcnow,
        },
    },
    'user_activity_log': {
        'auto_id': True,
        'defaults': {
            'description': None,
            'amount': 0.0,
            'balance_before': 0.0,
            'balance_after': 0.0,
            'reference_id': None,
            'metadata': None,
            'ip_address': None,
            'created_at': _utcnow,
        },
    },
    'winner_ticker': {
        'auto_id': True,
        'defaults': {'game_type': 'color', 'is_fake': False, 'created_at': _utcnow},
    },
    'daily_bonuses': {
        'auto_id': True,
        'defaults': {'claimed_at': _utcnow},
    },
    'loss_recovery': {
        'auto_id': True,
        'defaults': {'claimed': False, 'created_at': _utcnow},
    },
    'free_predictions': {
        'auto_id': True,
        'defaults': {'claimed_at': _utcnow},
    },
}


def ensure_mongo_indexes(db):
    """Create unique and query performance indexes on MongoDB collections."""
    try:
        if db['counters'].find_one({'_id': '_indexes_v1'}):
            return
    except Exception:
        return
    specs = [
        ('users', [('id', ASCENDING)], {'unique': True}),
        ('users', [('username', ASCENDING)], {'unique': True, 'name': 'users_username_key'}),
        ('users', [('email', ASCENDING)], {'unique': True, 'name': 'users_email_key'}),
        ('users', [('referral_code', ASCENDING)], {'unique': True, 'sparse': True}),
        ('users', [('referred_by', ASCENDING)], {}),
        ('tasks', [('id', ASCENDING)], {'unique': True}),
        ('tasks', [('user_id', ASCENDING), ('created_at', DESCENDING)], {}),
        ('tasks', [('mobile', ASCENDING)], {}),
        ('withdrawals', [('id', ASCENDING)], {'unique': True}),
        ('withdrawals', [('user_id', ASCENDING), ('created_at', DESCENDING)], {}),
        ('withdrawals', [('status', ASCENDING)], {}),
        ('user_credentials', [('id', ASCENDING)], {'unique': True}),
        ('user_credentials', [('user_id', ASCENDING)], {}),
        ('admin_settings', [('id', ASCENDING)], {'unique': True}),
        ('admin_settings', [('key', ASCENDING)], {'unique': True}),
        ('referral_transactions', [('id', ASCENDING)], {'unique': True}),
        ('referral_transactions', [('referrer_id', ASCENDING), ('created_at', DESCENDING)], {}),
        ('daily_claims', [('id', ASCENDING)], {'unique': True}),
        ('daily_claims', [('user_id', ASCENDING), ('claimed_at', DESCENDING)], {}),
        ('bank_accounts_locked', [('id', ASCENDING)], {'unique': True}),
        ('bank_accounts_locked', [('bank_acc', ASCENDING), ('ifsc_code', ASCENDING)], {'unique': True}),
        ('blocked_bank_cards', [('id', ASCENDING)], {'unique': True}),
        ('blocked_bank_cards', [('user_id', ASCENDING)], {}),
        ('deposits', [('id', ASCENDING)], {'unique': True}),
        ('deposits', [('user_id', ASCENDING), ('created_at', DESCENDING)], {}),
        ('deposits', [('status', ASCENDING)], {}),
        ('color_rounds', [('id', ASCENDING)], {'unique': True}),
        ('color_rounds', [('round_number', ASCENDING)], {'unique': True}),
        ('color_rounds', [('mode', ASCENDING), ('status', ASCENDING)], {}),
        ('color_bets', [('id', ASCENDING)], {'unique': True}),
        ('color_bets', [('user_id', ASCENDING), ('created_at', DESCENDING)], {}),
        ('color_bets', [('round_id', ASCENDING)], {}),
        ('cricket_matches', [('id', ASCENDING)], {'unique': True}),
        ('cricket_matches', [('match_id', ASCENDING)], {'unique': True}),
        ('cricket_matches', [('status', ASCENDING), ('last_updated', DESCENDING)], {}),
        ('cricket_bets', [('id', ASCENDING)], {'unique': True}),
        ('cricket_bets', [('user_id', ASCENDING), ('placed_at', DESCENDING)], {}),
        ('cricket_bets', [('match_id', ASCENDING), ('status', ASCENDING)], {}),
        ('cricket_exposure', [('id', ASCENDING)], {'unique': True}),
        ('cricket_exposure', [('match_id', ASCENDING), ('market_type', ASCENDING), ('selection', ASCENDING)], {'unique': True}),
        ('user_activity_log', [('id', ASCENDING)], {'unique': True}),
        ('user_activity_log', [('user_id', ASCENDING), ('created_at', DESCENDING)], {}),
        ('user_activity_log', [('activity_type', ASCENDING)], {}),
        ('winner_ticker', [('id', ASCENDING)], {'unique': True}),
        ('winner_ticker', [('created_at', DESCENDING)], {}),
        ('daily_bonuses', [('id', ASCENDING)], {'unique': True}),
        ('loss_recovery', [('id', ASCENDING)], {'unique': True}),
        ('free_predictions', [('id', ASCENDING)], {'unique': True}),
        ('free_predictions', [('user_id', ASCENDING), ('claimed_at', DESCENDING)], {}),
    ]
    ok = 0
    for coll_name, keys, kwargs in specs:
        try:
            db[coll_name].create_index(keys, **kwargs)
            ok += 1
        except Exception:
            pass
    if ok > 0:
        try:
            db['counters'].update_one(
                {'_id': '_indexes_v1'},
                {'$set': {'done_at': _utcnow()}},
                upsert=True,
            )
        except Exception:
            pass


_counter_lock = threading.Lock()


def _next_id(db, coll_name):
    with _counter_lock:
        doc = db['counters'].find_one_and_update(
            {'_id': coll_name},
            {'$inc': {'seq': 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return int(doc['seq'])


def _bump_counter_min(db, coll_name, val):
    with _counter_lock:
        cur_doc = db['counters'].find_one({'_id': coll_name})
        if not cur_doc or int(cur_doc.get('seq', 0)) < int(val):
            db['counters'].update_one(
                {'_id': coll_name},
                {'$set': {'seq': int(val)}},
                upsert=True,
            )


def _strip_id(doc):
    if not doc:
        return doc
    out = dict(doc)
    out.pop('_id', None)
    return out


# ─────────────────────────────────────────────────────────────
# SQL Tokenization & Value Parsing
# ─────────────────────────────────────────────────────────────
_TOKEN_RE = re.compile(
    r"""
    ('(?:''|[^'])*')            # single-quoted string
    |(%s)                       # psycopg2 placeholder
    |(\d+\.\d+|\d+)             # number
    |(!=|<>|<=|>=|[(),.=<>+*\/-]) # punctuation/operators
    |([A-Za-z_][A-Za-z0-9_.]*)  # identifier / keyword
    """,
    re.VERBOSE,
)


def _tokenize(sql):
    tokens = []
    for m in _TOKEN_RE.finditer(sql):
        s = m.group(0)
        if s.startswith("'") and s.endswith("'"):
            tokens.append(('STR', s[1:-1].replace("''", "'")))
        elif s == '%s':
            tokens.append(('PARAM', None))
        elif re.fullmatch(r'\d+\.\d+', s):
            tokens.append(('NUM', float(s)))
        elif re.fullmatch(r'\d+', s):
            tokens.append(('NUM', int(s)))
        elif s in ('!=', '<>', '<=', '>=', '=', '<', '>', '(', ')', ',', '.', '+', '-', '*', '/'):
            tokens.append(('OP', s))
        else:
            tokens.append(('IDENT', s))
    return tokens


def _split_top_level_commas(text):
    parts = []
    buf = []
    depth = 0
    in_str = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "'":
            buf.append(ch)
            if in_str and i + 1 < n and text[i + 1] == "'":
                buf.append("'")
                i += 2
                continue
            in_str = not in_str
        elif not in_str:
            if ch == '(':
                depth += 1
                buf.append(ch)
            elif ch == ')':
                depth = max(0, depth - 1)
                buf.append(ch)
            elif ch == ',' and depth == 0:
                parts.append(''.join(buf).strip())
                buf = []
                i += 1
                continue
            else:
                buf.append(ch)
        else:
            buf.append(ch)
        i += 1
    if buf:
        parts.append(''.join(buf).strip())
    return [p for p in parts if p]


def _split_args_with_params(text, params, param_idx):
    """Split top-level comma expressions and consume %s placeholders in order."""
    chunks = _split_top_level_commas(text)
    resolved = []
    for chunk in chunks:
        resolved.append((chunk, []))
    # Bind %s sequentially across raw text by scanning tokens
    out = []
    p_pos = param_idx
    for chunk in chunks:
        vals = []
        toks = _tokenize(chunk)
        for kind, _ in toks:
            if kind == 'PARAM':
                vals.append(params[p_pos])
                p_pos += 1
        out.append((chunk, vals))
    return out, p_pos


def _parse_interval(expr_str):
    m = re.match(
        r"^(?:NOW\(\)|CURRENT_TIMESTAMP)\s*([+-])\s*INTERVAL\s*'(\d+)\s+(\w+)'$",
        expr_str.strip(),
        re.IGNORECASE,
    )
    if not m:
        return None
    sign = 1 if m.group(1) == '+' else -1
    qty = int(m.group(2)) * sign
    unit = m.group(3).lower().rstrip('s')
    if unit == 'minute':
        delta = datetime.timedelta(minutes=qty)
    elif unit == 'hour':
        delta = datetime.timedelta(hours=qty)
    elif unit == 'day':
        delta = datetime.timedelta(days=qty)
    elif unit == 'second':
        delta = datetime.timedelta(seconds=qty)
    else:
        delta = datetime.timedelta(days=qty)
    return _utcnow() + delta


def _eval_scalar_expr(expr_str, pvals):
    """Evaluate a literal, %s placeholder, NOW(), or NOW() +/- INTERVAL."""
    s = expr_str.strip()
    iv = _parse_interval(s)
    if iv is not None:
        return iv
    upper = s.upper()
    if upper in ('NOW()', 'CURRENT_TIMESTAMP'):
        return _utcnow()
    if upper == 'CURRENT_DATE':
        return _utcnow().date()
    if upper == 'TRUE':
        return True
    if upper == 'FALSE':
        return False
    if upper == 'NULL':
        return None
    if s == '%s':
        return pvals[0]
    if s.startswith("'") and s.endswith("'"):
        return s[1:-1].replace("''", "'")
    if re.fullmatch(r'-?\d+', s):
        return int(s)
    if re.fullmatch(r'-?\d+\.\d+', s):
        return float(s)
    return s


# ─────────────────────────────────────────────────────────────
# WHERE Clause Parser & Evaluator / Mongo Filter Compiler
# ─────────────────────────────────────────────────────────────
class _WhereParser:
    def __init__(self, sql_where, params, start_idx=0):
        self.tokens = _tokenize(sql_where)
        self.params = params or []
        self.p_idx = start_idx
        self.pos = 0

    def peek(self):
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def consume(self):
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def match_kw(self, *kws):
        tok = self.peek()
        if tok and tok[0] == 'IDENT' and tok[1].upper() in kws:
            self.pos += 1
            return tok[1].upper()
        return None

    def match_op(self, *ops):
        tok = self.peek()
        if tok and tok[0] == 'OP' and tok[1] in ops:
            self.pos += 1
            return tok[1]
        return None

    def parse(self):
        if not self.tokens:
            return None, self.p_idx
        node = self._parse_or()
        return node, self.p_idx

    def _parse_or(self):
        left = self._parse_and()
        while self.match_kw('OR'):
            right = self._parse_and()
            left = ('OR', left, right)
        return left

    def _parse_and(self):
        left = self._parse_atom()
        while self.match_kw('AND'):
            right = self._parse_atom()
            left = ('AND', left, right)
        return left

    def _parse_value(self):
        tok = self.peek()
        if not tok:
            return ('LIT', None)
        if tok[0] == 'PARAM':
            self.consume()
            val = self.params[self.p_idx]
            self.p_idx += 1
            return ('LIT', val)
        if tok[0] == 'STR':
            self.consume()
            return ('LIT', tok[1])
        if tok[0] == 'NUM':
            self.consume()
            return ('LIT', tok[1])
        if tok[0] == 'OP' and tok[1] == '-':
            self.consume()
            nxt = self.consume()
            if nxt[0] == 'NUM':
                return ('LIT', -nxt[1])
        if tok[0] == 'IDENT':
            ident = self.consume()[1]
            u = ident.upper()
            if u == 'TRUE':
                return ('LIT', True)
            if u == 'FALSE':
                return ('LIT', False)
            if u == 'NULL':
                return ('LIT', None)
            if u == 'CURRENT_DATE':
                return ('FUNC', 'CURRENT_DATE', None)
            if u in ('NOW', 'CURRENT_TIMESTAMP'):
                if self.match_op('('):
                    self.match_op(')')
                # Check +/- INTERVAL '...'
                sign_op = self.match_op('+', '-')
                if sign_op and self.match_kw('INTERVAL'):
                    iv_tok = self.consume()
                    iv = _parse_interval(f"NOW() {sign_op} INTERVAL '{iv_tok[1]}'")
                    return ('LIT', iv)
                return ('LIT', _utcnow())
            if u == 'DATE' and self.match_op('('):
                inner = self._parse_value()
                self.match_op(')')
                return ('FUNC', 'DATE', inner)
            if u == 'INTERVAL':
                iv_tok = self.consume()
                return ('LIT', iv_tok[1])
            return ('COL', ident)
        return ('LIT', None)

    def _parse_atom(self):
        if self.match_op('('):
            # Look ahead to see if this is a comparison expression or parenthesized boolean expr
            node = self._parse_or()
            self.match_op(')')
            return node

        left = self._parse_value()

        if self.match_kw('IS'):
            is_not = bool(self.match_kw('NOT'))
            self.match_kw('NULL')
            return ('IS_NULL', left, not is_not)

        if self.match_kw('IN'):
            self.match_op('(')
            items = []
            while self.peek() and not (self.peek()[0] == 'OP' and self.peek()[1] == ')'):
                items.append(self._parse_value())
                self.match_op(',')
            self.match_op(')')
            return ('IN', left, items)

        not_like = False
        if self.match_kw('NOT'):
            not_like = True

        kw_like = self.match_kw('LIKE', 'ILIKE')
        if kw_like:
            right = self._parse_value()
            node = (kw_like, left, right)
            return ('NOT', node) if not_like else node

        op = self.match_op('=', '!=', '<>', '<', '<=', '>', '>=')
        if op:
            right = self._parse_value()
            return ('CMP', op, left, right)

        return ('TRUTHY', left)


def _like_to_regex(pattern, case_insensitive=False):
    # Normalize doubled %% from psycopg2 formatting inside LIKE clauses
    norm = pattern.replace('%%', '%')
    parts = ['^']
    for ch in norm:
        if ch == '%':
            parts.append('.*')
        elif ch == '_':
            parts.append('.')
        else:
            parts.append(re.escape(ch))
    parts.append('$')
    flags = re.DOTALL | (re.IGNORECASE if case_insensitive else 0)
    return re.compile(''.join(parts), flags)


def _node_tables(node):
    if not node:
        return set()
    kind = node[0]
    if kind in ('AND', 'OR'):
        return _node_tables(node[1]) | _node_tables(node[2])
    if kind == 'NOT':
        return _node_tables(node[1])
    if kind == 'COL':
        return {node[1].split('.')[0]} if '.' in node[1] else {None}
    if kind == 'FUNC':
        return _node_tables(node[2]) if isinstance(node[2], tuple) else set()
    if kind in ('CMP', 'LIKE', 'ILIKE'):
        return _node_tables(node[1]) | _node_tables(node[2]) if kind != 'CMP' else _node_tables(node[2]) | _node_tables(node[3])
    if kind == 'IN':
        out = _node_tables(node[1])
        for it in node[2]:
            out |= _node_tables(it)
        return out
    if kind in ('IS_NULL', 'TRUTHY'):
        return _node_tables(node[1])
    return set()


def _to_mongo_filter(node, table_alias=None):
    """Compile AST node (or its driving-table AND sub-clauses) into a MongoDB filter."""
    if not node:
        return {}
    kind = node[0]

    def _col_name(val_node):
        if not isinstance(val_node, tuple) or val_node[0] != 'COL':
            return None
        c = val_node[1]
        if '.' in c:
            pfx, name = c.split('.', 1)
            if table_alias is not None and pfx != table_alias:
                return None
            return name
        return c

    if kind == 'AND':
        f1 = _to_mongo_filter(node[1], table_alias)
        f2 = _to_mongo_filter(node[2], table_alias)
        if f1 and f2:
            return {'$and': [f1, f2]}
        return f1 or f2

    if kind == 'OR':
        f1 = _to_mongo_filter(node[1], table_alias)
        f2 = _to_mongo_filter(node[2], table_alias)
        if f1 and f2:
            return {'$or': [f1, f2]}
        return {}

    if kind == 'IS_NULL':
        col = _col_name(node[1])
        if not col:
            return {}
        return {col: None} if node[2] else {col: {'$ne': None}}

    if kind == 'IN':
        col = _col_name(node[1])
        if not col or not all(isinstance(x, tuple) and x[0] == 'LIT' for x in node[2]):
            return {}
        return {col: {'$in': [x[1] for x in node[2]]}}

    if kind in ('LIKE', 'ILIKE'):
        col = _col_name(node[1])
        if not col or node[2][0] != 'LIT':
            return {}
        rx = _like_to_regex(str(node[2][1]), case_insensitive=(kind == 'ILIKE'))
        return {col: {'$regex': rx}}

    if kind == 'CMP':
        op, left, right = node[1], node[2], node[3]
        col = _col_name(left)
        if not col or right[0] != 'LIT':
            return {}
        val = right[1]
        if op == '=':
            return {col: val}
        if op in ('!=', '<>'):
            return {col: {'$ne': val}}
        mongo_op = {'<': '$lt', '<=': '$lte', '>': '$gt', '>=': '$gte'}[op]
        return {col: {mongo_op: val}}

    return {}


def _eval_node_val(val_node, row):
    kind = val_node[0]
    if kind == 'LIT':
        return val_node[1]
    if kind == 'COL':
        col = val_node[1]
        if col in row:
            return row[col]
        if '.' in col:
            return row.get(col.split('.', 1)[1])
        return row.get(col)
    if kind == 'FUNC':
        fname = val_node[1]
        if fname == 'CURRENT_DATE':
            return _utcnow().date()
        if fname == 'DATE':
            v = _eval_node_val(val_node[2], row)
            if isinstance(v, datetime.datetime):
                return v.date()
            if isinstance(v, datetime.date):
                return v
            if isinstance(v, str):
                try:
                    return datetime.datetime.fromisoformat(v[:10]).date()
                except Exception:
                    return v
            return v
    return None


def _safe_cmp(op, a, b):
    if a is None or b is None:
        return False
    # Handle bool/int comparisons and datetime vs date gracefully
    if isinstance(a, datetime.datetime) and isinstance(b, datetime.date) and not isinstance(b, datetime.datetime):
        a = a.date()
    if isinstance(b, datetime.datetime) and isinstance(a, datetime.date) and not isinstance(a, datetime.datetime):
        b = b.date()
    ops = {
        '=': operator.eq,
        '!=': operator.ne,
        '<>': operator.ne,
        '<': operator.lt,
        '<=': operator.le,
        '>': operator.gt,
        '>=': operator.ge,
    }
    try:
        return bool(ops[op](a, b))
    except TypeError:
        return bool(ops[op](str(a), str(b)))


def _eval_where_ast(node, row):
    if not node:
        return True
    kind = node[0]
    if kind == 'AND':
        return _eval_where_ast(node[1], row) and _eval_where_ast(node[2], row)
    if kind == 'OR':
        return _eval_where_ast(node[1], row) or _eval_where_ast(node[2], row)
    if kind == 'NOT':
        return not _eval_where_ast(node[1], row)
    if kind == 'IS_NULL':
        v = _eval_node_val(node[1], row)
        return (v is None) if node[2] else (v is not None)
    if kind == 'IN':
        lv = _eval_node_val(node[1], row)
        rvals = [_eval_node_val(it, row) for it in node[2]]
        return lv in rvals
    if kind in ('LIKE', 'ILIKE'):
        lv = _eval_node_val(node[1], row)
        rv = _eval_node_val(node[2], row)
        if lv is None or rv is None:
            return False
        rx = _like_to_regex(str(rv), case_insensitive=(kind == 'ILIKE'))
        return bool(rx.match(str(lv)))
    if kind == 'CMP':
        lv = _eval_node_val(node[2], row)
        rv = _eval_node_val(node[3], row)
        return _safe_cmp(node[1], lv, rv)
    if kind == 'TRUTHY':
        return bool(_eval_node_val(node[1], row))
    return True


# ─────────────────────────────────────────────────────────────
# Cursor & Connection Wrappers
# ─────────────────────────────────────────────────────────────
class MongoCursorWrapper:
    """psycopg2-compatible cursor backed by PyMongo."""

    def __init__(self, db):
        self._db = db
        self._results = []
        self._pos = 0
        self.rowcount = -1
        self._closed = False

    def close(self):
        self._closed = True

    def fetchone(self):
        if self._pos >= len(self._results):
            return None
        row = self._results[self._pos]
        self._pos += 1
        return row

    def fetchall(self):
        rows = self._results[self._pos:]
        self._pos = len(self._results)
        return rows

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def execute(self, sql, params=None):
        self._results = []
        self._pos = 0
        self.rowcount = -1

        clean = sql.strip()
        upper = clean.upper()

        # DDL / Savepoints / Health probe
        if (
            upper.startswith('CREATE TABLE')
            or upper.startswith('CREATE INDEX')
            or upper.startswith('ALTER TABLE')
            or upper.startswith('SAVEPOINT')
            or upper.startswith('RELEASE SAVEPOINT')
            or upper.startswith('ROLLBACK TO SAVEPOINT')
        ):
            return self
        if upper == 'SELECT 1':
            self._results = [{'1': 1}]
            self.rowcount = 1
            return self

        p_list = list(params) if params is not None else []

        if upper.startswith('INSERT '):
            self._exec_insert(clean, p_list)
        elif upper.startswith('UPDATE '):
            self._exec_update(clean, p_list)
        elif upper.startswith('DELETE '):
            self._exec_delete(clean, p_list)
        elif upper.startswith('SELECT '):
            self._exec_select(clean, p_list)
        else:
            raise ValueError(f"Unsupported SQL statement for MongoDB adapter: {clean[:120]}")
        return self

    def _exec_insert(self, sql, params):
        # Strip RETURNING ... cleanly from the end first
        returning = None
        work_sql = sql.strip()
        ret_m = re.search(r"\bRETURNING\s+(\*|[\w,\s]+)$", work_sql, re.IGNORECASE)
        if ret_m:
            returning = ret_m.group(1).strip()
            work_sql = work_sql[:ret_m.start()].strip()

        # Split optional ON CONFLICT ... tail cleanly
        tail = ''
        oc_m = re.search(r"\s+(ON\s+CONFLICT\b.*)$", work_sql, re.IGNORECASE | re.DOTALL)
        if oc_m:
            tail = oc_m.group(1).strip()
            work_sql = work_sql[:oc_m.start()].strip()

        m = re.match(
            r"^INSERT\s+INTO\s+(\w+)\s*(?:\(([^)]+)\))?\s*VALUES\s*\((.+)\)$",
            work_sql,
            re.IGNORECASE | re.DOTALL,
        )
        if not m:
            raise ValueError(f"Cannot parse INSERT: {sql[:150]}")

        table = m.group(1)
        cols_raw = m.group(2)
        vals_raw = m.group(3)

        cols = [c.strip() for c in cols_raw.split(',')] if cols_raw else []
        val_chunks, _ = _split_args_with_params(vals_raw, params, 0)
        if len(cols) != len(val_chunks):
            raise ValueError(f"INSERT column/value mismatch for {table}: {len(cols)} vs {len(val_chunks)}")

        doc = {}
        schema = TABLE_SCHEMAS.get(table, {'auto_id': True, 'defaults': {}})
        for k, dval in schema['defaults'].items():
            doc[k] = dval() if callable(dval) else dval

        for col, (expr, pvals) in zip(cols, val_chunks):
            doc[col] = _eval_scalar_expr(expr, pvals)

        coll = self._db[table]

        # Handle ON CONFLICT
        if tail:
            tail_u = tail.upper()
            if 'DO NOTHING' in tail_u:
                # Determine conflict key cleanly without wasting counter IDs
                conflict_filter = None
                cm = re.search(r"ON\s+CONFLICT\s*\(([^)]+)\)", tail, re.IGNORECASE)
                if cm:
                    keys = [k.strip() for k in cm.group(1).split(',')]
                    conflict_filter = {k: doc.get(k) for k in keys}
                elif table == 'bank_accounts_locked':
                    conflict_filter = {'bank_acc': doc.get('bank_acc'), 'ifsc_code': doc.get('ifsc_code')}

                if conflict_filter and coll.find_one(conflict_filter, {'_id': 1}):
                    self.rowcount = 0
                    return
                try:
                    if schema.get('auto_id') and 'id' not in doc:
                        doc['id'] = _next_id(self._db, table)
                    coll.insert_one(doc)
                    self.rowcount = 1
                except DuplicateKeyError:
                    self.rowcount = 0
                return

            upd_m = re.search(r"ON\s+CONFLICT\s*\(([^)]+)\)\s*DO\s+UPDATE\s+SET\s+(.+)$", tail, re.IGNORECASE | re.DOTALL)
            if upd_m:
                keys = [k.strip() for k in upd_m.group(1).split(',')]
                conflict_filter = {k: doc.get(k) for k in keys}
                existing = coll.find_one(conflict_filter, {'_id': 1})
                if existing:
                    set_doc = {}
                    for assign in _split_top_level_commas(upd_m.group(2)):
                        lhs, rhs = [x.strip() for x in assign.split('=', 1)]
                        if rhs.upper().startswith('EXCLUDED.'):
                            src_col = rhs.split('.', 1)[1].strip()
                            set_doc[lhs] = doc.get(src_col)
                        else:
                            set_doc[lhs] = _eval_scalar_expr(rhs, [])
                    coll.update_one({'_id': existing['_id']}, {'$set': set_doc})
                    self.rowcount = 1
                    return
                if schema.get('auto_id') and 'id' not in doc:
                    doc['id'] = _next_id(self._db, table)
                coll.insert_one(doc)
                self.rowcount = 1
                return

        if schema.get('auto_id'):
            if 'id' not in doc or doc['id'] is None:
                doc['id'] = _next_id(self._db, table)
            else:
                _bump_counter_min(self._db, table, doc['id'])

        coll.insert_one(doc)
        self.rowcount = 1

        if returning:
            clean_doc = _strip_id(doc)
            if returning == '*':
                self._results = [clean_doc]
            else:
                rcols = [c.strip() for c in returning.split(',')]
                self._results = [{c: clean_doc.get(c) for c in rcols}]

    def _exec_update(self, sql, params):
        m = re.match(
            r"^UPDATE\s+(\w+)\s+SET\s+(.+?)(?:\s+WHERE\s+(.+))?$",
            sql,
            re.IGNORECASE | re.DOTALL,
        )
        if not m:
            raise ValueError(f"Cannot parse UPDATE: {sql[:150]}")
        table = m.group(1)
        set_raw = m.group(2).strip()
        where_raw = m.group(3).strip() if m.group(3) else ''

        assigns, p_idx = _split_args_with_params(set_raw, params, 0)
        set_ops = {}
        inc_ops = {}
        greatest_ops = []

        for assign, pvals in assigns:
            lhs, rhs = [x.strip() for x in assign.split('=', 1)]
            rhs_u = rhs.upper()

            gm = re.match(
                r"^GREATEST\(\s*0\s*,\s*(\w+)\s*-\s*(%s|\d+(?:\.\d+)?)\s*\)$",
                rhs,
                re.IGNORECASE,
            )
            if gm:
                col_src = gm.group(1)
                tok = gm.group(2)
                raw_d = pvals[0] if tok == '%s' else (float(tok) if '.' in tok else int(tok))
                is_int_delta = isinstance(raw_d, int) and not isinstance(raw_d, bool)
                greatest_ops.append((lhs, col_src, float(raw_d), is_int_delta))
                continue

            inc_m = re.match(r"^(\w+)\s*([+-])\s*(%s|\d+(?:\.\d+)?)$", rhs, re.IGNORECASE)
            if inc_m and inc_m.group(1) == lhs:
                sign = 1 if inc_m.group(2) == '+' else -1
                val = pvals[0] if inc_m.group(3) == '%s' else (float(inc_m.group(3)) if '.' in inc_m.group(3) else int(inc_m.group(3)))
                inc_ops[lhs] = sign * val
                continue

            set_ops[lhs] = _eval_scalar_expr(rhs, pvals)

        mongo_filter = {}
        if where_raw:
            ast_node, _ = _WhereParser(where_raw, params, p_idx).parse()
            mongo_filter = _to_mongo_filter(ast_node)

        coll = self._db[table]
        if greatest_ops:
            # Clamp to 0 safely across both real MongoDB and mongomock
            docs = list(coll.find(mongo_filter))
            matched = 0
            for d in docs:
                upd = {'$set': dict(set_ops)} if set_ops else {'$set': {}}
                for lhs, col_src, delta, is_int_delta in greatest_ops:
                    orig = d.get(col_src)
                    new_v = max(0.0, float(orig or 0) - delta)
                    if is_int_delta and (orig is None or isinstance(orig, int)):
                        new_v = int(new_v)
                    upd['$set'][lhs] = new_v
                if inc_ops:
                    upd['$inc'] = inc_ops
                res = coll.update_one({'_id': d['_id']}, upd)
                matched += res.matched_count
            self.rowcount = matched
            return

        update_doc = {}
        if set_ops:
            update_doc['$set'] = set_ops
        if inc_ops:
            update_doc['$inc'] = inc_ops

        res = coll.update_many(mongo_filter, update_doc)
        self.rowcount = res.matched_count

    def _exec_delete(self, sql, params):
        m = re.match(
            r"^DELETE\s+FROM\s+(\w+)(?:\s+WHERE\s+(.+))?$",
            sql,
            re.IGNORECASE | re.DOTALL,
        )
        if not m:
            raise ValueError(f"Cannot parse DELETE: {sql[:150]}")
        table = m.group(1)
        where_raw = m.group(2).strip() if m.group(2) else ''
        mongo_filter = {}
        if where_raw:
            ast_node, _ = _WhereParser(where_raw, params, 0).parse()
            mongo_filter = _to_mongo_filter(ast_node)
        res = self._db[table].delete_many(mongo_filter)
        self.rowcount = res.deleted_count

    def _exec_select(self, sql, params):
        # Parse SELECT ... FROM ... [JOIN ...] [WHERE ...] [GROUP BY ...] [ORDER BY ...] [LIMIT ...] [OFFSET ...]
        m = re.match(
            r"^SELECT\s+(.+?)\s+FROM\s+(\w+)(?:\s+(\w+))?(.*)$",
            sql,
            re.IGNORECASE | re.DOTALL,
        )
        if not m:
            raise ValueError(f"Cannot parse SELECT: {sql[:150]}")

        select_expr_raw = m.group(1).strip()
        base_table = m.group(2).strip()
        base_alias = m.group(3).strip() if m.group(3) else None
        if base_alias and base_alias.upper() in ('WHERE', 'ORDER', 'GROUP', 'LIMIT', 'OFFSET', 'JOIN', 'LEFT', 'INNER'):
            rest = f"{base_alias} {m.group(4)}"
            base_alias = None
        else:
            rest = m.group(4) or ''

        # Extract LIMIT and OFFSET (may use %s at end of params)
        limit_val = None
        offset_val = 0

        # Extract trailing clauses from right to left
        rest_work = rest.strip()
        # Extract LIMIT / OFFSET at the very end
        lo_m = re.search(
            r"\s+LIMIT\s+(%s|\d+)(?:\s+OFFSET\s+(%s|\d+))?$",
            rest_work,
            re.IGNORECASE,
        )
        limit_is_param = False
        offset_is_param = False
        if lo_m:
            limit_tok = lo_m.group(1)
            offset_tok = lo_m.group(2)
            limit_is_param = (limit_tok == '%s')
            offset_is_param = (offset_tok == '%s')
            if not limit_is_param:
                limit_val = int(limit_tok)
            if offset_tok and not offset_is_param:
                offset_val = int(offset_tok)
            rest_work = rest_work[:lo_m.start()].strip()

        # Extract ORDER BY
        order_raw = ''
        ob_m = re.search(r"\bORDER\s+BY\s+(.+)$", rest_work, re.IGNORECASE | re.DOTALL)
        if ob_m:
            order_raw = ob_m.group(1).strip()
            rest_work = rest_work[:ob_m.start()].strip()

        # Extract GROUP BY
        group_raw = ''
        gb_m = re.search(r"\bGROUP\s+BY\s+(.+)$", rest_work, re.IGNORECASE | re.DOTALL)
        if gb_m:
            group_raw = gb_m.group(1).strip()
            rest_work = rest_work[:gb_m.start()].strip()

        # Extract WHERE
        where_raw = ''
        wh_m = re.search(r"\bWHERE\s+(.+)$", rest_work, re.IGNORECASE | re.DOTALL)
        if wh_m:
            where_raw = wh_m.group(1).strip()
            rest_work = rest_work[:wh_m.start()].strip()

        # Parse JOIN clauses remaining in rest_work
        joins = []
        if rest_work:
            for jm in re.finditer(
                r"(LEFT\s+|INNER\s+)?JOIN\s+(\w+)(?:\s+(\w+))?\s+ON\s+([A-Za-z0-9_.]+)\s*=\s*([A-Za-z0-9_.]+)",
                rest_work,
                re.IGNORECASE,
            ):
                j_type = 'LEFT' if (jm.group(1) or '').strip().upper().startswith('LEFT') else 'INNER'
                j_table = jm.group(2).strip()
                j_alias = jm.group(3).strip() if jm.group(3) else j_table
                joins.append({
                    'type': j_type,
                    'table': j_table,
                    'alias': j_alias,
                    'on_left': jm.group(4).strip(),
                    'on_right': jm.group(5).strip(),
                })

        # Bind %s parameters in SQL order: SELECT exprs -> WHERE -> LIMIT -> OFFSET
        sel_chunks, p_idx = _split_args_with_params(select_expr_raw, params, 0)
        where_ast = None
        if where_raw:
            where_ast, p_idx = _WhereParser(where_raw, params, p_idx).parse()
        if limit_is_param:
            limit_val = int(params[p_idx])
            p_idx += 1
        if offset_is_param:
            offset_val = int(params[p_idx])
            p_idx += 1

        # Determine if ORDER BY / WHERE depend only on base_table (enables pushing sort/limit to MongoDB)
        b_alias = base_alias or base_table
        is_agg = bool(group_raw) or any(
            re.search(r"\b(COUNT|SUM|COALESCE|AVG)\s*\(", ch, re.IGNORECASE) for ch, _ in sel_chunks
        )
        where_only_base = self._ast_only_table(where_ast, b_alias, base_table)
        order_only_base = self._order_only_table(order_raw, b_alias, base_table)
        can_push_sort_limit = (not is_agg) and where_only_base and order_only_base and all(
            j['type'] == 'LEFT' or j['on_left'].endswith('.user_id') or j['on_right'].endswith('.user_id') or 'round_id' in j['on_left'] or 'round_id' in j['on_right'] or 'referred_id' in j['on_left'] or 'referred_id' in j['on_right']
            for j in joins
        )
        # Note: INNER JOIN only filters out orphaned rows when the foreign key is missing,
        # which only happens if data was deleted manually; safer to push limit only when no joins or LEFT JOIN,
        # or if WHERE already narrows driving rows, unless we know foreign keys are valid.
        push_limit = (not is_agg) and where_only_base and order_only_base and (
            not joins or all(j['type'] == 'LEFT' for j in joins)
        )

        # Build Mongo filter for driving collection
        base_mongo_filter = {}
        if where_ast:
            if where_only_base:
                base_mongo_filter = _to_mongo_filter(where_ast, b_alias if joins else None)
            else:
                # Extract top-level AND branches belonging solely to base table
                branches = self._extract_and_branches(where_ast)
                base_branches = [b for b in branches if self._ast_only_table(b, b_alias, base_table)]
                filters = [_to_mongo_filter(b, b_alias) for b in base_branches]
                filters = [f for f in filters if f]
                if len(filters) == 1:
                    base_mongo_filter = filters[0]
                elif len(filters) > 1:
                    base_mongo_filter = {'$and': filters}

        cursor = self._db[base_table].find(base_mongo_filter)
        if order_raw and order_only_base and not is_agg:
            mongo_sort = self._to_mongo_sort(order_raw, b_alias)
            if mongo_sort:
                cursor = cursor.sort(mongo_sort)
                if push_limit:
                    if offset_val:
                        cursor = cursor.skip(offset_val)
                    if limit_val is not None:
                        cursor = cursor.limit(limit_val)
        elif push_limit and not order_raw:
            if offset_val:
                cursor = cursor.skip(offset_val)
            if limit_val is not None:
                cursor = cursor.limit(limit_val)

        base_docs = [_strip_id(d) for d in cursor]

        # Build qualified rows {alias: doc, ...} for join processing
        if not joins:
            qualified_rows = [{b_alias: d, '_base': d} for d in base_docs]
        else:
            qualified_rows = self._apply_joins(base_docs, b_alias, joins)

        # Apply full WHERE in Python to ensure exact SQL semantics across joins/OR/DATE()
        if where_ast:
            qualified_rows = [
                qr for qr in qualified_rows if _eval_where_ast(where_ast, self._flatten_qrow(qr, b_alias))
            ]

        # Aggregation / GROUP BY vs row projection
        if is_agg:
            result_rows = self._compute_aggregates(qualified_rows, b_alias, sel_chunks, group_raw)
        else:
            result_rows = [self._project_row(qr, b_alias, sel_chunks) for qr in qualified_rows]

        # Sorting & pagination (when not already pushed down cleanly)
        if order_raw and (is_agg or not push_limit):
            result_rows = self._sort_rows_python(result_rows, qualified_rows if not is_agg else None, b_alias, order_raw)

        if not push_limit:
            if offset_val:
                result_rows = result_rows[offset_val:]
            if limit_val is not None:
                result_rows = result_rows[:limit_val]

        self._results = result_rows
        self.rowcount = len(result_rows)

    def _extract_and_branches(self, node):
        if not node:
            return []
        if node[0] == 'AND':
            return self._extract_and_branches(node[1]) + self._extract_and_branches(node[2])
        return [node]

    def _ast_only_table(self, node, b_alias, base_table):
        if not node:
            return True
        tbls = _node_tables(node)
        return tbls.issubset({None, b_alias, base_table})

    def _order_only_table(self, order_raw, b_alias, base_table):
        if not order_raw:
            return True
        if 'CASE' in order_raw.upper():
            return False
        for part in _split_top_level_commas(order_raw):
            col = part.split()[0]
            if '.' in col and col.split('.', 1)[0] not in (b_alias, base_table):
                return False
        return True

    def _to_mongo_sort(self, order_raw, b_alias):
        sorts = []
        for part in _split_top_level_commas(order_raw):
            tokens = part.strip().split()
            col = tokens[0]
            if '.' in col:
                col = col.split('.', 1)[1]
            direction = DESCENDING if (len(tokens) > 1 and tokens[1].upper() == 'DESC') else ASCENDING
            sorts.append((col, direction))
        return sorts

    def _flatten_qrow(self, qr, b_alias):
        flat = {}
        base_doc = qr.get('_base') or {}
        flat.update(base_doc)
        for alias, doc in qr.items():
            if alias == '_base' or doc is None:
                continue
            for k, v in doc.items():
                flat[f"{alias}.{k}"] = v
        return flat

    def _apply_joins(self, base_docs, b_alias, joins):
        # Start with single-entry qualified dicts
        rows = [{b_alias: d, '_base': d} for d in base_docs]

        for j in joins:
            j_alias = j['alias']
            j_table = j['table']
            l_ref = j['on_left']
            r_ref = j['on_right']

            l_alias, l_col = l_ref.split('.', 1)
            r_alias, r_col = r_ref.split('.', 1)

            # Determine which side points to existing rows vs new joined table
            if r_alias == j_alias:
                src_alias, src_col, dst_col = l_alias, l_col, r_col
            else:
                src_alias, src_col, dst_col = r_alias, r_col, l_col

            keys = list({
                row[src_alias].get(src_col)
                for row in rows
                if row.get(src_alias) is not None and row[src_alias].get(src_col) is not None
            })

            lookup = {}
            if keys:
                for jdoc in self._db[j_table].find({dst_col: {'$in': keys}}):
                    clean_j = _strip_id(jdoc)
                    lookup.setdefault(clean_j.get(dst_col), []).append(clean_j)

            next_rows = []
            for row in rows:
                sdoc = row.get(src_alias)
                kval = sdoc.get(src_col) if sdoc else None
                matches = lookup.get(kval, []) if kval is not None else []
                if matches:
                    for mdoc in matches:
                        nr = dict(row)
                        nr[j_alias] = mdoc
                        next_rows.append(nr)
                elif j['type'] == 'LEFT':
                    nr = dict(row)
                    nr[j_alias] = None
                    next_rows.append(nr)
            rows = next_rows
        return rows

    def _project_row(self, qr, b_alias, sel_chunks):
        out = {}
        flat = self._flatten_qrow(qr, b_alias)
        for chunk, pvals in sel_chunks:
            ch = chunk.strip()
            # Alias handling: "<expr> AS <alias>"
            as_m = re.match(r"^(.+?)\s+AS\s+(\w+)$", ch, re.IGNORECASE | re.DOTALL)
            if as_m:
                expr = as_m.group(1).strip()
                alias = as_m.group(2).strip()
                # Check computed boolean expression like (tasks_completed >= %s)
                if expr.startswith('(') and expr.endswith(')'):
                    ast_n, _ = _WhereParser(expr[1:-1], pvals, 0).parse()
                    out[alias] = _eval_where_ast(ast_n, flat)
                else:
                    out[alias] = self._resolve_col_ref(expr, qr, flat)
                continue

            if ch == '*' or ch == f'{b_alias}.*':
                base = qr.get('_base') or {}
                out.update(base)
                continue

            # Qualified col like u.username -> key is username
            col_name = ch.split('.', 1)[1] if '.' in ch else ch
            out[col_name] = self._resolve_col_ref(ch, qr, flat)
        return out

    def _resolve_col_ref(self, ref, qr, flat):
        if ref in flat:
            return flat[ref]
        if '.' in ref:
            alias, col = ref.split('.', 1)
            doc = qr.get(alias)
            return doc.get(col) if doc else None
        return flat.get(ref)

    def _compute_aggregates(self, qrows, b_alias, sel_chunks, group_raw):
        # Parse GROUP BY keys
        group_cols = [g.strip() for g in _split_top_level_commas(group_raw)] if group_raw else []
        groups = {}
        if not group_cols:
            groups[()] = qrows
        else:
            for qr in qrows:
                flat = self._flatten_qrow(qr, b_alias)
                gkey = tuple(self._resolve_col_ref(gc, qr, flat) for gc in group_cols)
                groups.setdefault(gkey, []).append(qr)

        # If GROUP BY has 0 matching rows and query has group_by, return [] (standard SQL);
        # if NO group_by, return 1 aggregate row with COUNT=0 / SUM=0!
        if group_cols and not qrows:
            return []

        results = []
        for _, grp_rows in groups.items():
            row_out = {}
            first_qr = grp_rows[0] if grp_rows else {}
            first_flat = self._flatten_qrow(first_qr, b_alias) if first_qr else {}

            for chunk, _ in sel_chunks:
                ch = chunk.strip()
                as_m = re.match(r"^(.+?)\s+AS\s+(\w+)$", ch, re.IGNORECASE | re.DOTALL)
                if as_m:
                    expr = as_m.group(1).strip()
                    alias = as_m.group(2).strip()
                else:
                    expr = ch
                    alias = expr.split('.', 1)[1] if '.' in expr else expr

                if expr == '*' or (expr.endswith('.*') and expr[:-2] in (first_qr or {})):
                    tname = b_alias if expr == '*' else expr[:-2]
                    doc = (first_qr or {}).get(tname) or {}
                    row_out.update(doc)
                    continue

                agg_val = self._eval_agg_expr(expr, grp_rows, b_alias, first_qr, first_flat)
                row_out[alias] = agg_val
            results.append(row_out)
        return results

    def _eval_agg_expr(self, expr, grp_rows, b_alias, first_qr, first_flat):
        e = expr.strip()
        # Unwrap COALESCE(inner, default)
        coal_m = re.match(r"^COALESCE\(\s*(.+?)\s*,\s*([^,)]+)\s*\)$", e, re.IGNORECASE | re.DOTALL)
        if coal_m:
            val = self._eval_agg_expr(coal_m.group(1), grp_rows, b_alias, first_qr, first_flat)
            if val is None:
                return _eval_scalar_expr(coal_m.group(2), [])
            return val

        # COUNT(...)
        cnt_m = re.match(r"^COUNT\(\s*(.+?)\s*\)$", e, re.IGNORECASE | re.DOTALL)
        if cnt_m:
            inner = cnt_m.group(1).strip()
            if inner == '*':
                return len(grp_rows)
            case_m = re.match(r"^CASE\s+WHEN\s+(.+?)\s+THEN\s+(.+?)\s+END$", inner, re.IGNORECASE | re.DOTALL)
            if case_m:
                cond_ast, _ = _WhereParser(case_m.group(1), [], 0).parse()
                cnt = 0
                for qr in grp_rows:
                    if _eval_where_ast(cond_ast, self._flatten_qrow(qr, b_alias)):
                        cnt += 1
                return cnt
            # COUNT(col) ignores NULL (crucial for LEFT JOIN!)
            cnt = 0
            for qr in grp_rows:
                val = self._resolve_col_ref(inner, qr, self._flatten_qrow(qr, b_alias))
                if val is not None:
                    cnt += 1
            return cnt

        # SUM(...)
        sum_m = re.match(r"^SUM\(\s*(.+?)\s*\)$", e, re.IGNORECASE | re.DOTALL)
        if sum_m:
            inner = sum_m.group(1).strip()
            case_m = re.match(
                r"^CASE\s+WHEN\s+(.+?)\s+THEN\s+(.+?)\s+ELSE\s+(.+?)\s+END$",
                inner,
                re.IGNORECASE | re.DOTALL,
            )
            total = 0.0
            has_any = False
            if case_m:
                cond_ast, _ = _WhereParser(case_m.group(1), [], 0).parse()
                then_expr = case_m.group(2).strip()
                else_expr = case_m.group(3).strip()
                for qr in grp_rows:
                    flat = self._flatten_qrow(qr, b_alias)
                    if _eval_where_ast(cond_ast, flat):
                        v = self._resolve_col_ref(then_expr, qr, flat)
                    else:
                        v = _eval_scalar_expr(else_expr, []) if re.fullmatch(r'-?\d+(?:\.\d+)?', else_expr) else self._resolve_col_ref(else_expr, qr, flat)
                    if v is not None:
                        total += float(v)
                        has_any = True
            else:
                for qr in grp_rows:
                    v = self._resolve_col_ref(inner, qr, self._flatten_qrow(qr, b_alias))
                    if v is not None:
                        total += float(v)
                        has_any = True
            return total if has_any else None

        # AVG(...)
        avg_m = re.match(r"^AVG\(\s*(.+?)\s*\)$", e, re.IGNORECASE | re.DOTALL)
        if avg_m:
            inner = avg_m.group(1).strip()
            vals = []
            for qr in grp_rows:
                v = self._resolve_col_ref(inner, qr, self._flatten_qrow(qr, b_alias))
                if v is not None:
                    vals.append(float(v))
            return (sum(vals) / len(vals)) if vals else None

        return self._resolve_col_ref(e, first_qr, first_flat)

    def _sort_rows_python(self, rows, qrows, b_alias, order_raw):
        # Support multiple comma-separated sort terms including CASE WHEN
        paired = list(zip(rows, qrows)) if qrows is not None else [(r, None) for r in rows]
        terms = _split_top_level_commas(order_raw)

        for term in reversed(terms):
            t = term.strip()
            case_m = re.match(r"^(CASE\s+.+?\s+END)(?:\s+(ASC|DESC))?$", t, re.IGNORECASE | re.DOTALL)
            if case_m:
                case_expr = case_m.group(1)
                desc = (case_m.group(2) or 'ASC').upper() == 'DESC'
                col_m = re.match(r"^CASE\s+(\w+)", case_expr, re.IGNORECASE)
                col_name = col_m.group(1) if col_m else 'status'
                when_map = {}
                for wm in re.finditer(r"WHEN\s+'([^']+)'\s+THEN\s+(\d+)", case_expr, re.IGNORECASE):
                    when_map[wm.group(1)] = int(wm.group(2))
                else_m = re.search(r"ELSE\s+(\d+)", case_expr, re.IGNORECASE)
                else_val = int(else_m.group(1)) if else_m else 999

                def _case_key(pair):
                    r, qr = pair
                    v = r.get(col_name) if col_name in r else (qr['_base'].get(col_name) if qr else None)
                    return when_map.get(v, else_val)

                paired.sort(key=_case_key, reverse=desc)
            else:
                parts = t.split()
                col = parts[0].split('.', 1)[1] if '.' in parts[0] else parts[0]
                desc = len(parts) > 1 and parts[1].upper() == 'DESC'

                def _get_sort_val(pair, c=col, raw_col=parts[0]):
                    r, qr = pair
                    v = r.get(c)
                    if v is None and qr is not None:
                        v = self._resolve_col_ref(raw_col, qr, self._flatten_qrow(qr, b_alias))
                    return v

                non_null = [p for p in paired if _get_sort_val(p) is not None]
                nulls = [p for p in paired if _get_sort_val(p) is None]
                non_null.sort(key=lambda p: _get_sort_val(p), reverse=desc)
                paired = non_null + nulls

        return [p[0] for p in paired]


class MongoConnectionWrapper:
    """psycopg2-compatible connection wrapper around PyMongo database."""

    def __init__(self, db):
        self._db = db

    def cursor(self, *args, **kwargs):
        return MongoCursorWrapper(self._db)

    def commit(self):
        return None

    def rollback(self):
        return None

    def close(self):
        return None


def create_mongo_client(uri, is_serverless=False):
    timeout_ms = 8000 if is_serverless else 15000
    max_pool = 5 if is_serverless else 20
    return MongoClient(
        uri,
        serverSelectionTimeoutMS=timeout_ms,
        connectTimeoutMS=timeout_ms,
        socketTimeoutMS=timeout_ms,
        maxPoolSize=max_pool,
    )


def get_mongo_db(client, db_name_override=''):
    name = (db_name_override or '').strip()
    if not name:
        try:
            return client.get_default_database()
        except Exception:
            name = 'earnpk'
    return client[name]
