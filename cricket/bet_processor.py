"""
Cricket Bet Processor
Handles bet placement, settlement, exposure tracking
"""
import logging
import datetime

logger = logging.getLogger(__name__)


class BetProcessor:
    
    @staticmethod
    def get_exposure(conn, match_id, market_type):
        """Get current exposure per selection for a market"""
        cur = conn.cursor()
        try:
            cur.execute('''
                SELECT selection, 
                       COALESCE(SUM(amount), 0) as total_bets,
                       COALESCE(SUM(potential_win), 0) as total_exposure,
                       COUNT(*) as bet_count
                FROM cricket_bets
                WHERE match_id = %s AND market_type = %s AND status = 'pending'
                GROUP BY selection
            ''', (match_id, market_type))
            rows = cur.fetchall()
            result = {}
            for r in rows:
                result[r['selection']] = {
                    'bets': float(r['total_bets'] or 0),
                    'exposure': float(r['total_exposure'] or 0),
                    'count': int(r['bet_count'] or 0),
                }
            return result
        except Exception as e:
            logger.error(f"get_exposure error: {e}")
            return {}
        finally:
            cur.close()
    
    @staticmethod
    def get_user_stats(conn, user_id):
        """Get user's cricket betting stats"""
        cur = conn.cursor()
        try:
            cur.execute('''
                SELECT COUNT(*) as total_bets,
                       COALESCE(SUM(amount), 0) as total_wagered,
                       COALESCE(SUM(CASE WHEN status='won' THEN actual_win ELSE 0 END), 0) as total_won,
                       COALESCE(SUM(CASE WHEN status='pending' THEN amount ELSE 0 END), 0) as active_stake
                FROM cricket_bets
                WHERE user_id = %s
            ''', (user_id,))
            row = cur.fetchone() or {}
            
            cur.execute('''
                SELECT COALESCE(SUM(actual_win), 0) as today_won
                FROM cricket_bets
                WHERE user_id = %s AND status = 'won' 
                AND DATE(settled_at) = CURRENT_DATE
            ''', (user_id,))
            today = cur.fetchone() or {}
            
            return {
                'total_bets': int(row.get('total_bets') or 0),
                'total_wagered': float(row.get('total_wagered') or 0),
                'total_won': float(row.get('total_won') or 0),
                'active_stake': float(row.get('active_stake') or 0),
                'today_won': float(today.get('today_won') or 0),
            }
        except Exception as e:
            logger.error(f"get_user_stats error: {e}")
            return {'total_bets': 0, 'total_wagered': 0, 'total_won': 0, 'active_stake': 0, 'today_won': 0}
        finally:
            cur.close()
    
    @staticmethod
    def check_user_match_bet_limit(conn, user_id, match_id, new_amount, max_per_match):
        """Check if user exceeds per-match total limit"""
        cur = conn.cursor()
        try:
            cur.execute('''
                SELECT COALESCE(SUM(amount), 0) as total
                FROM cricket_bets
                WHERE user_id = %s AND match_id = %s
            ''', (user_id, match_id))
            total = float((cur.fetchone() or {}).get('total') or 0)
            return (total + new_amount) <= max_per_match, total
        except Exception as e:
            logger.error(f"check_user_match_bet_limit error: {e}")
            return True, 0
        finally:
            cur.close()
    
    @staticmethod
    def settle_match_bets(conn, match_id, winning_selection, market_type='match_winner'):
        """Settle all bets for a completed match/market"""
        cur = conn.cursor()
        try:
            cur.execute('''
                SELECT * FROM cricket_bets 
                WHERE match_id = %s AND market_type = %s AND status = 'pending'
            ''', (match_id, market_type))
            bets = cur.fetchall() or []
            
            settled = 0
            total_payout = 0
            winners_count = 0
            
            for bet in bets:
                is_winner = (bet['selection'] == winning_selection)
                
                if is_winner:
                    win_amount = float(bet['potential_win'])
                    cur.execute('''
                        UPDATE cricket_bets 
                        SET status='won', actual_win=%s, result=%s, settled_at=NOW()
                        WHERE id=%s
                    ''', (win_amount, winning_selection, bet['id']))
                    cur.execute('''
                        UPDATE users 
                        SET balance = balance + %s, 
                            total_earned = total_earned + %s,
                            cricket_wins = cricket_wins + 1,
                            cricket_total_won = cricket_total_won + %s
                        WHERE id = %s
                    ''', (win_amount, win_amount, win_amount, bet['user_id']))
                    total_payout += win_amount
                    winners_count += 1
                    
                    # Winner ticker
                    try:
                        cur.execute('SELECT username FROM users WHERE id=%s', (bet['user_id'],))
                        u = cur.fetchone()
                        if u:
                            cur.execute('''
                                INSERT INTO winner_ticker (username, amount, game_type)
                                VALUES (%s, %s, %s)
                            ''', (u['username'], win_amount, 'cricket'))
                    except Exception:
                        pass
                    
                    # Log activity
                    try:
                        cur.execute('''
                            INSERT INTO user_activity_log 
                            (user_id, activity_type, description, amount, reference_id)
                            VALUES (%s, %s, %s, %s, %s)
                        ''', (bet['user_id'], 'cricket_win',
                              f'Won ₹{win_amount:.0f} on {bet["match_desc"] or "cricket bet"}',
                              win_amount, str(bet['id'])))
                    except Exception:
                        pass
                else:
                    cur.execute('''
                        UPDATE cricket_bets 
                        SET status='lost', result=%s, settled_at=NOW()
                        WHERE id=%s
                    ''', (winning_selection, bet['id']))
                    cur.execute('''
                        UPDATE users 
                        SET cricket_losses = cricket_losses + 1
                        WHERE id = %s
                    ''', (bet['user_id'],))
                    
                    # Log activity
                    try:
                        cur.execute('''
                            INSERT INTO user_activity_log 
                            (user_id, activity_type, description, amount, reference_id)
                            VALUES (%s, %s, %s, %s, %s)
                        ''', (bet['user_id'], 'cricket_loss',
                              f'Lost ₹{float(bet["amount"]):.0f} on {bet["match_desc"] or "cricket bet"}',
                              float(bet['amount']), str(bet['id'])))
                    except Exception:
                        pass
                
                settled += 1
            
            conn.commit()
            return {
                'settled': settled, 
                'total_payout': total_payout,
                'winners': winners_count,
                'losers': settled - winners_count
            }
        except Exception as e:
            conn.rollback()
            logger.error(f"settle_match_bets error: {e}")
            return {'settled': 0, 'total_payout': 0, 'winners': 0, 'losers': 0}
        finally:
            cur.close()
    
    @staticmethod
    def refund_match_bets(conn, match_id, reason='Match cancelled'):
        """Refund all pending bets for a match (used for cancelled/abandoned matches)"""
        cur = conn.cursor()
        try:
            cur.execute('''
                SELECT * FROM cricket_bets 
                WHERE match_id = %s AND status = 'pending'
            ''', (match_id,))
            bets = cur.fetchall() or []
            
            refunded_count = 0
            refunded_amount = 0
            
            for bet in bets:
                amount = float(bet['amount'])
                cur.execute('UPDATE users SET balance = balance + %s WHERE id = %s',
                           (amount, bet['user_id']))
                cur.execute('''
                    UPDATE cricket_bets 
                    SET status='refunded', result=%s, settled_at=NOW()
                    WHERE id=%s
                ''', (reason, bet['id']))
                
                # Log activity
                try:
                    cur.execute('''
                        INSERT INTO user_activity_log 
                        (user_id, activity_type, description, amount, reference_id)
                        VALUES (%s, %s, %s, %s, %s)
                    ''', (bet['user_id'], 'cricket_refund',
                          f'Refunded ₹{amount:.0f} - {reason}',
                          amount, str(bet['id'])))
                except Exception:
                    pass
                
                refunded_count += 1
                refunded_amount += amount
            
            conn.commit()
            return {'refunded': refunded_count, 'amount': refunded_amount}
        except Exception as e:
            conn.rollback()
            logger.error(f"refund_match_bets error: {e}")
            return {'refunded': 0, 'amount': 0}
        finally:
            cur.close()
