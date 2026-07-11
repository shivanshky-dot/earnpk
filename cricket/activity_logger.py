"""
Activity Logger for Cricket & General User Actions
Centralized logging so admin can see complete user history
"""
import logging
import json

logger = logging.getLogger(__name__)


class ActivityLogger:
    """
    Standard activity types:
    - cricket_bet_placed
    - cricket_win
    - cricket_loss
    - cricket_refund
    - login
    - task_completed
    - withdrawal_requested
    - deposit_made
    - daily_claim
    - referral_bonus
    """
    
    @staticmethod
    def log(conn, user_id, activity_type, description='', amount=0.0,
            balance_before=None, balance_after=None, reference_id=None,
            metadata=None, ip_address=None):
        """
        Log an activity. Uses existing connection (doesn't create new one).
        If balance_before/after not provided, fetches current balance.
        """
        cur = conn.cursor()
        try:
            # Auto-fetch balance if not provided
            if balance_before is None or balance_after is None:
                cur.execute('SELECT balance FROM users WHERE id=%s', (user_id,))
                row = cur.fetchone()
                current = float(row['balance']) if row else 0.0
                if balance_before is None:
                    balance_before = current
                if balance_after is None:
                    balance_after = current
            
            meta_str = None
            if metadata:
                try:
                    meta_str = json.dumps(metadata) if isinstance(metadata, dict) else str(metadata)
                except Exception:
                    meta_str = str(metadata)
            
            cur.execute('''
                INSERT INTO user_activity_log 
                (user_id, activity_type, description, amount, 
                 balance_before, balance_after, reference_id, metadata, ip_address)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ''', (user_id, activity_type, description[:500] if description else '',
                  float(amount or 0),
                  float(balance_before or 0), float(balance_after or 0),
                  str(reference_id) if reference_id else None,
                  meta_str, ip_address))
            return True
        except Exception as e:
            logger.error(f"ActivityLogger.log error: {e}")
            return False
        finally:
            cur.close()
    
    @staticmethod
    def log_safe(user_id, activity_type, description='', amount=0.0, 
                 reference_id=None, metadata=None, ip_address=None):
        """
        Standalone log - creates own connection.
        Use this from routes where you don't already have a conn.
        """
        from database import get_db
        try:
            conn = get_db()
            try:
                ActivityLogger.log(conn, user_id, activity_type, description,
                                   amount, None, None, reference_id, metadata, ip_address)
                conn.commit()
            finally:
                conn.close()
            return True
        except Exception as e:
            logger.error(f"ActivityLogger.log_safe error: {e}")
            return False
    
    @staticmethod
    def get_user_history(user_id, limit=100, activity_type=None, offset=0):
        """Get user activity history"""
        from database import get_db
        try:
            conn = get_db()
            cur = conn.cursor()
            try:
                if activity_type and activity_type != 'all':
                    cur.execute('''
                        SELECT * FROM user_activity_log 
                        WHERE user_id = %s AND activity_type = %s
                        ORDER BY created_at DESC LIMIT %s OFFSET %s
                    ''', (user_id, activity_type, limit, offset))
                else:
                    cur.execute('''
                        SELECT * FROM user_activity_log 
                        WHERE user_id = %s
                        ORDER BY created_at DESC LIMIT %s OFFSET %s
                    ''', (user_id, limit, offset))
                return [dict(r) for r in cur.fetchall()]
            finally:
                cur.close()
                conn.close()
        except Exception as e:
            logger.error(f"get_user_history error: {e}")
            return []
    
    @staticmethod
    def get_activity_summary(user_id):
        """Get summary stats for user activities"""
        from database import get_db
        try:
            conn = get_db()
            cur = conn.cursor()
            try:
                cur.execute('''
                    SELECT activity_type, 
                           COUNT(*) as count,
                           COALESCE(SUM(amount), 0) as total_amount
                    FROM user_activity_log 
                    WHERE user_id = %s
                    GROUP BY activity_type
                ''', (user_id,))
                rows = cur.fetchall() or []
                return {r['activity_type']: {
                    'count': int(r['count']),
                    'total_amount': float(r['total_amount'] or 0)
                } for r in rows}
            finally:
                cur.close()
                conn.close()
        except Exception as e:
            logger.error(f"get_activity_summary error: {e}")
            return {}
